import json
import threading
import time
from pathlib import Path

from framework.assets import ResolvedAssets, resolve_case_assets
from framework.config import load_config
from framework.models import CaseSpec, MultipartFileSpec, StepRecord, StepSpec
from framework.preflight import PreflightError, assert_target_reachable
from framework.reporting import _detail_html
from framework.runner import TestRunner
from framework.page import PMAgentPage
from framework.utils import unique_output_dir


ROOT = Path(__file__).resolve().parents[1]


class _FakeLocator:
    def __init__(self, text="", visible=True):
        self.text = text
        self.visible = visible

    def count(self):
        return 1 if self.text or self.visible else 0

    def nth(self, _index):
        return self

    def is_visible(self):
        return self.visible

    def inner_text(self):
        return self.text


class _FakePage:
    def __init__(self, error_text):
        self.error_locator = _FakeLocator(error_text)

    def locator(self, selector):
        assert selector == 'main [class~="text-red-700"]'
        return self.error_locator

    def get_by_test_id(self, test_id):
        if test_id == "chat-message-assistant":
            return _FakeLocator(text="", visible=False)
        raise AssertionError(f"unexpected test id: {test_id}")

    def wait_for_timeout(self, _milliseconds):
        raise AssertionError("error responses should return without polling")


def test_browser_wait_accepts_new_visible_error_response():
    page = object.__new__(PMAgentPage)
    page.page = _FakePage("请求被安全审查拦截")
    page.main_text = lambda: "发送内容\n请求被安全审查拦截"

    output = page.wait_for_new_assistant(
        before_count=0,
        before_text="发送内容",
        timeout_seconds=1,
        before_error_text="",
    )

    assert "请求被安全审查拦截" in output


def test_missing_user_asset_skips_case_without_opening_browser(tmp_path):
    config = load_config(ROOT / "automation_test_config.yaml")
    case = CaseSpec(
        case_id="1.1.999",
        title="缺失图片跳过测试",
        module="unified_entry",
        description="用于验证缺失图片资源时用例会跳过且不会启动浏览器。",
        required_assets=["missing_refraction_image"],
        steps=[
            StepSpec(
                name="发送缺失图片",
                action="send_message",
                images=["missing_refraction_image"],
            )
        ],
    )
    output = unique_output_dir(tmp_path)
    result = TestRunner(ROOT, config, output)._run_with_retries(case)
    assert result.status == "skipped"
    assert "缺少测试资源" in result.skip_reason
    assert list(output.iterdir()) == []


def test_database_case_is_skipped_until_explicitly_enabled(tmp_path):
    config = load_config(ROOT / "automation_test_config.yaml")
    config.database_testing.enabled = False
    case = CaseSpec(
        case_id="API-998",
        title="数据库开关测试",
        module="api_contract",
        description="验证数据库专用测试在未显式授权时不会向目标发起任何业务数据库请求。",
        requires_database=True,
        steps=[
            StepSpec(
                name="读取患者列表",
                action="api_request",
                path="/api/v1/patients",
            )
        ],
    )

    result = TestRunner(ROOT, config, tmp_path)._run_with_retries(case)

    assert result.status == "skipped"
    assert "database_testing.enabled" in (result.skip_reason or "")


def test_database_case_uses_configured_development_profile(monkeypatch, tmp_path):
    config = load_config(ROOT / "automation_test_config.yaml")
    config.database_testing.enabled = True
    config.database_testing.development_profile = "family-b-parent-1"
    runner = TestRunner(ROOT, config, tmp_path)
    case = CaseSpec(
        case_id="API-997",
        title="数据库身份请求头测试",
        module="api_contract",
        description="验证数据库专用 API 用例会使用配置中的开发测试身份，而不是依赖隐式默认身份。",
        requires_database=True,
        steps=[
            StepSpec(
                name="读取数据库上下文",
                action="api_request",
                path="/api/v1/dev/database-context",
                expected_status=200,
            )
        ],
    )

    def fake_send_api_request(**kwargs):
        assert kwargs["headers"]["X-PMagent-Dev-Profile"] == "family-b-parent-1"
        return 200, "application/json", "{}"

    monkeypatch.setattr(runner, "_send_api_request", fake_send_api_request)
    result = runner._run_api_once(case, 1, ResolvedAssets())

    assert result.status == "passed"


