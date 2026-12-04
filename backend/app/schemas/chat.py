from datetime import datetime

from pydantic import BaseModel, field_validator


class ChatRequest(BaseModel):
    session_id: str
    message: str


class ChatMessageOut(BaseModel):
    id: int
    role: str
    content: str
    created_at: str

    class Config:
        from_attributes = True

    @field_validator("created_at", mode="before")
    @classmethod
    def coerce_created_at(cls, v):
        if isinstance(v, datetime):
            return v.isoformat()
        return str(v) if v else ""


class ChatSessionOut(BaseModel):
    """历史会话列表项。

    刻意**不带**完整消息内容：列表只负责让用户认出「哪个会话」，
    点进去才拉消息。把几十条会话的全部消息塞进列表响应，既慢又浪费流量。
    """

    id: str
    title: str
    # 最后一条消息的预览，用于辨认会话
    preview: str = ""
    message_count: int = 0
    updated_at: str

    @field_validator("updated_at", mode="before")
    @classmethod
    def coerce_updated_at(cls, v):
        if isinstance(v, datetime):
            return v.isoformat()
        return str(v) if v else ""
