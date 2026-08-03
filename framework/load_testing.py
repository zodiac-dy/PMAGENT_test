from __future__ import annotations

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List

from .assets import ResolvedAssets
from .models import AssertionRecord, StepRecord, StepSpec
from .utils import local_timestamp

MAX_FAILURE_SAMPLES = 5
MAX_FAILURE_BODY_CHARS = 300


class LoadTestExecutionError(AssertionError):
    def __init__(self, record: StepRecord):
        super().__init__(record.error)
        self.record = record


class LoadTestExecutor:
    """Runs load-test profiles while the runner supplies API and asset adapters."""

    def __init__(self, runner: Any):
        self._runner = runner

    def execute(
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
        saved: Dict[str, object] = {}
        timeout = step.timeout_seconds or self._runner.config.execution.timeout_seconds
        try:
            sequence_mode = bool(step.request_steps)
            variant_mode = bool(step.request_variants)
            method = step.method or ("POST" if step.json_body is not None else "GET")
            path = (
                self._runner._expand_api_text(step.path or "", assets, variables)
                if step.path
                else ""
            )
            url = self._runner._api_url(path) if path else ""
            body = self._runner._expand_api_value(step.json_body, assets, variables)
            headers = {
                "User-Agent": "PMAGENT automation load test",
                "Accept": "application/json, text/event-stream, */*",
                **step.headers,
            }
            for name, value in self._runner._database_headers().items():
                headers.setdefault(name, value)
            url, body, _ = self._runner._prepare_database_request(
                path=path,
                url=url,
                body=body,
                form_fields={},
                timeout_seconds=timeout,
            )
            if body is not None:
                headers.setdefault("Content-Type", "application/json")
            expected_statuses = (
                step.expected_statuses
                or ([step.expected_status] if step.expected_status is not None else [200])
            )
            any_keywords = self._runner._expand_api_strings(
                step.any_keywords, assets, variables
            )
            all_keywords = self._runner._expand_api_strings(
                step.all_keywords, assets, variables
            )
            none_keywords = self._runner._expand_api_strings(
                step.none_keywords, assets, variables
            )
            keyword_groups = [
                self._runner._expand_api_strings(group, assets, variables)
                for group in step.keyword_groups
            ]
            inputs = {
                "method": method,
                "url": url,
                "headers": headers,
                "json_body": body,
                "request_steps": step.request_steps,
                "request_cleanup_steps": step.request_cleanup_steps,
                "request_variants": step.request_variants,
                "sequence_mode": sequence_mode,
                "variant_mode": variant_mode,
                "total_requests": step.total_requests,
                "concurrency": step.concurrency,
                "warmup_requests": step.warmup_requests,
                "timeout_seconds": timeout,
                "expected_statuses": expected_statuses,
                "min_success_rate": step.min_success_rate,
                "max_p95_seconds": step.max_p95_seconds,
                "max_avg_seconds": step.max_avg_seconds,
            }

            warmup_results = [
                self._runner._execute_single_load_request(
                    request_index=warmup_index,
                    method=method,
                    url=url,
                    headers=headers,
                    body=body,
                    request_steps=step.request_steps,
                    request_cleanup_steps=step.request_cleanup_steps,
                    request_variants=step.request_variants,
                    assets=assets,
                    variables=variables,
                    timeout_seconds=timeout,
                    expected_statuses=expected_statuses,
                    any_keywords=any_keywords,
                    all_keywords=all_keywords,
                    none_keywords=none_keywords,
                    keyword_groups=keyword_groups,
                    save_fields=step.save_fields,
                    phase="warmup",
                    start_barrier=None,
                )
                for warmup_index in range(1, step.warmup_requests + 1)
            ]
            if any(not result["passed"] for result in warmup_results):
                output = self._format_output(
                    inputs,
                    warmup_results,
                    [],
                    wall_seconds=round(time.monotonic() - started, 3),
                )
                raise AssertionError("预热请求失败，停止正式并发批次")

            total_requests = step.total_requests or 0
            concurrency = step.concurrency or 1
            prepared_variants = self._runner._prepare_load_variants(
                request_variants=step.request_variants,
                total_requests=total_requests,
                parent_headers=headers,
                assets=assets,
                variables=variables,
                timeout_seconds=timeout,
            )
            if prepared_variants:
                inputs["prepared_load_requests"] = len(prepared_variants)
            load_started = time.monotonic()
            release_time = [0.0]

            def mark_burst_release() -> None:
                release_time[0] = time.monotonic()

            start_barrier = (
                threading.Barrier(total_requests + 1, action=mark_burst_release)
                if total_requests == concurrency
                else None
            )
            load_results = []
            with ThreadPoolExecutor(max_workers=concurrency) as pool:
                futures = [
                    pool.submit(
                        self._runner._execute_single_load_request,
                        request_index=request_index,
                        method=method,
                        url=url,
                        headers=headers,
                        body=body,
                        request_steps=step.request_steps,
                        request_cleanup_steps=step.request_cleanup_steps,
                        request_variants=step.request_variants,
                        assets=assets,
                        variables=variables,
                        timeout_seconds=timeout,
                        expected_statuses=expected_statuses,
                        any_keywords=any_keywords,
                        all_keywords=all_keywords,
                        none_keywords=none_keywords,
                        keyword_groups=keyword_groups,
                        save_fields=step.save_fields,
                        phase="load",
                        start_barrier=start_barrier,
                        prepared_variant=prepared_variants[request_index - 1]
                        if prepared_variants
                        else None,
                    )
                    for request_index in range(1, total_requests + 1)
                ]
                if start_barrier is not None:
                    try:
                        start_barrier.wait(timeout=timeout)
                    except threading.BrokenBarrierError as exc:
                        raise AssertionError(
                            "瞬时并发启动闸门未能同时释放所有请求"
                        ) from exc
                for future in as_completed(futures):
                    load_results.append(future.result())
            load_results.sort(key=lambda item: int(item["request_index"]))
            wall_seconds = round(
                time.monotonic() - (release_time[0] or load_started),
                3,
            )
            assertions = self._assertions(step, load_results)
            saved = self._saved_fields(load_results, step.save_fields)
            if saved:
                inputs["saved_fields"] = saved
            output = self._format_output(
                inputs,
                warmup_results,
                load_results,
                wall_seconds=wall_seconds,
            )
            failures = [record for record in assertions if not record.passed]
            if failures:
                details = "; ".join(
                    self._runner._assertion_failure_detail(record)
                    for record in failures
                )
                raise AssertionError(f"并发压测断言失败：{details}")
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
            raise LoadTestExecutionError(record) from exc

    def append_comparisons(self, step_records: List[StepRecord]) -> None:
        baseline: Dict[str, object] | None = None
        for record in step_records:
            if record.action != "api_load_test":
                continue
            try:
                summary = json.loads(record.output)
            except (TypeError, json.JSONDecodeError):
                continue

            profile = summary.get("profile", {})
            total_requests = profile.get("total_requests")
            concurrency = profile.get("concurrency")
            if total_requests == 1 and concurrency == 1:
                baseline = summary
                continue
            if total_requests != 10 or concurrency != 10 or baseline is None:
                continue

            baseline_latency = baseline["metrics"].get(
                "success_latency_seconds",
                baseline["metrics"]["latency_seconds"],
            )
            burst_latency = summary["metrics"].get(
                "success_latency_seconds",
                summary["metrics"]["latency_seconds"],
            )
            baseline_success_rate = float(baseline["metrics"]["success_rate"])
            burst_success_rate = float(summary["metrics"]["success_rate"])
            baseline_actual = float(baseline_latency["avg"])
            burst_average = float(burst_latency["avg"])
            summary["latency_comparison"] = {
                "comparison_valid": (
                    baseline_success_rate == 1.0 and burst_success_rate == 1.0
                ),
                "baseline_1_request": {
                    "actual_latency_seconds": baseline_actual,
                    "success_rate": baseline_success_rate,
                },
                "burst_10_requests": {
                    "average_latency_seconds": burst_average,
                    "fastest_latency_seconds": float(burst_latency["min"]),
                    "slowest_latency_seconds": float(burst_latency["max"]),
                    "success_rate": burst_success_rate,
                    "launch_spread_seconds": summary["metrics"].get(
                        "launch_spread_seconds", 0
                    ),
                },
                "average_delta_seconds": round(burst_average - baseline_actual, 3),
                "average_slowdown_ratio": (
                    round(burst_average / baseline_actual, 3)
                    if baseline_actual > 0
                    else None
                ),
            }
            record.output = json.dumps(summary, ensure_ascii=False, indent=2)
            baseline = None

    def _assertions(
        self, step: StepSpec, load_results: List[Dict[str, object]]
    ) -> List[AssertionRecord]:
        total = len(load_results)
        success_count = sum(bool(result["passed"]) for result in load_results)
        success_rate = success_count / total if total else 0
        successful_durations = [
            float(result["duration_seconds"])
            for result in load_results
            if result["passed"]
        ]
        records = [
            AssertionRecord(
                passed=success_rate >= step.min_success_rate,
                kind="load_success_rate",
                expected=[f">= {step.min_success_rate:.3f}"],
                missing=[]
                if success_rate >= step.min_success_rate
                else [f"{success_rate:.3f}"],
            )
        ]
        p95 = self._percentile(successful_durations, 95)
        avg = (
            sum(successful_durations) / len(successful_durations)
            if successful_durations
            else 0
        )
        if step.max_p95_seconds is not None:
            passed = bool(successful_durations) and p95 <= step.max_p95_seconds
            records.append(
                AssertionRecord(
                    passed=passed,
                    kind="success_latency_p95_seconds",
                    expected=[f"<= {step.max_p95_seconds:.3f}"],
                    missing=[] if passed else [f"{p95:.3f}" if successful_durations else "无成功请求"],
                )
            )
        if step.max_avg_seconds is not None:
            passed = bool(successful_durations) and avg <= step.max_avg_seconds
            records.append(
                AssertionRecord(
                    passed=passed,
                    kind="success_latency_avg_seconds",
                    expected=[f"<= {step.max_avg_seconds:.3f}"],
                    missing=[] if passed else [f"{avg:.3f}" if successful_durations else "无成功请求"],
                )
            )
        return records

    def _format_output(
        self,
        inputs: Dict[str, object],
        warmup_results: List[Dict[str, object]],
        load_results: List[Dict[str, object]],
        *,
        wall_seconds: float,
    ) -> str:
        durations = [float(result["duration_seconds"]) for result in load_results]
        successful_results = [result for result in load_results if result["passed"]]
        failed_results = [result for result in load_results if not result["passed"]]
        successful_durations = [
            float(result["duration_seconds"]) for result in successful_results
        ]
        failed_durations = [
            float(result["duration_seconds"]) for result in failed_results
        ]
        success_count = sum(bool(result["passed"]) for result in load_results)
        status_counts: Dict[str, int] = {}
        for result in load_results:
            status = result.get("status_code")
            key = "error" if status is None else str(status)
            status_counts[key] = status_counts.get(key, 0) + 1
        failure_samples = [
            {
                "phase": result["phase"],
                "request_index": result["request_index"],
                "variant": result.get("variant"),
                "status_code": result.get("status_code"),
                "duration_seconds": result["duration_seconds"],
                "error": result.get("error"),
                "missing": result.get("missing"),
                "found_forbidden": result.get("found_forbidden"),
                "request_cleanup": result.get("request_cleanup", []),
                "body_excerpt": str(result.get("body_excerpt") or "")[
                    :MAX_FAILURE_BODY_CHARS
                ],
            }
            for result in [*warmup_results, *failed_results]
            if not result["passed"]
        ][:MAX_FAILURE_SAMPLES]
        request_start_times = [
            float(result["request_started_at"])
            for result in load_results
            if result.get("request_started_at") is not None
        ]
        launch_spread_seconds = (
            max(request_start_times) - min(request_start_times)
            if request_start_times
            else 0
        )
        by_variant = {
            variant_name: self._group_metrics(
                [
                    result
                    for result in load_results
                    if str(result.get("variant")) == variant_name
                ],
                wall_seconds=wall_seconds,
            )
            for variant_name in sorted(
                {
                    str(result.get("variant"))
                    for result in load_results
                    if result.get("variant")
                }
            )
        }
        summary = {
            "profile": {
                "method": inputs.get("method"),
                "url": inputs.get("url"),
                "total_requests": inputs.get("total_requests"),
                "concurrency": inputs.get("concurrency"),
                "warmup_requests": inputs.get("warmup_requests"),
                "timeout_seconds": inputs.get("timeout_seconds"),
                "expected_statuses": inputs.get("expected_statuses"),
            },
            "warmup": {
                "total": len(warmup_results),
                "passed": sum(bool(result["passed"]) for result in warmup_results),
                "failed": sum(not bool(result["passed"]) for result in warmup_results),
            },
            "request_cleanup": {
                "warmup": self._cleanup_metrics(warmup_results),
                "load": self._cleanup_metrics(load_results),
            },
            "metrics": {
                "total": len(load_results),
                "passed": success_count,
                "failed": len(load_results) - success_count,
                "success_rate": round(success_count / len(load_results), 4)
                if load_results
                else 0,
                "wall_seconds": wall_seconds,
                "throughput_rps": round(len(load_results) / wall_seconds, 3)
                if wall_seconds > 0
                else 0,
                "latency_seconds": self._latency_metrics(durations),
                "success_latency_seconds": self._latency_metrics(successful_durations),
                "failure_latency_seconds": self._latency_metrics(failed_durations),
                "status_counts": status_counts,
                "latency_summary": {
                    "actual_seconds": round(sum(durations) / len(durations), 3)
                    if inputs.get("total_requests") == 1 and durations
                    else None,
                    "average_seconds": round(sum(durations) / len(durations), 3)
                    if durations
                    else 0,
                    "fastest_seconds": round(min(durations), 3) if durations else 0,
                    "slowest_seconds": round(max(durations), 3) if durations else 0,
                },
                "success_latency_summary": self._latency_summary(successful_durations),
                "failure_latency_summary": self._latency_summary(failed_durations),
                "launch_spread_seconds": round(launch_spread_seconds, 3),
            },
            "by_variant": by_variant,
            "sample_failures": failure_samples,
            "failure_sample_limit": MAX_FAILURE_SAMPLES,
            "failure_sample_omitted": max(
                0,
            sum(not result["passed"] for result in warmup_results)
            + len(failed_results)
            - len(failure_samples),
            ),
        }
        return json.dumps(summary, ensure_ascii=False, indent=2)

    @staticmethod
    def _cleanup_metrics(results: List[Dict[str, object]]) -> Dict[str, int]:
        cleanup_records = [
            record
            for result in results
            for record in result.get("request_cleanup", [])
            if isinstance(record, dict)
        ]
        return {
            "total": len(cleanup_records),
            "passed": sum(
                record.get("status") == "passed" for record in cleanup_records
            ),
            "failed": sum(
                record.get("status") == "failed" for record in cleanup_records
            ),
            "skipped": sum(
                record.get("status") == "skipped" for record in cleanup_records
            ),
        }

    def _group_metrics(
        self, results: List[Dict[str, object]], *, wall_seconds: float
    ) -> Dict[str, object]:
        durations = [float(result["duration_seconds"]) for result in results]
        successful_durations = [
            float(result["duration_seconds"]) for result in results if result["passed"]
        ]
        failed_durations = [
            float(result["duration_seconds"]) for result in results if not result["passed"]
        ]
        success_count = sum(bool(result["passed"]) for result in results)
        status_counts: Dict[str, int] = {}
        for result in results:
            status = result.get("status_code")
            key = "error" if status is None else str(status)
            status_counts[key] = status_counts.get(key, 0) + 1
        return {
            "total": len(results),
            "passed": success_count,
            "failed": len(results) - success_count,
            "success_rate": round(success_count / len(results), 4) if results else 0,
            "throughput_rps": round(len(results) / wall_seconds, 3)
            if wall_seconds > 0
            else 0,
            "latency_seconds": self._latency_metrics(durations),
            "success_latency_seconds": self._latency_metrics(successful_durations),
            "failure_latency_seconds": self._latency_metrics(failed_durations),
            "status_counts": status_counts,
            "stream_event_seconds": self._stream_event_metrics(results),
        }

    def _latency_metrics(self, durations: List[float]) -> Dict[str, float]:
        return {
            "min": round(min(durations), 3) if durations else 0,
            "avg": round(sum(durations) / len(durations), 3) if durations else 0,
            "p50": round(self._percentile(durations, 50), 3),
            "p90": round(self._percentile(durations, 90), 3),
            "p95": round(self._percentile(durations, 95), 3),
            "max": round(max(durations), 3) if durations else 0,
        }

    def _latency_summary(self, durations: List[float]) -> Dict[str, float | None]:
        return {
            "average_seconds": round(sum(durations) / len(durations), 3)
            if durations
            else None,
            "fastest_seconds": round(min(durations), 3) if durations else None,
            "slowest_seconds": round(max(durations), 3) if durations else None,
        }

    def _stream_event_metrics(
        self, results: List[Dict[str, object]]
    ) -> Dict[str, Dict[str, float]]:
        values_by_metric: Dict[str, List[float]] = {}
        for result in results:
            event_seconds = result.get("stream_event_seconds")
            if not isinstance(event_seconds, dict):
                continue
            for metric_name, seconds in event_seconds.items():
                if isinstance(seconds, (int, float)):
                    values_by_metric.setdefault(str(metric_name), []).append(
                        float(seconds)
                    )
        return {
            metric_name: {
                "avg": round(sum(values) / len(values), 3),
                "min": round(min(values), 3),
                "max": round(max(values), 3),
            }
            for metric_name, values in sorted(values_by_metric.items())
            if values
        }

    def _saved_fields(
        self, load_results: List[Dict[str, object]], fields: Dict[str, str]
    ) -> Dict[str, object]:
        if not fields:
            return {}
        saved: Dict[str, List[object]] = {name: [] for name in fields}
        for result in load_results:
            if not result["passed"]:
                continue
            values = result.get("saved_fields")
            if not isinstance(values, dict):
                continue
            for name, value in values.items():
                if name in saved:
                    saved[name].append(value)
        return saved

    def _percentile(self, values: List[float], percentile: int) -> float:
        if not values:
            return 0
        ordered = sorted(values)
        if len(ordered) == 1:
            return ordered[0]
        rank = (len(ordered) - 1) * (percentile / 100)
        lower = int(rank)
        upper = min(lower + 1, len(ordered) - 1)
        fraction = rank - lower
        return ordered[lower] + (ordered[upper] - ordered[lower]) * fraction