def test_database_context_is_injected_for_scoped_api_without_case_flag(
    monkeypatch, tmp_path
):
    config = load_config(ROOT / "automation_test_config.yaml")
    config.database_testing.enabled = True
    config.database_testing.development_profile = "family-b-parent-1"
    runner = TestRunner(ROOT, config, tmp_path)
    calls = []

    def fake_send_api_request(**kwargs):
        calls.append(kwargs)
        assert kwargs["headers"]["X-PMagent-Dev-Profile"] == "family-b-parent-1"
        if kwargs["url"].endswith("/api/v1/patients"):
            return 200, "application/json", '[{"id":"patient-1"}]'
        assert kwargs["url"].endswith("/api/v1/chat")
        assert kwargs["json_body"]["patient_id"] == "patient-1"
        assert kwargs["json_body"]["idempotency_key"].startswith("automation-")
        return 200, "application/json", '{"id":"resp-1","ok":true}'

    monkeypatch.setattr(runner, "_send_api_request", fake_send_api_request)
    step = StepSpec(
        name="数据库模式统一聊天上下文",
        action="api_request",
        method="POST",
        path="/api/v1/chat",
        json_body={"input": [{"role": "user", "content": []}]},
        expected_status=200,
    )

    record, saved = runner._execute_api_step(step, 1, ResolvedAssets(), {})

    assert record.status == "passed"
    assert saved == {}
    assert len(calls) == 2
    assert record.input["json_body"]["patient_id"] == "patient-1"


def test_database_context_adds_patient_query_without_overwriting_explicit_scope(
    monkeypatch, tmp_path
):
    config = load_config(ROOT / "automation_test_config.yaml")
    config.database_testing.enabled = True
    runner = TestRunner(ROOT, config, tmp_path)
    calls = []

    def fake_send_api_request(**kwargs):
        calls.append(kwargs)
        if kwargs["url"].endswith("/api/v1/patients"):
            return 200, "application/json", '[{"id":"patient-1"}]'
        return 200, "application/json", '{"conversations":[]}'

    monkeypatch.setattr(runner, "_send_api_request", fake_send_api_request)
    step = StepSpec(
        name="数据库模式历史查询上下文",
        action="api_request",
        method="GET",
        path="/api/v1/chat/conversations?limit=1&q=夜间眯眼",
        expected_status=200,
    )

    record, _ = runner._execute_api_step(step, 1, ResolvedAssets(), {})

    assert record.status == "passed"
    assert "limit=1" in record.input["url"]
    assert "q=%E5%A4%9C%E9%97%B4%E7%9C%AF%E7%9C%BC" in record.input["url"]
    assert "patient_id=patient-1" in record.input["url"]

    explicit_step = step.model_copy(
        update={"path": "/api/v1/chat/conversations?patient_id=explicit-patient"}
    )
    explicit_record, _ = runner._execute_api_step(
        explicit_step, 1, ResolvedAssets(), {}
    )
    assert explicit_record.status == "passed"
    assert "patient_id=explicit-patient" in explicit_record.input["url"]
    assert len(calls) == 3


def test_api_request_encodes_multipart_asset_without_json_body(monkeypatch, tmp_path):
    config = load_config(ROOT / "automation_test_config.yaml")
    runner = TestRunner(ROOT, config, tmp_path)
    image_path = tmp_path / "fixture.png"
    image_path.write_bytes(b"not-a-real-image")

    def fake_send_api_request(**kwargs):
        assert kwargs["json_body"] is None
        assert kwargs["headers"]["Content-Type"].startswith("multipart/form-data; boundary=")
        assert b'name="patient_id"' in kwargs["body_bytes"]
        assert b'name="file"; filename="invalid.txt"' in kwargs["body_bytes"]
        assert b"not-a-real-image" in kwargs["body_bytes"]
        return 400, "application/json", '{"error":{"code":"invalid_asset_media_type"}}'

    monkeypatch.setattr(runner, "_send_api_request", fake_send_api_request)
    step = StepSpec(
        name="非图片 multipart 上传",
        action="api_request",
        method="POST",
        path="/api/v1/assets",
        form_fields={"patient_id": "patient-1", "kind": "fundus"},
        multipart_file=MultipartFileSpec(
            field="file",
            asset="上传图片",
            filename="invalid.txt",
            media_type="text/plain",
        ),
        expected_status=400,
        all_keywords=["invalid_asset_media_type"],
    )

    record, saved = runner._execute_api_step(
        step,
        1,
        ResolvedAssets(images={"上传图片": [image_path]}),
        {},
    )

    assert record.status == "passed"
    assert saved == {}
    assert record.input["multipart"]["file"]["asset"] == "上传图片"


