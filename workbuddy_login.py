#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
🔐 WorkBuddy 短信验证码登录工具 (v2.1 · 插件接口版)
════════════════════════════════════════════════════════════════
输入手机号 → 自动发送验证码 → 输入收到的验证码 → 直接拿到 AT + RT

用法:
  python workbuddy_login.py                    # 交互式登录（推荐）
  python workbuddy_login.py 13800000000        # 指定手机号
  python workbuddy_login.py 13800000000 123456 # 指定手机号和验证码
  python workbuddy_login.py --verify           # 登录后用 RT 试刷新一次，验证可用性

输出格式（可直接用于 WORKBUDDY_REFRESH_TOKEN 环境变量）:
  手机号:AT:RT

说明:
  · 走官方插件登录接口 /v2/plugin/login/*，由服务端直接下发 accessToken / refreshToken，
    无需再解析 Keycloak 登录页表单，稳定可靠。
  · 输出前校验 AT/RT 结构；RT 不是合法 JWT 时拒绝生成环境变量行，避免把坏凭据带进主脚本。
  · 仅依赖 requests。
"""
import sys, os, json, time, base64, datetime
import requests

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass
try:
    from requests.packages.urllib3.exceptions import InsecureRequestWarning
    requests.packages.urllib3.disable_warnings(InsecureRequestWarning)
except Exception:
    pass

BASE = "https://www.workbuddy.cn"
SEND_SMS_URL = BASE + "/v2/plugin/login/send-sms"
LOGIN_URL = BASE + "/v2/plugin/login/token"
REFRESH_URL = "https://copilot.tencent.com/v2/plugin/auth/token/refresh"
# 浏览器登录（external-link 授权）：生成 state → 打开浏览器 → 轮询换 token
AUTH_STATE_URL = BASE + "/v2/plugin/auth/state?platform=workbuddy"
AUTH_TOKEN_URL = BASE + "/v2/plugin/auth/token?state=%s"
AUTH_STATE_PENDING = 11217          # 服务端："login ing..."（还没登完）
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/138.0.7204.251 Safari/537.36")

# 同一进程内复用连接与 Cookie：发送验证码和提交登录必须落在同一个会话里，
# 否则服务端风控会把「验证码发给 A 会话、B 会话来用」判为异常。
_SESSION = requests.Session()
LAST_ERROR_CODE = None      # 最近一次接口业务码，给界面做精确提示
LAST_ERROR_MSG = ""


def _headers():
    return {"Content-Type": "application/json", "Accept": "application/json, text/plain, */*",
            "Origin": BASE, "Referer": BASE + "/", "User-Agent": UA,
            "Accept-Language": "zh-CN,zh;q=0.9",
            # 插件调用官方的免鉴权标记（与官方 SDK 一致），避免被当成匿名可疑请求
            "X-No-Authorization": "true", "X-No-User-Id": "true",
            "X-No-Enterprise-Id": "true", "X-No-Department-Info": "true"}


def _remember_error(code, msg):
    global LAST_ERROR_CODE, LAST_ERROR_MSG
    LAST_ERROR_CODE, LAST_ERROR_MSG = code, str(msg or "")


def send_sms(phone):
    """发送短信验证码。返回 (ok, 提示信息)"""
    print("[2/5] 发送短信验证码到 %s ..." % phone)
    try:
        r = _SESSION.post(SEND_SMS_URL, headers=_headers(), json={"phone": phone},
                          timeout=20, verify=False)
        d = r.json()
    except Exception as e:
        print("  ⚠️ 发送请求异常: %s" % str(e)[:80])
        _remember_error(None, str(e)[:80])
        return False, str(e)[:80]
    if d.get("code") == 0:
        exp = (d.get("data") or {}).get("expires_in", 300)
        print("  ✅ 验证码已发送 (有效期 %s 秒)" % exp)
        _remember_error(0, "")
        return True, ""
    msg = d.get("msg", "未知错误")
    print("  ❌ 发送失败: %s" % msg)
    _remember_error(d.get("code"), msg)
    low = str(msg).lower()
    if "keycloak spi" in low or "400" in low:
        print("  💡 手机号可能格式有误，或该号码暂不支持短信登录")
    elif "频繁" in str(msg) or "frequent" in low or "too many" in low:
        print("  💡 发送过于频繁，请稍后再试")
    return False, msg


