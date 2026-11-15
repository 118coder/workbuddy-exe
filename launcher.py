#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
WorkBuddy 签到工具（国内版）启动器
════════════════════════════════════════════════════════════════
把 L0NE-6/WorkBuddy-Daily 的国内版脚本包成双击可用的 Windows exe：

· 所有状态文件统一放 exe 同级 data\\ 目录（WORKBUDDY_STATE_DIR），
  避免单文件 exe 的临时解压目录问题（token 轮换结果不会丢）
· 账号凭据放 data\\tokens.txt：每行一个 手机号:AT:RT，# 开头为注释
· 可选推送/开关配置放 data\\settings.txt：KEY=VALUE（白名单校验）
· 短信登录直接复用 workbuddy_login.py 的函数，登录成功后自动写入 tokens.txt
"""
import os
import sys

# ── 控制台 UTF-8：防止中文 Windows 的 GBK 控制台遇到 emoji 直接 UnicodeEncodeError ──
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# ── 基准目录：打包后取 exe 所在目录；源码运行取本文件所在目录 ──
if getattr(sys, "frozen", False):
    BASE_DIR = os.path.dirname(os.path.abspath(sys.executable))
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))
    # 源码模式：主脚本与本启动器同目录
    sys.path.insert(0, BASE_DIR)

DATA_DIR = os.path.join(BASE_DIR, "data")
os.makedirs(DATA_DIR, exist_ok=True)
# 必须在导入 workbuddy_daily 之前设置：主脚本在 import 时就锁定 STATE_DIR
os.environ["WORKBUDDY_STATE_DIR"] = DATA_DIR

TOKENS_FILE = os.path.join(DATA_DIR, "tokens.txt")
SETTINGS_FILE = os.path.join(DATA_DIR, "settings.txt")

TOKENS_TEMPLATE = """# WorkBuddy 账号凭据（本文件由 exe 自动生成，可手工编辑）
# 每行一个账号，格式：手机号:AT:RT
# AT 可以留空：手机号::RT
# 多账号直接换行；# 开头的行是注释；程序运行后 RT 会自动轮换并写回 data\\wb_refresh_tokens.json
# 没有凭据？在主菜单选 2 用短信验证码登录，成功后本文件会自动填好
"""

# settings.txt 允许的键（白名单，避免任意环境变量注入）
ALLOWED_SETTINGS = {
    # 推送渠道（选配）
    "PUSHPLUS_TOKEN", "BARK_URL", "WXPUSHER_APP_TOKEN", "WXPUSHER_UID",
    "WECOM_WEBHOOK", "DINGTALK_WEBHOOK", "DINGTALK_SECRET", "SERVERCHAN_SENDKEY",
    # 行为开关（选配）
    "WORKBUDDY_NOTIFY", "WORKBUDDY_TASKS", "WORKBUDDY_SKIP_TASKS",
    "WORKBUDDY_MP_GAP", "WORKBUDDY_MAKEUP_MAX_PER_RUN", "WORKBUDDY_SIGN_RETRY",
}


def log(msg):
    print(msg, flush=True)


def safe_input(prompt):
    """input() 的容错版：管道/EOF 时返回空串而不是抛异常"""
    try:
        return input(prompt).strip()
    except (EOFError, KeyboardInterrupt):
        return ""


def load_env_from_files():
    """tokens.txt → WORKBUDDY_REFRESH_TOKEN；settings.txt → 白名单环境变量"""
    if not os.path.exists(TOKENS_FILE):
        with open(TOKENS_FILE, "w", encoding="utf-8") as f:
            f.write(TOKENS_TEMPLATE)
    lines = []
    try:
        with open(TOKENS_FILE, encoding="utf-8-sig") as f:
            for raw in f:
                s = raw.strip()
                if s and not s.startswith("#"):
                    lines.append(s)
    except OSError as e:
        log("⚠️ 读取 tokens.txt 失败: %s" % e)
    if lines:
        os.environ["WORKBUDDY_REFRESH_TOKEN"] = "\n".join(lines)

    if not os.path.exists(SETTINGS_FILE):
        with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
            f.write("# 可选设置：KEY=VALUE，每行一条；不需要的行保持注释即可\n"
                    "# 推送示例（任选其一）：\n"
                    "# PUSHPLUS_TOKEN=你的token\n"
                    "# BARK_URL=https://api.day.app/你的key\n"
                    "# SERVERCHAN_SENDKEY=SCTxxxxxxxx\n"
                    "# 每次运行都推送还是仅失败时推送：always（默认）/ fail / off\n"
                    "# WORKBUDDY_NOTIFY=always\n")
    try:
        with open(SETTINGS_FILE, encoding="utf-8-sig") as f:
            for raw in f:
                s = raw.strip()
                if not s or s.startswith("#") or "=" not in s:
                    continue
                key, _, val = s.partition("=")
                key, val = key.strip(), val.strip()
                if key in ALLOWED_SETTINGS and val:
                    os.environ[key] = val
    except OSError as e:
        log("⚠️ 读取 settings.txt 失败: %s" % e)
    return len(lines)


def run_daily():
    import workbuddy_daily as d
    sys.argv = [sys.argv[0]]
    d.main()


def run_refresh_only():
    import workbuddy_daily as d
    sys.argv = [sys.argv[0], "--refresh"]
    d.main()


def run_sms_login():
    """短信验证码登录：复用 workbuddy_login 的函数，成功后自动写入 tokens.txt"""
    import workbuddy_login as L

    phone = safe_input("📱 请输入手机号: ")
    if not phone:
        log("❌ 手机号不能为空")
        return
    ok, _ = L.send_sms(phone)
    if not ok:
        log("❌ 验证码发送失败，请稍后重试")
        return
    code = safe_input("📱 请输入收到的验证码: ")
    if not code:
        log("❌ 验证码不能为空")
        return
    res = L.login(phone, code)
    if not res:
        log("❌ 登录失败")
        return

    at, rt = res["accessToken"], res["refreshToken"]
    j = L._jwt(at)
    exp = j.get("exp", 0)
    exp_str = time.strftime("%Y-%m-%d %H:%M", time.localtime(exp)) if exp else "?"
    log("✅ 身份: %s | AT 过期: %s" % (j.get("preferred_username", phone), exp_str))
    if L.verify_rt(rt):
        log("✅ 刷新令牌验证通过")

    # 写入/更新 tokens.txt（同手机号则覆盖旧行）
    env_line = "%s:%s:%s" % (phone, at, rt)
    existing = []
    if os.path.exists(TOKENS_FILE):
        try:
            with open(TOKENS_FILE, encoding="utf-8-sig") as f:
                existing = f.readlines()
        except OSError:
            existing = []
    kept, replaced = [], False
    for raw in existing:
        s = raw.strip()
        if s and not s.startswith("#") and s.split(":", 1)[0] == phone:
            kept.append(env_line + "\n")
            replaced = True
        else:
            kept.append(raw if raw.endswith("\n") else raw + "\n")
    if not replaced:
        if kept and not kept[-1].endswith("\n"):
            kept[-1] += "\n"
        kept.append(env_line + "\n")
    with open(TOKENS_FILE, "w", encoding="utf-8") as f:
        f.writelines(kept)
    log("📁 凭据已%s: %s" % ("更新" if replaced else "保存", TOKENS_FILE))
    log("💡 回主菜单选 1 即可开始签到")


def open_data_dir():
    try:
        os.startfile(DATA_DIR)  # noqa: 仅 Windows
    except Exception as e:
        log("无法打开目录: %s\n数据目录位置: %s" % (e, DATA_DIR))


def show_help():
    log("""
