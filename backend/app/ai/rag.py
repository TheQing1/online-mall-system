"""RAG 流式生成：多轮改写 → 向量检索 → 商品兜底 → LLM 流式输出。

**可观测性**：这条链路原先一行日志、一个指标都没有，导致「答得慢」「答非所问」
根本无从排查——只能重启试试。现在每个阶段都有埋点，一次问答结束后由
``ai_chat`` 打一条结构化日志，把整轮的关键数字串起来（见 ``ChatTrace``）。
"""

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from typing import AsyncGenerator, List, Optional

from langchain_core.prompts import ChatPromptTemplate
from langchain_openai import ChatOpenAI
from sqlalchemy.orm import Session

from app.ai.prompts import CHAT_PROMPT, TOOL_DECISION_PROMPT
from app.ai.retriever import retrieve
from app.ai.tools import build_tools, execute_tool_calls
from app.core.config import settings
from app.core.metrics import (
    llm_request_duration_seconds,
    llm_time_to_first_token_seconds,
    llm_tokens_total,
    rag_context_chunks,
    rag_stage_fallback_total,
    tool_call_duration_seconds,
)
from app.models.product import Product
from app.services import chat_service, product_service

logger = logging.getLogger(__name__)


@dataclass
class ChatTrace:
    """一轮问答的关键数字，供结构化日志使用。

    刻意做成「一个对象一路传」，而不是各阶段各打一条日志：排查时需要把
    「检索够不够好」和「回答慢不慢」放在同一行里对照看，分散在多条日志里
    反而要自己拼。
    """

    rewritten_query: str = ""
    rewrite_ms: float = 0.0
    rewrite_ok: bool = True
    retrieval_ms: float = 0.0
    hit_count: int = 0
    best_score: float = 0.0
    rerank_used: bool = False
    product_fallback: bool = False
    product_count: int = 0
    ttft_ms: float = 0.0
    total_ms: float = 0.0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    # --- 工具链 ---
    # tool_calls 存成**逗号拼接的字符串**，不是 list。
    # 原因见 logging_config.JsonFormatter：它只透传标量，list 会被静默丢弃，
    # 于是「埋了点却看不到」——这正是本项目踩过的坑，别重犯。
    tool_calls: str = ""
    tool_ms: float = 0.0
    tool_ok: bool = True
    error: Optional[str] = None
    fallbacks: List[str] = field(default_factory=list)

    def as_log_fields(self) -> dict:
        return {
            "rewritten_query": self.rewritten_query,
            "rewrite_ms": round(self.rewrite_ms, 1),
            "rewrite_ok": self.rewrite_ok,
            "retrieval_ms": round(self.retrieval_ms, 1),
            "hit_count": self.hit_count,
            "best_score": round(self.best_score, 3),
            "rerank_used": self.rerank_used,
            "product_fallback": self.product_fallback,
            "product_count": self.product_count,
            "ttft_ms": round(self.ttft_ms, 1),
            "total_ms": round(self.total_ms, 1),
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "tool_calls": self.tool_calls or None,
            "tool_ms": round(self.tool_ms, 1),
            "tool_ok": self.tool_ok,
            "fallbacks": ",".join(self.fallbacks) or None,
            "error": self.error,
        }


@dataclass
class ChatEvent:
    raw: str
    is_text: bool = True
    text: Optional[str] = None


def _text_event(content: str) -> ChatEvent:
    return ChatEvent(
        raw=f"data: {json.dumps({'type': 'text', 'content': content}, ensure_ascii=False)}\n\n",
        is_text=True,
        text=content,
    )


def get_llm(model: Optional[str] = None, temperature: float = 0.7) -> ChatOpenAI:
    if not settings.deepseek_api_key or settings.deepseek_api_key == "your-deepseek-api-key":
        raise ValueError("请先在 .env 中配置 DEEPSEEK_API_KEY")
    return ChatOpenAI(
        model=model or settings.deepseek_model,
        api_key=settings.deepseek_api_key,
        base_url=settings.deepseek_base_url,
        streaming=True,
        temperature=temperature,
        # 让流式响应也带上 usage，否则拿不到 token 数、算不出成本。
        # 它不影响「流式输出」本身，只是让最后一个 chunk 多一个 usage_metadata。
        stream_usage=True,
    )


REWRITE_PROMPT = ChatPromptTemplate.from_messages(
    [
        (
            "system",
            "你是对话改写助手。请结合对话历史，把用户最新提问改写为独立、完整、可直接检索的中文问题。"
            "如果问题已经完整清晰，直接原样输出。只输出改写后的问题，不要解释。",
        ),
        ("human", "对话历史：\n{history}\n\n最新提问：{question}"),
    ]
)


