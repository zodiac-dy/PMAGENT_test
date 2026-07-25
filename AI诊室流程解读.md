根据 `智能体.md` 与当前代码实现，AI 问诊（`clinic` 业务线）是一套由 **`ClinicService` 状态机** 驱动的结构化问诊流程。下面按阶段梳理流程、对应代码，并给出详细流程图。

---

## 一、总体架构

真实执行逻辑以 `ClinicService` 为准，默认走**新状态机路径**（`run_loop is None` 时 `_use_state_machine=True`），不再从 `chief_complaint` 起步，而是直接进入 `red_flag_screening`。

```mermaid
flowchart TB
    subgraph 前端
        FE["Clinic.vue<br/>展示题卡 / 提交答案 / 展示报告"]
    end

    subgraph API层
        ROUTE["POST /api/v1/chat/{tab}/stream<br/>app/api/routes/chat.py"]
        ADAPTER["ChatAdapter<br/>app/api/services/chat_adapter.py"]
    end

    subgraph 编排核心
        CS["ClinicService<br/>app/services/clinic_service.py"]
        STATE["ClinicConversationState<br/>app/domain/clinic.py"]
    end

    subgraph Agents
        PLANNER["planner<br/>红旗告知 + 诊断图规划<br/>app/agents/clinic/planner.py"]
        LOOP["clinic_loop_agent<br/>旧路径 / 局部兜底<br/>app/agents/clinic/loop.py"]
        REPORT["report agents<br/>app/agents/clinic/report.py"]
    end

    subgraph 材料解读
        REF["验光 OCR + 解读<br/>autorefraction / subjective agents"]
        FUND["眼底解读<br/>fundus agent"]
    end

    subgraph 渲染
        RENDER["render_clinic_report_markdown<br/>app/rendering/clinic.py"]
    end

    FE --> ROUTE --> ADAPTER
    ADAPTER -->|"start_session / continue / submit_card / generate_report"| CS
    CS --> STATE
    CS --> PLANNER
    CS -.->|"旧路径"| LOOP
    CS --> REF
    CS --> FUND
    CS --> REPORT --> RENDER
    ADAPTER --> FE
```

---

## 二、问诊阶段定义（状态机）

阶段枚举与流转规则定义在 `app/domain/clinic.py`：

```11:79:app/domain/clinic.py
CONSULTATION_STEPS = (
    "red_flag_screening",
    "red_flag_notice",
    "basic_info",
    "diagnostic_graph",
    "chief_complaint",
    "refraction",
    "fundus",
    "finished",
)
// ...
def consultation_step_allowed_next_steps(step: str) -> list[str]:
    if step == "red_flag_screening":
        return ["red_flag_screening", "red_flag_notice", "basic_info"]
    if step == "red_flag_notice":
        return ["red_flag_notice", "basic_info"]
    if step == "basic_info":
        return ["basic_info", "diagnostic_graph"]
    if step == "diagnostic_graph":
        return ["diagnostic_graph", "refraction", "fundus", "finished"]
```

核心状态字段：

```153:187:app/domain/clinic.py
class ClinicConversationState(BaseModel):
    status: Literal["active", "finished"]
    consultation_step: Literal[...]
    chief_complaint: str | None = None
    red_flag_answers: dict[str, Any] = Field(default_factory=dict)
    basic_info: dict[str, Any] = Field(default_factory=dict)
    diagnostic_graph: dict[str, Any] = Field(default_factory=dict)
    current_graph_node_id: str | None = None
    refraction_results: list[str] = Field(default_factory=list)
    fundus_results: list[str] = Field(default_factory=list)
    pending_action: ClinicTurnAction | None = None
    report_markdown: str | None = None
```

---

## 三、API 入口与三种用户事件

