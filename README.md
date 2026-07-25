# PMAGENT 自动化测试

这是 PMAGENT 的自动化测试项目。它会用 Playwright 打开远程前端页面，像普通用户一样在“统一入口”和“AI 诊室”中输入文字、上传测试图片、点击题卡，也会通过远程前端同源 `/api/...` 代理对后端 API 合同做轻量请求校验，并生成 HTML 测试报告。

本项目不读取数据库，也不导入 PMAGENT 代码；当前只测试远程部署 `http://47.102.112.10:6006/`。前端测试目标由 `automation_test_config.yaml` 里的 `environment.base_url` 决定，API 合同测试目标由 `environment.api_base_url` 决定，两者默认都指向远程 6006：

```yaml
environment:
  base_url: http://47.102.112.10:6006/
  api_base_url: http://47.102.112.10:6006/
```

## 准备远程目标

运行测试前，请确认浏览器可以打开 `http://47.102.112.10:6006/`，并且 `GET http://47.102.112.10:6006/api/v1/logs/summary` 能返回 JSON。远程 6006 是前端入口，API 通过同源 `/api/...` 代理访问；不要把 `api_base_url` 改成本地 `6008`。

当前远程 `/health` 和 `/openapi.json` 不作为必测健康检查：它们会落到前端页面或不可用路径。自动化可用 `/api/v1/logs/summary` 或轻量 `/api/v1/chat/conversations?limit=1` 做远程 API 预检。

## 安装环境依赖

本项目使用 Conda 环境 `PMAGENT_test`。最简单的方式是不手动安装，直接运行：

```bash
python run_tests.py
```

启动脚本会自动：

- 查找 Conda。
- 创建或更新 `PMAGENT_test` 环境。
- 安装 `requirements.txt` 中的 Python 依赖。
- 安装 Playwright 使用的 Microsoft Edge 浏览器驱动资源。
- 切换到 `PMAGENT_test` 后执行测试。

如果想手动安装，也可以执行：

```bash
conda env create -f environment.yml
conda activate PMAGENT_test
python -m pip install -r requirements.txt
python -m playwright install msedge
```

依赖变更后可更新环境：

```bash
conda env update -n PMAGENT_test -f environment.yml --prune
python -m pip install -r requirements.txt
```

## 运行测试

在 `自动测试PMAGENT` 目录执行：

```bash
python run_tests.py
```

运行完成后会在 `output/<运行时间>/summary.html` 生成总览报告，并在 `output/<运行时间>/cases/` 下为每个已执行 case 生成输入输出详情页。能捕获 `conversation_id` 的 case 会在总览中给出历史搜索链接；不能捕获 ID 的 case（例如纯 API smoke）可点击“输入输出”查看本次请求、响应和断言。

## 常用配置

运行范围和路径都在 `automation_test_config.yaml` 中调整。程序只读取这里的路径配置：静态用例目录使用 `cases_root`，测试图片和文本资源使用 `data.testsets.*.samples`，报告目录使用 `reporting.output_root`。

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

测试资源路径也在 `automation_test_config.yaml` 中配置。case 只在 `required_assets`、`steps[].images` 或文本占位符里写自己需要的类别资源键，例如 `散瞳电脑验光`、`非散瞳电脑验光`、`眼底图` 或 `非眼科图片`；程序按 `data.testsets.*.samples` 中每类配置的 `path` 和 `count` 抽样。缺少资源的用例会被标记为 `SKIPPED`，不会影响其他用例执行。

开发者维护说明见 [项目说明.md](项目说明.md)；每个测试 case 的含义见对应 `cases/` 一级模块目录下的 `测试方案.md`。