def test_api_request_json_body_does_not_require_multipart_input(monkeypatch, tmp_path):
    config = load_config(ROOT / "automation_test_config.yaml")
    runner = TestRunner(ROOT, config, tmp_path)

    def fake_send_api_request(**kwargs):
        assert kwargs["json_body"] == {"message": "hello"}
        assert kwargs["body_bytes"] is None
        return 200, "application/json", '{"ok":true}'

    monkeypatch.setattr(runner, "_send_api_request", fake_send_api_request)
    step = StepSpec(
        name="JSON 请求不应读取 multipart 输入",
        action="api_request",
        method="POST",
        path="/api/v1/test",
        json_body={"message": "hello"},
        expected_status=200,
        all_keywords=["ok"],
    )

    record, saved = runner._execute_api_step(step, 1, ResolvedAssets(), {})

    assert record.status == "passed"
    assert "multipart" not in record.input
    assert saved == {}


def test_runtime_variables_are_not_treated_as_test_assets():
    config = load_config(ROOT / "automation_test_config.yaml")
    case = CaseSpec(
        case_id="1.1.995",
        title="运行时变量预检查测试",
        module="api_contract",
        description="验证由前序 save_fields 生成的运行时变量不会被资源预检查误判为测试资源。",
        steps=[
            StepSpec(
                name="生成运行时变量",
                action="api_request",
                method="POST",
                path="/api/v1/sessions",
                save_fields={
                    "session_id": "session_id",
                    "response_id": "session_id",
                    "question_id": "session_id",
                },
            ),
            StepSpec(
                name="串联运行时变量",
                action="api_request",
                method="POST",
                path="/api/v1/chat/clinic/stream?session_id={{session_id}}",
                json_body={"response_id": "{{response_id}}", "question_id": "{{question_id}}"},
            ),
        ],
    )

    assets = resolve_case_assets(case, config, ROOT)

    assert assets.missing == []


def test_undefined_runtime_variable_fails_during_expansion(tmp_path):
    config = load_config(ROOT / "automation_test_config.yaml")
    runner = TestRunner(ROOT, config, tmp_path)

    try:
        runner._expand_api_text("{{session_id}}", ResolvedAssets(), {})
    except AssertionError as exc:
        assert str(exc) == "运行时变量未定义：session_id"
    else:
        raise AssertionError("undefined runtime variable should fail during expansion")


def test_unreachable_target_fails_before_report_directory(monkeypatch):
    def fail(*args, **kwargs):
        raise OSError("connection refused")

    monkeypatch.setattr("framework.preflight.urlopen", fail)

    try:
        assert_target_reachable("http://127.0.0.1:6006/", 1)
    except PreflightError as exc:
        assert "目标网页不可访问" in str(exc)
    else:
        raise AssertionError("unreachable target should fail preflight")


def test_api_url_quotes_unicode_query(tmp_path):
    config = load_config(ROOT / "automation_test_config.yaml")
    runner = TestRunner(ROOT, config, tmp_path)

    url = runner._api_url("/api/v1/chat/clinic/conversations?limit=1&q=夜间眯眼")

    assert "%E5%A4%9C%E9%97%B4%E7%9C%AF%E7%9C%BC" in url
    assert "夜间眯眼" not in url


def test_api_conversation_ids_only_come_from_saved_fields(tmp_path):
    config = load_config(ROOT / "automation_test_config.yaml")
    runner = TestRunner(ROOT, config, tmp_path)

    assert runner._saved_conversation_ids(
        {
            "response_id": "resp_123",
            "conversation_id": "conv_resp_real",
            "schema_example": "conv_resp_openapi_example",
        }
    ) == ["conv_resp_real"]


def test_save_fields_can_read_sse_data_json(tmp_path):
    config = load_config(ROOT / "automation_test_config.yaml")
    runner = TestRunner(ROOT, config, tmp_path)
    body = (
        'event: response.created\n'
        'data: {"response":{"id":"resp_stream","conversation_id":"conv_resp_stream"}}\n\n'
        'event: response.completed\n'
        'data: {"response":{"id":"resp_stream","conversation_id":"conv_resp_stream"}}\n\n'
    )

    assert runner._saved_api_fields(
        body,
        {
            "response_id": "response.id",
            "conversation_id": "response.conversation_id",
        },
    ) == {
        "response_id": "resp_stream",
        "conversation_id": "conv_resp_stream",
    }