| 用户行为                | API 适配                        | ClinicService 方法                              |
| ----------------------- | ------------------------------- | ----------------------------------------------- |
| 发送首条主诉 / 自由文本 | `ChatAdapter._run_clinic_chat`  | `start_session` 或 `continue_with_user_message` |
| 提交题卡 / 材料卡       | `ChatAdapter.submit_structured` | `submit_card`                                   |
| 主动生成报告            | `ChatAdapter.generate_report`   | `generate_report`                               |

入口代码：

```1093:1121:app/api/services/chat_adapter.py
async def _run_clinic_chat(...):
    if session.clinic_state is None or session.clinic_state.status != "active":
        result = await self._clinic_service.start_session(
            ClinicServiceStartInput(context=ClinicStartContext(...))
        )
    else:
        result = await self._clinic_service.continue_with_user_message(
            ClinicUserTurnInput(state=session.clinic_state, user_message=user_message)
        )
    return self._apply_clinic_result(session=session, result=result)
```

题卡提交：

```386:398:app/api/services/chat_adapter.py
result = await self._clinic_service.submit_card(
    ClinicCardSubmissionInput(
        state=session.clinic_state,
        submission=submission,
    ),
)
assistant_text = self._apply_clinic_result(...)
```

---

## 四、分步流程与代码映射

### 第 0 步：进入问诊 — `start_session`

用户发送主诉后，`ClinicService.start_session()` 初始化状态，默认 `consultation_step = "red_flag_screening"`，并尝试从主诉/画像自动提取基础信息。

```230:258:app/services/clinic_service.py
state = ClinicConversationState(
    status="active",
    consultation_step="red_flag_screening",
    chief_complaint=context.latest_user_message,
    basic_info=_extract_basic_info(
        context.user_profile_context,
        context.latest_user_message,
    ),
    transcript=[f"USER: {context.latest_user_message}"],
)
action = _build_red_flag_screening_action(state)
return self._return_pending_action(state, action)
```

---

### 第 1 步：红旗症状筛查 — `red_flag_screening`

固定多选题卡，不依赖 LLM 自由发挥。6 项高危信号 +「以上均无」。

| 代码位置                                                     | 作用             |
| ------------------------------------------------------------ | ---------------- |
| `RED_FLAG_OPTIONS` (L97-105)                                 | 6 项红旗选项常量 |
| `_build_red_flag_screening_action` (L1608-1626)              | 构造首卡         |
| `_handle_state_machine_question_card` flow_stage=`red_flag_screening` (L1049-1074) | 处理用户勾选     |

```1608:1626:app/services/clinic_service.py
def _build_red_flag_screening_action(state):
    return ClinicTurnAction(
        action_type="show_question_card",
        next_step="red_flag_screening",
        question_id="red_flag_screening",
        input_kind="multi_choice",
        options=list(RED_FLAG_OPTIONS),
        metadata={"flow_stage": "red_flag_screening"},
    )
```

---

### 第 2 步：急症风险确认 — `red_flag_notice`（条件分支）

**有红旗** → 调用 `run_clinic_red_flag_notice_agent` 生成风险告知卡；**无红旗** → 跳过，进入 `basic_info`。

| 代码位置                                     | 作用                           |
| -------------------------------------------- | ------------------------------ |
| `_build_red_flag_notice_action` (L1192-1237) | 调用 planner 红旗 agent        |
| `app/agents/clinic/planner.py` L34-95        | `clinic_red_flag_notice_agent` |
| `prompts/red_flag_notice.md`                 | 风险告知 prompt                |

用户确认「我已知晓风险，继续追问」后 → `basic_info`。

---

### 第 3 步：基础信息采集 — `basic_info`

采集：性别、年龄、发病时间、单/双眼（`BASIC_INFO_FIELDS` L106-111）。

| 代码位置                                                     | 作用                                    |
| ------------------------------------------------------------ | --------------------------------------- |
| `_extract_basic_info` / `_merge_basic_info_from_text` (L1672-1706) | 从文本自动提取                          |
| `_missing_basic_info_fields` (L1722-1723)                    | 检查缺失字段                            |
| `_build_basic_info_action` (L1726-1745)                      | 构造补全题卡                            |
| `_advance_state_machine` basic_info 分支 (L1259-1277)        | 缺失则出题卡，齐全则进 diagnostic_graph |

