import json
from datetime import datetime
from pathlib import Path

from framework.config import load_config
from framework.models import AssertionRecord, CaseResult, SampleRecord, StepRecord
from framework.page import conversation_id_from_session_cache, extract_conversation_ids
from framework.reporting import write_summary
from framework.utils import unique_output_dir


ROOT = Path(__file__).resolve().parents[1]


def make_result(status="passed"):
    config = load_config(ROOT / "automation_test_config.yaml")
    return CaseResult(
        case_id="1.1.999",
        title="报告测试",
        module="unified_entry",
        description="用于验证报告生成器能够输出单页汇总报告。",
        status=status,
        started_at="2026-06-24T10:00:00+08:00",
        finished_at="2026-06-24T10:00:01+08:00",
        duration_seconds=1.0,
        url=str(config.environment.base_url),
        conversation_ids=["conv_resp_report_test"],
        sampled_assets=[
            SampleRecord(
                key="眼底图",
                testset_type="fundus",
                sample_id="mmac_task_1_val_0001.png",
                files=["iamges/mmac_task_1_val_0001.png"],
                groundtruth={"mmac_task_1_val_0001.png": "myopic_maculopathy_grade=3"},
            )
        ],
        steps=[
            StepRecord(
                index=1,
                name="报告详情步骤",
                action="api_request",
                started_at="2026-06-24T10:00:00+08:00",
                duration_seconds=0.2,
                status="passed",
                input={"method": "GET", "url": "/health"},
                output='{"status":"ok"}',
                assertions=[
                    AssertionRecord(
                        passed=True,
                        kind="status_code",
                        expected=["200"],
                    )
                ],
            )
        ],
    )


def test_output_directory_never_overwrites_same_second(tmp_path):
    now = datetime(2026, 6, 24, 15, 30, 12)
    first = unique_output_dir(tmp_path, now)
    second = unique_output_dir(tmp_path, now)
    assert first.name == "20260624_153012"
    assert second.name == "20260624_153012_02"
    assert list(second.iterdir()) == []


def test_summary_and_case_detail_report_are_written(tmp_path):
    output = unique_output_dir(tmp_path, datetime(2026, 6, 24, 15, 30, 12))
    result = make_result()
    config = load_config(ROOT / "automation_test_config.yaml")
    summary = write_summary(
        [result],
        output,
        "2026-06-24T10:00:00+08:00",
        1.0,
        result.url,
        config.pmagent_baseline,
    )
    assert summary["passed"] == 1
    assert "conversation_id" not in summary["results"][0]
    assert "conversation_url" not in summary["results"][0]
    assert "steps" not in summary["results"][0]
    assert summary["results"][0]["detail_url"] == "cases/1.1.999.html"
    assert summary["results"][0]["conversation_ids"] == ["conv_resp_report_test"]
    assert summary["pmagent_baseline"]["commit"] == "0a802d5e2b3d268cf8097cb63d9e11bcbd94c2c6"
    assert summary["results"][0]["sampled_assets"] == [
        {
            "key": "眼底图",
            "sample_id": "mmac_task_1_val_0001.png",
            "files": ["iamges/mmac_task_1_val_0001.png"],
            "groundtruth": {"mmac_task_1_val_0001.png": "myopic_maculopathy_grade=3"},
        }
    ]
    html = (output / "summary.html").read_text(encoding="utf-8")
    assert "PMAGENT 网页自动化测试报告" in html
    assert "main@0a802d5e2b3d268cf8097cb63d9e11bcbd94c2c6" in html
    assert "查看详情" in html
    assert "报告详情步骤" not in html
    assert '{"status":"ok"}' not in html
    assert "iamges/mmac_task_1_val_0001.png" not in html
    assert "眼底图：" in html
    assert "mmac_task_1_val_0001.png" in html
    assert "conv_resp_report_test" in html
    assert "/?tab=history&amp;q=conv_resp_report_test&amp;auto_search=1" in html
    assert 'target="_blank"' in html
    assert "<td><code>1.1.999</code></td>" in html
    assert sorted(path.name for path in output.iterdir()) == ["cases", "summary.html"]

    detail = (output / "cases" / "1.1.999.html").read_text(encoding="utf-8")
    assert "报告详情步骤" in detail
    assert "输入" in detail
    assert "输出" in detail
    assert "/health" in detail
    assert "{&quot;status&quot;:&quot;ok&quot;}" in detail
    assert "groundtruth" in detail
    assert "/?tab=history&amp;q=conv_resp_report_test&amp;auto_search=1" in detail


