from __future__ import annotations

import hashlib
import csv
import json
import random
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List

from .models import (
    AppConfig,
    AssertionRecord,
    CaseSpec,
    SampleRecord,
    SampleSourceConfig,
    SampledTestsetConfig,
)


IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
PLACEHOLDER_PATTERN = re.compile(r"\{\{([^{}]+)\}\}")
FRAMEWORK_RUNTIME_VARIABLES = {
    "database_patient_id",
    "database_patient_name",
}

REFRACTION_SETTINGS: Dict[str, Dict[str, Any]] = {
    "散瞳电脑验光": {
        "image": "image.jpeg",
        "input": "report_input_dilated.json",
        "reference": "reference_result_dilated.md",
        "prompt": "这是散瞳后的电脑验光单，请解读。",
    },
    "非散瞳电脑验光": {
        "image": "image.jpeg",
        "input": "report_input_non_dilated.json",
        "reference": "reference_result_non_dilated.md",
        "prompt": "这是非散瞳的电脑验光单，请解读。",
    },
    "主觉验光": {
        "input": "report_input.json",
        "reference": "reference_result.md",
        "prompt": "这是一份主觉验光数据，请解读：\n\n```json\n{payload}\n```",
    },
}


@dataclass
class GroundTruthCheck:
    label: str
    alternatives: List[str]


@dataclass(frozen=True)
class AssetSource:
    testset_type: str
    sample: SampleSourceConfig
    testset: SampledTestsetConfig


@dataclass
class ResolvedAssets:
    images: Dict[str, List[Path]] = field(default_factory=dict)
    texts: Dict[str, str] = field(default_factory=dict)
    missing: List[str] = field(default_factory=list)
    samples: Dict[str, List[SampleRecord]] = field(default_factory=dict)
    groundtruth_checks: Dict[str, List[GroundTruthCheck]] = field(default_factory=dict)

    def sampled_assets(self) -> List[SampleRecord]:
        return [
            record
            for records in self.samples.values()
            for record in records
        ]


def resolve_case_assets(
    case: CaseSpec, config: AppConfig, project_root: Path
) -> ResolvedAssets:
    resolved = ResolvedAssets()
    sample_sources = _sample_sources(config)
    for key in _referenced_asset_keys(
        case,
        set(sample_sources),
        _saved_field_names(case),
    ):
        sample = sample_sources.get(key)
        if sample is None:
            resolved.missing.append(f"{key}（未配置）")
            continue
        _resolve_sample_asset(key, sample, case.case_id, project_root, resolved)
    return resolved


def _referenced_asset_keys(
    case: CaseSpec,
    configured_asset_keys: set[str],
    runtime_variable_names: set[str],
) -> List[str]:
    keys: List[str] = []
    for key in case.required_assets:
        _append_unique(keys, key)
    for step in case.steps:
        for key in step.images:
            _append_unique(keys, key)
        for key in step.groundtruth_assets:
            _append_unique(keys, key)
        if step.multipart_file is not None:
            _append_unique(keys, step.multipart_file.asset)
        for key in _placeholder_asset_keys(
            step.text, configured_asset_keys, runtime_variable_names
        ):
            _append_unique(keys, key)
        for key in _placeholder_asset_keys(
            step.json_body, configured_asset_keys, runtime_variable_names
        ):
            _append_unique(keys, key)
        for key in _placeholder_asset_keys(
            step.form_fields, configured_asset_keys, runtime_variable_names
        ):
            _append_unique(keys, key)
        for key in _placeholder_asset_keys(
            step.request_steps, configured_asset_keys, runtime_variable_names
        ):
            _append_unique(keys, key)
        for key in _placeholder_asset_keys(
            step.request_variants, configured_asset_keys, runtime_variable_names
        ):
            _append_unique(keys, key)
    return keys


def _saved_field_names(case: CaseSpec) -> set[str]:
    names = set(FRAMEWORK_RUNTIME_VARIABLES)
    for step in case.steps:
        names.update(step.save_fields)
        _collect_nested_save_field_names(step.request_steps, names)
        _collect_nested_save_field_names(step.request_variants, names)
    return names


def _collect_nested_save_field_names(value: Any, names: set[str]) -> None:
    if isinstance(value, list):
        for item in value:
            _collect_nested_save_field_names(item, names)
        return
    if not isinstance(value, dict):
        return
    save_fields = value.get("save_fields")
    if isinstance(save_fields, dict):
        names.update(str(name) for name in save_fields)
    for item in value.values():
        _collect_nested_save_field_names(item, names)


