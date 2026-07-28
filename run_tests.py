#!/usr/bin/env python3
"""唯一启动入口：使用同级 PMAGENT 项目的 uv 虚拟环境执行测试。"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parent
PMAGENT_ROOT = (ROOT / ".." / "PMAGENT").resolve()
PMAGENT_ENV = PMAGENT_ROOT / ".venv"
PMAGENT_PYTHON = PMAGENT_ENV / "bin" / "python"
PLAYWRIGHT_BROWSERS = PMAGENT_ROOT / ".cache" / "playwright"


class PMAGENTEnvironmentError(RuntimeError):
    pass


def assert_pmagent_environment() -> None:
    if not PMAGENT_PYTHON.is_file():
        raise PMAGENTEnvironmentError(
            f"未找到 PMAGENT 虚拟环境：{PMAGENT_ENV}。请先在 PMAGENT 目录执行 uv sync。"
        )

    completed = subprocess.run(
        [
            str(PMAGENT_PYTHON),
            "-c",
            "import playwright, pydantic, pytest, yaml",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    if completed.returncode != 0:
        raise PMAGENTEnvironmentError(
            "PMAGENT 环境缺少自动测试依赖，请先在 PMAGENT 目录执行 uv sync。\n"
            f"{completed.stderr.strip()}"
        )


def running_in_pmagent_environment() -> bool:
    return Path(sys.prefix).resolve() == PMAGENT_ENV.resolve()


def main() -> int:
    try:
        assert_pmagent_environment()
    except PMAGENTEnvironmentError as exc:
        print(f"启动失败：{exc}", file=sys.stderr)
        return 2

    child_env = os.environ.copy()
    child_env["PLAYWRIGHT_BROWSERS_PATH"] = str(PLAYWRIGHT_BROWSERS)

    if not running_in_pmagent_environment():
        completed = subprocess.run(
            [str(PMAGENT_PYTHON), str(__file__)],
            env=child_env,
        )
        return completed.returncode

    os.environ.update(child_env)
    from framework.cli import main as run

    return run(ROOT)


if __name__ == "__main__":
    raise SystemExit(main())
