"""历史会话列表（GET /ai-chat/sessions）的用例。

这个接口是补上的新增能力：在此之前 ``chat_service.list_user_sessions``
写好了却没有任何路由调用它，于是「会话存在库里但用户看不到」，
而前端点「新对话」还会把当前会话**物理删除**（见 newConversation 的修复）。

这里守三件事：

1. **只列自己的**。这是一个「返回一个集合」的接口，最容易写成
   ``db.query(ChatSession).all()``——那样任何人登录后都能看到别人的对话。
2. **不枚举匿名会话**。匿名会话仅靠 UUID 不可猜性保护，不该出现在列表里。
3. **没有 N+1**。预览要取每个会话的最后一条消息，最直觉的写法是遍历再查。
"""

from app.models.chat import ChatMessage, ChatSession


def _login(client, username, password="pass1234"):
    res = client.post(
        "/api/v1/auth/login", json={"username": username, "password": password}
    )
    assert res.status_code == 200, res.text
    return {"Authorization": f"Bearer {res.json()['access_token']}"}


def _make_user(db, username):
    from app.core.security import hash_password
    from app.models.user import User

    user = User(username=username, password_hash=hash_password("pass1234"))
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def _make_session(db, owner, title, messages):
    session = ChatSession(
        id=f"sess-{title}-{owner.id if owner else 'anon'}",
        user_id=owner.id if owner else None,
        title=title,
    )
    db.add(session)
    db.flush()
    for index, (role, content) in enumerate(messages):
        db.add(ChatMessage(session_id=session.id, role=role, content=content))
    db.commit()
    return session


# --- 归属 ---


def test_list_only_returns_own_sessions(client, db):
    """**核心用例**：别人的会话一条都不能出现。"""
    alice = _make_user(db, "list_alice")
    bob = _make_user(db, "list_bob")
    _make_session(db, alice, "alice私密", [("user", "我的密码提示问题")])
    _make_session(db, bob, "bob私密", [("user", "鲍勃的私密内容")])

    headers = _login(client, "list_alice")
    res = client.get("/api/v1/ai-chat/sessions", headers=headers)

    assert res.status_code == 200, res.text
    titles = [item["title"] for item in res.json()]
    assert "alice私密" in titles
    assert "bob私密" not in titles, "越权：列表里出现了别人的会话"
    # 预览内容也不能泄漏
    assert "鲍勃" not in res.text


def test_list_excludes_anonymous_sessions(client, db):
    """匿名会话不该出现在任何人的列表里——它没有归属主体。"""
    alice = _make_user(db, "anon_alice")
    _make_session(db, None, "匿名会话", [("user", "未登录时聊的")])
    _make_session(db, alice, "alice会话", [("user", "登录后聊的")])

    headers = _login(client, "anon_alice")
    res = client.get("/api/v1/ai-chat/sessions", headers=headers)

    titles = [item["title"] for item in res.json()]
    assert "匿名会话" not in titles
    assert "alice会话" in titles


def test_list_returns_empty_for_anonymous_caller(client, db):
    """未登录拉列表应返回空数组，而不是 401。

    理由：AI 客服允许匿名使用。前端打开面板时无条件拉一次列表，
    如果这里返回 401，控制台会多一条报错，而 e2e 断言「控制台零报错」。
    """
    res = client.get("/api/v1/ai-chat/sessions")
    assert res.status_code == 200, res.text
    assert res.json() == []


# --- 内容 ---


def test_list_includes_preview_and_count(client, db):
    """列表项要带最后一条消息的预览与总条数，否则用户认不出是哪个会话。"""
    user = _make_user(db, "preview_user")
    _make_session(
        db,
        user,
        "退换货咨询",
        [("user", "怎么退货"), ("assistant", "在订单页点申请退款")],
    )

    headers = _login(client, "preview_user")
    res = client.get("/api/v1/ai-chat/sessions", headers=headers)

    item = next(i for i in res.json() if i["title"] == "退换货咨询")
    assert item["message_count"] == 2
    # 预览取的是**最后一条**（assistant 的那句），不是第一条
    assert "申请退款" in item["preview"]
    assert item["preview"] != "怎么退货"


