from __future__ import annotations

import base64
import json
import mimetypes
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Dict, List
from urllib.error import HTTPError
from urllib.parse import (
    parse_qsl,
    quote,
    urlencode,
    urljoin,
    urlparse,
    urlsplit,
    urlunsplit,
)
from urllib.request import Request, urlopen
from uuid import uuid4

from playwright.sync_api import sync_playwright

from .assets import (
    ResolvedAssets,
    assert_groundtruth,
    expand_asset_images,
    expand_asset_text,
    resolve_case_assets,
)
from .authentication import AuthenticationManager
from .load_testing import LoadTestExecutionError, LoadTestExecutor
from .models import AppConfig, CaseResult, CaseSpec, StepRecord, StepSpec
from .models import AssertionRecord
from .page import PMAgentPage
from .utils import local_timestamp


class TestRunner:
    __test__ = False

    def __init__(self, project_root: Path, config: AppConfig, output_dir: Path):
        self.project_root = project_root
        self.config = config
        self.output_dir = output_dir
        self._database_patient_id: str | None = None
        self._database_patient_lock = threading.Lock()
        self._authentication = AuthenticationManager(
            config.account,
            self._api_base_url(),
        )
        self._load_test_executor = LoadTestExecutor(self)

    def prepare_authentication(self) -> None:
        self._authentication.prepare(
            min(30, self.config.execution.navigation_timeout_seconds)
        )

    def run(self, cases: List[CaseSpec]) -> List[CaseResult]:
        if not cases:
            return []
        workers = 1 if self.config.execution.stop_on_failure else self.config.execution.workers
        if workers == 1:
            results = []
            for case in cases:
                result = self._run_with_retries(case)
                results.append(result)
                self._announce(result)
                if result.status == "failed" and self.config.execution.stop_on_failure:
                    break
            return results

        results_by_id: Dict[str, CaseResult] = {}
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="pmagent") as pool:
            futures = {pool.submit(self._run_with_retries, case): case for case in cases}
            for future in as_completed(futures):
                result = future.result()
                results_by_id[result.case_id] = result
                self._announce(result)
        return [results_by_id[case.case_id] for case in cases]

    def _announce(self, result: CaseResult) -> None:
        message = result.error or result.skip_reason or ""
        print(f"[{result.status.upper():7}] {result.case_id} {result.title} {message}")

    def _run_with_retries(self, case: CaseSpec) -> CaseResult:
        last: CaseResult | None = None
        for attempt in range(1, self.config.execution.retries + 2):
            last = self._run_once(case, attempt)
            if last.status != "failed":
                break
        assert last is not None
        return last

    def _skipped(self, case: CaseSpec, attempt: int, reason: str) -> CaseResult:
        now = local_timestamp()
        return CaseResult(
            case_id=case.case_id,
            title=case.title,
            case_directory=case.case_directory,
            module=case.module,
            description=case.description,
            status="skipped",
            started_at=now,
            finished_at=now,
            duration_seconds=0,
            attempt=attempt,
            skip_reason=reason,
            url=str(self.config.environment.base_url),
        )

    def _run_once(self, case: CaseSpec, attempt: int) -> CaseResult:
        if case.requires_database and not self.config.database_testing.enabled:
            return self._skipped(
                case,
                attempt,
                "数据库专用用例未启用：请在 database_testing.enabled 中显式开启。",
            )
        assets = resolve_case_assets(case, self.config, self.project_root)
        if assets.missing:
            reason = "缺少测试资源：" + "；".join(assets.missing)
            return self._skipped(case, attempt, reason)

        if case.module in {"api_contract", "performance"}:
            return self._run_api_once(case, attempt, assets)

        return self._run_browser_once(case, attempt, assets)

    def _run_browser_once(
        self, case: CaseSpec, attempt: int, assets: ResolvedAssets
    ) -> CaseResult:
        started_at = local_timestamp()
        started = time.monotonic()
        step_records: List[StepRecord] = []
        conversation_ids: List[str] = []
        error = None
        browser = context = None
        status = "passed"

        try:
            with sync_playwright() as playwright:
                browser_type = getattr(playwright, self.config.execution.browser.engine)
                launch_options = {
                    "headless": self.config.execution.browser.headless,
                }
                if self.config.execution.browser.channel:
                    launch_options["channel"] = self.config.execution.browser.channel
                try:
                    browser = browser_type.launch(**launch_options)
                    context = browser.new_context(
                        viewport=self.config.execution.browser.viewport.model_dump()
                    )
                    self._authentication.install_browser_cookie(
                        context,
                        str(self.config.environment.base_url),
                    )
                    page = context.new_page()
                    response = page.goto(
                        str(self.config.environment.base_url),
                        wait_until="domcontentloaded",
                        timeout=self.config.execution.navigation_timeout_seconds * 1000,
                    )
                    if response and response.status >= 400:
                        raise AssertionError(f"首页返回 HTTP {response.status}")
                    auth_status = self._authentication.ensure_browser_authenticated(
                        page,
                        str(self.config.environment.base_url),
                        self.config.execution.navigation_timeout_seconds,
                    )
                    step_records.append(
                        StepRecord(
                            index=0,
                            name="检查浏览器登录状态",
                            action="authenticate",
                            started_at=local_timestamp(),
                            duration_seconds=0,
                            status="passed",
                            input={
                                "username": self._authentication.username,
                            },
                            output=auth_status,
                        )
                    )
                    app = PMAgentPage(page, self.config.execution.timeout_seconds)
                    if case.module in {"unified_entry", "ai_clinic"}:
                        app.switch_module(case.module)
                    for index, step in enumerate(case.steps, start=1):
                        try:
                            step_records.append(
                                self._execute_step(case, step, index, app, assets)
                            )
                        except StepExecutionError as step_error:
                            step_records.append(step_error.record)
                            raise
                        finally:
                            conversation_ids = self._conversation_ids(
                                app, case.module, conversation_ids
                            )
                finally:
                    if context is not None:
                        context.close()
                    if browser is not None:
                        browser.close()
        except Exception as exc:
            status = "failed"
            error = f"{type(exc).__name__}: {exc}"
            if not step_records:
                step_records.append(
                    StepRecord(
                        index=0,
                        name="初始化浏览器与页面",
                        action="initialize",
                        started_at=started_at,
                        duration_seconds=round(time.monotonic() - started, 3),
                        status="failed",
                        error=error,
                    )
                )

        result = CaseResult(
            case_id=case.case_id,
            title=case.title,
            case_directory=case.case_directory,
            module=case.module,
            description=case.description,
            status=status,
            started_at=started_at,
            finished_at=local_timestamp(),
            duration_seconds=round(time.monotonic() - started, 3),
            attempt=attempt,
            error=error,
            url=str(self.config.environment.base_url),
            conversation_ids=conversation_ids,
            sampled_assets=assets.sampled_assets(),
            steps=step_records,
        )
        return result

    def _run_api_once(
        self, case: CaseSpec, attempt: int, assets: ResolvedAssets
    ) -> CaseResult:
        started_at = local_timestamp()
        started = time.monotonic()
        step_records: List[StepRecord] = []
        conversation_ids: List[str] = []
        variables: Dict[str, object] = {}
        error = None
        status = "passed"
        failed_load_stages: List[str] = []

        try:
            variables.update(self._initial_api_variables(case))
            for index, step in enumerate(self._api_execution_steps(case), start=1):
                try:
                    record, saved = self._execute_api_case_step(
                        step, index, assets, variables
                    )
                    step_records.append(record)
                    variables.update(saved)
                    for conversation_id in self._saved_conversation_ids(saved):
                        if conversation_id not in conversation_ids:
                            conversation_ids.append(conversation_id)
                except (StepExecutionError, LoadTestExecutionError) as step_error:
                    step_records.append(step_error.record)
                    if case.concurrency_levels and step.action == "api_load_test":
                        failed_load_stages.append(step.name)
                        continue
                    raise
            if failed_load_stages:
                raise AssertionError(
                    "多档位压力测试存在失败档位：" + "；".join(failed_load_stages)
                )
        except Exception as exc:
            status = "failed"
            error = f"{type(exc).__name__}: {exc}"
            if not step_records:
                step_records.append(
                    StepRecord(
                        index=0,
                        name="初始化 API 用例",
                        action="initialize",
                        started_at=started_at,
                        duration_seconds=round(time.monotonic() - started, 3),
                        status="failed",
                        error=error,
                    )
                )
        self._append_load_comparisons(step_records)

        cleanup_errors: List[str] = []
        for cleanup_step in case.cleanup_steps:
            index = len(step_records) + 1
            unresolved = self._unresolved_step_variables(cleanup_step, variables)
            if unresolved:
                step_records.append(
                    StepRecord(
                        index=index,
                        name=cleanup_step.name,
                        action="cleanup_skipped",
                        started_at=local_timestamp(),
                        duration_seconds=0,
                        status="passed",
                        input={"unresolved_variables": unresolved},
                        output="前置资源未创建，本清理步骤无需执行。",
                    )
                )
                continue
            try:
                record, saved = self._execute_api_case_step(
                    cleanup_step, index, assets, variables
                )
                record.action = "cleanup_api_request"
                step_records.append(record)
                variables.update(saved)
            except (StepExecutionError, LoadTestExecutionError) as cleanup_error:
                cleanup_error.record.action = "cleanup_api_request"
                step_records.append(cleanup_error.record)
                cleanup_errors.append(
                    f"{cleanup_step.name}: {cleanup_error.record.error or cleanup_error}"
                )

        if cleanup_errors:
            status = "failed"
            cleanup_message = "清理失败：" + "；".join(cleanup_errors)
            error = f"{error}；{cleanup_message}" if error else cleanup_message

        return CaseResult(
            case_id=case.case_id,
            title=case.title,
            case_directory=case.case_directory,
            module=case.module,
            description=case.description,
            status=status,
            started_at=started_at,
            finished_at=local_timestamp(),
            duration_seconds=round(time.monotonic() - started, 3),
            attempt=attempt,
            error=error,
            url=self._api_base_url(),
            conversation_ids=conversation_ids,
            sampled_assets=assets.sampled_assets(),
            steps=step_records,
        )

    def _execute_api_case_step(
        self,
        step: StepSpec,
        index: int,
        assets: ResolvedAssets,
        variables: Dict[str, object],
    ) -> tuple[StepRecord, Dict[str, object]]:
        if step.action == "api_load_test":
            return self._execute_api_load_step(step, index, assets, variables)
        if step.action == "api_clinic_advance":
            return self._execute_api_clinic_advance_step(
                step, index, assets, variables
            )
        if step.action == "api_poll":
            return self._execute_api_poll_step(step, index, assets, variables)
        return self._execute_api_step(step, index, assets, variables)

    @staticmethod
    def _unresolved_step_variables(
        step: StepSpec, variables: Dict[str, object]
    ) -> List[str]:
        serialized = json.dumps(step.model_dump(mode="json"), ensure_ascii=False)
        tokens = {
            match.group(1).strip()
            for match in re.finditer(r"\{\{([^{}]+)\}\}", serialized)
        }
        return sorted(
            token
            for token in tokens
            if token not in variables
            and not token.startswith(("base64:", "data_url:"))
        )

    def _api_execution_steps(self, case: CaseSpec) -> List[StepSpec]:
        if not case.concurrency_levels:
            return case.steps
        expanded_steps: List[StepSpec] = []
        for step in case.steps:
            if step.action != "api_load_test":
                expanded_steps.append(step)
                continue
            for level in case.concurrency_levels:
                expanded_steps.append(
                    step.model_copy(
                        update={
                            "name": f"{step.name}：{level} 请求 {level} 并发",
                            "total_requests": level,
                            "concurrency": level,
                        }
                    )
                )
        return expanded_steps

    def _conversation_ids(
        self, app: PMAgentPage, module: str, current: List[str]
    ) -> List[str]:
        try:
            latest = app.conversation_ids(module)
        except Exception:
            return current
        merged = [*current]
        for conversation_id in latest:
            if conversation_id not in merged:
                merged.append(conversation_id)
        return merged

    def _execute_step(
        self,
        case: CaseSpec,
        step: StepSpec,
        index: int,
        app: PMAgentPage,
        assets: ResolvedAssets,
    ) -> StepRecord:
        started_at = local_timestamp()
        started = time.monotonic()
        output = ""
        assertions = []
        inputs: Dict[str, object] = {}
        timeout = step.timeout_seconds or (
            min(15, self.config.execution.timeout_seconds)
            if step.action == "expect_visible"
            else self.config.execution.timeout_seconds
        )
        try:
            if step.action == "send_message":
                text, image_paths, inputs = self._message_inputs(step, assets)
                output = app.send_message(
                    text,
                    image_paths,
                    timeout,
                    allow_visible_error=step.allow_visible_error,
                )
            elif step.action == "expect_send_disabled":
                text, image_paths, inputs = self._message_inputs(step, assets)
                output = app.expect_send_disabled(text, image_paths)
            elif step.action == "expect_visible":
                inputs = self._keyword_inputs(step)
                output, assertions = app.assert_visible(
                    step.any_keywords,
                    step.all_keywords,
                    step.none_keywords,
                    step.keyword_groups,
                    timeout,
                )
            elif step.action == "open_url":
                output = app.open_url(
                    str(self.config.environment.base_url),
                    step.text or "",
                    timeout,
                )
                inputs = {"url": step.text}
                if (
                    step.any_keywords
                    or step.all_keywords
                    or step.none_keywords
                    or step.keyword_groups
                ):
                    output, assertions = app.assert_visible(
                        step.any_keywords,
                        step.all_keywords,
                        step.none_keywords,
                        step.keyword_groups,
                        timeout,
                    )
            elif step.action == "expect_report_matches":
                inputs = self._keyword_inputs(step)
                output, assertions = app.assert_latest_reply(
                    step.any_keywords,
                    step.all_keywords,
                    step.none_keywords,
                    step.keyword_groups,
                    timeout,
                )
            elif step.action == "choose_option":
                before = app.main_text()
                before_error = app.visible_error_text()
                assistant_count = app.assistant_count()
                choices = self._step_texts(step)
                chosen = app.choose_option(choices, step.button)
                inputs = {"chosen": chosen, "submit_button": step.button}
                output = app.wait_for_new_assistant(
                    assistant_count,
                    before,
                    timeout,
                    before_error_text=before_error,
                )
            elif step.action == "answer_card":
                inputs = {"text": step.text}
                output = app.answer_card(step.text, timeout)
            elif step.action == "click_button":
                before = app.main_text()
                names = self._step_texts(step)
                clicked = app.click_named_button(names)
                inputs = {"clicked": clicked}
                output = app.wait_for_changed_output(before, timeout)
            elif step.action == "reload":
                app.page.reload(wait_until="domcontentloaded")
                output = app.main_text()
            elif step.action == "switch_module":
                module = step.text or case.module
                app.switch_module(module)
                output = app.main_text()
            elif step.action == "manual_review":
                inputs = {"note": step.text}
                output = step.text or ""
            if step.groundtruth_assets:
                assertions.extend(
                    self._groundtruth_assertions(
                        app,
                        step.groundtruth_assets,
                        assets,
                    )
                )
                failures = [record for record in assertions if not record.passed]
                if failures:
                    missing = [
                        item
                        for record in failures
                        for item in record.missing
                    ]
                    raise AssertionError(
                        "groundtruth 比对失败：" + "；".join(missing)
                    )

            return StepRecord(
                index=index,
                name=step.name,
                action=step.action,
                started_at=started_at,
                duration_seconds=round(time.monotonic() - started, 3),
                status="passed",
                input=inputs,
                output=output,
                assertions=assertions,
            )
        except Exception as exc:
            record = StepRecord(
                index=index,
                name=step.name,
                action=step.action,
                started_at=started_at,
                duration_seconds=round(time.monotonic() - started, 3),
                status="failed",
                input=inputs,
                output=output,
                assertions=assertions,
                error=f"{type(exc).__name__}: {exc}",
            )
            # 失败记录需要在异常向上抛出前进入报告。
            raise StepExecutionError(record) from exc

    def _execute_api_load_step(
        self,
        step: StepSpec,
        index: int,
        assets: ResolvedAssets,
        variables: Dict[str, object],
    ) -> tuple[StepRecord, Dict[str, object]]:
        return self._load_test_executor.execute(step, index, assets, variables)

    def _execute_api_poll_step(
        self,
        step: StepSpec,
        index: int,
        assets: ResolvedAssets,
        variables: Dict[str, object],
    ) -> tuple[StepRecord, Dict[str, object]]:
        started_at = local_timestamp()
        started = time.monotonic()
        timeout = step.timeout_seconds or self.config.execution.timeout_seconds
        deadline = started + timeout
        attempts = 0
        last_record: StepRecord | None = None
        terminal_keywords = self._expand_api_strings(
            step.terminal_keywords, assets, variables
        )
        request_step = step.model_copy(
            update={
                "action": "api_request",
                "method": "GET",
                "timeout_seconds": min(timeout, 30),
            }
        )

        while True:
            attempts += 1
            step_error: StepExecutionError | None = None
            try:
                record, saved = self._execute_api_step(
                    request_step, index, assets, variables
                )
            except StepExecutionError as exc:
                last_record = exc.record
                step_error = exc
            else:
                last_record = record

            terminal_hits = [
                keyword
                for keyword in terminal_keywords
                if keyword in last_record.output
            ]
            if terminal_hits:
                last_record.assertions.append(
                    AssertionRecord(
                        passed=False,
                        kind="terminal_keywords",
                        expected=terminal_keywords,
                        found_forbidden=terminal_hits,
                    )
                )
                last_record.status = "failed"
                last_record.error = (
                    "AssertionError: API 轮询命中终止关键词："
                    + "、".join(terminal_hits)
                )
                last_record.action = "api_poll"
                last_record.started_at = started_at
                last_record.duration_seconds = round(time.monotonic() - started, 3)
                last_record.input["poll_attempts"] = attempts
                raise StepExecutionError(last_record) from step_error

            if step_error is None:
                last_record.action = "api_poll"
                last_record.started_at = started_at
                last_record.duration_seconds = round(time.monotonic() - started, 3)
                last_record.input["poll_attempts"] = attempts
                return last_record, saved

            status_failed = any(
                assertion.kind == "status_code" and not assertion.passed
                for assertion in last_record.assertions
            )
            if status_failed:
                last_record.action = "api_poll"
                last_record.started_at = started_at
                last_record.duration_seconds = round(time.monotonic() - started, 3)
                last_record.input["poll_attempts"] = attempts
                raise StepExecutionError(last_record) from step_error

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                assert last_record is not None
                last_record.action = "api_poll"
                last_record.started_at = started_at
                last_record.duration_seconds = round(time.monotonic() - started, 3)
                last_record.input["poll_attempts"] = attempts
                last_record.error = (
                    f"AssertionError: API 轮询超时（{timeout} 秒，尝试 {attempts} 次）"
                )
                raise StepExecutionError(last_record)
            time.sleep(min(step.poll_interval_seconds, remaining))

    def _execute_api_clinic_advance_step(
        self,
        step: StepSpec,
        index: int,
        assets: ResolvedAssets,
        variables: Dict[str, object],
    ) -> tuple[StepRecord, Dict[str, object]]:
        started_at = local_timestamp()
        started = time.monotonic()
        timeout = step.timeout_seconds or self.config.execution.timeout_seconds
        deadline = started + timeout
        polls = 0
        advances = 0
        answered_cards: set[tuple[object, str, str]] = set()
        output = ""
        assertions: List[AssertionRecord] = []
        inputs: Dict[str, object] = {
            "target_input_kind": step.target_input_kind,
            "max_card_advances": step.max_card_advances,
        }

        try:
            runtime_path = self._expand_api_text(step.path or "", assets, variables)
            if urlsplit(runtime_path).path != "/api/v1/chat/clinic/runtime-state":
                raise AssertionError(
                    "api_clinic_advance.path 必须指向 /api/v1/chat/clinic/runtime-state"
                )
            headers = {
                "User-Agent": "PMAGENT automation clinic flow",
                "Accept": "application/json, text/event-stream, */*",
                **step.headers,
            }
            for name, value in self._database_headers().items():
                headers.setdefault(name, value)

            while True:
                polls += 1
                request_timeout = max(1, min(30, int(deadline - time.monotonic())))
                runtime_url = self._api_url(runtime_path)
                runtime_url, _, _ = self._prepare_database_request(
                    path=runtime_path,
                    url=runtime_url,
                    body=None,
                    form_fields={},
                    timeout_seconds=request_timeout,
                )
                status_code, content_type, raw_body = self._send_api_request(
                    method="GET",
                    url=runtime_url,
                    headers=headers,
                    json_body=None,
                    timeout_seconds=request_timeout,
                )
                parsed_body = self._parse_api_body(raw_body)
                output = self._format_api_output(
                    status_code=status_code,
                    url=runtime_url,
                    content_type=content_type,
                    body=parsed_body,
                )
                if status_code != 200:
                    raise AssertionError(
                        f"读取诊室 runtime-state 返回 HTTP {status_code}"
                    )
                if not isinstance(parsed_body, dict):
                    raise AssertionError("诊室 runtime-state 未返回 JSON 对象")

                task_status = str(parsed_body.get("active_task_status") or "")
                if task_status in {"failed", "timed_out", "cancelled"}:
                    raise AssertionError(f"诊室异步任务终止：{task_status}")

                pending_input = parsed_body.get("pending_input")
                pending_kind = (
                    str(pending_input.get("input_kind") or "")
                    if isinstance(pending_input, dict)
                    else ""
                )
                target_reached = pending_kind == step.target_input_kind
                if step.target_input_kind == "diagnostic_input":
                    target_reached = (
                        parsed_body.get("consultation_step") == "diagnostic_graph"
                        and isinstance(pending_input, dict)
                        and task_status == "succeeded"
                    )
                if step.target_input_kind == "finished":
                    target_reached = (
                        parsed_body.get("consultation_step") == "finished"
                        and parsed_body.get("has_report") is True
                    )
                if step.target_input_kind == "parent_report_ready":
                    target_reached = (
                        parsed_body.get("consultation_step") == "finished"
                        and parsed_body.get("has_report") is True
                        and parsed_body.get("professional_report_status") == "ready"
                        and parsed_body.get("parent_report_status") == "ready"
                        and parsed_body.get("active_task_id") is None
                    )

                if target_reached:
                    expected_statuses = step.expected_statuses or (
                        [step.expected_status]
                        if step.expected_status is not None
                        else [200]
                    )
                    assertions = [
                        AssertionRecord(
                            passed=status_code in expected_statuses,
                            kind="status_code",
                            expected=[str(value) for value in expected_statuses],
                            missing=(
                                [] if status_code in expected_statuses else [str(status_code)]
                            ),
                        )
                    ]
                    assertions.extend(
                        self._keyword_assertions(
                            output,
                            self._expand_api_strings(step.any_keywords, assets, variables),
                            self._expand_api_strings(step.all_keywords, assets, variables),
                            self._expand_api_strings(step.none_keywords, assets, variables),
                            [
                                self._expand_api_strings(group, assets, variables)
                                for group in step.keyword_groups
                            ],
                        )
                    )
                    failures = [item for item in assertions if not item.passed]
                    if failures:
                        details = "; ".join(
                            self._assertion_failure_detail(item) for item in failures
                        )
                        raise AssertionError(f"API 断言失败：{details}")
                    saved = self._saved_api_fields(parsed_body, step.save_fields)
                    inputs.update(
                        {
                            "poll_attempts": polls,
                            "card_advances": advances,
                            "saved_fields": saved,
                        }
                    )
                    return StepRecord(
                        index=index,
                        name=step.name,
                        action=step.action,
                        started_at=started_at,
                        duration_seconds=round(time.monotonic() - started, 3),
                        status="passed",
                        input=inputs,
                        output=output,
                        assertions=assertions,
                    ), saved

                if (
                    parsed_body.get("consultation_step") == "finished"
                    and step.target_input_kind
                    not in {"finished", "parent_report_ready"}
                ):
                    raise AssertionError(
                        "诊室已结束，但未到达目标题卡 "
                        f"{step.target_input_kind}"
                    )

                if isinstance(pending_input, dict):
                    submission_target = str(
                        pending_input.get("submission_target") or "agent_message"
                    )
                    if submission_target != "agent_message":
                        raise AssertionError(
                            "诊室中间题卡需要前端本地动作，不能通过 structured-submit "
                            f"自动回答：{submission_target}"
                        )
                    if advances >= step.max_card_advances:
                        raise AssertionError(
                            f"诊室推进超过 {step.max_card_advances} 张中间题卡，"
                            f"仍未到达 {step.target_input_kind}"
                        )
                    question_id = str(pending_input.get("question_id") or "")
                    pending_kind = str(pending_input.get("input_kind") or "")
                    card_identity = (
                        parsed_body.get("conversation_version"),
                        question_id,
                        pending_kind,
                    )
                    if card_identity in answered_cards:
                        raise AssertionError(
                            "诊室题卡提交后状态未推进："
                            f"{question_id}/{pending_kind}"
                        )
                    answered_cards.add(card_identity)
                    submission = self._clinic_default_card_submission(
                        pending_input,
                        session_id=str(parsed_body.get("session_id") or ""),
                        target_input_kind=step.target_input_kind or "",
                    )
                    submit_path = "/api/v1/chat/clinic/structured-submit"
                    submit_url = self._api_url(submit_path)
                    submit_url, submission, _ = self._prepare_database_request(
                        path=submit_path,
                        url=submit_url,
                        body=submission,
                        form_fields={},
                        timeout_seconds=request_timeout,
                    )
                    submit_headers = {**headers, "Content-Type": "application/json"}
                    submit_status, _, submit_body = self._send_api_request(
                        method="POST",
                        url=submit_url,
                        headers=submit_headers,
                        json_body=submission,
                        timeout_seconds=request_timeout,
                    )
                    if submit_status != 200 or "event: error" in submit_body:
                        raise AssertionError(
                            "自动回答诊室中间题卡失败："
                            f"HTTP {submit_status}，{submit_body[:500]}"
                        )
                    advances += 1
                    continue

                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise AssertionError(
                        f"诊室推进超时（{timeout} 秒），未到达 {step.target_input_kind}"
                    )
                time.sleep(min(step.poll_interval_seconds, remaining))
        except Exception as exc:
            inputs.update({"poll_attempts": polls, "card_advances": advances})
            record = StepRecord(
                index=index,
                name=step.name,
                action=step.action,
                started_at=started_at,
                duration_seconds=round(time.monotonic() - started, 3),
                status="failed",
                input=inputs,
                output=output,
                assertions=assertions,
                error=f"{type(exc).__name__}: {exc}",
            )
            raise StepExecutionError(record) from exc

    @staticmethod
    def _clinic_default_card_submission(
        pending_input: Dict[str, Any],
        *,
        session_id: str,
        target_input_kind: str,
    ) -> Dict[str, object]:
        question_id = str(pending_input.get("question_id") or "").strip()
        input_kind = str(pending_input.get("input_kind") or "").strip()
        if not session_id or not question_id or not input_kind:
            raise AssertionError(
                "诊室 runtime-state/pending_input 缺少 session_id、question_id 或 input_kind"
            )

        submission: Dict[str, object] = {
            "session_id": session_id,
            "question_id": question_id,
        }
        options = [
            option
            for option in pending_input.get("options", [])
            if isinstance(option, dict) and option.get("value")
        ]
        if input_kind == "single_choice":
            option = TestRunner._clinic_option_for_target(options, target_input_kind)
            submission["single_choice_answer"] = str(option["value"])
        elif input_kind == "multi_choice":
            option = TestRunner._clinic_none_option(options) or (
                options[0] if options else None
            )
            if option is None:
                raise AssertionError("诊室多选题卡没有可提交选项")
            submission["multi_choice_answers"] = [str(option["value"])]
        elif input_kind == "free_text":
            submission["free_text_answer"] = "自动化测试：暂无其他不适，请继续。"
        elif input_kind == "fundus_upload":
            submission["fundus_upload_submission"] = {
                "unknown_eye_asset_ids": [],
                "note": "自动化流程推进：暂无眼底材料。",
            }
        elif input_kind == "refraction_auto_upload":
            submission["refraction_auto_upload_submission"] = {
                "asset_ids": [],
                "cycloplegia": "不确定",
                "note": "自动化流程推进：暂无电脑验光材料。",
            }
        elif input_kind == "refraction_subjective_form":
            submission["refraction_subjective_form_submission"] = {}
        else:
            raise AssertionError(f"不支持自动回答的诊室题卡类型：{input_kind}")
        return submission

    @staticmethod
    def _clinic_option_for_target(
        options: List[Dict[str, Any]], target_input_kind: str
    ) -> Dict[str, Any]:
        if not options:
            raise AssertionError("诊室单选题卡没有可提交选项")
        target_terms = {
            "refraction_auto_upload": ("看远", "近视", "屈光", "far", "refraction"),
            "fundus_upload": ("变形", "飞蚊", "闪光", "视野", "眼底", "后节", "fundus"),
        }.get(target_input_kind, ())
        for option in options:
            candidate = f"{option.get('value', '')} {option.get('label', '')}".lower()
            if any(term.lower() in candidate for term in target_terms):
                return option
        return TestRunner._clinic_none_option(options) or options[0]

    @staticmethod
    def _clinic_none_option(options: List[Dict[str, Any]]) -> Dict[str, Any] | None:
        for option in options:
            candidate = f"{option.get('value', '')} {option.get('label', '')}".lower()
            if any(term in candidate for term in ("none", "以上均无", "没有", "无明显")):
                return option
        return None

    def _execute_api_step(
        self,
        step: StepSpec,
        index: int,
        assets: ResolvedAssets,
        variables: Dict[str, object],
    ) -> tuple[StepRecord, Dict[str, object]]:
        started_at = local_timestamp()
        started = time.monotonic()
        assertions: List[AssertionRecord] = []
        inputs: Dict[str, object] = {}
        output = ""
        timeout = step.timeout_seconds or self.config.execution.timeout_seconds
        try:
            method = step.method or (
                "POST"
                if step.json_body is not None or step.multipart_file is not None
                else "GET"
            )
            path = self._expand_api_text(step.path or "", assets, variables)
            url = self._api_url(path)
            body = self._expand_api_value(step.json_body, assets, variables)
            form_fields = self._expand_api_value(step.form_fields, assets, variables)
            headers = {
                "User-Agent": "PMAGENT automation API case",
                "Accept": "application/json, text/event-stream, */*",
                **step.headers,
            }
            for name, value in self._database_headers().items():
                headers.setdefault(name, value)
            url, body, form_fields = self._prepare_database_request(
                path=path,
                url=url,
                body=body,
                form_fields=form_fields,
                timeout_seconds=timeout,
            )
            body_bytes = None
            multipart_input = None
            if body is not None:
                headers.setdefault("Content-Type", "application/json")
            elif step.multipart_file is not None:
                body_bytes, content_type, multipart_input = self._encode_multipart_request(
                    form_fields=form_fields,
                    file_spec=step.multipart_file,
                    assets=assets,
                )
                headers.setdefault("Content-Type", content_type)
            inputs = {
                "method": method,
                "url": url,
                "headers": headers,
                "json_body": body,
            }
            if multipart_input is not None:
                inputs["multipart"] = multipart_input
            status_code, content_type, raw_body = self._send_api_request(
                method=method,
                url=url,
                headers=headers,
                json_body=body,
                timeout_seconds=timeout,
                body_bytes=body_bytes,
            )
            parsed_body = self._parse_api_body(raw_body)
            output = self._format_api_output(
                status_code=status_code,
                url=url,
                content_type=content_type,
                body=parsed_body,
            )
            expected_statuses = (
                step.expected_statuses
                or ([step.expected_status] if step.expected_status is not None else [])
            )
            if expected_statuses:
                passed = status_code in expected_statuses
                assertions.append(
                    AssertionRecord(
                        passed=passed,
                        kind="status_code",
                        expected=[str(status) for status in expected_statuses],
                        missing=[] if passed else [str(status_code)],
                    )
                )
            if (
                step.any_keywords
                or step.all_keywords
                or step.none_keywords
                or step.keyword_groups
            ):
                any_keywords = self._expand_api_strings(
                    step.any_keywords, assets, variables
                )
                all_keywords = self._expand_api_strings(
                    step.all_keywords, assets, variables
                )
                none_keywords = self._expand_api_strings(
                    step.none_keywords, assets, variables
                )
                keyword_groups = [
                    self._expand_api_strings(group, assets, variables)
                    for group in step.keyword_groups
                ]
                assertions.extend(
                    self._keyword_assertions(
                        output,
                        any_keywords,
                        all_keywords,
                        none_keywords,
                        keyword_groups,
                    )
                )
            failures = [record for record in assertions if not record.passed]
            if failures:
                details = "; ".join(
                    self._assertion_failure_detail(record)
                    for record in failures
                )
                raise AssertionError(f"API 断言失败：{details}")
            saved = self._saved_api_fields(parsed_body, step.save_fields)
            if saved:
                inputs["saved_fields"] = saved
            return StepRecord(
                index=index,
                name=step.name,
                action=step.action,
                started_at=started_at,
                duration_seconds=round(time.monotonic() - started, 3),
                status="passed",
                input=inputs,
                output=output,
                assertions=assertions,
            ), saved
        except Exception as exc:
            record = StepRecord(
                index=index,
                name=step.name,
                action=step.action,
                started_at=started_at,
                duration_seconds=round(time.monotonic() - started, 3),
                status="failed",
                input=inputs,
                output=output,
                assertions=assertions,
                error=f"{type(exc).__name__}: {exc}",
            )
            raise StepExecutionError(record) from exc

    def _database_headers(self) -> Dict[str, str]:
        if not self.config.database_testing.enabled:
            return {}
        return {
            "X-PMagent-Dev-Profile": self.config.database_testing.development_profile
        }

    def _initial_api_variables(self, case: CaseSpec) -> Dict[str, object]:
        if not case.requires_database or not self.config.database_testing.enabled:
            return {}
        serialized_case = case.model_dump_json()
        if "{{database_patient_" not in serialized_case:
            return {}
        patient = self.config.database_testing.patient
        if patient is None:
            return {}
        return {
            "database_patient_id": self._get_database_patient_id(
                min(30, self.config.execution.timeout_seconds)
            ),
            "database_patient_name": patient.display_name,
        }

    def _prepare_database_request(
        self,
        *,
        path: str,
        url: str,
        body: object,
        form_fields: object,
        timeout_seconds: int,
    ) -> tuple[str, object, object]:
        """Add the same patient scope the database-backed frontend sends."""

        if not self.config.database_testing.enabled:
            return url, body, form_fields

        route = urlsplit(path).path
        if route == "/api/v1/assets" and isinstance(form_fields, dict) and form_fields:
            form_fields = dict(form_fields)
            if "patient_id" not in form_fields:
                form_fields["patient_id"] = self._get_database_patient_id(timeout_seconds)
            return url, body, form_fields

        if self._request_uses_body_scope(route):
            if not isinstance(body, dict):
                raise AssertionError(
                    f"数据库模式的 {route} 请求必须使用 JSON 对象以注入患者范围"
                )
            body = dict(body)
            if "patient_id" not in body:
                body["patient_id"] = self._get_database_patient_id(timeout_seconds)
            if route == "/api/v1/chat" and "idempotency_key" not in body:
                body["idempotency_key"] = f"automation-{uuid4().hex}"
            return url, body, form_fields

        if self._request_uses_query_scope(route):
            if not self._has_query_parameter(url, "patient_id"):
                url = self._append_query_parameter(
                    url,
                    "patient_id",
                    self._get_database_patient_id(timeout_seconds),
                )
        return url, body, form_fields

    @staticmethod
    def _request_uses_body_scope(route: str) -> bool:
        return route in {
            "/api/v1/chat",
            "/api/v1/sessions",
            "/api/v1/chat/clinic/stream",
            "/api/v1/chat/clinic/structured-submit",
        }

    @staticmethod
    def _request_uses_query_scope(route: str) -> bool:
        return (
            route.startswith("/api/v1/chat/conversations")
            or route.startswith("/api/v1/chat/history/")
            or route.startswith("/api/v1/chat/clinic/")
            or route.startswith("/api/v1/assets/")
            or route == "/api/v1/dev/citations/resolve"
            or (
                route.startswith("/api/v1/sessions/")
                and route.endswith("/reset")
            )
        )

    def _get_database_patient_id(self, timeout_seconds: int) -> str:
        if self._database_patient_id is not None:
            return self._database_patient_id
        with self._database_patient_lock:
            if self._database_patient_id is not None:
                return self._database_patient_id
            patient_config = self.config.database_testing.patient
            if patient_config is None:
                raise AssertionError(
                    "数据库测试缺少专用 patient 配置，禁止写入首个真实患者"
                )
            headers = {
                "User-Agent": "PMAGENT automation database context",
                "Accept": "application/json",
                **self._database_headers(),
            }
            status_code, _, raw_body = self._send_api_request(
                method="GET",
                url=self._api_url("/api/v1/patients"),
                headers=headers,
                json_body=None,
                timeout_seconds=timeout_seconds,
            )
            if status_code != 200:
                raise AssertionError(
                    "自动测试无法建立患者范围：GET /api/v1/patients "
                    f"返回 HTTP {status_code}，请检查 database_testing.development_profile "
                    "和本地数据库状态"
                )
            patients = self._parse_api_body(raw_body)
            if not isinstance(patients, list):
                raise AssertionError(
                    "自动测试无法建立患者范围：/api/v1/patients 未返回患者列表"
                )

            patient_id = self._matching_database_patient_id(
                patients,
                patient_config.display_name,
            )
            if patient_id:
                self._database_patient_id = patient_id
                return self._database_patient_id

            archived_status, _, archived_raw_body = self._send_api_request(
                method="GET",
                url=self._api_url("/api/v1/patients/archived"),
                headers=headers,
                json_body=None,
                timeout_seconds=timeout_seconds,
            )
            archived_patients = self._parse_api_body(archived_raw_body)
            if archived_status != 200 or not isinstance(archived_patients, list):
                raise AssertionError(
                    "自动测试无法检查已归档专用患者：GET /api/v1/patients/archived "
                    f"返回 HTTP {archived_status}"
                )
            archived_patient_id = self._matching_database_patient_id(
                archived_patients,
                patient_config.display_name,
            )
            if archived_patient_id:
                restore_status, _, _ = self._send_api_request(
                    method="POST",
                    url=self._api_url(
                        f"/api/v1/patients/{archived_patient_id}/restore"
                    ),
                    headers=headers,
                    json_body=None,
                    timeout_seconds=timeout_seconds,
                )
                if restore_status != 200:
                    raise AssertionError(
                        "自动测试无法恢复上次遗留的已归档专用患者："
                        f"POST /api/v1/patients/{archived_patient_id}/restore "
                        f"返回 HTTP {restore_status}"
                    )
                self._database_patient_id = archived_patient_id
                return self._database_patient_id

            if not patient_config.create_if_missing:
                raise AssertionError(
                    "自动测试专用患者不存在："
                    f"{patient_config.display_name}；请先创建或开启 create_if_missing"
                )

            create_body = patient_config.model_dump(
                mode="json", exclude={"create_if_missing"}, exclude_none=True
            )
            create_status, _, create_raw_body = self._send_api_request(
                method="POST",
                url=self._api_url("/api/v1/patients"),
                headers={**headers, "Content-Type": "application/json"},
                json_body=create_body,
                timeout_seconds=timeout_seconds,
            )
            if create_status != 201:
                raise AssertionError(
                    "自动测试无法创建专用患者：POST /api/v1/patients "
                    f"返回 HTTP {create_status}"
                )
            created_patient = self._parse_api_body(create_raw_body)
            if not isinstance(created_patient, dict):
                raise AssertionError("自动测试专用患者创建响应不是 JSON 对象")
            patient_id = created_patient.get("id") or created_patient.get("patient_id")
            if not patient_id:
                raise AssertionError("自动测试专用患者创建响应缺少 id")
            self._database_patient_id = str(patient_id)
            return self._database_patient_id

    @staticmethod
    def _matching_database_patient_id(
        patients: List[object], display_name: str
    ) -> str | None:
        for patient in patients:
            if not isinstance(patient, dict):
                continue
            if patient.get("display_name") != display_name:
                continue
            if patient.get("is_owner") is False:
                continue
            patient_id = patient.get("id") or patient.get("patient_id")
            if patient_id:
                return str(patient_id)
        return None

    @staticmethod
    def _has_query_parameter(url: str, name: str) -> bool:
        return any(key == name for key, _ in parse_qsl(urlsplit(url).query))

    @staticmethod
    def _append_query_parameter(url: str, name: str, value: str) -> str:
        parts = urlsplit(url)
        query = parse_qsl(parts.query, keep_blank_values=True)
        query.append((name, value))
        return urlunsplit(
            (parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment)
        )

    @staticmethod
    def _assertion_failure_detail(record: AssertionRecord) -> str:
        if "status_code" in record.kind:
            actual = record.missing[0] if record.missing else "unknown"
            return f"{record.kind}: expected={record.expected}, actual={actual}"
        return (
            f"{record.kind}: missing={record.missing}, "
            f"forbidden={record.found_forbidden}"
        )

    def _encode_multipart_request(
        self,
        *,
        form_fields: object,
        file_spec,
        assets: ResolvedAssets,
    ) -> tuple[bytes, str, Dict[str, object]]:
        if not isinstance(form_fields, dict):
            raise AssertionError("multipart form_fields 必须展开为对象")
        paths = assets.images.get(file_spec.asset, [])
        if file_spec.asset_index >= len(paths):
            raise AssertionError(
                f"multipart 文件资源不可用：{file_spec.asset}[{file_spec.asset_index}]"
            )
        file_path = paths[file_spec.asset_index]
        filename = file_spec.filename or file_path.name
        boundary = f"----PMAGENTAutomation{uuid4().hex}"
        chunks: List[bytes] = []

        def append_text(value: str) -> None:
            chunks.append(value.encode("utf-8"))

        for field_name, value in form_fields.items():
            append_text(f"--{boundary}\r\n")
            append_text(
                f'Content-Disposition: form-data; name="{field_name}"\r\n\r\n'
            )
            append_text(str(value))
            append_text("\r\n")

        append_text(f"--{boundary}\r\n")
        append_text(
            "Content-Disposition: form-data; "
            f'name="{file_spec.field}"; filename="{filename}"\r\n'
        )
        append_text(f"Content-Type: {file_spec.media_type}\r\n\r\n")
        chunks.append(file_path.read_bytes())
        append_text("\r\n")
        append_text(f"--{boundary}--\r\n")
        return (
            b"".join(chunks),
            f"multipart/form-data; boundary={boundary}",
            {
                "fields": form_fields,
                "file": {
                    "field": file_spec.field,
                    "asset": file_spec.asset,
                    "asset_index": file_spec.asset_index,
                    "filename": filename,
                    "media_type": file_spec.media_type,
                },
            },
        )

    def _execute_single_load_request(
        self,
        *,
        request_index: int,
        method: str,
        url: str,
        headers: Dict[str, str],
        body: object,
        request_steps: List[Dict[str, Any]],
        request_cleanup_steps: List[Dict[str, Any]],
        request_variants: List[Dict[str, Any]],
        assets: ResolvedAssets,
        variables: Dict[str, object],
        timeout_seconds: int,
        expected_statuses: List[int],
        any_keywords: List[str],
        all_keywords: List[str],
        none_keywords: List[str],
        keyword_groups: List[List[str]],
        save_fields: Dict[str, str],
        phase: str,
        start_barrier: threading.Barrier | None,
        prepared_variant: Dict[str, Any] | None = None,
    ) -> Dict[str, object]:
        started = time.monotonic()
        result: Dict[str, object] = {
            "phase": phase,
            "request_index": request_index,
            "passed": False,
            "duration_seconds": 0.0,
            "status_code": None,
            "error": None,
            "missing": [],
            "found_forbidden": [],
            "saved_fields": {},
            "body_excerpt": "",
            "variant": None,
            "stream_event_seconds": {},
            "request_cleanup": [],
        }
        measured_duration_seconds: float | None = None
        try:
            if start_barrier is not None:
                start_barrier.wait(timeout=timeout_seconds)
            started = time.monotonic()
            result["request_started_at"] = started
            if request_variants:
                if prepared_variant is not None:
                    result["variant"] = str(prepared_variant["name"])
                    variant_result = self._execute_prepared_load_request_variant(
                        prepared_variant
                    )
                else:
                    variant = request_variants[(request_index - 1) % len(request_variants)]
                    result["variant"] = self._load_variant_name(
                        variant,
                        (request_index - 1) % len(request_variants) + 1,
                    )
                    variant_result = self._execute_load_request_variant(
                        variant=variant,
                        parent_headers=headers,
                        assets=assets,
                        variables=variables,
                        timeout_seconds=timeout_seconds,
                    )
                assertions = variant_result["assertions"]
                saved_fields = variant_result["saved_fields"]
                status_code = variant_result["status_code"]
                content_type = variant_result["content_type"]
                raw_body = variant_result["raw_body"]
                stream_event_seconds = variant_result.get("stream_event_seconds", {})
                request_cleanup = variant_result.get("request_cleanup", [])
                measured_duration_seconds = variant_result.get(
                    "request_duration_seconds"
                )
            elif request_steps:
                sequence_result = self._execute_load_request_sequence(
                    request_steps=request_steps,
                    parent_headers=headers,
                    assets=assets,
                    variables=variables,
                    timeout_seconds=timeout_seconds,
                    request_cleanup_steps=request_cleanup_steps,
                )
                assertions = sequence_result["assertions"]
                saved_fields = sequence_result["saved_fields"]
                status_code = sequence_result["status_code"]
                content_type = sequence_result["content_type"]
                raw_body = sequence_result["raw_body"]
                stream_event_seconds = {}
                request_cleanup = sequence_result["request_cleanup"]
                measured_duration_seconds = sequence_result[
                    "request_duration_seconds"
                ]
            else:
                status_code, content_type, raw_body = self._send_api_request(
                    method=method,
                    url=url,
                    headers=headers,
                    json_body=body,
                    timeout_seconds=timeout_seconds,
                )
                parsed_body = self._parse_api_body(raw_body)
                formatted = self._format_api_output(
                    status_code=status_code,
                    url=url,
                    content_type=content_type,
                    body=parsed_body,
                )
                assertions = []
                status_passed = status_code in expected_statuses
                assertions.append(
                    AssertionRecord(
                        passed=status_passed,
                        kind="status_code",
                        expected=[str(status) for status in expected_statuses],
                        missing=[] if status_passed else [str(status_code)],
                    )
                )
                if any_keywords or all_keywords or none_keywords or keyword_groups:
                    assertions.extend(
                        self._keyword_assertions(
                            formatted,
                            any_keywords,
                            all_keywords,
                            none_keywords,
                            keyword_groups,
                        )
                    )
                saved_fields = {}
                stream_event_seconds = {}
                request_cleanup = []
                if save_fields:
                    try:
                        saved_fields = self._saved_api_fields(parsed_body, save_fields)
                    except AssertionError as exc:
                        assertions.append(
                            AssertionRecord(
                                passed=False,
                                kind="save_fields",
                                expected=list(save_fields.values()),
                                missing=[str(exc)],
                            )
                        )
            missing = [
                item for assertion in assertions for item in assertion.missing
                if not assertion.passed
            ]
            forbidden = [
                item
                for assertion in assertions
                for item in assertion.found_forbidden
                if not assertion.passed
            ]
            result.update(
                {
                    "passed": all(assertion.passed for assertion in assertions),
                    "status_code": status_code,
                    "content_type": content_type,
                    "missing": missing,
                    "found_forbidden": forbidden,
                    "saved_fields": saved_fields,
                    "body_excerpt": raw_body[:500],
                    "stream_event_seconds": stream_event_seconds,
                    "request_cleanup": request_cleanup,
                }
            )
        except Exception as exc:
            result["error"] = f"{type(exc).__name__}: {exc}"
        finally:
            result["duration_seconds"] = (
                measured_duration_seconds
                if measured_duration_seconds is not None
                else round(time.monotonic() - started, 3)
            )
        return result

    def _load_variant_name(self, variant: Dict[str, Any], index: int) -> str:
        return str(variant.get("name") or variant.get("module") or f"variant_{index}")

    def _prepare_load_variants(
        self,
        *,
        request_variants: List[Dict[str, Any]],
        total_requests: int,
        parent_headers: Dict[str, str],
        assets: ResolvedAssets,
        variables: Dict[str, object],
        timeout_seconds: int,
    ) -> List[Dict[str, Any]]:
        if not request_variants or any(
            variant.get("request_steps") for variant in request_variants
        ):
            return []
        return [
            self._prepare_load_request_variant(
                variant=request_variants[(request_index - 1) % len(request_variants)],
                index=(request_index - 1) % len(request_variants) + 1,
                parent_headers=parent_headers,
                assets=assets,
                variables=variables,
                timeout_seconds=timeout_seconds,
            )
            for request_index in range(1, total_requests + 1)
        ]

    def _prepare_load_request_variant(
        self,
        *,
        variant: Dict[str, Any],
        index: int,
        parent_headers: Dict[str, str],
        assets: ResolvedAssets,
        variables: Dict[str, object],
        timeout_seconds: int,
    ) -> Dict[str, Any]:
        method = variant.get("method") or (
            "POST" if variant.get("json_body") is not None else "GET"
        )
        path = self._expand_api_text(str(variant.get("path", "")), assets, variables)
        body = self._expand_api_value(variant.get("json_body"), assets, variables)
        headers = {**parent_headers, **variant.get("headers", {})}
        url = self._api_url(path)
        url, body, _ = self._prepare_database_request(
            path=path,
            url=url,
            body=body,
            form_fields={},
            timeout_seconds=timeout_seconds,
        )
        if body is not None:
            headers.setdefault("Content-Type", "application/json")
        return {
            "name": self._load_variant_name(variant, index),
            "method": str(method),
            "url": url,
            "headers": headers,
            "body": body,
            "body_bytes": (
                json.dumps(body, ensure_ascii=False).encode("utf-8")
                if body is not None
                else None
            ),
            "expected_statuses": variant.get("expected_statuses")
            or [variant.get("expected_status", 200)],
            "any_keywords": self._expand_api_strings(
                variant.get("any_keywords", []), assets, variables
            ),
            "all_keywords": self._expand_api_strings(
                variant.get("all_keywords", []), assets, variables
            ),
            "none_keywords": self._expand_api_strings(
                variant.get("none_keywords", []), assets, variables
            ),
            "keyword_groups": [
                self._expand_api_strings(group, assets, variables)
                for group in variant.get("keyword_groups", [])
            ],
            "stream_events": variant.get("stream_events", []),
            "timeout_seconds": int(variant.get("timeout_seconds") or timeout_seconds),
            "save_fields": variant.get("save_fields", {}),
        }

    def _execute_load_request_variant(
        self,
        *,
        variant: Dict[str, Any],
        parent_headers: Dict[str, str],
        assets: ResolvedAssets,
        variables: Dict[str, object],
        timeout_seconds: int,
    ) -> Dict[str, object]:
        if variant.get("request_steps"):
            return self._execute_load_request_sequence(
                request_steps=variant["request_steps"],
                request_cleanup_steps=variant.get("request_cleanup_steps", []),
                parent_headers={**parent_headers, **variant.get("headers", {})},
                assets=assets,
                variables=variables,
                timeout_seconds=int(variant.get("timeout_seconds") or timeout_seconds),
            )

        prepared_variant = self._prepare_load_request_variant(
            variant=variant,
            index=1,
            parent_headers=parent_headers,
            assets=assets,
            variables=variables,
            timeout_seconds=timeout_seconds,
        )
        return self._execute_prepared_load_request_variant(prepared_variant)

    def _execute_prepared_load_request_variant(
        self, prepared_variant: Dict[str, Any]
    ) -> Dict[str, object]:
        method = str(prepared_variant["method"])
        url = str(prepared_variant["url"])
        body = prepared_variant["body"]
        body_bytes = prepared_variant["body_bytes"]
        headers = prepared_variant["headers"]
        expected_statuses = prepared_variant["expected_statuses"]
        any_keywords = prepared_variant["any_keywords"]
        all_keywords = prepared_variant["all_keywords"]
        none_keywords = prepared_variant["none_keywords"]
        keyword_groups = prepared_variant["keyword_groups"]
        stream_events = prepared_variant["stream_events"]
        request_timeout = int(prepared_variant["timeout_seconds"])
        if stream_events:
            status_code, content_type, raw_body, stream_event_seconds = (
                self._send_sse_api_request(
                    method=method,
                    url=url,
                    headers=headers,
                    json_body=body,
                    body_bytes=body_bytes,
                    timeout_seconds=request_timeout,
                    stream_events=stream_events,
                )
            )
        else:
            status_code, content_type, raw_body = self._send_api_request(
                method=method,
                url=url,
                headers=headers,
                json_body=body,
                body_bytes=body_bytes,
                timeout_seconds=request_timeout,
            )
            stream_event_seconds = {}
        parsed_body = self._parse_api_body(raw_body)
        formatted = self._format_api_output(
            status_code=status_code,
            url=url,
            content_type=content_type,
            body=parsed_body,
        )
        assertions: List[AssertionRecord] = []
        status_passed = status_code in expected_statuses
        assertions.append(
            AssertionRecord(
                passed=status_passed,
                kind="variant_status_code",
                expected=[str(status) for status in expected_statuses],
                missing=[] if status_passed else [str(status_code)],
            )
        )
        if any_keywords or all_keywords or none_keywords or keyword_groups:
            assertions.extend(
                self._keyword_assertions(
                    formatted,
                    any_keywords,
                    all_keywords,
                    none_keywords,
                    keyword_groups,
                )
            )
        for stream_event in stream_events:
            event_name = str(stream_event.get("event", ""))
            metric_name = str(stream_event.get("metric", event_name))
            event_seen = metric_name in stream_event_seconds
            assertions.append(
                AssertionRecord(
                    passed=event_seen,
                    kind=f"variant_stream_event_{metric_name}",
                    expected=[event_name],
                    missing=[] if event_seen else [event_name],
                )
            )
        saved_fields = {}
        save_fields = prepared_variant["save_fields"]
        if save_fields:
            try:
                saved_fields = self._saved_api_fields(parsed_body, save_fields)
            except AssertionError as exc:
                assertions.append(
                    AssertionRecord(
                        passed=False,
                        kind="variant_save_fields",
                        expected=list(save_fields.values()),
                        missing=[str(exc)],
                    )
                )
        return {
            "assertions": assertions,
            "saved_fields": saved_fields,
            "status_code": status_code,
            "content_type": content_type,
            "raw_body": raw_body,
            "stream_event_seconds": stream_event_seconds,
        }

    def _execute_load_request_sequence(
        self,
        *,
        request_steps: List[Dict[str, Any]],
        request_cleanup_steps: List[Dict[str, Any]],
        parent_headers: Dict[str, str],
        assets: ResolvedAssets,
        variables: Dict[str, object],
        timeout_seconds: int,
    ) -> Dict[str, object]:
        local_variables = dict(variables)
        sequence_started = time.monotonic()
        try:
            sequence_result = self._execute_load_request_sequence_main(
                request_steps=request_steps,
                parent_headers=parent_headers,
                assets=assets,
                local_variables=local_variables,
                timeout_seconds=timeout_seconds,
            )
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            sequence_result = {
                "assertions": [
                    AssertionRecord(
                        passed=False,
                        kind="sequence_execution",
                        expected=["请求序列执行完成"],
                        missing=[error],
                    )
                ],
                "saved_fields": {},
                "status_code": None,
                "content_type": "",
                "raw_body": error,
            }
        finally:
            request_duration_seconds = round(time.monotonic() - sequence_started, 3)

        cleanup_assertions, cleanup_records = self._execute_load_request_cleanup(
            request_cleanup_steps=request_cleanup_steps,
            parent_headers=parent_headers,
            assets=assets,
            local_variables=local_variables,
            timeout_seconds=timeout_seconds,
        )
        sequence_result["assertions"].extend(cleanup_assertions)
        sequence_result["request_cleanup"] = cleanup_records
        sequence_result["request_duration_seconds"] = request_duration_seconds
        return sequence_result

    def _execute_load_request_sequence_main(
        self,
        *,
        request_steps: List[Dict[str, Any]],
        parent_headers: Dict[str, str],
        assets: ResolvedAssets,
        local_variables: Dict[str, object],
        timeout_seconds: int,
    ) -> Dict[str, object]:
        assertions: List[AssertionRecord] = []
        saved_fields: Dict[str, object] = {}
        last_status_code: int | None = None
        last_content_type = ""
        last_raw_body = ""

        for step_index, request_step in enumerate(request_steps, start=1):
            if request_step.get("action") == "api_clinic_advance":
                advance_data = {
                    **request_step,
                    "name": request_step.get("name")
                    or f"推进诊室流程 {step_index}",
                    "headers": {
                        **parent_headers,
                        **request_step.get("headers", {}),
                    },
                }
                advance_step = StepSpec.model_validate(advance_data)
                try:
                    record, current_saved = self._execute_api_clinic_advance_step(
                        advance_step,
                        step_index,
                        assets,
                        local_variables,
                    )
                    current_assertions = record.assertions
                    last_status_code = 200
                    last_content_type = "application/json"
                    last_raw_body = record.output
                except StepExecutionError as exc:
                    record = exc.record
                    current_saved = {}
                    current_assertions = [
                        *record.assertions,
                        AssertionRecord(
                            passed=False,
                            kind=f"sequence_step_{step_index}_clinic_advance",
                            expected=[str(advance_step.target_input_kind)],
                            missing=[record.error or "诊室流程推进失败"],
                        )
                    ]
                    last_status_code = None
                    last_content_type = ""
                    last_raw_body = record.output
                assertions.extend(current_assertions)
                local_variables.update(current_saved)
                saved_fields.update(current_saved)
                if any(not assertion.passed for assertion in current_assertions):
                    break
                continue

            method = request_step.get("method") or (
                "POST" if request_step.get("json_body") is not None else "GET"
            )
            path = self._expand_api_text(
                str(request_step.get("path", "")),
                assets,
                local_variables,
            )
            url = self._api_url(path)
            body = self._expand_api_value(
                request_step.get("json_body"),
                assets,
                local_variables,
            )
            headers = {
                **parent_headers,
                **request_step.get("headers", {}),
            }
            url, body, _ = self._prepare_database_request(
                path=path,
                url=url,
                body=body,
                form_fields={},
                timeout_seconds=int(
                    request_step.get("timeout_seconds") or timeout_seconds
                ),
            )
            if body is not None:
                headers.setdefault("Content-Type", "application/json")
            expected_statuses = request_step.get("expected_statuses") or [
                request_step.get("expected_status", 200)
            ]
            any_keywords = self._expand_api_strings(
                request_step.get("any_keywords", []),
                assets,
                local_variables,
            )
            all_keywords = self._expand_api_strings(
                request_step.get("all_keywords", []),
                assets,
                local_variables,
            )
            none_keywords = self._expand_api_strings(
                request_step.get("none_keywords", []),
                assets,
                local_variables,
            )
            keyword_groups = [
                self._expand_api_strings(group, assets, local_variables)
                for group in request_step.get("keyword_groups", [])
            ]

            status_code, content_type, raw_body = self._send_api_request(
                method=str(method),
                url=url,
                headers=headers,
                json_body=body,
                timeout_seconds=int(request_step.get("timeout_seconds") or timeout_seconds),
            )
            parsed_body = self._parse_api_body(raw_body)
            formatted = self._format_api_output(
                status_code=status_code,
                url=url,
                content_type=content_type,
                body=parsed_body,
            )
            status_passed = status_code in expected_statuses
            assertions.append(
                AssertionRecord(
                    passed=status_passed,
                    kind=f"sequence_step_{step_index}_status_code",
                    expected=[str(status) for status in expected_statuses],
                    missing=[] if status_passed else [str(status_code)],
                )
            )
            if any_keywords or all_keywords or none_keywords or keyword_groups:
                assertions.extend(
                    self._keyword_assertions(
                        formatted,
                        any_keywords,
                        all_keywords,
                        none_keywords,
                        keyword_groups,
                    )
                )

            step_save_fields = request_step.get("save_fields", {})
            if step_save_fields:
                try:
                    current_saved = self._saved_api_fields(parsed_body, step_save_fields)
                    local_variables.update(current_saved)
                    saved_fields.update(current_saved)
                except AssertionError as exc:
                    assertions.append(
                        AssertionRecord(
                            passed=False,
                            kind=f"sequence_step_{step_index}_save_fields",
                            expected=list(step_save_fields.values()),
                            missing=[str(exc)],
                        )
                    )

            last_status_code = status_code
            last_content_type = content_type
            last_raw_body = raw_body
            if any(not assertion.passed for assertion in assertions):
                break

        return {
            "assertions": assertions,
            "saved_fields": saved_fields,
            "status_code": last_status_code,
            "content_type": last_content_type,
            "raw_body": last_raw_body,
        }

    def _execute_load_request_cleanup(
        self,
        *,
        request_cleanup_steps: List[Dict[str, Any]],
        parent_headers: Dict[str, str],
        assets: ResolvedAssets,
        local_variables: Dict[str, object],
        timeout_seconds: int,
    ) -> tuple[List[AssertionRecord], List[Dict[str, object]]]:
        assertions: List[AssertionRecord] = []
        records: List[Dict[str, object]] = []
        for step_index, cleanup_data in enumerate(request_cleanup_steps, start=1):
            name = str(cleanup_data.get("name") or f"清理请求资源 {step_index}")
            step_data = {
                **cleanup_data,
                "name": name,
                "action": "api_request",
                "headers": {
                    **parent_headers,
                    **cleanup_data.get("headers", {}),
                },
                "timeout_seconds": cleanup_data.get("timeout_seconds")
                or timeout_seconds,
            }
            try:
                cleanup_step = StepSpec.model_validate(step_data)
                unresolved = self._unresolved_step_variables(
                    cleanup_step, local_variables
                )
                if unresolved:
                    records.append(
                        {
                            "index": step_index,
                            "name": name,
                            "status": "skipped",
                            "unresolved_variables": unresolved,
                        }
                    )
                    continue
                record, saved = self._execute_api_step(
                    cleanup_step,
                    step_index,
                    assets,
                    local_variables,
                )
                local_variables.update(saved)
                records.append(
                    {
                        "index": step_index,
                        "name": name,
                        "status": "passed",
                        "duration_seconds": record.duration_seconds,
                    }
                )
                assertions.append(
                    AssertionRecord(
                        passed=True,
                        kind=f"sequence_cleanup_step_{step_index}",
                        expected=["清理成功"],
                    )
                )
            except Exception as exc:
                error = (
                    exc.record.error
                    if isinstance(exc, StepExecutionError)
                    else f"{type(exc).__name__}: {exc}"
                )
                records.append(
                    {
                        "index": step_index,
                        "name": name,
                        "status": "failed",
                        "error": error,
                    }
                )
                assertions.append(
                    AssertionRecord(
                        passed=False,
                        kind=f"sequence_cleanup_step_{step_index}",
                        expected=["清理成功"],
                        missing=[error or "清理失败"],
                    )
                )
        return assertions, records

    def _append_load_comparisons(self, step_records: List[StepRecord]) -> None:
        self._load_test_executor.append_comparisons(step_records)

    def _api_base_url(self) -> str:
        if self.config.environment.api_base_url is not None:
            return str(self.config.environment.api_base_url)
        parts = urlsplit(str(self.config.environment.base_url))
        netloc = parts.netloc
        if netloc.endswith(":6006"):
            netloc = f"{netloc[:-5]}:6008"
        return urlunsplit((parts.scheme, netloc, "/", "", ""))

    def _api_url(self, path: str) -> str:
        if urlparse(path).scheme:
            return self._quote_url(path)
        return self._quote_url(urljoin(self._api_base_url(), path))

    def _quote_url(self, url: str) -> str:
        parts = urlsplit(url)
        return urlunsplit(
            (
                parts.scheme,
                parts.netloc,
                quote(parts.path, safe="/%:@"),
                quote(parts.query, safe="=&?/%:+,;@-._~"),
                parts.fragment,
            )
        )

    def _send_api_request(
        self,
        method: str,
        url: str,
        headers: Dict[str, str],
        json_body: object,
        timeout_seconds: int,
        body_bytes: bytes | None = None,
    ) -> tuple[int, str, str]:
        data = body_bytes
        if data is None and json_body is not None:
            data = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
        request_headers = {**self._authentication.api_headers(), **headers}
        request = Request(url, data=data, headers=request_headers, method=method)
        try:
            with urlopen(request, timeout=timeout_seconds) as response:
                status_code = response.getcode()
                content_type = response.headers.get("Content-Type", "")
                raw_body = response.read().decode("utf-8", errors="replace")
        except HTTPError as exc:
            status_code = exc.code
            content_type = exc.headers.get("Content-Type", "")
            raw_body = exc.read().decode("utf-8", errors="replace")
        return status_code, content_type, raw_body

    def _send_sse_api_request(
        self,
        *,
        method: str,
        url: str,
        headers: Dict[str, str],
        json_body: object,
        timeout_seconds: int,
        stream_events: List[Dict[str, Any]],
        body_bytes: bytes | None = None,
    ) -> tuple[int, str, str, Dict[str, float]]:
        data = body_bytes
        if data is None and json_body is not None:
            data = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
        request_headers = {**self._authentication.api_headers(), **headers}
        request = Request(url, data=data, headers=request_headers, method=method)
        metrics_by_event = {
            str(item["event"]): str(item.get("metric") or item["event"])
            for item in stream_events
            if item.get("event")
        }
        started = time.monotonic()
        raw_lines: List[str] = []
        event_seconds: Dict[str, float] = {}
        try:
            with urlopen(request, timeout=timeout_seconds) as response:
                status_code = response.getcode()
                content_type = response.headers.get("Content-Type", "")
                for raw_line in response:
                    line = raw_line.decode("utf-8", errors="replace")
                    raw_lines.append(line)
                    if not line.startswith("event:"):
                        continue
                    event_name = line.removeprefix("event:").strip()
                    metric_name = metrics_by_event.get(event_name)
                    if metric_name and metric_name not in event_seconds:
                        event_seconds[metric_name] = round(time.monotonic() - started, 3)
        except HTTPError as exc:
            status_code = exc.code
            content_type = exc.headers.get("Content-Type", "")
            raw_lines.append(exc.read().decode("utf-8", errors="replace"))
        return status_code, content_type, "".join(raw_lines), event_seconds

    def _format_api_output(
        self,
        status_code: int,
        url: str,
        content_type: str,
        body: object,
    ) -> str:
        return json.dumps(
            {
                "status_code": status_code,
                "url": url,
                "content_type": content_type,
                "body": body,
            },
            ensure_ascii=False,
            indent=2,
        )

    def _parse_api_body(self, raw_body: str) -> object:
        try:
            return json.loads(raw_body)
        except json.JSONDecodeError:
            return raw_body

    def _expand_api_value(
        self,
        value,
        assets: ResolvedAssets,
        variables: Dict[str, object],
    ):
        if isinstance(value, str):
            return self._expand_api_text(value, assets, variables)
        if isinstance(value, list):
            return [
                self._expand_api_value(item, assets, variables)
                for item in value
            ]
        if isinstance(value, dict):
            return {
                key: self._expand_api_value(item, assets, variables)
                for key, item in value.items()
            }
        return value

    def _expand_api_text(
        self,
        value: str,
        assets: ResolvedAssets,
        variables: Dict[str, object],
    ) -> str:
        expanded = expand_asset_text(value, assets) or ""
        for key, paths in assets.images.items():
            for image_index, image_path in enumerate(paths):
                indexed_data_url_token = f"{{{{data_url:{key}:{image_index}}}}}"
                if indexed_data_url_token in expanded:
                    expanded = expanded.replace(
                        indexed_data_url_token,
                        self._image_data_url(image_path),
                    )
                indexed_base64_token = f"{{{{base64:{key}:{image_index}}}}}"
                if indexed_base64_token in expanded:
                    expanded = expanded.replace(
                        indexed_base64_token,
                        base64.b64encode(image_path.read_bytes()).decode("ascii"),
                    )
            token = f"{{{{data_url:{key}}}}}"
            if token in expanded and paths:
                expanded = expanded.replace(token, self._image_data_url(paths[0]))
            base64_token = f"{{{{base64:{key}}}}}"
            if base64_token in expanded and paths:
                expanded = expanded.replace(
                    base64_token,
                    base64.b64encode(paths[0].read_bytes()).decode("ascii"),
                )
        for key, item in variables.items():
            expanded = expanded.replace(f"{{{{{key}}}}}", str(item))
        unresolved = sorted(
            {
                match.group(1).strip()
                for match in re.finditer(r"\{\{([^{}]+)\}\}", expanded)
                if not match.group(1).strip().startswith(("base64:", "data_url:"))
            }
        )
        if unresolved:
            raise AssertionError(
                "运行时变量未定义：" + "、".join(unresolved)
            )
        return expanded

    def _image_data_url(self, path: Path) -> str:
        mime_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        encoded = base64.b64encode(path.read_bytes()).decode("ascii")
        return f"data:{mime_type};base64,{encoded}"

    def _saved_conversation_ids(self, saved: Dict[str, object]) -> List[str]:
        ids: List[str] = []
        for name, value in saved.items():
            if "conversation" not in name:
                continue
            values = value if isinstance(value, list) else [value]
            for item in values:
                if isinstance(item, str) and item.startswith("conv_"):
                    ids.append(item)
        return ids

    def _expand_api_strings(
        self,
        values: List[str],
        assets: ResolvedAssets,
        variables: Dict[str, object],
    ) -> List[str]:
        return [self._expand_api_text(value, assets, variables) for value in values]

    def _saved_api_fields(
        self, body: object, fields: Dict[str, str]
    ) -> Dict[str, object]:
        saved: Dict[str, object] = {}
        for name, path in fields.items():
            saved[name] = self._json_path(body, path)
        return saved

    def _json_path(self, value: object, path: str) -> object:
        if isinstance(value, str):
            for candidate in self._embedded_json_values(value):
                try:
                    return self._json_path(candidate, path)
                except AssertionError:
                    continue
            raise AssertionError(f"响应 JSON 缺少路径 {path}")
        current = value
        for part in path.split("."):
            if isinstance(current, list):
                try:
                    current = current[int(part)]
                except (ValueError, IndexError) as exc:
                    raise AssertionError(f"响应 JSON 缺少路径 {path}") from exc
            elif isinstance(current, dict) and part in current:
                current = current[part]
            else:
                raise AssertionError(f"响应 JSON 缺少路径 {path}")
        return current

    def _embedded_json_values(self, text: str):
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped.startswith("data:"):
                continue
            payload = stripped.removeprefix("data:").strip()
            if not payload or payload == "[DONE]":
                continue
            try:
                parsed = json.loads(payload)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, (dict, list)):
                yield parsed

    def _keyword_assertions(
        self,
        text: str,
        any_keywords: List[str],
        all_keywords: List[str],
        none_keywords: List[str],
        keyword_groups: List[List[str]],
    ) -> List[AssertionRecord]:
        records: List[AssertionRecord] = []
        if any_keywords:
            matched = [word for word in any_keywords if word in text]
            records.append(
                AssertionRecord(
                    passed=bool(matched),
                    kind="any_keywords",
                    expected=any_keywords,
                    missing=[] if matched else any_keywords,
                )
            )
        if all_keywords:
            missing = [word for word in all_keywords if word not in text]
            records.append(
                AssertionRecord(
                    passed=not missing,
                    kind="all_keywords",
                    expected=all_keywords,
                    missing=missing,
                )
            )
        if none_keywords:
            found = [word for word in none_keywords if word in text]
            records.append(
                AssertionRecord(
                    passed=not found,
                    kind="none_keywords",
                    expected=none_keywords,
                    found_forbidden=found,
                )
            )
        for index, group in enumerate(keyword_groups, start=1):
            matched = [word for word in group if word in text]
            records.append(
                AssertionRecord(
                    passed=bool(matched),
                    kind=f"keyword_group_{index}",
                    expected=group,
                    missing=[] if matched else group,
                )
            )
        return records

    def _message_inputs(
        self, step: StepSpec, assets: ResolvedAssets
    ) -> tuple[str | None, List[Path], Dict[str, object]]:
        text = expand_asset_text(step.text, assets)
        image_paths = expand_asset_images(step.images, assets)
        return text, image_paths, {"text": text, "images": step.images}

    def _keyword_inputs(self, step: StepSpec) -> Dict[str, object]:
        return {
            "any_keywords": step.any_keywords,
            "all_keywords": step.all_keywords,
            "none_keywords": step.none_keywords,
            "keyword_groups": step.keyword_groups,
        }

    def _step_texts(self, step: StepSpec) -> List[str]:
        return step.texts or ([step.text] if step.text else [])

    def _groundtruth_assertions(
        self,
        app: PMAgentPage,
        asset_keys: List[str],
        assets: ResolvedAssets,
    ):
        target_text = app.latest_assistant_text()
        records = assert_groundtruth(target_text, asset_keys, assets)
        if not records:
            missing = "、".join(asset_keys)
            raise AssertionError(f"未找到 groundtruth 检查项：{missing}")
        return records


class StepExecutionError(AssertionError):
    def __init__(self, record: StepRecord):
        super().__init__(record.error)
        self.record = record