def _placeholder_asset_keys(
    value: Any,
    configured_asset_keys: set[str],
    runtime_variable_names: set[str],
) -> List[str]:
    keys: List[str] = []
    if value is None:
        return keys
    if isinstance(value, str):
        for match in PLACEHOLDER_PATTERN.finditer(value):
            token = match.group(1).strip()
            parts = token.split(":")
            if parts[0] in {"base64", "data_url"} and len(parts) >= 2:
                token = parts[1]
                _append_unique(keys, token)
            elif token in configured_asset_keys:
                _append_unique(keys, token)
            elif token not in runtime_variable_names:
                _append_unique(keys, token)
        return keys
    if isinstance(value, list):
        for item in value:
            for key in _placeholder_asset_keys(
                item, configured_asset_keys, runtime_variable_names
            ):
                _append_unique(keys, key)
        return keys
    if isinstance(value, dict):
        for item in value.values():
            for key in _placeholder_asset_keys(
                item, configured_asset_keys, runtime_variable_names
            ):
                _append_unique(keys, key)
        return keys
    return keys


def _append_unique(values: List[str], value: str) -> None:
    if value not in values:
        values.append(value)


def expand_asset_text(text: str | None, assets: ResolvedAssets) -> str | None:
    if text is None:
        return None
    expanded = text
    for key, value in assets.texts.items():
        expanded = expanded.replace(f"{{{{{key}}}}}", value)
        expanded = expanded.replace(f"{{{key}}}", value)
    return expanded


def expand_asset_images(image_keys: Iterable[str], assets: ResolvedAssets) -> List[Path]:
    paths: List[Path] = []
    for key in image_keys:
        paths.extend(assets.images.get(key, []))
    return paths


def assert_groundtruth(
    text: str,
    asset_keys: Iterable[str],
    assets: ResolvedAssets,
) -> List[AssertionRecord]:
    checks = [
        check
        for key in asset_keys
        for check in assets.groundtruth_checks.get(key, [])
    ]
    if not checks:
        return []

    normalized_text = _normalize_for_match(text)
    expected = [check.label for check in checks]
    missing = [
        check.label
        for check in checks
        if not any(
            alternative and _normalize_for_match(alternative) in normalized_text
            for alternative in check.alternatives
        )
    ]
    return [
        AssertionRecord(
            passed=not missing,
            kind="groundtruth",
            expected=expected,
            missing=missing,
        )
    ]


def _resolve_sample_asset(
    key: str,
    source: AssetSource,
    case_id: str,
    project_root: Path,
    resolved: ResolvedAssets,
) -> None:
    sample_root = (project_root / source.sample.path).resolve()
    if source.testset_type == "refraction":
        _resolve_refraction_sample(key, source, sample_root, case_id, resolved)
    elif source.testset_type == "fundus":
        _resolve_fundus_sample(key, source, sample_root, case_id, resolved)
    elif source.testset_type == "images":
        _resolve_image_sample(key, source, sample_root, case_id, resolved)
    else:
        resolved.missing.append(f"{key}（未知测试集类型：{source.testset_type}）")


def _resolve_refraction_sample(
    key: str,
    source: AssetSource,
    sample_root: Path,
    case_id: str,
    resolved: ResolvedAssets,
) -> None:
    settings = REFRACTION_SETTINGS.get(key)
    if settings is None:
        known = "、".join(REFRACTION_SETTINGS)
        resolved.missing.append(f"{key}（未知验光单类别，可选：{known}）")
        return
    candidates = _valid_refraction_dirs(sample_root, settings)
    chosen = _choose_available_samples(key, source, candidates, case_id, resolved)
    if chosen is None:
        return

    texts: List[str] = []
    images: List[Path] = []
    for sample_dir in chosen:
        input_path = sample_dir / settings["input"]
        reference_path = sample_dir / settings["reference"]
        payload = json.loads(input_path.read_text(encoding="utf-8"))
        reference_text = reference_path.read_text(encoding="utf-8")
        checks = _refraction_groundtruth_checks(sample_dir.name, reference_text)
        texts.append(_refraction_prompt(settings, payload))
        files = [input_path, reference_path]
        image_name = settings.get("image")
        if image_name:
            image_path = sample_dir / image_name
            images.append(image_path)
            files.append(image_path)
        _record_sample(
            resolved,
            key,
            "refraction",
            sample_dir.name,
            files,
            sample_root,
            {
                "reference_file": reference_path.name,
                "checks": f"{len(checks)} 项",
            },
            checks,
        )
    if texts:
        resolved.texts[key] = "\n\n".join(texts)
    if images:
        resolved.images[key] = images


