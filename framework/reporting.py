from __future__ import annotations

import html
import json
import re
from pathlib import Path
from typing import Iterable, List
from urllib.parse import urlencode, urlsplit, urlunsplit

from .models import CaseResult, PMAgentBaselineConfig
from .performance_reporting import render_performance_summary
from .utils import local_timestamp, natural_sort_key


def build_summary(
    results: Iterable[CaseResult],
    started_at: str,
    duration: float,
    base_url: str,
    pmagent_baseline: PMAgentBaselineConfig | None = None,
) -> dict:
    rows = sorted(results, key=_result_sort_key)
    counts = {
        status: sum(result.status == status for result in rows)
        for status in ("passed", "failed", "skipped")
    }
    return {
        "started_at": started_at,
        "finished_at": local_timestamp(),
        "duration_seconds": round(duration, 3),
        "base_url": base_url,
        "pmagent_baseline": (
            pmagent_baseline.model_dump() if pmagent_baseline is not None else None
        ),
        "total": len(rows),
        **counts,
        "results": [
            {
                "case_id": result.case_id,
                "title": result.title,
                "case_directory": result.case_directory,
                "module": result.module,
                "description": result.description,
                "status": result.status,
                "duration_seconds": result.duration_seconds,
                "conversation_ids": result.conversation_ids,
                "conversation_urls": [
                    _conversation_url(base_url, result.module, conversation_id)
                    for conversation_id in result.conversation_ids
                ],
                "detail_url": _detail_page_name(result.case_id),
                "sampled_assets": [
                    {
                        "key": record.key,
                        "sample_id": record.sample_id,
                        "files": record.files,
                        "groundtruth": record.groundtruth,
                    }
                    for record in result.sampled_assets
                ],
                "error": result.error,
                "skip_reason": result.skip_reason,
            }
            for result in rows
        ],
    }


def write_summary(
    results: List[CaseResult],
    output_dir: Path,
    started_at: str,
    duration: float,
    base_url: str,
    pmagent_baseline: PMAgentBaselineConfig | None = None,
) -> dict:
    summary = build_summary(
        results,
        started_at,
        duration,
        base_url,
        pmagent_baseline,
    )
    details_dir = output_dir / "cases"
    details_dir.mkdir(parents=True, exist_ok=True)
    for result in results:
        detail_path = details_dir / _detail_page_name(result.case_id).removeprefix("cases/")
        detail_path.write_text(_detail_html(result, base_url), encoding="utf-8")
    (output_dir / "summary.html").write_text(_summary_html(summary), encoding="utf-8")
    return summary