def test_api_load_step_collects_metrics_and_saved_fields(monkeypatch, tmp_path):
    config = load_config(ROOT / "automation_test_config.yaml")
    runner = TestRunner(ROOT, config, tmp_path)
    lock = threading.Lock()
    active = 0
    max_active = 0
    sequence = 0

    def fake_send_api_request(**kwargs):
        nonlocal active, max_active, sequence
        with lock:
            sequence += 1
            current = sequence
            active += 1
            max_active = max(max_active, active)
        time.sleep(0.02)
        with lock:
            active -= 1
        body = {
            "total": 10,
            "by_source": {},
            "status_counts": {},
            "conversation_id": f"conv_load_{current}",
        }
        return 200, "application/json", json.dumps(body)

    monkeypatch.setattr(runner, "_send_api_request", fake_send_api_request)

    step = StepSpec(
        name="并发指标采集",
        action="api_load_test",
        method="GET",
        path="/api/v1/logs/overview",
        warmup_requests=1,
        total_requests=4,
        concurrency=2,
        expected_status=200,
        all_keywords=["total", "by_source", "status_counts"],
        save_fields={"conversation_ids": "conversation_id"},
        max_p95_seconds=1,
        max_avg_seconds=1,
    )

    record, saved = runner._execute_api_load_step(
        step,
        1,
        ResolvedAssets(),
        {},
    )

    assert record.status == "passed"
    assert len(saved["conversation_ids"]) == 4
    assert all(value.startswith("conv_load_") for value in saved["conversation_ids"])
    assert max_active == 2
    assert "throughput_rps" in record.output
    assert "latency_seconds" in record.output
    assert "latency_summary" in record.output
    assert [assertion.kind for assertion in record.assertions] == [
        "load_success_rate",
        "success_latency_p95_seconds",
        "success_latency_avg_seconds",
    ]


def test_load_latency_metrics_separate_fast_failures_from_successes(tmp_path):
    runner = TestRunner(
        ROOT,
        load_config(ROOT / "automation_test_config.yaml"),
        tmp_path,
    )
    executor = runner._load_test_executor
    step = StepSpec(
        name="成功时延口径",
        action="api_load_test",
        method="GET",
        path="/health",
        total_requests=4,
        concurrency=4,
        min_success_rate=0.5,
        max_p95_seconds=0.08,
        max_avg_seconds=0.08,
    )
    load_results = [
        {
            "phase": "load",
            "request_index": 1,
            "passed": False,
            "duration_seconds": 0.001,
            "status_code": 500,
            "error": None,
            "missing": ["500"],
            "found_forbidden": [],
            "body_excerpt": "x" * 600,
            "variant": "fast_failure",
            "request_started_at": 1.0,
            "stream_event_seconds": {},
        },
        {
            "phase": "load",
            "request_index": 2,
            "passed": False,
            "duration_seconds": 0.001,
            "status_code": 500,
            "error": None,
            "missing": ["500"],
            "found_forbidden": [],
            "body_excerpt": "y" * 600,
            "variant": "fast_failure",
            "request_started_at": 1.001,
            "stream_event_seconds": {},
        },
        {
            "phase": "load",
            "request_index": 3,
            "passed": True,
            "duration_seconds": 0.1,
            "status_code": 200,
            "error": None,
            "missing": [],
            "found_forbidden": [],
            "body_excerpt": "successful response",
            "variant": "success",
            "request_started_at": 1.002,
            "stream_event_seconds": {},
        },
        {
            "phase": "load",
            "request_index": 4,
            "passed": True,
            "duration_seconds": 0.1,
            "status_code": 200,
            "error": None,
            "missing": [],
            "found_forbidden": [],
            "body_excerpt": "successful response",
            "variant": "success",
            "request_started_at": 1.003,
            "stream_event_seconds": {},
        },
    ]

    assertions = executor._assertions(step, load_results)
    summary = json.loads(
        executor._format_output(
            {"total_requests": 4, "concurrency": 4},
            [],
            load_results,
            wall_seconds=0.1,
        )
    )

    assert summary["metrics"]["latency_seconds"]["avg"] == 0.051
    assert summary["metrics"]["success_latency_seconds"]["avg"] == 0.1
    assert summary["metrics"]["failure_latency_seconds"]["avg"] == 0.001
    assert summary["sample_failures"][0]["body_excerpt"] == "x" * 300
    assert "sample_responses" not in summary
    assert [assertion.kind for assertion in assertions] == [
        "load_success_rate",
        "success_latency_p95_seconds",
        "success_latency_avg_seconds",
    ]
    assert all(not assertion.passed for assertion in assertions[1:])


