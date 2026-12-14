import base64
import datetime
import hashlib
import ipaddress
import os
import secrets
import threading
import time
from urllib.parse import urlencode, urlparse

import jwt
import requests

import log
from app.conf import SystemConfig
from app.utils.types import SystemConfigKey
from config import Config


_DISCOVERY_CACHE = {}
_DISCOVERY_LOCK = threading.Lock()
_DISCOVERY_TTL_SECONDS = 300
_OIDC_STATE_TTL_SECONDS = 600
_REQUEST_TIMEOUT_SECONDS = 15


def is_local_login_disabled() -> bool:
    """检查是否通过环境变量禁用了本地账号密码登录。"""
    val = str(os.environ.get("NASTOOL_DISABLE_LOCAL_LOGIN") or "").strip().lower()
    return val in ("1", "true", "yes", "on")


def get_authentik_config(override=None) -> dict:
    """获取规范化后的 Authentik OIDC 配置。"""
    raw = dict(Config().get_config("authentik") or {})
    if isinstance(override, dict):
        for key, value in override.items():
            if value is not None:
                raw[key] = value
    enable_raw = raw.get("enable", False)
    if isinstance(enable_raw, str):
        enable = enable_raw.strip().lower() in ("1", "true", "yes", "on")
    else:
        enable = bool(enable_raw)
    button_text = str(raw.get("button_text") or "").strip() or "使用 Authentik 登录"
    return {
        "enable": enable,
        "issuer": str(raw.get("issuer") or "").strip(),
        "client_id": str(raw.get("client_id") or "").strip(),
        "client_secret": str(raw.get("client_secret") or "").strip(),
        "button_text": button_text,
    }


def is_authentik_enabled(cfg=None) -> bool:
    """判断是否已启用并填写了基本的 Authentik 参数。"""
    conf = cfg if isinstance(cfg, dict) else get_authentik_config()
    return bool(conf.get("enable") and conf.get("issuer") and conf.get("client_id"))


def clear_discovery_cache():
    """清空 OIDC Discovery 内存缓存。"""
    with _DISCOVERY_LOCK:
        _DISCOVERY_CACHE.clear()


def normalize_discovery_url(issuer: str):
    """校验并拼接 OpenID Connect Discovery 地址。"""
    text = str(issuer or "").strip()
    if not text:
        return None, None, "请先填写 Authentik Issuer / Discovery 地址"
    parsed = urlparse(text)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None, None, "Issuer 地址格式无效，必须以 http:// 或 https:// 开头"
    clean_url = text.rstrip("/")
    suffix = "/.well-known/openid-configuration"
    if clean_url.endswith(suffix):
        return clean_url, clean_url[:-len(suffix)].rstrip("/"), None
    return f"{clean_url}{suffix}", clean_url, None


def _is_private_host(url: str) -> bool:
    """判断目标地址主机名是否为内网/回环地址（用于代理回退保护）。"""
    host = (urlparse(url).hostname or "").strip().lower()
    if not host or host in ("localhost", "127.0.0.1", "::1"):
        return True
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_private or ip.is_loopback or ip.is_link_local
    except ValueError:
        return False


def _request(method: str, url: str, **kwargs):
    """发起 HTTP 请求：先直连，外网地址失败且配置了代理时自动回退代理。"""
    kwargs.setdefault("timeout", _REQUEST_TIMEOUT_SECONDS)
    kwargs.setdefault("verify", False)
    try:
        return requests.request(method, url, proxies=None, **kwargs), None
    except requests.RequestException as direct_err:
        proxies = Config().get_proxies() or {}
        has_proxy = bool(proxies.get("http") or proxies.get("https"))
        if has_proxy and not _is_private_host(url):
            try:
                return requests.request(method, url, proxies=proxies, **kwargs), None
            except requests.RequestException as proxy_err:
                return None, str(proxy_err)
        return None, str(direct_err)


def discover(issuer: str = None, cfg: dict = None, force_refresh: bool = False):
    """拉取并缓存 OIDC Discovery 文档。"""
    conf = cfg if isinstance(cfg, dict) else get_authentik_config()
    discovery_url, _, err = normalize_discovery_url(issuer if issuer is not None else conf.get("issuer"))
    if err:
        return None, err

    now = time.monotonic()
    if not force_refresh:
        with _DISCOVERY_LOCK:
            cached = _DISCOVERY_CACHE.get(discovery_url)
            if cached and cached[0] > now:
                return cached[1], None

    resp, req_err = _request("GET", discovery_url)
    if req_err or resp is None:
        return None, f"无法连接 Authentik Discovery 地址：{req_err or '无响应'}"
    if resp.status_code != 200:
        return None, f"Authentik Discovery 返回异常状态码 HTTP {resp.status_code}"
    try:
        doc = resp.json()
    except Exception:
        return None, "Authentik Discovery 返回内容不是有效的 JSON"

    if not isinstance(doc, dict) or not doc.get("authorization_endpoint") or not doc.get("token_endpoint"):
        return None, "Authentik Discovery 缺少 authorization_endpoint 或 token_endpoint"

    with _DISCOVERY_LOCK:
        _DISCOVERY_CACHE[discovery_url] = (now + _DISCOVERY_TTL_SECONDS, doc)
    return doc, None


