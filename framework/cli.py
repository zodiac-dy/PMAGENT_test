from __future__ import annotations

import sys
import time
from pathlib import Path

from .authentication import AuthenticationError
from .config import ConfigError, load_config
from .discovery import (
    CaseDiscoveryError,
    discover_cases,
    select_cases,
    validate_case_directories,
)
from .preflight import PreflightError, assert_target_reachable
from .reporting import write_summary
from .runner import TestRunner
from .utils import local_timestamp, unique_output_dir


def main(project_root: Path | None = None) -> int:
    root = project_root or Path(__file__).resolve().parents[1]
    try:
        config = load_config(root / "automation_test_config.yaml")
        discovered = discover_cases(root / config.cases_root)
        validate_case_directories(root / config.cases_root, config.case_directories)
        cases = select_cases(
            discovered,
            config.selection,
            config.case_directories,
        )
    except (ConfigError, CaseDiscoveryError) as exc:
        print(f"启动失败：{exc}", file=sys.stderr)
        return 2
    if not cases:
        print("启动失败：当前配置没有选中任何已启用用例", file=sys.stderr)
        return 2

    try:
        assert_target_reachable(
            str(config.environment.base_url),
            min(10, config.execution.navigation_timeout_seconds),
        )
    except PreflightError as exc:
        print(f"启动失败：{exc}", file=sys.stderr)
        return 2

    output_root = (root / config.reporting.output_root).resolve()
    runner = TestRunner(root, config, output_root)
    try:
        runner.prepare_authentication()
    except AuthenticationError as exc:
        print(f"启动失败：{exc}", file=sys.stderr)
        return 2

    output_dir = unique_output_dir(output_root)
    started_at = local_timestamp()
    started = time.monotonic()
    print(f"PMAGENT 网页黑盒测试：{len(cases)} 个用例")
    print(f"目标：{config.environment.base_url}")
    print(
        "PMAGENT 基线："
        f"{config.pmagent_baseline.branch}@{config.pmagent_baseline.commit}"
    )
    print(f"报告：{output_dir}")
    runner.output_dir = output_dir
    results = runner.run(cases)
    summary = write_summary(
        results,
        output_dir,
        started_at,
        time.monotonic() - started,
        str(config.environment.base_url),
        config.pmagent_baseline,
    )
    print(
        f"完成：通过 {summary['passed']}，失败 {summary['failed']}，"
        f"跳过 {summary['skipped']}，报告 {output_dir / 'summary.html'}"
    )
    return 1 if summary["failed"] else 0
