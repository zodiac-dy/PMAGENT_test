import base64
from pathlib import Path
import re

import pytest
import yaml

from framework.assets import (
    assert_groundtruth,
    expand_asset_images,
    expand_asset_text,
    resolve_case_assets,
)
from framework.config import ConfigError, load_config
from framework.discovery import (
    CaseDiscoveryError,
    discover_cases,
    select_cases,
    validate_case_directories,
)
from framework.models import CaseSpec, EnvironmentConfig, SelectionConfig, StepSpec
from framework.runner import TestRunner


ROOT = Path(__file__).resolve().parents[1]


def test_real_config_is_valid():
    config = load_config(ROOT / "automation_test_config.yaml")
    assert config.environment.base_url
    assert config.environment.target in config.environment.targets
    assert (
        config.environment.name
        == config.environment.targets[config.environment.target].name
    )
    assert (ROOT / config.cases_root).is_dir()
    assert len(config.case_directories) == 11
    assert {
        directory
        for directory, enabled in config.case_directories.items()
        if enabled
    } == {"E_系统并发压力测试/E2_综合时延"}
    assert config.execution.browser.engine == "chromium"
    assert config.execution.browser.channel is None
    refraction_samples = config.data.testsets.refraction.samples
    for key in ("散瞳电脑验光", "非散瞳电脑验光"):
        assert (ROOT / refraction_samples[key].path).is_dir()
    assert (ROOT / config.data.testsets.images.samples["非眼科图片"].path).is_dir()


def test_environment_target_selects_configured_profile():
    config = EnvironmentConfig.model_validate(
        {
            "target": "remote",
            "targets": {
                "local": {
                    "name": "local",
                    "base_url": "http://local.example/",
                },
                "remote": {
                    "name": "remote",
                    "base_url": "http://remote.example/",
                    "api_base_url": "http://remote-api.example/",
                },
            },
        }
    )

    assert config.name == "remote"
    assert str(config.base_url) == "http://remote.example/"
    assert str(config.api_base_url) == "http://remote-api.example/"


def test_discovers_static_yaml_cases_with_unique_ids():
    cases = discover_cases(ROOT / "cases")
    assert len(cases) == 65
    assert len({case.case_id for case in cases}) == len(cases)
    assert {case.module for case in cases} == {
        "api_contract",
        "unified_entry",
        "ai_clinic",
        "performance",
        "frontend_component",
        "platform_ui",
    }
    assert not [
        case for case in cases if case.metadata.get("generated_from")
    ]
    assert cases[0].case_id == "API-001"
    assert cases[-1].case_id == "UE-007"
    assert cases[0].case_directory == "A_远程入口与公共API合同/A1_远程入口与公共API合同"


def test_case_id_prefix_matches_input_directory():
    expected_prefixes = {
        ROOT / "cases" / "A_远程入口与公共API合同" / "A1_远程入口与公共API合同": "API-",
        ROOT / "cases" / "B_统一入口完整能力" / "B1_统一入口路由上下文与历史": "UE-",
        ROOT / "cases" / "B_统一入口完整能力" / "B2_专业问答RAG与工具链": "PQA-",
        ROOT / "cases" / "B_统一入口完整能力" / "B3_验光解读": "REF-",
        ROOT / "cases" / "B_统一入口完整能力" / "B4_眼底图解读": "FUNDUS-",
        ROOT / "cases" / "C_AI诊室完整流程" / "C1_AI诊室会话与状态推进": "CL-",
        ROOT / "cases" / "C_AI诊室完整流程" / "C2_AI诊室材料报告与历史": "CM-",
        ROOT / "cases" / "D_平台观测与前端体验" / "D1_日志引用与历史深链": "OBS-",
        ROOT / "cases" / "D_平台观测与前端体验" / "D2_前端页面体验": "FE-",
        ROOT / "cases" / "E_系统并发压力测试" / "E1_单组件瞬时请求": "E1-",
        ROOT / "cases" / "E_系统并发压力测试" / "E2_综合时延": "E2-",
    }
    top_level_dirs = sorted(path.name for path in (ROOT / "cases").iterdir() if path.is_dir())
    assert top_level_dirs == [
        "A_远程入口与公共API合同",
        "B_统一入口完整能力",
        "C_AI诊室完整流程",
        "D_平台观测与前端体验",
        "E_系统并发压力测试",
    ]
    mismatches = []
    for directory, prefix in expected_prefixes.items():
        assert directory.is_dir()
        for path in directory.glob("*.yaml"):
            case_id = yaml.safe_load(path.read_text(encoding="utf-8"))["case_id"]
            if not case_id.startswith(prefix):
                mismatches.append(f"{path.relative_to(ROOT)} -> {case_id}")
    assert mismatches == []