def _rewrite_query(query: str, history: str, trace: Optional[ChatTrace] = None) -> str:
    """把多轮里的省略问句补全成可独立检索的问题。

    失败时**退回原始 query 并记一次降级**——改写只是增强项，不该让整轮失败。
    以前这里是裸 ``except: return query``，静默吞掉，出了问题是查不出来的。
    """
    if not history.strip():
        return query

    started = time.perf_counter()
    try:
        llm = get_llm(temperature=0)
        prompt_value = REWRITE_PROMPT.format(history=history[-1500:], question=query)
        result = llm.invoke(prompt_value)
        rewritten = (result.content or "").strip() or query
        llm_request_duration_seconds.labels(stage="rewrite", result="ok").observe(
            time.perf_counter() - started
        )
        if trace is not None:
            trace.rewrite_ms = (time.perf_counter() - started) * 1000
            trace.rewrite_ok = True
        return rewritten
    except Exception as exc:
        llm_request_duration_seconds.labels(stage="rewrite", result="error").observe(
            time.perf_counter() - started
        )
        rag_stage_fallback_total.labels(stage="rewrite_failed").inc()
        logger.warning("query 改写失败，退回原始问题：%s", exc)
        if trace is not None:
            trace.rewrite_ms = (time.perf_counter() - started) * 1000
            trace.rewrite_ok = False
            trace.fallbacks.append("rewrite_failed")
        return query


def _format_products(products: List[Product]) -> str:
    lines = []
    for p in products:
        price = min(sku.price for sku in p.skus) if p.skus else p.price
        lines.append(f"- {p.name}，价格 ¥{price}，销量 {p.sales}，简介：{(p.description or '')[:120]}")
    return "\n".join(lines)


def _product_events(products: List[Product]) -> List[ChatEvent]:
    payload = []
    for p in products:
        payload.append(
            {
                "id": p.id,
                "name": p.name,
                "price": float(min(sku.price for sku in p.skus) if p.skus else p.price),
                "image": p.images[0] if p.images else "",
                "sales": p.sales,
            }
        )
    return [
        ChatEvent(
            raw=f"data: {json.dumps({'type': 'products', 'items': payload}, ensure_ascii=False)}\n\n",
            is_text=False,
        )
    ]


# --- 工具闸门：已废弃，保留说明 ---
#
# 这里曾经用关键词表（"我的订单" / "发货了" / "到哪了" …）筛一遍，
# 只有命中才去查订单，理由是「决策轮要 1.16s，不能摊到每个提问上」。
#
# 这个设计实测是失败的。用一批**没有照着模式表写**的口语问句做留出测试：
#
#     查一下我那个单子 / 货到了吗 / 我订的东西什么时候能收到 /
#     上周买的那玩意儿还在路上吗 / 我那笔钱退回来了吗 / 这单还能退不 /
#     前天买的东西 / 我付了款怎么没动静 / 我那个单号呢 / 刚买的东西还没到
#
# 12 条里只命中 1 条（「包裹到哪儿了」）。而我自己写的评测集 20/20 全过——
# 因为用例是照着模式表写的。**评测集和实现出自同一双手，它测的是我的措辞
# 习惯，不是系统能力。**
#
# 也试过用现成的 BGE 模型做语义路由（意图原型向量比相似度）：正例 12/12 全中，
# 但反例 8 条里误放 4 条（「退货要几天才能到账」「支持哪些支付方式」等）。
# 7ms 的成本不高，但准确率不够，不值得引入这个复杂度。
#
# 最终结论：**不要路由。** 每次都查、每次都注入。因为——
#   - 查库本身 1.15ms；
#   - 5 条订单的注入文本约 203 token，是 prompt 的一小部分；
#   - 判断「要不要用这段数据」本来就是模型的强项，比任何规则都准。
#
# 花 1.16 秒（或一个必然漏判的关键词表）去省 203 个 token，是笔亏本买卖。
# 模型在生成时顺手就能判断，把判断留在它最擅长的地方。
#
# 现在这个函数保留但**永远返回 True**，是为了不让外部调用方中断；
# 真正的删除留给下一次重构（连同它的测试一起）。


def _should_consider_tools(query: str) -> bool:
    """恒为 True：不再用关键词表路由，一律预取订单上下文。

    保留这个函数名是为了让调用点与测试的语义仍然清楚——「这一问要不要考虑
    工具」现在的答案永远是「要」，判断交给模型在生成时做。
    """
    return True


