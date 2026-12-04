"""AI 客服的工具层：让模型能「查」而不只是「说」。

**为什么需要这一层**：改造前客服是一条单向管道（改写 → 检索 → 拼 prompt → 生成），
模型只能读到知识库里的静态文本。用户问「我的订单到哪了」，它只能翻出一篇讲配送
时效的文档回一句「请提供订单号」——而订单号它本来就有条件自己查。

**设计约束（三条，都是刻意定的）**：

1. **身份由闭包注入，不进模型参数。**
   工具签名里**没有** ``user_id`` 参数，用户 id 在 ``build_tools`` 里被闭包捕获。
   如果让模型传身份，prompt 注入就可以诱导它传别人的 id——这是这类系统最经典的
   一个洞，而且用测试很难守住。让模型「没有能力」传，比让它「被要求不要传」可靠。

2. **工具只读，不写。**
   退款、取消、支付这类写操作**不进工具**：SSE 流里执行写操作失败后没有回滚路径，
   而且用户看不见「AI 替你退了款」。这些操作留在页面上，由用户自己点。

3. **失败一律转成结构化文本，不抛异常。**
   工具抛异常会炸掉整条 SSE。这里统一 ``try/except`` 后返回一句«查询失败»，
   让模型自己把失败说给用户听——和 ``rag._rewrite_query`` 的降级是同一个模式。
"""

import logging
from typing import List

from langchain_core.tools import tool
from sqlalchemy.orm import Session

from app.core.metrics import tool_call_total
from app.models.order import OrderStatus
from app.services import order_service

logger = logging.getLogger(__name__)


# 订单状态 → 给模型看的中文。不要把 ``OrderStatus`` 的枚举值直接喂给模型：
# 「refunding」对中文用户没有任何可读性，而且模型很可能自作主张翻译错。
_STATUS_LABEL = {
    OrderStatus.PENDING_PAY: "待支付",
    OrderStatus.PAID: "已支付，待发货",
    OrderStatus.SHIPPED: "已发货",
    OrderStatus.COMPLETED: "已完成",
    OrderStatus.CANCELLED: "已取消",
    OrderStatus.REFUNDING: "退款审核中",
    OrderStatus.REFUNDED: "已退款",
}

# 每次最多回几条订单。给多了模型会被细节淹没，而且 token 成本是用户的钱。
_MAX_ORDERS = 5


def _format_order(order) -> str:
    """把一条订单压成一段紧凑文本。字段取舍按「用户会问什么」来定。"""
    status = _STATUS_LABEL.get(order.status, str(order.status))
    created = order.created_at.strftime("%Y-%m-%d") if order.created_at else "未知"
    parts = [
        f"订单号 {order.order_no}｜状态：{status}｜金额 ¥{order.total_amount}｜下单日 {created}"
    ]
    if order.items:
        names = [f"{item.product_name}（{item.sku_name}）×{item.quantity}" for item in order.items]
        parts.append("商品：" + "、".join(names[:5]))
    if order.address_snapshot:
        addr = order.address_snapshot or {}
        receiver = addr.get("receiver") or ""
        city = "".join(
            str(addr.get(key) or "") for key in ("province", "city", "district")
        )
        if receiver or city:
            parts.append(f"收货人：{receiver}｜地址：{city}")
    return "；".join(parts)


def build_tools(db: Session, user) -> List:
    """为**当前这一次请求**构造工具列表，身份绑定在这里。

    每次请求重新构造而不是做成全局单例：工具持有 ``db`` 和 ``user``，
    缓成单例会把第一个用户的身份带给后面所有人——这是很隐蔽的越权。
    未登录用户返回空列表，等于「没有能力查订单」。
    """
    if user is None:
        return []

    @tool
    def query_my_orders(status: str = "all") -> str:
        """查询当前用户的订单列表，只返回该用户自己的订单。

        当用户询问自己的订单状态、订单列表、是否发货、退款进度时使用。
        与商城政策（如退货规则、运费标准）无关的问题不要使用本工具。

        Args:
            status: 可选的状态过滤，取值 all / pending_pay / paid / shipped /
                completed / cancelled / refunding / refunded。默认 all。
        """
        try:
            status_filter = None if status in ("", "all") else status
            result = order_service.get_user_orders(
                db, user, page=1, page_size=_MAX_ORDERS, status_filter=status_filter
            )
        except Exception:
            # 包含「非法 status」这类由 service 抛出的 HTTPException。
            # 对模型来说它只需要知道「查不了」，不需要知道 HTTP 码。
            logger.warning("AI 工具 query_my_orders 执行失败", exc_info=True)
            tool_call_total.labels(tool_name="query_my_orders", result="error").inc()
            return "订单查询失败，请稍后重试，或前往「我的订单」页面查看。"

        items = result.get("items") or []
        if not items:
            tool_call_total.labels(tool_name="query_my_orders", result="empty").inc()
            if status_filter:
                return f"该用户没有状态为 {status_filter} 的订单。"
            return "该用户目前没有任何订单。"

        tool_call_total.labels(tool_name="query_my_orders", result="ok").inc()
        lines = [_format_order(order) for order in items]
        total = result.get("total") or len(items)
        header = f"共 {total} 条订单" + (
            f"，以下是最新的 {len(items)} 条：" if total > len(items) else "："
        )
        return header + "\n" + "\n".join(lines)

    return [query_my_orders]


def execute_tool_calls(tools: List, tool_calls: List[dict]) -> str:
    """执行模型发起的工具调用，把结果拼成一段可供 prompt 使用的文本。

    只取**第一个**调用：当前只有一个工具，多个调用没有意义；等工具变多再改。
    任何异常都在这里吞掉并转成文本——工具层不该有能力炸掉 SSE。
    """
    if not tools or not tool_calls:
        return ""

    by_name = {item.name: item for item in tools}
    blocks: List[str] = []
    for call in tool_calls[:1]:
        name = call.get("name")
        target = by_name.get(name)
        if target is None:
            continue
        args = call.get("args") or {}
        try:
            output = target.invoke(args)
        except Exception:
            logger.warning("AI 工具 %s 调用异常", name, exc_info=True)
            tool_call_total.labels(tool_name=name, result="error").inc()
            output = "查询失败，请稍后重试。"
        blocks.append(f"【{name} 查询结果】\n{output}")
    return "\n\n".join(blocks)