def _resolve_fundus_sample(
    key: str,
    source: AssetSource,
    sample_root: Path,
    case_id: str,
    resolved: ResolvedAssets,
) -> None:
    groundtruths = _fundus_groundtruths(sample_root)
    _resolve_image_samples(
        key,
        source,
        sample_root,
        case_id,
        resolved,
        "fundus",
        lambda images: _fundus_sample_groundtruth(
            key, images, groundtruths, resolved
        ),
    )


def _resolve_image_sample(
    key: str,
    source: AssetSource,
    sample_root: Path,
    case_id: str,
    resolved: ResolvedAssets,
) -> None:
    _resolve_image_samples(key, source, sample_root, case_id, resolved, "images")


def _resolve_image_samples(
    key: str,
    source: AssetSource,
    sample_root: Path,
    case_id: str,
    resolved: ResolvedAssets,
    testset_type: str,
    groundtruth_builder: Callable[
        [List[Path]], tuple[Dict[str, str], List[GroundTruthCheck]] | None
    ]
    | None = None,
) -> None:
    candidates = _valid_image_samples(sample_root)
    chosen = _choose_available_samples(key, source, candidates, case_id, resolved)
    if chosen is None:
        return

    images: List[Path] = []
    for sample_images in chosen:
        groundtruth: Dict[str, str] = {}
        checks: List[GroundTruthCheck] = []
        if groundtruth_builder is not None:
            built = groundtruth_builder(sample_images)
            if built is None:
                return
            groundtruth, checks = built
        images.extend(sample_images)
        _record_sample(
            resolved,
            key,
            testset_type,
            _image_sample_id(sample_images),
            sample_images,
            sample_root,
            groundtruth,
            checks,
        )
    resolved.images[key] = images


def _fundus_sample_groundtruth(
    key: str,
    sample_images: List[Path],
    groundtruths: Dict[str, Dict[str, str]],
    resolved: ResolvedAssets,
) -> tuple[Dict[str, str], List[GroundTruthCheck]] | None:
    checks: List[GroundTruthCheck] = []
    groundtruth: Dict[str, str] = {}
    for image in sample_images:
        row = groundtruths.get(image.name)
        if row is None:
            resolved.missing.append(f"{key}（缺少 groundtruth：{image.name}）")
            return None
        grade = (row.get("myopic_maculopathy_grade") or "").strip()
        if not grade:
            resolved.missing.append(
                f"{key}（groundtruth 缺少黄斑病变分级：{image.name}）"
            )
            return None
        groundtruth[image.name] = f"myopic_maculopathy_grade={grade}"
        checks.append(
            GroundTruthCheck(
                label=f"{image.name} myopic_maculopathy_grade={grade}",
                alternatives=_fundus_grade_alternatives(grade),
            )
        )
    return groundtruth, checks


def _sample_sources(
    config: AppConfig,
) -> Dict[str, AssetSource]:
    sources: Dict[str, AssetSource] = {}
    for testset_type, testset in (
        ("refraction", config.data.testsets.refraction),
        ("fundus", config.data.testsets.fundus),
        ("images", config.data.testsets.images),
    ):
        _add_sample_sources(testset_type, testset, sources)
    return sources


def _add_sample_sources(
    testset_type: str,
    config: SampledTestsetConfig,
    sources: Dict[str, AssetSource],
) -> None:
    if not config.enabled:
        return
    for key, source in config.samples.items():
        sources[key] = AssetSource(testset_type, source, config)


def _valid_refraction_dirs(sample_root: Path, settings: Dict[str, Any]) -> List[Path]:
    if not sample_root.is_dir():
        return []
    required = [settings["input"], settings["reference"]]
    image_name = settings.get("image")
    if image_name:
        required.append(image_name)
    return [
        sample
        for sample in sorted(sample_root.iterdir())
        if sample.is_dir() and all((sample / name).is_file() for name in required)
    ]


def _valid_image_samples(sample_root: Path) -> List[List[Path]]:
    if not sample_root.is_dir():
        return []
    direct_images = _sample_images(sample_root)
    if direct_images:
        return [[image] for image in direct_images]
    samples: List[List[Path]] = []
    for sample in sorted(sample_root.iterdir()):
        if not sample.is_dir():
            continue
        images = _sample_images(sample)
        if images:
            samples.append(images)
    return samples