def test_e1_uses_only_single_request_and_instant_burst_profiles():
    e1_root = ROOT / "cases" / "E_系统并发压力测试" / "E1_单组件瞬时请求"
    profiles = []
    for path in sorted(e1_root.glob("*.yaml")):
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        for step in raw["steps"]:
            assert step["action"] == "api_load_test"
            profiles.append(
                (
                    raw["case_id"],
                    step["total_requests"],
                    step["concurrency"],
                    step.get("warmup_requests", 0),
                )
            )

    assert profiles
    assert {(total, concurrency) for _, total, concurrency, _ in profiles} == {
        (1, 1),
        (10, 10),
    }
    assert all(warmup == 0 for _, _, _, warmup in profiles)


def test_e013_uses_explicit_fundus_eye_fields():
    cases = discover_cases(ROOT / "cases")
    case = next(case for case in cases if case.case_id == "E1-012")

    submissions = [
        request_step["json_body"]["fundus_upload_submission"]
        for load_step in case.steps
        for request_step in load_step.request_steps
        if request_step["path"].endswith("/structured-submit")
        and "fundus_upload_submission" in request_step["json_body"]
    ]
    assert len(submissions) == 2
    assert all(
        set(submission)
        == {"right_eye_image", "left_eye_image", "unknown_eye_images", "note"}
        for submission in submissions
    )
    assert all(not submission["unknown_eye_images"] for submission in submissions)


def test_yaml_cases_have_human_readable_comments():
    missing_comments = []
    for path in sorted((ROOT / "cases").rglob("*.yaml")):
        lines = path.read_text(encoding="utf-8").splitlines()
        if len(lines) < 2 or not lines[0].startswith("# 测什么：") or not lines[1].startswith("# 怎么断言："):
            missing_comments.append(str(path.relative_to(ROOT)))
    assert missing_comments == []


def test_cases_do_not_reference_removed_non_clinic_api_paths():
    removed_path = re.compile(
        r"/api/v1/chat/(?:general|professional_qa|fundus|refraction)/"
        r"(?:state|runtime-state|stream|structured-submit|report)(?:[?\"'\s]|$)"
    )
    matches = []
    for path in [*(ROOT / "cases").rglob("*.yaml"), ROOT / "tools" / "generate_cases.py"]:
        text = path.read_text(encoding="utf-8")
        if removed_path.search(text):
            matches.append(str(path.relative_to(ROOT)))
    assert matches == []


def test_static_cases_match_manual_plan_numbering():
    cases = discover_cases(ROOT / "cases")
    expected_ids = [
        *(f"API-{index:03d}" for index in range(1, 8)),
        *(f"CL-{index:03d}" for index in range(1, 6)),
        *(f"CM-{index:03d}" for index in range(1, 6)),
        *(f"E1-{index:03d}" for index in range(1, 13)),
        "E2-001",
        *(f"FE-{index:03d}" for index in range(1, 8)),
        "FE-009",
        "FE-010",
        "FUNDUS-001",
        "FUNDUS-002",
        "FUNDUS-004",
        "FUNDUS-005",
        *(f"OBS-{index:03d}" for index in range(1, 6)),
        *(f"PQA-{index:03d}" for index in range(1, 7)),
        *(f"REF-{index:03d}" for index in range(1, 5)),
        *(f"UE-{index:03d}" for index in range(1, 8)),
    ]
    assert [case.case_id for case in cases] == expected_ids


def test_required_assets_resolve_sampled_resources():
    config = load_config(ROOT / "automation_test_config.yaml")
    case = CaseSpec(
        case_id="1.1.999",
        title="资源解析测试",
        module="unified_entry",
        description="用于验证类别资源会从配置的测试集路径抽样解析。",
        required_assets=["非散瞳电脑验光", "主觉验光", "眼底图", "非眼科图片"],
        steps=[
            StepSpec(
                name="提交抽样资源",
                action="send_message",
                text="{{主觉验光}}",
                images=["非散瞳电脑验光", "眼底图", "非眼科图片"],
            )
        ],
    )
    assets = resolve_case_assets(case, config, ROOT)
    assert assets.missing == []
    assert assets.images["非散瞳电脑验光"][0].is_file()
    assert assets.images["眼底图"][0].is_file()
    assert assets.images["非眼科图片"][0].is_file()
    assert ROOT / "assets" / "fundus_testest" / "iamges" in assets.images["眼底图"][0].parents
    assert ROOT / "assets" / "other" in assets.images["非眼科图片"][0].parents
    assert "主觉验光数据" in assets.texts["主觉验光"]
    assert "report_input" not in assets.texts["主觉验光"]
    assert len(assets.sampled_assets()) == 4
    assert assets.samples["主觉验光"][0].groundtruth["reference_file"] == "reference_result.md"
    assert "myopic_maculopathy_grade=" in next(
        iter(assets.samples["眼底图"][0].groundtruth.values())
    )

    expanded_text = expand_asset_text(case.steps[0].text, assets)
    expanded_images = expand_asset_images(case.steps[0].images, assets)
    assert expanded_text == assets.texts["主觉验光"]
    assert len(expanded_images) == 3
    assert all(path.is_file() for path in expanded_images)

    refraction_text = " ".join(
        check.alternatives[0] for check in assets.groundtruth_checks["主觉验光"]
    )
    refraction_check = assert_groundtruth(refraction_text, ["主觉验光"], assets)
    assert refraction_check and refraction_check[0].passed


