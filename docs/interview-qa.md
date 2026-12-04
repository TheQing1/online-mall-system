# AI 智能客服商城 —— 面试问答（与代码同步）

> 配套项目：基于 LangChain + RAG + DeepSeek 的 B2C 在线商城
> 技术栈：Vue3 + Element Plus + Vite + Pinia / FastAPI + SQLAlchemy 2.0 + Pydantic v2 /
> MySQL 8.0 / ChromaDB / LangChain 0.3.x / BGE `bge-small-zh-v1.5`（本地）/ DeepSeek / JWT + bcrypt /
> Alembic / Docker Compose + Nginx / pytest（165 个用例，含真实 MySQL、Redis 与真实向量模型）

> ⚠️ **本文档的每一条回答都对照当前代码校验过。**
> 如果你改动了实现（例如换了向量库、调整了 `k` 或阈值、加了限流），
> 请同步改这里，否则会出现「照着背却把自己的项目说错」的情况——上一版就踩过这个坑。

---

## 一、项目介绍与架构

### 1. 介绍一下这个项目

一个综合 B2C 在线商城，特色是内置了基于 LangChain + RAG 的 AI 智能客服。三个端：

- **商城前台**（Vue3，:5173）：商品浏览/搜索（含输入即补全）/筛选、多规格 SKU 加购、下单、页面化收银台、订单与退款、收藏、地址、AI 客服；
- **管理后台**（Vue3，:5174，生产构建到 `/admin/`）：数据看板、商品与 SKU、分类、订单与退款审核、用户、Banner、知识库、RAG 评测；
- **后端**（FastAPI，:8000）：REST + SSE。

数据层：MySQL 存业务数据，ChromaDB 存知识向量，本地 BGE 做向量化，DeepSeek 做生成。

### 2. 整体架构

```
商城前台(5173)   管理后台(5174, /admin/)
      \              /
       FastAPI :8000  (REST + SSE)
      /      |       \            \
  MySQL   ChromaDB   DeepSeek API  Redis
 (14 张表) (向量库)   (生成)     (缓存/限流/锁)
              ^                       ^
        本地 BGE Embedding        worker 进程(定时关单)
```

- 前后端分离：前端可静态托管，后端无状态、可水平扩展；
- 商城与后台分离：两个独立 Vite 工程，Token 分开存（`token` / `admin_token`），路由守卫独立；
- 后端分层：`api`（路由）→ `services`（业务）→ `models`（ORM），`schemas` 做入参/出参校验，`ai` 收敛 RAG 相关代码。

### 3. 为什么选 FastAPI

- ASGI + 原生 async，和 LLM 流式输出（SSE）天然契合；
- Pydantic v2 自动校验 + 自动生成 Swagger（`/docs`）；
- `Depends` 让认证、DB 会话这类横切逻辑干净复用；
- 对比：Django 太重且 ORM/Admin 耦合，Flask 偏同步、生态偏旧。

### 4. 后端怎么分层，为什么

`api/` 只做参数校验、调用 service、返回结果；`services/` 承载业务规则（下单、库存扣减、状态流转、索引同步）；`models/` 是 SQLAlchemy 模型；`schemas/` 是 DTO；`core/` 放配置、DB、安全、依赖、后台任务。

好处：接口薄、逻辑可复用（前台与后台共用 `order_service`）、可测试。**这也是能写出 165 个测试的前提**——业务逻辑不依赖 FastAPI 的请求对象。

### 5. 你的具体贡献

从零搭建前后端骨架、14 张表建模、全部后端 API、订单状态机与防超卖、RAG 链路与评测、Docker Compose 部署、pytest 测试与 CI。

---

## 二、数据库与后端细节

### 6. 表怎么设计的

**14 张表**：

| 分组 | 表 |
|---|---|
| 用户 | `users`、`addresses`、`favorites` |
| 商品 | `categories`、`products`、`product_skus` |
| 交易 | `cart_items`、`orders`、`order_items` |
| 运营 | `banners` |
| AI | `knowledge_docs`、`chat_sessions`、`chat_messages`、`eval_test_cases` |

关键约束与选择：

- 金额统一 `DECIMAL(10,2)`，**不用 float**；
- `product_skus` 唯一 `(product_id, name)`；`cart_items` 唯一 `(user_id, sku_id)`；`favorites` 唯一 `(user_id, product_id)`；
- `orders.order_no` 唯一 + 索引；`chat_sessions.id` 用 UUID 字符串（前端生成，支持匿名会话）；
- 商品图片、地址快照、SKU 规格用 JSON 列。

### 7. 为什么订单里存快照

下单时把 `address_snapshot`（收货人/电话/省市区/详址）和订单项里的 `product_name`、`product_image`、`sku_name`、`sku_spec`、`price` 冗余保存。

用户之后改地址、改商品名、下架甚至改价，都不影响历史订单——订单是交易凭证，必须能还原下单那一刻的状态。这是电商的标准做法。

### 8. Session 怎么管理

`get_db` 依赖：请求进入创建 Session，`yield` 给路由，`finally` 里 `close()`。engine 配了 `pool_size=10`、`pool_recycle=3600`。

**一个例外**：SSE 长连接**不用**请求作用域的 Session——流式响应会长时间持有连接，客户端断连时依赖注入还可能并发关闭它。所以 `ai_chat.py` 通过 `get_session_factory` 依赖拿到 Session 工厂，在生成器内部自建自关。用工厂（而不是直接 `SessionLocal()`）是为了测试能覆盖依赖注入。

### 9. 商品列表的搜索/筛选/排序/分页

- 搜索：**查询理解单独成层**（`app/services/search.py`），职责只有一件事——把「用户敲的字」
  和「文案里写的字」对齐。不对齐的来源分三类，各有对策：
  1. **形式差异**（空格、连字符、大小写、全角、容量单位 `512G`/`512GB`）→ 统一归一化管道：
     NFKC + 小写 + 抹掉空白/连字符，**查询侧和文案侧走同一个 `normalize()`**，
     所以 `mate60`、`Mate 60`、`Ｍａｔｅ６０` 都能命中「华为 Mate 60 Pro」；
  2. **分词差异** → jieba 把纯中文长词切开（「华为手机」→ 华为 + 手机），词间 AND；
  3. **用词差异**（「鞋子」vs「运动鞋」、「苹果」vs iPhone）→ 没有算法能推出来，
     只能靠**数据**：单独一张 `search_synonyms.py` 维护，加词只加一行。
  另有一条兜底：多词查询里只要有一个词不认识，AND 就会归零，此时退化为 OR 给出部分匹配
  （有完整匹配时绝不会混进部分匹配）。匹配字段含商品名、描述、分类名与 **SKU 名称**
  （所以按颜色/容量也能搜到）；默认按「名称命中数」排序，用户显式 `sort_by` 时以他为准。
  ORM 参数化天然防注入；
- 分类：支持二级，先查子分类 id 再 `IN`；
- 排序：`sort_by` 走**白名单**（created_at/price/sales/stock），防止任意字段排序；
- 分页：`offset/limit`，`page_size` 用 `Query(ge=1, le=100)` 限制上限；
- 关联加载：`selectinload(Product.skus)` 与 `selectinload(Product.category)`，避免 N+1（category 这处原来是漏的，审计时补上的）。

### 9b. 搜索自动补全（输入即提示）

**和检索共用查询理解，但排序目标完全不同**，所以刻意分成两个函数而不是一个：

| | `search()` 检索 | `suggest()` 补全 |
|---|---|---|
| 目标 | 找**全** | 帮用户**把词打完** |
| 排序 | 命中数 / 相关度 | 前缀命中 > 中段命中 > 同义词命中（三档 rank） |
| 候选量 | 全表匹配 | 只取最近更新的 200 条候选就够 |

同档 rank 内再按「类型加权（商品 < 分类 < SKU）+ 短词优先」。`GET /api/products/suggest?q=`
限流单独一档（默认 120 次/分钟，比其它接口宽——它是每敲一个字就可能发一次）。

两个坑值得讲：

1. **`/suggest` 必须注册在 `/{product_id}` 之前**。FastAPI 按注册顺序匹配，
   写在后面就会被当成路径参数抢走，然后因为「suggest 不是整数」返回 422。
   表现是「接口报错」而不是「结果不对」，很容易误判成参数类型问题。
2. **为去噪加的 `len(term) >= 2` 过滤是错的**：中文单字同义词（鞋/帽/袜/裤/裙）全被它
   过滤掉，「鞋子」直接 0 候选。**噪音该靠排序解决，不该靠过滤解决**——加上过滤会
   静默吃掉一整类合法查询，而且只在特定词上暴露。

前端（`components/SearchBox.vue`）：防抖 180ms、**请求序号防竞态**（慢响应不覆盖新结果）、
blur 延时 120ms 关闭以让点击生效、上下键 + Enter + Esc、高亮用「先切片再各自转义」
而不是拼接后整段 `v-html`（避免 XSS）。9 个后端用例 + 5 个 e2e（含「无匹配时给出提示而
不是空白下拉」和「Esc 关闭」）。

### 10. 图片上传

仅管理员可调 `POST /admin/upload`：校验扩展名白名单（jpg/jpeg/png/gif/webp）+ 大小 ≤2MB，文件名用 `uuid4().hex` 重命名（防路径穿越与覆盖），存本地 `static/products`，返回 URL 落库。

不足：只校验扩展名、不校验文件魔数；生产应换成 OSS/COS + CDN。

---

## 三、认证与安全

### 11. JWT 流程

1. 登录成功后用 `PyJWT` 签发 HS256 token，payload 是 `sub=user_id` + `exp`（默认 1440 分钟）；
   > 原先用 `python-jose`，因它 3.3.0 有 4 条 CVE 且承担全部认证，已迁移到 PyJWT 2.15.1。
   > `decode` 必须显式传 `algorithms=[...]`——这正是抵御算法混淆攻击的关键，
   > 不要图省事从 token 头里读算法。
2. 前端存 localStorage，axios 请求拦截器自动加 `Authorization: Bearer`；
3. 后端 `get_current_user`：`HTTPBearer` 取 token → 验签名/过期 → 查库确认用户存在且 `is_active`；
4. 401 时前端拦截器清 token 并跳登录页。

### 12. 密码怎么存

`bcrypt.hashpw + gensalt`，库里只存哈希，登录用 `checkpw` 校验。

两个坑：① bcrypt 只取前 72 字节，代码里显式 `encode()[:72]` 截断；② `passlib[bcrypt]` 与新版 bcrypt 库不兼容会直接报错，最后弃用 passlib、直接调用 bcrypt。

### 13. RBAC 怎么做的

`User.role` 枚举 `user/admin`。依赖链 `get_current_user`（认证）→ `get_current_admin`（校验 `role == ADMIN`，否则 403）。管理端路由统一挂 `Depends(get_current_admin)`。

前端守卫只是体验层，**真正的权限校验在服务端**——测试里有专门用例断言普通用户访问 `/api/v1/admin/**` 返回 403。

### 14. AI 客服为什么允许不登录（以及怎么防止越权）

用 `get_optional_user`：`HTTPBearer(auto_error=False)`，有合法 token 就解析出用户，没有就 `None`。

**会话归属规则**（`chat_service.get_accessible_session`）：