def login(phone, sms_code):
    """用手机号+验证码登录，返回 dict 或 None"""
    print("[3/5] 提交登录...")
    try:
        r = _SESSION.post(LOGIN_URL, headers=_headers(),
                          json={"login_method": "phone", "phone": phone, "sms_code": sms_code},
                          timeout=30, verify=False)
        d = r.json()
    except Exception as e:
        print("  ❌ 登录请求异常: %s" % str(e)[:80])
        _remember_error(None, str(e)[:80])
        return None
    if d.get("code") != 0:
        msg = d.get("msg", "未知错误")
        print("  ❌ 登录失败: %s" % msg)
        _remember_error(d.get("code"), msg)
        low = str(msg).lower()
        if "risk_control" in low or "12154" in str(d.get("code")) or "风控" in str(msg):
            print("  💡 服务端风控拦截（不是验证码错误）。改用「浏览器登录」可绕过；"
                  "或等 10~30 分钟、期间不要再点发送/登录")
        elif "code" in low or "验证码" in str(msg) or "expire" in low:
            print("  💡 验证码可能已过期或输入有误，请重新发送后尽快输入")
        return None
    data = d.get("data") or {}
    at = data.get("accessToken") or data.get("access_token") or ""
    rt = data.get("refreshToken") or data.get("refresh_token") or ""
    if not at or not rt:
        print("  ❌ 响应缺少 accessToken / refreshToken: %s" % json.dumps(data, ensure_ascii=False)[:200])
        return None
    print("  ✅ 登录成功!")
    return {"phone": phone, "accessToken": at, "refreshToken": rt, "raw": data}


def _jwt(tok):
    try:
        pay = tok.split(".")[1]
        pay += "=" * (4 - len(pay) % 4)
        return json.loads(base64.urlsafe_b64decode(pay))
    except Exception:
        return {}


def _token_report(tok):
    """返回凭据的安全结构摘要，不包含 token 原文。"""
    tok = str(tok or "").strip()
    report = {
        "length": len(tok),
        "jwt": bool(tok.startswith("eyJ") and tok.count(".") == 2),
        "typ": "",
        "iss": "",
    }
    if not report["jwt"]:
        return report
    payload = _jwt(tok)
    report["typ"] = str(payload.get("typ") or "")
    report["iss"] = str(payload.get("iss") or "")
    return report


def validate_credentials(at, rt):
    """校验登录工具拿到的 AT/RT，返回可执行的错误列表。"""
    allowed_issuers = {
        "https://www.codebuddy.cn/auth/realms/copilot",
        "https://www.workbuddy.cn/auth/realms/copilot",
        "https://copilot.tencent.com/auth/realms/copilot",
    }
    errors = []
    for name, tok, expected_typ in (("AT", at, "Bearer"), ("RT", rt, "Offline")):
        report = _token_report(tok)
        if not report["jwt"]:
            errors.append(
                "%s 不是 eyJ 开头的三段式 JWT（长度 %d）；"
                "登录接口返回了错误字段或被截断，拒绝输出环境变量"
                % (name, report["length"])
            )
            continue
        if report["typ"] and report["typ"] != expected_typ:
            errors.append(
                "%s 的 typ=%s（应为 %s）；AT/RT 可能写反或粘错字段"
                % (name, report["typ"], expected_typ)
            )
        if report["iss"] and report["iss"] not in allowed_issuers:
            errors.append(
                "%s 的签发域是 %s，不是已知国内 WorkBuddy 签发域"
                % (name, report["iss"][:100])
            )
    return errors


def verify_rt(rt, at=""):
    """用 RT 调一次刷新接口，返回 (成功, 新 AT, 新 RT)。"""
    print("[5/5] 验证刷新令牌...")
    try:
        headers = {"X-Refresh-Token": rt,
                   "X-Auth-Refresh-Source": "plugin",
                   "Content-Type": "application/json"}
        at = str(at or "").strip()
        if at:
            headers["Authorization"] = "Bearer " + at
            uid = str(_jwt(at).get("sub") or "").strip()
            if uid:
                headers["X-User-Id"] = uid
        r = requests.post(REFRESH_URL, headers=headers,
                          json={}, timeout=20, verify=False)
        d = r.json()
        inner = d.get("data") or {}
        if d.get("code") == 0 and inner.get("accessToken"):
            print("  ✅ 刷新令牌可用（已成功换发新 AT）")
            return True, inner["accessToken"], inner.get("refreshToken") or rt
        print("  ⚠️ 刷新验证未通过: %s" % str(d.get("msg", ""))[:80])
    except Exception as e:
        print("  ⚠️ 刷新验证异常: %s" % str(e)[:80])
    return False, "", ""


