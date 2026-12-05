# CoinFlow 项目协作规则

Cursor、Codex 和 OpenCode 都从仓库根目录接手。开始时阅读 [README.md](README.md) 和 [HANDOFF.md](HANDOFF.md)，检查 `git status --short --branch` 与 `git log -5 --oneline`，确认当前任务、分支及未提交修改。用户当前的任务要求优先于交接记录。

## 项目入口

- `scripts/droidfleet_gui.py` 是 Windows 控制台。四个应用的命令行入口在 `scripts/`，任务状态机在 `droidfleet/apps/`。
- `droidfleet/device.py`、`ocr.py`、`human.py` 和 `tasklist.py` 提供设备连接、OCR、触控及任务列表识别。应用规则和安全拦截配置见 [rules/README.md](rules/README.md)。
- `droidfleet/earnings.py` 管理金币收益记录。实时日志和收益数据库按本机配置写入，默认位于 `logs/`。

## 真机操作和结算

- 运行真机任务前确认目标设备和前台 App。按已知任务入口操作，只点击当前画面中已核实的控件，使用 `HumanProfile` 在控件内部选择非中心落点。同一台手机同一时间只交给一个任务进程操作。
- 保留安全拦截，跳过信用卡、银行卡、支付、验证码及其他敏感操作。ADB 恢复后先重读页面，避免重放领取等可能已执行的输入。
- 需要按 100 金币判断续看时，使用实际弹窗中当前这一次的报价。福利页任务卡的预估金额不能用来跳过任务。
- 结算时按实际页面或任务进度复核，并读取任务前后余额。应用报错且缺少到账证据时记录未确认，避免把倒计时归零或任务面板状态直接当成金币到账。

## 验证和交接

- 使用同一 Python 环境安装 `requirements-dev.txt`。提交前运行 `python -m pytest -q`、`python -m droidfleet.rules validate` 和 `git diff --check`。真机结果、截图回放和模拟测试分别记录。
- 同一任务换工具时沿用当前分支。交出前更新 `HANDOFF.md`，写清已改内容、验证结果、剩余问题与下一步。用 Git 提交保留可接手的检查点，按用户授权推送。
- `.env`、日志、截图、收益数据库、设备串号、配对码和工具凭证保留在本机。需要共享复现信息时使用脱敏摘要或合成用例。