def test_report_shows_all_conversation_ids_for_one_case(tmp_path):
    output = unique_output_dir(tmp_path, datetime(2026, 6, 24, 15, 30, 12))
    result = make_result().model_copy(
        update={
            "conversation_ids": ["conv_resp_first", "conv_resp_second"],
        }
    )
    summary = write_summary(
        [result],
        output,
        "2026-06-24T10:00:00+08:00",
        1.0,
        result.url,
    )
    assert summary["results"][0]["conversation_ids"] == [
        "conv_resp_first",
        "conv_resp_second",
    ]
    html = (output / "summary.html").read_text(encoding="utf-8")
    assert "conv_resp_first" in html
    assert "conv_resp_second" in html
    assert "/?tab=history&amp;q=conv_resp_first&amp;auto_search=1" in html
    assert "/?tab=history&amp;q=conv_resp_second&amp;auto_search=1" in html


def test_report_marks_no_conversation_id_without_link(tmp_path):
    output = unique_output_dir(tmp_path, datetime(2026, 6, 24, 15, 30, 12))
    result = make_result().model_copy(update={"conversation_ids": []})
    write_summary(
        [result],
        output,
        "2026-06-24T10:00:00+08:00",
        1.0,
        result.url,
    )
    html = (output / "summary.html").read_text(encoding="utf-8")
    assert "查看详情" in html
    assert '<td><span class="muted">未捕获</span></td>' in html
    assert '<td><span class="muted">未捕获</span></td><td><a href="cases/1.1.999.html"' in html


def test_ai_clinic_report_links_to_clinic_history(tmp_path):
    output = unique_output_dir(tmp_path, datetime(2026, 6, 24, 15, 30, 12))
    result = make_result().model_copy(
        update={
            "module": "ai_clinic",
            "conversation_ids": ["conv_sess_clinic_123"],
        }
    )
    write_summary(
        [result],
        output,
        "2026-06-24T10:00:00+08:00",
        1.0,
        result.url,
    )
    html = (output / "summary.html").read_text(encoding="utf-8")
    assert "/?tab=clinic_history&amp;q=conv_sess_clinic_123&amp;auto_search=1" in html


