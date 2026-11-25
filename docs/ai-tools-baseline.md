# AI 工具链改造 · 验证报告

> 分支 `feat/ai-tools`，起点 commit `404efcf`。
> 本文记录**验证过程与结论**，包括两次被数据推翻的设计。

---

## 一句话结论

**工具链可行，但最终落地的方案和我最初的规划完全不同。**

最初规划是「规则闸门 + 模型决策轮」。实测下来这个设计是错的，先后被两组数据推翻，
最后落到一个更简单的方案：**不做路由，有用户就查、就注入，把「用不用」交给模型判断。**

---

## 一、基线（改造前）

| 项 | 值 |
|---|---|
| 后端用例 | 125 passed / 13 skipped（合计 138） |
| recall@1 / recall@3（hybrid） | 90.2% / 98.0% |
| recall@1 / recall@3（vector） | 84.3% / 94.1% |
| recall@1 / recall@3（hybrid+rerank） | 92.2% / 100.0% |

> **测试环境坑**：pytest 默认临时目录 `C:\Users\luo\AppData\Local\Temp\pytest-of-luo`
> 在本机不可写，直接用 `pytest` 会报 48 个 `PermissionError`。这是环境问题、不是代码问题。
> ```bash
> cd backend && python -m pytest -p no:cacheprovider --basetemp="E:\code\Online Mall System\.pytest-tmp\run"
> ```

---

## 二、DeepSeek 工具调用可用性

**可用。** `bind_tools` + `ChatOpenAI` 在 `deepseek-flash` 上正常工作：

```python
[{'name': 'query_my_orders', 'args': {'status': 'all'},
  'id': 'call_00_...', 'type': 'tool_call'}]
```

单次往返 0.9–1.2 秒。

---

## 三、被推翻的设计（一）：模型决策轮

原设计让模型用 `bind_tools` 决定「要不要查订单」。

**准确率 9/10**，唯一误判是把「满多少钱包邮」当成订单查询（「多少钱」和订单金额语义相近，属真实歧义）。

**但延迟代价不可接受**：决策轮一次往返约 **1.16 秒**，而工具本身执行只要 **1.15 毫秒**。
也就是说订单类问题的 ttft 增量**几乎全部花在「要不要调用」这个判断上**。

三种配置实测（每问题 3 次取中位数，`scripts/ttft_probe.py`）：

| 配置 | 订单类 ttft |
|---|---|
| 串行 + 决策轮 | 2426 ms（+45%） |
| 并行 + 决策轮 | 3375 ms（+53%） |
| 规则闸门 + 直供 | 1509 ms（-2%） |

**顺带一个反直觉结论：并行决策轮和检索没有收益。**两者都走线程池，
检索那 0.3s 完全被决策轮的 1s 盖住，并行省下的时间淹没在网络抖动里——
改动后数据波动（+45% → +53%）反而比差异本身还大。**一长一短两个任务并行，
短的本来就在长的阴影里。**

---

## 四、被推翻的设计（二）：关键词闸门

既然决策轮太贵，我加了一层关键词表，只有命中「我的订单」「发货了」「到哪了」
这类词才去查。

**我写的评测集：20/20 全过。** 看起来完美。

**然后我写了一组没照着模式表的口语问句做留出测试：**

| 问句 | 闸门 |
|---|---|
| 查一下我那个单子 | ✗ 漏 |
| 货到了吗 | ✗ 漏 |
| 我订的东西什么时候能收到 | ✗ 漏 |
| 上周买的那玩意儿还在路上吗 | ✗ 漏 |
| 我那笔钱退回来了吗 | ✗ 漏 |
| 这单还能退不 | ✗ 漏 |
| 前天买的东西 | ✗ 漏 |
| 我付了款怎么没动静 | ✗ 漏 |
| 我那个单号呢 | ✗ 漏 |
| 刚买的东西还没到 | ✗ 漏 |
| 包裹到哪儿了 | ✓ 命中 |

**12 条只中 1 条。**

那 20/20 是**自证**：用例和实现出自同一双手，测的是我的措辞习惯，不是系统能力。
这正是「用补丁修一行 vs 用解法修一类」的分别——模式表本身就是补丁。

**也试过用现成的 BGE 模型做语义路由**（意图原型向量比相似度）：

- 正例 12/12 全中
- 反例 8 条误放 4 条（「退货要几天才能到账」「支持哪些支付方式」「你好」「发票怎么开」）
- 单次 7.1ms，成本不高但准确率不够

**结论：不做路由。**

---

## 五、最终方案：一律预取，让模型忽略无关内容

**核心认识：我一直在花 1.16 秒去省 203 个 token。**

确定性测量（`scripts/context_cost_probe.py`，不依赖网络）：

| 用户订单数 | 注入字符 | prompt 增量 | 约 token |
|---|---|---|---|
| 0 | 35 | 25 | 12 |
| 1 | 108 | 98 | 49 |
| 3 | 262 | 252 | 126 |
| **5（上限）** | **416** | **406** | **203** |