def test_load_summary_stays_compact_for_thousands_of_failures(tmp_path):
    runner = TestRunner(
        ROOT,
        load_config(ROOT / "automation_test_config.yaml"),
        tmp_path,
    )
    load_results = [
        {
            "phase": "load",
            "request_index": index,
            "passed": False,
            "duration_seconds": 0.001,
            "status_code": 500,
            "error": None,
            "missing": ["500"],
            "found_forbidden": [],
            "body_excerpt": "x" * 600,
            "variant": "overload",
            "request_started_at": float(index),
            "stream_event_seconds": {},
        }
        for index in range(1, 4001)
    ]

    output = runner._load_test_executor._format_output(
        {"total_requests": 4000, "concurrency": 4000},
        [],
        load_results,
        wall_seconds=4.0,
    )
    summary = json.loads(output)

    assert len(summary["sample_failures"]) == 5
    assert summary["failure_sample_omitted"] == 3995
    assert len(output) < 10_000


def test_api_load_step_runs_independent_request_sequences(monkeypatch, tmp_path):
    config = load_config(ROOT / "automation_test_config.yaml")
    config.database_testing.enabled = False
    runner = TestRunner(ROOT, config, tmp_path)
    lock = threading.Lock()
    active = 0
    max_active = 0
    session_sequence = 0
    stream_session_ids = []

    def fake_send_api_request(**kwargs):
        nonlocal active, max_active, session_sequence
        with lock:
            active += 1
            max_active = max(max_active, active)
        time.sleep(0.01)
        with lock:
            active -= 1

        url = kwargs["url"]
        if url.endswith("/api/v1/sessions"):
            with lock:
                session_sequence += 1
                session_id = f"sess_load_{session_sequence}"
            return 200, "application/json", json.dumps({"session_id": session_id})

        assert url.endswith("/api/v1/chat/clinic/stream")
        session_id = kwargs["json_body"]["session_id"]
        with lock:
            stream_session_ids.append(session_id)
        body = {"message": {"text": "请完成红旗筛查"}, "done": True}
        return 200, "application/json", json.dumps(body, ensure_ascii=False)

    monkeypatch.setattr(runner, "_send_api_request", fake_send_api_request)

    step = StepSpec(
        name="AI 诊室独立用户序列",
        action="api_load_test",
        warmup_requests=1,
        total_requests=4,
        concurrency=2,
        request_steps=[
            {
                "name": "创建 clinic session",
                "method": "POST",
                "path": "/api/v1/sessions",
                "expected_status": 200,
                "json_body": {"tab_key": "clinic"},
                "all_keywords": ["session_id"],
                "save_fields": {"session_id": "session_id"},
            },
            {
                "name": "发送首条主诉",
                "method": "POST",
                "path": "/api/v1/chat/clinic/stream",
                "expected_status": 200,
                "json_body": {
                    "session_id": "{{session_id}}",
                    "message": {"text": "孩子看黑板不清楚。", "images": []},
                },
                "all_keywords": ["message", "done"],
            },
        ],
        min_success_rate=1.0,
        max_p95_seconds=1.0,
    )

    record, saved = runner._execute_api_load_step(
        step,
        1,
        ResolvedAssets(),
        {},
    )

    assert record.status == "passed"
    assert saved == {}
    assert max_active == 2
    assert len(stream_session_ids) == 5
    assert len(set(stream_session_ids)) == 5
    assert "sequence_mode" in record.input
    assert "latency_seconds" in record.output


