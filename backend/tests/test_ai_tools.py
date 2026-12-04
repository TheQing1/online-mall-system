"""AI 客服工具层的用例。

重点不在「能不能查出来」，而在三个**安全与健壮性**边界，这三条以前都不存在：

1. **越权**：工具只能查到调用者自己的订单，而且**没有**任何参数可以让模型
   指定别人的 user_id——身份由闭包注入。
2. **降级**：工具内部异常必须变成一句可读的文本，不能炸掉 SSE。
3. **不阻塞**：工具执行是同步查库，必须走线程池，否则会卡住事件循环
   （与 test_rag_streaming.py 保护的是同一条性质）。
"""

import asyncio

from app.ai import tools as tools_module
from app.models.order import Order, OrderItem, OrderStatus
from app.models.product import Product, ProductStatus
from app.models.sku import ProductSku
from app.models.user import User


def _make_order(db, user, order_no, status=OrderStatus.PAID, amount=100):
    """造一条带一个订单项的订单。订单项是必需的：_format_order 会读它。"""
    product = Product(
        name=f"商品{order_no}",
        price=amount,
        stock=10,
        images=[],
        status=ProductStatus.ON,
        sales=0,
    )
    db.add(product)
    db.flush()
    sku = ProductSku(
        product_id=product.id, name="默认规格", specs={}, price=amount, stock=10
    )
    db.add(sku)
    db.flush()
    order = Order(
        user_id=user.id,
        order_no=order_no,
        total_amount=amount,
        status=status,
        address_snapshot={
            "receiver": "张三",
            "province": "广东省",
            "city": "深圳市",
            "district": "南山区",
        },
    )
    db.add(order)
    db.flush()
    db.add(
        OrderItem(
            order_id=order.id,
            product_id=product.id,
            sku_id=sku.id,
            sku_name="默认规格",
            sku_spec={},
            product_name=product.name,
            price=amount,
            quantity=1,
        )
    )
    db.commit()
    db.refresh(order)
    return order


def _other_user(db):
    u = User(username="someone_else", password_hash="x")
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


# --- 基本能力 ---


def test_tool_returns_own_orders(db, user):
    _make_order(db, user, "ORD-001")
    _make_order(db, user, "ORD-002", status=OrderStatus.SHIPPED)

    built = tools_module.build_tools(db, user)
    assert len(built) == 1, "应当只暴露一个工具"

    output = built[0].invoke({"status": "all"})
    assert "ORD-001" in output
    assert "ORD-002" in output
    assert "已发货" in output, "状态必须是中文，不能把枚举值喂给模型"


def test_tool_filters_by_status(db, user):
    _make_order(db, user, "ORD-PAID", status=OrderStatus.PAID)
    _make_order(db, user, "ORD-SHIPPED", status=OrderStatus.SHIPPED)

    output = tools_module.build_tools(db, user)[0].invoke({"status": "shipped"})
    assert "ORD-SHIPPED" in output
    assert "ORD-PAID" not in output


def test_tool_reports_empty_result(db, user):
    output = tools_module.build_tools(db, user)[0].invoke({"status": "all"})
    assert "没有任何订单" in output


# --- 越权（这是这套工具最重要的一条） ---


def test_tool_never_returns_other_users_orders(db, user):
    """别人下的单，工具必须一无所知。

    这条是「身份闭包注入」的直接验收：如果哪天有人把 user_id 改成模型参数，
    模型传一个别人的 id 就能读出别人的订单，这条用例会红。
    """
    other = _other_user(db)
    _make_order(db, other, "ORD-SECRET")

    output = tools_module.build_tools(db, user)[0].invoke({"status": "all"})
    assert "ORD-SECRET" not in output, "越权：查到了别人的订单"
    assert "没有任何订单" in output


def test_tool_signature_has_no_user_parameter(db, user):
    """工具的参数表里不能出现任何身份字段——让模型「没有能力」传，而不是「被要求别传」。"""
    built = tools_module.build_tools(db, user)
    schema = built[0].args_schema.model_json_schema()
    props = set(schema.get("properties", {}))
    assert props <= {"status"}, f"工具参数里混进了身份字段: {props}"