def _open_url(url):
    """用系统默认浏览器打开链接，返回是否成功"""
    try:
        if os.name == "nt":
            os.startfile(url)          # noqa: S606 - 打开浏览器，不是执行程序
            return True
    except Exception as e:
        print("  ⚠️ startfile 打开失败: %s" % str(e)[:80])
    try:
        import webbrowser
        return bool(webbrowser.open(url, new=2))
    except Exception as e:
        print("  ⚠️ webbrowser 打开失败: %s" % str(e)[:80])
    return False


def account_from_token(at):
    """从 AT 里取账号标识（手机号/昵称），用于 tokens.txt 的第一列"""
    payload = _jwt(at)
    for key in ("preferred_username", "phone_number", "email", "nickname", "sub"):
        val = str(payload.get(key) or "").strip()
        if val:
            return val
    return "account"


def browser_login(timeout=300, open_browser=True, on_status=None, should_stop=None, on_url=None):
    """浏览器登录（官方 external-link 授权流程，推荐）

    1) POST /v2/plugin/auth/state 拿到 state + authUrl
    2) 打开浏览器让用户自己登录（微信扫码 / 手机号 / 邮箱都行）
    3) 每 2 秒轮询 /v2/plugin/auth/token?state=... 直到服务端下发 AT/RT

    返回 (result_dict|None, 错误说明, auth_url)
    """
    def status(msg):
        print("  " + msg)
        if on_status:
            try:
                on_status(msg)
            except Exception:
                pass

    global LAST_ERROR_CODE, LAST_ERROR_MSG
    LAST_ERROR_CODE, LAST_ERROR_MSG = None, ""

    print("[1/4] 申请登录链接...")
    try:
        r = _SESSION.post(AUTH_STATE_URL, headers=_headers(), json={}, timeout=25, verify=False)
        d = r.json()
    except Exception as e:
        msg = "申请登录链接失败: %s" % str(e)[:100]
        print("  ❌ " + msg)
        _remember_error(None, msg)
        return None, msg, ""

    if d.get("code") != 0:
        msg = "申请登录链接失败: %s" % d.get("msg", "未知错误")
        print("  ❌ " + msg)
        _remember_error(d.get("code"), d.get("msg"))
        return None, msg, ""

    data = d.get("data") or {}
    state = str(data.get("state") or "").strip()
    auth_url = str(data.get("authUrl") or "").strip()
    if not state or not auth_url:
        msg = "接口没有返回登录地址，请重试"
        print("  ❌ " + msg)
        _remember_error(d.get("code"), msg)
        return None, msg, ""

    print("[2/4] 登录地址: %s" % auth_url)
    if on_url:
        try:
            on_url(auth_url)
        except Exception:
            pass
    if open_browser:
        status("🌐 已打开浏览器，请在页面里完成登录（微信扫码 / 手机号 / 邮箱都可以）")
        if not _open_url(auth_url):
            status("⚠️ 浏览器没自动打开，请手动复制上面的链接到浏览器访问")

    print("[3/4] 等待浏览器登录完成...")
    deadline = time.time() + max(30, int(timeout))
    last_note = 0
    while time.time() < deadline:
        if should_stop and should_stop():
            return None, "已取消登录", auth_url
        time.sleep(2)
        try:
            r = _SESSION.get(AUTH_TOKEN_URL % state, headers=_headers(), timeout=15, verify=False)
            d = r.json()
        except Exception as e:
            print("  ⚠️ 轮询异常: %s" % str(e)[:80])
            continue
        code = d.get("code")
        if code == 0:
            inner = d.get("data") or {}
            at = inner.get("accessToken") or inner.get("access_token") or ""
            rt = inner.get("refreshToken") or inner.get("refresh_token") or ""
            if not at or not rt:
                msg = "服务端返回的凭据不完整，请重试"
                print("  ❌ " + msg)
                _remember_error(code, msg)
                return None, msg, auth_url
            who = account_from_token(at)
            print("[4/4] ✅ 浏览器登录成功，账号: %s" % who)
            _remember_error(0, "")
            return {"phone": who, "accessToken": at, "refreshToken": rt, "raw": inner}, "", auth_url
        if code == AUTH_STATE_PENDING:
            left = int(deadline - time.time())
            if time.time() - last_note >= 15:
                last_note = time.time()
                status("⏳ 等待浏览器完成登录（剩余约 %d 秒）" % max(0, left))
            continue
        msg = "登录失败: %s" % d.get("msg", "未知错误")
        print("  ❌ " + msg)
        _remember_error(code, d.get("msg"))
        return None, msg, auth_url

    msg = "等待超时（%d 秒）——浏览器里没完成登录，可重试" % int(timeout)
    print("  ❌ " + msg)
    _remember_error(None, msg)
    return None, msg, auth_url