- 已绑定用户的会话：只有本人可访问，否则 **403**；
- 匿名会话（`user_id` 为空）：AI 客服允许未登录使用，因此**仅靠 UUID 不可猜测性保护**；登录用户首次访问会把会话「认领」到自己名下，这样先匿名聊天再登录不会丢历史；
- 会话不存在返回 **404**。

> 这是一个真实修过的漏洞：原实现把 `get_optional_user` 取到的用户直接丢掉（参数名甚至是 `_`），也不校验归属，导致**任何拿到 session_id 的人不带 token 就能读、能删别人的会话**。现在 `test_security.py` 里有 6 条针对会话归属的用例（跨用户读写 403、本人可读、不存在 404、匿名可读、登录认领）。

### 15. 做了哪些安全措施？还有哪些不足？

**已有**：JWT + bcrypt；RBAC 且测试覆盖 403；ORM 参数化防注入；Vue 默认转义 + 全项目零 `v-html`（无 XSS）；CORS 白名单；上传类型/大小校验 + uuid 重命名；会话归属校验；订单/地址/购物车均按 `user_id` 过滤（水平越权防护）。

**不足（主动讲，显得清楚）**：

- token 存 localStorage，有 XSS 窃取风险 → 应改 httpOnly Cookie + refresh token；
- 无接口限流（登录/下单/聊天）；
- 无 HTTPS（compose 里是 HTTP）；
- 匿名会话只靠 UUID 保密性，严格做法是签发受限的访客 token；
- 上传只校验扩展名，未校验魔数；图片存本地盘。

---

## 四、电商核心业务

### 16. 购物车怎么设计

`cart_items(user_id, product_id, sku_id, quantity)`，唯一约束 `(user_id, sku_id)`，同用户同 SKU 累加数量。

- 加购：商品必须上架，且**校验累加之后的总量**不超库存；
- 金额与数量只统计上架商品，`total_count` 与返回的 `items` 保持一致；
- 合计用 `Decimal` 计算，不用 float。

> 修过的 bug：原来只校验「本次加购数量」，stock=3 时加 2 再加 2 会得到 4 件；`total_count` 也把已下架的行算进去了。

### 17. 下单流程完整说一遍

1. 校验收货地址属于当前用户（否则 404）；
2. 购物车非空（否则 400）；
3. 逐项校验商品上架，并**原子扣减** SKU 与商品聚合库存（见 Q20），任一失败抛「库存不足」；
4. 生成订单号：`年月日 + uuid4().hex[:12].upper()`，`order_no` 唯一索引兜底；
5. 保存地址快照（JSON）；
6. 建 `Order`（`pending_pay`），`flush` 拿 id；
7. 建 `OrderItem`，写入商品名/图/规格/单价快照；
8. 清空购物车；
9. **一次性 `commit`**。

> **注意两件事**，别答错：
> - **销量在「支付成功」时才累加**，不是下单时；
> - 第 8 步的 `clear_cart` 必须 `commit=False`。原实现在 `create_order` 事务中途 `commit`，等于把「扣库存 + 建订单」提前落库了，之后任何异常 `rollback()` 都回滚不掉。这是个真实的事务原子性 bug。

### 18. 订单号为什么不用自增 id

自增 id 会暴露业务量、不可重排、跨表引用不直观。用「日期 + 随机 hex」，可读、可按时间排序、方便对账，唯一索引兜底。

### 19. 订单状态机

```
pending_pay --支付--> paid --发货--> shipped --确认收货--> completed
     |                  |             |
     +--取消(回补库存)    +-------------+--申请退款--> refunding --审核通过--> refunded
                                                          |
                                                    审核驳回 --> 回到原状态
```

- 用户只能取消 `pending_pay` 的订单，取消会回补库存；
- 管理员改状态**校验流转合法性**：`_ADMIN_ALLOWED_TRANSITIONS` 白名单（`pending_pay → {paid, cancelled}`、`paid → {shipped}`、`shipped → {completed}`），非法流转返回 400；
- 支付/确认收货/退款审核都在 `refunding` 态上做条件更新。

### 20. 怎么防库存超卖（重点题）

**没有用 check-then-act**，而是**一条带条件的原子 UPDATE**：

```sql
UPDATE product_skus SET stock = stock - :qty
 WHERE id = :sku_id AND stock >= :qty;
```

- 判断依据是 `rowcount`，为 0 说明库存不足，抛 400，整个事务回滚；
- SKU 与商品聚合库存都要扣，两者任一失败即回滚；
- 这样不需要额外加锁，也不需要重试循环——InnoDB 的行锁保证了 `stock >= qty` 的判断与扣减在同一语句里原子完成；
- 有**多线程并发下单**的 pytest 用例验证（`ThreadPoolExecutor(max_workers=8)`，每线程独立 Session）。

**同一个思路用在了订单状态流转上**（乐观并发控制）：

```sql
UPDATE orders SET status = 'paid', paid_at = NOW()
 WHERE id = :id AND status = 'pending_pay';
```

靠 `rowcount` 判断是否抢到。否则并发两次支付可能都读到 `pending_pay`，**销量被累加两次**；后台 30 秒轮询的自动关单任务也可能把刚支付成功的订单改成 `cancelled`。

**如果继续深入，可以补充**：悲观锁（`SELECT ... FOR UPDATE`，吞吐低）、Redis 原子预扣（秒杀场景，异步落库）。当前量级用条件更新最合适。

### 21. 金额计算注意什么

- DB 用 `DECIMAL(10,2)`，不丢精度；
- 订单总额**由后端按库中价格计算**，绝不信任前端传价；
- 购物车合计用 `Decimal`（不是 float + round）；
- 快照价存 DECIMAL，历史订单金额永远可还原。

### 22. 订单超时自动关单怎么做

`app/core/tasks.py` 在 FastAPI `lifespan` 启动一个 asyncio 后台任务，每 30 秒把 `pending_pay` 且创建超过 `ORDER_EXPIRE_MINUTES`（默认 30 分钟）的订单关掉并回补库存。

实现上是**逐单条件 UPDATE**，和用户支付抢同一行——抢不到就跳过（说明期间已被支付或取消）。这样不会出现「已支付却被关单」。测试覆盖了：能正常关单并回补库存、重复执行不会重复回补、已支付订单不受影响。

> 不足：多副本部署时每个实例都会跑这个循环；生产应改成分布式锁或独立的定时任务服务。

---

## 五、AI 智能客服（RAG）

### 23. 什么是 RAG，项目里怎么落地

RAG = 检索增强生成：先检索相关知识，再让模型基于检索结果回答，缓解「知识过期」和「幻觉」。

**离线**：管理员在后台维护知识文档 → `RecursiveCharacterTextSplitter` 切片（chunk 500 / overlap 50）→ 本地 BGE 向量化 → 存入 ChromaDB。文档增删改只重建**该文档**的向量。

**在线**：用户提问 → （多轮时）先做 Query 改写 → **混合检索**（向量召回 + BM25 召回，加权融合）取 top-3
→ 相关性得分 < 0.3 的丢弃 → 拼进 System Prompt → DeepSeek 流式生成 → SSE 推给前端。
无知识命中时退化为商品库检索并推送商品卡片。

检索统一收敛在 `app/ai/retriever.py`：`retrieve()` 返回 `(文档, 0~1 相关性得分)`，
得分刻意与 Chroma 的「余弦距离」相反（越大越相关），上层不必关心底下用的是哪种召回。
其中 `RAG_RERANK_ENABLED=true` 时，还会把召回的 10 条候选交给交叉编码器重排后再取 top-3
（默认关闭：要多下 1.1GB 模型，且每条问题多花约 0.6 秒 CPU 前向）。

### 24. 为什么选 ChromaDB

| 方案 | 部署 | 规模 | 结论 |
|---|---|---|---|
| ChromaDB | pip 安装、零配置、本地持久化 | 万级以内 | 本项目选择 |
| Milvus | 需 Docker/集群 | 亿级 | 过重 |
| FAISS | 库而非服务 | 灵活 | 持久化/管理弱 |
| Pinecone | 云托管 | 弹性 | 收费 |

按数据量和部署成本选最轻的，代码里封装在 `vectorstore` 模块，可替换。

### 25. Embedding 为什么本地部署 BGE

- DeepSeek 官方 API 只提供对话生成，不提供 embeddings；
- `BAAI/bge-small-zh-v1.5` 中文检索效果好、约 100MB、免费、无外网依赖（推理时）；
- 通过 ModelScope 下载（国内可用，HuggingFace 被墙）；
- `normalize_embeddings=True` + CPU 推理，Demo 场景够用。

### 26. chunk_size / overlap / separators 怎么定的

- 500 字符：接近一段中文说明的合适粒度，太小丢上下文，太大降低检索精度；
- overlap 50：防止关键信息恰好被切在两段之间（比如一句退换货规则）；
- separators 按 `\n\n → \n → 。 → ， → 空格 → ""` 优先级，尽量保持语义完整。

### 27. 怎么抑制幻觉

三重防线：① System Prompt 明确「只依据知识库回答，不得编造，没有就说无法回答并引导人工」；② 检索结果按相关性得分阈值过滤，没有相关上下文就不硬答；③ 无命中时改走商品库兜底 + 兜底话术。

### 28. 为什么用 SSE 而不是 WebSocket

场景是单向流：用户发一条 → AI 逐字返回，HTTP 流就够。SSE 基于普通 HTTP，`StreamingResponse` 即可实现，浏览器原生支持。

WebSocket 需要协议升级、连接池、心跳保活、断线重连，复杂度不划算。另外 Nginx 侧要关掉缓冲（`proxy_buffering off` + 响应头 `X-Accel-Buffering: no`），否则流式会失效。

### 29. 前端怎么消费 SSE

用 `fetch` 而不是 `EventSource`（因为要 POST，且要带 `Authorization` 头，EventSource 两者都不支持）：

- `fetch` POST → `response.body.getReader()`；
- `TextDecoder({ stream: true })` 按字节流解码，并用 residual buffer 处理跨 chunk 截断的**多字节中文**——这是最容易出乱码的地方；
- 按行分帧识别 `data:` 前缀，处理 `[DONE]` / `[ERROR]` 以及自定义的 `products` 事件（商品卡片）；
- 先插入空的 assistant 消息占位，逐字 append，实现打字机效果。

### 30. 知识库更新后向量索引怎么同步

**增量**，不是全量重建：文档增删改后调 `indexer.sync_knowledge_doc` → 先 `collection.delete(where={"id": doc_id})` 删掉该文档的旧切片，再用 ids `{doc_id}-{i}` 写入新切片。批量导入 `.md/.txt` 时逐篇走同一路径。

> 早期版本是 `shutil.rmtree` 整个 Chroma 目录后全量重建，文档一多就很慢。

### 31. 多轮对话怎么实现

会话历史存 `chat_sessions` / `chat_messages`（`session_id` 由前端生成，未登录也能持久化）。

每轮：取最近 6 条历史 → 若历史非空，先用 LLM 做一次 **Query 改写**（把「它多少钱」改写成「iPhone 15 Pro Max 多少钱」）→ 用改写后的 query 检索 → 生成。回答完成后把 assistant 消息也落库。

注意点：历史要截断（每条约 300 字、最多 6 条）以控制 token；生产上 memory 应按用户隔离并设成本上限。

### 32. RAG 效果怎么量化（**这是最能加分的一题**）

