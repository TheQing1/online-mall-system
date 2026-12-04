import logging

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from app.ai.rag import ChatTrace, generate_stream
from app.core.database import get_db, get_session_factory
from app.core.deps import get_optional_user
from app.core.ratelimit import rate_limit
from app.models.user import User
from app.schemas.chat import ChatRequest, ChatMessageOut, ChatSessionOut
from app.schemas.common import MessageResponse
from app.services import chat_service

logger = logging.getLogger(__name__)

router = APIRouter()


class _StreamUser:
    """流式生成期间使用的轻量身份对象：只暴露 ``id``。

    工具层（app.ai.tools）只用到 ``user.id`` 做归属过滤，不需要完整的 ORM 实体。
    这样也顺带保证了工具**拿不到**用户的其他字段——减少了把敏感信息写进
    prompt 的可能性。
    """

    __slots__ = ("id",)

    def __init__(self, user_id: int):
        self.id = user_id


@router.post(
    "/chat",
    # AI 对话每轮都要花 LLM Token，限流既是防滥用也是控成本
    dependencies=[Depends(rate_limit("chat"))],
)
async def chat(
    request: ChatRequest,
    current_user: User = Depends(get_optional_user),
    db: Session = Depends(get_db),
    session_factory=Depends(get_session_factory),
):
    """AI 客服对话：SSE 流式返回。会话历史持久化，支持多轮。

    归属校验放在开流之前，这样越权访问得到的是正常的 403 状态码，
    而不是被塞进 SSE 流里的错误帧。
    """
    chat_service.get_or_create_session(db, request.session_id, current_user)

    # 只把 user_id 带进生成器，不带 ORM 实例。
    # 原因：event_stream 用的是自建 stream_db（见下方注释），而 current_user
    # 绑定在**请求作用域**的 db 上。流式响应期间请求会话会被回收，再访问
    # current_user.id 可能触发 DetachedInstanceError——表现为「AI 客服偶发 500」，
    # 且只有登录用户、只在长回答时复现。工具层只需要一个 user_id，给个轻量对象就够。
    stream_user = _StreamUser(current_user.id) if current_user is not None else None

    async def event_stream():
        # 刻意不用请求作用域的 db：流式响应会长期持有连接，客户端断连时
        # 依赖注入还可能并发关闭会话。这里在生成器内部自建自关。
        stream_db: Session = session_factory()
        trace = ChatTrace()
        try:
            chat_service.add_message(
                stream_db, request.session_id, "user", request.message, update_title=True
            )
            assistant_parts = []
            async for event in generate_stream(
                stream_db, request.session_id, request.message, trace, stream_user
            ):
                if event.text is not None:
                    assistant_parts.append(event.text)
                yield event.raw
            # SSE 结束标记
            yield "data: [DONE]\n\n"
            answer = "".join(assistant_parts)
            if answer:
                chat_service.add_message(
                    stream_db, request.session_id, "assistant", answer
                )
        except ValueError as exc:
            # 配置类错误（例如未设置 DEEPSEEK_API_KEY），提示对使用者有意义
            trace.error = "ValueError"
            yield f"data: [ERROR] {exc}\n\n"
            yield "data: [DONE]\n\n"
        except Exception:
            # 其他异常记日志，不把内部细节泄露给客户端
            trace.error = "Exception"
            logger.exception("AI 客服流式响应失败")
            yield "data: [ERROR] AI 服务暂时不可用，请稍后再试\n\n"
            yield "data: [DONE]\n\n"
        finally:
            # 一轮问答一条日志：把改写/检索/生成各阶段的数字串在同一行，
            # 排查「答得慢」「答非所问」时不用再去拼多条记录。
            # request_id 由日志 Filter 自动带上，可以据此捞出整条链路。
            logger.info(
                "AI 对话完成",
                extra={"session_id": request.session_id, **trace.as_log_fields()},
            )
            stream_db.close()

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/sessions", response_model=list[ChatSessionOut])
def list_sessions(
    current_user: User = Depends(get_optional_user),
    db: Session = Depends(get_db),
):
    """当前用户的历史会话列表。

    未登录返回空列表而不是 401：AI 客服本来就允许匿名使用，
    前端拉列表时不该因为「没登录」而弹一个错误。匿名会话没有归属主体，
    也无法枚举（仅靠 UUID 不可猜性保护）。
    """
    rows = chat_service.list_sessions_for_display(db, current_user)
    return [ChatSessionOut(**row) for row in rows]


@router.get("/sessions/{session_id}/messages", response_model=list[ChatMessageOut])
def list_messages(
    session_id: str,
    current_user: User = Depends(get_optional_user),
    db: Session = Depends(get_db),
):
    """会话历史。归属校验在 service 层：他人会话 403，会话不存在 404。"""
    messages = chat_service.list_messages(
        db, session_id, current_user, claim=True
    )
    if messages is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="会话不存在")
    return messages


@router.delete("/sessions/{session_id}")
def delete_session(
    session_id: str,
    current_user: User = Depends(get_optional_user),
    db: Session = Depends(get_db),
):
    ok = chat_service.delete_session(db, session_id, current_user, claim=True)
    if not ok:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="会话不存在")
    return MessageResponse(message="已删除会话")
