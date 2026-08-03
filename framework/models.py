from __future__ import annotations

from datetime import date
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, model_validator


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class EnvironmentTargetConfig(StrictModel):
    name: str
    base_url: HttpUrl
    api_base_url: Optional[HttpUrl] = None


class EnvironmentConfig(StrictModel):
    target: Literal["local", "remote"] = "local"
    targets: Dict[str, EnvironmentTargetConfig]

    @model_validator(mode="after")
    def selected_target_exists(self) -> "EnvironmentConfig":
        if self.target not in self.targets:
            raise ValueError(
                f"environment.target={self.target!r} 未在 environment.targets 中配置"
            )
        return self

    @property
    def selected(self) -> EnvironmentTargetConfig:
        return self.targets[self.target]

    @property
    def name(self) -> str:
        return self.selected.name

    @property
    def base_url(self) -> HttpUrl:
        return self.selected.base_url

    @property
    def api_base_url(self) -> Optional[HttpUrl]:
        return self.selected.api_base_url


class PMAgentBaselineConfig(StrictModel):
    """Exact PMAGENT revision targeted by this automation suite."""

    branch: str = Field(default="main", min_length=1, max_length=120)
    commit: str = Field(pattern=r"^[0-9a-f]{40}$")
    committed_at: str = Field(min_length=1, max_length=80)
    subject: str = Field(min_length=1, max_length=200)


class AccountConfig(StrictModel):
    """Existing PMAGENT account used when the target enables password auth."""

    username: str = Field(default="", max_length=50)
    password: str = Field(default="", max_length=128)

    @model_validator(mode="after")
    def credentials_are_both_present_or_both_empty(self) -> "AccountConfig":
        self.username = self.username.strip()
        if bool(self.username) != bool(self.password):
            raise ValueError("account.username 和 account.password 必须同时填写或同时留空")
        return self

    @property
    def configured(self) -> bool:
        return bool(self.username and self.password)