def test_connection(cfg_override=None) -> dict:
    """测试当前（或表单临时传入的）Authentik 配置连通性。"""
    conf = get_authentik_config(override=cfg_override)
    if not conf.get("issuer"):
        return {"code": -1, "msg": "请先填写 Authentik Issuer / Discovery 地址"}
    if not conf.get("client_id"):
        return {"code": -1, "msg": "请先填写 Client ID"}
    doc, err = discover(cfg=conf, force_refresh=True)
    if err:
        return {"code": -1, "msg": err}
    issuer_label = doc.get("issuer") or conf.get("issuer")
    return {
        "code": 0,
        "msg": f"连接成功！已识别 OIDC 服务：{issuer_label}"
    }


def _pkce_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def build_authorize_url(callback_url: str, mode: str = "login", next_page: str = "", cfg: dict = None):
    """构造跳转 Authentik 的 OIDC 授权地址及单次 Session 校验载荷。"""
    conf = cfg if isinstance(cfg, dict) else get_authentik_config()
    if not conf.get("client_id"):
        return None, None, "尚未配置 Authentik Client ID"
    doc, err = discover(cfg=conf)
    if err:
        return None, None, err

    state = secrets.token_urlsafe(24)
    nonce = secrets.token_urlsafe(24)
    code_verifier = secrets.token_urlsafe(48)

    params = {
        "response_type": "code",
        "client_id": conf["client_id"],
        "redirect_uri": callback_url,
        "scope": "openid profile email",
        "state": state,
        "nonce": nonce,
        "code_challenge": _pkce_challenge(code_verifier),
        "code_challenge_method": "S256",
    }
    auth_endpoint = doc["authorization_endpoint"]
    sep = "&" if "?" in auth_endpoint else "?"
    authorize_url = f"{auth_endpoint}{sep}{urlencode(params)}"

    session_payload = {
        "state": state,
        "nonce": nonce,
        "code_verifier": code_verifier,
        "mode": mode,
        "next": str(next_page or "").lstrip("/"),
        "redirect_uri": callback_url,
        "created_at": time.time(),
    }
    return authorize_url, session_payload, None


def _decode_id_token_unverified(id_token: str) -> dict:
    """解析 id_token 载荷（服务端直连 Token 端点换得，用于读取补充字段与比对 nonce）。"""
    if not id_token:
        return {}
    try:
        claims = jwt.decode(id_token, options={"verify_signature": False})
        return claims if isinstance(claims, dict) else {}
    except Exception:
        return {}


