# WorkBuddy 签到工具（Windows GUI exe · GitHub Actions 云端构建）

基于开源项目 [L0NE-6/WorkBuddy-Daily](https://github.com/L0NE-6/WorkBuddy-Daily) 的**国内版**脚本
（`workbuddy_daily.py` + `workbuddy_login.py`），用 GitHub Actions（windows-latest + PyInstaller +
CustomTkinter）打包成双击即用的 Windows **图形界面**单文件 exe。

- exe 产物：本仓库 **Actions → Build Windows EXE → Artifacts → WorkBuddyDaily-windows-x64**
- `launcher.py`：GUI 启动器（签到/账号/设置/帮助 四页 + 短信登录弹窗 + 运行日志回显）
- CLI 子命令：`auto`=无界面定时签到（日志在 data\logs\）；`worker --task daily|refresh`=内部子进程模式
- 上游脚本 MIT License，见 `LICENSE`、`NOTICE.md`；仅供个人免费使用，禁止付费转卖

## 本仓库改动说明
- 未修改上游脚本任何逻辑；仅新增 `launcher.py` 与打包 workflow
- `launcher.py` 通过环境变量 `WORKBUDDY_STATE_DIR` 把令牌池等状态文件固定到 `data\`，
  解决 PyInstaller 单文件 exe 运行时 `__file__` 指向临时解压目录、token 轮换会丢的问题
- 签到任务在独立子进程（worker 模式）中执行并流式回显日志，避免模块级状态在重复运行时污染