def test_api_load_step_releases_equal_concurrency_as_one_burst(monkeypatch, tmp_path):
    config = load_config(ROOT / "automation_test_config.yaml")
    runner = TestRunner(ROOT, config, tmp_path)
    lock = threading.Lock()
    active = 0
    max_active = 0
    request_started = []

    def fake_send_api_request(**kwargs):
        nonlocal active, max_active
        with lock:
            request_started.append(time.monotonic())
            active += 1
            max_active = max(max_active, active)
        time.sleep(0.02)
        with lock:
            active -= 1
        return 200, "application/json", json.dumps({"ok": True})

    monkeypatch.setattr(runner, "_send_api_request", fake_send_api_request)
    step = StepSpec(
        name="单波次并发闸门",
        action="api_load_test",
        method="GET",
        path="/health",
        total_requests=4,
        concurrency=4,
        warmup_requests=0,
        expected_status=200,
    )

    record, _ = runner._execute_api_load_step(step, 1, ResolvedAssets(), {})
    summary = json.loads(record.output)

    assert record.status == "passed"
    assert max_active == 4
    assert len(request_started) == 4
    assert summary["metrics"]["launch_spread_seconds"] < 0.2


def test_case_concurrency_levels_expand_to_separate_report_stages(monkeypatch, tmp_path):
    config = load_config(ROOT / "automation_test_config.yaml")
    runner = TestRunner(ROOT, config, tmp_path)

    def fake_send_api_request(**kwargs):
        return 200, "application/json", json.dumps({"ok": True})

    monkeypatch.setattr(runner, "_send_api_request", fake_send_api_request)
    case = CaseSpec(
        case_id="E2-901",
        title="动态档位报告",
        module="performance",
        description="验证顶层并发档位数组会生成多个独立的压力测试报告阶段。",
        concurrency_levels=[2, 4],
        steps=[
            StepSpec(
                name="攻击式突发",
                action="api_load_test",
                method="GET",
                path="/health",
            )
        ],
    )

    result = runner._run_api_once(case, 1, ResolvedAssets())

    assert result.status == "passed"
    assert [record.name for record in result.steps] == [
        "攻击式突发：2 请求 2 并发",
        "攻击式突发：4 请求 4 并发",
    ]
    assert [
        (
            json.loads(record.output)["profile"]["total_requests"],
            json.loads(record.output)["profile"]["concurrency"],
        )
        for record in result.steps
    ] == [(2, 2), (4, 4)]
    detail_html = _detail_html(result, str(config.environment.base_url))
    assert "攻击式突发：2 请求 2 并发" in detail_html
    assert "攻击式突发：4 请求 4 并发" in detail_html
    assert "压力测试结果" in detail_html


def test_case_concurrency_levels_continue_after_a_failed_stage(monkeypatch, tmp_path):
    config = load_config(ROOT / "automation_test_config.yaml")
    runner = TestRunner(ROOT, config, tmp_path)
    request_count = 0

    def fake_send_api_request(**kwargs):
        nonlocal request_count
        request_count += 1
        status = 500 if request_count <= 2 else 200
        return status, "application/json", json.dumps({"ok": status == 200})

    monkeypatch.setattr(runner, "_send_api_request", fake_send_api_request)
    case = CaseSpec(
        case_id="E2-902",
        title="失败后继续执行",
        module="performance",
        description="验证低并发档位失败后仍会执行后续档位并保留全部结果。",
        concurrency_levels=[2, 4],
        steps=[
            StepSpec(
                name="攻击式突发",
                action="api_load_test",
                method="GET",
                path="/health",
            )
        ],
    )

    result = runner._run_api_once(case, 1, ResolvedAssets())

    assert result.status == "failed"
    assert "攻击式突发：2 请求 2 并发" in (result.error or "")
    assert [(record.name, record.status) for record in result.steps] == [
        ("攻击式突发：2 请求 2 并发", "failed"),
        ("攻击式突发：4 请求 4 并发", "passed"),
    ]
    detail_html = _detail_html(result, str(config.environment.base_url))
    assert "攻击式突发：2 请求 2 并发" in detail_html
    assert "攻击式突发：4 请求 4 并发" in detail_html