def test_list_is_ordered_by_recent_activity(client, db):
    """最近聊过的排前面——用户找的是「我刚才那个对话」。

    这里**显式指定** updated_at，而不是靠 sleep 让数据库自己生成：
    MySQL 的 DATETIME 只到秒，两个会话在同一秒内创建时排序本来就该是任意的，
    用 sleep 去凑时间会让用例变成「赌时钟精度」。排序逻辑本身才是要测的东西。
    """
    from datetime import datetime, timedelta

    user = _make_user(db, "order_user")
    old = _make_session(db, user, "旧会话", [("user", "旧")])
    new = _make_session(db, user, "新会话", [("user", "新")])

    now = datetime.now()
    old.updated_at = now - timedelta(hours=2)
    new.updated_at = now
    db.commit()

    headers = _login(client, "order_user")
    res = client.get("/api/v1/ai-chat/sessions", headers=headers)

    titles = [item["title"] for item in res.json()]
    assert titles.index("新会话") < titles.index("旧会话")


def test_same_second_sessions_have_stable_order(client, db):
    """同一秒内创建的会话，两次请求的顺序必须一致。

    ``updated_at`` 是秒精度，同秒内单列排序在 SQL 层面是**未定义**的。
    没有次级排序键时，分页或刷新会让列表跳动，看起来像「对话消失又出现」。
    这条用例连查两次并断言顺序相同。
    """
    from datetime import datetime

    user = _make_user(db, "stable_user")
    for index in range(5):
        session = _make_session(db, user, f"同秒{index}", [("user", "x")])
        session.updated_at = datetime(2026, 1, 1, 12, 0, 0)
    db.commit()

    headers = _login(client, "stable_user")
    first = [i["id"] for i in client.get("/api/v1/ai-chat/sessions", headers=headers).json()]
    second = [i["id"] for i in client.get("/api/v1/ai-chat/sessions", headers=headers).json()]

    assert first == second, "同一批会话两次查询顺序不同，排序不稳定"
    assert len(first) == 5


def test_list_does_not_n_plus_one(client, db):
    """预览不能逐会话查一次。

    用 SQLAlchemy 的 `before_cursor_execute` 数 SQL 条数：造 10 个会话后，
    列表请求的查询数应当是个位数（会话 1 次 + 消息 1 次 + 用户/鉴权若干），
    而不是「1 + 10」。修复前最直觉的写法会让查询数随会话数线性增长。
    """
    from sqlalchemy import event

    user = _make_user(db, "nplus1_user")
    for index in range(10):
        _make_session(db, user, f"会话{index}", [("user", f"内容{index}")])

    headers = _login(client, "nplus1_user")

    statements = []
    engine = db.get_bind()

    def _count(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", _count)
    try:
        res = client.get("/api/v1/ai-chat/sessions", headers=headers)
    finally:
        event.remove(engine, "before_cursor_execute", _count)

    assert res.status_code == 200
    assert len(res.json()) == 10
    # 10 个会话 + 1 次消息查询 + 鉴权/用户查询，留一点余量；关键是远小于 1+10
    assert len(statements) < 10, (
        f"发生了 {len(statements)} 条 SQL，疑似 N+1：\n" + "\n".join(statements)
    )


# --- 删除 ---


def test_owner_can_delete_and_it_disappears_from_list(client, db):
    """删除后列表里也要消失，否则用户点了删除却还看得见。"""
    user = _make_user(db, "del_user")
    session = _make_session(db, user, "待删除", [("user", "临时")])

    headers = _login(client, "del_user")
    assert len(client.get("/api/v1/ai-chat/sessions", headers=headers).json()) == 1

    deleted = client.delete(f"/api/v1/ai-chat/sessions/{session.id}", headers=headers)
    assert deleted.status_code == 200

    assert client.get("/api/v1/ai-chat/sessions", headers=headers).json() == []
    assert db.query(ChatSession).filter(ChatSession.id == session.id).first() is None


def test_delete_removes_messages_too(client, db):
    """删会话要连带删消息，否则表里会留下一堆孤儿行。"""
    user = _make_user(db, "cascade_user")
    session = _make_session(
        db, user, "级联删除", [("user", "问"), ("assistant", "答")]
    )
    assert db.query(ChatMessage).filter(ChatMessage.session_id == session.id).count() == 2

    headers = _login(client, "cascade_user")
    client.delete(f"/api/v1/ai-chat/sessions/{session.id}", headers=headers)

    assert db.query(ChatMessage).filter(ChatMessage.session_id == session.id).count() == 0