def main():
    print("╔══════════════════════════════════════════════╗")
    print("║ 🔐 WorkBuddy 短信验证码登录工具 (插件接口版)   ║")
    print("║ 输入手机号 → 收验证码 → 获取 Token            ║")
    print("╚══════════════════════════════════════════════╝")

    args = [a for a in sys.argv[1:] if a != "--verify"]
    do_verify = "--verify" in sys.argv
    do_browser = "--browser" in sys.argv
    args = [a for a in args if a != "--browser"]

    if do_browser:
        res, err, _url = browser_login()
        if not res:
            print("\n❌ %s" % err)
            return 1
        phone = res["phone"]
        at, rt = res["accessToken"], res["refreshToken"]
        errors = validate_credentials(at, rt)
        if errors:
            for error in errors:
                print("  ❌ %s" % error)
            return 1
        print("✅ 将下面的值追加到 WORKBUDDY_REFRESH_TOKEN 变量")
        print("%s:%s:%s" % (phone, at, rt))
        return 0

    phone = args[0] if len(args) > 0 else ""
    sms_code = args[1] if len(args) > 1 else None

    if not phone:
        phone = input("📱 请输入手机号: ").strip()
    if not phone:
        print("❌ 手机号不能为空")
        return 1

    print("[1/5] 准备登录...")
    print("  ✅ 目标: %s" % BASE)

    if not sms_code:
        ok, _ = send_sms(phone)
        if not ok:
            return 1
        sms_code = input("  📱 请输入收到的验证码: ").strip()
        if not sms_code:
            print("  ❌ 验证码不能为空")
            return 1
    else:
        print("[2/5] 使用命令行提供的验证码")

    res = login(phone, sms_code)
    if not res:
        print("\n❌ 登录失败")
        return 1

    at, rt = res["accessToken"], res["refreshToken"]
    print("[4/5] 校验凭据结构...")
    errors = validate_credentials(at, rt)
    if errors:
        for error in errors:
            print("  ❌ %s" % error)
        print("  ⛔ 未生成环境变量行，也未保存 wb_login_result.json；请重新登录或反馈登录接口响应字段")
        return 1
    at_report = _token_report(at)
    rt_report = _token_report(rt)
    print("  ✅ AT: JWT typ=%s length=%d" % (at_report["typ"] or "?", at_report["length"]))
    print("  ✅ RT: JWT typ=%s length=%d" % (rt_report["typ"] or "?", rt_report["length"]))

    if do_verify:
        ok, new_at, new_rt = verify_rt(rt, at)
        if not ok:
            print("  ⛔ 刷新验证失败，未生成环境变量行")
            return 1
        at, rt = new_at, new_rt
        errors = validate_credentials(at, rt)
        if errors:
            for error in errors:
                print("  ❌ %s" % error)
            print("  ⛔ 刷新后的凭据结构仍无效，未生成环境变量行")
            return 1
    else:
        print("[5/5] 完成!")

    j = _jwt(at)
    exp = j.get("exp", 0)
    exp_str = datetime.datetime.fromtimestamp(exp).strftime("%Y-%m-%d %H:%M") if exp else "?"
    print("  ✅ 身份: %s | AT 过期: %s" % (j.get("preferred_username", phone), exp_str))

    env_line = "%s:%s:%s" % (phone, at, rt)
    print("\n" + "═" * 60)
    print("✅ 将下面的值追加到 WORKBUDDY_REFRESH_TOKEN 变量")
    print("═" * 60)
    print(env_line)
    print("═" * 60)

    result = {"phone": phone, "access_token": at, "refresh_token": rt,
              "env_line": env_line, "login_at": time.strftime("%Y-%m-%d %H:%M:%S")}
    save_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), "wb_login_result.json")
    results = []
    if os.path.exists(save_file):
        try:
            results = json.load(open(save_file, encoding="utf-8"))
        except Exception:
            results = []
    results.append(result)
    with open(save_file, "w", encoding="utf-8") as f:
        json.dump(results, f, ensure_ascii=False, indent=1)
    print("📁 结果已保存到: %s" % save_file)
    return 0


if __name__ == "__main__":
    sys.exit(main())
