# Online Mall —— 基于 LangChain 的 AI 智能客服商城系统

[![CI](https://github.com/TheQing1/online-mall-system/actions/workflows/ci.yml/badge.svg)](https://github.com/TheQing1/online-mall-system/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.11-3776AB.svg)](backend/requirements.txt)
[![Vue](https://img.shields.io/badge/Vue-3-42b883.svg)](frontend/package.json)

前后端分离的 B2C 在线商城，交易闭环完整（多规格 SKU → 下单 → 模拟支付 → 发货 → 退款审核），
并集成了一个基于 **LangChain + RAG + DeepSeek** 的 AI 智能客服：本地 BGE 向量化、
向量 + BM25 混合检索、可选交叉编码器重排、SSE 流式回答。

## 亮点速览

- **并发正确性**：库存扣减用 `UPDATE ... WHERE stock >= ?` 原子条件更新 + `rowcount`
  判断；在**真实 MySQL/InnoDB** 上实测 8 线程抢 3 件库存恰好成交 3 单、同一订单
  5 次并发支付恰好成功 1 次。
- **检索效果可量化**：自建 22 篇知识文档 + **51 条评测集**，在同一套评测、同一条线上
  代码路径上测出三级提升：纯向量 recall@1 84.3% → BM25 混合检索 90.2% →
  加交叉编码器重排 **92.2%，且 recall@3 达到 100%**。
- **工程化**：165 个 pytest 用例（覆盖率 77%）+ 33 个前端 vitest 单测 +
  22 个 Playwright 端到端用例（真浏览器、断言控制台零报错、含移动端视口）；
  Alembic 迁移**可回滚**（有真实 MySQL 往返用例）；
  GitHub Actions 一条流水线跑完全部检查。
- **移动端可用**：全站响应式（自适应网格 + 媒体查询），375px 视口下有专门的
  e2e 断言「无横向溢出」与「AI 客服窗完整落在视口内」——这些用桌面视口永远测不出来。
- **抗读压力与防滥用**：商品读路径走 Redis 缓存（50 并发实测 P99 51ms → **23ms**），
  击穿 / 穿透 / 雪崩各有对应防护；全站限流 + 分接口配额；关单任务用分布式锁串行化
  并拆成独立 worker；Redis 不可用时只丢缓存和限流，不影响业务。
- **AI 链路可观测**：检索 / 重排 / 首 token / token 消耗分四段埋点，每轮问答打一条
  结构化日志（`rewritten_query`、`retrieval_ms`、`best_score`、`ttft_ms`、
  `prompt_tokens`…），**一次问答即可回答「慢在哪、为什么答不上、花了多少钱」**；
  配 6 块 Grafana 面板与 6 条 AI 专属告警，专门盯「不报错但答得越来越差」的静默劣化。
- **AI 客服能查真实订单（工具调用）**：登录用户提问时去查**自己的**订单，
  把真实订单号 / 状态 / 金额带进回答。身份由闭包注入、不出现在工具参数里
  （让模型没有能力查别人的订单）；工具只读，写操作留在页面。
  **不做事前路由**——这是被实测推翻后改的：决策轮一次往返 1.16 秒，
  而工具本身只要 1.15 毫秒，5 条订单的注入成本仅约 203 token。
  过程见 [`docs/ai-tools-baseline.md`](docs/ai-tools-baseline.md)。
- **交付**：一条命令从裸机部署到线上（校验配置 → 备份 → 构建 → 迁移播种 → 预热模型 →
  起服务 → 自检），有域名则自动签发并续期 HTTPS 证书；配套 `backup.sh` / `rollback.sh`
  实现**可回滚的部署**（迁移前自动备份、恢复前校验完整性）。
- **依赖安全治理**：`pip-audit` 扫描进 CI，采用**基线模式**——新增漏洞立即失败，
  存量漏洞集中登记并逐条说明「为什么不升、什么时候必须升」（见
  [`scripts/BASELINE.md`](scripts/BASELINE.md)），配 Dependabot 自动升级。
  **只防自己写的代码、不防第三方依赖，是很典型的安全盲区。**

## 界面速览

| 商城首页 | 商品详情（多规格 SKU） |
|---|---|
| ![商城首页](docs/screenshots/mall-home.png) | ![商品详情](docs/screenshots/mall-product-detail.png) |

| AI 客服（多轮 + 商品卡片 + 流式输出） | 购物车 |
|---|---|
| ![AI 客服](docs/screenshots/mall-ai-chat.png) | ![购物车](docs/screenshots/mall-cart.png) |

| 管理后台 · 数据概览 | 管理后台 · 登录 |
|---|---|
| ![后台看板](docs/screenshots/admin-dashboard.png) | ![后台登录](docs/screenshots/admin-login.png) |

| 搜索结果 | 搜索自动补全 |
|---|---|
| ![搜索结果](docs/screenshots/mall-search.png) | ![搜索补全](docs/screenshots/mall-search-suggest.png) |

| 移动端首页（375px） | 移动端 AI 客服（375px） |
|---|---|
| ![移动端首页](docs/screenshots/mobile-home.png) | ![移动端客服](docs/screenshots/mobile-ai-chat.png) |

> 截图由 `npm run test:e2e` 的 Playwright 用例自动产出，所以不会随界面改动而过期。

## 技术栈

| 层级 | 技术 |
|------|------|
| 商城前端 | Vue3 + Element Plus（按需引入）+ Vite + Pinia |
| 管理后台 | Vue3 + Element Plus + Vite（独立入口，`/admin/` 子路径部署） |
| 后端 API | FastAPI + SQLAlchemy 2.0 + Pydantic v2 |
| 数据库 | MySQL 8.0（Alembic 迁移管理，14 张表） |
| 缓存/限流/锁 | Redis 7（不可用时自动降级为无缓存、不限流） |
| 检索 | 向量召回 + BM25（jieba 分词）加权融合，可选交叉编码器重排 |
| AI | LangChain 0.3.x · BGE `bge-small-zh-v1.5`（本地部署）· DeepSeek · Tool Calling |
| 向量存储 | ChromaDB（原生客户端，本地持久化） |
| 可观测性 | 结构化日志 + request_id + Prometheus + Grafana + 告警规则 |
| 部署 | Docker Compose + Nginx（多阶段构建、非 root、HEALTHCHECK、自动迁移 + 种子数据） |
| 质量 | pytest + httpx + Playwright + ruff + ESLint + GitHub Actions |

## 功能概览

**商城前台**

- 首页：Banner 运营位（后台可管理）+ 分类导航 + 热销推荐
- 商品：多规格 SKU（独立价格/库存）、收藏、详情图
- 搜索：查询理解分层（形式归一化 / jieba 分词 / 同义词表）+ 相关度排序 + **输入即补全**
  （防抖 + 请求序号防竞态 + 键盘上下键导航，拼音/中文单字都能命中）
- 购物车 / 下单 / 页面化模拟收银台（30 分钟未支付自动关单并回补库存）
- 订单：取消、确认收货、申请退款（审核流转 + 库存销量回滚）
- 用户：注册登录、地址管理、我的订单、我的收藏
- AI 客服：多轮会话（历史持久化）、检索改写、商品推荐卡片、流式输出；
  **能查自己的订单**（工具调用，见下方「AI 客服的工具链」）；
  **历史会话列表**（可切回旧对话、可单独删除）

**管理后台**

- 数据看板（用户 / 订单 / 销售额 / 退款待处理）、分类与用户管理
- 商品管理：CRUD + 上下架 + 多 SKU 规格/价格/库存编辑
- 订单管理：筛选、状态流转、详情、退款审核
- Banner 运营位管理；知识库文档 CRUD + 批量导入（增量同步向量索引）
- RAG 评测：测试用例管理 + 一键评测召回命中率

## AI 客服的工具链

客服不只是复述知识库——登录用户提问时，它会去查**当前用户自己的订单**，
把真实的订单号、状态、金额带进回答。

**它解决什么问题**：用户问「我的订单到哪了」，改造前只能去知识库翻一篇讲配送
时效的文档、回一句「请提供订单号」——而订单号它本来就有条件自己查。

**设计上三个刻意的决定**（都有代码注释与测试守着）：

1. **身份不出现在工具参数里**。`query_my_orders(status)` 的签名里没有任何身份字段，
   `user` 由闭包注入。让模型「没有能力」查别人的订单，比让它「被要求不要查」可靠——
   后者经不起 prompt 注入。有一条用例专门断言参数表里只有 `status`。
2. **工具只读**。退款、取消、支付这类写操作**不进工具**：SSE 流里执行写操作失败后
   没有回滚路径，而且用户看不见「AI 替你退了款」。这些操作留在页面上由用户自己点。
3. **不做事前路由**。不判断「这句话要不要查订单」，而是**有用户就查、就注入**，
   由模型在生成时判断用不用。

第 3 条是**被实测推翻后改的**，过程记录在
[`docs/ai-tools-baseline.md`](docs/ai-tools-baseline.md)：

- 先做过「模型决策轮」，准确率 9/10，但一次往返要 **1.16 秒**，
  而工具本身只要 **1.15 毫秒**——延迟全花在「要不要调用」这个判断上；
- 于是改成关键词闸门，自建评测集 20/20 全过；但用一批**没照着模式表写**的
  口语问句做留出测试，12 条只中 1 条。那 20/20 是自证；
- 最后量化了真实代价：5 条订单只让 prompt 长 **406 字符（约 203 token）**，
  查库 **P99 3.07ms**。**花一秒多去省两百个 token，是笔亏本买卖。**

真实模型端到端验证 **5/5**，且「满多少钱包邮」这类政策问题的回答里
**不会冒出订单号**。

**可观测性**：每轮问答一条结构化日志带 `tool_calls` / `tool_ms` / `tool_ok`；
指标分 `ok` / `empty` / `error` 三档（空结果和失败必须分开，否则看不出是不是故障）；
工具链面板 2 块 + AI 告警 3 条，其中 `AiToolSilent` 专门盯「AI 在答但工具一次没被调用」这种
不报错的静默失效。

## AI 客服的历史会话

客服面板右上角有「历史」入口，列出你聊过的所有会话（标题 + 最后一条消息预览），
点进去可以切回旧对话，每条右侧可以单独删除。

**这里修过一个会丢数据的缺陷**：原先点「新对话」会直接对服务端发 `DELETE`
（见 `stores/chat.js` 的注释），把当前对话从数据库里**物理删除**，
而界面上没有任何入口能找回来。同时 `chat_service.list_user_sessions` 虽然写好了，
却没有任何路由调用它——**会话存在库里，但用户永远看不到**。

现在的行为：

- 「新对话」只切换 sessionId，**不删任何数据**，旧会话留在历史列表里；
- 删除是**显式**动作，带二次确认，只删用户明确点的那一条；
- 列表只返回**当前登录用户自己**的会话。匿名会话不出现（没有归属主体，
  仅靠 UUID 不可猜性保护，不该被枚举）；未登录调用返回空数组而不是 401，
  这样前端拉列表不会在控制台留下一条报错。

顺带修掉一个只有量几何位置才看得见的布局缺陷：`el-card` 内部还有一层
`.el-card__body` 才是真正的 flex 容器，它默认 `min-height: auto`、拒绝收缩，
历史面板一展开就把输入框顶到窗口外（实测 `y=900.78`，窗口底边 876）——
**表现为「一打开历史就发不了消息」**，而截图上看一切正常。
`e2e/ai-chat-history.spec.js` 里有一条断言几何位置的用例守着它。

## 快速开始

### Docker 一键启动（推荐）

```bash
cp .env.example .env                      # 里面标了【必须改】的两项，本地随便填也行
DEEPSEEK_API_KEY=sk-xxx docker compose up -d --build

# 商城 http://localhost          管理后台 http://localhost/admin/login
# 接口文档 http://localhost:8000/docs
```

五个服务：`mysql` / `redis` / `backend`（API）/ `worker`（定时关单）/
`web`（Nginx + 两个前端产物）。首次启动会自动迁移、写入 59 个商品的种子数据，
并下载约 100MB 的 BGE 模型，等几分钟是正常的。

想再看一眼监控面板：`docker compose --profile observability up -d`
（Prometheus `:9090`，Alertmanager `:9093`，Grafana `:3000`）。

想让告警真的**推送出来**（默认只在面板里可见）：在 `.env` 里填一个 webhook 地址，

```bash
# 钉钉 / 企业微信 / Slack 的群机器人都是 webhook，填 URL 即可
ALERT_WEBHOOK_URL=https://oapi.dingtalk.com/robot/send?access_token=xxx
```

然后 `docker compose --profile observability up -d alertmanager` 重建即可。
不填也能正常工作——只会在 Alertmanager 日志里留下投递失败的记录。

<details>
<summary>国内构建慢的话，换上 pip / npm 镜像源</summary>

镜像加速器只管「拉基础镜像」这一段，构建里的 pip / npm 下载要靠这两个参数：

```bash
docker compose build \
  --build-arg PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple \
  --build-arg NPM_REGISTRY=https://registry.npmmirror.com
```

后端依赖里的 torch 已经钉成 CPU 版（模型本来就跑在 CPU 上），不钉的话会多下
3~4GB 用不到的 CUDA 库。即便如此，首次构建仍要下几百 MB。

</details>

### 本地开发（不用 Docker）

```bash
# 1) 数据库：MySQL 8.0 建库后迁移 + 种子数据
cd backend && cp .env.example .env
alembic upgrade head && python -m app.core.seed

# 2) 后端
uvicorn app.main:app --reload --port 8000

# 3) 两个前端
cd frontend && npm install && npm run dev    # http://localhost:5173
cd admin    && npm install && npm run dev    # http://localhost:5174/admin/
```

Redis 是可选的：不启也能跑，缓存/限流/锁会自动降级，只是性能和防滥用能力打折。
完整的环境变量清单见 `backend/.env.example`。

### 默认账号

| 角色 | 用户名 | 密码 |
|------|--------|------|
| 管理员 | admin | admin123 |
| 演示用户 | demo | demo123 |

## 部署到服务器

一台能跑 Docker 的 Linux 服务器（**内存建议 ≥ 4G**，见下方实测）就够了，有域名则自动配 HTTPS：

```bash
git clone https://github.com/TheQing1/online-mall-system.git && cd online-mall-system
sudo bash deploy/bootstrap.sh
```

脚本会依次做完：装 Docker → 生成随机数据库口令与 JWT 密钥 → 校验配置 → 构建镜像 →
起 MySQL/Redis → 迁移与种子数据 → 预热 Embedding 模型 → 起全部服务 → 跑一遍部署自检。
也可以无人值守：

```bash
DOMAIN=mall.example.com DEEPSEEK_API_KEY=sk-xxx sudo -E bash deploy/bootstrap.sh
```

不填 `DOMAIN` 就是 HTTP 模式（用 `http://服务器IP` 访问）；填了则由 Caddy 自动向
Let's Encrypt 申请并续期证书，前提是域名已解析到本机且 80/443 可从公网访问。

部署完可以随时自检或重置演示数据：

```bash
BASE_URL=https://你的域名 sh deploy/smoke.sh   # 从用户入口走一遍关键链路
sudo bash deploy/reset-demo.sh                # 被写乱后一键恢复初始数据
```

### 资源占用（Docker 实测）

用 `docker stats` 在完整起栈后实测（`docker compose up -d`，模型加载完毕并跑过几轮
AI 问答后的稳态）：

| 服务 | 常驻内存 | 说明 |
|---|---|---|
| backend | **~660 MB** | API + 本地 BGE 模型（加载后比空跑多约 360 MB） |
| mysql | ~460 MB | 8.0 默认 `innodb_buffer_pool_size=128MB` |
| worker | ~95 MB | 只跑关单任务，**不加载模型** |
| web (nginx) | ~17 MB | 静态产物 + 反代 |
| redis | ~12 MB | 缓存/限流/锁状态 |
| **小计** | **~1.25 GB** | 默认部署（不含监控） |
| + 监控栈 | **+85 MB** | Prometheus 30 + Grafana 57（`--profile observability`） |
| + 重排模型 | **+650 MB** | 仅当 `RAG_RERANK_ENABLED=true` |

所以：**2G 能启动但没余量**——模型首次加载时 RSS 会冲到 1.3G 上下，再遇到构镜像或
系统缓存就容易 OOM。**4G 是稳的起点**；要开重排模型或跑 CI/构建，建议 6G。

两个值得注意的点：

- **backend 与 worker 是同一镜像的两个进程，但只有 backend 加载模型**。
  也因此**不能靠加 backend 副本来水平扩展**——每个副本都要再吃 660 MB。
  真要扩，得把 embedding 拆成独立服务。
- 重排模型（`bge-reranker-base`，约 1.1GB）比 embedding 模型大得多，
  实测加载后从 504 MB 涨到 1139 MB。它的收益是 recall@3 98% → 100%，
  所以做成了开关而不是默认开——内存紧的机器不该为这 2% 付费。

### 备份与回滚

`bootstrap.sh` 在跑 `alembic upgrade head` **之前会自动备份数据库**——因为迁移里
有真实的 `DROP COLUMN` / `DROP TABLE`，升级失败时数据不可恢复。首次部署（库为空）
会跳过这一步。

也可以手动操作：

```bash
bash deploy/backup.sh                  # 备份，默认保留最近 10 份
bash deploy/rollback.sh                # 列出可用备份
bash deploy/rollback.sh --latest       # 恢复最近一份
bash deploy/rollback.sh --latest --dry-run   # 先看会做什么
```

两条设计上的讲究：

- **备份产物要能被验证**：只写文件不算备份。`backup.sh` 会做 `gzip -t` 完整性检查、
  断言转储里含 `CREATE TABLE`，并生成 `.sha256`；`rollback.sh` 恢复前会校验它——
  「备份了但恢复不了」比没有备份更糟，因为它给了你错误的信心。
- **回滚前先备份现状**：`rollback.sh` 会先给当前库做一份快照再覆盖。万一选错了
  备份文件，还有后悔的余地。

> 本脚本只恢复**数据**。如果事故起因是代码，还需要 `git checkout <commit>` 后重新
> build——两者是不同的事，不要混为一谈。

> 部署这套东西的设计取舍、踩过的坑、以及「哪些环节真的验证过」，
> 都写在 [`docs/engineering-notes.md`](docs/engineering-notes.md)。

## 实测结果

**并发正确性**（`pytest -m mysql -v`，MySQL 8.0 真实 InnoDB）

| 场景 | 结果 |
|------|------|
| 8 线程并发抢 3 件库存 | 恰好 3 单成功，SKU 与商品聚合库存同时归零 |
| 同一订单 5 次并发支付 | 恰好 1 次成功，销量只累加 1 |
| 删除已被下单的商品 | 抛出 IntegrityError（证明服务层的拦截是必要的） |

失败的线程只接受 `库存不足 / 状态不允许` 这种业务错误，其他异常一律抛出，
避免「恰好 3 单成功」是因为别的原因失败而侥幸通过。

**RAG 召回率**（`pytest -m rag_quality -s`，真实 BGE 模型，22 篇文档 / 51 条用例）

| 检索策略 | recall@1 | recall@3（进 Prompt 的 top-3） |
|----------|----------|------------------------------|
| 纯向量 | 84.3% | 94.1% |
| **向量 + BM25 融合（当前默认）** | **90.2%** | **98.0%** |
| 再加交叉编码器重排（`RAG_RERANK_ENABLED=true`） | **92.2%** | **100%** |

**读路径压测**（`locust -f backend/loadtest/locustfile.py`，50 并发 / 30 秒 / 单 worker）

| 指标 | 关闭 Redis 缓存 | 开启 Redis 缓存 |
|---|---|---|
| 总请求数 / 失败数 | 4455 / 0 | 4547 / 0 |
| 中位数 | 8 ms | **5 ms** |
| P95 | 25 ms | **11 ms** |
| P99 | 51 ms | **23 ms** |

省下来的是延迟与尾延迟，不是吞吐——50 并发还没压到单 worker 的瓶颈。
这三张表的解读方式、以及各自不覆盖什么，见
[`docs/engineering-notes.md`](docs/engineering-notes.md)。

## 运行测试

```bash
cd backend && pip install -r requirements-dev.txt
pytest                                    # 165 个用例，其中 118 个不需要 MySQL / Redis / 联网
pytest -m "mysql or redis" -v             # 20 个集成用例：真实 MySQL 与 Redis
pytest --cov=app --cov-report=term-missing
ruff check .                              # 静态检查

cd frontend && npm run lint && npm run build
cd admin    && npm run lint && npm run build
```

前端有 **24 个 vitest 单元测试**，覆盖两块最容易坏、又最不容易被 e2e 覆盖的胶水逻辑：
**SSE 流式分帧状态机**（跨 chunk 截断、多帧粘包、新旧协议混用、错误帧）和
**axios 拦截器的错误分流**（哪些错误弹全局提示、401 何时跳登录、登录接口为何要例外）。
这两块一旦出错，表现是「AI 回答缺字」「登录失败把表单冲掉」，用户在真实环境里很难复现。

```bash
cd frontend && npm run test:unit      # 24 个用例，约 1 秒
```

端到端用例跑在**生产构建产物**上，覆盖首页渲染、商品详情、搜索、登录、购物车、
AI 客服面板、后台登录与看板，并断言**控制台没有任何报错**——组件没注册、
`v-loading` 指令没注册、资源 404、按需引入后样式没进来，都是它抓出来的。

另有一个 **移动端 project（375×812）**，断言「没有横向溢出」和「AI 客服窗完整落在视口内」。
加它的直接原因是：全站曾经一条 `@media` 都没有，固定 4 列网格和写死 400px 宽的客服窗
在手机上会横向溢出——而桌面端 1440 视口永远发现不了。

```bash
# 需要先起三个服务：后端 :8000（配额调大，否则 E2E 自己会撞上限流）、
# 商城 :5173、后台 :5174（都跑 npm run build && npm run preview）
cd frontend && npm run test:e2e                      # 全部
cd frontend && npm run test:e2e -- --project=mall-mobile  # 只跑移动端
```

CI 里有一个独立的 `e2e` 任务跑这套用例（起 MySQL + Redis + API + 两个前端），
所以截图每次都会跟着重新生成。本地跑之前的环境准备见
[`docs/engineering-notes.md`](docs/engineering-notes.md) 第七节。

## 项目结构

```
├─ frontend/            # 商城前台 (Vite :5173)
├─ admin/               # 管理后台 (Vite :5174，生产构建至 /admin/)
├─ backend/
│  ├─ app/api           # 路由层（REST + SSE）
│  ├─ app/services      # 业务层（含搜索查询理解 search.py）
│  ├─ app/models        # SQLAlchemy 模型（14 张表）
│  ├─ app/ai            # RAG 链路（retriever / reranker / rag / indexer）
│  ├─ app/core          # 配置/安全/缓存/限流/锁/日志/指标/后台任务/商品目录
│  ├─ alembic           # 数据库迁移
│  ├─ tests             # 165 个 pytest 用例
│  ├─ loadtest/         # Locust 压测脚本
│  └─ static/products/  # 商品图（文件名 = 商品 slug）
├─ deploy/              # 部署脚本、配置校验、部署自检、备份与回滚、Caddyfile
├─ scripts/             # 依赖漏洞扫描与基线（BASELINE.md）
├─ docs/                # 工程笔记、面试问答、简历文案、截图
├─ web/                 # Nginx 配置 + 前端产物 Dockerfile
└─ docker-compose*.yml  # 基线 / 生产加固 / 自动 HTTPS
```

## 已知不足

诚实地列在这里，避免面试时被动：

- **依赖里有 23 条已知漏洞未修**（`scripts/BASELINE.md` 有逐条说明）。
  绝大多数是 `starlette` / `python-multipart`（受 FastAPI 0.115 的版本约束，
  升级必须连同框架一起跨大版本），另有 5 条散在 `langchain` 生态的 0.3.x 残项
  （修复需升到 1.x，属独立迁移）。这些 CVE 的利用前提多为特定配置，
  本项目 demo 形态下暴露面有限，但**上生产前必须处理**。
  已完成的治理：`python-jose` → PyJWT 消掉 5 条；LangChain 生态整组升级
  （含 `langchain-huggingface` 0.1.2→0.3.1）再消掉 6 条。累计 39 → 23 条；
- 备份脚本只覆盖 MySQL。Redis（缓存/限流状态）与上传的商品图没有纳入备份范围；
- 回滚只回滚数据，代码回滚需要手动 `git checkout` + 重新构建，没有做成一键脚本；
- 重排只在 CPU 上跑（每条问题约 0.6 秒），也没做重排结果缓存；上生产要么换 GPU，
  要么换更小的 cross-encoder；
- 前端仍是纯 JS、没有 TypeScript；单测覆盖了 SSE 分帧与拦截器两块核心胶水逻辑，
  但**页面组件内部（SKU 匹配、表单校验）仍没有单测兜着**，端到端也只到「页面能用」这层；
- JWT 存 localStorage、无 refresh token；HTTPS 取决于部署时填没填 `DOMAIN`，
  没域名就是纯 HTTP，nginx 里的 HSTS 也仍是注释状态；
- 缓存是 Redis 单级 + 进程内单飞：Redis 挂掉的降级期内读请求会直接压到 MySQL，
  多副本时单飞只在进程内生效；
- 限流是固定窗口，窗口边界可能出现两倍突发，也没有按用户等级/接口成本做差异化配额；
- 告警已接 Alertmanager（webhook，支持钉钉/企微/Slack），并配了 severity 分流与
  抑制规则；但**没有指标长期存储**（Prometheus 只保留 15 天，没有 Thanos/VictoriaMetrics
  这类远端存储），跨季度趋势看不出来；
- **AI 链路有指标但没有 trace 采样**：一次问答的日志是完整的一行，但跨多次问答的
  会话级分析（例如「同一个用户反复问同一个问题」）还没有做；
- **BGE 模型冷启动要 7~9 秒**（首个请求包含模型加载），目前只靠部署脚本预热缓解，
  没有做「模型就绪才接流量」的 readiness 区分；
- 模型缓存首次启动需联网从 ModelScope 下载约 100MB，网络不通就是起不来；
- 上传做了扩展名白名单 + 文件头（魔数）校验，但魔数挡不住精心构造的多格式文件；
  商品图仍存本地盘，生产应上对象存储。

## 文档

| 文件 | 内容 |
|---|---|
| [`docs/engineering-notes.md`](docs/engineering-notes.md) | 设计取舍、部署运维做法、修复记录、验证边界 |
| [`docs/ai-tools-baseline.md`](docs/ai-tools-baseline.md) | 工具链改造：两次被数据推翻的设计、留出集证据、成本实测 |
| [`docs/interview-qa.md`](docs/interview-qa.md) | 72 个面试问答（与代码同步维护） |
| [`docs/resume-project.md`](docs/resume-project.md) | 简历描述三版 + 数字证据索引 + 负向结论 |

## 许可

[MIT](LICENSE)