---

### 第 4 步：生成诊断推理图 — `diagnostic_graph`（首次进入）

调用 **诊断规划 agent** 生成候选病种 + 结构化诊断图。

| 代码位置                              | 作用                                                    |
| ------------------------------------- | ------------------------------------------------------- |
| `_plan_diagnostic_graph` (L1301-1351) | 调用 planner，失败则 fallback                           |
| `run_clinic_diagnostic_planner_agent` | `app/agents/clinic/planner.py` L98+                     |
| `prompts/diagnostic_planner.md`       | 规划 prompt                                             |
| `planner_disease_summary.json`        | 规划阶段疾病知识摘要                                    |
| `_apply_planner_output`               | 写入 `state.diagnostic_graph` / `current_graph_node_id` |

诊断图节点类型：
- `question` — 普通追问
- `refraction_material` — 索取验光资料
- `fundus_material` — 索取眼底图
- `terminal` — 终点，准备结束

---

### 第 5 步：按图推进 — 题卡 / 材料卡循环

核心驱动：`_action_from_current_graph_node` → 返回下一张 `ClinicTurnAction`。

```1921:1972:app/services/clinic_service.py
def _action_from_current_graph_node(state):
    node_type = str(node.get("node_type") or "")
    if node_type == "terminal":
        return _build_finish_action_from_state(state)
    if node_type == "refraction_material":
        return ClinicTurnAction(action_type="show_refraction_card", ...)
    if node_type == "fundus_material":
        return ClinicTurnAction(action_type="show_fundus_card", ...)
    # question 节点 → show_question_card
```

用户答题后图推进：
- 问题卡：`_advance_graph_after_card_answer` (L1981-2001) — 按选项 `next_node_id` 跳转
- 材料卡：`_advance_graph_after_material` (L2004-2010) — 按 `default_next_node_id` 跳转
- 然后再次 `_advance_state_machine` → 读取下一节点

---

### 第 6 步：验光资料采集与解读 — `refraction`（图节点触发）

用户提交验光材料卡后：

```1143:1174:app/services/clinic_service.py
# _handle_state_machine_material_card — refraction 分支
material_result = await self._run_refraction_material(submission, ...)
state.refraction_results.append(material_result)
```

`_default_refraction_material` (L1526+) 内部链路：
1. 电脑验光图片 → `run_refraction_ocr_agent` → `run_autorefraction_agent`
2. 主觉验光结构化数据 → `run_subjective_refraction_agent`
3. 结果写入 `state.refraction_results`

对应工具：`app/tools/refraction_material_card.py`

---

### 第 7 步：眼底图采集与解读 — `fundus`（图节点触发）

```1125:1142:app/services/clinic_service.py
# _handle_state_machine_material_card — fundus 分支
material_result = await self._run_fundus_material(submission, ...)
state.fundus_results.append(material_result)
```

`_default_fundus_material` (L1469+)：左右眼并发调用 `run_fundus_agent`，结果写入 `state.fundus_results`。

对应工具：`app/tools/fundus_material_card.py`

---

### 第 8 步：结束问诊并生成报告 — `finished`

图到达 `terminal` 节点或主动 `generate_report` 时触发 `_finish_state_machine_consultation`：

```1353:1396:app/services/clinic_service.py
async def _finish_state_machine_consultation(...):
    # 1. 构建报告结构 _build_report_sections_from_state
    # 2. 建议润色 _refine_report_advice_with_disease_context (advice_refinement agent)
    # 3. render_clinic_report_markdown → 专业版 Markdown
    # 4. _generate_parent_friendly_report → 家长版 Markdown
    state.status = "finished"
    state.consultation_step = "finished"
```

报告 agent 三段：

