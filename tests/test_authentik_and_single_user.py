import base64
import hashlib
import importlib.util
import os
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlparse

import yaml

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))


def _ensure_stubs():
    if "log" not in sys.modules:
        log_mod = types.ModuleType("log")
        log_mod.info = lambda *a, **k: None
        log_mod.warn = lambda *a, **k: None
        log_mod.error = lambda *a, **k: None
        log_mod.debug = lambda *a, **k: None
        sys.modules["log"] = log_mod

    if "requests" not in sys.modules:
        req_mod = types.ModuleType("requests")

        class _RequestException(Exception):
            pass

        req_mod.RequestException = _RequestException
        req_mod.request = MagicMock()
        sys.modules["requests"] = req_mod

    if "jwt" not in sys.modules:
        jwt_mod = types.ModuleType("jwt")
        jwt_mod.decode = MagicMock(return_value={})
        sys.modules["jwt"] = jwt_mod

    if "config" not in sys.modules:
        cfg_mod = types.ModuleType("config")
        cfg_mod.Config = MagicMock
        sys.modules["config"] = cfg_mod

    if "app" not in sys.modules:
        app_pkg = types.ModuleType("app")
        app_pkg.__path__ = [str(ROOT_DIR / "app")]
        sys.modules["app"] = app_pkg

    if "app.conf" not in sys.modules:
        conf_mod = types.ModuleType("app.conf")
        conf_mod.SystemConfig = MagicMock
        conf_mod.ModuleConf = MagicMock
        sys.modules["app.conf"] = conf_mod

    if "app.utils" not in sys.modules:
        utils_pkg = types.ModuleType("app.utils")
        utils_pkg.__path__ = [str(ROOT_DIR / "app" / "utils")]
        sys.modules["app.utils"] = utils_pkg

    if "app.utils.types" not in sys.modules:
        spec = importlib.util.spec_from_file_location(
            "app.utils.types",
            str(ROOT_DIR / "app" / "utils" / "types.py"),
        )
        types_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(types_mod)
        sys.modules["app.utils.types"] = types_mod


class _FakeSystemConfig:
    def __init__(self, store):
        self._store = store

    def get(self, key=None):
        if key is None:
            return dict(self._store)
        k = key.value if hasattr(key, "value") else key
        return self._store.get(k)

    def set(self, key, value):
        k = key.value if hasattr(key, "value") else key
        self._store[k] = value


class _FakeConfig:
    def __init__(self, cfg_dict):
        self._cfg = cfg_dict

    def get_config(self, node=None):
        if not node:
            return self._cfg
        return self._cfg.get(node, {})

    def get_proxies(self):
        return self._cfg.get("app", {}).get("proxies") or {}


class _FakeResp:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload
        self.text = text

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