有 `tests/test_rag_quality.py`：加载**真实** `bge-small-zh-v1.5`，对 **22 篇**知识文档建索引，
跑 **51 条评测用例**，按**生产同款参数**（相关性下限 0.3 ≡ 原余弦距离 0.7、top-3）算召回。

**关键点：评测调用的是生产同一条代码路径**（`app.ai.retriever.retrieve()`），不是把检索逻辑再抄一份。
原先是后者，于是「评测通过」并不代表线上那条路径通过——任何对检索的改动都不会被评测覆盖。

**自建 51 条评测集，其中 31 条是口语化改写、与原文几乎没有字面重叠**，并刻意放了多组
近义干扰文档（配送说明 vs 偏远地区配送限制、如何申请退款 vs 订单取消规则）。
只用关键词重合就能全中的评测集是没有意义的。

实测结果（同一套评测集，唯一变量是检索策略）：

| 策略 | recall@1 | recall@3（生产取值） |
|---|---|---|
| 纯向量 | 84.3% | 94.1%（48/51） |
| **向量 + BM25 融合（当前默认）** | **90.2%** | **98.0%（50/51）** |
| 再加交叉编码器重排（`RAG_RERANK_ENABLED=true`） | **92.2%** | **100%（51/51）** |

重排是把 `(query, 文档)` 拼成一条序列送进 CrossEncoder，让两者在注意力层里交互——
召回用的双塔结构里 query 和文档从未交互过，这正是精度差距的来源。代价是每条候选跑一次
前向：实测 CPU 上 10 条候选约 **0.6 秒**、首次加载模型 6.7 秒、模型 1.1GB。
因为这笔成本不小，它做成了开关（默认关），而不是替使用者决定。

融合权重扫了 5 组（0.7/0.3 → 0.3/0.7），0.6/0.4 在两个指标上同时最优；
`test_hybrid_retrieval_is_not_worse_than_vector` 是防止后续调参把它调坏的回归用例。

**四个真实的坑（都比讲成功案例更可信）**：

1. **`BM25Okapi` 的 IDF 会变负**：它的 IDF 是 `log((N-df+0.5)/(df+0.5))`，
   当一个词出现在超过一半的文档里时结果为负，于是「命中了这个词」的文档得分反而
   **低于完全没命中的文档**（后者是 0）——在小语料上尤其致命。而本项目的知识库刚好
   充满「商品」「订单」「配送」这类高频词。改用 IDF 恒非负的 `BM25Plus` 才正确。
   这是被 `tests/test_ai.py` 一条用例抓出来的，不是看文档看出来的。
2. **模型缓存「命名撞车」**：评测脚本原先用 `"bge" in 路径` 去缓存目录里找 Embedding
   模型；后来下载了重排模型 `bge-reranker-base`（同样含 "bge"），它就被当成 Embedding
   加载了，**向量召回从 84.3% 直接掉到 3.9%**。这类问题不报错、只是数字变难看，
   如果没先建好评测基线，很容易被误判成「模型就这水平」。现在按完整模型目录精确匹配。
3. **BGE v1.5 不需要 query 指令前缀**（那是 v1 的要求）：加上做 A/B 发现命中率不变、
   但平均余弦距离从 0.357 劣化到 0.401，于是**回滚**并把结论写进注释。
4. **评测集变难之后分数会掉，这是好事**：20 条 / 10 篇时纯向量 recall@1 是 90%，
   扩到 51 条 / 22 篇并加入近义干扰文档后掉到 84.3%。早期那个 90% 是被简单评测集
   抬起来的——**先扩评测集再做优化**，否则「提升」可能只是过拟合小样本。

> 51 条 / 22 篇仍然只是「够用来做方案对比」的规模，不能当基准榜单看。

### 33. LangChain 兼容踩了什么坑

装 `langchain-huggingface` 时依赖解析把 `langchain-core` 拉到了 1.x，导致 `langchain.prompts`、`langchain.text_splitter` 等导入路径全部失效。最后把 `langchain / core / text-splitters / chroma / openai / huggingface` 全部 pin 到 0.3.x 兼容组合。

**教训**：LLM 生态迭代极快，必须锁版本并用 requirements.txt 固化。

另外一个坑：`langchain-chroma` 0.2.2 要求 `chromadb < 0.7`，与 1.x 的预编译 wheel 冲突，所以**放弃 langchain-chroma，直接调用 Chroma 原生客户端**，上层 RAG 代码不受影响。

---

## 六、前端

### 34. 状态管理怎么用，为什么选 Pinia

- `auth`：用户信息 + 登录/注册/登出，localStorage 持久化；
- `cart`：购物车数量角标、拉取、加购；
- `chat`：AI 消息列表、打开状态、流式文本拼接。

选 Pinia：Vue3 官方推荐、支持 setup 写法、比 Vuex 代码量少。

### 35. axios 拦截器做了什么

- 请求拦截器：从 localStorage 取 token（商城 `token` / 后台 `admin_token`），自动加 `Authorization: Bearer`；
- 响应拦截器：直接返回 `data`（少一层解包）、统一 `ElMessage` 错误提示、401 清 token 跳登录页。

### 36. 商城前台和管理后台怎么区分

两个独立 Vite 工程（5173 / 5174），各有自己的 `main`、router、api client、store。后台 vite 配 `base: '/admin/'`，生产构建由同一个 Nginx 托管在 `/admin/` 子路径。

后台路由守卫：全局 `beforeEach` 检查 `admin_token`，再调 `/auth/me` 确认角色是 admin，否则跳登录。**前端守卫只是体验层**，真正的权限在后端 `get_current_admin`。

商城前台现在也改成了全局守卫：路由上标 `meta.requiresAuth`，`beforeEach` 统一拦截并带上
`redirect` 参数，登录后回到原本要去的页面。改成统一守卫之前是每个页面各写一遍
`onMounted` 判断，重复不说，`/user/profile` 和 `/user/addresses` **两个页面压根漏了**，
未登录也能打开然后接口报 401。

> 顺带一个真实的调试案例：审计报告说「组件里直接给 Pinia setup store 的 ref 赋值
> （`cartStore.count = x`）是破坏响应式的写法，必须走 store action」。我没有直接改，
> 而是写了个小脚本用项目里已装的 pinia + vue 实测了一遍：赋值生效、`computed` 重算、
> `watch` 触发。**结论是这个说法不成立，那行代码是对的，于是一个字都没动。**
> 差一点就把正确的代码「修」坏了——这也是为什么我不想只凭静态阅读下结论。

### 37. Vue3 用了哪些特性

组合式 API（`ref` / `computed` / `watch`）、`<script setup>`、路由级懒加载（`import()`）、
Pinia setup store；后台大量使用 Element Plus 的表格/表单/弹窗/消息组件。

### 37b. 前端有测试吗 / 前端代码怎么保证质量

有，而且是**分层**的，两层管的是完全不同的东西（前端一共 33 个 vitest 单测 + 22 个 e2e）：

**单测（vitest + jsdom）测「纯逻辑」**，重点是两块最容易坏、又最难手工复现的逻辑：

1. **SSE 流式分帧状态机**（`stores/chat.js`，14 个用例）。这是前端最复杂的一段：
   要处理「一个 TCP 包里装半个 JSON」「一行被切在两个 chunk 之间」「一个 chunk 里
   粘了多帧」「新协议 JSON 帧与旧协议 `[DONE]`/`[ERROR]` 文本帧混用」。
   这类 bug 的表现是「AI 回答缺字/串字」——用户能感觉到但说不清，浏览器里也无法
   稳定构造。用单测把 chunk 按任意位置切开来验证，是最合适的办法。
2. **axios 拦截器错误分流**（`api/client.js`，10 个用例）。全局弹提示、401 跳登录、
   以及**哪些接口必须排除在全局处理之外**（登录失败返回 401 但那是「密码错」不是
   「会话过期」，走全局跳转会整页刷新、把用户填的表单冲掉）。

**e2e（Playwright）测「页面能不能用」**，跑在**生产构建产物**上，断言控制台零报错。
它抓的是单测抓不到的那类问题：组件没注册、`v-loading` 指令没注册、资源 404、
按需引入后样式没进来——这些在构建阶段都不报错。

> 一个真实教训：**断言必须能失败**。AI 客服那条 e2e 原先的选择器是
> `button:has(.el-icon)`，而真实的触发器是个 `<div>`，于是它每次都点到了导航栏的
> 搜索按钮——用例一直是绿的，AI 客服却从没被打开过。修法是加 `data-testid` 锚点，
> 并断言「窗口真的可见」而不只是「点击没报错」。

### 37c. 移动端怎么保证的（一个反直觉的点）

**桌面端视口是测不出移动端问题的。** 这个项目曾经全站一条 `@media` 都没有：
首页写死 `repeat(4, 1fr)`、AI 客服窗写死 `width: 400px`——在 375px 手机上，
客服窗右边一截直接落在视口外，连关闭按钮都点不到。而 1440 视口下一切正常。

做法：
1. 网格改 `repeat(auto-fill, minmax(220px, 1fr))`——不写断点，列数随容器自动增减，
   比堆一堆媒体查询更稳；
2. 客服窗改 `width: min(400px, calc(100vw - 32px))`，几何约束而不是魔法数字；
3. 加一个 **375×812 的 Playwright project**，断言两件桌面端永远不会测的事：
   `document.documentElement.scrollWidth <= clientWidth`（无横向溢出），
   以及客服窗的 `boundingBox` 完整落在视口内。

**验证过断言确实有效**：把样式改回写死 400px 重跑，用例报出
「客服窗左边不应超出视口：实际 -41px」——这才说明它不是一条永远绿的空断言。

---

## 七、测试、CI 与部署

### 38. 测试怎么做的（165 个后端 + 33 个前端单测 + 22 个 e2e）

前端的 33 个 vitest 单测与 22 个 Playwright e2e 见 Q37b/Q37c（它们测的是和
后端完全不同的东西）。后端 165 个用例的分工：

| 文件 | 覆盖 |
|---|---|
| `test_auth.py` | 注册/登录/JWT/重复注册/错误密码/无 token |
| `test_products_cart_orders.py` | 商品列表详情、购物车库存校验、SKU 归属校验、分页上限、下单→支付→发货→确认收货→退款→审核（含驳回）全流程 |
| `test_search.py` | 搜索：分词与多词组合、词序无关、词间 AND、AND 为空时的 OR 兜底、单向同义词、SKU 名称/规格、**形式差异（空格/连字符/大小写/全角/容量单位）**、相关度排序、显式排序优先、无匹配返回空 |
| `test_stock.py` | 顺序超卖拦截 + **多线程并发下单**不超卖（SQLite） |
| `test_security.py` | 地址 404、跨用户读/删会话 403、本人可读、匿名会话与认领、**禁用账号失效**、**用户名枚举**、**订单水平越权**、管理端 403/401/200 |
| `test_regressions.py` | 15 个回归用例，每个对应一个真实修过的缺陷（含订单列表 N+1） |
| `test_config.py` | 启动自检：默认 JWT 密钥在 production 下拒绝启动 |
| `test_ai.py` | 知识增量索引与检索、评测接口统计、**BM25 索引随知识库更新失效**、**重排的排序语义与失败降级** |
| `test_rag_quality.py` | **真实 BGE 模型**下的召回率 + 纯向量 / 混合检索 / 混合+重排 三方对比（无模型时自动 skip） |
| `test_mysql_integration.py` | **真实 MySQL/InnoDB**：外键、并发防超卖、并发支付幂等（连不上时自动 skip） |
| `test_redis_features.py` | **真实 Redis**：缓存读写与失效、限流 429、分布式锁互斥（连不上时自动 skip） |
| `test_ai_tools.py` | 工具层：**越权（查不到别人的订单）**、参数里无身份字段、异常降级成文本、工具执行不阻塞事件循环 |
| `test_tool_eval.py` | 策略：**不筛选（任何问题都预取）**、注入的是真数据、空态明确、注入长度有上界 |
| `test_tool_observability.py` | 指标打在对的 label 上（ok/empty/error 分开）、日志字段能穿过 JsonFormatter |
| `test_monitoring_config.py` | **监控配置本身**：告警/面板引用的指标必须存在、`AiToolSilent` 必须有 `or vector(0)`、不许对空结果报警 |

