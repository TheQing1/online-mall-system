"""监控配置的静态校验：面板与告警规则不能写得像对的、实际不生效。

为什么需要这组用例：``ops/`` 下的 YAML/JSON **没有被任何运行时覆盖**。
写错一个表达式、引用一个不存在的指标，Prometheus 会静默地返回空结果，
面板上是一条平滑的线（或者干脆空白），告警永远不响——而没有人会因此收到错误。

本项目已经踩过一次同类问题的边：``AiToolSilent`` 最初写成
``sum(rate(tool_call_total[15m])) == 0``，而带 label 的 Counter 在从未被
``inc`` 过时根本不产生时间序列，``sum(rate(...))`` 返回**空向量**而不是 0，
「空 == 0」在 PromQL 里不成立，于是这条告警在最该响的场景下永远不响。
下面 ``test_silent_alert_handles_missing_series`` 就是钉住这个修法的。
"""

import json
import re
from pathlib import Path

import yaml

_ROOT = Path(__file__).resolve().parents[2]
_ALERTS = _ROOT / "ops" / "prometheus" / "alerts.yml"
_DASHBOARD = _ROOT / "ops" / "grafana" / "dashboards" / "online-mall.json"

# 代码里真实注册的指标名（与 app/core/metrics.py 对齐）
_KNOWN_METRICS = {
    "http_requests_total",
    "http_request_duration_seconds",
    "cache_operations_total",
    "redis_up",
    "rate_limit_blocked_total",
    "background_task_runs_total",
    "rag_retrieval_duration_seconds",
    "rag_retrieval_outcome_total",
    "rag_best_score",
    "rag_context_chunks",
    "rag_rerank_duration_seconds",
    "llm_request_duration_seconds",
    "llm_time_to_first_token_seconds",
    "llm_tokens_total",
    "rag_stage_fallback_total",
    "tool_call_total",
    "tool_call_duration_seconds",
}


def _load_alerts():
    return yaml.safe_load(_ALERTS.read_text(encoding="utf-8"))["groups"][0]["rules"]


def _load_dashboard():
    return json.loads(_DASHBOARD.read_text(encoding="utf-8"))


def _metric_names_in(expr: str) -> set:
    """从 PromQL 里粗提指标名。

    刻意用宽松的正则而不是解析器：这里只要抓住「明显写错的指标名」，
    不追求语法完备。三处必须归一化，否则会误报：

    1. 直方图的 ``_bucket`` / ``_count`` / ``_sum`` 是 Prometheus 自动生成的
       序列后缀，代码里注册的只有基名；
    2. ``by (tool_name)`` 里的 tool_name 是 **label 名**，不是指标；
    3. ``le`` 之类的关键字。
    """
    # 先把 by (...) / without (...) 里的 label 名整体挖掉
    stripped = re.sub(r"\b(by|without)\s*\([^)]*\)", " ", expr)
    # 再把 {...} 选择器里的 label 名与**值**挖掉。
    # 否则 `outcome=~"empty_index"` 里的 empty_index 会被当成指标名误报。
    stripped = re.sub(r"\{[^}]*\}", " ", stripped)
    tokens = re.findall(r"\b([a-z_][a-z0-9_]*)\b", stripped)

    keywords = {
        "sum", "rate", "and", "or", "le", "on", "without", "clamp_min",
        "histogram_quantile", "increase", "vector", "avg", "max", "min", "count",
        "irate", "delta", "abs", "group_left", "group_right", "bool", "unless",
        "label_replace", "topk", "bottomk", "quantile_over_time", "time", "by",
    }
    names = set()
    for token in tokens:
        if token in keywords or token.isdigit():
            continue
        # 直方图/摘要的自动后缀 → 归一到基名
        for suffix in ("_bucket", "_count", "_sum"):
            if token.endswith(suffix):
                token = token[: -len(suffix)]
                break
        names.add(token)
    return names


# --- 告警规则 ---