async def _decide_tools(
    db: Session, query: str, history: str, user, trace: ChatTrace
) -> tuple:
    """取得工具上下文：按配置走「直供」或「模型决策」。

    返回 ``(tool_context, tool_names)``。

    **为什么现在不再问「要不要查」**：见上面 ``_should_consider_tools`` 上方
    那段注释——关键词闸门在留出集上 12 条只中 1 条，而它省下的东西
    （203 token）远比它的代价（漏判导致答不上、或 1.16 秒的决策轮）便宜。

    **``rag_tool_mode``**：

    - ``direct``（默认）：有用户就直接查、直接注入。工具本身 1.15ms，
      判断「用不用这段数据」交给模型在生成时顺手做——那是它的强项。
    - ``llm``：额外花一次 ``bind_tools`` 往返让模型决定调不调、调哪个。
      工具变多（≥3 个、需要挑）时才值得，见 config 里的说明。
    """
    tools = build_tools(db, user)
    if not tools:
        return "", ""

    if settings.rag_tool_mode == "direct":
        started = time.perf_counter()
        calls = [{"name": tools[0].name, "args": {"status": "all"}}]
        trace.tool_calls = tools[0].name
        tool_ctx = await asyncio.to_thread(execute_tool_calls, tools, calls)
        trace.tool_ms = (time.perf_counter() - started) * 1000
        tool_call_duration_seconds.labels(tool_name=tools[0].name).observe(
            trace.tool_ms / 1000
        )
        return tool_ctx, trace.tool_calls

    started = time.perf_counter()
    try:
        llm = get_llm(temperature=0)
        # 只在这一轮绑定工具。生成那一轮不绑，避免模型在生成中途又发起调用
        # 而让流式输出无法收口。
        llm_with_tools = llm.bind_tools(tools)
        messages = TOOL_DECISION_PROMPT.format_messages(
            history=history[-1500:], question=query
        )
        decision = await asyncio.to_thread(llm_with_tools.invoke, messages)
    except Exception:
        # 决策轮失败只降级成「不查库」，不影响答政策类问题。
        trace.fallbacks.append("tool_decision_failed")
        trace.tool_ok = False
        rag_stage_fallback_total.labels(stage="tool_error").inc()
        logger.warning("AI 工具决策轮失败，退回纯检索", exc_info=True)
        return "", ""

    calls = getattr(decision, "tool_calls", None) or []
    if not calls:
        trace.tool_ms = (time.perf_counter() - started) * 1000
        return "", ""

    names = ",".join(call.get("name", "") for call in calls)
    trace.tool_calls = names
    tool_ctx = await asyncio.to_thread(execute_tool_calls, tools, calls)
    trace.tool_ms = (time.perf_counter() - started) * 1000
    for call in calls[:1]:
        tool_call_duration_seconds.labels(
            tool_name=call.get("name", "unknown")
        ).observe(trace.tool_ms / 1000)
    return tool_ctx, names