工程要点：默认 118 个用例完全自包含——每个用例一个独立 SQLite 文件、覆盖 `get_db` 依赖、
假 Embedding（确定性哈希向量），**不需要 MySQL 也不需要联网**，所以 CI 跑得很快。
需要真实数据库/模型的用例用 marker 标注并自动 skip，不会让 CI 变红。

> **两个不在 CI 里的脚本**（要真实模型、有随机性、花 token）：
> `scripts/answer_probe.py` 验证「模型有没有真的用注入的订单数据回答」，
> `scripts/context_cost_probe.py` 量注入的 token 与耗时成本。
> 它们的作用是上线前人工跑一遍，而不是每次提交都跑。

### 38b. 为什么还要单独写一套 MySQL 测试（**很值钱的一题**）

因为 SQLite **验证不了生产真正依赖的东西**：SQLite 会把写操作整体串行化，
永远不会真正并发地去抢同一行；而生产用 MySQL/InnoDB，靠的是行锁 +
`UPDATE ... WHERE stock >= ?` 的 `rowcount`。在 SQLite 上这条用例通过，
**并不能证明在 InnoDB 上也没问题**。

`tests/test_mysql_integration.py` 在 MySQL 8.0.43 上实测：

| 场景 | 结果 |
|---|---|
| 8 线程并发抢 3 件库存 | 恰好 3 单成功，SKU 与商品聚合库存同时归零 |
| 同一订单 5 次并发支付 | 恰好 1 次成功，销量只累加 1 |
| 删除已被下单的商品 | 抛 `IntegrityError`——证明服务层拦截是必要的；SQLite 默认不校验外键，这条约束在 SQLite 上**根本看不出来** |

关键设计：**失败的线程只接受「库存不足 / 状态不允许」这类业务错误**，其他异常一律抛出。
否则某个代码 bug 让 5 个线程报错，`成功数 == 3` 依然会通过，测试就成了假的通过
——原来那版 SQLite 用例把所有异常都吞掉了。

写这套测试时踩到一个真实的 MySQL 坑，很值得讲：会话在起线程前已经读过数据，
而 MySQL 默认隔离级别 **REPEATABLE READ** 会把只读事务的一致性快照固定在那一刻，
于是并发支付明明成功了，测试里再查却仍是 `pending_pay`。必须先 `rollback()`
结束该事务再断言。**SQLite 上不会遇到，原来那条断言在 SQLite 版里是「碰巧」成立的。**

### 39. CI 做了什么

GitHub Actions，七个 job：

- **backend**：`ruff check` → `pytest --cov=app --cov-fail-under=70`（覆盖率是门槛，不是装饰）
  → `python -c "from app.main import app"` 冒烟（确认应用能正常导入）；
- **infra-integration**：带 MySQL 8 + Redis 7 两个 service 容器，跑
  `pytest -m "mysql or redis"`——把「8 线程抢 3 件库存恰好成交 3 单」「5 次并发支付恰好
  成功 1 次」以及缓存/限流/分布式锁变成每次提交都能复现的证据。因为这套用例连不上
  基础设施时会 **skip（而不是失败）**，所以这一步显式断言日志里不能出现 `skipped`
  ——否则 host/口令配错时会得到一个绿色的假通过；
- **rag-quality**：**手动触发**（`workflow_dispatch`）才跑 `pytest -m rag_quality`。
  它要下载约 100MB 的 BGE 模型，放进每次 push 的流水线会又慢又容易因网络抖动变红；
- **security**：跑 `scripts/security-audit.sh`，基线之外出现新漏洞就让流水线失败；
- **frontend**：`frontend` / `admin` 矩阵，`npm ci` + `npm run lint` + **`npm run test:unit`**
  （vitest）+ `vite build`。单测那一步用 `hashFiles` 判断有没有 vitest 配置，
  admin 还没接单测时不会报「找不到脚本」；
- **docker**：`bash -n` 校验全部部署脚本语法，再把三层 compose 的合并结果 `config -q`
  过一遍，并用坏配置做**反向验证**（断言它必须被拒绝）；
- **e2e**：起 MySQL + Redis + API + 两个前端，再跑 **22 个 Playwright 用例**
  （13 个桌面 + 3 个 375px 移动端 + 2 个后台）。这条原来只在我本地手动跑，等于没在保护仓库；
  现在每次 push 都会真开一个浏览器点一遍。
  它用 `RATE_LIMIT_API=0` 关掉全站限流、`SEED_SKIP_VECTOR=1` 跳过 100MB 模型下载，
  两个都是为了「别把被测对象本身的保护机制和重量算进 E2E」。

因为默认那 118 个用例跑在 SQLite + 假向量上，backend job **不需要 MySQL、也不下载
100MB 模型**，所以跑得很快；需要真实数据库/模型的用例各自由上面两个独立 job 负责。

ruff 刻意只开 `F`（如 F821 undefined-name）和 `E9`：**只拦「一定是 bug」的规则、不引风格
偏好**，避免 CI 一上来就红。F821 恰好就是本项目踩过的那个坑——`api/users.py` 用了
`status.HTTP_404_NOT_FOUND` 却没 import `status`，导致改/删不存在的地址直接 500。
这个规则集也一次性清掉了 9 个真实的死导入。

### 40. 怎么部署

`docker compose up -d --build` 起 5 个服务，另有两层按需叠加：

- **mysql**（8.0，healthcheck，口令通过 `MYSQL_PWD` 传，不出现在 `ps` 里）；
- **redis**（缓存 / 限流 / 分布式锁，挂掉时整体降级，不会因此起不来）；
- **backend**：entrypoint 带**超时上限**地等待 MySQL 就绪（原先是无上限循环，数据库起不来
  容器就永久挂住）→ `alembic upgrade head` → `python -m app.core.seed`（幂等）→ uvicorn；
  镜像**非 root 运行**并带 HEALTHCHECK；
- **worker**：和 backend 同镜像不同入口（`python -m app.core.tasks`）跑定时关单，
  API 进程里 `RUN_BACKGROUND_TASKS=false`，所以 backend 可以放心扩到多副本；
- **web**：多阶段构建（两个 node 阶段 `npm ci` + build）→ nginx 托管静态产物并反代
  `/api`、`/static`，`web` 会等 backend healthy 才启动。

生产再叠一层 `docker-compose.prod.yml`（密钥必须显式给值、日志轮转、把
`X-Forwarded-For` 的信任范围收成 Docker 网段），有域名再叠 `docker-compose.tls.yml`
让 Caddy 自动签发并续期证书。到服务器上就是一条命令：

```bash
sudo bash deploy/bootstrap.sh
```

脚本依次做：装 Docker → 生成随机数据库口令与 JWT 密钥写进 `.env` →
`deploy/check-env.sh` 校验 → 构建镜像 → 起 MySQL/Redis → 迁移 + 种子数据 →
**预热 Embedding 模型** → 起全部服务 → `deploy/smoke.sh` 自检。

Nginx 关键配置：`/api/` 反代 `proxy_buffering off` + `proxy_cache off`（否则 SSE 被缓冲）、
`client_max_body_size 8m`（默认 1m 会让 2MB 的图片上传直接 413）、gzip、安全响应头
（CSP 逐条注明放开条件）、带 hash 的 `/assets/` 长缓存。

**这一节最值得主动讲的六点**（都是写着写着、或者真跑一遍才发现"不这么做一定出事"）：

1. **模型预热必须放在 `up -d` 之前。** 放到之后的话，第一个访问的人要替我们等
   100MB 模型下载；更麻烦的是 backend 在这期间一直是 unhealthy，而 `web` 是
   `depends_on: service_healthy`，于是**整个站点根本不会启动**——现象是"部署失败"，
   但每个容器的日志看起来都正常，很难查。
2. **端口不写在 prod override 里。** docker compose 对 `ports` 是**合并**而不是替换
   （实测过：base 写 `8000:8000`、override 写 `127.0.0.1:8000:8000`，解析结果里两条都在，
   启动时第二个绑不上、报端口被占用）。所以端口统一由 `.env` 变量驱动，
   由 `check-env.sh` 断言它到底收没收紧。
3. **上传目录从 bind mount 改成命名卷。** 容器以 uid 1000 运行，而 bind mount 进来的
   `./backend/static/products` 归谁所有取决于「谁 clone 的仓库」——用 root clone 再
   `sudo` 部署就是 `root:root 755`，容器写不进去，**后台传商品图直接 500**，
   而报错只有一句 `Permission denied`，很难联想到是宿主机目录属主的问题。
   改成命名卷后 Docker 会用镜像里的内容和**属主**初始化它，这一类问题整体消失
   （代价是镜像多了 0.5MB 种子图，上传的图也不再直接落在仓库目录里）。
   **同时给部署自检加了一条「真的传一张 1x1 PNG」**——属主这种事只有真写一次文件才知道。
4. **torch 必须钉成 CPU 版。** 模型是强制跑 CPU 的，但不钉的话 pip 会从 PyPI 拿默认的
   CUDA 版，顺带拖进 `nvidia-cudnn-cu13`（单个 553MB）、cublas、cufft 等合计 **3~4GB
   完全用不到的库**，镜像从 ~1.5GB 涨到 8GB 左右——小磁盘的机器上光拉镜像就能把盘占满。
   加一句 `--extra-index-url https://download.pytorch.org/whl/cpu` 就够了：`+cpu` 在
   PEP 440 里大于同名版本号，pip 会优先选它（实测 `torch-2.14.0+cpu` 196MB，
   而不是 `torch-2.14.0` 554MB + 3GB nvidia-*）。
   **为什么 CI 一直没发现**：GitHub 的机器下载快、磁盘也大，镜像 8GB 它照样能构建成功，
   只是慢——只有「在小带宽或小磁盘的机器上构建」才会真正卡住。
5. **`depends_on: service_healthy` 会在慢网络下把整个部署打死。** 这条是**真跑一遍才踩到的**：
   web 原本等 backend 健康才启动，而后端首次启动要下载 BGE 模型；下载超过 healthcheck 的
   `start_period` 之后容器被标成 unhealthy，compose 的处理是**直接报错退出**——
   `dependency failed to start: container ... is unhealthy`，`up -d` 失败，
   **web 容器连创建都没创建**，站点根本不存在。改成 `service_started`：nginx 立刻托管前端，
   后端就绪前 `/api` 返回 502，好后自动恢复。
   教训是「不要用健康检查去表达『等一个可能很久的初始化完成』」——
   初始化该前置（模型预热），而不是让整条依赖链去干等。