def test_multipart_file_asset_is_discovered_from_case_spec():
    config = load_config(ROOT / "automation_test_config.yaml")
    cases = {case.case_id: case for case in discover_cases(ROOT / config.cases_root)}

    assets = resolve_case_assets(cases["API-007"], config, ROOT)

    assert assets.missing == []
    assert assets.images["非眼科图片"][0].is_file()


def test_api_image_placeholders_expand_to_base64_and_data_url(tmp_path):
    config = load_config(ROOT / "automation_test_config.yaml")
    case = CaseSpec(
        case_id="1.1.998",
        title="API 图片占位符资源解析测试",
        module="api_contract",
        description="用于验证 API json_body 中的图片占位符能展开为真实图片内容。",
        required_assets=["非眼科图片"],
        steps=[
            StepSpec(
                name="提交图片占位符",
                action="api_request",
                path="/api/example",
                json_body={"image": "{{base64:非眼科图片}}"},
            )
        ],
    )
    assets = resolve_case_assets(case, config, ROOT)
    image_path = assets.images["非眼科图片"][0]
    runner = TestRunner(ROOT, config, tmp_path)

    expanded_base64 = runner._expand_api_text("{{base64:非眼科图片}}", assets, {})
    expanded_data_url = runner._expand_api_text("{{data_url:非眼科图片}}", assets, {})

    assert base64.b64decode(expanded_base64, validate=True) == image_path.read_bytes()
    assert expanded_data_url.startswith("data:image/png;base64,")


def test_api_image_placeholders_can_address_sample_index(tmp_path):
    config = load_config(ROOT / "automation_test_config.yaml")
    case = CaseSpec(
        case_id="1.1.996",
        title="API 双图占位符资源解析测试",
        module="api_contract",
        description="用于验证 API json_body 可以按索引展开同一资源键下的多张图片。",
        required_assets=["双眼眼底图"],
        steps=[
            StepSpec(
                name="提交双眼图片占位符",
                action="api_request",
                path="/api/example",
                json_body={
                    "right": "{{base64:双眼眼底图:0}}",
                    "left": "{{base64:双眼眼底图:1}}",
                },
            )
        ],
    )
    assets = resolve_case_assets(case, config, ROOT)
    runner = TestRunner(ROOT, config, tmp_path)

    right = runner._expand_api_text("{{base64:双眼眼底图:0}}", assets, {})
    left = runner._expand_api_text("{{base64:双眼眼底图:1}}", assets, {})

    assert base64.b64decode(right, validate=True) == assets.images["双眼眼底图"][0].read_bytes()
    assert base64.b64decode(left, validate=True) == assets.images["双眼眼底图"][1].read_bytes()
    assert right != left


def test_dual_fundus_asset_resolves_two_images():
    config = load_config(ROOT / "automation_test_config.yaml")
    case = CaseSpec(
        case_id="1.1.997",
        title="双眼眼底图资源解析测试",
        module="unified_entry",
        description="用于验证双眼眼底图资源键会从眼底图测试集中抽取两张图片。",
        required_assets=["双眼眼底图"],
        steps=[
            StepSpec(
                name="提交双眼眼底图",
                action="send_message",
                text="这里有两张眼底图，请分别解读。",
                images=["双眼眼底图"],
            )
        ],
    )
    assets = resolve_case_assets(case, config, ROOT)

    assert assets.missing == []
    assert len(assets.images["双眼眼底图"]) == 2
    assert len(assets.samples["双眼眼底图"]) == 2


def test_api_request_accepts_multiple_expected_statuses():
    step = StepSpec(
        name="多状态码 API",
        action="api_request",
        method="POST",
        path="/api/example",
        expected_statuses=[200, 404],
    )
    assert step.expected_statuses == [200, 404]

    with pytest.raises(ValueError, match="只能填写一个"):
        StepSpec(
            name="重复状态码 API",
            action="api_request",
            method="GET",
            path="/api/example",
            expected_status=200,
            expected_statuses=[404],
        )
    with pytest.raises(ValueError, match="非法 HTTP 状态码"):
        StepSpec(
            name="非法状态码 API",
            action="api_request",
            method="GET",
            path="/api/example",
            expected_statuses=[99],
        )