async def generate_stream(
    db: Session,
    session_id: str,
    query: str,
    trace: Optional[ChatTrace] = None,
    user=None,
) -> AsyncGenerator[ChatEvent, None]:
    """多轮 RAG 生成；先推商品卡片事件，再流式输出文本。

    ``trace`` 由调用方传入（也可不传），用来把本轮各阶段的数字汇总到一条日志里。

    ``user`` 是**可选**的（默认 None），用于工具层的身份绑定：未登录时没有工具，
    行为与改造前完全一致。放在参数末尾也是为了让所有旧调用（含测试）不必修改。
    """
    if trace is None:
        trace = ChatTrace()
    total_started = time.perf_counter()

    history = chat_service.get_history_text(db, session_id, limit=6)
    rewritten = await asyncio.to_thread(_rewrite_query, query, history, trace)
    trace.rewritten_query = rewritten

    # 决策轮与检索**并行**。
    #
    # 这两件事互不依赖：决策轮只读问题文本决定「查不查订单」，检索只读
    # rewritten 决定「取哪些知识片段」。串行的话，订单类问题的 ttft 要付
    # 「决策轮 1s + 检索 0.3s」；并行后只付较慢的那一段，实测把订单类
    # ttft 的净增从约 +1.1s 压到 +0.75s 左右（见 scripts/ttft_probe.py）。
    #
    # 必须用 create_task 真正并发：直接 await 协程仍然会顺序执行，
    # 那样只是把代码改复杂了、一点没变快。
    # 两者都是同步阻塞调用（查库 / BGE encode），各自内部走线程池，
    # 否则会卡住整个事件循环——理由见下方检索那一段的注释。
    tool_task = asyncio.create_task(
        _decide_tools(db, rewritten, history, user, trace)
    )
    retrieval_started = time.perf_counter()
    try:
        results = await asyncio.to_thread(retrieve, rewritten, 3)
    except Exception:
        # 检索失败就没人要这份工具结果了，取消掉避免它空转几秒
        # （以及「Task was destroyed but it is pending」）。
        tool_task.cancel()
        try:
            await tool_task
        except (asyncio.CancelledError, Exception):
            pass
        raise

    # 检索成功：**必须等决策轮**。它通常比检索慢（1s 的模型往返 vs 0.3s 的
    # 本地检索），并行省下的正是这一段。早先这里写成「not done 就 cancel」，
    # 因为检索总是先完成，等于每轮都把工具自己取消了——工具一次都不会生效，
    # 而表面上一切正常（只是永远查不到订单）。被 test_tool_execution_runs_off_event_loop
    # 抓到。
    try:
        tool_context, _names = await tool_task
    except asyncio.CancelledError:
        # 外层被取消（客户端断连），按取消语义向上传播
        raise
    except Exception:
        tool_context = ""
    # 这里的 retrieval_ms 只统计**检索本身**，不含与之并行的决策轮，
    # 否则日志里「检索 1.3s」会让人误以为检索变慢了。
    trace.retrieval_ms = (time.perf_counter() - retrieval_started) * 1000
    trace.rerank_used = settings.rag_rerank_enabled
    trace.best_score = results[0][1] if results else 0.0

    context_parts = []
    for doc, score in results:
        if score >= settings.rag_min_relevance:
            context_parts.append(
                f"【{doc.metadata.get('title', '未知')}】\n{doc.page_content}\n"
            )
    trace.hit_count = len(context_parts)
    rag_context_chunks.observe(len(context_parts))

    products = []
    # 工具已经查到东西时**不再**做商品兜底：用户问的是「我的订单」，
    # 这时候推一堆商品卡片既答非所问，又会让前端在订单回答上面多出一排卡片。
    if not context_parts and not tool_context:
        # 商品兜底检索同样要查库，一并挪进线程
        products = await asyncio.to_thread(
            product_service.search_products, db, rewritten, 3
        )
        trace.product_fallback = True
        trace.product_count = len(products)
        rag_stage_fallback_total.labels(stage="product_fallback").inc()
        for event in _product_events(products):
            yield event

    context = "\n".join(context_parts) if context_parts else "暂无相关知识库信息"
    product_context = _format_products(products) if products else ""

    instruction = (
        "用户询问与商品相关的内容，你可以结合下方商品库信息推荐商品；"
        "请用简洁友好的语气回复。"
        if products
        else "如果知识库没有相关信息，请礼貌告知无法回答，并建议用户联系人工客服。"
    )
    prompt_value = CHAT_PROMPT.format(
        context=context,
        product_context=product_context,
        tool_context=tool_context or "无（本轮未查询订单）",
        instruction=instruction,
        question=query,
    )

    llm = get_llm()
    answer_started = time.perf_counter()
    first_token_at: Optional[float] = None
    try:
        async for chunk in llm.astream(prompt_value):
            # 首 token 延迟才是用户真正感知到的「快不快」，
            # 总耗时里有一大半是模型在吐后面的字。
            if chunk.content and first_token_at is None:
                first_token_at = time.perf_counter()
                ttft = first_token_at - answer_started
                trace.ttft_ms = ttft * 1000
                llm_time_to_first_token_seconds.labels(stage="answer").observe(ttft)
            if chunk.content:
                yield _text_event(chunk.content)

            # stream_usage=True 时，最后一个 chunk 会带 token 用量
            usage = getattr(chunk, "usage_metadata", None)
            if usage:
                trace.prompt_tokens = usage.get("input_tokens") or 0
                trace.completion_tokens = usage.get("output_tokens") or 0

        llm_request_duration_seconds.labels(stage="answer", result="ok").observe(
            time.perf_counter() - answer_started
        )
        if trace.prompt_tokens:
            llm_tokens_total.labels(kind="prompt").inc(trace.prompt_tokens)
        if trace.completion_tokens:
            llm_tokens_total.labels(kind="completion").inc(trace.completion_tokens)
    except Exception as exc:
        llm_request_duration_seconds.labels(stage="answer", result="error").observe(
            time.perf_counter() - answer_started
        )
        rag_stage_fallback_total.labels(stage="llm_error").inc()
        trace.error = type(exc).__name__
        trace.fallbacks.append("llm_error")
        logger.exception("AI 生成阶段失败")
        yield ChatEvent(
            raw=f"data: {json.dumps({'type': 'error', 'content': 'AI 服务暂时不可用，请稍后再试'}, ensure_ascii=False)}\n\n",
            is_text=True,
            text="AI 服务暂时不可用，请稍后再试",
        )
    finally:
        trace.total_ms = (time.perf_counter() - total_started) * 1000