6. **worker 与 backend 共用镜像，就继承了后端的 HTTP healthcheck。** worker 根本不跑 HTTP
   服务，那条「请求 `/health`」对它是**永远失败**，于是 `docker compose ps` 里常年挂着一个
   (unhealthy)，纯噪音，还容易让人以为定时任务挂了。换成对 worker 有意义的判据：
   PID 1 确实是 `app.core.tasks` 那个进程。

### 41. 上线前还差什么（主动列出，显示清楚边界）

**安全**：HTTPS 的通路有了（`docker-compose.tls.yml` + Caddy 自动签发续期），但
**当前这份 demo 到底有没有跑在 HTTPS 上，取决于部署时填没填 `DOMAIN`**——没域名就是纯
HTTP；nginx 里的 HSTS 仍是注释状态，等真在 TLS 后面终结再开。JWT 仍在 localStorage、
没有 refresh token。上传做了扩展名白名单 + 文件头（魔数）校验，但魔数挡不住精心构造的
多格式文件，彻底的做法是解码后重新编码再落盘。

**配置安全**：生产路径上 backend 的 8000 收到回环、`X-Forwarded-For` 信任范围收到
Docker 网段，并且由 `check-env.sh` 在启动**前**断言——但这是"部署脚本保证"而不是
"配置文件保证"，手写 `docker compose up` 还是可能漏。本地那套 compose 仍然是
0.0.0.0:8000 + 信任任意来源。

**数据库**：V2 大迁移的 `downgrade()` 已是真实实现（有真实 MySQL 的
`upgrade → downgrade → upgrade` 往返用例守着）。数据本身不可恢复，所以
`bootstrap.sh` 现在会在 `alembic upgrade head` **之前自动备份**，并配了
`deploy/backup.sh` / `deploy/rollback.sh` 两个脚本——回滚前会先校验备份的
`gzip` 完整性与 sha256，还会给当前库再存一份快照（回滚的回滚）。
**「备份了但恢复不了」比没有备份更糟**，因为它给了你错误的信心，所以这两步不能省。

**第三方依赖的漏洞**：这是之前真正被漏掉的一块。扩展名白名单、魔数校验、
密钥 fail-fast、限流——这些安全措施全都是针对**自己写的代码**，而**依赖**里的
已知漏洞没有任何自动化检查。后来接入 `pip-audit` 一跑，扫出 39 条（11 个包），
治理到现在的 23 条 / 7 个包。

处理方式是**基线模式**而不是全量卡死：一条 23 处红叉、长期没人处理的检查，
唯一的效果是让大家习惯性忽略它。现在基线之外出现新漏洞立即失败，
存量漏洞集中登记在 `scripts/BASELINE.md` 里逐条说明为什么不升、什么时候必须升。
其中 `starlette` 是被 FastAPI 0.115 的版本约束卡住的（升它要跨大版本升框架）。

**做掉的两批，以及两个反直觉的教训**

第一批：`python-jose` 承担全部认证、当时风险最高，已迁到 PyJWT，消掉 5 条
（含它依赖的 ecdsa）。但第一次我把 pyjwt 钉在 **2.10.1**，扫描后发现
**它自己带 17 条 CVE**，比 python-jose 的 4 条还多；换成 2.15.1 才是 0 条。
**「换一个更活跃的库」不等于「更安全」——必须用扫描结果验证，不能凭印象。**
迁移前还专门验了令牌的跨库兼容性（jose 签发 → PyJWT 解码、以及反向），
确认升级不会让已登录用户掉线、回滚也不用重新登录。

第二批：LangChain 生态整组升级（0.3.13 → 0.3.30），再消掉 6 条。
这里有个陷阱值得讲：`langchain-huggingface` 的 **1.x 绑定 langchain-core 1.x**，
与本项目不兼容（实测 `ResolutionImpossible`）；而**匹配 0.3.x 的 0.3.1
不会被依赖解析器主动选**——只有把整组一起升，才会落到那个版本。
单看「哪个包有漏洞就升哪个」是做不对的。

累计：漏洞 **39 → 23 条**，包数 **11 → 7**。剩下的主要是
`starlette` / `python-multipart`（受 FastAPI 0.115 约束，升要跨框架大版本）
和几条需要 langchain 1.x 才能修的残项。

**稳定性**：定时任务已用 Redis 分布式锁 + 独立 worker 解决多副本问题；日志是结构化
JSON 并带 request_id、也暴露了 Prometheus 指标，配了 9 条告警规则 + Alertmanager
（webhook 投递，支持钉钉/企微/Slack，按 severity 分流、带抑制规则）。
**这块曾经是「规则写了但没人被叫醒」的半成品**——`alerts.yml` 里有 for: 有 severity，
却没有 Alertmanager，也没有 `alerting:` 段，规则只会被评估、不会投递到任何地方。
补上之后才闭环。指标仍**没有长期存储**（Prometheus 保留 15 天，无远端存储）。
缓存没做多级，Redis 挂掉的降级期内读请求会直接压到 MySQL，多副本时进程内单飞也不够。

**限流**：固定窗口而不是令牌桶，窗口边界可能出现两倍突发；也没有按用户等级 /
接口成本做差异化配额。

**前端**：无 TypeScript、无单元测试；各页面里还留着早期手写的 `onMounted` 登录判断
（已被全局守卫取代，属冗余）。

---

## 八、难点与复盘

### 42. 最大的难点

挑最真实的几个讲：

1. **RAG 链路跑通**：Embedding 模型下载被墙、LangChain 依赖升级破坏兼容 → ModelScope 下载 + 全部锁定 0.3.x；`langchain-chroma` 与 chromadb 1.x 冲突 → 直接调 Chroma 原生客户端。
2. **SSE 中文流式渲染**：多字节字符在流边界被截断成乱码 → `TextDecoder({stream:true})` + 残留 buffer + 按行缓冲。
3. **并发正确性**：从「先查库存再扣减」的 check-then-act，改成条件 UPDATE + rowcount 判断，并把同一思路用到订单状态流转上；在 SQLite 和**真实 InnoDB** 上都做了并发验证。
4. **「查过再改」的价值**：两次都是先动手量，结论和「看起来应该这样」相反——BGE 指令前缀加上去反而更差（回滚）；审计说一堆外键列缺索引，实测 InnoDB 早就自动建好了（不重复造索引）。差点根据静态阅读把正确的代码改坏。

### 43. 项目有哪些不足，重来会怎么改

- 前端没有 TypeScript、没有单元测试；页面里还留着已被全局守卫取代的重复鉴权判断；
- V2 大迁移的 `downgrade()` 还是空实现；
- JWT 存 localStorage、无 HTTPS；限流只覆盖登录/下单/聊天三个接口，且是固定窗口；
- 定时任务已用分布式锁 + 独立 worker 解决，但限流与缓存降级后没有兜底（没有多级缓存、
  没有 singleflight），Redis 挂掉时读请求会直接压到 MySQL；
- 匿名会话只靠 UUID 保密性。

**重来**：先定接口契约与迁移策略，再写业务；把 AI 客服拆成独立服务与交易模块解耦；测试从第一天就上 CI；**凡是"性能/效果优化"先用数据验证再合入**。

### 44. 亮点是什么

- **完整闭环**：从前端交互、交易链路到 AI 客服全部打通，不是玩具 Demo；
- **有可量化的 AI 效果**：自建 22 篇文档 + 51 条评测集，同一套评测上测出三级提升——
  向量 84.3% → **混合检索 90.2%** → **加重排 92.2%、recall@3 达到 100%**，
  且评测跑的是生产同一条代码路径；另有四个实测得出的负向结论（BGE 前缀有害、
  BM25Okapi 的 IDF 会变负、模型缓存命名撞车、简单评测集会虚高分数）；
- **并发正确性经过真实数据库验证**：8 线程抢 3 件恰好成交 3 单、5 次并发支付恰好成功 1 次，失败原因被严格限定为业务错误；
- **工程化**：分层架构、依赖注入、Alembic 幂等迁移（可回滚）、多阶段非 root 镜像、Compose + Nginx、165 个测试（覆盖率 77%）、CI；
- **清楚边界**：知道上线还差什么、瓶颈在哪、怎么扩展。

### 45. 如果流量上来先瓶颈在哪

- **MySQL**：商品读已加 Redis 缓存（实测 P99 51ms → 23ms），但缓存没做多级，
  Redis 挂掉的降级期会直接打库；下单写压力用消息队列削峰；
- **向量检索**：ChromaDB 单机容量有限 → Milvus 或副本；
- **LLM 调用**：相似问题结果缓存、限流、多 Key 轮询降成本；
- **后端**：FastAPI 无状态，定时任务已拆到独立 worker、限流已上，可以水平扩容
  + Nginx 负载均衡；
- **图片**：本地盘 → OSS/COS + CDN。

---

## 九、缓存、限流、分布式锁与可观测性

### 46. 缓存怎么做的，一致性怎么保证

缓存三样东西：商品详情（按 id）、商品列表（按查询参数哈希）、分类树，
TTL 60 秒，同时**写路径主动失效**（后台改商品/分类 → 删详情 + 按前缀清列表）。

几个刻意的选择：

- **列表按前缀整体清，而不是逐个删**：键是「分页 × 关键词 × 排序」的组合，
  逐个追踪必然漏；这个规模下重建成本极低，宁可多删不可漏删；
- **库存允许秒级陈旧**：缓存里带库存，理论上用户可能看到 60 秒前的数字。
  真正防超卖的是下单事务里的条件 UPDATE，展示层为了抗读压力接受这点陈旧
  ——这是取舍，不是疏忽；
- **用 SCAN 而不是 KEYS** 做前缀清理：KEYS 复杂度 O(N) 会阻塞整个 Redis，
  在生产上是事故级命令；
- **缓存值存 `ProductOut` 序列化后的 JSON**，命中后仍然过一遍 `response_model`
  校验，所以「命中」和「未命中」返回的结构完全一致——不会出现价格一会儿是
  字符串一会儿是数字这种漂移（Decimal 序列化很容易踩这个坑）。

**Redis 挂了怎么办**：连接带 200ms 超时，失败后 30 秒内不再重试（简易熔断），
期间缓存读返回未命中、写静默丢弃、限流放行。只打一条 warning，业务照常。
这是拿「保护强度」换「可用性」，对读多写少的商城是对的。

### 47. 限流怎么做的

固定窗口计数：`INCR` + 首次计数时 `EXPIRE`，超限返回 429 并带 `Retry-After`。
用固定窗口而不是滑动窗口/令牌桶，是因为它只有两条命令、够用；**代价是窗口边界
可能出现两倍突发**（第 59 秒和第 61 秒各打满一次），这个精度对我们够，对秒杀不够。

key 的取法：**已登录按用户、未登录按 IP**。登录接口只能用 IP（那时还没有用户身份），
用来挡撞库。这里直接读 `request.client.host` 而不自己解析 `X-Forwarded-For`——
uvicorn 已经用 `--proxy-headers` 还原过真实 IP，自己再解析一遍等于把伪造 XFF 的
口子重新打开。

**Redis 不可用时放行（fail-open）**：限流是防滥用的，不该因为它自己挂掉就把正常
用户挡在门外。代价是那段时间没有保护。

