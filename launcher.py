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
    browserlogin [超时秒数]        命令行浏览器登录（打开浏览器，登录后自动写 tokens.txt）
    sendcode <手机号>              命令行发短信验证码（结果写数据目录 logs 下的 cli-*.log）
    login <手机号> <验证码>        命令行登录并写入 tokens.txt（结果同上看日志）
    selftest [签到|账号|设置|帮助] 开发：预填演示数据，用于界面检查
"""
import os
import sys
import re
import json
import time
import base64
import queue
import shutil
import threading
import subprocess
import hashlib
import zipfile
import urllib.request
from collections import deque


# ══════════════════════════ 标准输出兜底（必须最早执行）══════════════════════════
# --noconsole 打包后 sys.stdout / sys.stderr 是 None，任何 print() 都会抛
# AttributeError。上游 workbuddy_login.py / workbuddy_daily.py 全程用 print 报进度，
# 因此不兜住就会出现「点发送验证码没反应」「登录失败但没有原因」。
OUTPUT_TAIL = deque(maxlen=60)


class _TailWriter:
    """吞掉输出但保留最近若干行，便于把真实错误显示到界面上"""

    def __init__(self, echo=None):
        self._buf = ""
        self._echo = echo

    def write(self, s):
        if not isinstance(s, str):
            s = str(s)
        if self._echo is not None:
            try:
                self._echo.write(s)
            except Exception:
                pass
        self._buf += s
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            if line.strip():
                OUTPUT_TAIL.append(line.strip())
        return len(s)

    def flush(self):
        if self._buf.strip():
            OUTPUT_TAIL.append(self._buf.strip())
        self._buf = ""
        if self._echo is not None:
            try:
                self._echo.flush()
            except Exception:
                pass

    def isatty(self):
        return False

    def fileno(self):
        raise OSError("no fileno")

    def reconfigure(self, **kwargs):
        pass


def _ensure_std_streams():
    """窗口模式下把 stdout/stderr 换成安全写入器；控制台模式保留原样"""
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name, None)
        if stream is None:
            setattr(sys, name, _TailWriter())
        elif not hasattr(stream, "write"):
            setattr(sys, name, _TailWriter())


_ensure_std_streams()


def last_output_error():
    """从输出尾巴里挑出最近一条错误/警告，用于界面提示"""
    for line in reversed(list(OUTPUT_TAIL)):
        text = line.strip()
        if "❌" in text or "⛔" in text or "⚠️" in text or "⚠" in text:
            return re.sub(r"^[^\w\u4e00-\u9fff（(]+", "", text).strip()[:160]
    return ""


def clear_output_tail():
    OUTPUT_TAIL.clear()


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
APP_VER = "v2.3"
APP_BUILD = 0          # 云端编译时由 CI 替换成 github.run_number；本机源码恒为 0
SELFTEST_LOGIN_PHONE = ""   # 开发用：非空时启动即自动打开登录弹窗并点发送
SELFTEST_DIALOG = False     # 开发用：只打开登录弹窗，不发短信（截图检查用）
SELFTEST_BROWSER = False    # 开发用：打开登录弹窗并自动点「用浏览器登录」
UPDATE_REPO = "118coder/workbuddy-exe"
UPDATE_API = "https://api.github.com/repos/%s/releases/latest" % UPDATE_REPO
EXPORT_FORMAT = "workbuddy-data"
EXPORT_VERSION = 1


# ══════════════════════════ 登录诊断日志 ══════════════════════════
# 界面登录失败时过去不留任何痕迹，无法定位。这里把每次登录的完整过程
# （含服务端原文错误）追加写入 data\logs\login.log，出问题直接看这个文件。
LOGIN_LOG = os.path.join(LOG_DIR, "login.log")


def log_login_event(tag, extra_lines=None, masked_phone=""):
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        with open(LOGIN_LOG, "a", encoding="utf-8") as f:
            f.write("\n===== %s | %s | build %s | %s =====\n"
                    % (time.strftime("%Y-%m-%d %H:%M:%S"), tag, APP_BUILD or "src", masked_phone))
            for line in (extra_lines or []):
                f.write(line.rstrip() + "\n")
    except Exception:
        pass


def mask_phone(phone):
    p = str(phone or "")
    return p[:3] + "****" + p[-2:] if len(p) >= 8 else "****"


def startup_diagnostic():
    """启动自检：把运行环境、模块可用性写进 login.log，避免再出现「静默失败查不到」"""
    lines = [
        "build=%s" % (APP_BUILD or "src"),
        "exe=%s" % sys.executable,
        "data_dir=%s" % DATA_DIR,
        "stdout=%s" % type(sys.stdout).__name__,
        "frozen=%s" % bool(getattr(sys, "frozen", False)),
    ]
    try:
        import workbuddy_login as L
        lines.append("login_module=OK login_url=%s" % getattr(L, "LOGIN_URL", "?"))
    except Exception as e:
        lines.append("login_module=FAIL %r" % (e,))
    log_login_event("程序启动", lines)

USAGE_TEXT = """WorkBuddy 签到工具（国内版）· 使用说明
============================================================
【第一次使用】
1. 点左侧「账号」→ 右上角「＋ 添加账号」→ 点「用浏览器登录（推荐）」，
   在弹出的浏览器里登录（微信扫码 / 手机号 / 邮箱都行），程序会自动收尾。
   浏览器登录不走短信，所以不会被短信风控拦；收不到验证码时优先用它。
2. 回「签到」页 → 点「立即签到」。之后 RT 令牌会自动续期，
   理论上登录一次就够。

【每天自动签到】
Windows 任务计划程序 → 创建基本任务 → 每天定时 →
程序填本 exe 完整路径，参数填 auto。跑完自动退出，
日志写在数据目录的 logs\\ 文件夹里。

【界面四个页面】
· 签到：状态卡 + 实时日志（绿=成功 / 黄=警告 / 红=失败）
· 账号：打码显示手机号，可添加账号、编辑凭据文件
· 设置：数据目录、推送通知、备份迁移、检查更新
· 帮助：本说明 + 打开数据目录

【数据在哪里】
默认在 exe 同级的 data\\ 文件夹，可以点「设置 → 数据目录 → 更改…」
放到任意盘符（比如 D:\\WorkBuddyData），切换时可一键迁移旧数据。
exe 旁边的 data.ini 只是记录当前数据目录的指针，删掉不丢数据。

【换设备 / 备份】
设置页 →「数据备份与换设备迁移」→ 导出备份，得到一个 zip；
到新设备导入备份 → 选一个空文件夹 → 程序会自动切换过去。
注意：zip 里是明文令牌，只放自己的设备，传输走安全渠道，用完删掉。

【程序更新】
设置页 →「程序更新」→ 检查更新。发现新版后点「下载并重启更新」，
程序会从公开仓库 118coder/workbuddy-exe 下载 exe、校验 SHA256，
然后自动替换并重启。全程只下载 exe，不上传任何本机数据。
启动后也会自动检查一次，但不会未经同意自动下载。

