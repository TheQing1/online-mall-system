from datetime import datetime
from typing import List, Optional

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from app.models.chat import ChatMessage, ChatSession


def get_accessible_session(
    db: Session,
    session_id: str,
    user=None,
    *,
    claim: bool = False,
) -> Optional[ChatSession]:
    """按 session_id 取会话，并校验调用方是否有权访问。

    会话归属规则：
    - 已绑定用户的会话（``user_id`` 非空）：只有该用户本人可以访问，否则 403；
    - 匿名会话（``user_id`` 为空）：AI 客服允许未登录使用，因此仅靠 UUID 的
      不可猜测性保护；登录用户访问时会把会话「认领」到自己名下（``claim=True``），
      这样先匿名聊天再登录时历史不会丢失。

    返回 ``None`` 表示会话不存在（调用方应返回 404）。
    """
    session = db.query(ChatSession).filter(ChatSession.id == session_id).first()
    if session is None:
        return None

    if session.user_id is None:
        if claim and user is not None:
            session.user_id = user.id
            db.commit()
            db.refresh(session)
        return session

    if user is not None and session.user_id == user.id:
        return session

    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN, detail="无权访问该会话"
    )


def get_or_create_session(db: Session, session_id: str, user=None) -> ChatSession:
    session = get_accessible_session(db, session_id, user, claim=True)
    if session is not None:
        return session
    session = ChatSession(
        id=session_id,
        user_id=user.id if user else None,
        title="新会话",
    )
    db.add(session)
    db.commit()
    db.refresh(session)
    return session


def get_history(db: Session, session_id: str, limit: int = 8) -> List[ChatMessage]:
    # created_at 只到秒，同一秒内的消息顺序不确定，用 id 兜底保证稳定
    return (
        db.query(ChatMessage)
        .filter(ChatMessage.session_id == session_id)
        .order_by(ChatMessage.created_at.desc(), ChatMessage.id.desc())
        .limit(limit)
        .all()[::-1]
    )


def get_history_text(db: Session, session_id: str, limit: int = 6) -> str:
    messages = get_history(db, session_id, limit)
    lines = []
    for msg in messages:
        role = "用户" if msg.role == "user" else "客服"
        lines.append(f"{role}: {msg.content[:300]}")
    return "\n".join(lines)


def list_messages(
    db: Session, session_id: str, user=None, *, claim: bool = False
) -> Optional[List[ChatMessage]]:
    """列出会话消息；会话不存在返回 None，无权限抛 403。"""
    if get_accessible_session(db, session_id, user, claim=claim) is None:
        return None
    return (
        db.query(ChatMessage)
        .filter(ChatMessage.session_id == session_id)
        .order_by(ChatMessage.created_at.asc(), ChatMessage.id.asc())
        .all()
    )


def delete_session(
    db: Session, session_id: str, user=None, *, claim: bool = False
) -> bool:
    """删除会话；不存在返回 False，无权限抛 403。"""
    session = get_accessible_session(db, session_id, user, claim=claim)
    if session is None:
        return False
    db.delete(session)
    db.commit()
    return True


def add_message(
    db: Session, session_id: str, role: str, content: str, update_title=False
) -> ChatMessage:
    message = ChatMessage(session_id=session_id, role=role, content=content)
    db.add(message)
    session = db.query(ChatSession).filter(ChatSession.id == session_id).first()
    if session:
        session.updated_at = datetime.now()
    if update_title and content.strip():
        title = content.strip().replace("\n", " ")[:20]
        if session and (not session.title or session.title == "新会话"):
            session.title = title
    db.commit()
    return message


def list_user_sessions(db: Session, user) -> List[ChatSession]:
    return (
        db.query(ChatSession)
        .filter(ChatSession.user_id == user.id)
        .order_by(ChatSession.updated_at.desc())
        .all()
    )


def list_sessions_for_display(db: Session, user, limit: int = 50) -> List[dict]:
    """历史会话列表（带最后一条消息预览）。

    **为什么单独写一个、而不是让路由层拿 ORM 对象自己拼**：
    预览需要「每个会话的最后一条消息」。最直觉的写法是遍历会话再逐条查，
    那是 N+1：50 个会话就是 51 次查询。这里一次性把消息按会话取回来再归组。

    只返回**当前用户**的会话——未登录（user 为 None）返回空列表，
    因为匿名会话没有可归属的主体，列出来只会把别人的记录暴露给你
    （匿名会话仅靠 UUID 不可猜性保护，不该被枚举）。
    """
    if user is None:
        return []

    sessions = (
        db.query(ChatSession)
        .filter(ChatSession.user_id == user.id)
        # 稳定的次级排序：`updated_at` 在 MySQL 里是 DATETIME（秒精度），
        # 同一秒内建的多个会话用单列排序时顺序**不确定**——分页或刷新后
        # 列表会跳动，用户会觉得「我那个对话刚才还在第一位」。
        # 加 id 兜底让同秒内的顺序至少是确定的（UUID 不表意，但稳定即可）。
        .order_by(ChatSession.updated_at.desc(), ChatSession.id.desc())
        .limit(limit)
        .all()
    )
    if not sessions:
        return []

    session_ids = [s.id for s in sessions]
    # 一次取回这些会话的**全部**消息，按 (session_id, id) 排序后在内存里归组。
    # 取全部而不是每个会话取最后一条，是因为 MySQL 里「每组取最后一条」需要
    # 窗口函数或相关子查询，对这个小规模数据不值得；而且列表本身有 limit。
    rows = (
        db.query(ChatMessage)
        .filter(ChatMessage.session_id.in_(session_ids))
        .order_by(ChatMessage.session_id, ChatMessage.id)
        .all()
    )

    grouped: dict = {}
    for message in rows:
        grouped.setdefault(message.session_id, []).append(message)

    result = []
    for session in sessions:
        messages = grouped.get(session.id, [])
        last = messages[-1] if messages else None
        preview = ""
        if last is not None:
            preview = (last.content or "").strip().replace("\n", " ")[:80]
        result.append(
            {
                "id": session.id,
                "title": session.title or "新会话",
                "preview": preview,
                "message_count": len(messages),
                "updated_at": session.updated_at,
            }
        )
    return result
