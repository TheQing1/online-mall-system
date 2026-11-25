"""真实 DeepSeek 工具调用可行性探针（不写库、不进 CI）。

目的只有一个：在真实模型上回答三个问题，这三个问题用假 LLM 永远测不出来。

1. DeepSeek 认不认 ``bind_tools``？返回的 ``tool_calls`` 结构长什么样？
2. 政策类问题**会不会**被误判成订单查询（假阳性的代价是每次多一轮往返 + 多一轮误报）？
3. 订单类问题**能不能**稳定命中，决策轮本身花多少毫秒？

用法（在 backend 目录）：

    python -m scripts.tool_probe

需要 ``backend/.env`` 里配好 DEEPSEEK_API_KEY。
"""

import asyncio
import sys
import time

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import models  # noqa: F401  建表需要所有模型都注册进来
from app.ai import rag
from app.ai.tools import build_tools
from app.core.config import settings
from app.models.base import Base
from app.models.order import Order, OrderItem, OrderStatus
from app.models.product import Product, ProductStatus
from app.models.sku import ProductSku
from app.models.user import User

# (问题, 期望是否调用工具)
CASES = [
    ("我的订单到哪了？", True),
    ("我买的东西发货了吗", True),
    ("我最近都买了些什么", True),
    ("我的退款处理得怎么样了", True),
    ("退货要几天才能到账", False),
    ("满多少钱包邮", False),
    ("电子产品保修多久", False),
    ("支持哪些支付方式", False),
    ("新疆能发货吗", False),
    ("你好", False),
]


def _seed():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False)
    db = factory()

    user = User(username="probe", password_hash="x")
    db.add(user)
    db.flush()

    for idx, status in enumerate(
        [OrderStatus.SHIPPED, OrderStatus.PAID, OrderStatus.REFUNDING], start=1
    ):
        product = Product(
            name=f"测试商品{idx}",
            price=199,
            stock=10,
            images=[],
            status=ProductStatus.ON,
            sales=0,
        )
        db.add(product)
        db.flush()
        sku = ProductSku(
            product_id=product.id, name="默认规格", specs={}, price=199, stock=10
        )
        db.add(sku)
        db.flush()
        order = Order(
            user_id=user.id,
            order_no=f"LIVE-2026-{idx:03d}",
            total_amount=199,
            status=status,
            address_snapshot={"receiver": "张三", "province": "广东省", "city": "深圳市"},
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
                price=199,
                quantity=1,
            )
        )
    db.commit()
    db.refresh(user)
    return db, user


async def main() -> int:
    if not settings.deepseek_api_key or settings.deepseek_api_key.startswith("your-"):
        print("未配置 DEEPSEEK_API_KEY，跳过")
        return 2

    db, user = _seed()
    tools = build_tools(db, user)
    print(f"工具数: {len(tools)}")
    schema = tools[0].args_schema.model_json_schema()
    print(f"工具参数: {sorted(schema.get('properties', {}))}")
    print(f"模型: {settings.deepseek_model}")
    print()

    # 直接用底层 llm 探一次，确认 bind_tools 在 DeepSeek 上真的可用
    llm = rag.get_llm(temperature=0).bind_tools(tools)
    print("--- bind_tools 可用性 ---")
    t0 = time.perf_counter()
    try:
        msg = await asyncio.to_thread(
            llm.invoke,
            rag.TOOL_DECISION_PROMPT.format_messages(history="", question="我的订单到哪了？"),
        )
        cost = (time.perf_counter() - t0) * 1000
        print(f"  成功，耗时 {cost:.0f} ms")
        print(f"  原始 tool_calls: {getattr(msg, 'tool_calls', None)}")
    except Exception as exc:
        print(f"  失败: {type(exc).__name__}: {exc}")
        return 3
    print()

    print("--- 决策准确率 ---")
    correct = 0
    latencies = []
    for question, should_call in CASES:
        trace = rag.ChatTrace()
        started = time.perf_counter()
        ctx, names = await rag._decide_tools(db, question, "", user, trace)
        elapsed = (time.perf_counter() - started) * 1000
        called = bool(names)
        ok = called == should_call
        correct += ok
        latencies.append(elapsed)
        mark = "OK " if ok else "MISS"
        print(
            f"  [{mark}] 期望{'调' if should_call else '不调'} 实际{'调' if called else '不调'}"
            f"  {elapsed:6.0f}ms  {question}"
        )
        if called and ctx:
            first = ctx.splitlines()[-1][:60]
            print(f"          -> {first}")

    total = len(CASES)
    print()
    latencies.sort()
    p50 = latencies[len(latencies) // 2]
    print(f"决策正确率: {correct}/{total} = {correct / total:.0%}")
    print(f"决策耗时: P50 {p50:.0f}ms  最大 {latencies[-1]:.0f}ms  最小 {latencies[0]:.0f}ms")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