def _sample_images(sample_dir: Path) -> List[Path]:
    return [
        path
        for path in sorted(sample_dir.iterdir())
        if path.is_file() and path.suffix.lower() in IMAGE_EXTENSIONS
    ]


def _choose_available_samples(
    key: str,
    source: AssetSource,
    candidates: List[Any],
    case_id: str,
    resolved: ResolvedAssets,
) -> List[Any] | None:
    chosen = _choose_samples(
        key,
        source.sample.count,
        candidates,
        source.testset.random_seed,
        case_id,
    )
    if chosen is None:
        needed = source.sample.count
        resolved.missing.append(
            f"{key}（可用样本不足：需要 {needed} 个，实际 {len(candidates)} 个）"
        )
    return chosen


def _choose_samples(
    key: str,
    count: int,
    candidates: List[Any],
    random_seed: int | None,
    case_id: str,
) -> List[Any] | None:
    if len(candidates) < count:
        return None
    rng = _rng(random_seed, case_id, key)
    return rng.sample(candidates, count)


def _rng(random_seed: int | None, case_id: str, key: str) -> random.Random:
    if random_seed is None:
        return random.Random()
    digest = hashlib.sha256(f"{random_seed}:{case_id}:{key}".encode()).hexdigest()
    return random.Random(int(digest[:16], 16))


def _record_sample(
    resolved: ResolvedAssets,
    key: str,
    testset_type: str,
    sample_id: str,
    files: List[Path],
    sample_root: Path,
    groundtruth: Dict[str, str] | None = None,
    checks: List[GroundTruthCheck] | None = None,
) -> None:
    resolved.samples.setdefault(key, []).append(
        SampleRecord(
            key=key,
            testset_type=testset_type,
            sample_id=sample_id,
            files=[_display_path(path, sample_root) for path in files],
            groundtruth=groundtruth or {},
        )
    )
    if checks:
        resolved.groundtruth_checks.setdefault(key, []).extend(checks)


def _display_path(path: Path, sample_root: Path) -> str:
    try:
        return str(path.relative_to(sample_root.parent))
    except ValueError:
        return str(path)


def _image_sample_id(sample_images: List[Path]) -> str:
    if len(sample_images) == 1:
        return sample_images[0].name
    return sample_images[0].parent.name


def _refraction_groundtruth_checks(
    sample_id: str,
    reference_text: str,
) -> List[GroundTruthCheck]:
    checks: List[GroundTruthCheck] = []
    mode = re.search(r"本次验光方式[:：]\s*([^\n]+)", reference_text)
    if mode:
        value = _clean_markdown_value(mode.group(1))
        short_value = re.split(r"[（(]", value, maxsplit=1)[0]
        checks.append(
            GroundTruthCheck(
                label=f"{sample_id} 验光方式={value}",
                alternatives=_dedupe_non_empty([value, short_value]),
            )
        )

    core_fields = ("球镜", "柱镜", "轴位", "等效球镜", "矫正视力")
    for line in reference_text.splitlines():
        if not line.lstrip().startswith("|"):
            continue
        cells = [_clean_markdown_value(cell) for cell in line.strip().strip("|").split("|")]
        if len(cells) < 5 or not any(field in cells[0] for field in core_fields):
            continue
        field = cells[0]
        for eye, value, description in (
            ("右眼", cells[1], cells[2]),
            ("左眼", cells[3], cells[4]),
        ):
            if value in {"", "-"}:
                continue
            checks.append(
                GroundTruthCheck(
                    label=f"{sample_id} {field}{eye}={value}",
                    alternatives=_refraction_value_alternatives(value, description),
                )
            )
    return checks


def _clean_markdown_value(value: str) -> str:
    return (
        value.replace("`", "")
        .replace("*", "")
        .replace("<br>", " ")
        .strip()
    )


def _refraction_value_alternatives(value: str, description: str) -> List[str]:
    alternatives = [value]
    alternatives.extend(_numeric_alternatives(value))
    description = _clean_markdown_value(description)
    if description:
        alternatives.append(description)
        alternatives.append(re.split(r"[，。,；;（(]", description, maxsplit=1)[0])
    return _dedupe_non_empty(alternatives)


