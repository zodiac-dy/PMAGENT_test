from __future__ import annotations

from pathlib import Path
from typing import Dict, Iterable, List

import yaml
from pydantic import ValidationError

from .models import CaseSpec, SelectionConfig
from .utils import natural_sort_key


class CaseDiscoveryError(ValueError):
    pass


def discover_cases(cases_root: Path) -> List[CaseSpec]:
    cases: List[CaseSpec] = []
    ids = set()
    for path in sorted(cases_root.rglob("*.yaml")):
        try:
            raw = yaml.safe_load(path.read_text(encoding="utf-8"))
            case = CaseSpec.model_validate(raw).model_copy(
                update={
                    "case_directory": path.parent.relative_to(cases_root).as_posix()
                }
            )
        except (yaml.YAMLError, ValidationError) as exc:
            raise CaseDiscoveryError(f"用例文件无效 {path}：\n{exc}") from exc
        if case.case_id in ids:
            raise CaseDiscoveryError(f"发现重复 case_id：{case.case_id}")
        ids.add(case.case_id)
        cases.append(case)
    if not cases:
        raise CaseDiscoveryError(f"未在 {cases_root} 发现任何 YAML 用例")
    return sorted(cases, key=case_sort_key)


def validate_case_directories(
    cases_root: Path, directory_switches: Dict[str, bool]
) -> None:
    expected = {
        path.parent.relative_to(cases_root).as_posix()
        for path in cases_root.rglob("*.yaml")
    }
    configured = set(directory_switches)
    missing = sorted(expected - configured)
    unknown = sorted(configured - expected)
    if missing or unknown:
        details = []
        if missing:
            details.append("未配置：" + "、".join(missing))
        if unknown:
            details.append("不存在：" + "、".join(unknown))
        raise CaseDiscoveryError("case_directories 配置与 cases 目录不一致：" + "；".join(details))


def select_cases(
    cases: Iterable[CaseSpec],
    selection: SelectionConfig,
    directory_switches: Dict[str, bool],
) -> List[CaseSpec]:
    selected: List[CaseSpec] = []
    for case in cases:
        # 目录开关是第一层筛选，目录关闭时不再判断或执行其中的 case。
        if not directory_switches.get(case.case_directory, False):
            continue
        if not case.enabled:
            continue
        if selection.mode == "all":
            include = True
        else:
            include = (
                case.module in selection.modules
                or case.case_id in selection.cases
            )
        excluded = (
            case.module in selection.exclude_modules
            or case.case_id in selection.exclude_cases
        )
        if include and not excluded:
            selected.append(case)
    return sorted(selected, key=case_sort_key)


def case_sort_key(case: CaseSpec) -> tuple:
    return natural_sort_key(case.case_id)