📖 常见问题
  · 第一次用？→ 主菜单选 2，短信登录后会自动保存凭据，然后选 1 开始签到
  · data\\tokens.txt      存账号凭据（手机号:AT:RT，多账号换行）
  · data\\settings.txt    存推送配置（PushPlus/Bark/Server酱 等，选配）
  · data\\wb_refresh_tokens.json   程序自动维护的令牌池（RT 会自动轮换，勿手动改）
  · 想定时自动签到？Windows 任务计划程序里加一条：
      程序: <exe完整路径>   参数: auto   （启动即签到，免菜单直达）
  · 杀毒软件报毒？PyInstaller 打包的未签名程序常见误报，加白名单即可
""")


def main():
    auto = len(sys.argv) > 1 and sys.argv[1] == "auto"
    n = load_env_from_files()
    log("╔══════════════════════════════════════════╗")
    log("║  🌱 WorkBuddy 签到工具（国内版）          ║")
    log("╚══════════════════════════════════════════╝")
    log("📁 数据目录: %s" % DATA_DIR)
    log("👥 已配置账号: %d 个%s" % (n, "" if n else "（尚未配置，请先选 2 登录）"))

    if auto:
        choice = "1"
    else:
        log("──────────────────────────────────────────")
        log("  1. 立即运行签到任务")
        log("  2. 短信验证码登录（新增/更新账号）")
        log("  3. 仅续期 Token（不跑任务）")
        log("  4. 打开数据目录（tokens/settings）")
        log("  5. 使用帮助")
        log("  0. 退出")
        choice = safe_input("请选择: ") or "0"

    try:
        if choice in ("1", "3") and n == 0:
            log("")
            log("❌ 还没有配置任何账号，没法开始")
            log("   👉 回到主菜单选 2，用短信验证码登录，成功后自动保存凭据")
            log("      （或手工编辑 data\\tokens.txt，每行一个：手机号:AT:RT）")
        elif choice == "1":
            log("")
            run_daily()
        elif choice == "2":
            log("")
            run_sms_login()
        elif choice == "3":
            log("")
            run_refresh_only()
        elif choice == "4":
            open_data_dir()
        elif choice == "5":
            show_help()
        else:
            log("再见 👋")
    except SystemExit as e:
        if e.code not in (0, None):
            log("(任务以退出码 %s 结束)" % e.code)
    except KeyboardInterrupt:
        log("\n已中断")
    log("")
    if not auto:
        safe_input("按回车键关闭窗口...")


if __name__ == "__main__":
    main()