class TestAuthentikAndSingleUser(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        _ensure_stubs()
        from web.backend import authentik as authentik_mod
        cls.authentik = authentik_mod

    def setUp(self):
        self.authentik.clear_discovery_cache()

    def test_local_login_env_switch(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(self.authentik.is_local_login_disabled())
        for truthy in ("true", "TRUE", "1", "yes", "on"):
            with patch.dict(os.environ, {"NASTOOL_DISABLE_LOCAL_LOGIN": truthy}, clear=True):
                self.assertTrue(self.authentik.is_local_login_disabled())
        for falsy in ("false", "0", "no", ""):
            with patch.dict(os.environ, {"NASTOOL_DISABLE_LOCAL_LOGIN": falsy}, clear=True):
                self.assertFalse(self.authentik.is_local_login_disabled())

    def test_discovery_pkce_and_userinfo_exchange(self):
        cfg = _FakeConfig({
            "authentik": {
                "enable": True,
                "issuer": "https://auth.example.com/application/o/nastool/",
                "client_id": "cid-123",
                "client_secret": "csec-456",
                "button_text": "用 Authentik 登录",
            }
        })
        discovery_doc = {
            "issuer": "https://auth.example.com/application/o/nastool/",
            "authorization_endpoint": "https://auth.example.com/application/o/authorize/",
            "token_endpoint": "https://auth.example.com/application/o/token/",
            "userinfo_endpoint": "https://auth.example.com/application/o/userinfo/",
            "token_endpoint_auth_methods_supported": ["client_secret_basic", "client_secret_post"],
        }

        def fake_request(method, url, **kwargs):
            if url.endswith("/.well-known/openid-configuration"):
                return _FakeResp(200, discovery_doc)
            if url == discovery_doc["token_endpoint"]:
                self.assertEqual(kwargs.get("auth"), ("cid-123", "csec-456"))
                self.assertEqual(kwargs["data"]["grant_type"], "authorization_code")
                self.assertEqual(kwargs["data"]["code"], "auth-code-999")
                return _FakeResp(200, {"access_token": "tok-abc", "id_token": "hdr.payload.sig"})
            if url == discovery_doc["userinfo_endpoint"]:
                self.assertEqual(kwargs["headers"]["Authorization"], "Bearer tok-abc")
                return _FakeResp(200, {
                    "sub": "authentik-sub-1",
                    "preferred_username": "feimao",
                    "email": "feimao@example.com",
                    "name": "Feimao",
                })
            raise AssertionError(f"Unexpected URL: {url}")

        with patch.object(self.authentik, "Config", return_value=cfg), \
             patch.object(self.authentik.requests, "request", side_effect=fake_request):
            auth_url, session_payload, err = self.authentik.build_authorize_url(
                callback_url="http://192.168.0.11:3000/auth/authentik/callback",
                mode="login",
                next_page="index",
            )
            self.assertIsNone(err)
            parsed = urlparse(auth_url)
            qs = parse_qs(parsed.query)
            self.assertEqual(qs["client_id"][0], "cid-123")
            self.assertEqual(qs["code_challenge_method"][0], "S256")
            expected_challenge = base64.urlsafe_b64encode(
                hashlib.sha256(session_payload["code_verifier"].encode("ascii")).digest()
            ).rstrip(b"=").decode("ascii")
            self.assertEqual(qs["code_challenge"][0], expected_challenge)

            with patch.object(self.authentik.jwt, "decode", return_value={
                "sub": "authentik-sub-1",
                "nonce": session_payload["nonce"],
            }):
                claims, ex_err = self.authentik.exchange_and_get_userinfo(
                    code="auth-code-999",
                    state=session_payload["state"],
                    session_payload=session_payload,
                )
            self.assertIsNone(ex_err)
            self.assertEqual(claims["sub"], "authentik-sub-1")
            self.assertEqual(claims["username"], "feimao")
            self.assertEqual(claims["email"], "feimao@example.com")

            # Reject tampered state
            bad_claims, bad_err = self.authentik.exchange_and_get_userinfo(
                code="auth-code-999",
                state="wrong-state",
                session_payload=session_payload,
            )
            self.assertIsNone(bad_claims)
            self.assertIn("state", bad_err)

    def test_binding_verification_blocks_unbound_or_other_users(self):
        store = {}
        fake_sc = _FakeSystemConfig(store)
        with patch.object(self.authentik, "SystemConfig", return_value=fake_sc):
            with patch.dict(os.environ, {"NASTOOL_DISABLE_LOCAL_LOGIN": "true"}, clear=True):
                ok, err = self.authentik.verify_bound_user({"sub": "sub-1", "username": "feimao"})
                self.assertFalse(ok)
                self.assertIn("尚未绑定", err)
                self.assertIn("环境变量", err)

            self.authentik.save_binding(
                {"sub": "sub-1", "username": "feimao", "email": "a@b.com", "name": "Feimao"},
                issuer="https://auth.example.com/application/o/nastool/",
            )
            self.assertEqual(self.authentik.get_binding()["sub"], "sub-1")

            # Same username but different sub must be rejected!
            ok_other, err_other = self.authentik.verify_bound_user({"sub": "sub-evil", "username": "feimao"})
            self.assertFalse(ok_other)
            self.assertIn("不匹配", err_other)

            ok_self, err_self = self.authentik.verify_bound_user({"sub": "sub-1", "username": "renamed"})
            self.assertTrue(ok_self)
            self.assertIsNone(err_self)

            self.authentik.clear_binding()
            self.assertEqual(self.authentik.get_binding(), {})

    def test_user_management_removed_and_config_templates_valid(self):
        self.assertFalse((ROOT_DIR / "web" / "templates" / "setting" / "users.html").exists())

        with open(ROOT_DIR / "config" / "config.yaml", "r", encoding="utf-8") as f:
            cfg_data = yaml.safe_load(f)
        self.assertIn("authentik", cfg_data)
        self.assertFalse(cfg_data["authentik"]["enable"])

        with open(ROOT_DIR / "docker" / "compose.yml", "r", encoding="utf-8") as f:
            compose_data = yaml.safe_load(f)
        env_list = compose_data["services"]["nas-tools"]["environment"]
        self.assertTrue(any("NASTOOL_DISABLE_LOCAL_LOGIN" in str(item) for item in env_list))

        pro_user_src = (ROOT_DIR / "web" / "backend" / "pro_user.py").read_text(encoding="utf-8")
        self.assertNotIn("'page': 'users'", pro_user_src)

        main_src = (ROOT_DIR / "web" / "main.py").read_text(encoding="utf-8")
        self.assertNotIn("@App.route('/users'", main_src)
        self.assertIn("@App.route('/auth/authentik/login'", main_src)
        self.assertIn("@App.route('/auth/authentik/bind'", main_src)
        self.assertIn("@App.route('/auth/authentik/callback'", main_src)
        self.assertIn("is_local_login_disabled()", main_src)

        action_src = (ROOT_DIR / "web" / "action.py").read_text(encoding="utf-8")
        self.assertNotIn('"user_manager"', action_src)
        self.assertNotIn('"get_users"', action_src)
        self.assertIn('"authentik_test"', action_src)
        self.assertIn('"authentik_unbind"', action_src)

        apiv1_src = (ROOT_DIR / "web" / "apiv1.py").read_text(encoding="utf-8")
        self.assertNotIn("@user.route('/manage')", apiv1_src)
        self.assertNotIn("@user.route('/list')", apiv1_src)
        self.assertIn("is_local_login_disabled()", apiv1_src)

        basic_html = (ROOT_DIR / "web" / "templates" / "setting" / "basic.html").read_text(encoding="utf-8")
        self.assertIn('id="authentik.issuer"', basic_html)
        self.assertIn('id="authentik.enable"', basic_html)
        self.assertIn("data-authentik-callback", basic_html)
        self.assertIn("bind_authentik()", basic_html)


if __name__ == "__main__":
    unittest.main()