### 48. 分布式锁用在哪儿，为什么需要它

场景只有一个：订单超时自动关单。

**先说清楚它不是为了正确性**：关单任务本身是幂等的——用
`UPDATE ... WHERE status = 'pending_pay'` 抢，只有抢到的那个调用会回补库存，
多跑几遍也不会重复回补。加锁是为了另外两件事：

1. 多副本部署时 N 个副本每 30 秒各扫一遍同一张 `orders` 表纯属浪费，还互相抢行锁；
2. 让「定时任务」在多副本下真的有唯一实例，而不是「靠幂等兜着」。

实现上直接用 `redis-py` 的 `Lock`，而不是手写 `SET NX` + 删除：它的释放是
「校验 token 再删除」的原子实现（内部用 Lua），不会误删别人持有的锁。
`blocking=False`：这一轮抢不到就跳过，等 30 秒后的下一轮，不排队占线程。
锁的 TTL 给 60 秒（两个执行周期）——进程万一被杀，其他副本最多 60 秒后接手。

配合的改造：定时任务拆成了独立 worker（`python -m app.core.tasks`），
API 进程用 `RUN_BACKGROUND_TASKS=false` 关掉它，所以 backend 可以放心扩副本。

### 49. 可观测性做了什么

- **结构化日志**：`LOG_JSON=true` 时输出单行 JSON，每条都带 `request_id`；
- **request_id 贯穿**：优先复用上游 nginx 传来的 `X-Request-ID`，没有就生成，
  并在响应头回写——用户报障时能直接给出这个 ID；
- **慢请求单独告警**（默认 ≥500ms 打 warning），用来发现「不报错但很慢」的接口；
- **Prometheus `/metrics`**：请求数 + 耗时直方图。

两个真实的技术选择：

1. 中间件用**原生 ASGI** 写，不用 `BaseHTTPMiddleware`——后者会把响应体包进一层
   管道，配合 SSE（AI 客服流式输出）会破坏实时性；这里只在 `http.response.start`
   补一个响应头，完全不碰 body；
2. 指标标签用**路由模板**（`/api/v1/products/{product_id}`）而不是原始路径：
   用原始路径的话每个商品 id 都是一条独立时间序列，几千个商品就能把 Prometheus
   打爆——label 基数最经典的坑。

拿掉 `prometheus-fastapi-instrumentator` 换成自己写，也是踩出来的：它 8.x 要求
`starlette>=1.0`，而 FastAPI 0.115 要求 `starlette<0.39`，装上直接 `pip check` 报
依赖不一致、应用起不来。自己写几十行，还能**复用访问日志里已经算好的耗时**
（计时只做一次，两个消费者），站不住脚的是那个依赖，不是功能。

### 50. 压测怎么做的，结论是什么

`loadtest/locustfile.py` 模拟逛商城的读路径（列表 → 详情 → 搜索 → 分类/Banner），
50 并发跑 30 秒，同一套脚本分别打「开缓存」和「关缓存」两个实例：

| 指标 | 关缓存 | 开缓存 |
|---|---|---|
| 请求数 / 失败 | 4455 / 0 | 4547 / 0 |
| 吞吐 | 150.3 req/s | 153.3 req/s |
| 中位数 | 8 ms | **5 ms** |
| P95 | 25 ms | **11 ms** |
| P99 | 51 ms | **23 ms** |

**结论要读准**：吞吐几乎没变，延迟（尤其尾部）几乎减半。原因是 50 并发对单 worker +
本地 MySQL 远没到瓶颈——瓶颈在 CPU 与连接池。**缓存的价值在这里体现为延迟而不是
吞吐**，说成「QPS 翻倍」就是不诚实的。

压测里刻意**不含登录与下单**：登录按 IP 限流（10 次/分钟），压测会直接撞 429，
量到的是限流器而不是业务；下单是有状态写路径，混在一起测没有解释力。

> 一个 Windows 上的坑：locust 会读 `pyproject.toml` 当配置文件，而 Windows 默认
> 用 GBK 解码，遇到里面的中文直接报 `'gbk' codec can't decode byte`。
> 设 `PYTHONUTF8=1` 即可（Linux/CI 不受影响）。

---

## 十、缓存防护、可观测性与迁移回滚

### 51. 缓存那三个经典问题，分别怎么防的

一个入口函数 `cache_get_or_load(key, ttl, loader)`，三个问题各有对策：

| 问题 | 现象 | 做法 |
|---|---|---|
| **击穿** | 热点 key 一过期，N 个请求同时未命中、同时查库 | **按 key 的进程内锁做单飞**：只有一个请求去加载，其余等它填好缓存后直接读 |
| **穿透** | 查一个不存在的 id（或有人拿随机 id 刷），每次都绕过缓存打到库 | `loader` 返回 None 时写一条 **30 秒负缓存**（内部用哨兵字符串，对调用方仍然是 None） |
| **雪崩** | 同一批写入的 key 在同一秒集体过期 | **TTL 抖动 ±10%**，把过期时间打散 |

实测：并发用例让 10 个线程同时冲同一个热点 key，断言加载器**只被调用 1 次**；
穿透用例连续查同一个不存在的 id 5 次，断言只查库 1 次。

**边界要说清楚**：单飞是进程内的，多副本部署时每个副本仍可能各查一次
（要彻底解决得用分布式锁 + 短等待）；Redis 不可用时这里退化为「每次都查库」，
也就是回到没有缓存的样子——不会更差，但也不会更好。

### 52. 可观测性做到了哪一步

不是「加了几个日志」，而是**能回答三个问题**：

1. **它还好吗**：`http_requests_total{status}`、P99 直方图、`redis_up`；
2. **缓存/限流有没有在起作用**：`cache_operations_total{result}`（命中/未命中/负缓存）、
   `rate_limit_blocked_total{scope}`；限流拦截激增既可能是有人在刷，也可能是配额配紧了误伤；
3. **后台任务有没有偷偷挂**：`background_task_runs_total{task,result}`——关单失败会直接
   导致库存不回补，这种问题不该靠用户投诉才发现。

配上 6 条告警规则（5xx 比例 / P99 / Redis 降级 / 限流激增 / 定时任务失败 / 十分钟没流量）
和一块自动导入的 Grafana 看板，用 `docker compose --profile observability up -d` 起。

**第四类也是最值钱的：AI 链路到底好不好。** 这条链路一开始**一条指标都没有**，
出问题时只能重启试试——我确实碰上过「跑久了开始答非所问、重启就好」的现象，
当时完全无法定位。补上埋点后，每轮问答打一条结构化日志：

```json
{"message": "AI 对话完成", "request_id": "176849c3cec44f85",
 "rewritten_query": "退货政策是什么？", "rewrite_ms": 2929.0,
 "retrieval_ms": 9156.4, "hit_count": 3, "best_score": 1.0,
 "rerank_used": false, "ttft_ms": 1655.6, "total_ms": 14539.4,
 "prompt_tokens": 402, "completion_tokens": 216, "error": null}
```

一行日志就能回答三个必问题：

- **慢在哪？** 分四段看：`rewrite_ms` / `retrieval_ms` / `ttft_ms` / `total_ms`。
  上例里 `retrieval_ms=9156`——那不是检索慢，是 BGE 模型冷启动在加载模型，
  这就是「答得慢」的真正原因，看一眼就知道，不用猜。
- **为什么答不上来？** `rag_retrieval_outcome_total{outcome}` 把失败分成四种：
  `empty_index`（索引没同步）、`all_below_threshold`（阈值过严/知识库缺内容）、
  `no_candidates`（没召回）、`hit`。**关键是这四者的处置方式完全不同**，
  混成一个「没结果」，面板看起来正常但永远查不出问题。
- **花了多少钱？** `llm_tokens_total{kind}` 是成本曲线，`prompt` 和 `completion`
  分开记（两者单价不一样）。

配套 4 块 Grafana 面板 + 3 条 AI 专属告警（检索空转率 > 30%、LLM 错误率 > 10%、
首 token P95 > 3s）。这三条专门盯**「不报错但答得越来越差」**的静默劣化——
这是 AI 应用最危险也最难发现的失效方式。

两个容易踩的坑，我都踩了：

1. **不要按 query 打标签**：那会把 label 基数打到无穷大。看的是**分布**
   （`rag_best_score` 的 P10/P50/P90），整体左移就说明知识库或模型出问题了。
2. **埋了还得能看见**：`JsonFormatter` 原来只白名单了 `method/path/status/duration_ms`
   四个字段，业务字段会被静默丢弃——「埋了点但看不到」比不埋更糟，
   因为你以为已经有了。

两个细节值得讲：指标标签用**路由模板**而不是原始路径（否则每个商品 id 都是一条时间序列，
label 基数会炸）；指标是自己用 `prometheus_client` 写的（`prometheus-fastapi-instrumentator`
8.x 要求 `starlette>=1.0`，和本项目锁的 FastAPI 0.115 冲突），顺便复用了访问日志里
已经算好的耗时——**计时只做一次，两个消费者**。

> 补一句关于「说了要做，代码里却没做到」：`route_label` 的文档里明确写了
> 「404 不能回退原始路径，否则 label 基数会炸」，但代码恰恰就回退到了原始路径。
> 这种**注释与实现矛盾**的地方，是审计时最该优先看的位置——它说明作者知道正确做法，
> 只是没做到，往往是被别的事情打断了。

**边界**：已接 Alertmanager（webhook），但没做「告警自愈」；
指标没有长期存储与容量规划；跨会话的 trace 分析还没做。

### 53. 数据库迁移能回滚吗（一个很容易被问住的点）

原来这个迁移的 `downgrade()` 是 `pass`——命令成功退出、什么都没回滚，属于
「看起来安全、真出事时才发现回不去」。现在是真的，而且有真实 MySQL 的
`upgrade → downgrade base → upgrade` 往返用例守着。

做对它的过程中在 InnoDB 上踩了两个细节（都是跑用例才发现的）：

1. **列还被外键引用时不能 `DROP COLUMN`**（报 1828），必须先删外键约束；
2. **唯一索引如果同时是另一个外键的支撑索引，就不能直接删**（报 1553）——
   `cart_items` 的 `uq_cart_user_sku(user_id, sku_id)` 正好是 `user_id` 外键的支撑索引，
   必须先补一个普通的 `(user_id)` 索引，才能删它。

还有两个决策：**先删列、再删表**（`order_items.sku_id` 有指向 `product_skus` 的外键）；
**只回滚 V2 新增的结构，保留基础表**——`upgrade` 里那些表是「缺了才建」，
根本分不清是 V1 带来的还是这次迁移建的，**宁可少删**（多留一张空表不会出事，删错一张表就是事故）。
数据本身不可恢复，所以生产回滚前必须先备份（现在 `bootstrap.sh` 会自动做）。

### 53b. 测试全绿，但库结构和模型对不上（这条最值得讲）

这是我后来才发现的：**14 张表由 Alembic 管理，但测试建表走的是
`Base.metadata.create_all()`，不走迁移。** 于是「迁移建出来的库」和
「测试验证的库」是**两套 schema**，功能测试全绿，漂移却永远测不出来。

用 Alembic 官方的 `compare_metadata` 一比，发现 **10 处差异**，其中两处有真实数据风险：