def test_performance_detail_renders_metric_tables(tmp_path):
    output = unique_output_dir(tmp_path, datetime(2026, 6, 24, 15, 30, 12))
    result = make_result().model_copy(
        update={
            "case_id": "E1-001",
            "title": "普通问答压力测试",
            "module": "performance",
            "steps": [
                StepRecord(
                    index=1,
                    name="普通问答瞬时请求：10 用户 10 并发",
                    action="api_load_test",
                    started_at="2026-06-24T10:00:00+08:00",
                    duration_seconds=3.0,
                    status="passed",
                    input={},
                    output=json.dumps(
                        {
                            "profile": {"total_requests": 10, "concurrency": 10},
                            "metrics": {
                                "total": 10,
                                "passed": 9,
                                "failed": 1,
                                "success_rate": 0.9,
                                "latency_seconds": {
                                    "avg": 3.0,
                                    "min": 1.5,
                                    "p95": 4.8,
                                    "max": 5.0,
                                },
                                "success_latency_seconds": {
                                    "avg": 3.2,
                                    "min": 1.6,
                                    "p95": 4.9,
                                    "max": 5.0,
                                },
                                "failure_latency_seconds": {"avg": 0.1},
                                "launch_spread_seconds": 0.01,
                            },
                            "latency_comparison": {
                                "comparison_valid": True,
                                "baseline_1_request": {"actual_latency_seconds": 2.0},
                                "burst_10_requests": {
                                    "average_latency_seconds": 3.0,
                                    "fastest_latency_seconds": 1.5,
                                    "slowest_latency_seconds": 5.0,
                                    "success_rate": 1.0,
                                },
                                "average_delta_seconds": 1.0,
                                "average_slowdown_ratio": 1.5,
                            },
                            "by_variant": {
                                "普通问答": {
                                    "total": 10,
                                    "passed": 9,
                                    "success_rate": 0.9,
                                    "latency_seconds": {"avg": 3.0, "min": 1.5, "max": 5.0},
                                    "success_latency_seconds": {"avg": 3.2, "min": 1.6, "max": 5.0},
                                    "failure_latency_seconds": {"avg": 0.1},
                                }
                            },
                            "sample_failures": [
                                {
                                    "request_index": 1,
                                    "status_code": 500,
                                    "duration_seconds": 0.1,
                                    "missing": ["500"],
                                }
                            ],
                        }
                    ),
                )
            ],
        }
    )

    write_summary(
        [result],
        output,
        "2026-06-24T10:00:00+08:00",
        1.0,
        result.url,
    )

    summary_html = (output / "summary.html").read_text(encoding="utf-8")
    detail_html = (output / "cases" / "E1-001.html").read_text(encoding="utf-8")
    assert "查看详情" in summary_html
    assert "压力测试详情" in detail_html
    assert "压力测试结果" in detail_html
    assert "1 请求与 10 请求对比" in detail_html
    assert "按 variant 明细" in detail_html
    assert "成功平均" in detail_html
    assert "失败请求样本" in detail_html
    assert "3.000s" in detail_html
    assert "1.500x" in detail_html
    assert "普通问答" in detail_html


def test_report_rows_are_sorted_by_module_then_submodule_then_case_id(tmp_path):
    output = unique_output_dir(tmp_path, datetime(2026, 6, 24, 15, 30, 12))
    b1_case = make_result().model_copy(
        update={
            "case_id": "AAA-001",
            "case_directory": "B_统一入口/B1_路由",
        }
    )
    a2_case = make_result().model_copy(
        update={
            "case_id": "AAA-001",
            "case_directory": "A_公共合同/A2_认证",
        }
    )
    a1_case_10 = make_result().model_copy(
        update={
            "case_id": "ZZZ-010",
            "case_directory": "A_公共合同/A1_入口",
        }
    )
    a1_case_2 = make_result().model_copy(
        update={
            "case_id": "ZZZ-002",
            "case_directory": "A_公共合同/A1_入口",
        }
    )
    summary = write_summary(
        [b1_case, a2_case, a1_case_10, a1_case_2],
        output,
        "2026-06-24T10:00:00+08:00",
        1.0,
        b1_case.url,
    )
    assert [
        (item["case_directory"], item["case_id"])
        for item in summary["results"]
    ] == [
        ("A_公共合同/A1_入口", "ZZZ-002"),
        ("A_公共合同/A1_入口", "ZZZ-010"),
        ("A_公共合同/A2_认证", "AAA-001"),
        ("B_统一入口/B1_路由", "AAA-001"),
    ]

    html = (output / "summary.html").read_text(encoding="utf-8")
    assert html.index("A_公共合同/A1_入口") < html.index("A_公共合同/A2_认证")
    assert html.index("A_公共合同/A2_认证") < html.index("B_统一入口/B1_路由")


def test_conversation_id_extractors_are_stable():
    assert extract_conversation_ids(
        "id: conv_resp_abc-123.7；另一个 conv_sess_deadbeef."
    ) == ["conv_resp_abc-123.7", "conv_sess_deadbeef"]
    assert (
        conversation_id_from_session_cache(
            '{"clinic":{"sessionId":"sess_abc123"}}',
            "clinic",
        )
        == "conv_sess_abc123"
    )
    assert conversation_id_from_session_cache("not json", "clinic") is None
