"""ttft 对比探针：加了工具链之后，首 token 到底慢了多少。

这是整个可行性验证里**唯一**真正重要的问题。改造前每轮问答是一条直线：
改写 → 检索 → 生成。改造后订单类问题多了一次决策轮往返。

如果这个数字劣化到用户能感知，那再漂亮的功能也不该合入——因为 README 里
「用户感知的是首 token 而不是总耗时」这句话是我自己写进面试问答的。

用法（backend 目录）：

    python -m scripts.ttft_probe
"""

import asyncio
import statistics
import sys
import time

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

# 政策类问题：改造前后走的**同一条**路径，ttft 不应有可测差异。
POLICY_QUESTIONS = [
    "退货要几天才能到账",
    "满多少钱包邮",
    "电子产品保修多久",
]

# 订单类问题：改造后多一次决策轮，ttft 必然变长，这里是要量化它。
ORDER_QUESTIONS = [
    "我的订单到哪了",
    "我买的东西发货了吗",
]


def _seed():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine, autoflush=False)()
    user = User(username="ttft", password_hash="x")
    db.add(user)
    db.flush()
    product = Product(
        name="测试商品", price=199, stock=10, images=[],
        status=ProductStatus.ON, sales=0,
    )
    db.add(product)
    db.flush()
    sku = ProductSku(product_id=product.id, name="默认规格", specs={}, price=199, stock=10)
    db.add(sku)
    db.flush()
    order = Order(
        user_id=user.id, order_no="TTFT-001", total_amount=199,
        status=OrderStatus.SHIPPED,
        address_snapshot={"receiver": "张三", "province": "广东省", "city": "深圳市"},
    )
    db.add(order)
    db.flush()
    db.add(
        OrderItem(
            order_id=order.id, product_id=product.id, sku_id=sku.id,
            sku_name="默认规格", sku_spec={}, product_name="测试商品",
            price=199, quantity=1,
        )
    )
    db.commit()
    db.refresh(user)
    return db, user


async def _measure(db, question, user):
    """跑一轮真实的 generate_stream，返回 (ttft_ms, total_ms, tool_calls)。"""
    trace = rag.ChatTrace()
    started = time.perf_counter()
    first_token = None
    async for event in rag.generate_stream(db, f"sess-{time.time()}", question, trace, user):
        if event.text and first_token is None:
            first_token = time.perf_counter()
    total = (time.perf_counter() - started) * 1000
    ttft = (first_token - started) * 1000 if first_token else float("nan")
    return ttft, total, trace.tool_calls


async def main() -> int:
    if not settings.deepseek_api_key or settings.deepseek_api_key.startswith("your-"):
        print("未配置 DEEPSEEK_API_KEY，跳过")
        return 2

    db, user = _seed()

    # 预热：第一次检索要加载 BGE 模型（7~9 秒），那属于冷启动，
    # 混进对比里会掩盖真实差异。先空跑一次把它排除掉。
    print("预热模型与检索链路...")
    await _measure(db, "退货要几天才能到账", user)
    print("预热完成\n")

    print(f"模型: {settings.deepseek_model}  检索模式: {settings.rag_retrieval_mode}")
    rounds = 3
    print(f"每个问题跑 {rounds} 轮取中位数（网络抖动大，单次不可信）\n")

    async def medians(questions, with_user):
        out = {}
        for question in questions:
            samples = []
            for _ in range(rounds):
                ttft, _total, tools = await _measure(
                    db, question, user if with_user else None
                )
                if ttft == ttft:  # 过滤 nan
                    samples.append(ttft)
            if samples:
                out[question] = statistics.median(samples)
        return out

    print(f"{'问题':<24}{'有工具':>10}{'无工具':>10}{'差值':>10}")
    print("-" * 56)

    # 政策类：工具不该有任何影响（闸门直接挡掉，不产生决策轮）
    policy_on = await medians(POLICY_QUESTIONS, True)
    policy_off = await medians(POLICY_QUESTIONS, False)
    for question in POLICY_QUESTIONS:
        on, off = policy_on.get(question), policy_off.get(question)
        if on and off:
            print(f"{question:<24}{on:>10.0f}{off:>10.0f}{on - off:>+10.0f}")

    # 订单类：改造后必然多一次决策轮，这里量化它
    order_on = await medians(ORDER_QUESTIONS, True)
    order_off = await medians(ORDER_QUESTIONS, False)
    for question in ORDER_QUESTIONS:
        on, off = order_on.get(question), order_off.get(question)
        if on and off:
            print(f"{question:<24}{on:>10.0f}{off:>10.0f}{on - off:>+10.0f}")

    print()
    print("--- 汇总 ---")
    if policy_on and policy_off:
        p_on = statistics.median(policy_on.values())
        p_off = statistics.median(policy_off.values())
        print(f"政策类 ttft:  {p_on:.0f} ms vs {p_off:.0f} ms  ({p_on - p_off:+.0f} ms)")
        print("             ^ 这一行应当基本为零——闸门没放过去的提问，一行代码都没多跑")
    if order_on and order_off:
        o_on = statistics.median(order_on.values())
        o_off = statistics.median(order_off.values())
        print(f"订单类 ttft:  {o_on:.0f} ms vs {o_off:.0f} ms  ({o_on - o_off:+.0f} ms,"
              f" {(o_on / o_off - 1) * 100:+.0f}%)")
        print("             ^ 这是工具链的真实代价：一次决策轮往返")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