| Agent      | 文件                                    | Prompt                      |
| ---------- | --------------------------------------- | --------------------------- |
| 专业版报告 | `clinic_report_agent`                   | `report.md`                 |
| 建议润色   | `clinic_report_advice_refinement_agent` | `advice_refinement.md`      |
| 家长版     | `clinic_parent_friendly_report_agent`   | `parent_friendly_report.md` |

知识库：`detail_disease.enriched.json`（报告阶段）

渲染：`app/rendering/clinic.py`

---

## 五、题卡交互模型

所有 UI 指令统一为 `ClinicTurnAction`（`app/domain/clinic.py` L106-138）：

| action_type            | 用途     | 工具/构造                               |
| ---------------------- | -------- | --------------------------------------- |
| `show_question_card`   | 普通追问 | `app/tools/question_card.py`            |
| `show_refraction_card` | 验光资料 | `app/tools/refraction_material_card.py` |
| `show_fundus_card`     | 眼底图   | `app/tools/fundus_material_card.py`     |
| `finish_consultation`  | 结束问诊 | service 内部构造                        |

前端 `Clinic.vue` 根据 `pending_input` 渲染对应组件，提交后走 `submit_card` 闭环。

---

## 六、完整详细流程图

```mermaid
flowchart TD
    START(["用户进入 AI 问诊<br/>发送主诉文本"]) --> API

    subgraph API入口
        API["POST chat stream<br/>ChatAdapter._run_clinic_chat"]
    end

    API --> CHECK_STATE{会话状态?}
    CHECK_STATE -->|"无 active 状态"| SS["ClinicService.start_session()"]
    CHECK_STATE -->|"已有 active 状态"| CWM["continue_with_user_message()"]

    SS --> INIT["创建 ClinicConversationState<br/>step=red_flag_screening<br/>提取 chief_complaint + basic_info"]
    INIT --> RF_CARD["返回红旗筛查题卡<br/>_build_red_flag_screening_action"]

    RF_CARD --> USER_RF["用户提交红旗题卡<br/>submit_card"]
    USER_RF --> RF_JUDGE{勾选了<br/>危险症状?}

    RF_JUDGE -->|"是"| RF_NOTICE["step → red_flag_notice<br/>_build_red_flag_notice_action<br/>planner: red_flag_notice agent"]
    RF_NOTICE --> USER_ACK["用户确认：已知晓风险，继续追问"]
    USER_ACK --> BI

    RF_JUDGE -->|"否（以上均无）"| BI

    subgraph 基础信息采集 basic_info
        BI["step → basic_info<br/>_advance_state_machine"]
        BI --> BI_CHECK{gender/age/onset/eye_side<br/>是否齐全?}
        BI_CHECK -->|"缺失"| BI_CARD["返回基础信息题卡<br/>_build_basic_info_action"]
        BI_CARD --> USER_BI["用户提交基础信息"]
        USER_BI --> BI
        BI_CHECK -->|"齐全"| DG
    end

    subgraph 诊断推理图 diagnostic_graph
        DG["step → diagnostic_graph"]
        DG --> HAS_GRAPH{已有 diagnostic_graph?}
        HAS_GRAPH -->|"否"| PLAN["_plan_diagnostic_graph<br/>planner: diagnostic_planner agent<br/>→ candidate_diseases + graph"]
        PLAN --> APPLY["_apply_planner_output<br/>设置 current_graph_node_id"]
        HAS_GRAPH -->|"是"| APPLY
        APPLY --> READ_NODE["_action_from_current_graph_node"]

        READ_NODE --> NODE_TYPE{当前节点类型?}

        NODE_TYPE -->|"question"| Q_CARD["show_question_card<br/>单选/多选/自由文本"]
        NODE_TYPE -->|"refraction_material"| REF_CARD["show_refraction_card"]
        NODE_TYPE -->|"fundus_material"| FUND_CARD["show_fundus_card"]
        NODE_TYPE -->|"terminal"| FINISH

        Q_CARD --> USER_Q["用户提交答案<br/>submit_card"]
        USER_Q --> ADV_Q["_advance_graph_after_card_answer<br/>按选项跳转下一节点"]
        ADV_Q --> DG

        REF_CARD --> USER_REF["用户提交验光资料<br/>图片 / 散瞳状态 / 主觉数据"]
        USER_REF --> PROC_REF["_default_refraction_material<br/>OCR → autorefraction/subjective agent<br/>→ refraction_results"]
        PROC_REF --> ADV_REF["_advance_graph_after_material"]
        ADV_REF --> DG

        FUND_CARD --> USER_FUND["用户提交眼底图"]
        USER_FUND --> PROC_FUND["_default_fundus_material<br/>fundus agent → fundus_results"]
        PROC_FUND --> ADV_FUND["_advance_graph_after_material"]
        ADV_FUND --> DG
    end

    subgraph 报告生成 finished
        FINISH["_finish_state_machine_consultation<br/>finish_consultation"]
        FINISH --> BUILD["_build_report_sections_from_state<br/>ClinicReportSections"]
        BUILD --> REFINE["advice_refinement agent<br/>结合 detail_disease.enriched.json 润色建议"]
        REFINE --> RENDER_PRO["render_clinic_report_markdown<br/>专业版 Markdown"]
        RENDER_PRO --> PARENT["parent_friendly_report agent<br/>家长版 Markdown"]
        PARENT --> DONE(["status=finished<br/>返回报告给前端"])
    end

    CWM --> ADV_SM["_advance_state_machine<br/>推进当前阶段"]
    ADV_SM --> RF_CARD
    ADV_SM --> RF_NOTICE
    ADV_SM --> BI
    ADV_SM --> DG

    GEN_REPORT(["用户主动点「生成报告」"]) --> GR["ClinicService.generate_report()"]
    GR --> FINISH
```

