from __future__ import annotations

import json
import sys
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1]
TARGET = ROOT / "cases"


def scalar(value: object) -> str:
    if value is True:
        return "true"
    if value is False:
        return "false"
    if value is None:
        return "null"
    if isinstance(value, (int, float)):
        return str(value)
    return json.dumps(str(value), ensure_ascii=False)


def is_compact(value: object) -> bool:
    return not isinstance(value, (dict, list)) or value == [] or value == {}


def dump_yaml(value: object, indent: int = 0) -> list[str]:
    prefix = " " * indent
    if isinstance(value, dict):
        lines: list[str] = []
        for key, item in value.items():
            if is_compact(item):
                compact = "[]" if item == [] else "{}" if item == {} else scalar(item)
                lines.append(f"{prefix}{key}: {compact}")
            else:
                lines.append(f"{prefix}{key}:")
                lines.extend(dump_yaml(item, indent + 2))
        return lines
    if isinstance(value, list):
        lines = []
        for item in value:
            if is_compact(item):
                compact = "[]" if item == [] else "{}" if item == {} else scalar(item)
                lines.append(f"{prefix}- {compact}")
            else:
                lines.append(f"{prefix}-")
                lines.extend(dump_yaml(item, indent + 2))
        return lines
    return [f"{prefix}{scalar(value)}"]


def keyword_summary(step: dict[str, object]) -> str:
    fragments: list[str] = []
    for key, label in (
        ("all_keywords", "全部关键词"),
        ("any_keywords", "任一关键词"),
        ("none_keywords", "不得出现"),
        ("keyword_groups", "分组关键词"),
    ):
        value = step.get(key)
        if value:
            fragments.append(f"{label}={value}")
    if step.get("save_fields"):
        fragments.append(f"保存字段={step['save_fields']}")
    return "、".join(fragments) if fragments else "响应/页面可用"


def assertion_summary(steps: list[object]) -> str:
    parts: list[str] = []
    for item in steps:
        if not isinstance(item, dict):
            continue
        action = item.get("action")
        name = str(item.get("name", "")).strip()
        if action == "api_request":
            method = item.get("method") or (
                "POST" if item.get("json_body") is not None else "GET"
            )
            status = item.get("expected_statuses") or item.get("expected_status", 200)
            parts.append(
                f"{name} 断言 {method} {item.get('path', '')} 返回 HTTP {status} "
                f"且命中 {keyword_summary(item)}"
            )
        elif action == "api_poll":
            parts.append(
                f"{name} 轮询 {item.get('path', '')} 直至命中 {keyword_summary(item)}"
            )
        elif action == "api_clinic_advance":
            parts.append(
                f"{name} 自动回答中间题卡直至 {item.get('target_input_kind', '')}，"
                f"并命中 {keyword_summary(item)}"
            )
        elif action in {"expect_visible", "expect_report_matches"}:
            parts.append(f"{name} 断言页面/回复命中 {keyword_summary(item)}")
        elif action == "expect_send_disabled":
            parts.append(f"{name} 断言发送按钮禁用")
        elif action == "open_url":
            parts.append(
                f"{name} 打开 {item.get('text', '')} 后断言 {keyword_summary(item)}"
            )
        elif action == "choose_option":
            choices = item.get("texts") or item.get("text") or []
            parts.append(f"{name} 选择 {choices} 后断言流程继续推进")
        elif action == "manual_review":
            parts.append(f"{name} 保留人工复核入口")
        elif action != "send_message":
            parts.append(f"{name} 执行 {action}")
    return "；".join(parts) or "按 steps 中的可见文本、HTTP 状态和关键词断言执行。"


def yaml_header(spec: dict[str, object]) -> list[str]:
    description = str(spec.get("description", "")).strip()
    steps = spec.get("steps", [])
    assertions = assertion_summary(steps if isinstance(steps, list) else [])
    lines = [
        f"# 测什么：{description}",
        f"# 怎么断言：{assertions}",
    ]
    metadata = spec.get("metadata", {})
    if isinstance(metadata, dict):
        inputs = metadata.get("nonstandard_inputs", [])
        if isinstance(inputs, list):
            input_ids = [
                str(item["input_id"])
                for item in inputs
                if isinstance(item, dict) and item.get("input_id")
            ]
            if input_ids:
                lines.append(f"# 非规范输入：{', '.join(input_ids)}")
    return lines


def load_cases() -> list[tuple[str, dict[str, object]]]:
    cases: list[tuple[str, dict[str, object]]] = []
    seen_ids: dict[str, Path] = {}
    for path in sorted(TARGET.rglob("*.yaml")):
        spec = yaml.safe_load(path.read_text(encoding="utf-8"))
        if not isinstance(spec, dict) or not spec.get("case_id"):
            raise ValueError(f"用例文件缺少 case_id：{path.relative_to(ROOT)}")
        case_id = str(spec["case_id"])
        if case_id in seen_ids:
            raise ValueError(
                f"case_id 重复：{case_id} 同时出现在 "
                f"{seen_ids[case_id].relative_to(ROOT)} 和 {path.relative_to(ROOT)}"
            )
        seen_ids[case_id] = path
        cases.append((str(path.parent.relative_to(TARGET)), spec))
    if not cases:
        raise ValueError(f"未在 {TARGET} 下找到 YAML 用例，无法生成")
    return cases


def write_case(folder: str, spec: dict[str, object]) -> None:
    directory = TARGET / folder
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{spec['case_id']}.yaml"
    path.write_text(
        "\n".join([*yaml_header(spec), *dump_yaml(spec)]) + "\n",
        encoding="utf-8",
    )


def main() -> None:
    cases = load_cases()
    if "--normalize" not in sys.argv[1:]:
        print(
            f"validated {len(cases)} cases under {TARGET}; "
            "pass --normalize to rewrite YAML formatting"
        )
        return
    for folder, spec in cases:
        write_case(folder, spec)
    print(f"normalized {len(cases)} cases under {TARGET}")


if __name__ == "__main__":
    main()