def test_alerts_file_is_valid():
    rules = _load_alerts()
    assert rules, "告警规则为空"
    for rule in rules:
        assert {"alert", "expr", "labels"} <= set(rule), f"规则缺少必填字段: {rule}"
        assert rule["labels"].get("severity") in {"critical", "warning"}, (
            f"{rule['alert']} 的 severity 不是预期值"
        )
        assert rule.get("annotations", {}).get("summary"), (
            f"{rule['alert']} 没有 summary——报警时会变成一条没标题的消息"
        )


def test_every_alert_references_known_metrics():
    """告警引用的指标必须真实存在。

    引用不存在的指标不会报错，只会让这条告警**永远不触发**。
    这是监控里最隐蔽的一类失效：你以为有人在盯着，其实没有。
    """
    unknown = set()
    for rule in _load_alerts():
        for name in _metric_names_in(rule["expr"]):
            if name in _KNOWN_METRICS:
                continue
            # 允许 label 值、单位后缀等被误抓，只报看起来像指标名的
            if "_" in name and name not in {"severity", "request_id"}:
                unknown.add((rule["alert"], name))
    assert not unknown, f"引用了未知指标: {sorted(unknown)}"


def test_silent_alert_handles_missing_series():
    """``AiToolSilent`` 必须用 ``or vector(0)`` 兜住「无时间序列」的情况。

    带 label 的 Counter 在从未 ``inc`` 过时，``/metrics`` 里只有 HELP/TYPE 行，
    没有任何时间序列。此时 ``sum(rate(...))`` 返回空向量，
    而「空 == 0」在 PromQL 里不成立 —— 告警在最该响的时候不响。
    """
    silent = [r for r in _load_alerts() if r["alert"] == "AiToolSilent"]
    assert silent, "AiToolSilent 告警不存在"
    expr = silent[0]["expr"]
    assert "vector(0)" in expr, (
        "AiToolSilent 缺少 or vector(0) 兜底：工具从未被调用时这条告警永远不会触发"
    )


def test_tool_alerts_exist():
    """工具链的三条告警缺一不可。"""
    names = {rule["alert"] for rule in _load_alerts()}
    required = {"AiToolFailing", "AiToolSlow", "AiToolSilent"}
    assert required <= names, f"缺少告警: {required - names}"


def test_no_alert_on_empty_tool_result():
    """**不允许**对「工具返回空」报警。

    用户新注册还没下单时工具就是空——那是正常业务状态。
    为它报警会变成狼来了，真正的故障反而被淹没。
    """
    for rule in _load_alerts():
        if rule["alert"].startswith("AiTool"):
            assert 'result="empty"' not in rule["expr"], (
                f"{rule['alert']} 对空结果报警了——空结果是正常状态，不是故障"
            )


# --- 面板 ---


def test_dashboard_is_valid_json_with_unique_ids():
    dashboard = _load_dashboard()
    panels = dashboard["panels"]
    assert panels, "面板为空"
    ids = [panel["id"] for panel in panels]
    assert len(ids) == len(set(ids)), "面板 id 有重复——Grafana 会覆盖或行为异常"


def test_dashboard_references_known_metrics():
    dashboard = _load_dashboard()
    unknown = set()
    for panel in dashboard["panels"]:
        for target in panel.get("targets", []):
            expr = target.get("expr", "")
            for name in _metric_names_in(expr):
                if name in _KNOWN_METRICS:
                    continue
                if "_" in name:
                    unknown.add((panel.get("title"), name))
    assert not unknown, f"面板引用了未知指标: {sorted(unknown)}"


def test_dashboard_has_tool_panels():
    """工具链必须有独立面板，不能只留在指标里没人看。"""
    dashboard = _load_dashboard()
    titles = [panel.get("title", "") for panel in dashboard["panels"]]
    exprs = " ".join(
        target.get("expr", "")
        for panel in dashboard["panels"]
        for target in panel.get("targets", [])
    )
    assert any("工具" in title for title in titles), "没有工具链面板"
    assert "tool_call_total" in exprs, "面板没有展示工具调用分布"
    assert "tool_call_duration_seconds" in exprs, "面板没有展示工具耗时"