| 差异 | 后果 |
|---|---|
| `cart_items.sku_id` / `order_items.sku_id` **模型有外键、库里没有** | 可以写进不存在的 sku_id，订单里留下悬空引用，且炸点离成因很远 |
| 4 个列库允许 NULL、模型是 NOT NULL | 语义上不该为空的数据可以写空 |
| `order_items` 迁移多建了 `created_at/updated_at` | 模型根本没声明（不继承 TimestampMixin） |
| `users.email` 模型 `unique=True`、迁移**从未建过唯一约束** | **同一邮箱能否重复注册，取决于库是怎么建的** |

最后一条最危险：它在「早期用 create_all 建的开发库」上是有约束的，
在「纯迁移建出来的库」上却没有——**同一份代码，两个环境两种行为**。

修复过程也有意思：我先在「当前开发库」上比对，修到 0 处差异；但写了测试在
**纯迁移库**上比，又冒出 8 处新差异。这说明**在哪个库上比对同样重要**——
开发库是 create_all 与迁移混合建出来的，它掩盖了迁移本身的缺陷。

修的方向是「让两边说同一句话」，而不是「让测试闭嘴」：
- 迁移缺的约束（外键、唯一约束、NOT NULL）→ 补迁移；
- 模型多声明的冗余索引（`users.username`、`orders.order_no` 的 `index=True`，
  唯一约束本身就带索引）→ 删声明；
- 迁移多建的两列 → 删掉。

然后把 `compare_metadata` 写成测试（`tests/test_schema_drift.py`），
并且**坚持零容忍**（`assert not diffs`，不维护白名单）——
漂移的成因就是两条建库路径不一致，一旦允许例外，例外只会越来越多。
做过变异验证：故意让模型多一个索引、改一处可空性、少一个索引，三种情况都会红。

**一句话总结**：`create_all` 让测试跑得飞快，代价是它验证的**不是**你上线要用的那套
schema。要么让测试也走迁移，要么用 `compare_metadata` 把两者钉在一起——
两者都不做，就等于「测试全绿但库是错的」。

---

## 十一、部署与运维脚本

### 54. 怎么保证「不是只能在我机器上跑」

三个脚本各管一段，每个都能单独拷到服务器上跑（所以没有抽公共库）：

- **`deploy/check-env.sh`** —— 启动**前**拦住"能跑起来但实际裸奔"的配置。
  compose 对几乎所有变量都给了能跑的默认值，所以漏配**不会报错**，只会表现成
  "站点能打开但认证形同虚设""接口文档挂在公网上"，浏览器里完全看不出来。
- **`deploy/smoke.sh`** —— 从用户真正访问的那个地址出发走一遍关键链路：后端存活 →
  两个前端首页 → 构建产物真的在镜像里 → 商品接口与种子数据 → 搜"鞋子"能命中"运动鞋"
  → 普通用户登录 → 后台看板 → AI 客服 SSE。`/health` 只能证明进程活着，
  "打开是白屏""搜不出东西""种子没进库"它一条都发现不了，而它们恰恰是最常见的翻车方式。
- **`deploy/bootstrap.sh` / `deploy/reset-demo.sh`** —— 一键部署 / 演示数据重置。
  重置**只删 MySQL 数据卷**，不动 `mall-data`（里面是 100MB 的 Embedding 模型）。

**关键点：这些断言本身也要被验证。** 只做正向用例的话，校验逻辑哪怕一直返回 0
也发现不了。所以 CI 里有**反向验证**：故意喂一份示例密钥和一份空 JWT 密钥，
断言 `check-env.sh` 与 prod 层**必须**拒绝；再喂随机密钥，断言**必须**通过。

还有一个容易被忽略的洞：**CI 之前从来不构建镜像**。它只跑 python / npm，所以
Dockerfile 写错、compose 变量拼错、nginx 配置语法错，全都要等到真正部署那一刻才炸——
而那正是最不该出问题的时刻。现在多了一个 job，每次提交都真的构建 backend 与 web 镜像，
   并把 base / prod / tls 三层 compose 的合并结果解析一遍。

### 54b. 部署出事了怎么回滚（这题能拉开差距）

「一键部署」现在已经不算稀缺能力了，但**「一键回滚」还是**——多数个人项目连部署
都没有，有的也往往只有个 `git revert`。

这里做了两件事：

**1. 迁移前自动备份。** `bootstrap.sh` 在跑 `alembic upgrade head` 之前先 dump。
理由是迁移里有真实的 `DROP COLUMN` / `DROP TABLE`，一旦失败数据不可恢复。
首次部署（库为空）会跳过——那时候备份没有意义，还会让人误会备份保护了他什么。

**2. 备份要能被验证，回滚要留退路。** 这两点是我认为最值得讲的：

- `backup.sh` 不只写文件，还会做 `gzip -t` 完整性检查、断言转储里含 `CREATE TABLE`、
  生成 `.sha256`。**「备份了但恢复不了」比没有备份更糟**，因为它给了你错误的信心。
- `rollback.sh` 恢复前先校验上述两项；恢复时会**先给当前库再做一份快照**再覆盖——
  万一选错了备份文件，还有后悔的余地。

实现上几个细节：

- `mysqldump` 用 `--single-transaction`（InnoDB 下拿一致性快照、不锁表）、
  `--routines --triggers`（迁移可能用到，漏了恢复出来是残缺的）、
  `--set-gtid-purged=OFF`（避免 GTID 信息导致换实例恢复失败）；
- 恢复时显式 `SET FOREIGN_KEY_CHECKS=0`——转储里的表顺序未必满足外键依赖；
- 脚本用 `--databases` 格式备份，恢复时不需要额外指定库名。

**验证方式**（关键：不能只写不测）：实际跑了一轮「转储 → 校验 → 恢复到一个临时库 →
比对表数量与行数」。结果是 15 张表全部恢复、`products` 表 65 行完全一致。
数据库备份这种事，**没实测过恢复就等于没有备份**。

**诚实的边界**：备份只覆盖 MySQL，Redis（缓存/限流状态）和上传的商品图都没纳入；
代码回滚仍需手动 `git checkout` + 重新 build，没有做成一键。

### 55. 有没有遇到过「测试全绿但功能是坏的」

有，而且不止一次。最能说明问题的是一个商品图的问题：种子数据里有一张
`IMG = {"phone_1": ..., "watch": ..., "tea": ...}` 的对照表，**键名和图片内容完全对不上**
——`phone_1` 是 AirPods、`watch` 是海尔冰箱广告、`tea` 是手机照片，
17 个商品里只有 Nike 那一个图是对的。

它躲过了所有测试：图片路径合法、文件存在、HTTP 200、前端不报错、
端到端用例只断言「卡片渲染出来了」。**唯一能发现它的方式是打开页面看一眼。**

修的时候顺手把根因也改了：图片文件名直接用商品自己的 slug
（`iphone-15-pro-max.jpg`），不再用 `phone_1` 这种想象中的键名——
**文件名即事实，就不存在「映射写错」这个类别的问题**。
这和 Q32 里讲的「补丁还是解法」是同一个判断标准。

顺带查出来的第二个：商品**列表**接口会给 `category_name` 赋值，详情接口漏了，
于是每个商品详情页都显示「分类: 未分类」。这类 bug 的特征是
**同一个字段有两条代码路径，只有一条被修过**——写的时候不容易察觉，
最好的防线是让两条路径共用同一个序列化函数。

---

## 十二、AI 工具调用（Tool Calling）

### 56. 为什么要给客服加工具调用

因为改造前它只能**说**，不能**查**。

用户问「我的订单到哪了」，它只能去知识库翻出一篇讲配送时效的文档，
回一句「请提供订单号」——而订单号它本来就有条件自己查。这不是模型能力问题，
是我们没给它能力。

改造后登录用户提问时，它会查**当前用户自己的**订单，把真实的订单号、状态、
金额带进回答。

### 57. 工具的身份问题怎么解决的（**这题最容易踩坑**）

**工具签名里根本没有身份参数。**

```python
@tool
def query_my_orders(status: str = "all") -> str:
    """查询当前用户的订单列表，只返回该用户自己的订单。"""
```

`user` 是在 `build_tools(db, user)` 里被闭包捕获的，模型看不到、也传不进来。

如果按常规写法做成 `query_my_orders(user_id: int)`，模型"按要求不要乱传"是
**挡不住 prompt 注入的**——知识库里塞一篇文档、商品标题里写一句话，就可能诱导它
传别人的 id。让模型**没有能力**传，比让它**被要求别传**可靠得多。

有一条用例专门钉住这个设计：

```python
def test_tool_signature_has_no_user_parameter(db, user):
    props = set(built[0].args_schema.model_json_schema().get("properties", {}))
    assert props <= {"status"}
```

还有一条造了别人的订单，断言工具**一条都查不到**。

### 58. 为什么工具只读，不做退款/取消

三个原因：

1. **SSE 流里执行写操作，失败没有回滚路径**。退款一旦部分成功（改了状态、
   库存没回补），用户面前只有一句"AI 服务不可用"。
2. **用户看不见**。"AI 替你退了款"这件事必须在界面上确认，不能藏在一段流式文本里。
3. **归因困难**。出了问题查不清是人点的还是模型决定调的——
   而现在订单状态机有完整的状态流转记录，多一条 AI 写入路径会让它变脏。

写操作留在页面上，由用户自己点。

### 59. 工具失败怎么办（降级怎么设计的）

工具抛异常会**炸掉整条 SSE**，所以工具层统一兜住：

```python
try:
    ...
except Exception:
    tool_call_total.labels(tool_name=..., result="error").inc()
    return "订单查询失败，请稍后重试，或前往「我的订单」页面查看。"
```

异常变成一句可读的话，模型照常说给用户听。整轮问答照常完成。

这和 `_rewrite_query` 的降级是同一个模式：**增强项失败不该让主流程失败。**
而且失败必须**看得见**——所以有 `result="error"` 这个 label，不是静默吞掉。

### 60. 为什么不做「这句话要不要查订单」的事前判断（**这题最值钱**）

因为试过两种做法，**都被数据推翻了**。

**第一版：模型决策轮。**用 `bind_tools` 让模型判断调不调。

- 准确率 9/10，唯一误判是「满多少钱包邮」（「多少钱」和订单金额语义相近，真实歧义）
- **但一次往返要 1.16 秒**，而工具本身执行只要 **1.15 毫秒**

也就是说，订单类问题的延迟增量**几乎全部花在「要不要调用」这个判断上**，
而不是花在「调用」上。为了省 203 个 token，付了一秒多。

**第二版：关键词闸门。** 只有命中「我的订单」「发货了」「到哪了」才查。

- 我自己写的评测集 **20/20 全过**
- 换一批**没照着模式表写**的口语问句做留出测试：
  「查一下我那个单子」「货到了吗」「我那笔钱退回来了吗」「这单还能退不」……
  **12 条只中 1 条**

那 20/20 是**自证**：用例和实现出自同一双手，测的是我的措辞习惯，不是系统能力。

顺带也试过用现成的 BGE 模型做语义路由（意图原型向量比相似度）：正例 12/12 全中，
但反例 8 条误放 4 条，准确率不够，不值得这个复杂度。

**最终：不路由。** 有用户就查、就注入。因为量化下来成本极低：

| 用户订单数 | prompt 增量 | 约 token |
|---|---|---|
| 1 | 98 字符 | 49 |
| 5（上限） | 406 字符 | 203 |