查库 + 格式化耗时：**P50 1.52ms / P99 3.07ms**。

所以现在的做法是：登录用户每轮都查一次订单、都注入。
prompt 里加两条规则让模型自己判断：

> 2. 【用户订单查询结果】**只在**用户询问他自己的订单时使用……
> 3. 用户问的是商城政策、商品参数、配送规则、闲聊时，**完全忽略**【用户订单查询结果】，
>    一个字都不要提订单号——那部分内容只是因为系统预取了，与当前问题无关。

**判断「要不要用这段数据」本来就是模型的强项，比任何关键词表都准。**

### 真实模型验证（`scripts/answer_probe.py`）

| 问题 | 期望 | 结果 |
|---|---|---|
| 我的订单到哪了 | 提到 ORD-E2E-001 | ✓ |
| 我的订单到哪了 | 说出「已发货」 | ✓ |
| 我最近买了什么 | 说出「罗技」 | ✓ |
| 我的退款处理得怎么样了 | 说出「退款审核中」 | ✓ |
| 退货要几天才能到账 | 政策问题答「3-5」 | ✓ |

**5/5 通过**，且反向验证「满多少钱包邮」的回答里**没有出现任何订单号**——
模型确实依照规则忽略了预取内容。

---

## 六、踩到并修掉的 bug

### 6.1 并行导致工具永远不生效

第一版并行写成「检索完成后，若决策任务还在跑就取消它」：

```python
try:
    results = await asyncio.to_thread(retrieve, ...)
finally:
    if not tool_task.done():
        tool_task.cancel()   # ← 每轮都执行
```

检索（0.3s）永远比决策轮（1s）先完成，于是**每一轮都把工具取消了**。
表现：不报错、不崩溃、SSE 正常结束，只是永远查不到订单。
被 `test_tool_execution_runs_off_event_loop` 抓到。

### 6.2 评测统计口径错误

`test_injected_context_stays_bounded` 数 `MANY-` 出现次数来判断订单条数，
但商品名里也含这个前缀，5 条订单被数成 10 条。改为只匹配 `订单号 MANY-\d+`。

---

## 七、当前状态

| 项 | 结果 |
|---|---|
| 后端用例 | **143 passed / 13 skipped**（基线 125 + 新增 18，零回归） |
| recall 三级 | **未变**：84.3/94.1、90.2/98.0、92.2/100.0 |
| ruff | 全部通过 |
| 真实模型端到端 | **5/5**，且政策问题无订单号泄漏 |
| 注入成本 | +203 token（5 条订单）、查库 P99 3.07ms |

### 关于 ttft

改造后多次测 ttft，**数据自相矛盾**：同一个「无工具」基线在不同轮次间相差 1 秒以上，
甚至出现「无工具比有工具更慢」——物理上不可能（少 200 token 不会更慢）。

这说明 **DeepSeek 的网络抖动（1~3 秒）远大于要测的差异**，3 次采样分辨不出来。
因此**不以 ttft 作为结论依据**，改用确定性指标（token 增量 + 查库耗时）。
如果要认真测 ttft，需要 20 次以上采样取分位数，且要在固定网络环境下做。

---

## 八、埋点与监控

指标、日志、面板、告警四层都落地了，并且**在真实运行时验证过一次**（不是只看代码）。

### 8.1 结构化日志

`ChatTrace` 新增 `tool_calls` / `tool_ms` / `tool_ok`，随每轮问答打进同一行 JSON。
真实跑一轮的输出：

```
tool_calls = 'query_my_orders'
tool_ms = 15.8
tool_ok = True
```

> **为什么 `tool_calls` 存成逗号拼接的字符串而不是 list**：`JsonFormatter`
> 只透传标量，list/dict 会被静默丢弃。这是本项目踩过的坑（「埋了点却看不到」），
> 有 `test_tool_fields_survive_json_formatter` 守着。

### 8.2 指标

`tool_call_total{tool_name,result}` 与 `tool_call_duration_seconds{tool_name}`。
真实运行后 `/metrics` 的实际输出确认落到了正确的 label 上：

```
tool_call_total{result="ok",tool_name="query_my_orders"} 1.0
tool_call_duration_seconds_bucket{le="0.025",tool_name="query_my_orders"} 1.0
```

`result` 分三档：`ok` / `empty` / `error`。**三者的处置方式完全不同**——
`empty` 是用户确实没订单（正常），`error` 才是故障。混成一个数字就永远查不出来。

### 8.3 面板

新增「AI 客服 · 工具链」一行两块：
- 工具调用结果分布（ok / empty / error）
- 工具耗时 P50/P95

### 8.4 告警（三条）

| 告警 | 条件 | 级别 |
|---|---|---|
| `AiToolFailing` | 工具失败率 > 20%，持续 10 分钟 | critical |
| `AiToolSlow` | 工具耗时 P95 > 200ms，持续 15 分钟 | warning |
| `AiToolSilent` | AI 在答，但工具 30 分钟内一次没调 | warning |

