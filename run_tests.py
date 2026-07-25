#!/usr/bin/env python3
"""唯一启动入口：确保进入 PMAGENT_test Conda 环境后执行测试。"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parent
RUNTIME = ROOT / "runtime"
CONDA_ENV_NAME = "PMAGENT_test"
CONDA_SPEC = ROOT / "environment.yml"
STAMP = RUNTIME / ".conda-environment.sha256"


class CondaNotFoundError(RuntimeError):
    pass


def find_conda() -> str:
    candidates = [
        os.environ.get("CONDA_EXE"),
        shutil.which("conda"),
        str(Path.home() / "miniconda3" / "condabin" / "conda"),
        str(Path.home() / "anaconda3" / "condabin" / "conda"),
    ]
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return candidate
    raise CondaNotFoundError(
        "未找到 conda。请先安装 Miniconda/Anaconda，并确保 conda 命令可用。"
    )


def environment_digest() -> str:
    digest = hashlib.sha256()
    digest.update(b"browser_channel=msedge")
    for path in (CONDA_SPEC, ROOT / "requirements.txt"):
        digest.update(path.name.encode("utf-8"))
        digest.update(path.read_bytes())
    return digest.hexdigest()


def conda_run(conda: str, *command: str, env: dict | None = None) -> None:
    subprocess.run(
        [conda, "run", "--no-capture-output", "--name", CONDA_ENV_NAME, *command],
        check=True,
        env=env,
    )


def conda_environment_exists(conda: str) -> bool:
    completed = subprocess.run(
        [conda, "run", "--name", CONDA_ENV_NAME, "python", "-c", "import sys"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return completed.returncode == 0


def dependencies_available(conda: str) -> bool:
    completed = subprocess.run(
        [
            conda,
            "run",
            "--name",
            CONDA_ENV_NAME,
            "python",
            "-c",
            "import playwright, pydantic, pytest, yaml",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return completed.returncode == 0


def ensure_conda_environment(conda: str) -> None:
    RUNTIME.mkdir(exist_ok=True)
    created = False
    if not conda_environment_exists(conda):
        print(f"首次运行：正在创建 Conda 环境 {CONDA_ENV_NAME}……", flush=True)
        subprocess.run(
            [conda, "env", "create", "--yes", "--file", str(CONDA_SPEC)],
            check=True,
        )
        created = True

    digest = environment_digest()
    stamp_matches = (
        STAMP.exists() and STAMP.read_text(encoding="utf-8").strip() == digest
    )
    if not stamp_matches or not dependencies_available(conda):
        if not created:
            print("正在按 environment.yml 更新 Conda 环境……", flush=True)
            subprocess.run(
                [
                    conda,
                    "env",
                    "update",
                    "--name",
                    CONDA_ENV_NAME,
                    "--file",
                    str(CONDA_SPEC),
                    "--prune",
                ],
                check=True,
            )
        print("正在安装或更新 Conda 环境中的测试依赖……", flush=True)
        conda_run(
            conda,
            "python",
            "-m",
            "pip",
            "install",
            "-r",
            str(ROOT / "requirements.txt"),
        )
        browser_env = os.environ.copy()
        browser_env["PLAYWRIGHT_BROWSERS_PATH"] = str(RUNTIME / "browsers")
        conda_run(
            conda,
            "python",
            "-m",
            "playwright",
            "install",
            "msedge",
            env=browser_env,
        )
        STAMP.write_text(digest, encoding="utf-8")


def running_in_project_conda() -> bool:
    return (
        os.environ.get("CONDA_DEFAULT_ENV") == CONDA_ENV_NAME
        or Path(sys.prefix).name == CONDA_ENV_NAME
    )


def main() -> int:
    try:
        conda = find_conda()
        ensure_conda_environment(conda)
    except CondaNotFoundError as exc:
        print(f"启动失败：{exc}", file=sys.stderr)
        return 2
    except subprocess.CalledProcessError as exc:
        print(f"Conda 环境初始化失败（退出码 {exc.returncode}）", file=sys.stderr)
        return 2

    if not running_in_project_conda():
        child_env = os.environ.copy()
        child_env["PLAYWRIGHT_BROWSERS_PATH"] = str(RUNTIME / "browsers")
        completed = subprocess.run(
            [
                conda,
                "run",
                "--no-capture-output",
                "--name",
                CONDA_ENV_NAME,
                "python",
                str(__file__),
            ],
            env=child_env,
        )
        return completed.returncode

    os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(RUNTIME / "browsers"))
    from framework.cli import main as run

    return run(ROOT)


if __name__ == "__main__":
    raise SystemExit(main())