查库 P99 **3.07ms**。而判断「用不用这段数据」本来就是模型的强项，
在它最擅长的地方做判断，比任何规则都准。

> 这题的讲法：**不是「我做了个路由」，而是「我做了路由、测出来它是错的、删掉了」。**

### 61. 政策问题的回答里会不会冒出别人的订单号

不会，而且这**不是靠路由保证的，是靠提示词 + 验证**。

现在每轮都注入订单上下文，提示词里明确写：

> 用户问的是商城政策、商品参数、配送规则、闲聊时，**完全忽略**【用户订单查询结果】，
> 一个字都不要提订单号——那部分内容只是因为系统预取了，与当前问题无关。

用真实模型验证过：`scripts/answer_probe.py` 跑 5 条用例全部通过，
其中「满多少钱包邮」的回答是「订单满 99 元包邮；不满 99 元收取 8 元运费」，
**没有出现任何订单号**。

这条验证**不进 CI**——它要真实模型、有随机性、还要花 token。
它的作用是上线前人工跑一遍，而不是每次提交都跑。

### 62. 工具链怎么观测（怎么知道它悄悄坏了）

两层，一层给指标，一层给日志：

- 每轮问答的日志带 `tool_calls` / `tool_ms` / `tool_ok`
- 指标 `tool_call_total{tool_name, result}`，`result` 分 **ok / empty / error** 三档

**三档必须分开**：`empty` 是用户确实没订单（正常），`error` 才是查库挂了。
混成一个数字，就永远分不清「该不该报警」。

三条告警里最有意思的是 `AiToolSilent`：**AI 在正常回答，但工具 30 分钟一次都没被调用**。
它盯的是「身份没传进去」「工具注册被破坏」这类**不报错**的失效——
表现是「AI 永远说不知道你的订单」，而所有指标看起来都正常。

> 这条告警本身还踩过一个坑，见下一题。

### 63. 一个「配置完全正确但永远不会响」的告警

`AiToolSilent` 最初写成：

```promql
sum(rate(tool_call_total[15m])) == 0
and sum(rate(llm_time_to_first_token_seconds_count[15m])) > 0
```

逻辑读起来天衣无缝：「工具调用率是 0，同时 AI 还在回答」。

**它永远不会触发。** 原因是带 label 的 Counter 在**从未被 `inc` 过**时，
`/metrics` 里只有 `# HELP` / `# TYPE` 两行，**没有任何时间序列**：

```
# HELP tool_call_total AI 客服工具调用次数
# TYPE tool_call_total counter
（没有任何数据行）
```

于是 `sum(rate(...))` 返回**空向量**而不是 `0`，而「空 == 0」在 PromQL 里不成立。

**这条告警恰恰在它唯一该响的场景下失效**——工具一次都没被调用时，它不会响。

修法是 `or vector(0)`，把「没有序列」补成 0。并用 `prometheus_client` 直接
验证了「未 inc 的带 label Counter 确实不产生序列」这个前提。

这类失效最难发现：**配置语法完全正确、Prometheus 不报错、面板上只是"没有数据"，
而你以为有人在盯着。**

### 64. 监控配置本身有测试吗（这题能体现层次）

有。`ops/` 下的 YAML/JSON 原本**没有任何运行时覆盖**——写错一个指标名，
不会有任何反馈。

新增 `tests/test_monitoring_config.py` 8 条：

- 告警引用的每个指标必须真实存在于 `metrics.py`
- 面板引用的每个指标同理
- `AiToolSilent` 必须带 `or vector(0)` 兜底
- **不允许对 `result="empty"` 报警**（那是正常业务状态，报警会变成狼来了）
- 面板 id 不重复

并且做过变异验证：把 `or vector(0)` 去掉，测试立刻变红。
**只做正向断言的话，一个永远返回 0 的校验函数也能让测试全绿。**

### 65. 加了工具之后，测试怎么分层

四层，各管一件事：

| 层 | 文件 | 管什么 |
|---|---|---|
| 组件 | `test_ai_tools.py` | 越权、降级、不阻塞事件循环 |
| 策略 | `test_tool_eval.py` | 不筛选、注入的是真数据、有上界 |
| 观测 | `test_tool_observability.py` | 指标打在对的 label 上、日志字段能落盘 |
| 配置 | `test_monitoring_config.py` | 面板/告警没写错 |

**刻意区分「组件」和「策略」**：越权是组件性质（可以离线断言），
「政策问题会不会冒出订单号」是策略性质（必须真实模型，放在 `scripts/` 不进 CI）。

---

## 十三、这次改造最值钱的三条负面结论

> 都能在 [`docs/ai-tools-baseline.md`](ai-tools-baseline.md) 里找到证据。

1. **评测集和实现出自同一双手时，它是自证的。**
   20/20 不是好消息，它可能只说明你的用例用了你的措辞。
   留出集才是检验工具——我用它把整个路由设计推翻了。

2. **守卫一个死函数等于没守。**
   删掉闸门后，测试里短暂留过 `assert _should_consider_tools(q) is True`。
   那个函数已经没有调用方，断言它返回 True 只说明死代码还活着，
   不说明系统任何行为。守卫要断言**真实入口**。

3. **「空 == 0」在 PromQL 里不成立。**
   没有时间序列不等于值为 0。这是监控里最隐蔽的一类失效：
   告警永远不响，而且不报错。

---

## 十四、AI 客服的会话管理（一个真实用户反馈引发的修复）

### 66. 用户反馈「点新对话旧对话就不见了」，你怎么定位的

先说结论：**不是错觉，数据真的被删了。**

定位方式是先复现、再确认服务端到底发生了什么。用户描述是「不见了」，
但我没有停在「前端没渲染」这个假设上，而是直接调接口验证：

```
1) 建会话 → 发一条消息
2) GET /sessions/{id}/messages  →  200，2 条消息，会话存在
3) DELETE /sessions/{id}        →  200 {"message":"已删除会话"}
4) 再 GET 同一个 id             →  404，已不存在
```

第 3 步是关键：前端 `newConversation` 里写的是：

```js
await fetch(`/api/v1/ai-chat/sessions/${sessionId.value}`, { method: 'DELETE' })
reset()
```

它把「切换会话」实现成了「删掉当前会话再开一个新的」。而 `reset()` 还会生成
新的 UUID 覆盖 localStorage，**旧 sessionId 从此没有任何入口能找回来**。

### 67. 为什么这个 bug 能一直存在

因为功能的另一半根本没接上。

`chat_service.list_user_sessions` 这个函数是写好的（查询当前用户的会话、
按 `updated_at` 排序），但 **grep 整个 `app/api/` 没有任何路由调用它**。
也就是说：

- 服务端有能力列出你的所有历史会话
- 但**没有任何接口把它暴露出来**
- 前端自然也没有「历史会话列表」这个界面

于是形成一种很难受的状态：**存着的看不见，看得见的点一下就没了。**
我判断这不是「故意做成一次性的」，依据是表结构——`ChatSession` 有 `title`、
`updated_at` 排序，匿名会话还有「登录后认领」的逻辑，这些全是为
「历史留存」准备的，只是没做完。

### 68. 怎么修的（改动分三层）

**后端**：新增 `GET /api/v1/ai-chat/sessions`，返回会话列表（id / 标题 /
最后一条消息预览 / 消息数 / 更新时间）。

两个设计点：

- **只返回当前登录用户自己的会话**。这是个「返回集合」的接口，最容易写成
  `db.query(ChatSession).all()`，那样任何登录用户都能看到别人的对话。
- **未登录返回空数组，而不是 401**。AI 客服本来就允许匿名使用，
  前端打开面板会无条件拉一次列表——返回 401 会让控制台多一条报错，
  而 e2e 断言「控制台零报错」。

**前端 store**：`newConversation` 改成**只换 sessionId，不发 DELETE**。
删除变成独立的 `deleteSession`，只在用户点删除按钮时才调用。

**前端 UI**：客服面板头部加「历史」入口，展开后是会话列表，每条右侧有删除按钮，
带二次确认。

### 69. 列表接口的 N+1 是怎么避免的

预览需要「每个会话的最后一条消息」。最直觉的写法是遍历会话再逐条查，
50 个会话就是 51 次查询。

我的做法是一次性把这批会话的所有消息按 `(session_id, id)` 取回来，
在内存里按 `session_id` 归组。因为列表本身有 `limit`，数据量可控。

并且写了一条用例守住它——用 SQLAlchemy 的 `before_cursor_execute` 数 SQL 条数，
造 10 个会话后断言查询数**小于 10**（而不是 `1 + 10`）：

```python
event.listen(engine, "before_cursor_execute", _count)
...
assert len(statements) < 10, f"疑似 N+1：\n{...}"
```

### 70. 排序为什么不能只按 updated_at（一个容易被忽略的点）

`updated_at` 是 `DATETIME`，**只到秒**。同一秒内创建的多个会话，
单列排序在 SQL 层面是**未定义**的——分页或刷新后列表会跳动，
看起来像「对话消失又出现」。

修法是加一个稳定的次级排序键：

```python
.order_by(ChatSession.updated_at.desc(), ChatSession.id.desc())
```

我是在写测试时撞到这个的：测试里 sleep 了 10ms 再建第二个会话，
结果顺序反了。**不是 sleep 不够长，是秒精度根本区分不了**——
用 sleep 去凑时间只会让用例变成「赌时钟精度」。
所以后来改成在测试里**显式指定** `updated_at`，让用例测的是排序逻辑本身。

### 71. 一个只有量几何位置才看得见的布局 bug

修完之后我自己截图看效果，历史面板渲染得很正常。但我量了一下位置：

```
历史面板展开后：
  输入框  y = 900.78
  窗口底边      = 876
  视口高度      = 900
```

**输入框被顶出了窗口**（超出 24px），实际表现是「一打开历史就发不了消息」。
截图上看不出来，因为历史面板本身画得好好的，输入框只是被裁掉了。

根因是 Element Plus 的 `el-card` 内部还套了一层 `.el-card__body`，
**真正承载 flex 子项的是这一层**，而它默认 `min-height: auto`——
拒绝收缩到内容以下。历史面板一展开，对话区不肯让位，就把输入框顶出去了。

修法是两处缺一不可：

```css
.chat-window :deep(.el-card__body) {
  flex: 1;
  min-height: 0;      /* 允许收缩 */
  display: flex;
  flex-direction: column;
  overflow: hidden;
}
.chat-messages { flex: 1; min-height: 0; }
```

### 72. 这条布局用例我写错过一次，值得单独讲

第一版用例没登录就去量位置，跑过了。但我做变异验证（把修复拆掉）
**它还是通过**——因为未登录时后端返回空列表，历史面板只有一行
「还没有历史会话」，高度几十像素，根本压不到对话区。

也就是说：**这条用例在任何情况下都会通过，它守不住任何东西。**

改法有两个：

1. 先登录，让历史面板真的有内容；
2. 加一条前置断言 `historyBox.height > 150`——**如果历史面板没撑起来，
   后面的几何断言毫无意义**，必须先证明前提成立。

改完再做变异验证，这次真的红了（`Received: 66.59`）。

> 这跟 Q38b 的「断言必须能失败」是同一个道理。写完之后要反问一句：
> **这条用例在功能坏掉时会红吗？** 如果不会，它带来的只是虚假的信心。