def test_anonymous_user_gets_no_tools(db, user):
    """未登录用户没有工具，等于没有能力查任何人的订单。"""
    assert tools_module.build_tools(db, None) == []


# --- 降级 ---


def test_tool_error_is_swallowed_into_text(db, user, monkeypatch):
    """service 层炸了，工具要返回可读文本，而不是把异常抛给 SSE。"""

    def boom(*_args, **_kwargs):
        raise RuntimeError("数据库挂了")

    monkeypatch.setattr(tools_module.order_service, "get_user_orders", boom)

    output = tools_module.build_tools(db, user)[0].invoke({"status": "all"})
    assert "查询失败" in output


def test_invalid_status_is_swallowed_into_text(db, user):
    """非法 status 会被 service 抛成 HTTPException，工具同样要兜住。"""
    output = tools_module.build_tools(db, user)[0].invoke({"status": "not-a-status"})
    assert "查询失败" in output


def test_execute_tool_calls_returns_empty_without_calls(db, user):
    built = tools_module.build_tools(db, user)
    assert tools_module.execute_tool_calls(built, []) == ""
    assert tools_module.execute_tool_calls([], [{"name": "query_my_orders"}]) == ""


def test_execute_tool_calls_formats_result(db, user):
    _make_order(db, user, "ORD-FMT")
    built = tools_module.build_tools(db, user)

    text = tools_module.execute_tool_calls(
        built, [{"name": "query_my_orders", "args": {"status": "all"}}]
    )
    assert "ORD-FMT" in text
    assert "query_my_orders" in text, "结果要带来源标记，模型才知道这段数据是什么"


def test_execute_tool_calls_ignores_unknown_tool(db, user):
    built = tools_module.build_tools(db, user)
    assert tools_module.execute_tool_calls(built, [{"name": "drop_table"}]) == ""


# --- 不阻塞事件循环 ---


def test_tool_execution_runs_off_event_loop(monkeypatch, db, user):
    """决策轮与工具执行都必须是同步阻塞调用，必须走线程池。

    判据与 test_rag_streaming.py 一致：跑「慢工具 + 心跳协程」，
    如果有人在协程里直接同步调用，心跳次数会掉下来。
    """
    from app.ai import rag

    import time

    def slow_tool(_args):
        time.sleep(0.25)
        return "慢查询结果"

    class _Decision:
        tool_calls = [{"name": "query_my_orders", "args": {"status": "all"}}]
        content = ""

    class _StubLLM:
        def bind_tools(self, _tools):
            return self

        def invoke(self, _messages):
            return _Decision()

        async def astream(self, _prompt):
            class _Chunk:
                content = "好的"
                usage_metadata = None

            yield _Chunk()

    monkeypatch.setattr(rag, "_rewrite_query", lambda q, h, t=None: q)
    monkeypatch.setattr(rag, "retrieve", lambda _q, k=3, mode=None: [])
    monkeypatch.setattr(rag.product_service, "search_products", lambda *a, **k: [])
    monkeypatch.setattr(rag, "get_llm", lambda **kw: _StubLLM())
    monkeypatch.setattr(
        rag,
        "execute_tool_calls",
        lambda _tools, _calls: slow_tool(_calls),
    )
    # 给一个假工具占位，让 _decide_tools 真正走进「有工具」的分支，
    # 从而触发 execute_tool_calls。
    monkeypatch.setattr(
        rag,
        "build_tools",
        lambda _db, _user: [type("T", (), {"name": "query_my_orders"})()],
    )

    async def scenario():
        beats = 0
        stop = asyncio.Event()

        async def heartbeat():
            nonlocal beats
            while not stop.is_set():
                beats += 1
                await asyncio.sleep(0.01)

        task = asyncio.create_task(heartbeat())
        async for _event in rag.generate_stream(db, "sess", "我的订单呢", None, user):
            pass
        stop.set()
        await task
        return beats

    beats = asyncio.run(scenario())
    assert beats >= 15, f"工具执行阻塞了事件循环（心跳只有 {beats} 次）"
