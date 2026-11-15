#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
WorkBuddy 签到工具（国内版）· 图形界面版
════════════════════════════════════════════════════════════════
基于 L0NE-6/WorkBuddy-Daily 国内版脚本 + CustomTkinter 桌面 UI。

· 状态文件统一放 exe 同级 data\\ 目录（WORKBUDDY_STATE_DIR），
  避免单文件 exe 临时解压目录问题（RT 轮换结果不会丢）
· 签到/续期任务在独立子进程里跑（本 exe 的 worker 模式），
  与控制台版行为一致，日志流式回显到界面
· 数据目录默认在 exe 同级 data\\，可自定义：
    界面「设置」页更改，或 exe 旁放 data.ini（内容：DATA_DIR=D:\\WorkBuddyData）
· CLI:
    (无参数)                      打开图形界面
    auto                          无界面直接签到（任务计划用），日志写数据目录 logs\\
    worker --task daily|refresh   内部：由 GUI 调起，输出走 stdout
    selftest [签到|账号|设置|帮助] 开发：预填演示数据，用于界面检查
"""
import os
import sys
import re
import json
import time
import queue
import shutil
import threading
import subprocess

# ── 基准目录：打包后取 exe 所在目录；源码运行取本文件所在目录 ──
if getattr(sys, "frozen", False):
    BASE_DIR = os.path.dirname(os.path.abspath(sys.executable))
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))
    sys.path.insert(0, BASE_DIR)

DATA_INI = os.path.join(BASE_DIR, "data.ini")  # 数据目录指针文件（必须和 exe 放一起）
DATA_DIR = ""          # 由 resolve_data_dir() 填充（GUI/worker/auto 共用同一规则）
LOG_DIR = ""
TOKENS_FILE = ""
SETTINGS_FILE = ""
LAST_RUN_FILE = ""
DATA_DIR_WARNING = ""


def resolve_data_dir():
    """确定数据目录：环境变量 WORKBUDDY_STATE_DIR > data.ini > exe 同级 data\\"""
    global DATA_DIR, LOG_DIR, TOKENS_FILE, SETTINGS_FILE, LAST_RUN_FILE, DATA_DIR_WARNING
    custom = os.environ.get("WORKBUDDY_STATE_DIR", "").strip()
    if not custom:
        try:
            with open(DATA_INI, encoding="utf-8-sig") as f:
                for raw in f:
                    s = raw.strip()
                    if not s or s.startswith("#") or "=" not in s:
                        continue
                    k, _, v = s.partition("=")
                    if k.strip().upper() == "DATA_DIR" and v.strip():
                        custom = os.path.expandvars(v.strip().strip('"'))
                        break
        except OSError:
            pass
    target = custom or os.path.join(BASE_DIR, "data")
    if not os.path.isabs(target):
        target = os.path.join(BASE_DIR, target)
    DATA_DIR_WARNING = ""
    try:
        os.makedirs(target, exist_ok=True)
    except OSError as e:
        DATA_DIR_WARNING = "数据目录不可用（%s），已回退到默认位置" % str(e)[:40]
        target = os.path.join(BASE_DIR, "data")
        try:
            os.makedirs(target, exist_ok=True)
        except OSError:
            pass
    DATA_DIR = target
    LOG_DIR = os.path.join(target, "logs")
    TOKENS_FILE = os.path.join(target, "tokens.txt")
    SETTINGS_FILE = os.path.join(target, "settings.txt")
    LAST_RUN_FILE = os.path.join(target, "last_run.json")


resolve_data_dir()

APP_NAME = "WorkBuddy 签到工具"
APP_VER = "v2.1"

# ── 设计令牌（ui-ux-pro-max 设计系统：Flat / 深色 / 青色主色）──
C_BG = "#0F172A"          # 窗口底色
C_CARD = "#111827"        # 卡片
C_MUTED = "#1E293B"       # 次级面板
C_BORDER = "#334155"      # 描边
C_FG = "#F8FAFC"          # 主文字
C_FG_DIM = "#CBD5E1"      # 次级文字
C_PRIMARY = "#0D9488"     # 主色（青）
C_PRIMARY_HOVER = "#14B8A6"
C_ON_PRIMARY = "#000000"
C_ERROR = "#DC2626"
C_ERR_BG = "#7F1D1D"
C_ERR_FG = "#FEE2E2"
C_OK_FG = "#34D399"
C_WARN_FG = "#FBBF24"
C_LOG_FG = "#E2E8F0"
FONT = "Microsoft YaHei UI"

TOKENS_TEMPLATE = """# WorkBuddy 账号凭据（本文件由程序自动生成，可手工编辑）
# 每行一个账号，格式：手机号:AT:RT
# AT 可以留空：手机号::RT
# 多账号直接换行；# 开头的行是注释
# 没有凭据？用界面上的「添加账号」短信登录，成功后本文件会自动填好
"""

SETTINGS_TEMPLATE = """# 可选设置：KEY=VALUE，每行一条；不需要的行保持注释即可
# 推送示例（任选其一）：
# PUSHPLUS_TOKEN=你的token
# BARK_URL=https://api.day.app/你的key
# SERVERCHAN_SENDKEY=SCTxxxxxxxx
# 每次运行都推送还是仅失败时推送：always（默认）/ fail / off
# WORKBUDDY_NOTIFY=always
"""

MANAGED_SETTINGS = ("PUSHPLUS_TOKEN", "BARK_URL", "SERVERCHAN_SENDKEY", "WORKBUDDY_NOTIFY")

# settings.txt 允许的键（白名单，避免任意环境变量注入）
ALLOWED_SETTINGS = set(MANAGED_SETTINGS) | {
    "WXPUSHER_APP_TOKEN", "WXPUSHER_UID", "WECOM_WEBHOOK",
    "DINGTALK_WEBHOOK", "DINGTALK_SECRET",
    "WORKBUDDY_TASKS", "WORKBUDDY_SKIP_TASKS",
    "WORKBUDDY_MP_GAP", "WORKBUDDY_MAKEUP_MAX_PER_RUN", "WORKBUDDY_SIGN_RETRY",
}


# ══════════════════════════ 通用逻辑（GUI / CLI 共用） ══════════════════════════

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
        print("⚠️ 读取 tokens.txt 失败: %s" % e)
    if lines:
        os.environ["WORKBUDDY_REFRESH_TOKEN"] = "\n".join(lines)

    if not os.path.exists(SETTINGS_FILE):
        with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
            f.write(SETTINGS_TEMPLATE)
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
        print("⚠️ 读取 settings.txt 失败: %s" % e)
    return len(lines)


def read_token_lines():
    out = []
    try:
        with open(TOKENS_FILE, encoding="utf-8-sig") as f:
            for raw in f:
                s = raw.strip()
                if s and not s.startswith("#"):
                    out.append(s)
    except OSError:
        pass
    return out


def mask_phone(phone):
    return phone[:3] + "****" + phone[-4:] if len(phone) >= 8 else (phone or "未知名")


def upsert_token_line(phone, env_line):
    """tokens.txt 里同手机号覆盖、否则追加"""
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
    return replaced


def change_data_dir(new_dir, move_old):
    """切换数据目录并更新 data.ini；move_old 时迁移旧数据（冲突改名 .bak 不覆盖）"""
    new_dir = new_dir.strip().strip('"')
    if not new_dir:
        return False, "路径为空"
    if not os.path.isabs(new_dir):
        return False, "请选择绝对路径（例如 D:\\WorkBuddyData）"
    new_dir = os.path.normpath(os.path.expandvars(new_dir))
    old = DATA_DIR
    if new_dir.lower() == old.lower():
        return False, "和当前目录相同"
    try:
        os.makedirs(new_dir, exist_ok=True)
        probe = os.path.join(new_dir, ".wb-write-test")
        with open(probe, "w") as f:
            f.write("ok")
        os.remove(probe)
    except OSError as e:
        return False, "新目录不可写: %s" % str(e)[:60]

    try:
        with open(DATA_INI, "w", encoding="utf-8") as f:
            f.write("# WorkBuddy 签到工具 · 数据目录指针（本文件必须和 exe 放在一起）\n"
                    "# 支持任意盘符与环境变量（如 %USERPROFILE%），例如：\n"
                    "# DATA_DIR=D:\\WorkBuddyData\n"
                    "DATA_DIR=" + new_dir + "\n")
    except OSError as e:
        return False, "无法写入 data.ini（exe 所在目录只读？）: %s" % str(e)[:50]

    moved, conflict = 0, 0
    if move_old and os.path.isdir(old) and old.lower() != new_dir.lower():
        for name in os.listdir(old):
            src = os.path.join(old, name)
            dst = os.path.join(new_dir, name)
            try:
                if os.path.exists(dst):
                    shutil.move(src, dst + ".bak-" + time.strftime("%Y%m%d%H%M%S"))
                    conflict += 1
                else:
                    shutil.move(src, dst)
                moved += 1
            except (OSError, shutil.Error):
                pass
    resolve_data_dir()
    extra = "，同名冲突的旧文件已改名为 .bak" if conflict else ""
    return True, "已切换到 %s（迁移 %d 项%s）" % (DATA_DIR, moved, extra)


def save_last_run(ok, note):
    try:
        with open(LAST_RUN_FILE, "w", encoding="utf-8") as f:
            json.dump({"time": time.strftime("%Y-%m-%d %H:%M"),
                       "ok": bool(ok), "note": note[:80]}, f, ensure_ascii=False)
    except OSError:
        pass


def load_last_run():
    try:
        with open(LAST_RUN_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def run_task_inprocess(kind):
    """worker/auto 模式：在本进程内直接跑任务（stdout 已由调用方安排好）"""
    os.environ["WORKBUDDY_STATE_DIR"] = DATA_DIR
    load_env_from_files()
    if kind == "refresh":
        import workbuddy_daily as d
        sys.argv = ["WorkBuddyDaily", "--refresh"]
        d.main()
    else:
        import workbuddy_daily as d
        sys.argv = ["WorkBuddyDaily"]
        d.main()


def open_in_explorer(path):
    try:
        subprocess.Popen(["explorer", path])
    except OSError:
        pass


def open_text_file(path):
    try:
        os.startfile(path)  # noqa: 仅 Windows
    except OSError:
        pass


# ══════════════════════════ CLI：worker / auto 模式 ══════════════════════════

def cli_worker(kind):
    """子进程模式：任务输出走 stdout（GUI 用管道接），退出码即结果"""
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    try:
        run_task_inprocess(kind)
        sys.exit(0)
    except SystemExit as e:
        sys.exit(e.code if isinstance(e.code, int) else 0)
    except Exception as e:
        print("❌ 任务异常: %s" % str(e)[:200])
        sys.exit(1)


def cli_auto():
    """无界面自动签到（任务计划用）：日志写 data\\logs\\，退出码即结果"""
    os.makedirs(LOG_DIR, exist_ok=True)
    log_path = os.path.join(LOG_DIR, time.strftime("auto-%Y%m%d-%H%M%S.log"))
    with open(log_path, "w", encoding="utf-8") as logf:
        sys.stdout = sys.stderr = logf
        try:
            n = load_env_from_files()
            if n == 0:
                print("❌ 还没有配置任何账号，没法开始（请先双击 exe 用界面登录）")
                sys.exit(1)
            run_task_inprocess("daily")
            sys.exit(0)
        except SystemExit as e:
            sys.exit(e.code if isinstance(e.code, int) else 0)
        except Exception as e:
            print("❌ 任务异常: %s" % str(e)[:200])
            sys.exit(1)


# ══════════════════════════ 图形界面 ══════════════════════════

def run_gui(selftest_page=None):
    import customtkinter as ctk

    ctk.set_appearance_mode("dark")

    class QueueWriter:
        """把子进程 stdout 流接到 UI 队列"""
        def __init__(self, q):
            self.q = q

        def write(self, s):
            if s:
                self.q.put(s)

        def flush(self):
            pass

    class ChangeDirConfirm(ctk.CTkToplevel):
        """更改数据目录的确认弹窗：移动旧数据 / 留空开始 / 取消"""
        def __init__(self, master, new_dir, on_done):
            super().__init__(master)
            self.new_dir, self.on_done = new_dir, on_done
            self.title("更改数据目录")
            self.geometry("520x280")
            self.resizable(False, False)
            self.configure(fg_color=C_CARD)
            self.transient(master)
            self.after(120, self._grab)

            ctk.CTkLabel(self, text="更改数据目录",
                         font=ctk.CTkFont(family=FONT, size=16, weight="bold"),
                         text_color=C_FG).pack(padx=24, pady=(20, 4), anchor="w")
            ctk.CTkLabel(self, text="新目录：%s\n\n旧数据（凭据/配置/日志）要一起移过去吗？\n"
                                    "不移的话新目录会从空白开始（exe 旁旧目录保留不动）。" % new_dir,
                         wraplength=460, justify="left",
                         font=ctk.CTkFont(family=FONT, size=12),
                         text_color=C_FG_DIM).pack(padx=24, pady=(0, 14), anchor="w")
            row = ctk.CTkFrame(self, fg_color="transparent")
            row.pack(fill="x", padx=24, pady=(0, 16))
            self._btns = []
            b1 = ctk.CTkButton(row, text="移动旧数据并切换", height=40, corner_radius=10,
                               font=ctk.CTkFont(family=FONT, size=13, weight="bold"),
                               fg_color=C_PRIMARY, hover_color=C_PRIMARY_HOVER,
                               text_color=C_ON_PRIMARY, command=lambda: self._apply(True))
            b1.pack(side="left")
            b2 = ctk.CTkButton(row, text="切换（留空开始）", height=40, corner_radius=10,
                               font=ctk.CTkFont(family=FONT, size=13),
                               fg_color=C_MUTED, hover_color=C_BORDER, text_color=C_FG,
                               command=lambda: self._apply(False))
            b2.pack(side="left", padx=(10, 0))
            b3 = ctk.CTkButton(row, text="取消", height=40, width=80, corner_radius=10,
                               fg_color="transparent", border_width=1, border_color=C_BORDER,
                               hover_color=C_MUTED, text_color=C_FG_DIM,
                               command=self.destroy)
            b3.pack(side="right")
            self._btns = [b1, b2, b3]
            self.bind("<Escape>", lambda e: self.destroy())

        def _grab(self):
            try:
                self.grab_set()
            except Exception:
                pass

        def _apply(self, move):
            for b in self._btns:
                b.configure(state="disabled")
            work = lambda: change_data_dir(self.new_dir, move)

            def run():
                ok, msg = work()
                self.after(0, lambda: (self.on_done(msg, ok), self.destroy()))

            threading.Thread(target=run, daemon=True).start()

    class SmsDialog(ctk.CTkToplevel):
        """短信验证码登录弹窗"""
        def __init__(self, master, on_saved):
            super().__init__(master)
            self.on_saved = on_saved
            self._countdown = None
            self.title("添加账号 · 短信登录")
            self.geometry("420x330")
            self.resizable(False, False)
            self.configure(fg_color=C_CARD)
            self.transient(master)
            self.after(120, self._grab)

            pad = {"padx": 24, "pady": (8, 4), "anchor": "w"}
            ctk.CTkLabel(self, text="添加账号（短信验证码登录）",
                         font=ctk.CTkFont(family=FONT, size=16, weight="bold"),
                         text_color=C_FG).pack(padx=24, pady=(20, 2), anchor="w")
            ctk.CTkLabel(self, text="凭据保存到数据目录的 tokens.txt，同手机号自动覆盖",
                         font=ctk.CTkFont(family=FONT, size=12),
                         text_color=C_FG_DIM).pack(padx=24, pady=(0, 12), anchor="w")

            ctk.CTkLabel(self, text="手机号", font=ctk.CTkFont(family=FONT, size=12),
                         text_color=C_FG_DIM).pack(**pad)
            self.e_phone = ctk.CTkEntry(self, height=40, font=ctk.CTkFont(family=FONT, size=14),
                                        fg_color=C_MUTED, border_color=C_BORDER)
            self.e_phone.pack(fill="x", padx=24)

            row = ctk.CTkFrame(self, fg_color="transparent")
            row.pack(fill="x", padx=24, pady=(8, 0))
            row.grid_columnconfigure(0, weight=1)
            ctk.CTkLabel(row, text="短信验证码", font=ctk.CTkFont(family=FONT, size=12),
                         text_color=C_FG_DIM).grid(row=0, column=0, sticky="w")
            self.btn_send = ctk.CTkButton(row, text="发送验证码", width=120, height=34,
                                          fg_color=C_MUTED, hover_color=C_BORDER,
                                          text_color=C_FG, command=self.send_sms)
            self.btn_send.grid(row=1, column=1, sticky="e", pady=(4, 0), padx=(12, 0))
            self.e_code = ctk.CTkEntry(row, height=40, font=ctk.CTkFont(family=FONT, size=14),
                                       fg_color=C_MUTED, border_color=C_BORDER)
            self.e_code.grid(row=1, column=0, sticky="ew", pady=(4, 0))

            self.btn_login = ctk.CTkButton(self, text="登录并保存", height=42,
                                           font=ctk.CTkFont(family=FONT, size=14, weight="bold"),
                                           fg_color=C_PRIMARY, hover_color=C_PRIMARY_HOVER,
                                           text_color=C_ON_PRIMARY, command=self.do_login)
            self.btn_login.pack(fill="x", padx=24, pady=(16, 4))

            self.msg = ctk.CTkLabel(self, text="", justify="left",
                                    font=ctk.CTkFont(family=FONT, size=12), wraplength=360)
            self.msg.pack(fill="x", padx=24, pady=(2, 12))

            self.e_phone.bind("<Return>", lambda e: self.send_sms())
            self.e_code.bind("<Return>", lambda e: self.do_login())
            self.bind("<Escape>", lambda e: self.destroy())
            self.protocol("WM_DELETE_WINDOW", self.destroy)
            self.e_phone.focus_set()

        def _grab(self):
            try:
                self.grab_set()
            except Exception:
                pass

        def set_msg(self, text, ok=None):
            color = C_FG_DIM if ok is None else (C_OK_FG if ok else "#FCA5A5")
            self.msg.configure(text=text, text_color=color)

        def send_sms(self):
            phone = self.e_phone.get().strip()
            if not re.fullmatch(r"1\d{10}", phone):
                self.set_msg("⚠ 手机号格式不对：应是 11 位数字，例如 13812345678", ok=False)
                self.e_phone.focus_set()
                return
            self.set_msg("正在发送验证码…")
            self.btn_send.configure(state="disabled", text="发送中…")

            def work():
                import workbuddy_login as L
                ok, err = L.send_sms(phone)
                self.after(0, lambda: self._sms_sent(ok, err))

            threading.Thread(target=work, daemon=True).start()

        def _sms_sent(self, ok, err):
            if ok:
                self.set_msg("✅ 验证码已发送，请查收短信（几分钟内有效）", ok=True)
                self.e_code.focus_set()
                self._count_left = 60
                self.btn_send.configure(text="60s 后可重发")
                self._tick()
            else:
                self.set_msg("❌ 发送失败: %s" % (err or "未知错误"), ok=False)
                self.btn_send.configure(state="normal", text="发送验证码")

        def _tick(self):
            self._count_left -= 1
            if self._count_left <= 0:
                self.btn_send.configure(state="normal", text="发送验证码")
                return
            self.btn_send.configure(text="%ds 后可重发" % self._count_left)
            self.after(1000, self._tick)

        def do_login(self):
            phone = self.e_phone.get().strip()
            code = self.e_code.get().strip()
            if not re.fullmatch(r"1\d{10}", phone):
                self.set_msg("⚠ 手机号格式不对", ok=False)
                return
            if not code:
                self.set_msg("⚠ 请先输入收到的验证码", ok=False)
                self.e_code.focus_set()
                return
            self.btn_login.configure(state="disabled", text="登录中…")
            self.set_msg("正在登录…")

            def work():
                import workbuddy_login as L
                res = L.login(phone, code)
                if not res:
                    self.after(0, lambda: self._login_done(False, "登录失败：验证码可能过期或有误"))
                    return
                rt = res["refreshToken"]
                if not L.verify_rt(rt):
                    self.after(0, lambda: self._login_done(False, "刷新令牌验证未通过，登录结果不可靠"))
                    return
                env_line = "%s:%s:%s" % (phone, res["accessToken"], rt)
                self.after(0, lambda: self._login_done(True, env_line))

            threading.Thread(target=work, daemon=True).start()

        def _login_done(self, ok, result):
            self.btn_login.configure(state="normal", text="登录并保存")
            if not ok:
                self.set_msg("❌ " + result, ok=False)
                return
            replaced = upsert_token_line(self.e_phone.get().strip(), result)
            self.set_msg("✅ 登录成功，凭据已%s到 tokens.txt，可以开始签到了"
                         % ("更新" if replaced else "保存"), ok=True)
            self.after(1200, self.destroy)
            self.on_saved()

    class App(ctk.CTk):
        def __init__(self):
            super().__init__()
            self.title("%s %s" % (APP_NAME, APP_VER))
            self.geometry("960x640")
            self.minsize(860, 560)
            self.configure(fg_color=C_BG)
            self._running = False
            self._q = queue.Queue()
            self._spinner = 0
            self._pages = {}

            self.grid_columnconfigure(1, weight=1)
            self.grid_rowconfigure(0, weight=1)
            self._build_sidebar()

            self.container = ctk.CTkFrame(self, fg_color="transparent", corner_radius=0)
            self.container.grid(row=0, column=1, sticky="nsew", padx=(4, 20), pady=16)
            self.container.grid_rowconfigure(0, weight=1)
            self.container.grid_columnconfigure(0, weight=1)

            for name, builder in (("签到", self._page_signin), ("账号", self._page_accounts),
                                  ("设置", self._page_settings), ("帮助", self._page_help)):
                p = builder()
                self._pages[name] = p
            self.show_page(selftest_page or "签到")

            self.after(80, self._drain_queue)
            self._last = load_last_run()
            self._refresh_status()
            self.protocol("WM_DELETE_WINDOW", self._on_close)

        def _on_close(self):
            if self._running and getattr(self, "_proc", None) and self._proc.poll() is None:
                try:
                    self._proc.terminate()
                except Exception:
                    pass
            self.destroy()

        # ── 侧栏 ──
        def _build_sidebar(self):
            bar = ctk.CTkFrame(self, width=172, corner_radius=0, fg_color=C_CARD)
            bar.grid(row=0, column=0, sticky="nsw")
            bar.grid_propagate(False)
            ctk.CTkLabel(bar, text="WorkBuddy", font=ctk.CTkFont(family=FONT, size=20, weight="bold"),
                         text_color=C_FG).pack(padx=20, pady=(24, 0), anchor="w")
            ctk.CTkLabel(bar, text="签到工具 · 国内版 %s" % APP_VER,
                         font=ctk.CTkFont(family=FONT, size=11),
                         text_color=C_FG_DIM).pack(padx=20, pady=(0, 20), anchor="w")
            self._nav_btns = {}
            for name in ("签到", "账号", "设置", "帮助"):
                b = ctk.CTkButton(bar, text=name, height=42, corner_radius=8,
                                  font=ctk.CTkFont(family=FONT, size=14),
                                  anchor="w", fg_color="transparent",
                                  hover_color=C_MUTED, text_color=C_FG_DIM,
                                  command=lambda n=name: self.show_page(n))
                b.pack(fill="x", padx=12, pady=2)
                self._nav_btns[name] = b
            self._acc_label = ctk.CTkLabel(bar, text="", font=ctk.CTkFont(family=FONT, size=11),
                                           text_color=C_FG_DIM, justify="left")
            self._acc_label.pack(side="bottom", padx=20, pady=16, anchor="w")

        def show_page(self, name):
            for n, b in self._nav_btns.items():
                b.configure(fg_color=(C_PRIMARY if n == name else "transparent"),
                            text_color=(C_ON_PRIMARY if n == name else C_FG_DIM))
            self._pages[name].tkraise()
            if name == "账号":
                self._render_accounts()

        # ── 页面1：签到 ──
        def _page_signin(self):
            page = ctk.CTkFrame(self.container, fg_color="transparent", corner_radius=0)
            page.grid(row=0, column=0, sticky="nsew")
            page.grid_rowconfigure(1, weight=1)
            page.grid_columnconfigure(0, weight=1)

            top = ctk.CTkFrame(page, fg_color=C_CARD, corner_radius=10)
            top.grid(row=0, column=0, sticky="ew", pady=(0, 10))
            top.grid_columnconfigure(0, weight=1)
            self._status_main = ctk.CTkLabel(top, text="就绪",
                                             font=ctk.CTkFont(family=FONT, size=15, weight="bold"),
                                             text_color=C_FG, anchor="w")
            self._status_main.grid(row=0, column=0, sticky="w", padx=18, pady=(12, 2))
            self._status_sub = ctk.CTkLabel(top, text="",
                                            font=ctk.CTkFont(family=FONT, size=12),
                                            text_color=C_FG_DIM, anchor="w", justify="left")
            self._status_sub.grid(row=1, column=0, sticky="w", padx=18, pady=(0, 12))

            self._log = ctk.CTkTextbox(page, fg_color=C_BG, text_color=C_LOG_FG,
                                       font=ctk.CTkFont(family=FONT, size=12),
                                       corner_radius=10, border_width=1, border_color=C_BORDER,
                                       wrap="none", activate_scrollbars=True)
            self._log.grid(row=1, column=0, sticky="nsew", pady=(0, 10))
            for tag, color in (("err", "#FCA5A5"), ("warn", C_WARN_FG), ("ok", C_OK_FG)):
                self._log._textbox.tag_config(tag, foreground=color)

            btns = ctk.CTkFrame(page, fg_color="transparent")
            btns.grid(row=2, column=0, sticky="ew")
            btns.grid_columnconfigure(2, weight=1)
            self._btn_run = ctk.CTkButton(btns, text="立即签到", width=160, height=44,
                                          corner_radius=10, font=ctk.CTkFont(family=FONT, size=14, weight="bold"),
                                          fg_color=C_PRIMARY, hover_color=C_PRIMARY_HOVER,
                                          text_color=C_ON_PRIMARY, command=lambda: self.run_task("daily"))
            self._btn_run.grid(row=0, column=0, pady=2)
            self._btn_refresh = ctk.CTkButton(btns, text="仅续期 Token", width=140, height=44,
                                              corner_radius=10, font=ctk.CTkFont(family=FONT, size=13),
                                              fg_color=C_MUTED, hover_color=C_BORDER, text_color=C_FG,
                                              command=lambda: self.run_task("refresh"))
            self._btn_refresh.grid(row=0, column=1, padx=(10, 0), pady=2)
            ctk.CTkButton(btns, text="打开数据目录", width=120, height=44, corner_radius=10,
                          font=ctk.CTkFont(family=FONT, size=13),
                          fg_color="transparent", border_width=1, border_color=C_BORDER,
                          hover_color=C_MUTED, text_color=C_FG_DIM,
                          command=lambda: open_in_explorer(DATA_DIR)).grid(row=0, column=3, pady=2)
            return page

        def _append_log(self, text):
            start = self._log.index("end-1c")
            self._log.insert("end", text)
            end = self._log.index("end-1c")
            if "❌" in text or "失败" in text:
                tag = "err"
            elif "⚠" in text:
                tag = "warn"
            elif "✅" in text:
                tag = "ok"
            else:
                tag = None
            if tag:
                self._log._textbox.tag_add(tag, start, end)
            self._log.see("end")

        def _refresh_status(self):
            n = len(read_token_lines())
            if hasattr(self, "_datadir_label"):
                self._refresh_data_dir_ui()
            else:
                self._acc_label.configure(text="已配置账号：%d 个" % n)
            last = load_last_run()
            if self._running:
                self._status_main.configure(text="任务运行中…", text_color=C_WARN_FG)
                self._status_sub.configure(text="正在执行任务，日志见下方（完成后可关闭本窗口）")
            elif n == 0:
                self._status_main.configure(text="还没配置账号", text_color=C_FG)
                self._status_sub.configure(
                    text="去「账号」页用短信验证码登录一次即可，30 秒搞定；\n"
                         "之后 RT 令牌自动续期，无需重复登录。")
            else:
                self._status_main.configure(text="就绪 · 已配置 %d 个账号" % n, text_color=C_FG)
                if last:
                    mark = "✅ 上次%s成功" % last.get("note", "任务")
                    self._status_sub.configure(text="%s · %s" % (mark, last.get("time", "")))
                else:
                    self._status_sub.configure(text="点下方「立即签到」开始第一次任务")

        # ── 任务执行（子进程隔离） ──
        def run_task(self, kind):
            if self._running:
                return
            if len(read_token_lines()) == 0:
                self._append_log("❌ 还没有配置任何账号：请到「账号」页先短信登录\n")
                self.show_page("账号")
                return
            self._running = True
            self._btn_run.configure(state="disabled", text="运行中…")
            self._btn_refresh.configure(state="disabled")
            self._refresh_status()
            self._append_log("\n" + "─" * 62 + "\n▶ %s  %s\n" % (
                "仅续期 Token" if kind == "refresh" else "开始签到任务", time.strftime("%Y-%m-%d %H:%M:%S")))

            env = dict(os.environ)
            env["PYTHONUTF8"] = "1"
            if getattr(sys, "frozen", False):
                args = [sys.executable, "worker", "--task", kind]
            else:
                args = [sys.executable, os.path.abspath(__file__), "worker", "--task", kind]
            try:
                self._proc = subprocess.Popen(
                    args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    cwd=DATA_DIR, env=env,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            except OSError as e:
                self._append_log("❌ 无法启动任务进程: %s\n" % e)
                self._task_done(1)
                return
            threading.Thread(target=self._pump_proc, args=(kind,), daemon=True).start()

        def _pump_proc(self, kind):
            proc, chunk = self._proc, []
            for raw in iter(proc.stdout.readline, b""):
                try:
                    line = raw.decode("utf-8", "replace")
                except Exception:
                    line = raw.decode("gbk", "replace")
                chunk.append(line)
                self._q.put(line)
            code = proc.wait()
            text = "".join(chunk)
            ok = (code == 0)
            save_last_run(ok, "续期" if kind == "refresh" else "签到")
            try:
                os.makedirs(LOG_DIR, exist_ok=True)
                with open(os.path.join(
                        LOG_DIR, time.strftime("run-%Y%m%d.log")), "a", encoding="utf-8") as f:
                    f.write("\n[%s]\n%s" % (time.strftime("%Y-%m-%d %H:%M:%S"), text))
            except OSError:
                pass
            self._q.put("\n◆ 任务结束，退出码 %d%s\n" % (code, "" if ok else "（可查看上方日志排查）"))
            self._q.put(("__DONE__", ok))

        def _drain_queue(self):
            try:
                while True:
                    item = self._q.get_nowait()
                    if isinstance(item, tuple) and item[0] == "__DONE__":
                        self._task_done(item[1])
                    else:
                        self._append_log(item)
            except queue.Empty:
                pass
            if self._running:
                self._spinner = (self._spinner + 1) % len("⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏")
            self.after(80, self._drain_queue)

        def _task_done(self, ok):
            self._running = False
            self._btn_run.configure(state="normal", text="立即签到")
            self._btn_refresh.configure(state="normal")
            self._status_main.configure(text=("✅ 上次任务成功" if ok else "⚠ 上次任务未完成"),
                                        text_color=(C_OK_FG if ok else "#FCA5A5"))
            self._status_sub.configure(text="完成时间 %s（详情见上方日志）" % time.strftime("%H:%M:%S"))
            save_last_run(ok, "任务")
            self._refresh_status_lastnote(ok)

        def _refresh_status_lastnote(self, ok):
            last = load_last_run()
            if last:
                self._status_sub.configure(text="%s · %s" % (
                    "✅ 上次%s成功" % last.get("note", "任务"), last.get("time", "")))

        # ── 页面2：账号 ──
        def _page_accounts(self):
            page = ctk.CTkFrame(self.container, fg_color="transparent", corner_radius=0)
            page.grid(row=0, column=0, sticky="nsew")
            page.grid_rowconfigure(1, weight=1)
            page.grid_columnconfigure(0, weight=1)

            head = ctk.CTkFrame(page, fg_color="transparent")
            head.grid(row=0, column=0, sticky="ew", pady=(0, 10))
            head.grid_columnconfigure(0, weight=1)
            ctk.CTkLabel(head, text="账号管理",
                         font=ctk.CTkFont(family=FONT, size=18, weight="bold"),
                         text_color=C_FG).grid(row=0, column=0, sticky="w")
            ctk.CTkButton(head, text="＋ 添加账号（短信登录）", height=40, corner_radius=10,
                          font=ctk.CTkFont(family=FONT, size=13, weight="bold"),
                          fg_color=C_PRIMARY, hover_color=C_PRIMARY_HOVER,
                          text_color=C_ON_PRIMARY,
                          command=self.open_sms_dialog).grid(row=0, column=1)

            self._acc_list = ctk.CTkTextbox(page, fg_color=C_CARD, text_color=C_FG,
                                            font=ctk.CTkFont(family=FONT, size=13),
                                            corner_radius=10, border_width=1,
                                            border_color=C_BORDER, activate_scrollbars=True)
            self._acc_list.grid(row=1, column=0, sticky="nsew", pady=(0, 10))

            tips = ctk.CTkFrame(page, fg_color=C_MUTED, corner_radius=10)
            tips.grid(row=2, column=0, sticky="ew")
            ctk.CTkLabel(tips, justify="left", text_color=C_FG_DIM,
                         font=ctk.CTkFont(family=FONT, size=12),
                         text="· 每行一个账号，格式 手机号:AT:RT；RT 由程序自动轮换续期，理论上无需再次登录\n"
                              "· 需要手工修改时点「编辑凭据文件」，改完保存即可\n"
                              "· 手机号在界面上会打码显示，完整凭据只存在本机 tokens.txt").pack(
                padx=16, pady=10, anchor="w")
            row = ctk.CTkFrame(tips, fg_color="transparent")
            row.pack(fill="x", padx=16, pady=(0, 12))
            ctk.CTkButton(row, text="编辑凭据文件", height=34, corner_radius=8,
                          fg_color=C_MUTED, hover_color=C_BORDER, text_color=C_FG,
                          command=lambda: open_text_file(TOKENS_FILE)).pack(side="left")
            ctk.CTkButton(row, text="打开数据目录", height=34, corner_radius=8,
                          fg_color="transparent", border_width=1, border_color=C_BORDER,
                          hover_color=C_MUTED, text_color=C_FG_DIM,
                          command=lambda: open_in_explorer(DATA_DIR)).pack(side="left", padx=(10, 0))
            return page

        def _render_accounts(self):
            self._acc_list.configure(state="normal")
            self._acc_list.delete("1.0", "end")
            lines = read_token_lines()
            if not lines:
                self._acc_list.insert("end", "（还没有账号）\n\n点击右上角「＋ 添加账号」用短信验证码登录，\n"
                                             "成功后凭据自动保存，回「签到」页点「立即签到」即可。")
            else:
                self._acc_list.insert("end", "共 %d 个账号：\n\n" % len(lines))
                for i, line in enumerate(lines, 1):
                    parts = line.split(":", 2)
                    phone = parts[0] if parts else ""
                    has_rt = "RT ✓" if len(parts) >= 3 and parts[2] else ("RT ✓" if len(parts) == 2 else "仅 AT")
                    self._acc_list.insert("end", "  %d.  %s   （%s）\n" % (i, mask_phone(phone), has_rt))
            self._acc_list.configure(state="disabled")

        def open_sms_dialog(self):
            SmsDialog(self, on_saved=self._refresh_status)

        # ── 页面3：设置 ──
        def _page_settings(self):
            page = ctk.CTkFrame(self.container, fg_color="transparent", corner_radius=0)
            page.grid(row=0, column=0, sticky="nsew")
            page.grid_columnconfigure(0, weight=1)

            # ── 数据目录卡 ──
            dcard = ctk.CTkFrame(page, fg_color=C_CARD, corner_radius=10)
            dcard.grid(row=0, column=0, sticky="ew", pady=(0, 12))
            dcard.grid_columnconfigure(0, weight=1)
            head = ctk.CTkFrame(dcard, fg_color="transparent")
            head.grid(row=0, column=0, columnspan=2, sticky="ew", padx=18, pady=(14, 0))
            ctk.CTkLabel(head, text="数据目录", font=ctk.CTkFont(family=FONT, size=15, weight="bold"),
                         text_color=C_FG).pack(side="left")
            self._btn_dirc = ctk.CTkButton(head, text="更改…", width=100, height=34, corner_radius=8,
                                           font=ctk.CTkFont(family=FONT, size=12),
                                           fg_color=C_MUTED, hover_color=C_BORDER, text_color=C_FG,
                                           command=self._pick_data_dir)
            self._btn_dirc.pack(side="right")
            self._datadir_label = ctk.CTkLabel(dcard, text="", justify="left", anchor="w",
                                               wraplength=620, font=ctk.CTkFont(family=FONT, size=12),
                                               text_color=C_FG_DIM)
            self._datadir_label.grid(row=1, column=0, columnspan=2, sticky="w", padx=18, pady=(4, 0))
            ctk.CTkLabel(dcard, text="tokens、配置、日志都存在这里；可放任意盘符（如 D:\\WorkBuddyData）。"
                                     "切换时可选自动迁移旧数据，指针保存在 exe 旁 data.ini。",
                         justify="left", anchor="w", wraplength=620,
                         font=ctk.CTkFont(family=FONT, size=11),
                         text_color=C_FG_DIM).grid(row=2, column=0, columnspan=2, sticky="w",
                                                   padx=18, pady=(2, 14))

            ctk.CTkLabel(page, text="推送与通知（可选）",
                         font=ctk.CTkFont(family=FONT, size=18, weight="bold"),
                         text_color=C_FG).grid(row=1, column=0, sticky="w", pady=(4, 4))
            ctk.CTkLabel(page, text="填好并保存后，每次任务结束会把结果推送到你的手机；全都不填也完全不影响签到。",
                         font=ctk.CTkFont(family=FONT, size=12),
                         text_color=C_FG_DIM).grid(row=2, column=0, sticky="w", pady=(0, 12))

            card = ctk.CTkFrame(page, fg_color=C_CARD, corner_radius=10)
            card.grid(row=3, column=0, sticky="ew")
            card.grid_columnconfigure(1, weight=1)
            self._set_vars = {}
            rows = (("PUSHPLUS_TOKEN", "PushPlus Token", "pushplus.plus 的推送 token"),
                    ("BARK_URL", "Bark 地址", "https://api.day.app/你的key（iPhone）"),
                    ("SERVERCHAN_SENDKEY", "Server酱 SendKey", "sct.ftqq.com 的 SendKey"))
            for r, (key, label, hint) in enumerate(rows):
                ctk.CTkLabel(card, text=label, font=ctk.CTkFont(family=FONT, size=13),
                             text_color=C_FG, anchor="w").grid(row=r, column=0, sticky="w",
                                                               padx=(18, 12), pady=(14, 0))
                e = ctk.CTkEntry(card, height=38, fg_color=C_MUTED, border_color=C_BORDER,
                                 font=ctk.CTkFont(family=FONT, size=13),
                                 placeholder_text=hint)
                e.grid(row=r, column=1, sticky="ew", padx=18, pady=(14, 0))
                self._set_vars[key] = e
            ctk.CTkLabel(card, text="推送时机", font=ctk.CTkFont(family=FONT, size=13),
                         text_color=C_FG, anchor="w").grid(row=3, column=0, sticky="w",
                                                           padx=(18, 12), pady=(16, 0))
            self._notify_mode = ctk.CTkSegmentedButton(
                card, values=["always", "fail", "off"], height=36,
                font=ctk.CTkFont(family=FONT, size=12),
                selected_color=C_PRIMARY, selected_hover_color=C_PRIMARY_HOVER,
                unselected_color=C_MUTED, unselected_hover_color=C_BORDER,
                fg_color=C_MUTED, text_color=C_FG)
            self._notify_mode.set("always")
            self._notify_mode.grid(row=3, column=1, sticky="w", padx=18, pady=(16, 0))
            ctk.CTkLabel(card, text="always=每次都推  fail=仅失败时推  off=不推送",
                         font=ctk.CTkFont(family=FONT, size=11),
                         text_color=C_FG_DIM, anchor="w").grid(row=4, column=1, sticky="w",
                                                               padx=18, pady=(2, 6))
            foot = ctk.CTkFrame(card, fg_color="transparent")
            foot.grid(row=5, column=0, columnspan=2, sticky="ew", padx=18, pady=(10, 16))
            ctk.CTkButton(foot, text="保存设置", height=40, width=140, corner_radius=10,
                          font=ctk.CTkFont(family=FONT, size=13, weight="bold"),
                          fg_color=C_PRIMARY, hover_color=C_PRIMARY_HOVER,
                          text_color=C_ON_PRIMARY, command=self._save_settings).pack(side="left")
            ctk.CTkButton(foot, text="更多渠道（钉钉/企微等）编辑 settings.txt", height=40,
                          corner_radius=10, fg_color="transparent", border_width=1,
                          border_color=C_BORDER, hover_color=C_MUTED, text_color=C_FG_DIM,
                          command=lambda: open_text_file(SETTINGS_FILE)).pack(side="left", padx=(10, 0))

            self._settings_msg = ctk.CTkLabel(page, text="", text_color=C_OK_FG, justify="left",
                                              wraplength=620, font=ctk.CTkFont(family=FONT, size=12))
            self._settings_msg.grid(row=4, column=0, sticky="w", pady=(8, 0))
            self._load_settings()
            self._refresh_data_dir_ui()
            return page

        def _refresh_data_dir_ui(self):
            self._datadir_label.configure(
                text=("⚠ " + DATA_DIR_WARNING + "\n当前：" if DATA_DIR_WARNING else "当前：") + DATA_DIR,
                text_color=(C_WARN_FG if DATA_DIR_WARNING else C_FG_DIM))
            self._acc_label.configure(
                text="已配置账号：%d 个\n数据目录：\n%s" % (len(read_token_lines()), DATA_DIR))

        def _pick_data_dir(self):
            if self._running:
                self._settings_msg.configure(text="⚠ 任务运行中，等任务结束后再更改数据目录",
                                             text_color=C_WARN_FG)
                return
            from tkinter import filedialog
            init = DATA_DIR if os.path.isdir(DATA_DIR) else BASE_DIR
            chosen = filedialog.askdirectory(parent=self, title="选择数据目录",
                                             initialdir=init, mustexist=False)
            if not chosen:
                return
            ChangeDirConfirm(self, chosen, on_done=lambda msg, ok: self._settings_msg.configure(
                text=msg, text_color=(C_OK_FG if ok else "#FCA5A5")))

        def _load_settings(self):
            try:
                with open(SETTINGS_FILE, encoding="utf-8-sig") as f:
                    for raw in f:
                        s = raw.strip()
                        if not s or s.startswith("#") or "=" not in s:
                            continue
                        k, _, v = s.partition("=")
                        k, v = k.strip(), v.strip()
                        if k == "WORKBUDDY_NOTIFY" and v in ("always", "fail", "off"):
                            self._notify_mode.set(v)
                        elif k in self._set_vars and v:
                            self._set_vars[k].insert(0, v)
            except OSError:
                pass

        def _save_settings(self):
            updates = {k: e.get().strip() for k, e in self._set_vars.items()}
            updates["WORKBUDDY_NOTIFY"] = self._notify_mode.get()
            try:
                with open(SETTINGS_FILE, encoding="utf-8-sig") as f:
                    lines = f.readlines()
            except OSError:
                lines = []
            seen, out = set(), []
            for raw in lines:
                s = raw.strip()
                if s and not s.startswith("#") and "=" in s and s.partition("=")[0].strip() in updates:
                    k = s.partition("=")[0].strip()
                    if updates[k]:
                        out.append("%s=%s\n" % (k, updates[k]))
                    seen.add(k)
                else:
                    out.append(raw if raw.endswith("\n") else raw + "\n")
            for k, v in updates.items():
                if v and k not in seen:
                    out.append("%s=%s\n" % (k, v))
            with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
                f.writelines(out)
            self._settings_msg.configure(text="✅ 已保存到 settings.txt，下次运行生效", text_color=C_OK_FG)

        # ── 页面4：帮助 ──
        def _page_help(self):
            page = ctk.CTkFrame(self.container, fg_color="transparent", corner_radius=0)
            page.grid(row=0, column=0, sticky="nsew")
            page.grid_columnconfigure(0, weight=1)
            ctk.CTkLabel(page, text="帮助",
                         font=ctk.CTkFont(family=FONT, size=18, weight="bold"),
                         text_color=C_FG).grid(row=0, column=0, sticky="w", pady=(0, 10))
            card = ctk.CTkFrame(page, fg_color=C_CARD, corner_radius=10)
            card.grid(row=1, column=0, sticky="ew")
            ctk.CTkLabel(card, justify="left", text_color=C_FG_DIM,
                         font=ctk.CTkFont(family=FONT, size=13), wraplength=640,
                         text="1. 「账号」页 → 添加账号 → 短信验证码登录（只需一次）\n"
                              "2. 回「签到」页 → 立即签到\n"
                              "3. 想每天自动签到？Windows 任务计划程序里新建任务：\n"
                              "     程序填本 exe 完整路径，参数填 auto，每天定时运行\n"
                              "4. 数据默认存在 exe 旁 data\\ 目录；想放别的盘（如 D:\\WorkBuddyData），\n"
                              "     到「设置」页顶部更改即可，旧数据可自动迁移\n"
                              "5. 杀软报警是未签名程序的常见误报，加白名单即可").pack(
                padx=20, pady=16, anchor="w")
            row = ctk.CTkFrame(page, fg_color="transparent")
            row.grid(row=2, column=0, sticky="w", pady=(12, 0))
            ctk.CTkButton(row, text="打开完整使用说明", height=40, corner_radius=10,
                          fg_color=C_MUTED, hover_color=C_BORDER, text_color=C_FG,
                          command=lambda: open_text_file(os.path.join(BASE_DIR, "使用说明.txt"))
                          ).pack(side="left")
            ctk.CTkButton(row, text="打开数据目录", height=40, corner_radius=10,
                          fg_color="transparent", border_width=1, border_color=C_BORDER,
                          hover_color=C_MUTED, text_color=C_FG_DIM,
                          command=lambda: open_in_explorer(DATA_DIR)).pack(side="left", padx=(10, 0))
            return page

    app = App()
    if selftest_page:
        app.after(700, lambda: _selftest_inject(app, selftest_page))
    app.mainloop()


def _selftest_inject(app, page):
    """开发用：预填演示数据，便于截图检查界面"""
    if page == "签到":
        for line in ("📝 已自动生成 wb_refresh_tokens.json（1 个账号）\n",
                     "✅ [账号1] 签到成功 +30 积分\n",
                     "✅ [账号1] 云端任务 8/8 完成\n",
                     "⚠️ [账号1] 小程序任务跳过：超时\n",
                     "❌ [账号1] 补领失败: 今日名额已用完\n"):
            app._append_log(line)
        app._status_main.configure(text="✅ 上次签到成功", text_color=C_OK_FG)
        app._status_sub.configure(text="✅ 上次签到成功 · 2026-11-15 08:00")
    app.show_page(page)


# ══════════════════════════ 入口 ══════════════════════════

def main():
    argv = sys.argv[1:]
    mode = argv[0] if argv else ""
    if mode == "worker":
        task = "refresh" if "--task" in argv and argv[argv.index("--task") + 1] == "refresh" else "daily"
        cli_worker(task)
    elif mode == "auto":
        cli_auto()
    elif mode == "selftest":
        arg = argv[1] if len(argv) > 1 else None
        alias = {"signin": "签到", "accounts": "账号", "settings": "设置", "help": "帮助"}
        run_gui(alias.get(arg, arg))
    elif mode in ("", "--gui"):
        run_gui()
    else:
        run_gui()


if __name__ == "__main__":
    main()