def test_api_load_step_prepares_image_requests_before_burst(monkeypatch, tmp_path):
    config = load_config(ROOT / "automation_test_config.yaml")
    config.database_testing.enabled = False
    runner = TestRunner(ROOT, config, tmp_path)
    image_path = tmp_path / "fundus.png"
    image_path.write_bytes(b"prepared-image")
    prepared_threads = []
    sent_image_urls = []

    def fake_image_data_url(path):
        prepared_threads.append(threading.current_thread().name)
        return f"data:image/png;base64,{path.read_bytes().decode('ascii')}"

    def fake_send_api_request(**kwargs):
        assert len(prepared_threads) == 4
        sent_image_urls.append(kwargs["json_body"]["image"])
        assert kwargs["body_bytes"] == (
            b'{"image": "data:image/png;base64,prepared-image"}'
        )
        return 200, "application/json", json.dumps({"ok": True})

    monkeypatch.setattr(runner, "_image_data_url", fake_image_data_url)
    monkeypatch.setattr(runner, "_send_api_request", fake_send_api_request)
    step = StepSpec(
        name="预构建图片突发请求",
        action="api_load_test",
        total_requests=4,
        concurrency=4,
        request_variants=[
            {
                "name": "fundus",
                "method": "POST",
                "path": "/api/v1/chat",
                "json_body": {"image": "{{data_url:眼底图}}"},
                "expected_status": 200,
            }
        ],
    )

    record, _ = runner._execute_api_load_step(
        step,
        1,
        ResolvedAssets(images={"眼底图": [image_path]}),
        {},
    )

    assert record.status == "passed"
    assert prepared_threads == ["MainThread"] * 4
    assert sent_image_urls == ["data:image/png;base64,prepared-image"] * 4
    assert record.input["prepared_load_requests"] == 4


def test_load_step_comparison_reports_baseline_and_burst_latency(tmp_path):
    runner = TestRunner(
        ROOT,
        load_config(ROOT / "automation_test_config.yaml"),
        tmp_path,
    )
    baseline = StepRecord(
        index=1,
        name="单次",
        action="api_load_test",
        started_at="now",
        duration_seconds=1,
        status="passed",
        input={},
        output=json.dumps(
            {
                "profile": {"total_requests": 1, "concurrency": 1},
                "metrics": {
                    "success_rate": 1.0,
                    "latency_seconds": {"avg": 2.0, "min": 2.0, "max": 2.0},
                },
            }
        ),
    )
    burst = StepRecord(
        index=2,
        name="瞬时",
        action="api_load_test",
        started_at="now",
        duration_seconds=10,
        status="passed",
        input={},
        output=json.dumps(
            {
                "profile": {"total_requests": 10, "concurrency": 10},
                "metrics": {
                    "success_rate": 1.0,
                    "latency_seconds": {"avg": 3.0, "min": 1.5, "max": 5.0},
                    "launch_spread_seconds": 0.01,
                },
            }
        ),
    )

    runner._append_load_comparisons([baseline, burst])
    comparison = json.loads(burst.output)["latency_comparison"]

    assert comparison["comparison_valid"] is True
    assert comparison["baseline_1_request"]["actual_latency_seconds"] == 2.0
    assert comparison["burst_10_requests"]["average_latency_seconds"] == 3.0
    assert comparison["burst_10_requests"]["fastest_latency_seconds"] == 1.5
    assert comparison["burst_10_requests"]["slowest_latency_seconds"] == 5.0
    assert comparison["average_delta_seconds"] == 1.0
    assert comparison["average_slowdown_ratio"] == 1.5


def test_load_step_comparison_marks_failed_burst_invalid(tmp_path):
    runner = TestRunner(
        ROOT,
        load_config(ROOT / "automation_test_config.yaml"),
        tmp_path,
    )
    baseline = StepRecord(
        index=1,
        name="单次",
        action="api_load_test",
        started_at="now",
        duration_seconds=1,
        status="passed",
        input={},
        output=json.dumps(
            {
                "profile": {"total_requests": 1, "concurrency": 1},
                "metrics": {
                    "success_rate": 1.0,
                    "latency_seconds": {"avg": 2.0, "min": 2.0, "max": 2.0},
                },
            }
        ),
    )
    burst = StepRecord(
        index=2,
        name="瞬时",
        action="api_load_test",
        started_at="now",
        duration_seconds=10,
        status="failed",
        input={},
        output=json.dumps(
            {
                "profile": {"total_requests": 10, "concurrency": 10},
                "metrics": {
                    "success_rate": 0.4,
                    "latency_seconds": {"avg": 3.0, "min": 1.5, "max": 5.0},
                    "launch_spread_seconds": 0.01,
                },
            }
        ),
    )

    runner._append_load_comparisons([baseline, burst])
    comparison = json.loads(burst.output)["latency_comparison"]

    assert comparison["comparison_valid"] is False
    assert comparison["burst_10_requests"]["success_rate"] == 0.4
    assert comparison["average_slowdown_ratio"] == 1.5


