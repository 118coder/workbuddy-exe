# WorkBuddy 签到工具（Windows exe · GitHub Actions 云端构建）

基于开源项目 [L0NE-6/WorkBuddy-Daily](https://github.com/L0NE-6/WorkBuddy-Daily) 的**国内版**脚本
（`workbuddy_daily.py` + `workbuddy_login.py`），用 GitHub Actions（windows-latest + PyInstaller）
打包成双击即用的 Windows 单文件 exe。

- exe 产物：本仓库 **Actions → Build Windows EXE → Artifacts → WorkBuddyDaily-windows-x64**
- `launcher.py`：启动器（中文菜单 / 状态文件重定向到 exe 同级 `data\` / `tokens.txt` 账号管理 / 短信登录）
- 上游脚本 MIT License，见 `LICENSE`、`NOTICE.md`；仅供个人免费使用，禁止付费转卖

## 本仓库改动说明
- 未修改上游脚本任何逻辑；仅新增 `launcher.py` 与打包 workflow
- `launcher.py` 通过环境变量 `WORKBUDDY_STATE_DIR` 把令牌池等状态文件固定到 `data\`，
  解决 PyInstaller 单文件 exe 运行时 `__file__` 指向临时解压目录、token 轮换会丢的问题
