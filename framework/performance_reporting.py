from __future__ import annotations

import html
import json
from typing import Iterable


def render_performance_summary(steps: Iterable[object]) -> str:
    summaries = []
    for step in steps:
        if getattr(step, "action", None) != "api_load_test":
            continue
        try:
            summary = json.loads(getattr(step, "output", ""))
        except (TypeError, json.JSONDecodeError):
            continue
        if isinstance(summary, dict) and isinstance(summary.get("metrics"), dict):
            summaries.append((step, summary))
    if not summaries:
        return ""

    stage_rows = []
    comparison_rows = []
    variant_rows = []
    sample_rows = []
    for step, summary in summaries:
        profile = summary.get("profile", {})
        metrics = summary.get("metrics", {})
        latency = metrics.get("success_latency_seconds", metrics.get("latency_seconds", {}))
        end_to_end_latency = metrics.get("latency_seconds", {})
        failure_latency = metrics.get("failure_latency_seconds", {})
        total = profile.get("total_requests", metrics.get("total", "-"))
        concurrency = profile.get("concurrency", "-")
        comparison = summary.get("latency_comparison")
        comparison_text = "基线" if total == 1 else "-"
        if isinstance(comparison, dict):
            comparison_text = (
                f"<span class=\"status {'passed' if comparison.get('comparison_valid') else 'failed'}\">"
                f"{'有效' if comparison.get('comparison_valid') else '无效'}</span><br>"
                f"{_format_seconds(comparison.get('average_delta_seconds'))} / "
                f"{_format_ratio(comparison.get('average_slowdown_ratio'))}"
            )
            comparison_rows.append(
                "<tr>"
                f"<td>{html.escape(str(getattr(step, 'name', '-')))}</td>"
                f"<td>{_format_seconds(comparison.get('baseline_1_request', {}).get('actual_latency_seconds'))}</td>"
                f"<td>{_format_seconds(comparison.get('burst_10_requests', {}).get('average_latency_seconds'))}</td>"
                f"<td>{_format_seconds(comparison.get('burst_10_requests', {}).get('fastest_latency_seconds'))}</td>"
                f"<td>{_format_seconds(comparison.get('burst_10_requests', {}).get('slowest_latency_seconds'))}</td>"
                f"<td>{_format_seconds(comparison.get('average_delta_seconds'))}</td>"
                f"<td>{_format_ratio(comparison.get('average_slowdown_ratio'))}</td>"
                f"<td>{_format_rate(comparison.get('burst_10_requests', {}).get('success_rate'))}</td>"
                "</tr>"
            )
        stage_rows.append(
            "<tr>"
            f"<td>{html.escape(str(getattr(step, 'name', '-')))}</td>"
            f"<td><code>{html.escape(str(total))}/{html.escape(str(concurrency))}</code></td>"
            f"<td>{_format_count(metrics.get('passed'), metrics.get('total'))}"
            f"<br>{_format_rate(metrics.get('success_rate'))}</td>"
            f"<td>{_format_seconds(latency.get('avg'))}</td>"
            f"<td>{_format_seconds(latency.get('min'))}</td>"
            f"<td>{_format_seconds(latency.get('max'))}</td>"
            f"<td>{_format_seconds(latency.get('p95'))}</td>"
            f"<td>{_format_seconds(end_to_end_latency.get('avg'))}</td>"
            f"<td>{_format_seconds(failure_latency.get('avg'))}</td>"
            f"<td>{_format_seconds(metrics.get('launch_spread_seconds'))}</td>"
            f"<td>{comparison_text}</td>"
            "</tr>"
        )
        for variant, group in (summary.get("by_variant") or {}).items():
            group_latency = group.get(
                "success_latency_seconds",
                group.get("latency_seconds", {}),
            )
            group_failure_latency = group.get("failure_latency_seconds", {})
            events = group.get("stream_event_seconds") or {}
            event_text = "；".join(
                f"{html.escape(str(name))} {_format_seconds(values.get('avg'))}"
                for name, values in events.items()
                if isinstance(values, dict)
            )
            variant_rows.append(
                "<tr>"
                f"<td>{html.escape(str(getattr(step, 'name', '-')))}</td>"
                f"<td>{html.escape(str(variant))}</td>"
                f"<td>{_format_count(group.get('passed'), group.get('total'))}"
                f"<br>{_format_rate(group.get('success_rate'))}</td>"
                f"<td>{_format_seconds(group_latency.get('avg'))}</td>"
                f"<td>{_format_seconds(group_latency.get('min'))}</td>"
                f"<td>{_format_seconds(group_latency.get('max'))}</td>"
                f"<td>{_format_seconds(group_failure_latency.get('avg'))}</td>"
                f"<td>{html.escape(event_text or '-')}</td>"
                "</tr>"
            )
        for failure in summary.get("sample_failures") or []:
            detail = failure.get("error") or ", ".join(failure.get("missing") or [])
            sample_rows.append(
                "<tr>"
                f"<td class=\"failed\">失败</td><td>{html.escape(str(getattr(step, 'name', '-')))}</td>"
                f"<td>{html.escape(str(failure.get('request_index', '-')))}</td>"
                f"<td>{html.escape(str(failure.get('status_code', '-')))}</td>"
                f"<td>{_format_seconds(failure.get('duration_seconds'))}</td>"
                f"<td>{html.escape(str(detail or failure.get('body_excerpt', '')))}</td>"
                "</tr>"
            )

    sections = [
        "<section class=\"performance-summary\"><h2>压力测试结果</h2>",
        "<table><thead><tr><th>阶段</th><th>请求/并发</th><th>成功数/总数</th>"
        "<th>成功平均</th><th>成功最快</th><th>成功最慢</th><th>成功 P95</th>"
        "<th>端到端平均</th><th>失败平均</th><th>启动散布</th><th>基线对比</th></tr></thead>",
        f"<tbody>{''.join(stage_rows)}</tbody></table>",
    ]
    if comparison_rows:
        sections.extend([
            "<h3>1 请求与 10 请求对比</h3>",
            "<table><thead><tr><th>突发阶段</th><th>1 请求实际延迟</th>"
            "<th>10 请求平均</th><th>最快</th><th>最慢</th><th>平均变化</th>"
            "<th>变慢倍数</th><th>突发成功率</th></tr></thead>",
            f"<tbody>{''.join(comparison_rows)}</tbody></table>",
        ])
    if variant_rows:
        sections.extend([
            "<h3>按 variant 明细</h3>",
            "<table><thead><tr><th>阶段</th><th>variant</th><th>成功数/总数</th>"
            "<th>成功平均</th><th>成功最快</th><th>成功最慢</th><th>失败平均</th><th>流式节点平均延迟</th></tr></thead>",
            f"<tbody>{''.join(variant_rows)}</tbody></table>",
        ])
    if sample_rows:
        sections.extend([
            "<h3>失败请求样本（每档最多 5 条，响应正文最多 300 字符）</h3>",
            "<table><thead><tr><th>类型</th><th>阶段</th><th>请求序号</th>"
            "<th>状态码</th><th>延迟</th><th>响应/失败摘要</th></tr></thead>",
            f"<tbody>{''.join(sample_rows)}</tbody></table>",
        ])
    sections.append("</section>")
    return "".join(sections)


def _format_seconds(value: object) -> str:
    if value is None or value == "":
        return "-"
    try:
        return f"{float(value):.3f}s"
    except (TypeError, ValueError):
        return html.escape(str(value))


def _format_ratio(value: object) -> str:
    if value is None or value == "":
        return "-"
    try:
        return f"{float(value):.3f}x"
    except (TypeError, ValueError):
        return html.escape(str(value))


def _format_rate(value: object) -> str:
    if value is None or value == "":
        return "-"
    try:
        return f"{float(value) * 100:.1f}%"
    except (TypeError, ValueError):
        return html.escape(str(value))


def _format_count(passed: object, total: object) -> str:
    if passed is None and total is None:
        return "-"
    return f"{html.escape(str(passed if passed is not None else '-'))}/{html.escape(str(total if total is not None else '-'))}"