---

## 七、旧路径说明（兼容）

若注入自定义 `run_loop`（测试或旧配置），则走 **loop agent 路径**：
- `start_session` 从 `chief_complaint` 起步
- 每轮调用 `clinic_loop_agent`（`app/agents/clinic/loop.py`）
- loop agent 通过 tool 返回 `ClinicTurnAction`，受 output guardrail 约束
- 阶段流转靠 `transition_rules.md` + `stage_*.md` prompt

**生产默认路径是新状态机**，文档与测试应以 `ClinicService._advance_state_machine` 为准。

---

## 八、关键文件索引

| 层级  | 文件                                          | 职责                         |
| ----- | --------------------------------------------- | ---------------------------- |
| 前端  | `web-frontend/src/components/tabs/Clinic.vue` | 题卡 UI、报告展示            |
| API   | `app/api/routes/chat.py`                      | HTTP 路由                    |
| API   | `app/api/services/chat_adapter.py`            | 会话管理、调用 ClinicService |
| 编排  | `app/services/clinic_service.py`              | **总状态机编排器**           |
| 领域  | `app/domain/clinic.py`                        | 状态、动作、阶段定义         |
| Agent | `app/agents/clinic/planner.py`                | 红旗告知 + 诊断图规划        |
| Agent | `app/agents/clinic/loop.py`                   | 旧路径 loop agent            |
| Agent | `app/agents/clinic/report.py`                 | 报告生成三 agent             |
| 工具  | `app/tools/question_card.py` 等               | 结构化题卡工具               |
| 渲染  | `app/rendering/clinic.py`                     | 报告 Markdown 渲染           |
| 测试  | `tests/services/test_clinic_service.py`       | 状态机行为验证               |

---

**一句话总结**：AI 问诊是一条固定状态机——红旗筛查 →（可选）急症确认 → 基础信息 → 诊断推理图驱动下的题卡/验光/眼底循环 → 专业版 + 家长版报告；`ClinicService` 是总编排，`planner` 负责规划，`report` 负责终局输出，API 层通过 `ChatAdapter` 桥接前端三种事件（文本、题卡提交、生成报告）。