def _numeric_alternatives(value: str) -> List[str]:
    compact = re.sub(r"\s+", "", value).replace("Ｄ", "D")
    alternatives: List[str] = []

    degree = re.fullmatch(r"([+-]?\d+(?:\.\d+)?)(?:°|度)", compact)
    if degree:
        number = float(degree.group(1))
        formatted = f"{number:g}"
        alternatives.extend([f"{formatted}°", f"{formatted}度"])
        return alternatives

    diopter = re.fullmatch(r"([+-]?\d+(?:\.\d+)?)D?", compact, flags=re.IGNORECASE)
    if not diopter:
        return alternatives
    number = float(diopter.group(1))
    formats = {f"{number:.2f}D", f"{number:.1f}D", f"{number:g}D"}
    if number > 0:
        formats.update({f"+{number:.2f}D", f"+{number:.1f}D", f"+{number:g}D"})
    alternatives.extend(sorted(formats))

    degrees = round(abs(number) * 100)
    if degrees == 0:
        alternatives.extend(["平光", "0度", "无球镜度数", "未测到散光"])
    else:
        if number < 0:
            alternatives.append(f"近视{degrees}度")
        if number > 0:
            alternatives.append(f"远视{degrees}度")
        alternatives.append(f"散光{degrees}度")
    return alternatives


def _fundus_groundtruths(sample_root: Path) -> Dict[str, Dict[str, str]]:
    for csv_path in (
        sample_root / "groudtruths.csv",
        sample_root / "groundtruths.csv",
        sample_root.parent / "groudtruths.csv",
        sample_root.parent / "groundtruths.csv",
    ):
        if not csv_path.is_file():
            continue
        with csv_path.open(encoding="utf-8-sig", newline="") as file:
            return {
                row["image"]: row
                for row in csv.DictReader(file)
                if row.get("image")
            }
    return {}


def _fundus_grade_alternatives(grade: str) -> List[str]:
    chinese_numbers = {
        "0": "零",
        "1": "一",
        "2": "二",
        "3": "三",
        "4": "四",
        "5": "五",
    }
    alternatives = [
        f"近视性黄斑病变{grade}级",
        f"黄斑病变{grade}级",
        f"{grade}级",
        f"等级{grade}",
        f"grade {grade}",
        f"grade{grade}",
        f"mmac {grade}",
        f"mmac{grade}",
        f"M{grade}",
        f"C{grade}",
    ]
    if grade in chinese_numbers:
        alternatives.append(f"{chinese_numbers[grade]}级")
    if grade == "0":
        alternatives.extend(
            ["无明显近视性黄斑病变", "未见明显近视性黄斑病变", "无病变"]
        )
    if grade == "1":
        alternatives.extend(
            [
                "轻度豹纹状眼底",
                "轻度豹纹",
                "轻度近视性眼底改变",
                "近视性眼底改变",
            ]
        )
    return alternatives


def _refraction_prompt(settings: Dict[str, Any], payload: Dict[str, Any]) -> str:
    if settings.get("input") != "report_input.json":
        return settings["prompt"].format(
            payload=json.dumps(payload, ensure_ascii=False, indent=2)
        )

    def eye_text(label: str) -> str:
        eye = payload.get(label, {})
        if not isinstance(eye, dict):
            return f"{label}数据缺失"
        return (
            f"{label}：球镜 S {eye.get('S', '缺失')}D，"
            f"柱镜 C {eye.get('C', '缺失')}D，"
            f"轴位 A {eye.get('A', '缺失')}度，"
            f"最佳矫正视力/BCVA {eye.get('最佳矫正视力', '缺失')}"
        )

    parts = [
        "这是一份主觉验光数据，请按主觉验光解读，不要按电脑验光 OCR 处理。",
        f"患儿年龄：{payload.get('年龄', '缺失')}岁。",
        eye_text("右眼"),
        eye_text("左眼"),
        "请输出球镜、柱镜、轴位、等效球镜和最佳矫正视力，并说明近视防控建议。",
    ]
    return "\n".join(parts)


def _normalize_for_match(text: str) -> str:
    normalized = (
        text.lower()
        .replace("＋", "+")
        .replace("－", "-")
        .replace("−", "-")
        .replace("﹣", "-")
        .replace("ｄ", "d")
        .replace("Ｄ", "d")
    )
    return re.sub(r"\s+", "", normalized)


def _dedupe_non_empty(values: Iterable[str]) -> List[str]:
    result: List[str] = []
    for value in values:
        cleaned = value.strip()
        if cleaned and cleaned not in result:
            result.append(cleaned)
    return result