【常见问题】
· 双击没窗口：首次启动要解压+过杀软扫描，等几秒。
· 杀软报毒：未签名 exe 的常见误报，加白名单即可。
· 任务跑一半关窗口：会自动终止，下次重跑即可。
· 想看历史日志：数据目录 logs\\ 按日期存放。
"""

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
# 没有凭据？用界面上的「添加账号 → 用浏览器登录」，成功后本文件会自动填好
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


def list_accounts():
    """列出已有账号 [(显示名, 是否有RT)]。

    令牌池是签到脚本的权威来源，优先用它；没有池才回退到 tokens.txt。
    （脚本续期后会把 tokens.txt 重写成「AT@AT」形式，直接按行解析会显示成一串乱码）
    """
    out = []
    path = _refresh_store_path()
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                store = json.load(f)
            if isinstance(store, dict):
                for key, ent in store.items():
                    if not isinstance(ent, dict):
                        continue
                    out.append((str(key), bool(ent.get("refresh_token"))))
                if out:
                    return out
        except Exception:
            pass
    for line in read_token_lines():
        parts = line.split(":", 2)
        name = parts[0] if parts else ""
        has_rt = len(parts) >= 3 and bool(parts[2].strip())
        out.append((name, has_rt))
    return out


def mask_phone(phone):
    return phone[:3] + "****" + phone[-4:] if len(phone) >= 8 else (phone or "未知名")


def _refresh_store_path():
    return os.path.join(DATA_DIR, "wb_refresh_tokens.json")


def _jwt_iat(tok):
    """取 JWT 的签发时间（秒）；解析失败返回 0。用来判断两份凭据谁更新。"""
    try:
        seg = str(tok or "").split(".")
        if len(seg) != 3:
            return 0
        seg[1] += "=" * (-len(seg[1]) % 4)
        return int(json.loads(base64.urlsafe_b64decode(seg[1])).get("iat") or 0)
    except Exception:
        return 0


def sync_refresh_store(phone, at, rt):
    """把最新凭据同步进 wb_refresh_tokens.json（签到脚本的权威来源）。

    背景（2026-12-05 定位）：签到脚本 load_accounts() 优先读令牌池，而界面保存
    只写 tokens.txt，导致池里一直是旧 RT —— 启动即 401 / 12153 revoked。
    这里在保存凭据时同步池子，保证两边一致；带跨进程文件锁，避免和脚本互相覆盖。
    """
    path = _refresh_store_path()
    if not phone or not rt:
        return False
    lock_path = path + ".lock"
    try:
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    except OSError:
        fd = None
    try:
        if fd is not None:
            try:
                import msvcrt
                deadline = time.time() + 5
                while True:
                    try:
                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                        break
                    except OSError:
                        if time.time() > deadline:
                            break
                        time.sleep(0.05)
            except Exception:
                pass
        store = {}
        if os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as f:
                    store = json.load(f)
                if not isinstance(store, dict):
                    store = {}
            except Exception:
                store = {}
        ent = store.get(phone)
        if isinstance(ent, dict):
            if ent.get("refresh_token") == rt:
                return False        # 完全一致，不写盘、不动时间戳
            if _jwt_iat(ent.get("refresh_token")) > _jwt_iat(rt):
                # 池里的 RT 比要写的还新（脚本刚续期过）：保留池里的，别拿旧的回滚
                return False
        store[phone] = {"refresh_token": rt, "access_token": at,
                        "updated": time.strftime("%Y-%m-%d %H:%M")}
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            json.dump(store, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
        return True
    except Exception:
        return False
    finally:
        if fd is not None:
            try:
                import msvcrt
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            except Exception:
                pass
            try:
                os.close(fd)
            except Exception:
                pass


def sync_store_from_token_file():
    """把 tokens.txt 里的凭据按 iat 新旧合并进令牌池，返回更新条数。

    签到脚本以 wb_refresh_tokens.json 为准；只要两边不一致，就会出现
    「界面显示登录成功、脚本却报 401 / 12153 revoked」。每次跑任务前对齐一次。
    """
    updated = 0
    for line in read_token_lines():
        parts = line.split(":", 2)
        if len(parts) != 3:
            continue
        phone, at, rt = (x.strip() for x in parts)
        if rt and sync_refresh_store(phone, at, rt):
            updated += 1
    return updated


def output_needs_relogin(text):
    """从脚本输出判断凭据是否已被服务端吊销（需要重新登录，而不是重试）。"""
    t = str(text or "")
    return ("凭据失效" in t) or ("refresh token revoked" in t) \
        or ("invalid_grant" in t) or ("401 后自动续期失败" in t)


def upsert_token_line(phone, env_line):
    """tokens.txt 里同手机号覆盖、否则追加；同时同步令牌池"""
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
    tmp = TOKENS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.writelines(kept)
    os.replace(tmp, TOKENS_FILE)
    # 关键：同步令牌池，否则签到脚本仍用池里的旧 RT（401 / 12153 revoked）
    parts = env_line.split(":", 2)
    if len(parts) == 3:
        sync_refresh_store(parts[0].strip(), parts[1].strip(), parts[2].strip())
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


# ══════════════════════════ 检查更新 / 自替换 ══════════════════════════

def _http_get(url, timeout=15, accept="application/vnd.github+json"):
    req = urllib.request.Request(url, headers={
        "User-Agent": "WorkBuddyDaily/%s" % APP_VER,
        "Accept": accept,
    })
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def check_update():
    """读公开仓库最新 Release → 返回 (是否有新版, 信息字典, 错误文本)"""
    try:
        release = json.loads(_http_get(UPDATE_API).decode("utf-8"))
        assets = {}
        for a in release.get("assets") or []:
            if a.get("state") == "uploaded" and a.get("name"):
                # 优先用 API 资产地址：本机网络可能连不上 github.com/releases/download，
                # 但 api.github.com 可用；API 地址会自动 302 到实际文件。
                assets[a["name"]] = a.get("url") or a.get("browser_download_url")
        # 清单必须取最新的：raw.githubusercontent 对同名文件有缓存，会读到旧版本，
        # 所以先走 Release API 资产接口，再退回两个 raw 变体。
        raw_base = "https://github.com/%s/raw/refs/heads/dist/" % UPDATE_REPO
        cdn_base = "https://raw.githubusercontent.com/%s/dist/" % UPDATE_REPO
        stamp = int(time.time())
        manifest_urls = []
        if assets.get("version.json"):
            manifest_urls.append(assets["version.json"])
        manifest_urls += [raw_base + "version.json?t=%d" % stamp,
                          cdn_base + "version.json?t=%d" % stamp]
        meta = None
        for u in manifest_urls:
            try:
                meta = json.loads(_http_get(u, accept="application/octet-stream").decode("utf-8"))
                break
            except Exception:
                continue
        if not meta:
            return False, None, "读不到版本清单（raw 与 Release 都不可用）"
        build = int(meta.get("build") or 0)
        if build <= APP_BUILD:
            return False, None, None
        urls = [raw_base + "WorkBuddyDaily.exe", cdn_base + "WorkBuddyDaily.exe"]
        for u in (meta.get("exe_url"), assets.get("WorkBuddyDaily.exe")):
            if u and u not in urls:
                urls.append(u)
        if len(urls) == 1:
            return False, None, "发布包里找不到 exe 下载地址"
        return True, {
            "build": build,
            "version": meta.get("version") or release.get("tag_name") or "新版本",
            "tag": release.get("tag_name") or "",
            "sha256": (meta.get("sha256") or "").lower(),
            "size": int(meta.get("size") or 0),
            "notes": (meta.get("notes") or "").strip(),
            "urls": urls,
            "url": urls[0],
        }, None
    except Exception as e:
        return False, None, "检查更新失败：%s" % str(e)[:100]


def _sha256_of(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def download_update(info, progress=None):
    """下载到数据目录 updates\\ 并校验 SHA256；raw 地址失败就退回 API 资产接口"""
    dest_dir = os.path.join(DATA_DIR, "updates")
    os.makedirs(dest_dir, exist_ok=True)
    path = os.path.join(dest_dir, "WorkBuddyDaily-%s.exe" % info["build"])
    errors = []
    for url in info.get("urls") or [info["url"]]:
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": "WorkBuddyDaily/%s" % APP_VER,
                "Accept": "application/octet-stream",
            })
            with urllib.request.urlopen(req, timeout=120) as resp, open(path, "wb") as f:
                total = int(resp.headers.get("Content-Length") or 0)
                done, last = 0, 0.0
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    f.write(chunk)
                    done += len(chunk)
                    if progress and time.time() - last >= 0.8:
                        progress(done, total)
                        last = time.time()
            if info.get("sha256") and _sha256_of(path) != info["sha256"]:
                raise RuntimeError("SHA256 不一致")
            if info.get("size") and os.path.getsize(path) != info["size"]:
                raise RuntimeError("文件大小不对")
            return path
        except Exception as e:
            errors.append(str(e)[:60])
            if os.path.exists(path):
                try:
                    os.remove(path)
                except OSError:
                    pass
    raise RuntimeError("所有下载地址都失败：%s" % "；".join(errors[:2]))


def make_update_script(new_exe, pid):
    """生成 cmd：等旧进程退出 → 替换 exe → 重启（含 PyInstaller 6.x 环境变量）"""
    if not getattr(sys, "frozen", False):
        raise RuntimeError("源码模式不支持自动替换，请用 exe 运行更新")
    old = os.path.abspath(sys.executable)
    updater = os.path.join(os.path.dirname(new_exe), "apply-update.cmd")
    errlog = os.path.join(os.path.dirname(new_exe), "update-error.log")
    bat = """@echo off
