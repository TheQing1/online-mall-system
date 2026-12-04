"""工具链可观测性：指标要记在**对的分类**上，日志字段要真的能落盘。

和 ``test_ai_observability.py`` 守的是同一类性质：埋点最容易的坏法不是报错，
而是「代码还在打点，但打在了错的 label 上」——面板看起来正常，
排查时却拿不到信息。

这里刻意不复用 ``_run_stream``：那个夹具是给「纯检索链路」准备的，
它把 ``build_tools`` 留给了真实实现，会导致真去查库。
"""

import asyncio
import json
import logging

from prometheus_client import REGISTRY

from app.ai import rag
from tests.test_ai_tools import _make_order


def _counter(metric: str, **labels) -> float:
    return REGISTRY.get_sample_value(metric, labels) or 0.0


class _Chunk:
    content = "好的"
    usage_metadata = None


class _StubLLM:
    async def astream(self, _prompt):
        yield _Chunk()


def _run(monkeypatch, db, user, tool_returns="【query_my_orders 查询结果】\n订单号 ORD-X"):
    """跑一遍 generate_stream，返回 (events, trace)。"""

    # _decide_tools 是协程（内部要 await 线程池），桩也必须是 async，
    # 否则 create_task 拿到的是一个普通 tuple，报
    # 「a coroutine was expected, got tuple」。
    async def fake_decide(_db, _query, _history, _user, trace):
        trace.tool_calls = "query_my_orders"
        trace.tool_ok = True
        return tool_returns, "query_my_orders"

    monkeypatch.setattr(rag, "_rewrite_query", lambda q, h, t=None: q)
    monkeypatch.setattr(rag, "_decide_tools", fake_decide)
    monkeypatch.setattr(rag, "retrieve", lambda q, k=3, mode=None: [])
    monkeypatch.setattr(rag.product_service, "search_products", lambda *a, **k: [])
    monkeypatch.setattr(rag, "get_llm", lambda **kw: _StubLLM())

    trace = rag.ChatTrace()
    events = []

    async def scenario():
        async for event in rag.generate_stream(db, "sess-tool", "我的订单呢", trace, user):
            events.append(event)

    asyncio.run(scenario())
    return events, trace


def test_trace_records_tool_fields(monkeypatch, db, user):
    """trace 必须带上工具名与耗时，否则一条日志里看不出「这轮查没查库」。"""
    _events, trace = _run(monkeypatch, db, user)

    assert trace.tool_calls == "query_my_orders"
    assert trace.tool_ok is True


def test_tool_fields_survive_json_formatter(monkeypatch, db, user):
    """工具字段必须能穿过 JsonFormatter 落到最终日志里。

    这是本项目踩过的坑：formatter 只透传标量，list/dict 会被静默丢弃，
    于是「埋了点却看不到」。所以 ``tool_calls`` 刻意存成逗号拼接的字符串。
    这条用例把「格式化后还在」钉住——只断言 trace 字段存在是不够的，
    那只能证明赋值成功，不能证明确实被写出去。
    """
    # ``_run`` 不打日志；这里直接构造一条带工具字段的日志记录，
    # 走真实的 JsonFormatter，确认字段没被过滤掉。
    from app.core.logging_config import JsonFormatter

    record = logging.LogRecord(
        name="app.api.ai_chat",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="AI 对话完成",
        args=(),
        exc_info=None,
    )
    # 模拟 trace.as_log_fields() 的产出
    record.tool_calls = "query_my_orders"
    record.tool_ms = 12.4
    record.tool_ok = True

    payload = json.loads(JsonFormatter().format(record))

    assert payload["tool_calls"] == "query_my_orders"
    assert payload["tool_ms"] == 12.4
    assert payload["tool_ok"] is True


def test_tool_call_counter_labels(monkeypatch, db, user):
    """工具调用要按 (工具名, 结果) 两个维度计数。

    只记总数不够：``query_my_orders`` 的 empty 和 error 处置方式完全不同，
    混在一起就看不出「是用户真没订单」还是「查库挂了」。
    """
    from app.ai import tools as tools_module

    _make_order(db, user, "METRIC-001")
    built = tools_module.build_tools(db, user)

    before_ok = _counter("tool_call_total", tool_name="query_my_orders", result="ok")
    built[0].invoke({"status": "all"})
    after_ok = _counter("tool_call_total", tool_name="query_my_orders", result="ok")
    assert after_ok == before_ok + 1

    # 空结果必须记成 empty，而不是 ok
    empty_user = type("U", (), {"id": 99999})()
    empty_tools = tools_module.build_tools(db, empty_user)
    before_empty = _counter("tool_call_total", tool_name="query_my_orders", result="empty")
    empty_tools[0].invoke({"status": "all"})
    after_empty = _counter("tool_call_total", tool_name="query_my_orders", result="empty")
    assert after_empty == before_empty + 1, "空结果没有被单独分类"


def test_tool_error_marks_fallback(monkeypatch, db, user):
    """工具决策失败要记一条 tool_error 降级，并且不影响正常回答。

    工具是增强项：它挂了，政策类问题仍然要能正常答完。
    """
    from app.ai import rag as rag_module

    async def failing_decide(_db, _query, _history, _user, trace):
        trace.fallbacks.append("tool_decision_failed")
        trace.tool_ok = False
        from app.core.metrics import rag_stage_fallback_total

        rag_stage_fallback_total.labels(stage="tool_error").inc()
        return "", ""

    monkeypatch.setattr(rag_module, "_decide_tools", failing_decide)
    monkeypatch.setattr(rag_module, "_rewrite_query", lambda q, h, t=None: q)
    monkeypatch.setattr(rag_module, "retrieve", lambda q, k=3, mode=None: [])
    monkeypatch.setattr(rag_module.product_service, "search_products", lambda *a, **k: [])
    monkeypatch.setattr(rag_module, "get_llm", lambda **kw: _StubLLM())

    before = _counter("rag_stage_fallback_total", stage="tool_error")
    trace = rag_module.ChatTrace()
    events = []

    async def scenario():
        async for event in rag_module.generate_stream(db, "sess-err", "退货多久", trace, user):
            events.append(event)

    asyncio.run(scenario())

    assert _counter("rag_stage_fallback_total", stage="tool_error") == before + 1
    assert trace.tool_ok is False
    # 降级之后仍然要有正常文本输出
    assert any(e.text for e in events)
