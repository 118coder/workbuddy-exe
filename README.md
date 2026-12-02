# WorkBuddy 签到工具（Windows GUI exe · 全自动同步 + 自更新）

基于开源项目 [L0NE-6/WorkBuddy-Daily](https://github.com/L0NE-6/WorkBuddy-Daily) 的**国内版**脚本
（`workbuddy_daily.py` + `workbuddy_login.py`），用 GitHub Actions（windows-latest + PyInstaller +
CustomTkinter）打包成双击即用的 Windows **图形界面**单文件 exe。

本仓库为**公开仓库**，只放代码和 exe，**不含任何用户凭据、手机号、日志或个人数据**。

## 自动闭环

1. `Sync Upstream`（每天北京时间 10:00，也可手动触发）拉取上游 `main` 的
   `workbuddy_daily.py` / `workbuddy_login.py` / `requirements.txt`，通过接口守卫后提交；
2. push 自动触发 `Build Windows EXE`：写入构建号 → PyInstaller 打包 → 冒烟测试 →
   生成 `version.json` → 上传 Artifact 并发布 Release；
3. exe 启动后静默检查一次更新；用户点「设置 → 检查更新 → 下载并重启更新」后，
   优先从 `dist` 分支的 raw 地址高速下载 exe，失败再退回 Release 资产接口；
   两路都校验 SHA256，然后生成 cmd 脚本等待旧进程退出 → 替换 → 重启。
   （已处理 PyInstaller 6.x 的 `PYINSTALLER_RESET_ENVIRONMENT` 兼容问题）

## 主要功能

- 四页 GUI：签到 / 账号 / 设置 / 帮助；**浏览器登录（推荐）** + 短信验证码登录兜底；运行日志流式回显
- 登录说明：浏览器登录走官方 external-link 授权（生成 state → 浏览器登录 → 轮询换 token），
  不使用短信接口，因此不会被短信风控（12154 login_risk_control_blocked）拦截；
  短信登录保留作兜底，命中风控时会提示改用浏览器登录或等 10~30 分钟
- CLI：`auto`=无界面定时签到（任务计划用）；`worker --task daily|refresh`=内部子进程模式
- 数据目录：默认 exe 旁 `data\`，可改到任意盘符（`data.ini` 只是指针，删掉不丢数据）
- 数据备份：设置页导出 zip / 导入到空目录并自动切换，换设备可接着用
- 自更新：只下载 exe，不上传任何本机数据

## 产物位置

- 最新 exe：本仓库 **Releases → 最新版本的 WorkBuddyDaily.exe**
- 每次构建的 Artifact：**Actions → Build Windows EXE → WorkBuddyDaily-windows-x64**
- 版本清单：Release 附件 `version.json`（含 build 号、SHA256、大小）

## 说明

- 上游脚本 MIT License，见 `LICENSE`、`NOTICE.md`；仅供个人免费使用，禁止付费转卖
- 备份 zip 里是**明文令牌**，请只放自己的设备，传输走安全渠道，用完删除