def test_api_load_test_requires_concurrency_profile():
    step = StepSpec(
        name="并发 API",
        action="api_load_test",
        method="GET",
        path="/api/example",
        total_requests=4,
        concurrency=2,
        min_success_rate=0.95,
        max_p95_seconds=3,
    )
    assert step.total_requests == 4
    assert step.concurrency == 2

    with pytest.raises(ValueError, match="total_requests"):
        StepSpec(
            name="缺请求总数",
            action="api_load_test",
            method="GET",
            path="/api/example",
            concurrency=2,
        )
    with pytest.raises(ValueError, match="不能大于"):
        StepSpec(
            name="并发数过大",
            action="api_load_test",
            method="GET",
            path="/api/example",
            total_requests=2,
            concurrency=3,
        )


def test_e006_unified_entry_uses_equal_true_concurrency_profiles():
    config = load_config(ROOT / "automation_test_config.yaml")
    cases = {case.case_id: case for case in discover_cases(ROOT / config.cases_root)}
    case = cases["E2-001"]

    assert case.title == "统一入口"
    assert case.concurrency_levels == [4, 40, 400]
    assert len(case.steps) == 1
    step = case.steps[0]
    assert step.total_requests is None
    assert step.concurrency is None
    assert [variant["name"] for variant in step.request_variants] == [
        "眼底图",
        "验光单",
        "普通问答",
        "专业问答",
    ]
    professional_qa = step.request_variants[-1]
    assert professional_qa["json_body"]["stream"] is True
    assert professional_qa["stream_events"] == [
        {
            "event": "response.reasoning_text.delta",
            "metric": "first_reasoning_seconds",
        },
        {
            "event": "response.completed",
            "metric": "final_answer_seconds",
        },
    ]


def test_unconfigured_runtime_placeholder_is_not_reported_as_asset_missing():
    config = load_config(ROOT / "automation_test_config.yaml")
    case = CaseSpec(
        case_id="1.1.998",
        title="未配置运行时变量测试",
        module="api_contract",
        description=(
            "用于验证未配置的运行时变量不会在资源预检查阶段被误报为测试资源。"
        ),
        steps=[
            StepSpec(
                name="提交运行时变量",
                action="api_request",
                method="GET",
                path="/api/example/{{runtime_id}}",
            )
        ],
    )
    assets = resolve_case_assets(case, config, ROOT)
    assert assets.missing == []


def test_all_selection_includes_all_enabled_standard_cases():
    config = load_config(ROOT / "automation_test_config.yaml")
    cases = discover_cases(ROOT / config.cases_root)
    selected = select_cases(cases, SelectionConfig(), config.case_directories)
    assert len(selected) == 1
    assert {
        case.case_directory for case in selected
    } == {"E_系统并发压力测试/E2_综合时延"}
    assert [case.case_id for case in cases if not case.enabled] == [
        "FUNDUS-004",
    ]


def test_selected_case_and_exclusion_are_respected():
    cases = discover_cases(ROOT / "cases")
    selection = SelectionConfig(mode="selected", cases=["UE-001"])
    config = load_config(ROOT / "automation_test_config.yaml")
    switches = config.case_directories | {
        "B_统一入口完整能力/B1_统一入口路由上下文与历史": True
    }
    assert [
        case.case_id
        for case in select_cases(cases, selection, switches)
    ] == [
        "UE-001"
    ]
    excluded = selection.model_copy(
        update={"exclude_cases": ["UE-001"]}
    )
    assert select_cases(cases, excluded, switches) == []


def test_directory_switch_is_checked_before_case_enabled():
    config = load_config(ROOT / "automation_test_config.yaml")
    cases = discover_cases(ROOT / config.cases_root)
    disabled_directory = "B_统一入口完整能力/B1_统一入口路由上下文与历史"
    switches = config.case_directories | {disabled_directory: False}

    selected = select_cases(cases, SelectionConfig(), switches)

    assert all(case.case_directory != disabled_directory for case in selected)
    assert "UE-001" not in {case.case_id for case in selected}


def test_case_directory_switches_must_match_case_directories():
    config = load_config(ROOT / "automation_test_config.yaml")
    switches = dict(config.case_directories)
    switches.pop("A_远程入口与公共API合同/A1_远程入口与公共API合同")
    switches["not-a-case-directory"] = True

    with pytest.raises(CaseDiscoveryError, match="case_directories 配置与 cases 目录不一致"):
        validate_case_directories(ROOT / config.cases_root, switches)


def test_selected_mode_requires_at_least_one_selector():
    with pytest.raises(ValueError, match="至少填写"):
        SelectionConfig(mode="selected")


def test_invalid_config_has_clear_error(tmp_path):
    path = tmp_path / "bad.yaml"
    path.write_text("environment:\n  name: bad\n  base_url: not-a-url\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="配置校验失败"):
        load_config(path)
