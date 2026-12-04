"""工具链评测：注入策略 + 注入事实的正确性。

**这个文件被整体改写过两次，两次都值得记下来。**

第一次：原先测「关键词闸门准不准」，跑出 20/20 的漂亮数字。后来用一批没照着
模式表写的口语问句做留出测试，12 条只命中 1 条——那 20/20 是自证：
用例和实现出自同一双手，测的是我的措辞习惯，不是系统能力。

第二次：闸门删掉之后，这里短暂留过一个 `assert rag._should_consider_tools(q) is True`
的守卫。但那个函数已经没有任何调用方，它通过与否只说明「那个死函数还返回 True」，
不说明系统行为——**守卫一个死函数等于没守**。现在改成直接断言真实入口的行为。

「政策问题会不会冒出订单号」不能用纯函数断言，必须真的跑一遍模型——
放在 ``scripts/answer_probe.py`` 里，不进 CI。
"""

from app.ai import rag
from app.ai.tools import build_tools, execute_tool_calls
from tests.test_ai_tools import _make_order


# --- 策略：不筛选，一律预取 ---


def test_decide_tools_returns_context_for_any_question(db, user):
    """守卫：不许再引入「哪些问题才查订单」的筛选。

    直接测真实入口 ``_decide_tools``，而不是某个中间函数：
    对任何问题（包括明显不是订单问题的「满多少钱包邮」「你好」），
    它都必须返回非空上下文。若有人加回关键词表或规则路由，
    这条会失败。

    参数顺序变化（例如要求传一个「是否查」的布尔）也一样会失败——
    这正是我们想要的：任何把筛选重新塞回链路的改动都挡在外面。
    """
    _make_order(db, user, "GATE-001")

    for question in ("我的订单到哪了", "满多少钱包邮", "你好", "", "随便什么"):
        trace = rag.ChatTrace()
        context, _names = _run_decide(db, question, user, trace)
        assert context, f"「{question or '(空)'}」没有被预取订单上下文"
        assert "GATE-001" in context


def _run_decide(db, question, user, trace):
    """同步跑一遍 ``_decide_tools``（它是协程）。"""
    import asyncio

    return asyncio.run(rag._decide_tools(db, question, "", user, trace))


def test_tool_mode_defaults_to_direct():
    """默认必须是直供。切到 llm 会每个问题多等一次模型往返（实测 +1.16s）。"""
    from app.core.config import settings

    assert settings.rag_tool_mode == "direct"


def test_anonymous_user_gets_no_context(db):
    """未登录时不该有任何上下文——否则会去查一个不存在的 user.id。"""
    trace = rag.ChatTrace()
    context, names = _run_decide(db, "我的订单到哪了", None, trace)
    assert context == ""
    assert names == ""


# --- 注入事实的正确性 ---


def test_injected_context_carries_real_order_facts(db, user):
    """注入的订单号/状态/金额必须与库里的真实数据一致。

    这是「回答对不对」里我们**能控制**的那一半：模型会不会忠实引用是它的事，
    但至少得保证喂进去的是真数据。喂假数据时模型再听话也没用。
    """
    order = _make_order(db, user, "FACT-001", amount=259)
    tools = build_tools(db, user)

    text = execute_tool_calls(
        tools, [{"name": "query_my_orders", "args": {"status": "all"}}]
    )

    assert order.order_no in text
    assert "259" in text, "金额没有出现在注入内容里"
    assert "已支付" in text, "状态没有翻译成中文"


def test_injected_context_is_empty_for_user_without_orders(db, user):
    """没有订单的用户，注入内容必须明确说「没有」，不能是空字符串。

    空字符串会让模型以为「查了但没结果」，从而自己编一个订单号出来；
    明确的一句话能让它照着说「你还没有订单」。
    """
    tools = build_tools(db, user)
    text = execute_tool_calls(
        tools, [{"name": "query_my_orders", "args": {"status": "all"}}]
    )
    assert "没有任何订单" in text


def test_anonymous_injects_nothing(db):
    """未登录时工具列表为空，注入内容也必须为空——不能因为查不到就编。"""
    assert build_tools(db, None) == []
    assert execute_tool_calls([], [{"name": "query_my_orders"}]) == ""


def test_injected_context_stays_bounded(db, user):
    """注入文本必须有上界。

    现在是「有用户就注入」，所以每个登录用户每轮都带上一段订单上下文。
    这里把上界钉住：订单条数封顶 5 条，太长会明显推高 token 成本，
    而且模型也抓不住重点。
    """
    for index in range(8):
        _make_order(db, user, f"MANY-{index:03d}")

    tools = build_tools(db, user)
    text = execute_tool_calls(
        tools, [{"name": "query_my_orders", "args": {"status": "all"}}]
    )

    # 只数**订单号**（形如「订单号 MANY-001」），不要数 "MANY-" 的出现次数：
    # 商品名里也含这个前缀，5 条订单会被数成 10 次，误判成超限。
    import re

    order_no_count = len(re.findall(r"订单号 MANY-\d+", text))
    assert order_no_count <= 5, f"注入了 {order_no_count} 条订单，超过 5 条上限"
    assert len(text) < 1200, f"注入文本 {len(text)} 字符，过长"