def _summary_html(summary: dict) -> str:
    rows = []
    for item in summary["results"]:
        status = html.escape(item["status"])
        conversation = _conversation_cell(item)
        run_notes = _run_notes_cell(item)
        rows.append(
            "<tr>"
            f"<td><code>{html.escape(item['case_id'])}</code></td>"
            f"<td>{html.escape(item['title'])}</td>"
            f"<td>{html.escape(item['case_directory'] or item['module'])}</td>"
            f"<td>{conversation}</td>"
            f'<td><a href="{html.escape(item["detail_url"])}" target="_blank" rel="noopener noreferrer">查看详情</a></td>'
            f'<td><span class="status {status}">{status.upper()}</span></td>'
            f"<td>{item['duration_seconds']:.2f}s</td>"
            f"<td>{html.escape(item['description'])}</td>"
            f"<td>{run_notes}</td>"
            "</tr>"
        )
    baseline = _baseline_html(summary.get("pmagent_baseline"))
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>PMAGENT 自动化测试报告</title>
<style>
body{{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;margin:32px;color:#17202a;line-height:1.5}}
.cards{{display:flex;gap:12px;flex-wrap:wrap;margin:20px 0}}.card{{padding:14px 18px;border:1px solid #dfe6e9;border-radius:8px;min-width:100px}}
.number{{font-size:26px;font-weight:700}}table{{border-collapse:collapse;width:100%}}th,td{{padding:10px;border-bottom:1px solid #e5e7eb;text-align:left;vertical-align:top}}
.status{{font-weight:700}}.passed{{color:#15803d}}.failed{{color:#b91c1c}}.skipped{{color:#a16207}}a{{color:#0f766e}}.hint,.muted{{color:#475569}}
code{{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:12px}}
</style></head><body>
<h1>PMAGENT 网页自动化测试报告</h1>
<p>开始：{html.escape(summary['started_at'])} · 结束：{html.escape(summary['finished_at'])} · 耗时：{summary['duration_seconds']:.2f}s</p>
{baseline}
<p class="hint">conversation_ids 可点击打开 PMAGENT 前端历史板块并自动按该 ID 搜索；每个用例都可以通过“查看详情”进入本次请求、指标表、页面输出和断言。</p>
<div class="cards"><div class="card"><div class="number">{summary['total']}</div>总数</div>
<div class="card"><div class="number passed">{summary['passed']}</div>通过</div>
<div class="card"><div class="number failed">{summary['failed']}</div>失败</div>
<div class="card"><div class="number skipped">{summary['skipped']}</div>跳过</div></div>
<table><thead><tr><th>Case ID</th><th>名称</th><th>模块层级</th><th>conversation_ids</th><th>详情</th><th>状态</th><th>耗时</th><th>用例说明</th><th>运行说明</th></tr></thead>
<tbody>{''.join(rows)}</tbody></table></body></html>"""


def _result_sort_key(result: CaseResult) -> tuple:
    directory = result.case_directory or result.module
    return natural_sort_key(directory), natural_sort_key(result.case_id)


def _baseline_html(baseline: dict | None) -> str:
    if not baseline:
        return ""
    return (
        '<p class="hint">PMAGENT 基线：'
        f"<code>{html.escape(baseline['branch'])}@{html.escape(baseline['commit'])}</code> · "
        f"{html.escape(baseline['committed_at'])} · "
        f"{html.escape(baseline['subject'])}</p>"
    )


def _conversation_cell(item: dict) -> str:
    conversation_ids = item.get("conversation_ids") or []
    conversation_urls = item.get("conversation_urls") or []
    if not conversation_ids:
        return '<span class="muted">未捕获</span>'
    links = []
    for index, conversation_id in enumerate(conversation_ids):
        conversation_url = (
            conversation_urls[index] if index < len(conversation_urls) else None
        )
        escaped_id = html.escape(conversation_id)
        if conversation_url:
            links.append(
                f'<a href="{html.escape(conversation_url)}" target="_blank" rel="noopener noreferrer"><code>{escaped_id}</code></a>'
            )
        else:
            links.append(f"<code>{escaped_id}</code>")
    return "<br>".join(links)


def _run_notes_cell(item: dict) -> str:
    sampled_assets = item.get("sampled_assets") or []
    notes = []
    if sampled_assets:
        notes.extend(
            f"{html.escape(record['key'])}：<code>{html.escape(record['sample_id'])}</code>"
            for record in sampled_assets
        )
    if item.get("error"):
        notes.append(f"<span class=\"failed\">{html.escape(item['error'])}</span>")
    if item.get("skip_reason"):
        notes.append(f"<span class=\"skipped\">{html.escape(item['skip_reason'])}</span>")
    return "<br>".join(notes) if notes else '<span class="muted">无抽样</span>'


def _conversation_url(base_url: str, module: str, conversation_id: str | None) -> str | None:
    if not conversation_id:
        return None
    query = urlencode(
        {
            "tab": "clinic_history"
            if module == "ai_clinic" or conversation_id.startswith("conv_sess")
            else "history",
            "q": conversation_id,
            "auto_search": "1",
        }
    )
    parts = urlsplit(base_url)
    return urlunsplit((parts.scheme, parts.netloc, "/", query, ""))


def _detail_page_name(case_id: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", case_id)
    return f"cases/{safe}.html"


def _detail_html(result: CaseResult, base_url: str) -> str:
    rows = []
    for step in result.steps:
        status = html.escape(step.status)
        rows.append(
            "<section class=\"step\">"
            f"<h2>{step.index}. {html.escape(step.name)} "
            f"<span class=\"status {status}\">{status.upper()}</span></h2>"
            f"<p class=\"muted\">action: <code>{html.escape(step.action)}</code> · "
            f"耗时：{step.duration_seconds:.2f}s · 开始：{html.escape(step.started_at)}</p>"
            "<h3>输入</h3>"
            f"<pre>{html.escape(_pretty_json(step.input))}</pre>"
            "<h3>输出</h3>"
            f"<pre>{html.escape(step.output)}</pre>"
            f"{_assertions_html(step.assertions)}"
            f"{_error_html(step.error)}"
            "</section>"
        )
    conversation_links = []
    for conversation_id in result.conversation_ids:
        url = _conversation_url(base_url, result.module, conversation_id)
        escaped_id = html.escape(conversation_id)
        if url:
            conversation_links.append(
                f'<a href="{html.escape(url)}" target="_blank" rel="noopener noreferrer"><code>{escaped_id}</code></a>'
            )
        else:
            conversation_links.append(f"<code>{escaped_id}</code>")
    conversations = "<br>".join(conversation_links) or '<span class="muted">未捕获</span>'
    assets = _assets_html(result)
    performance = (
        render_performance_summary(result.steps)
        if result.module == "performance"
        else ""
    )
    detail_title = "压力测试详情" if result.module == "performance" else "输入输出"
    status = html.escape(result.status)
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>{html.escape(result.case_id)} {detail_title}</title>
<style>
body{{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;margin:32px;color:#17202a;line-height:1.5}}
a{{color:#0f766e}}code,pre{{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:12px}}
pre{{white-space:pre-wrap;word-break:break-word;background:#f8fafc;border:1px solid #e2e8f0;border-radius:8px;padding:12px;max-height:520px;overflow:auto}}
.step{{border-top:1px solid #e5e7eb;padding-top:20px;margin-top:24px}}.muted{{color:#475569}}
.status{{font-weight:700}}.passed{{color:#15803d}}.failed{{color:#b91c1c}}.skipped{{color:#a16207}}
table{{border-collapse:collapse;width:100%}}th,td{{padding:8px;border-bottom:1px solid #e5e7eb;text-align:left;vertical-align:top}}
.performance-summary{{margin-top:24px}}.performance-summary table{{margin-bottom:20px}}.compact{{max-height:160px;margin:0}}
</style></head><body>
<p><a href="../summary.html">返回总览</a></p>
<h1><code>{html.escape(result.case_id)}</code> {html.escape(result.title)}</h1>
<p><span class="status {status}">{status.upper()}</span> · 模块：<code>{html.escape(result.case_directory or result.module)}</code> · 耗时：{result.duration_seconds:.2f}s · attempt {result.attempt}</p>
<p>{html.escape(result.description)}</p>
<p>目标：<code>{html.escape(result.url)}</code></p>
<p>conversation_ids：<br>{conversations}</p>
{_error_html(result.error or result.skip_reason)}
{assets}
{performance}
{''.join(rows)}
</body></html>"""


def _pretty_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2, default=str)


def _assertions_html(assertions) -> str:
    if not assertions:
        return ""
    rows = []
    for assertion in assertions:
        status = "passed" if assertion.passed else "failed"
        rows.append(
            "<tr>"
            f"<td><span class=\"status {status}\">{html.escape(status.upper())}</span></td>"
            f"<td><code>{html.escape(assertion.kind)}</code></td>"
            f"<td><pre>{html.escape(_pretty_json(assertion.expected))}</pre></td>"
            f"<td><pre>{html.escape(_pretty_json(assertion.missing))}</pre></td>"
            f"<td><pre>{html.escape(_pretty_json(assertion.found_forbidden))}</pre></td>"
            "</tr>"
        )
    return (
        "<h3>断言</h3><table><thead><tr><th>状态</th><th>类型</th>"
        "<th>期望</th><th>缺失/实际</th><th>禁用命中</th></tr></thead>"
        f"<tbody>{''.join(rows)}</tbody></table>"
    )


def _error_html(error: str | None) -> str:
    if not error:
        return ""
    return f"<h3>错误/说明</h3><pre class=\"failed\">{html.escape(error)}</pre>"


def _assets_html(result: CaseResult) -> str:
    if not result.sampled_assets:
        return ""
    rows = []
    for record in result.sampled_assets:
        rows.append(
            "<tr>"
            f"<td>{html.escape(record.key)}</td>"
            f"<td><code>{html.escape(record.sample_id)}</code></td>"
            f"<td><pre>{html.escape(_pretty_json(record.files))}</pre></td>"
            f"<td><pre>{html.escape(_pretty_json(record.groundtruth))}</pre></td>"
            "</tr>"
        )
    return (
        "<h2>抽样资源</h2><table><thead><tr><th>类别</th><th>样本</th>"
        "<th>文件</th><th>groundtruth</th></tr></thead>"
        f"<tbody>{''.join(rows)}</tbody></table>"
    )
