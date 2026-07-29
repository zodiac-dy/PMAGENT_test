# PMAGENT 自动化测试

这是 PMAGENT 的自动化测试项目。它会用 Playwright 打开本地前端页面，像普通用户一样在“统一入口”和“AI 诊室”中输入文字、上传测试图片、点击题卡，也会通过前端同源 `/api/...` 代理对后端 API 合同做轻量请求校验，并生成 HTML 测试报告。

本项目不读取数据库，也不导入 PMAGENT 代码。测试目标由 `automation_test_config.yaml` 的 `environment.target` 开关选择，支持 `local` 和 `remote`：

```yaml
environment:
  target: local  # 改为 remote 即测试远端
  targets:
    local:
      base_url: http://127.0.0.1:6006/
      api_base_url: http://127.0.0.1:6006/
    remote:
      base_url: http://47.102.112.10:6006/
      api_base_url: http://47.102.112.10:6006/
```

## 准备测试目标

当 `environment.target: local` 时，先启动 PMAGENT 后端 6008 和前端 6006，再确认本地前端和 `/api/v1/logs/overview` 可访问。`remote` 模式直接访问配置中的远端 6006；两种模式都通过前端入口访问 API，不要把 `api_base_url` 改成本地后端 6008。

`/openapi.json` 不作为业务合同。自动化使用 `/health`、`/api/v1/logs/overview` 或轻量 `/api/v1/chat/conversations?limit=1` 对选中目标做 API 预检。

## 运行环境

本项目支持两种 Python 环境。默认的一键测试脚本 `run_tests.py` 使用同级 `PMAGENT/.venv`；如果需要使用原来的 Conda 环境，请按下面的 Conda 方式直接启动测试框架。

### 复用 PMAGENT 环境（默认）

先在 PMAGENT 目录同步依赖并安装 Playwright 管理的 Chromium：

```bash
cd ../PMAGENT
uv sync
PLAYWRIGHT_BROWSERS_PATH="$PWD/.cache/playwright" \
  .venv/bin/python -m playwright install chromium
```

返回自动测试目录后直接运行：

```bash
python run_tests.py
```

启动脚本会按相对路径 `../PMAGENT/.venv/bin/python` 重新执行自身，并设置 `PLAYWRIGHT_BROWSERS_PATH=../PMAGENT/.cache/playwright`。

`automation_test_config.yaml` 使用 Playwright 自带 Chromium 的无头模式，不要求本机安装 Edge。服务器环境如果缺少 Chromium 系统动态库，需要管理员预先补齐系统依赖。

### 原 Conda 环境

创建并激活原来的 `PMAGENT_test` 环境，然后安装自动测试依赖和 Chromium：

```bash
conda env create -f environment.yml
conda activate PMAGENT_test
python -m pip install -r requirements.txt
python -m playwright install chromium
```

如果环境已经存在，可改用：

```bash
conda env update -n PMAGENT_test -f environment.yml --prune
conda activate PMAGENT_test
python -m pip install -r requirements.txt
python -m playwright install chromium
```

激活 Conda 环境后，从自动测试目录直接调用测试框架：

```bash
python -m framework.cli
```

`run_tests.py` 会固定检查并复用 `../PMAGENT/.venv`，因此在 Conda 环境中运行它仍会切换到 PMAGENT 环境，不用于选择 Conda 环境。

## 运行测试

在 `自动测试PMAGENT` 目录执行：

```bash
NO_PROXY=127.0.0.1,localhost no_proxy=127.0.0.1,localhost \
  ../PMAGENT/.venv/bin/python run_tests.py
```

本地目标需要绕过系统 HTTP 代理，否则 Python 访问 `127.0.0.1:6006` 可能收到代理返回的 `502`；远端目标不需要设置 `NO_PROXY`。

运行完成后会在 `output/<运行时间>/summary.html` 生成总览报告，并在 `output/<运行时间>/cases/` 下为每个已执行 case 生成输入输出详情页。能捕获 `conversation_id` 的 case 会在总览中给出历史搜索链接；不能捕获 ID 的 case（例如纯 API smoke）可点击“输入输出”查看本次请求、响应和断言。

## 常用配置

运行目标、范围和路径都在 `automation_test_config.yaml` 中调整。`environment.target` 选择本地或远端 profile；程序只读取这里的路径配置：静态用例目录使用 `cases_root`，测试图片和文本资源使用 `data.testsets.*.samples`，报告目录使用 `reporting.output_root`。

执行全部启用用例：

```yaml
selection:
  mode: all
```

只执行指定用例：

```yaml
selection:
  mode: selected
  modules: []
  cases: [UE-001]
  exclude_modules: []
  exclude_cases: []
```

测试资源路径也在 `automation_test_config.yaml` 中配置。case 只在 `required_assets`、`steps[].images`、`steps[].multipart_file.asset` 或文本占位符里写自己需要的类别资源键，例如 `散瞳电脑验光`、`非散瞳电脑验光`、`眼底图` 或 `非眼科图片`；程序按 `data.testsets.*.samples` 中每类配置的 `path` 和 `count` 抽样。缺少资源的用例会被标记为 `SKIPPED`，不会影响其他用例执行。

### 数据库专用用例

`API-007` 覆盖患者中心和资产上传的数据库模式合同。它默认跳过；仅在本地开发数据库已就绪时，才在配置中显式打开：

```yaml
database_testing:
  enabled: true
  development_profile: family-a-parent-1
```

框架会为该用例添加 `X-PMagent-Dev-Profile` 请求头。该用例只读取数据或发送会在持久化前被拒绝的非法请求，不创建患者、资产、长期记忆或分析任务；不要对公网或生产目标启用此开关。

开发者维护说明见 [项目说明.md](项目说明.md)；每个测试 case 的含义见对应 `cases/` 一级模块目录下的 `测试方案.md`。
