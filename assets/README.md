# 测试资产

测试资产不随公开代码提供。当前本地目录中的验光资料、OCR 结果、报告文本和图片来自真实测试样本，包含姓名、门诊信息、唯一标识和检查结果，禁止提交到公开仓库，也不要直接上传到第三方文件服务。

请使用已获得授权且完成脱敏的本地测试资产，放入以下位置，或修改 `automation_test_config.yaml` 中的路径：

- `refraction_testset/散瞳电脑验光/<样本目录>/image.jpeg`
- `refraction_testset/非散瞳电脑验光/<样本目录>/image.jpeg`
- `refraction_testset/主觉验光/<样本目录>/report_input.json`
- `fundus_testest/iamges/*.png`
- `other/*.png`

缺少所需资源的用例会在报告中标为 `SKIPPED`，其余用例继续执行。实际上传文件会复制到当次输出目录并记录 SHA-256。

项目根目录的 `.gitignore` 会忽略 `assets/` 下除本说明文件外的所有内容。提交前请使用 `git status --ignored` 检查，确认测试资产、报告和运行时文件没有进入提交范围。