setlocal
set PYINSTALLER_RESET_ENVIRONMENT=1
set "NEW=%s"
set "OLD=%s"
set /a N=0
:wait
tasklist /FI "PID eq %d" 2>NUL | find /I "%d" >NUL
if errorlevel 1 goto replace
set /a N+=1
if %%N%% GEQ 40 goto replace
ping -n 2 127.0.0.1 >NUL
goto wait
:replace
ping -n 2 127.0.0.1 >NUL
del "%%OLD%%.old" >NUL 2>&1
move /Y "%%OLD%%" "%%OLD%%.old" >NUL 2>&1
if errorlevel 1 goto direct
move /Y "%%NEW%%" "%%OLD%%" >NUL
if errorlevel 1 goto fail
start "" "%%OLD%%"
timeout /t 2 >NUL
del "%%OLD%%.old" >NUL 2>&1
del "%%~f0" >NUL 2>&1
exit /b 0
:direct
move /Y "%%NEW%%" "%%OLD%%" >NUL
if errorlevel 1 goto fail
start "" "%%OLD%%"
del "%%~f0" >NUL 2>&1
exit /b 0
:fail
echo 自动替换失败，请手工把 %%NEW%% 覆盖 %%OLD%% > "%s"
exit /b 1
""" % (new_exe, old, pid, pid, errlog)
    with open(updater, "w", encoding="mbcs") as f:
        f.write(bat)
    return updater


def launch_update_script(updater):
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NO_WINDOW", 0)
    subprocess.Popen(["cmd", "/c", updater], creationflags=flags, close_fds=True)


# ══════════════════════════ 数据导出 / 导入 ══════════════════════════

def export_data_bundle(dest_zip):
    """把数据目录里的凭据/配置/日志打包成 zip（明文，提醒用户自行保管）"""
    entries = []
    for name in ("tokens.txt", "settings.txt", "wb_refresh_tokens.json", "last_run.json"):
        p = os.path.join(DATA_DIR, name)
        if os.path.isfile(p):
            entries.append((p, name))
    logs = os.path.join(DATA_DIR, "logs")
    if os.path.isdir(logs):
        for root, _, names in os.walk(logs):
            for n in names:
                p = os.path.join(root, n)
                entries.append((p, os.path.join("logs", os.path.relpath(p, logs))))
    manifest = {
        "format": EXPORT_FORMAT,
        "version": EXPORT_VERSION,
        "exported_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "files": [n for _, n in entries],
    }
    with zipfile.ZipFile(dest_zip, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
        for p, n in entries:
            z.write(p, n)
    return len(entries)


def import_data_bundle(zip_path, target_dir):
    """把备份包解压到一个空目录，并把 data.ini 指向它（旧目录保留）"""
    target_dir = os.path.abspath(os.path.expandvars(target_dir.strip().strip('"')))
    if not os.path.isabs(target_dir):
        return False, "请选择绝对路径"
    if target_dir.lower() == DATA_DIR.lower():
        return False, "不能导入到当前数据目录，请另选一个空文件夹"
    if not os.path.isdir(target_dir):
        return False, "目标目录不存在"
    if os.listdir(target_dir):
        return False, "目标目录不是空的，请换一个空文件夹（避免覆盖现有数据）"
    try:
        with zipfile.ZipFile(zip_path) as z:
            names = z.namelist()
            if "manifest.json" not in names:
                return False, "不是有效的备份包（缺少 manifest.json）"
            meta = json.loads(z.read("manifest.json").decode("utf-8"))
            if meta.get("format") != EXPORT_FORMAT:
                return False, "备份包格式不对"
            if int(meta.get("version") or 0) > EXPORT_VERSION:
                return False, "备份包版本太新，请先把程序升级到最新版"
            for n in names:
                p = os.path.normpath(os.path.join(target_dir, n))
                if p != target_dir and not p.startswith(target_dir + os.sep):
                    return False, "备份包里有非法路径，已拒绝导入"
            z.extractall(target_dir)
    except Exception as e:
        return False, "读取备份包失败：%s" % str(e)[:80]
    ok, msg = change_data_dir(target_dir, False)
    if not ok:
        return False, "解压成功，但切换数据目录失败：%s" % msg
    return True, "已导入 %d 个文件，数据目录已切换到 %s" % (len(names) - 1, DATA_DIR)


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
        """添加账号弹窗：浏览器登录（推荐）+ 短信验证码登录（备用）"""
        def __init__(self, master, on_saved):
            super().__init__(master)
            self.on_saved = on_saved
            self._countdown = None
            self._browser_stop = False
            self._busy = False
            self.title("添加账号")
            self.geometry("460x560")
            self.resizable(False, False)
            self.configure(fg_color=C_CARD)
            self.transient(master)
            self.after(120, self._grab)

            ctk.CTkLabel(self, text="添加账号",
                         font=ctk.CTkFont(family=FONT, size=16, weight="bold"),
                         text_color=C_FG).pack(padx=24, pady=(20, 2), anchor="w")
            ctk.CTkLabel(self, text="凭据保存到数据目录的 tokens.txt，同账号自动覆盖",
                         font=ctk.CTkFont(family=FONT, size=12),
                         text_color=C_FG_DIM).pack(padx=24, pady=(0, 14), anchor="w")

            # ── 方式一：浏览器登录（推荐，不走短信，也不会被短信风控拦）
            self.btn_browser = ctk.CTkButton(self, text="🌐 用浏览器登录（推荐）", height=44,
                                             font=ctk.CTkFont(family=FONT, size=14, weight="bold"),
                                             fg_color=C_PRIMARY, hover_color=C_PRIMARY_HOVER,
                                             text_color=C_ON_PRIMARY, command=self.browser_login_ui)
            self.btn_browser.pack(fill="x", padx=24)
            ctk.CTkLabel(self, text="会打开默认浏览器，微信扫码 / 手机号 / 邮箱都行，不用收验证码",
                         font=ctk.CTkFont(family=FONT, size=11), wraplength=410,
                         text_color=C_FG_DIM).pack(padx=24, pady=(4, 0), anchor="w")

            self._auth_url = ""
            self.row_open = ctk.CTkFrame(self, fg_color="transparent")
            self.row_open.pack(fill="x", padx=24, pady=(4, 0))
            self.btn_open = ctk.CTkButton(self.row_open, text="重新打开浏览器", width=128, height=28,
                                          font=ctk.CTkFont(family=FONT, size=11),
                                          fg_color="transparent", border_width=1,
                                          border_color=C_BORDER, hover_color=C_MUTED,
                                          text_color=C_FG_DIM, state="disabled",
                                          command=self.reopen_browser)
            self.btn_open.pack(side="left")
            self.btn_copy = ctk.CTkButton(self.row_open, text="复制登录链接", width=118, height=28,
                                          font=ctk.CTkFont(family=FONT, size=11),
                                          fg_color="transparent", border_width=1,
                                          border_color=C_BORDER, hover_color=C_MUTED,
                                          text_color=C_FG_DIM, state="disabled",
                                          command=self.copy_auth_url)
            self.btn_copy.pack(side="left", padx=(8, 0))

            self.b_status = ctk.CTkLabel(self, text="", justify="left", wraplength=410,
                                         font=ctk.CTkFont(family=FONT, size=12))
            self.b_status.pack(fill="x", padx=24, pady=(6, 0))

            ctk.CTkLabel(self, text="──────────  或者用短信验证码  ──────────",
                         font=ctk.CTkFont(family=FONT, size=11),
                         text_color=C_BORDER).pack(pady=(14, 8))

            pad = {"padx": 24, "pady": (4, 4), "anchor": "w"}
            ctk.CTkLabel(self, text="手机号", font=ctk.CTkFont(family=FONT, size=12),
                         text_color=C_FG_DIM).pack(**pad)
            self.e_phone = ctk.CTkEntry(self, height=38, font=ctk.CTkFont(family=FONT, size=14),
                                        fg_color=C_MUTED, border_color=C_BORDER)
            self.e_phone.pack(fill="x", padx=24)

            row = ctk.CTkFrame(self, fg_color="transparent")
            row.pack(fill="x", padx=24, pady=(8, 0))
            row.grid_columnconfigure(0, weight=1)
            ctk.CTkLabel(row, text="短信验证码", font=ctk.CTkFont(family=FONT, size=12),
                         text_color=C_FG_DIM).grid(row=0, column=0, sticky="w")
            self.btn_send = ctk.CTkButton(row, text="发送验证码", width=120, height=32,
                                          fg_color=C_MUTED, hover_color=C_BORDER,
                                          text_color=C_FG, command=self.send_sms)
            self.btn_send.grid(row=1, column=1, sticky="e", pady=(4, 0), padx=(12, 0))
            self.e_code = ctk.CTkEntry(row, height=38, font=ctk.CTkFont(family=FONT, size=14),
                                       fg_color=C_MUTED, border_color=C_BORDER)
            self.e_code.grid(row=1, column=0, sticky="ew", pady=(4, 0))

            self.btn_login = ctk.CTkButton(self, text="登录并保存", height=38,
                                           font=ctk.CTkFont(family=FONT, size=13),
                                           fg_color="transparent", border_width=1,
                                           border_color=C_BORDER, hover_color=C_MUTED,
                                           text_color=C_FG, command=self.do_login)
            self.btn_login.pack(fill="x", padx=24, pady=(12, 4))

            self.msg = ctk.CTkLabel(self, text="", justify="left",
                                    font=ctk.CTkFont(family=FONT, size=12), wraplength=410)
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

        def destroy(self):
            self._browser_stop = True     # 让后台轮询线程尽快退出
            try:
                super().destroy()
            except Exception:
                pass

        def set_msg(self, text, ok=None):
            color = C_FG_DIM if ok is None else (C_OK_FG if ok else "#FCA5A5")
            self.msg.configure(text=text, text_color=color)

        def _set_busy(self, busy):
            self._busy = busy
            state = "disabled" if busy else "normal"
            for btn in (self.btn_browser, self.btn_send, self.btn_login):
                try:
                    btn.configure(state=state)
                except Exception:
                    pass

        # ── 方式一：浏览器登录 ──────────────────────────────
        def browser_login_ui(self):
            if self._busy:
                return
            self._browser_stop = False
            self._set_busy(True)
            self.btn_browser.configure(text="等待浏览器登录…")
            self.b_status.configure(text="正在申请登录链接…", text_color=C_FG_DIM)
            self.set_msg("")

            def on_status(msg):
                try:
                    self.after(0, lambda m=msg: self.b_status.configure(text=m, text_color=C_FG_DIM))
                except Exception:
                    pass

            def work():
                _ensure_std_streams()
                clear_output_tail()
                res, err = None, ""
                try:
                    import workbuddy_login as L
                    res, err, _url = L.browser_login(
                        timeout=300, on_status=on_status,
                        should_stop=lambda: self._browser_stop,
                        on_url=lambda u: self.after(0, lambda: self._got_auth_url(u)))
                except Exception as e:
                    err = "程序内部异常：%s" % repr(e)[:160]
                if not res:
                    log_login_event("浏览器登录失败", list(OUTPUT_TAIL) + ["原因: %s" % (err or "未知")], "-")
                    self.after(0, lambda e=err: self._browser_done(False, e))
                    return
                at, rt = res.get("accessToken", ""), res.get("refreshToken", "")
                phone = res.get("phone") or ""
                verified = False
                try:
                    vr = L.verify_rt(rt, at)
                    verified = vr[0] if isinstance(vr, tuple) else bool(vr)
                    if verified and isinstance(vr, tuple) and len(vr) >= 3 and vr[1] and vr[2]:
                        at, rt = vr[1], vr[2]
                except Exception as e:
                    OUTPUT_TAIL.append("刷新校验异常: %s" % repr(e)[:140])
                log_login_event("浏览器登录成功" if verified else "浏览器登录成功但刷新校验未通过",
                                list(OUTPUT_TAIL) + ["AT长度: %d | RT长度: %d" % (len(at), len(rt))],
                                mask_phone(phone) if re.fullmatch(r"1\d{10}", phone or "") else phone)
                env_line = "%s:%s:%s" % (phone, at, rt)
                self.after(0, lambda: self._login_done(True, env_line, verified, phone))

            threading.Thread(target=work, daemon=True).start()

        def _got_auth_url(self, url):
            self._auth_url = url or ""
            if self._auth_url:
                try:
                    self.btn_open.configure(state="normal")
                    self.btn_copy.configure(state="normal")
                except Exception:
                    pass

        def reopen_browser(self):
            if not self._auth_url:
                return
            try:
                import workbuddy_login as L
                if L._open_url(self._auth_url):
                    self.b_status.configure(text="已再次打开浏览器，请在页面里完成登录…",
                                            text_color=C_FG_DIM)
                else:
                    self.b_status.configure(text="浏览器没打开，请点「复制登录链接」手动访问",
                                            text_color="#FCA5A5")
            except Exception as e:
                self.b_status.configure(text="打开失败：%s" % str(e)[:60], text_color="#FCA5A5")

        def copy_auth_url(self):
            if not self._auth_url:
                return
            try:
                self.clipboard_clear()
                self.clipboard_append(self._auth_url)
                self.b_status.configure(text="登录链接已复制，粘贴到浏览器打开即可",
                                        text_color=C_FG_DIM)
            except Exception as e:
                self.b_status.configure(text="复制失败：%s" % str(e)[:60], text_color="#FCA5A5")

        def _browser_done(self, ok, text):
            self._set_busy(False)
            self.btn_browser.configure(text="🌐 用浏览器登录（推荐）")
            if ok:
                return
            tip = text or "登录失败"
            low = str(tip).lower()
            if "超时" in str(tip):
                tip += "\n💡 浏览器里没登完，或登录后没跳回来。再点一次即可，链接会重新生成"
            elif "取消" in str(tip):
                tip = "已取消登录"
            elif "风控" in str(tip) or "12154" in str(tip):
                tip += "\n💡 等 10~30 分钟再试，期间不要反复点发送/登录"
            self.b_status.configure(text="❌ " + tip, text_color="#FCA5A5")

        def send_sms(self):
            phone = self.e_phone.get().strip()
            if not re.fullmatch(r"1\d{10}", phone):
                self.set_msg("⚠ 手机号格式不对：应是 11 位数字，例如 13812345678", ok=False)
                self.e_phone.focus_set()
                return
            self.set_msg("正在发送验证码…")
            self.btn_send.configure(state="disabled", text="发送中…")

            def work():
                _ensure_std_streams()   # 双保险：线程内再确认一次，避免任何情况下 print 崩溃
                ok, err = False, ""
                clear_output_tail()
                try:
                    import workbuddy_login as L
                    ok, err = L.send_sms(phone)
                except Exception as e:
                    ok, err = False, "程序内部异常：%s" % repr(e)[:160]
                if not ok:
                    err = err or last_output_error() or "未知错误（接口无返回）"
                log_login_event("发送验证码: %s" % ("成功" if ok else "失败"),
                                list(OUTPUT_TAIL) + ["结果: %s" % (err or "OK")], mask_phone(phone))
                self.after(0, lambda: self._sms_sent(ok, err))

            threading.Thread(target=work, daemon=True).start()

        def _sms_sent(self, ok, err):
            if ok:
                self.set_msg("✅ 验证码已发送，请查收短信（几分钟内有效）", ok=True)
                self.e_code.focus_set()
                self._count_left = 60
                self.btn_send.configure(text="60s 后可重发")
                self.after(1000, self._tick)
            else:
                text = "❌ 发送失败: %s" % (err or "未知错误")
                low = str(err).lower()
                if "频繁" in str(err) or "frequent" in low or "too many" in low or "limit" in low:
                    text += "\n💡 请求太频繁，等 5~10 分钟再试；不要连续点发送"
                elif "captcha" in low or "验证码" in str(err) and "发送" in str(err):
                    text += "\n💡 触发了风控校验，稍后再试或换网络（关闭代理/VPN）"
                self.set_msg(text, ok=False)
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
            self._set_busy(True)
            self.btn_login.configure(text="登录中…")
            self.set_msg("正在登录…")

            def work():
                _ensure_std_streams()   # 双保险
                clear_output_tail()
                err_text = ""
                res = None
                try:
                    import workbuddy_login as L
                    res = L.login(phone, code)
                except Exception as e:
                    err_text = "程序内部异常：%s" % repr(e)[:160]
                if not res:
                    if not err_text:
                        err_text = last_output_error() or "验证码可能已过期或有误，请重新发送后尽快输入"
                    log_login_event("登录失败", list(OUTPUT_TAIL) + ["原因: %s" % err_text],
                                    mask_phone(phone))
                    self.after(0, lambda t=err_text: self._login_done(False, "登录失败：%s" % t))
                    return
                at = res.get("accessToken", "")
                rt = res.get("refreshToken", "")
                if not at or not rt:
                    log_login_event("登录字段缺失", list(OUTPUT_TAIL), mask_phone(phone))
                    self.after(0, lambda: self._login_done(False, "接口没有返回完整凭据，请重试"))
                    return
                # 刷新验证只作参考：网络抖动不该让已经拿到手的凭据白白丢掉
                verified = False
                try:
                    vr = L.verify_rt(rt, at)
                    # 上游 v59 起返回 (成功, 新AT, 新RT)；旧版返回 bool
                    verified = vr[0] if isinstance(vr, tuple) else bool(vr)
                    if verified and isinstance(vr, tuple) and len(vr) >= 3 and vr[1] and vr[2]:
                        at, rt = vr[1], vr[2]
                except Exception as e:
                    OUTPUT_TAIL.append("刷新校验异常: %s" % repr(e)[:140])
                    verified = False
                log_login_event("登录成功" if verified else "登录成功但刷新校验未通过",
                                list(OUTPUT_TAIL) + ["AT长度: %d | RT长度: %d" % (len(at), len(rt))],
                                mask_phone(phone))
                env_line = "%s:%s:%s" % (phone, at, rt)
                self.after(0, lambda: self._login_done(True, env_line, verified))

            threading.Thread(target=work, daemon=True).start()

        def _login_done(self, ok, result, verified=True, phone=None):
            self._set_busy(False)
            self.btn_browser.configure(text="🌐 用浏览器登录（推荐）")
            self.btn_login.configure(text="登录并保存")
            if not ok:
                self.set_msg("❌ " + result, ok=False)
                low = str(result).lower()
                if "风控" in str(result) or "12154" in str(result):
                    self.set_msg("❌ 短信登录被服务端风控拦截（不是验证码错误）。\n"
                                 "👉 请点上面的「用浏览器登录（推荐）」，那条路不受影响；\n"
                                 "   或等 10~30 分钟再试，期间不要反复点发送/登录。", ok=False)
                elif "14710" in str(result) or "attempts exceeded" in low:
                    self.set_msg("❌ 这个验证码的尝试次数用完了，请等 5 分钟重新获取", ok=False)
                return
            phone = (phone or self.e_phone.get().strip())
            replaced = upsert_token_line(phone, result)
            step = "更新" if replaced else "保存"
            if verified:
                self.set_msg("✅ 登录成功，凭据已%s到 tokens.txt，可以开始签到了" % step, ok=True)
            else:
                self.set_msg("⚠ 凭据已%s到 tokens.txt，但刷新校验没通过（网络或服务端波动）；"
                             "先直接签到，失败再点一次登录即可" % step, ok=False)
            self.after(1600 if not verified else 1200, self.destroy)
            self.on_saved()

    class App(ctk.CTk):
        def __init__(self):
            super().__init__()
            self.title("%s %s%s" % (APP_NAME, APP_VER,
                                    (" · build %s" % APP_BUILD) if APP_BUILD else ""))
            self.geometry("960x640")
            self.minsize(860, 560)
            self.configure(fg_color=C_BG)
            self._running = False
            self._q = queue.Queue()
            self._spinner = 0
            self._pages = {}
            self._pending_rerun = False   # 凭据失效后重新登录完，自动重跑一次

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
            if not selftest_page:
                self.after(1800, self._check_update_ui)   # 启动后静默检查一次，有新版本只在设置页提示，不自动下载
            if SELFTEST_LOGIN_PHONE:
                self.after(900, self._selftest_login)
            elif SELFTEST_DIALOG:
                self.after(900, self.open_sms_dialog)
            elif SELFTEST_BROWSER:
                self.after(900, self._selftest_browser)

        def _selftest_browser(self):
            """开发用：打开弹窗并自动点一次「用浏览器登录」，验证整条 GUI 链路"""
            try:
                dlg = SmsDialog(self, on_saved=self._refresh_status)
                dlg.after(800, dlg.browser_login_ui)
            except Exception as e:
                log_login_event("自检浏览器登录失败", [repr(e)])

        def _selftest_login(self):
            """开发用：自动打开登录弹窗并点一次发送，用于验证窗口模式下的报错链路"""
            try:
                dlg = SmsDialog(self, on_saved=self._refresh_status)
                dlg.e_phone.insert(0, SELFTEST_LOGIN_PHONE)
                dlg.after(500, dlg.send_sms)
            except Exception as e:
                log_login_event("自检打开弹窗失败", [repr(e)])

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
            p = self._pages[name]
            # CTkScrollableFrame 把 grid() 重定向到了 _parent_frame，却没有重定向 tkraise()；
            # 直接 raise 它自己只会抬高画布里的内层 frame，真正的外壳仍在底下，导致
            # 侧栏高亮已切到「设置」但画面还停在上一页。这里统一 raise 真正的外壳。
            (getattr(p, "_parent_frame", None) or p).tkraise()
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
            n = len(list_accounts())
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
                    text="去「账号」页点「添加账号 → 用浏览器登录」，30 秒搞定；\n"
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
            if len(list_accounts()) == 0:
                self._append_log("❌ 还没有配置任何账号：请到「账号」页点「添加账号」登录（推荐浏览器登录）\n")
                self.show_page("账号")
                return
            self._running = True
            self._need_login = False
            # 跑之前先对齐凭据：tokens.txt 里更新的 RT 合并进令牌池，
            # 否则脚本会用池里被吊销的旧 RT（401 / 12153 revoked）
            try:
                fixed = sync_store_from_token_file()
                if fixed:
                    self._append_log("🔗 已把 %d 个账号的最新凭据同步到令牌池\n" % fixed)
            except Exception:
                pass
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
            self._need_login = output_needs_relogin(text)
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
            # 不要在这里再写一次 last_run：_pump_proc 已按任务类型记过，覆盖会把"签到"变成"任务"
            self._status_sub.configure(text="完成时间 %s（详情见上方日志）" % time.strftime("%H:%M:%S"))
            self._refresh_status_lastnote(ok)
            # 凭据被服务端吊销（12153 revoked / 401）：脚本留下了记号，直接弹登录窗，
            # 登录成功后自动重跑一次，用户不用自己判断该干什么
            if getattr(self, "_need_login", False):
                self._need_login = False
                self._pending_rerun = True
                self._status_main.configure(text="🔑 凭据已失效，需要重新登录",
                                            text_color="#FCA5A5")
                self._append_log("🔑 凭据已被服务端吊销（旧令牌不能再用），已自动打开登录窗口；\n"
                                 "   用「浏览器登录」登一次，成功后会自动重跑签到。\n")
                self.after(300, self.open_sms_dialog)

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
            ctk.CTkButton(head, text="＋ 添加账号", height=40, corner_radius=10,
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
                              "· 保存时会同时写入令牌池（wb_refresh_tokens.json），跑任务前自动对齐，\n"
                              "  所以不会出现「显示已登录、签到却报 401」\n"
                              "· 需要手工修改时点「编辑凭据文件」，改完保存即可\n"
                              "· 手机号在界面上会打码显示，完整凭据只存在本机数据目录").pack(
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
            lines = list_accounts()
            if not lines:
                self._acc_list.insert("end", "（还没有账号）\n\n点击右上角「＋ 添加账号」→「用浏览器登录（推荐）」，\n"
                                             "在浏览器里登录一次即可；成功后凭据自动保存，\n"
                                             "回「签到」页点「立即签到」就行。")
            else:
                self._acc_list.insert("end", "共 %d 个账号：\n\n" % len(lines))
                for i, (phone, has_rt) in enumerate(lines, 1):
                    self._acc_list.insert("end", "  %d.  %s   （%s）\n" % (
                        i, mask_phone(phone), "RT ✓ 可续期" if has_rt else "仅 AT（需重新登录）"))
            self._acc_list.configure(state="disabled")

        def open_sms_dialog(self):
            def saved():
                self._refresh_status()
                self._render_accounts()   # 停留在账号页时立刻看到新账号，不用切页
                if self._pending_rerun:
                    self._pending_rerun = False
                    self._append_log("🔁 已重新登录，正在自动重跑签到…\n")
                    self.show_page("签到")
                    self.after(600, lambda: self.run_task("checkin"))
            SmsDialog(self, on_saved=saved)

        # ── 页面3：设置 ──
        def _page_settings(self):
            # 用小窗口时内容较多，改成可滚动，避免底部按钮被裁掉
            page = ctk.CTkScrollableFrame(self.container, fg_color="transparent", corner_radius=0)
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

            # ── 备份 / 迁移卡 ──
            bcard = ctk.CTkFrame(page, fg_color=C_CARD, corner_radius=10)
            bcard.grid(row=5, column=0, sticky="ew", pady=(20, 0))
            bcard.grid_columnconfigure(0, weight=1)
            ctk.CTkLabel(bcard, text="数据备份与换设备迁移",
                         font=ctk.CTkFont(family=FONT, size=15, weight="bold"),
                         text_color=C_FG).grid(row=0, column=0, sticky="w", padx=18, pady=(14, 0))
            ctk.CTkLabel(bcard, text="导出会把凭据/配置/日志打成一个 zip；里面是明文令牌，"
                                     "请只放你自己的设备，传输用安全渠道，用完及时删除。",
                         justify="left", anchor="w", wraplength=620,
                         font=ctk.CTkFont(family=FONT, size=11), text_color=C_FG_DIM).grid(
                row=1, column=0, sticky="w", padx=18, pady=(4, 8))
            brow = ctk.CTkFrame(bcard, fg_color="transparent")
            brow.grid(row=2, column=0, sticky="w", padx=18, pady=(0, 12))
            ctk.CTkButton(brow, text="导出备份…", height=38, width=130, corner_radius=8,
                          font=ctk.CTkFont(family=FONT, size=12, weight="bold"),
                          fg_color=C_PRIMARY, hover_color=C_PRIMARY_HOVER, text_color=C_ON_PRIMARY,
                          command=self._export_backup).pack(side="left")
            ctk.CTkButton(brow, text="导入备份…", height=38, width=130, corner_radius=8,
                          font=ctk.CTkFont(family=FONT, size=12),
                          fg_color=C_MUTED, hover_color=C_BORDER, text_color=C_FG,
                          command=self._import_backup).pack(side="left", padx=(10, 0))
            self._backup_msg = ctk.CTkLabel(bcard, text="", justify="left", wraplength=620,
                                            font=ctk.CTkFont(family=FONT, size=11), text_color=C_FG_DIM)
            self._backup_msg.grid(row=3, column=0, sticky="w", padx=18, pady=(0, 12))

            # ── 程序更新卡 ──
            ucard = ctk.CTkFrame(page, fg_color=C_CARD, corner_radius=10)
            ucard.grid(row=6, column=0, sticky="ew", pady=(12, 18))
            ucard.grid_columnconfigure(0, weight=1)
            uhead = ctk.CTkFrame(ucard, fg_color="transparent")
            uhead.grid(row=0, column=0, sticky="ew", padx=18, pady=(14, 0))
            ctk.CTkLabel(uhead, text="程序更新",
                         font=ctk.CTkFont(family=FONT, size=15, weight="bold"),
                         text_color=C_FG).pack(side="left")
            self._btn_check = ctk.CTkButton(uhead, text="检查更新", width=110, height=34,
                                            corner_radius=8, font=ctk.CTkFont(family=FONT, size=12),
                                            fg_color=C_MUTED, hover_color=C_BORDER, text_color=C_FG,
                                            command=self._check_update_ui)
            self._btn_check.pack(side="right")
            ctk.CTkLabel(ucard, text="当前版本：%s（build %d） · 只从公开仓库 118coder/workbuddy-exe 下载 exe，"
                                     "不上传任何本机数据。" % (APP_VER, APP_BUILD),
                         justify="left", anchor="w", wraplength=620,
                         font=ctk.CTkFont(family=FONT, size=11), text_color=C_FG_DIM).grid(
                row=1, column=0, sticky="w", padx=18, pady=(4, 8))
            self._btn_update = ctk.CTkButton(ucard, text="下载并重启更新", height=38, corner_radius=8,
                                             font=ctk.CTkFont(family=FONT, size=12, weight="bold"),
                                             fg_color=C_PRIMARY, hover_color=C_PRIMARY_HOVER,
                                             text_color=C_ON_PRIMARY, command=self._do_update)
            self._btn_update.grid(row=2, column=0, sticky="w", padx=18)
            self._btn_update.configure(state="disabled")
            self._update_msg = ctk.CTkLabel(ucard, text="", justify="left", wraplength=620,
                                           font=ctk.CTkFont(family=FONT, size=11), text_color=C_FG_DIM)
            self._update_msg.grid(row=3, column=0, sticky="w", padx=18, pady=(8, 14))

            self._load_settings()
            self._refresh_data_dir_ui()
            return page

        def _refresh_data_dir_ui(self):
            self._datadir_label.configure(
                text=("⚠ " + DATA_DIR_WARNING + "\n当前：" if DATA_DIR_WARNING else "当前：") + DATA_DIR,
                text_color=(C_WARN_FG if DATA_DIR_WARNING else C_FG_DIM))
            self._acc_label.configure(
                text="已配置账号：%d 个\n数据目录：\n%s" % (len(list_accounts()), DATA_DIR))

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

        # ── 备份 / 导入 / 更新 ──
        def _export_backup(self):
            from tkinter import filedialog
            dest = filedialog.asksaveasfilename(
                parent=self, title="导出数据备份", defaultextension=".zip",
                filetypes=[("ZIP 备份包", "*.zip")],
                initialfile="WorkBuddyData-%s.zip" % time.strftime("%Y%m%d"))
            if not dest:
                return
            try:
                n = export_data_bundle(dest)
                self._backup_msg.configure(text="✅ 已导出 %d 个文件到：%s" % (n, dest),
                                           text_color=C_OK_FG)
            except Exception as e:
                self._backup_msg.configure(text="❌ 导出失败：%s" % str(e)[:100],
                                           text_color="#FCA5A5")

        def _import_backup(self):
            from tkinter import filedialog
            src = filedialog.askopenfilename(parent=self, title="选择备份包",
                                             filetypes=[("ZIP 备份包", "*.zip")])
            if not src:
                return
            target = filedialog.askdirectory(parent=self, title="选择导入目标（必须是空文件夹）",
                                             mustexist=True)
            if not target:
                return
            ok, msg = import_data_bundle(src, target)
            self._backup_msg.configure(text=("✅ " if ok else "❌ ") + msg,
                                       text_color=(C_OK_FG if ok else "#FCA5A5"))
            if ok:
                for e in self._set_vars.values():
                    e.delete(0, "end")
                self._load_settings()
                self._refresh_data_dir_ui()
                self._refresh_status()
                self._render_accounts()

        def _check_update_ui(self):
            self._update_msg.configure(text="正在检查更新…", text_color=C_FG_DIM)
            self._btn_check.configure(state="disabled")

            def work():
                has, info, err = check_update()
                self.after(0, lambda: self._update_result(has, info, err))

            threading.Thread(target=work, daemon=True).start()

        def _update_result(self, has, info, err):
            self._btn_check.configure(state="normal")
            if err:
                self._update_msg.configure(text="⚠ " + err, text_color=C_WARN_FG)
                return
            if not has:
                self._update_msg.configure(text="✅ 当前已是最新版本（build %d）" % APP_BUILD,
                                           text_color=C_OK_FG)
                return
            self._update_info = info
            note = info["notes"][:70]
            self._update_msg.configure(
                text="🆕 发现 %s（build %d）%s" % (
                    info["version"], info["build"], ("· " + note) if note else ""),
                text_color=C_WARN_FG)
            self._btn_update.configure(state="normal")

        def _do_update(self):
            info = getattr(self, "_update_info", None)
            if not info:
                return
            self._btn_update.configure(state="disabled", text="下载中…")

            def work():
                try:
                    def report(done, total):
                        size = total or info["size"] or 1
                        txt = "⬇ 已下载 %.1f / %.1f MB（国内网络到 GitHub 可能较慢，请耐心等）" % (
                            done / 1048576.0, size / 1048576.0)
                        self.after(0, lambda t=txt: self._update_msg.configure(
                            text=t, text_color=C_FG_DIM))

                    new_exe = download_update(info, progress=report)
                    updater = make_update_script(new_exe, os.getpid())
                    launch_update_script(updater)
                    self.after(0, lambda: self._update_msg.configure(
                        text="✅ 新版本已下载，正在关闭并重启替换…", text_color=C_OK_FG))
                    self.after(700, self.destroy)
                except Exception as e:
                    msg = "❌ 更新失败：%s" % str(e)[:100]
                    self.after(0, lambda: (
                        self._update_msg.configure(text=msg, text_color="#FCA5A5"),
                        self._btn_update.configure(state="normal", text="下载并重启更新")))

            threading.Thread(target=work, daemon=True).start()

        def _show_usage(self):
            win = ctk.CTkToplevel(self)
            win.title("完整使用说明")
            win.geometry("720x560")
            win.transient(self)
            txt = ctk.CTkTextbox(win, font=ctk.CTkFont(family=FONT, size=12),
                                 fg_color=C_MUTED, text_color=C_FG, wrap="word")
            txt.pack(fill="both", expand=True, padx=16, pady=(16, 8))
            txt.insert("1.0", USAGE_TEXT)
            txt.configure(state="disabled")
            ctk.CTkButton(win, text="关闭", width=100, height=34,
                          fg_color=C_MUTED, hover_color=C_BORDER, text_color=C_FG,
                          command=win.destroy).pack(pady=(0, 16))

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
                         text="1. 「账号」页 → 添加账号 → 用浏览器登录（推荐，只需一次）\n"
                              "2. 回「签到」页 → 立即签到\n"
                              "3. 想每天自动签到？Windows 任务计划程序里新建任务：\n"
                              "     程序填本 exe 完整路径，参数填 auto，每天定时运行\n"
                              "4. 数据默认存在 exe 旁 data\\ 目录；想放别的盘（如 D:\\WorkBuddyData），\n"
                              "     到「设置」页顶部更改即可，旧数据可自动迁移\n"
                              "5. 换设备用「设置 → 导出备份/导入备份」；zip 含明文令牌，注意保管\n"
                              "6. 想升级程序用「设置 → 检查更新 → 下载并重启更新」\n"
                              "7. 杀软报警是未签名程序的常见误报，加白名单即可").pack(
                padx=20, pady=16, anchor="w")
            row = ctk.CTkFrame(page, fg_color="transparent")
            row.grid(row=2, column=0, sticky="w", pady=(12, 0))
            ctk.CTkButton(row, text="打开完整使用说明", height=40, corner_radius=10,
                          fg_color=C_MUTED, hover_color=C_BORDER, text_color=C_FG,
                          command=self._show_usage).pack(side="left")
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


def cli_sms(kind, phone, code=""):
    """命令行短信登录：sendcode <手机号> / login <手机号> <验证码>
    无控制台打包也能排查——过程与结果写数据目录 logs\\cli-*.log
    """
    os.makedirs(LOG_DIR, exist_ok=True)
    log_path = os.path.join(LOG_DIR, time.strftime("cli-%Y%m%d-%H%M%S.log"))
    with open(log_path, "w", encoding="utf-8") as logf:
        sys.stdout = sys.stderr = logf
        try:
            print("模式: %s | 手机号: %s" % (kind, phone))
            if not re.fullmatch(r"1\d{10}", phone or ""):
                print("RESULT: FAIL 手机号格式不对（需 11 位数字）")
                sys.exit(2)
            if kind == "login" and not code:
                print("RESULT: FAIL 缺少验证码")
                sys.exit(2)
            import workbuddy_login as L
            if kind == "sendcode":
                ok, err = L.send_sms(phone)
                print("RESULT: %s %s" % ("OK 验证码已发送" if ok else "FAIL", err))
                sys.exit(0 if ok else 1)
            res = L.login(phone, code)
            if not res:
                print("RESULT: FAIL 登录接口没有返回凭据")
                sys.exit(1)
            at, rt = res.get("accessToken", ""), res.get("refreshToken", "")
            if not at or not rt:
                print("RESULT: FAIL 凭据字段缺失")
                sys.exit(1)
            ok_v = False
            try:
                vr = L.verify_rt(rt, at)
                ok_v = vr[0] if isinstance(vr, tuple) else bool(vr)
                if ok_v and isinstance(vr, tuple) and len(vr) >= 3 and vr[1] and vr[2]:
                    at, rt = vr[1], vr[2]
            except Exception as e:
                print("刷新校验异常: %s" % str(e)[:120])
            upsert_token_line(phone, "%s:%s:%s" % (phone, at, rt))
            print("RESULT: OK 凭据已写入 %s（刷新校验=%s）"
                  % (TOKENS_FILE, "通过" if ok_v else "未通过"))
            sys.exit(0)
        except SystemExit:
            raise
        except Exception as e:
            print("RESULT: FAIL 异常 %s" % str(e)[:200])
            sys.exit(1)


def cli_browser_login(timeout=300):
    """命令行浏览器登录：browserlogin [超时秒数]
    打开默认浏览器完成登录 → 轮询换 token → 写 tokens.txt，全过程写 logs\\cli-*.log
    """
    os.makedirs(LOG_DIR, exist_ok=True)
    log_path = os.path.join(LOG_DIR, time.strftime("cli-%Y%m%d-%H%M%S.log"))
    with open(log_path, "w", encoding="utf-8") as logf:
        sys.stdout = sys.stderr = logf
        try:
            print("模式: browserlogin | 超时: %ss" % timeout)
            import workbuddy_login as L
            res, err, url = L.browser_login(timeout=timeout, open_browser=True)
            print("RESULT: url=%s" % url)
            if not res:
                print("RESULT: FAIL %s" % (err or "未知错误"))
                sys.exit(1)
            at, rt = res.get("accessToken", ""), res.get("refreshToken", "")
            who = res.get("phone") or "account"
            ok_v = False
            try:
                vr = L.verify_rt(rt, at)
                ok_v = vr[0] if isinstance(vr, tuple) else bool(vr)
                if ok_v and isinstance(vr, tuple) and len(vr) >= 3 and vr[1] and vr[2]:
                    at, rt = vr[1], vr[2]
            except Exception as e:
                print("刷新校验异常: %s" % str(e)[:120])
            upsert_token_line(who, "%s:%s:%s" % (who, at, rt))
            print("RESULT: OK 凭据已写入 %s（账号=%s，刷新校验=%s）"
                  % (TOKENS_FILE, who, "通过" if ok_v else "未通过"))
            sys.exit(0)
        except SystemExit:
            raise
        except Exception as e:
            print("RESULT: FAIL 异常 %s" % str(e)[:200])
            sys.exit(1)


# ══════════════════════════ 入口 ══════════════════════════

def main():
    argv = sys.argv[1:]
    mode = argv[0] if argv else ""
    if mode == "worker":
        task = "refresh" if "--task" in argv and argv[argv.index("--task") + 1] == "refresh" else "daily"
        cli_worker(task)
    elif mode == "auto":
        cli_auto()
    elif mode in ("sendcode", "login"):
        cli_sms(mode, argv[1] if len(argv) > 1 else "", argv[2] if len(argv) > 2 else "")
    elif mode == "browserlogin":
        cli_browser_login(int(argv[1]) if len(argv) > 1 and argv[1].isdigit() else 300)
    elif mode == "selftest-browserlogin":
        globals()["SELFTEST_BROWSER"] = True
        run_gui("账号")
    elif mode == "selftest-dialog":
        globals()["SELFTEST_DIALOG"] = True
        run_gui("账号")
    elif mode == "page":          # 开发用：直接打开指定页面截图检查，不做任何任务
        run_gui(argv[1] if len(argv) > 1 else "签到")
    elif mode == "selftest-login":
        globals()["SELFTEST_LOGIN_PHONE"] = argv[1] if len(argv) > 1 else ""
        startup_diagnostic()
        run_gui("账号")
    elif mode == "selftest":
        arg = argv[1] if len(argv) > 1 else None
        alias = {"signin": "签到", "accounts": "账号", "settings": "设置", "help": "帮助"}
        run_gui(alias.get(arg, arg))
    elif mode in ("", "--gui"):
        startup_diagnostic()
        run_gui()
    else:
        run_gui()


if __name__ == "__main__":
    main()