def exchange_and_get_userinfo(code: str, state: str, session_payload: dict, cfg: dict = None):
    """校验 state 并向 Authentik 换取 Token 与用户信息。"""
    if not isinstance(session_payload, dict) or not session_payload.get("state"):
        return None, "登录会话已过期或无效，请重试"

    created_at = float(session_payload.get("created_at") or 0)
    if time.time() - created_at > _OIDC_STATE_TTL_SECONDS:
        return None, "Authentik 登录已超时，请重新发起"

    expected_state = str(session_payload.get("state") or "")
    if not state or not secrets.compare_digest(expected_state, str(state)):
        return None, "安全校验（state）失败，请重试"

    if not code:
        return None, "Authentik 未返回授权码（code）"

    conf = cfg if isinstance(cfg, dict) else get_authentik_config()
    doc, err = discover(cfg=conf)
    if err:
        return None, err

    token_data_form = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": session_payload.get("redirect_uri") or "",
        "code_verifier": session_payload.get("code_verifier") or "",
    }
    auth_methods = doc.get("token_endpoint_auth_methods_supported") or []
    client_secret = conf.get("client_secret") or ""
    request_auth = None
    if client_secret:
        if "client_secret_basic" in auth_methods or not auth_methods:
            request_auth = (conf["client_id"], client_secret)
        else:
            token_data_form["client_id"] = conf["client_id"]
            token_data_form["client_secret"] = client_secret
    else:
        token_data_form["client_id"] = conf["client_id"]

    token_resp, req_err = _request(
        "POST",
        doc["token_endpoint"],
        data=token_data_form,
        auth=request_auth,
        headers={"Accept": "application/json"},
    )
    if req_err or token_resp is None:
        return None, f"向 Authentik 换取 Token 失败：{req_err or '无响应'}"
    if token_resp.status_code != 200:
        detail = ""
        try:
            err_json = token_resp.json()
            detail = err_json.get("error_description") or err_json.get("error") or ""
        except Exception:
            detail = (token_resp.text or "")[:120]
        return None, f"Authentik Token 端点拒绝请求（HTTP {token_resp.status_code}）：{detail}"

    try:
        token_json = token_resp.json()
    except Exception:
        return None, "Authentik 返回的 Token 响应不是有效的 JSON"

    access_token = token_json.get("access_token")
    id_token = token_json.get("id_token")
    id_claims = _decode_id_token_unverified(id_token)
    expected_nonce = str(session_payload.get("nonce") or "")
    if id_claims and "nonce" in id_claims:
        if not expected_nonce or not secrets.compare_digest(expected_nonce, str(id_claims.get("nonce") or "")):
            return None, "安全校验（nonce）失败，请重试"

    userinfo_claims = {}
    userinfo_endpoint = doc.get("userinfo_endpoint")
    if userinfo_endpoint and access_token:
        ui_resp, ui_err = _request(
            "GET",
            userinfo_endpoint,
            headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"},
        )
        if ui_resp is not None and ui_resp.status_code == 200:
            try:
                parsed = ui_resp.json()
                if isinstance(parsed, dict):
                    userinfo_claims = parsed
            except Exception:
                userinfo_claims = {}
        elif not id_claims:
            return None, f"获取 Authentik 用户信息失败：{ui_err or f'HTTP {ui_resp.status_code}'}"

    merged = {}
    merged.update(id_claims)
    merged.update(userinfo_claims)
    if id_claims.get("sub") and userinfo_claims.get("sub") and str(id_claims["sub"]) != str(userinfo_claims["sub"]):
        return None, "Authentik 返回的用户身份不一致，请重试"

    sub = str(merged.get("sub") or "").strip()
    if not sub:
        return None, "Authentik 未返回用户唯一标识（sub），请检查 OAuth Scope 是否包含 openid"

    username = (
        merged.get("preferred_username")
        or merged.get("nickname")
        or merged.get("name")
        or merged.get("email")
        or sub
    )
    return {
        "sub": sub,
        "username": str(username).strip(),
        "email": str(merged.get("email") or "").strip(),
        "name": str(merged.get("name") or "").strip(),
    }, None


def get_binding() -> dict:
    """获取当前已绑定的 Authentik 账号信息。"""
    data = SystemConfig().get(SystemConfigKey.AuthentikBinding)
    if isinstance(data, dict) and data.get("sub"):
        return data
    return {}


def save_binding(claims: dict, issuer: str = "") -> dict:
    """保存 Authentik 账号绑定信息到数据库。"""
    binding = {
        "sub": str(claims.get("sub") or "").strip(),
        "username": str(claims.get("username") or "").strip(),
        "email": str(claims.get("email") or "").strip(),
        "name": str(claims.get("name") or "").strip(),
        "issuer": str(issuer or "").strip(),
        "bound_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    SystemConfig().set(SystemConfigKey.AuthentikBinding, binding)
    log.info(f"【Authentik】已绑定账号：{binding['username']} (sub={binding['sub']})")
    return binding


def clear_binding():
    """解除当前 Authentik 账号绑定。"""
    SystemConfig().set(SystemConfigKey.AuthentikBinding, {})
    log.info("【Authentik】已解除账号绑定")


def verify_bound_user(claims: dict):
    """校验本次 Authentik 登录返回的用户是否为已绑定的本人账号。"""
    binding = get_binding()
    if not binding or not binding.get("sub"):
        hint = "尚未绑定 Authentik 账号，请先使用本地账号登录后在「基础设置」中绑定"
        if is_local_login_disabled():
            hint += "（当前已通过环境变量禁用本地登录，请先临时改回 false 完成绑定）"
        return False, hint
    incoming_sub = str((claims or {}).get("sub") or "").strip()
    if not incoming_sub or not secrets.compare_digest(str(binding["sub"]), incoming_sub):
        log.warn(
            f"【Authentik】拒绝未绑定账号登录：incoming={claims.get('username')} (sub={incoming_sub})，"
            f"expected={binding.get('username')}"
        )
        return False, "该 Authentik 账号与当前系统绑定的账号不匹配，已拒绝登录"
    return True, None
