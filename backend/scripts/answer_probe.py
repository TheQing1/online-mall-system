"""端到端验证：模型**有没有真的用**注入的订单数据回答。

前面测的都是组件（闸门准不准、注入内容对不对），但都没回答最关键的一问：
模型看到 ``【用户订单查询结果】`` 之后，是照着说，还是继续答「请提供订单号」？

这一环只能用真实模型验证——它恰恰是最容易出问题的地方：prompt 里多了一段
陌生上下文，模型可能完全忽略它（尤其当知识库也召回了相关内容时，
模型会倾向于走它更熟悉的那条）。

用法（backend 目录）：

    python -m scripts.answer_probe
"""

import asyncio
import sys

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import models  # noqa: F401
from app.ai import rag
from app.core.config import settings
from app.models.base import Base
from app.models.order import Order, OrderItem, OrderStatus
from app.models.product import Product, ProductStatus
from app.models.sku import ProductSku
from app.models.user import User

# (问题, 回答里必须出现的字符串, 说明)
CASES = [
    ("我的订单到哪了", "ORD-E2E-001", "必须提到真实订单号"),
    ("我的订单到哪了", "已发货", "必须说出真实状态"),
    ("我最近买了什么", "罗技", "必须说出真实的商品名"),
    ("我的退款处理得怎么样了", "退款审核中", "必须说出退款状态"),
    ("退货要几天才能到账", "3-5", "政策问题应走知识库，答出退回到账天数"),
]

# 模型说这些话，说明它**没有**用上注入的数据（退化成改造前的行为）
DEGRADED_MARKERS = ("请提供订单号", "请提供您的订单号", "订单号是多少", "无法查询")


def _seed():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine, autoflush=False)()
    user = User(username="e2e", password_hash="x")
    db.add(user)
    db.flush()

    specs = [
        ("ORD-E2E-001", OrderStatus.SHIPPED, "罗技 MX Master 3S 鼠标", 699),
        ("ORD-E2E-002", OrderStatus.REFUNDING, "机械键盘", 459),
    ]
    for order_no, status, product_name, price in specs:
        product = Product(
            name=product_name, price=price, stock=10, images=[],
            status=ProductStatus.ON, sales=0,
        )
        db.add(product)
        db.flush()
        sku = ProductSku(
            product_id=product.id, name="默认规格", specs={}, price=price, stock=10
        )
        db.add(sku)
        db.flush()
        order = Order(
            user_id=user.id, order_no=order_no, total_amount=price, status=status,
            address_snapshot={"receiver": "张三", "province": "广东省", "city": "深圳市"},
        )
        db.add(order)
        db.flush()
        db.add(
            OrderItem(
                order_id=order.id, product_id=product.id, sku_id=sku.id,
                sku_name="默认规格", sku_spec={}, product_name=product_name,
                price=price, quantity=1,
            )
        )
    db.commit()
    db.refresh(user)
    return db, user


async def _ask(db, question, user):
    """跑一轮真实问答，返回 (回答全文, trace)。"""
    trace = rag.ChatTrace()
    parts = []
    async for event in rag.generate_stream(
        db, f"e2e-{id(question)}", question, trace, user
    ):
        if event.text:
            parts.append(event.text)
    return "".join(parts), trace


async def main() -> int:
    if not settings.deepseek_api_key or settings.deepseek_api_key.startswith("your-"):
        print("未配置 DEEPSEEK_API_KEY，跳过")
        return 2

    db, user = _seed()

    print("预热检索链路...")
    await _ask(db, "你好", user)
    print("预热完成\n")

    passed = 0
    for question, expected, note in CASES:
        answer, trace = await _ask(db, question, user)
        hit = expected in answer
        degraded = any(marker in answer for marker in DEGRADED_MARKERS)
        ok = hit and not degraded
        passed += ok

        mark = "PASS" if ok else "FAIL"
        print(f"[{mark}] {question}")
        print(f"       期望包含「{expected}」（{note}）")
        print(f"       工具: {trace.tool_calls or '未调用'}  ttft {trace.ttft_ms:.0f}ms")
        print(f"       回答: {answer.strip()[:150]}")
        if degraded:
            print("       ⚠ 出现降级话术，说明模型没有用注入数据")
        print()

    total = len(CASES)
    print(f"端到端通过: {passed}/{total} = {passed / total:.0%}")

    # 额外验证：政策类问题不该混进订单信息
    print("\n--- 反向验证：政策问题不能冒出订单号 ---")
    answer, trace = await _ask(db, "满多少钱包邮", user)
    leaked = "ORD-E2E" in answer
    print(f"  工具调用: {trace.tool_calls or '未调用'}")
    print(f"  回答: {answer.strip()[:150]}")
    print(f"  {'✗ 泄漏了订单信息' if leaked else '✓ 没有泄漏'}")
    return 0 if passed == total and not leaked else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