def test_api_load_step_reports_mixed_request_variants(monkeypatch, tmp_path):
    config = load_config(ROOT / "automation_test_config.yaml")
    config.database_testing.enabled = False
    runner = TestRunner(ROOT, config, tmp_path)
    seen_variants = []

    def fake_send_api_request(**kwargs):
        body = kwargs["json_body"]
        variant = body["metadata"]["load_variant"]
        seen_variants.append(variant)
        response = {
            "id": f"resp_{len(seen_variants)}",
            "conversation_id": f"conv_{len(seen_variants)}",
            "output": [{"content": [{"text": f"{variant} 建议 指南"}]}],
            "metadata": {"variant": variant},
        }
        return 200, "application/json", json.dumps(response, ensure_ascii=False)

    monkeypatch.setattr(runner, "_send_api_request", fake_send_api_request)

    step = StepSpec(
        name="混合模块并发",
        action="api_load_test",
        warmup_requests=0,
        total_requests=4,
        concurrency=2,
        request_variants=[
            {
                "name": "general_chat",
                "method": "POST",
                "path": "/api/v1/chat",
                "expected_status": 200,
                "json_body": {
                    "input": [{"role": "user", "content": [{"type": "input_text", "text": "建议"}]}],
                    "metadata": {"load_variant": "general_chat"},
                },
                "all_keywords": ["id", "conversation_id", "output", "metadata"],
            },
            {
                "name": "rag",
                "method": "POST",
                "path": "/api/v1/chat",
                "expected_status": 200,
                "json_body": {
                    "input": [{"role": "user", "content": [{"type": "input_text", "text": "指南"}]}],
                    "metadata": {"load_variant": "rag"},
                },
                "all_keywords": ["id", "conversation_id", "output", "metadata"],
                "any_keywords": ["指南"],
            },
        ],
        min_success_rate=1.0,
        max_p95_seconds=1.0,
    )

    record, saved = runner._execute_api_load_step(step, 1, ResolvedAssets(), {})

    assert record.status == "passed"
    assert saved == {}
    assert sorted(seen_variants) == ["general_chat", "general_chat", "rag", "rag"]
    parsed = json.loads(record.output)
    assert sorted(parsed["by_variant"]) == ["general_chat", "rag"]
    assert parsed["by_variant"]["general_chat"]["total"] == 2
    assert parsed["by_variant"]["rag"]["total"] == 2
    assert parsed["sample_failures"] == []


def test_api_load_step_reports_professional_stream_milestones(monkeypatch, tmp_path):
    config = load_config(ROOT / "automation_test_config.yaml")
    config.database_testing.enabled = False
    runner = TestRunner(ROOT, config, tmp_path)

    def fake_send_sse_api_request(**kwargs):
        assert kwargs["stream_events"] == [
            {
                "event": "response.reasoning_text.delta",
                "metric": "first_reasoning_seconds",
            },
            {
                "event": "response.completed",
                "metric": "final_answer_seconds",
            },
        ]
        return (
            200,
            "text/event-stream",
            "event: response.reasoning_text.delta\n\n"
            "event: response.completed\n\n",
            {"first_reasoning_seconds": 0.12, "final_answer_seconds": 0.48},
        )

    monkeypatch.setattr(runner, "_send_sse_api_request", fake_send_sse_api_request)
    step = StepSpec(
        name="专业问答流式节点",
        action="api_load_test",
        total_requests=4,
        concurrency=4,
        request_variants=[
            {
                "name": "professional_qa",
                "method": "POST",
                "path": "/api/v1/chat",
                "json_body": {"stream": True},
                "stream_events": [
                    {
                        "event": "response.reasoning_text.delta",
                        "metric": "first_reasoning_seconds",
                    },
                    {
                        "event": "response.completed",
                        "metric": "final_answer_seconds",
                    },
                ],
            }
        ],
        min_success_rate=1.0,
    )

    record, _ = runner._execute_api_load_step(step, 1, ResolvedAssets(), {})

    parsed = json.loads(record.output)
    milestones = parsed["by_variant"]["professional_qa"]["stream_event_seconds"]
    assert milestones["first_reasoning_seconds"] == {
        "avg": 0.12,
        "min": 0.12,
        "max": 0.12,
    }
    assert milestones["final_answer_seconds"] == {
        "avg": 0.48,
        "min": 0.48,
        "max": 0.48,
    }
