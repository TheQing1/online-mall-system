"""工具链评测：注入策略 + 注入事实的正确性。

**这个文件被整体改写过一次，原因值得记下来。**

第一版测的是「关键词闸门准不准」，跑出 20/20 的漂亮数字。后来用一批没照着
模式表写的口语问句做留出测试，12 条只命中 1 条——那 20/20 是自证：
用例和实现出自同一双手，测的是我的措辞习惯，不是系统能力。

于是闸门被整个删掉，改成「有用户就查、就注入，用不用交给模型判断」。
评测也跟着改成验证**新**设计的性质：

- 不再问「该不该查」（现在永远查），而是问「注入的内容对不对」；
- 「政策问题会不会冒出订单号」这件事，不再能用纯函数断言，
  必须真的跑一遍模型——放在 ``scripts/answer_probe.py`` 里，不进 CI。

这个文件能守住的，是**注入内容的正确性**（真数据、不越权、有明确的空态），
以及**策略必须是「永远注入」而不是又长出一张关键词表**。
"""

from app.ai import rag
from app.ai.tools import build_tools, execute_tool_calls
from tests.test_ai_tools import _make_order


# --- 策略：不再有关键词闸门 ---


def test_policy_has_no_keyword_gate():
    """守卫：不许再引入关键词/白名单式的路由表。

    这条用例的存在本身就是一种防御——它会在有人重新加回「哪些词才查订单」
    这类表时失败。理由见 rag.py 里 ``_should_consider_tools`` 上方那段注释：
    关键词表在留出集上 12 中 1，而它想省下的只是 203 个 token。
    """
    # 门函数对任何输入都返回 True，说明它不承担任何筛选职责
    for question in ("我的订单到哪了", "满多少钱包邮", "你好", "", "随便什么"):
        assert rag._should_consider_tools(question) is True


def test_tool_mode_defaults_to_direct():
    """默认必须是直供。切到 llm 会每个问题多等一次模型往返（实测 +1.16s）。"""
    from app.core.config import settings

    assert settings.rag_tool_mode == "direct"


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