**刻意不对「工具返回空」报警**：新用户还没下单时它就是空，那是正常状态。
为它报警会变成狼来了，真故障反而被淹没。

### 8.5 一个差点写成「永远不会响」的告警

`AiToolSilent` 最初写成：

```promql
sum(rate(tool_call_total[15m])) == 0
and sum(rate(llm_time_to_first_token_seconds_count[15m])) > 0
```

**这条永远不会触发。** 原因是带 label 的 Counter 在**从未被 `inc` 过**时，
`/metrics` 里只有 `# HELP` / `# TYPE` 两行，**没有任何时间序列**。
于是 `sum(rate(...))` 返回**空向量**而不是 `0`，而「空 == 0」在 PromQL 里不成立——
这条告警恰恰在它唯一该响的场景（工具一次都没被调用）下失效。

我用 `prometheus_client` 直接验证了这一点：

```
带 label 的 Counter 从未 inc 时，是否出现在 /metrics 输出里: True
    # HELP probe_labelled_total test
    # TYPE probe_labelled_total counter
    （没有任何序列）
```

修法是 `or vector(0)`。这类失效最难发现——配置语法完全正确、Prometheus 不报错、
面板上只是「没有数据」，而你以为有人在盯着。

### 8.6 配置本身也有测试了

`ops/` 下的 YAML/JSON 原本**没有任何运行时覆盖**，写错一个指标名不会有任何反馈。
新增 `tests/test_monitoring_config.py` 8 条用例，包括：

- 告警引用的每个指标必须真实存在于 `metrics.py`
- 面板引用的每个指标同理
- `AiToolSilent` 必须带 `or vector(0)` 兜底（变异验证：去掉会红）
- 不允许对 `result="empty"` 报警
- 面板 id 不重复

---

## 九、改动清单

**新增**
- `backend/app/ai/tools.py` — 工具层（身份闭包注入、只读、异常降级）
- `backend/app/ai/tool_eval_dataset.py` — 问法数据集（含留出集）
- `backend/tests/test_ai_tools.py` — 12 条组件用例
- `backend/tests/test_tool_eval.py` — 6 条策略与注入用例
- `backend/tests/test_tool_observability.py` — 4 条指标与日志用例
- `backend/tests/test_monitoring_config.py` — 8 条监控配置用例
- `backend/scripts/tool_probe.py` — 决策准确率探针
- `backend/scripts/ttft_probe.py` — ttft 对比探针
- `backend/scripts/answer_probe.py` — 端到端回答验证
- `backend/scripts/context_cost_probe.py` — 注入成本确定性测量

**改动**
- `backend/app/ai/rag.py` — 工具取值、并行、`ChatTrace` 工具字段
- `backend/app/ai/prompts.py` — `{tool_context}` 与忽略规则
- `backend/app/api/ai_chat.py` — `_StreamUser` 身份传递
- `backend/app/core/config.py` — `rag_tool_mode`
- `backend/app/core/metrics.py` — `tool_call_total`、`tool_call_duration_seconds`
- `ops/grafana/dashboards/online-mall.json` — 工具链面板（id 20-22）
- `ops/prometheus/alerts.yml` — 三条工具告警

---

## 十、下一步

1. **工具数量增长时重估**：现在是「有工具就全查」，3 个以上工具时这个策略会失效
   （不可能把所有工具结果都塞进 prompt），届时必须回到模型决策，且要重新量延迟。
2. **告警未在真实 Prometheus 上验证过**：`promtool check rules` 没跑（本机无 promtool），
   目前靠 YAML 结构校验 + 指标名比对。上生产前应在真实实例上 `promtool check rules`
   并人为触发一次，确认真能收到通知。
3. **前端没有工具调用的可视化**：现在订单信息只体现在回答文本里。
   如果要做，可以在 SSE 里加一种事件类型推订单卡片（前端 `chat.js` 对未知
   `payload.type` 是静默忽略的，所以加新事件类型不会破坏现有协议）。

---

## 十一、收尾时又改了一次守卫测试

删掉闸门后，`tests/test_tool_eval.py` 里短暂留过：

```python
assert rag._should_consider_tools(q) is True
```

这条**没有守住任何东西**。那个函数已经没有调用方了，断言它返回 True
只说明「死代码还活着」，不说明系统任何行为——比如有人把
`_decide_tools` 改成「只有含『订单』两字才查」，这条测试照样全绿。

改成直接断言真实入口：

```python
context, _names = _run_decide(db, question, user, trace)
assert context and "GATE-001" in context
```

对「满多少钱包邮」「你好」这类问题也要求返回非空上下文。任何把筛选重新塞回
链路的改动（包括改函数签名加一个「要不要查」的布尔）都会让它失败。

**教训：守卫要对着行为，不要对着某个恰好存在的函数。** 一个恒真的函数最容易
写出恒真的测试，而这类测试增加的是信心，不是保障。