class SelectionConfig(StrictModel):
    mode: Literal["all", "selected"] = "all"
    modules: List[
        Literal[
            "api_contract",
            "unified_entry",
            "ai_clinic",
            "performance",
            "service_tool",
            "frontend_component",
            "platform_ui",
            "manual_acceptance",
        ]
    ] = Field(default_factory=list)
    cases: List[str] = Field(default_factory=list)
    exclude_modules: List[str] = Field(default_factory=list)
    exclude_cases: List[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def selected_mode_needs_selector(self) -> "SelectionConfig":
        if self.mode == "selected" and not (self.modules or self.cases):
            raise ValueError("selection.mode 为 selected 时至少填写 modules 或 cases")
        return self


class ViewportConfig(StrictModel):
    width: int = Field(default=1440, ge=320)
    height: int = Field(default=1000, ge=320)


class BrowserConfig(StrictModel):
    engine: Literal["chromium", "firefox", "webkit"] = "chromium"
    channel: Optional[str] = None
    headless: bool = True
    viewport: ViewportConfig = Field(default_factory=ViewportConfig)


class ExecutionConfig(StrictModel):
    browser: BrowserConfig = Field(default_factory=BrowserConfig)
    timeout_seconds: int = Field(default=180, ge=1)
    navigation_timeout_seconds: int = Field(default=120, ge=1)
    retries: int = Field(default=1, ge=0, le=5)
    stop_on_failure: bool = False
    workers: int = Field(default=1, ge=1, le=8)


class DatabasePatientConfig(StrictModel):
    """Stable patient scope used to isolate database-writing automation cases."""

    display_name: str = Field(min_length=1, max_length=120)
    birth_date: Optional[date] = None
    sex: Optional[str] = Field(default=None, max_length=20)
    relation_label: Optional[str] = Field(default=None, max_length=40)
    create_if_missing: bool = False


class DatabaseTestingConfig(StrictModel):
    """Explicit opt-in settings for cases that require PMAGENT's dev database."""

    enabled: bool = False
    development_profile: str = Field(
        default="family-a-parent-1", min_length=1, max_length=120
    )
    patient: Optional[DatabasePatientConfig] = None

    @model_validator(mode="after")
    def enabled_database_needs_isolated_patient(self) -> "DatabaseTestingConfig":
        if self.enabled and self.patient is None:
            raise ValueError("启用数据库测试时必须配置 patient，禁止写入首个真实患者")
        return self


class SampleSourceConfig(StrictModel):
    path: str
    count: int = Field(ge=0)


class SampledTestsetConfig(StrictModel):
    enabled: bool = False
    samples: Dict[str, SampleSourceConfig] = Field(default_factory=dict)
    random_seed: Optional[int] = None

    @model_validator(mode="after")
    def enabled_testset_needs_samples(self) -> "SampledTestsetConfig":
        if self.enabled and not self.samples:
            raise ValueError("启用测试集抽样时必须填写 samples")
        return self


class TestsetsConfig(StrictModel):
    refraction: SampledTestsetConfig = Field(default_factory=SampledTestsetConfig)
    fundus: SampledTestsetConfig = Field(default_factory=SampledTestsetConfig)
    images: SampledTestsetConfig = Field(default_factory=SampledTestsetConfig)


class DataConfig(StrictModel):
    testsets: TestsetsConfig = Field(default_factory=TestsetsConfig)


class ReportingConfig(StrictModel):
    output_root: str = "output"


class AppConfig(StrictModel):
    environment: EnvironmentConfig
    pmagent_baseline: PMAgentBaselineConfig
    account: AccountConfig = Field(default_factory=AccountConfig)
    cases_root: str = "cases"
    # 键为 cases/ 下包含 YAML 用例的目录相对路径，值为该目录的总开关。
    case_directories: Dict[str, bool] = Field(default_factory=dict)
    selection: SelectionConfig = Field(default_factory=SelectionConfig)
    execution: ExecutionConfig = Field(default_factory=ExecutionConfig)
    database_testing: DatabaseTestingConfig = Field(default_factory=DatabaseTestingConfig)
    data: DataConfig = Field(default_factory=DataConfig)
    reporting: ReportingConfig = Field(default_factory=ReportingConfig)


StepAction = Literal[
    "send_message",
    "expect_visible",
    "expect_report_matches",
    "open_url",
    "choose_option",
    "answer_card",
    "click_button",
    "expect_send_disabled",
    "reload",
    "switch_module",
    "api_request",
    "api_poll",
    "api_clinic_advance",
    "api_load_test",
    "manual_review",
]


class MultipartFileSpec(StrictModel):
    field: str = Field(min_length=1)
    asset: str = Field(min_length=1)
    asset_index: int = Field(default=0, ge=0)
    filename: Optional[str] = None
    media_type: str = Field(default="application/octet-stream", min_length=1)


class StepSpec(StrictModel):
    name: str
    action: StepAction
    text: Optional[str] = None
    texts: List[str] = Field(default_factory=list)
    button: Optional[str] = None
    images: List[str] = Field(default_factory=list)
    allow_visible_error: bool = False
    any_keywords: List[str] = Field(default_factory=list)
    all_keywords: List[str] = Field(default_factory=list)
    none_keywords: List[str] = Field(default_factory=list)
    terminal_keywords: List[str] = Field(default_factory=list)
    keyword_groups: List[List[str]] = Field(default_factory=list)
    groundtruth_assets: List[str] = Field(default_factory=list)
    timeout_seconds: Optional[int] = Field(default=None, ge=1)
    poll_interval_seconds: float = Field(default=1.0, ge=0.1, le=30)
    target_input_kind: Optional[str] = Field(default=None, min_length=1)
    max_card_advances: int = Field(default=8, ge=1, le=30)
    method: Optional[Literal["GET", "POST", "PUT", "PATCH", "DELETE"]] = None
    path: Optional[str] = None
    json_body: Optional[Dict[str, Any]] = None
    form_fields: Dict[str, Any] = Field(default_factory=dict)
    multipart_file: Optional[MultipartFileSpec] = None
    headers: Dict[str, str] = Field(default_factory=dict)
    request_steps: List[Dict[str, Any]] = Field(default_factory=list)
    request_cleanup_steps: List[Dict[str, Any]] = Field(default_factory=list)
    request_variants: List[Dict[str, Any]] = Field(default_factory=list)
    expected_status: Optional[int] = Field(default=None, ge=100, le=599)
    expected_statuses: List[int] = Field(default_factory=list)
    save_fields: Dict[str, str] = Field(default_factory=dict)
    total_requests: Optional[int] = Field(default=None, ge=1, le=400)
    concurrency: Optional[int] = Field(default=None, ge=1, le=400)
    warmup_requests: int = Field(default=0, ge=0, le=20)
    min_success_rate: float = Field(default=1.0, ge=0, le=1)
    max_p95_seconds: Optional[float] = Field(default=None, gt=0)
    max_avg_seconds: Optional[float] = Field(default=None, gt=0)

    @model_validator(mode="after")
    def validate_action_fields(self) -> "StepSpec":
        if self.action == "send_message" and not (self.text or self.images):
            raise ValueError("send_message 步骤至少需要 text 或 images")
        if self.allow_visible_error and self.action != "send_message":
            raise ValueError("allow_visible_error 只能用于 send_message 步骤")
        if self.action == "answer_card" and not self.text:
            raise ValueError("answer_card 步骤需要 text")
        if self.action in {"choose_option", "click_button"} and not (
            self.text or self.texts
        ):
            raise ValueError(f"{self.action} 步骤需要 text 或 texts")
        if self.action == "open_url" and not self.text:
            raise ValueError("open_url 步骤需要 text")
        if self.action in {"api_request", "api_poll", "api_clinic_advance"} and not self.path:
            raise ValueError(f"{self.action} 步骤需要 path")
        if self.action == "api_poll":
            if self.method not in {None, "GET"}:
                raise ValueError("api_poll 步骤只支持 GET 请求")
            if self.json_body is not None:
                raise ValueError("api_poll 步骤不支持 json_body")
        elif self.terminal_keywords:
            raise ValueError("terminal_keywords 只能用于 api_poll 步骤")
        if self.action == "api_clinic_advance" and not self.target_input_kind:
            raise ValueError("api_clinic_advance 步骤需要 target_input_kind")
        if self.target_input_kind and self.action != "api_clinic_advance":
            raise ValueError("target_input_kind 只能用于 api_clinic_advance 步骤")
        if self.action != "api_request" and (self.form_fields or self.multipart_file):
            raise ValueError("multipart 请求字段只能用于 api_request 步骤")
        if self.json_body is not None and (self.form_fields or self.multipart_file):
            raise ValueError("json_body 不能与 multipart 请求字段同时填写")
        if self.form_fields and self.multipart_file is None:
            raise ValueError("form_fields 需要同时填写 multipart_file")
        if self.action == "api_load_test":
            if not (self.path or self.request_steps or self.request_variants):
                raise ValueError("api_load_test 步骤需要 path、request_steps 或 request_variants")
            if self.request_cleanup_steps and (
                not self.request_steps or self.request_variants
            ):
                raise ValueError(
                    "api_load_test request_cleanup_steps 只能用于顶层 request_steps 序列"
                )
            if (self.total_requests is None) != (self.concurrency is None):
                raise ValueError(
                    "api_load_test 的 total_requests 和 concurrency 必须同时填写"
                )
            if (
                self.total_requests is not None
                and self.concurrency is not None
                and self.concurrency > self.total_requests
            ):
                raise ValueError("api_load_test 的 concurrency 不能大于 total_requests")
            for index, request_step in enumerate(self.request_steps, start=1):
                if not request_step.get("path"):
                    raise ValueError(f"api_load_test request_steps[{index}] 需要 path")
                request_action = request_step.get("action")
                if request_action not in {None, "api_clinic_advance"}:
                    raise ValueError(
                        f"api_load_test request_steps[{index}] action 不受支持："
                        f"{request_action}"
                    )
                if (
                    request_action == "api_clinic_advance"
                    and not request_step.get("target_input_kind")
                ):
                    raise ValueError(
                        f"api_load_test request_steps[{index}] 的 "
                        "api_clinic_advance 需要 target_input_kind"
                    )
            self._validate_request_cleanup_steps(
                self.request_cleanup_steps,
                "api_load_test request_cleanup_steps",
            )
            for index, variant in enumerate(self.request_variants, start=1):
                if not (variant.get("path") or variant.get("request_steps")):
                    raise ValueError(
                        f"api_load_test request_variants[{index}] "
                        "需要 path 或 request_steps"
                    )
                variant_cleanup_steps = variant.get("request_cleanup_steps", [])
                if variant_cleanup_steps and not variant.get("request_steps"):
                    raise ValueError(
                        "api_load_test request_variants"
                        f"[{index}].request_cleanup_steps 只能用于 request_steps 序列"
                    )
                for step_index, request_step in enumerate(
                    variant.get("request_steps", []), start=1
                ):
                    if not request_step.get("path"):
                        raise ValueError(
                            "api_load_test request_variants"
                            f"[{index}].request_steps[{step_index}] 需要 path"
                        )
                    request_action = request_step.get("action")
                    if request_action not in {None, "api_clinic_advance"}:
                        raise ValueError(
                            "api_load_test request_variants"
                            f"[{index}].request_steps[{step_index}] action 不受支持："
                            f"{request_action}"
                        )
                    if (
                        request_action == "api_clinic_advance"
                        and not request_step.get("target_input_kind")
                    ):
                        raise ValueError(
                            "api_load_test request_variants"
                            f"[{index}].request_steps[{step_index}] 的 "
                            "api_clinic_advance 需要 target_input_kind"
                        )
                self._validate_request_cleanup_steps(
                    variant_cleanup_steps,
                    f"api_load_test request_variants[{index}].request_cleanup_steps",
                )
        elif self.request_cleanup_steps:
            raise ValueError("request_cleanup_steps 只能用于 api_load_test 步骤")
        if self.expected_status is not None and self.expected_statuses:
            raise ValueError("expected_status 和 expected_statuses 只能填写一个")
        invalid_statuses = [
            status
            for status in self.expected_statuses
            if status < 100 or status > 599
        ]
        if invalid_statuses:
            raise ValueError(f"expected_statuses 包含非法 HTTP 状态码：{invalid_statuses}")
        if self.action == "manual_review" and not self.text:
            raise ValueError("manual_review 步骤需要 text")
        if self.action in {"expect_visible", "expect_report_matches"} and not (
            self.any_keywords
            or self.all_keywords
            or self.none_keywords
            or self.keyword_groups
        ):
            raise ValueError(f"{self.action} 步骤至少需要一种关键字断言")
        return self

    @staticmethod
    def _validate_request_cleanup_steps(
        cleanup_steps: List[Dict[str, Any]], label: str
    ) -> None:
        for index, cleanup_step in enumerate(cleanup_steps, start=1):
            if not isinstance(cleanup_step, dict):
                raise ValueError(f"{label}[{index}] 必须是对象")
            if not cleanup_step.get("path"):
                raise ValueError(f"{label}[{index}] 需要 path")
            cleanup_action = cleanup_step.get("action")
            if cleanup_action not in {None, "api_request"}:
                raise ValueError(
                    f"{label}[{index}] 仅支持 api_request：{cleanup_action}"
                )
            try:
                StepSpec.model_validate(
                    {
                        **cleanup_step,
                        "name": cleanup_step.get("name") or f"清理请求资源 {index}",
                        "action": "api_request",
                    }
                )
            except ValueError as exc:
                raise ValueError(f"{label}[{index}] 配置无效：{exc}") from exc


class CaseSpec(StrictModel):
    case_id: str = Field(pattern=r"^[A-Z0-9][A-Z0-9.-]+$")
    title: str
    case_directory: str = ""
    module: Literal[
        "api_contract",
        "unified_entry",
        "ai_clinic",
        "performance",
        "service_tool",
        "frontend_component",
        "platform_ui",
        "manual_acceptance",
    ]
    enabled: bool = True
    requires_database: bool = False
    description: str = Field(min_length=20)
    required_assets: List[str] = Field(default_factory=list)
    concurrency_levels: List[int] = Field(default_factory=list)
    steps: List[StepSpec] = Field(default_factory=list)
    cleanup_steps: List[StepSpec] = Field(default_factory=list)
    metadata: Dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_steps(self) -> "CaseSpec":
        if not self.steps:
            raise ValueError("普通用例至少需要一个步骤")
        invalid_cleanup_actions = [
            step.action for step in self.cleanup_steps if step.action != "api_request"
        ]
        if invalid_cleanup_actions:
            raise ValueError(
                "cleanup_steps 目前只支持 api_request："
                + "、".join(invalid_cleanup_actions)
            )
        if self.cleanup_steps and self.module not in {"api_contract", "performance"}:
            raise ValueError("cleanup_steps 只能用于 API 或性能用例")
        load_steps = [step for step in self.steps if step.action == "api_load_test"]
        if self.concurrency_levels:
            if self.module != "performance":
                raise ValueError("concurrency_levels 只能用于 performance case")
            if not load_steps:
                raise ValueError("concurrency_levels 需要至少一个 api_load_test 步骤")
            invalid_levels = [
                level for level in self.concurrency_levels if level < 1 or level > 400
            ]
            if invalid_levels:
                raise ValueError(
                    f"concurrency_levels 必须在 1 到 400 之间：{invalid_levels}"
                )
            if len(set(self.concurrency_levels)) != len(self.concurrency_levels):
                raise ValueError("concurrency_levels 不能包含重复档位")
            fixed_profiles = [
                step.name
                for step in load_steps
                if step.total_requests is not None or step.concurrency is not None
            ]
            if fixed_profiles:
                raise ValueError(
                    "使用 concurrency_levels 时 api_load_test 不可再填写 "
                    "total_requests 或 concurrency："
                    + "、".join(fixed_profiles)
                )
        else:
            missing_profiles = [
                step.name
                for step in load_steps
                if step.total_requests is None or step.concurrency is None
            ]
            if missing_profiles:
                raise ValueError(
                    "api_load_test 步骤需要 total_requests 和 concurrency："
                    + "、".join(missing_profiles)
                )
        return self


class AssertionRecord(StrictModel):
    passed: bool
    kind: str
    expected: List[str] = Field(default_factory=list)
    missing: List[str] = Field(default_factory=list)
    found_forbidden: List[str] = Field(default_factory=list)


class SampleRecord(StrictModel):
    key: str
    testset_type: str
    sample_id: str
    files: List[str] = Field(default_factory=list)
    groundtruth: Dict[str, str] = Field(default_factory=dict)


class StepRecord(StrictModel):
    index: int
    name: str
    action: str
    started_at: str
    duration_seconds: float
    status: Literal["passed", "failed"]
    input: Dict[str, object] = Field(default_factory=dict)
    output: str = ""
    assertions: List[AssertionRecord] = Field(default_factory=list)
    error: Optional[str] = None


class CaseResult(StrictModel):
    case_id: str
    title: str
    case_directory: str = ""
    module: str
    description: str = ""
    status: Literal["passed", "failed", "skipped"]
    started_at: str
    finished_at: str
    duration_seconds: float
    attempt: int = 1
    skip_reason: Optional[str] = None
    error: Optional[str] = None
    url: str
    conversation_ids: List[str] = Field(default_factory=list)
    sampled_assets: List[SampleRecord] = Field(default_factory=list)
    steps: List[StepRecord] = Field(default_factory=list)
