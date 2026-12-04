"""确定性测量：注入订单上下文的真实成本（token 与耗时）。

不用真实模型：DeepSeek 的网络抖动（1~3 秒）远大于我们要测的差异，
用 ttft 去推「注入贵不贵」是测不准的。这里直接量两个确定性指标：
prompt 长了多少字符、查库花多少毫秒。
"""

import itertools
import time

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import models  # noqa: F401
from app.ai.prompts import CHAT_PROMPT
from app.ai.tools import build_tools, execute_tool_calls
from app.models.base import Base
from app.models.order import Order, OrderItem, OrderStatus
from app.models.product import Product, ProductStatus
from app.models.sku import ProductSku
from app.models.user import User

_seq = itertools.count()

engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
Base.metadata.create_all(engine)
db = sessionmaker(bind=engine, autoflush=False)()


def build_user(n_orders):
    uid = next(_seq)
    user = User(username=f"probe-{uid}", password_hash="x")
    db.add(user)
    db.flush()
    for index in range(n_orders):
        product = Product(
            name=f"商品{index}", price=199, stock=10, images=[],
            status=ProductStatus.ON, sales=0,
        )
        db.add(product)
        db.flush()
        sku = ProductSku(
            product_id=product.id, name="默认", specs={}, price=199, stock=10
        )
        db.add(sku)
        db.flush()
        order = Order(
            user_id=user.id,
            order_no=f"ORD-{uid}-{index:03d}",
            total_amount=199,
            status=OrderStatus.SHIPPED,
            address_snapshot={"receiver": "张三", "province": "广东省", "city": "深圳市"},
        )
        db.add(order)
        db.flush()
        db.add(
            OrderItem(
                order_id=order.id, product_id=product.id, sku_id=sku.id,
                sku_name="默认", sku_spec={}, product_name=product.name,
                price=199, quantity=1,
            )
        )
    db.commit()
    db.refresh(user)
    return user


def tool_context(user):
    return execute_tool_calls(
        build_tools(db, user), [{"name": "query_my_orders", "args": {"status": "all"}}]
    )


def prompt_text(tool_ctx):
    messages = CHAT_PROMPT.format_messages(
        context="暂无相关知识库信息",
        product_context="",
        tool_context=tool_ctx or "无（本轮未查询订单）",
        instruction="x",
        question="我的订单到哪了",
    )
    return "".join(str(message.content) for message in messages)


baseline = len(prompt_text(""))
print(f"{'订单数':>4}{'注入字符':>8}{'prompt字符':>10}{'增量':>8}{'约token':>8}")
for count in (0, 1, 3, 5):
    user = build_user(count)
    ctx = tool_context(user)
    length = len(prompt_text(ctx))
    print(f"{count:>4}{len(ctx):>8}{length:>10}{length - baseline:>8}{round((length - baseline) / 2):>8}")

user = build_user(5)
tools = build_tools(db, user)
samples = []
for _ in range(300):
    started = time.perf_counter()
    execute_tool_calls(tools, [{"name": "query_my_orders", "args": {"status": "all"}}])
    samples.append((time.perf_counter() - started) * 1000)
samples.sort()
print(
    f"\n查库+格式化: P50 {samples[150]:.2f}ms  "
    f"P95 {samples[285]:.2f}ms  P99 {samples[297]:.2f}ms"
)
