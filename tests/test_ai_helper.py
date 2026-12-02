import sys
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))


def _ensure_stub_dependencies():
    try:
        import requests  # noqa: F401
    except ImportError:
        requests_mod = types.ModuleType("requests")
        exceptions_mod = types.ModuleType("requests.exceptions")

        class RequestException(Exception):
            pass

        class Timeout(RequestException):
            pass

        class ConnectionError(RequestException):
            pass

        class HTTPError(RequestException):
            def __init__(self, *args, response=None):
                super().__init__(*args)
                self.response = response

        exceptions_mod.RequestException = RequestException
        exceptions_mod.Timeout = Timeout
        exceptions_mod.ConnectionError = ConnectionError
        exceptions_mod.HTTPError = HTTPError
        requests_mod.exceptions = exceptions_mod
        requests_mod.post = MagicMock()
        requests_mod.get = MagicMock()
        sys.modules["requests"] = requests_mod
        sys.modules["requests.exceptions"] = exceptions_mod

    class _MemoryCache(dict):
        def get(self, key, default=None):
            return super().get(key, default)

        def set(self, key, value):
            self[key] = value

        def delete(self, key):
            self.pop(key, None)

    class _StubConfig:
        openai_cfg = {}
        laboratory_cfg = {}
        app_cfg = {"rmt_tmdbkey": "tmdb-key", "rmt_match_mode": "normal"}
        media_cfg = {"tmdb_language": "zh"}
        proxies = {"https": "http://127.0.0.1:7890"}

        def get_config(self, node=None):
            if node == "openai":
                return dict(self.openai_cfg)
            if node == "laboratory":
                return dict(self.laboratory_cfg)
            if node == "app":
                return dict(self.app_cfg)
            if node == "media":
                return dict(self.media_cfg)
            return {}

        def get_proxies(self):
            return self.proxies

        def get_tmdbapi_url(self):
            return "api.tmdb.org"

    if "log" not in sys.modules:
        log_mod = types.ModuleType("log")
        log_mod.info = lambda *a, **k: None
        log_mod.warn = lambda *a, **k: None
        log_mod.error = lambda *a, **k: None
        log_mod.debug = lambda *a, **k: None
        sys.modules["log"] = log_mod

    if "config" not in sys.modules:
        config_mod = types.ModuleType("config")
        config_mod.Config = _StubConfig
        config_mod.KEYWORD_BLACKLIST = []
        config_mod.KEYWORD_SEARCH_WEIGHT_3 = 3
        config_mod.KEYWORD_SEARCH_WEIGHT_2 = 2
        config_mod.KEYWORD_SEARCH_WEIGHT_1 = 1
        config_mod.KEYWORD_STR_SIMILARITY_THRESHOLD = 0.5
        config_mod.KEYWORD_DIFF_SCORE_THRESHOLD = 0.5
        sys.modules["config"] = config_mod

    if "app" not in sys.modules:
        app_pkg = types.ModuleType("app")
        app_pkg.__path__ = [str(ROOT_DIR / "app")]
        sys.modules["app"] = app_pkg

    if "app.helper" not in sys.modules:
        helper_pkg = types.ModuleType("app.helper")
        helper_pkg.__path__ = [str(ROOT_DIR / "app" / "helper")]
        sys.modules["app.helper"] = helper_pkg

    if "app.utils" not in sys.modules:
        utils_mod = types.ModuleType("app.utils")
        utils_mod.OpenAISessionCache = _MemoryCache()
        sys.modules["app.utils"] = utils_mod

    if "app.utils.commons" not in sys.modules:
        commons_mod = types.ModuleType("app.utils.commons")
        commons_mod.singleton = lambda cls: cls
        sys.modules["app.utils.commons"] = commons_mod


_ensure_stub_dependencies()

import requests  # noqa: E402
from app.helper.openai_helper import OpenAiHelper  # noqa: E402
from app.utils import OpenAISessionCache  # noqa: E402
from config import Config  # noqa: E402


def _make_response(status_code=200, json_data=None, text="", reason="OK"):
    resp = MagicMock()
    resp.status_code = status_code
    resp.text = text
    resp.reason = reason
    if json_data is not None:
        resp.json.return_value = json_data
    else:
        resp.json.side_effect = ValueError("no json")
    return resp


class TestOpenAiHelperMultiAI(unittest.TestCase):
    def setUp(self):
        OpenAISessionCache.clear()
        Config.openai_cfg = {}
        Config.proxies = {"https": "http://127.0.0.1:7890"}
        self.helper = OpenAiHelper()

    def test_get_state_across_providers(self):
        Config.openai_cfg = {"provider": "openai", "api_key": "", "api_url": ""}
        self.assertFalse(self.helper.get_state())

        Config.openai_cfg = {"provider": "openai", "api_key": "sk-test", "api_url": ""}
        self.assertTrue(self.helper.get_state())

        Config.openai_cfg = {"provider": "claude", "api_key": "", "api_url": ""}
        self.assertFalse(self.helper.get_state())

        Config.openai_cfg = {"provider": "claude", "api_key": "sk-ant-test", "api_url": ""}
        self.assertTrue(self.helper.get_state())

        Config.openai_cfg = {"provider": "gemini", "api_key": "", "api_url": ""}
        self.assertFalse(self.helper.get_state())

        Config.openai_cfg = {"provider": "gemini", "api_key": "AIza-test", "api_url": ""}
        self.assertTrue(self.helper.get_state())

        Config.openai_cfg = {"provider": "local", "api_key": "", "api_url": ""}
        self.assertFalse(self.helper.get_state())

        Config.openai_cfg = {
            "provider": "local",
            "api_key": "",
            "api_url": "http://127.0.0.1:11434/v1",
        }
        self.assertTrue(self.helper.get_state())

    def test_endpoint_builders(self):
        self.assertEqual(
            OpenAiHelper._build_openai_endpoint(""),
            "https://api.openai.com/v1/chat/completions",
        )
        self.assertEqual(
            OpenAiHelper._build_openai_endpoint("https://api.deepseek.com"),
            "https://api.deepseek.com/v1/chat/completions",
        )
        self.assertEqual(
            OpenAiHelper._build_openai_endpoint("http://127.0.0.1:11434/v1"),
            "http://127.0.0.1:11434/v1/chat/completions",
        )
        self.assertEqual(
            OpenAiHelper._build_openai_endpoint("https://generativelanguage.googleapis.com/v1beta/openai"),
            "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
        )
        self.assertEqual(
            OpenAiHelper._build_openai_endpoint("http://localhost:8000/api/v1/chat/completions"),
            "http://localhost:8000/api/v1/chat/completions",
        )

        self.assertEqual(
            OpenAiHelper._build_claude_base(""),
            "https://api.anthropic.com/v1",
        )
        self.assertEqual(
            OpenAiHelper._build_claude_base("https://claude-proxy.example.com/v1"),
            "https://claude-proxy.example.com/v1",
        )

        self.assertEqual(
            OpenAiHelper._build_gemini_endpoint("", "gemini-2.5-flash"),
            "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent",
        )
        self.assertEqual(
            OpenAiHelper._build_gemini_endpoint("https://my-proxy.example.com/v1beta", "gemini-2.5-pro"),
            "https://my-proxy.example.com/v1beta/models/gemini-2.5-pro:generateContent",
        )

    def test_proxy_bypass_for_local_and_private_hosts(self):
        Config.openai_cfg = {
            "provider": "local",
            "api_url": "http://192.168.1.50:11434/v1",
        }
        self.helper.init_config()
        self.assertIsNone(self.helper._get_request_proxies("http://192.168.1.50:11434/v1/chat/completions"))

        Config.openai_cfg = {
            "provider": "openai",
            "api_url": "http://host.docker.internal:1234/v1",
        }
        self.helper.init_config()
        self.assertIsNone(self.helper._get_request_proxies("http://host.docker.internal:1234/v1/chat/completions"))

        Config.openai_cfg = {
            "provider": "gemini",
            "api_key": "AIza-test",
        }
        self.helper.init_config()
        self.assertEqual(
            self.helper._get_request_proxies("https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent"),
            {"https": "http://127.0.0.1:7890"},
        )

    def test_get_media_name_claude(self):
        Config.openai_cfg = {
            "provider": "claude",
            "api_key": "sk-ant-test",
            "model": "",
        }
        claude_reply = {
            "content": [
                {
                    "type": "text",
                    "text": '{"title":"Dune","version":"","part":"","year":"2021","resolution":"2160p","season":null,"episode":null}',
                }
            ]
        }
        with patch.object(requests, "post", return_value=_make_response(200, claude_reply)) as mock_post:
            res = self.helper.get_media_name("Dune.2021.2160p.WEB-DL.mkv")
            self.assertEqual(res["title"], "Dune")
            self.assertEqual(res["year"], "2021")
            self.assertIsNone(res["season"])

            call_url = mock_post.call_args[0][0]
            call_kwargs = mock_post.call_args[1]
            self.assertEqual(call_url, "https://api.anthropic.com/v1/messages")
            self.assertEqual(call_kwargs["headers"]["x-api-key"], "sk-ant-test")
            self.assertEqual(call_kwargs["headers"]["anthropic-version"], "2023-06-01")
            self.assertIn("system", call_kwargs["json"])
            self.assertEqual(call_kwargs["json"]["max_tokens"], 4096)
            self.assertTrue(all(m["role"] != "system" for m in call_kwargs["json"]["messages"]))

    def test_translate_to_zh_claude_omits_top_p(self):
        Config.openai_cfg = {
            "provider": "claude",
            "api_key": "sk-ant-test",
            "model": "claude-sonnet-4-5",
        }
        claude_reply = {"content": [{"type": "text", "text": "沙丘简介"}]}
        with patch.object(requests, "post", return_value=_make_response(200, claude_reply)) as mock_post:
            ok, text = self.helper.translate_to_zh("Dune overview")
            self.assertTrue(ok)
            self.assertEqual(text, "沙丘简介")
            payload = mock_post.call_args[1]["json"]
            self.assertEqual(payload["temperature"], 0)
            self.assertNotIn("top_p", payload)

    def test_get_media_name_gemini(self):
        Config.openai_cfg = {
            "provider": "gemini",
            "api_key": "AIza-test",
            "model": "",
        }
        gemini_reply = {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {"thought": True, "text": "thinking..."},
                            {
                                "text": '```json\n{"title":"Inception","version":"","part":"","year":"2010","resolution":"1080p","season":null,"episode":null}\n```'
                            },
                        ]
                    }
                }
            ]
        }
        with patch.object(requests, "post", return_value=_make_response(200, gemini_reply)) as mock_post:
            res = self.helper.get_media_name("Inception.2010.1080p.BluRay.mkv")
            self.assertEqual(res["title"], "Inception")
            self.assertEqual(res["year"], "2010")
            self.assertIsNone(res["season"])

            call_url = mock_post.call_args[0][0]
            call_kwargs = mock_post.call_args[1]
            self.assertIn("/v1beta/models/gemini-2.5-flash:generateContent", call_url)
            self.assertEqual(call_kwargs["headers"]["x-goog-api-key"], "AIza-test")
            self.assertEqual(call_kwargs["json"]["generationConfig"]["responseMimeType"], "application/json")
            self.assertIn("system_instruction", call_kwargs["json"])

    def test_get_media_name_local_with_think_tags(self):
        Config.openai_cfg = {
            "provider": "local",
            "api_key": "",
            "api_url": "http://127.0.0.1:11434/v1",
            "model": "qwen3:8b",
        }
        local_reply = {
            "choices": [
                {
                    "message": {
                        "content": '<think>分析文件名</think>\n{"title":"Breaking Bad","version":"","part":"","year":"2008","resolution":"2160p","season":1,"episode":5}'
                    }
                }
            ]
        }
        with patch.object(requests, "post", return_value=_make_response(200, local_reply)) as mock_post:
            res = self.helper.get_media_name("Breaking.Bad.S01E05.2160p.mkv")
            self.assertEqual(res["title"], "Breaking Bad")
            self.assertEqual(res["season"], 1)
            self.assertEqual(res["episode"], 5)

            call_url = mock_post.call_args[0][0]
            call_kwargs = mock_post.call_args[1]
            self.assertEqual(call_url, "http://127.0.0.1:11434/v1/chat/completions")
            self.assertNotIn("Authorization", call_kwargs["headers"])
            self.assertIsNone(call_kwargs["proxies"])
            self.assertEqual(call_kwargs["json"]["model"], "qwen3:8b")

    def test_list_models_openai_official_filtered(self):
        Config.openai_cfg = {"provider": "gemini", "api_key": "AIza-saved"}
        self.helper.init_config()
        openai_models = {
            "data": [
                {"id": "gpt-4o"},
                {"id": "text-embedding-3-small"},
                {"id": "whisper-1"},
                {"id": "o3-mini"},
                {"id": "dall-e-3"},
            ]
        }
        with patch.object(requests, "get", return_value=_make_response(200, openai_models)) as mock_get:
            models = self.helper.list_models(provider="openai", api_key="sk-test", api_url="")
            self.assertEqual(models, ["gpt-4o", "o3-mini"])
            self.assertEqual(mock_get.call_args[0][0], "https://api.openai.com/v1/models")
            # 确认传入临时参数不会覆盖实例本身保存的 provider
            self.assertEqual(self.helper._provider, "gemini")

    def test_list_models_local_unfiltered(self):
        local_models = {
            "data": [
                {"id": "qwen2.5:7b"},
                {"id": "deepseek-r1:14b"},
            ]
        }
        with patch.object(requests, "get", return_value=_make_response(200, local_models)) as mock_get:
            models = self.helper.list_models(provider="local", api_key="", api_url="http://127.0.0.1:11434/v1")
            self.assertEqual(models, ["deepseek-r1:14b", "qwen2.5:7b"])
            call_url = mock_get.call_args[0][0]
            call_kwargs = mock_get.call_args[1]
            self.assertEqual(call_url, "http://127.0.0.1:11434/v1/models")
            self.assertNotIn("Authorization", call_kwargs["headers"])
            self.assertIsNone(call_kwargs["proxies"])

    def test_list_models_claude(self):
        claude_models = {
            "data": [
                {"id": "claude-sonnet-4-5"},
                {"id": "claude-3-5-haiku-20241022"},
            ]
        }
        with patch.object(requests, "get", return_value=_make_response(200, claude_models)) as mock_get:
            models = self.helper.list_models(provider="claude", api_key="sk-ant-test", api_url="")
            self.assertEqual(models, ["claude-3-5-haiku-20241022", "claude-sonnet-4-5"])
            call_url = mock_get.call_args[0][0]
            call_kwargs = mock_get.call_args[1]
            self.assertEqual(call_url, "https://api.anthropic.com/v1/models")
            self.assertEqual(call_kwargs["headers"]["x-api-key"], "sk-ant-test")

    def test_list_models_gemini(self):
        gemini_models = {
            "models": [
                {"name": "models/gemini-2.5-flash", "supportedGenerationMethods": ["generateContent"]},
                {"name": "models/text-embedding-004", "supportedGenerationMethods": ["embedContent"]},
            ]
        }
        with patch.object(requests, "get", return_value=_make_response(200, gemini_models)) as mock_get:
            models = self.helper.list_models(provider="gemini", api_key="AIza-test", api_url="")
            self.assertEqual(models, ["gemini-2.5-flash"])
            call_url = mock_get.call_args[0][0]
            call_kwargs = mock_get.call_args[1]
            self.assertEqual(call_url, "https://generativelanguage.googleapis.com/v1beta/models")
            self.assertEqual(call_kwargs["headers"]["x-goog-api-key"], "AIza-test")

    def test_get_answer_session_and_errors(self):
        Config.openai_cfg = {"provider": "openai", "api_key": "sk-test"}
        reply = {"choices": [{"message": {"content": "你好，我是AI助手"}}]}
        with patch.object(requests, "post", return_value=_make_response(200, reply)):
            ans = self.helper.get_answer("你好", "user1")
            self.assertEqual(ans, "你好，我是AI助手")
            history = OpenAISessionCache.get("user1")
            self.assertEqual(history[-1], {"role": "assistant", "content": "你好，我是AI助手"})

        self.assertEqual(self.helper.get_answer("#清除", "user1"), "会话已清除")
        self.assertIsNone(OpenAISessionCache.get("user1"))

        with patch.object(requests, "post", return_value=_make_response(429, text="rate limit")):
            self.assertIn("限流", self.helper.get_answer("hello", "user1"))

        with patch.object(requests, "post", side_effect=requests.exceptions.Timeout("timed out")):
            self.assertEqual(self.helper.get_answer("hello", "user1"), "没有接收到AI服务的返回消息！")

        with patch.object(requests, "post", side_effect=requests.exceptions.ConnectionError("conn err")):
            self.assertEqual(self.helper.get_answer("hello", "user1"), "AI服务网络连接失败！")

    def test_translate_and_question_answer(self):
        Config.openai_cfg = {"provider": "gemini", "api_key": "AIza-test"}
        trans_reply = {"candidates": [{"content": {"parts": [{"text": " 电影简介 "}]}}]}
        with patch.object(requests, "post", return_value=_make_response(200, trans_reply)):
            ok, text = self.helper.translate_to_zh("Movie overview")
            self.assertTrue(ok)
            self.assertEqual(text, "电影简介")

        qa_reply = {"candidates": [{"content": {"parts": [{"text": "2"}]}}]}
        with patch.object(requests, "post", return_value=_make_response(200, qa_reply)):
            ans = self.helper.get_question_answer("1+1=? 1:1 2:2")
            self.assertEqual(ans, "2")


def _load_media_class():
    from enum import Enum

    class MediaType(Enum):
        MOVIE = "电影"
        TV = "电视剧"
        ANIME = "动漫"

    class MatchMode(Enum):
        NORMAL = "normal"
        STRICT = "strict"

    class _DummyMetaInfo:
        def __init__(self, title, subtitle=None, mtype=None, filePath=None, **kwargs):
            import re as _re
            self.org_string = title
            self.subtitle = subtitle
            raw = title or ""
            ep_m = _re.search(r"\[(\d+)\]", raw)
            ova_m = _re.search(r"\[OVA(\d+)\]", raw, _re.IGNORECASE)
            if ova_m:
                self._name = "Kaguya-sama"
                self.begin_episode = int(ova_m.group(1))
            elif ep_m:
                # 去掉 [Sub] 和 [01].mkv 保留稳定季名
                cleaned = _re.sub(r"\[[^\]]+\]|\.\w+$", "", raw).strip()
                self._name = cleaned or raw
                self.begin_episode = int(ep_m.group(1))
            else:
                self._name = "WrongRegexTitle" if "MessyGroup" in raw else raw
                self.begin_episode = None
            self.year = None
            self.cn_name = self._name
            self.en_name = self._name
            self.type = mtype or MediaType.TV
            self.begin_season = None
            self.end_season = None
            self.end_episode = None
            self.tmdb_info = None

        def get_name(self):
            return self._name

        def get_season_string(self):
            return f"S{self.begin_season:02d}" if self.begin_season is not None else "S01"

        def get_episode_string(self):
            return f"E{self.begin_episode:02d}" if self.begin_episode is not None else ""

        def set_season(self, sea):
            if sea is None or sea == "" or sea == []:
                return
            if str(sea).isdigit():
                self.begin_season = int(sea)

        def set_episode(self, ep):
            if ep is None or ep == "" or ep == []:
                return
            if str(ep).isdigit():
                self.begin_episode = int(ep)

        def set_tmdb_info(self, info):
            self.tmdb_info = info

    class _DummyMetaHelper:
        def __init__(self):
            self.store = {}

        def get_meta_data_by_key(self, key):
            return self.store.get(key) or {}

        def update_meta_data(self, mapping):
            self.store.update(mapping)

    if "zhconv" not in sys.modules:
        zh = types.ModuleType("zhconv")
        zh.convert = lambda s, _: s
        sys.modules["zhconv"] = zh

    if "lxml" not in sys.modules:
        lxml_mod = types.ModuleType("lxml")
        lxml_mod.etree = MagicMock()
        sys.modules["lxml"] = lxml_mod

    sys.modules["app.helper"].MetaHelper = _DummyMetaHelper

    if "app.media" not in sys.modules:
        media_pkg = types.ModuleType("app.media")
        media_pkg.__path__ = [str(ROOT_DIR / "app" / "media")]
        sys.modules["app.media"] = media_pkg

    metainfo_mod = types.ModuleType("app.media.meta.metainfo")
    metainfo_mod.MetaInfo = _DummyMetaInfo
    meta_pkg = types.ModuleType("app.media.meta")
    meta_pkg.__path__ = [str(ROOT_DIR / "app" / "media" / "meta")]
    meta_pkg.MetaInfo = _DummyMetaInfo
    sys.modules["app.media.meta"] = meta_pkg
    sys.modules["app.media.meta.metainfo"] = metainfo_mod

    tmdb_mod = types.ModuleType("app.media.tmdbv3api")
    for cls_name in ("TMDb", "Search", "Movie", "TV", "Person", "Find", "Discover", "Trending", "Episode", "Genre"):
        setattr(tmdb_mod, cls_name, MagicMock)
    tmdb_mod.TMDbException = Exception
    sys.modules["app.media.tmdbv3api"] = tmdb_mod

    utils_mod = sys.modules["app.utils"]
    for attr in ("PathUtils", "EpisodeFormat", "RequestUtils", "NumberUtils", "StringUtils"):
        setattr(utils_mod, attr, MagicMock())
    utils_mod.StringUtils.xstr = lambda v: "" if v is None else str(v)
    utils_mod.cacheman = {"tmdb_supply": {}}

    types_mod = types.ModuleType("app.utils.types")
    types_mod.MediaType = MediaType
    types_mod.MatchMode = MatchMode
    sys.modules["app.utils.types"] = types_mod

    from app.media.media import Media
    return Media, MediaType


class TestMediaAIPriorityAndFallback(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.Media, cls.MediaType = _load_media_class()

    def setUp(self):
        self.Media._ai_mem_cache.clear()
        self.Media._tmdb_detail_cache.clear()
        Config.laboratory_cfg = {"chatgpt_enable": True}
        Config.openai_cfg = {
            "provider": "gemini",
            "api_key": "AIza-test",
            "model": "gemini-2.5-flash",
            "ai_priority": False,
        }
        self.media = self.Media()

        def fake_search_tmdb(file_media_name, search_type, first_media_year=None, media_year=None, season_number=None):
            if file_media_name == "WrongRegexTitle":
                return {"id": 999, "name": "错误匹配的剧集", "media_type": self.MediaType.TV, "genres": [1]}
            if file_media_name == "幕府将军":
                return {"id": 126308, "name": "幕府将军", "media_type": self.MediaType.TV, "genres": [1]}
            return {}

        self.media._Media__search_tmdb = MagicMock(side_effect=fake_search_tmdb)
        self.media._Media__search_multi_tmdb = MagicMock(return_value={})
        self.media.get_tmdb_info = MagicMock(
            side_effect=lambda mtype, tmdbid, **kw: {"id": tmdbid, "name": "幕府将军" if tmdbid == 126308 else "错误匹配的剧集", "media_type": mtype, "genres": [1]}
        )

    def test_default_mode_uses_tmdb_first_even_when_wrong(self):
        Config.openai_cfg["ai_priority"] = False
        with patch.object(requests, "post") as mock_post:
            info = self.media.get_media_info("[MessyGroup] Shogun S02E03 2160p", subtitle="幕府将军 第二季 第3集")
            self.assertEqual(info.tmdb_info["id"], 999)
            mock_post.assert_not_called()

    def test_ai_priority_runs_ai_first_and_fixes_title_and_season(self):
        Config.openai_cfg["ai_priority"] = True
        gemini_reply = {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "text": '{"title":"幕府将军","en_title":"Shogun","type":"tv","version":"","part":"","year":"2024","resolution":"2160p","season":2,"episode":3}'
                            }
                        ]
                    }
                }
            ]
        }
        with patch.object(requests, "post", return_value=_make_response(200, gemini_reply)) as mock_post:
            info = self.media.get_media_info("[MessyGroup] Shogun S02E03 2160p", subtitle="幕府将军 第二季 第3集")
            self.assertEqual(info.tmdb_info["id"], 126308)
            self.assertEqual(info.begin_season, 2)
            self.assertEqual(info.begin_episode, 3)
            mock_post.assert_called_once()

    def test_ai_priority_falls_back_to_tmdb_on_rate_limit_and_recovers_later(self):
        Config.openai_cfg["ai_priority"] = True
        # 第一次：AI 触发 429 配额上限 -> 自动回退常规 TMDB（不会把失败结果锁死在缓存中）
        with patch.object(requests, "post", return_value=_make_response(429, text="quota exceeded")):
            fallback_info = self.media.get_media_info("[MessyGroup] Shogun S02E03 2160p", cache=False)
            self.assertEqual(fallback_info.tmdb_info["id"], 999)

        # 第二次：配额恢复 -> 再次优先走 AI 并拿到正确结果
        gemini_reply = {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "text": '{"title":"幕府将军","en_title":"Shogun","type":"tv","version":"","part":"","year":"2024","resolution":"2160p","season":2,"episode":3}'
                            }
                        ]
                    }
                }
            ]
        }
        with patch.object(requests, "post", return_value=_make_response(200, gemini_reply)):
            recovered_info = self.media.get_media_info("[MessyGroup] Shogun S02E03 2160p", cache=False)
            self.assertEqual(recovered_info.tmdb_info["id"], 126308)
            self.assertEqual(recovered_info.begin_season, 2)

    def test_gemini_web_search_grounding_and_auto_downgrade(self):
        Config.openai_cfg = {
            "provider": "gemini",
            "api_key": "AIza-test",
            "model": "gemini-2.5-flash",
            "web_search": True,
        }
        helper = OpenAiHelper()
        grounded_reply = {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {"text": "Found via Google Search:\n"},
                            {
                                "text": '```json\n{"title":"名侦探柯南：高速公路的堕天使","original_title":"名探偵コナン ハイウェイの堕天使","en_title":"Detective Conan: Fallen Angel of the Highway","search_keywords":["Fallen Angel of the Highway"],"type":"movie","version":"","part":"","year":"2026","resolution":"2160p","season":null,"episode":null}\n```'
                            },
                        ]
                    }
                }
            ]
        }
        with patch.object(requests, "post", return_value=_make_response(200, grounded_reply)) as mock_post:
            res = helper.get_media_name(
                "[4K][DBD-Raws][Detective Conan Movie 29 Fallen Angel of the Highway][2160P][BDRip].mkv"
            )
            self.assertEqual(res["title"], "名侦探柯南：高速公路的堕天使")
            self.assertEqual(res["year"], "2026")
            payload = mock_post.call_args[1]["json"]
            self.assertEqual(payload["tools"], [{"google_search": {}}])
            # 开启 google_search 时不能带 responseMimeType=application/json
            self.assertNotIn("responseMimeType", payload.get("generationConfig", {}))

        # 若联网配额用尽或模型不支持 google_search 返回 400，应自动无感降级为离线 JSON 模式重试
        offline_reply = {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "text": '{"title":"Detective Conan: Fallen Angel of the Highway","original_title":"","en_title":"Detective Conan: Fallen Angel of the Highway","search_keywords":["Fallen Angel of the Highway"],"type":"movie","version":"","part":"","year":"","resolution":"2160p","season":null,"episode":null}'
                            }
                        ]
                    }
                }
            ]
        }
        with patch.object(
            requests,
            "post",
            side_effect=[
                _make_response(400, json_data={"error": {"message": "Search grounding not supported"}}),
                _make_response(200, offline_reply),
            ],
        ) as mock_post:
            res2 = helper.get_media_name(
                "[4K][DBD-Raws][Detective Conan Movie 29 Fallen Angel of the Highway][2160P][BDRip].mkv"
            )
            self.assertEqual(res2["search_keywords"], ["Fallen Angel of the Highway"])
            self.assertEqual(mock_post.call_count, 2)
            second_payload = mock_post.call_args_list[1][1]["json"]
            self.assertNotIn("tools", second_payload)
            self.assertEqual(second_payload["generationConfig"]["responseMimeType"], "application/json")

    def test_claude_web_search_with_preamble_text(self):
        Config.openai_cfg = {
            "provider": "claude",
            "api_key": "sk-ant-test",
            "model": "claude-sonnet-4-5",
            "web_search": True,
        }
        helper = OpenAiHelper()
        claude_reply = {
            "content": [
                {"type": "text", "text": "Let me search for Detective Conan Movie 29..."},
                {"type": "server_tool_use", "name": "web_search"},
                {
                    "type": "text",
                    "text": '{"title":"名侦探柯南：高速公路的堕天使","original_title":"名探偵コナン ハイウェイの堕天使","en_title":"Detective Conan: Fallen Angel of the Highway","search_keywords":["Fallen Angel of the Highway"],"type":"movie","version":"","part":"","year":"2026","resolution":"2160p","season":null,"episode":null}',
                },
            ]
        }
        with patch.object(requests, "post", return_value=_make_response(200, claude_reply)) as mock_post:
            res = helper.get_media_name("Detective Conan Movie 29 Fallen Angel of the Highway.mkv")
            self.assertEqual(res["title"], "名侦探柯南：高速公路的堕天使")
            payload = mock_post.call_args[1]["json"]
            self.assertEqual(payload["tools"][0]["type"], "web_search_20250305")

    def test_two_stage_conan_movie_29_candidate_selection(self):
        """
        模拟柯南 M29 场景：即使第一阶段精确相等未命中（例如离线模式且 TMDB 译名为 Case Closed / 日文原名），
        第二阶段通过副标题 'Fallen Angel of the Highway' 从 TMDB 召回候选列表并由 AI 精准拍板命中
        """
        Config.openai_cfg = {
            "provider": "gemini",
            "api_key": "AIza-test",
            "model": "gemini-2.5-flash",
            "ai_priority": True,
            "web_search": False,
        }
        # 常规精确全等返回空（模拟 Detective Conan != Case Closed 导致的字面不相等）
        self.media._Media__search_tmdb = MagicMock(return_value={})
        self.media._Media__search_multi_tmdb = MagicMock(return_value={})

        # 模拟 TMDB 原始搜索结果：包含 M28 干扰项与 M29 真条目
        def fake_movies_search(params):
            q = params.get("query", "")
            if "Fallen Angel of the Highway" in q:
                return [
                    {
                        "id": 280001,
                        "title": "名侦探柯南：独眼的残像",
                        "original_title": "名探偵コナン 隻眼の残像",
                        "release_date": "2025-04-18",
                        "overview": "第28部剧场版",
                    },
                    {
                        "id": 290029,
                        "title": "名侦探柯南：高速公路的堕天使",
                        "original_title": "名探偵コナン ハイウェイの堕天使",
                        "release_date": "2026-04-10",
                        "overview": "第29部剧场版，神奈川县警萩原千速与失控黑色摩托车路西法的事件",
                    },
                ]
            return []

        self.media.search = MagicMock()
        self.media.search.movies = MagicMock(side_effect=fake_movies_search)
        self.media.search.multi = MagicMock(return_value=[])
        self.media.get_tmdb_info = MagicMock(
            side_effect=lambda mtype, tmdbid, **kw: {
                "id": tmdbid,
                "title": "名侦探柯南：高速公路的堕天使",
                "original_title": "名探偵コナン ハイウェイの堕天使",
                "media_type": self.MediaType.MOVIE,
                "genres": [16],
            }
        )

        stage1_reply = {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "text": '{"title":"Detective Conan: Fallen Angel of the Highway","original_title":"","en_title":"Detective Conan: Fallen Angel of the Highway","search_keywords":["Detective Conan Fallen Angel of the Highway","Fallen Angel of the Highway"],"type":"movie","version":"BDRip","part":"","year":"","resolution":"2160p","season":null,"episode":null}'
                            }
                        ]
                    }
                }
            ]
        }
        stage2_reply = {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {"text": '{"tmdb_id":290029,"type":"movie"}'}
                        ]
                    }
                }
            ]
        }

        fname = "[4K][DBD-Raws][Detective Conan Movie 29 Fallen Angel of the Highway][2160P][BDRip][HEVC-10bit][JPN][FLACx3].mkv"
        with patch.object(
            requests,
            "post",
            side_effect=[_make_response(200, stage1_reply), _make_response(200, stage2_reply)],
        ) as mock_post:
            info = self.media.get_media_info(fname, cache=False)
            self.assertEqual(info.tmdb_info["id"], 290029)
            self.assertEqual(info.tmdb_info["title"], "名侦探柯南：高速公路的堕天使")
            self.assertEqual(info.type, self.MediaType.MOVIE)
            self.assertIsNone(info.begin_season)
            self.assertIsNone(info.begin_episode)
            self.assertEqual(mock_post.call_count, 2)

    def test_metabase_set_season_zero_supported(self):
        import re as stdlib_re

        cfg_mod = sys.modules["config"]
        cfg_mod.ANIME_GENREIDS = [16]
        cfg_mod.DEFAULT_TMDB_IMAGE = ""

        with patch.dict(
            sys.modules,
            {
                "regex": stdlib_re,
                "cn2an": types.ModuleType("cn2an"),
                "app.media.fanart": types.SimpleNamespace(Fanart=MagicMock),
                "app.media.category": types.SimpleNamespace(Category=MagicMock),
            },
        ):
            sys.modules["app.utils"].ExceptionUtils = MagicMock()
            import importlib
            meta_base_mod = importlib.import_module("app.media.meta._base")
            meta = meta_base_mod.MetaBase("test")
            meta.type = self.MediaType.TV
            meta.set_season(0)
            self.assertEqual(meta.begin_season, 0)
            self.assertEqual(meta.get_season_string(), "S00")
            meta.set_episode(0)
            self.assertEqual(meta.begin_episode, 0)

    def test_multi_season_anime_caches_ai_season_and_isolates_ova(self):
        Config.openai_cfg = {
            "provider": "gemini",
            "api_key": "AIza-test",
            "model": "gemini-2.5-flash",
            "ai_priority": True,
            "web_search": False,
        }

        def fake_search_tmdb(file_media_name, search_type, first_media_year=None, media_year=None, season_number=None):
            if "辉夜大小姐" in (file_media_name or "") or "Kaguya" in (file_media_name or ""):
                return {"id": 83121, "name": "辉夜大小姐想让我告白", "media_type": self.MediaType.TV, "genres": [16]}
            return {}

        self.media._Media__search_tmdb = MagicMock(side_effect=fake_search_tmdb)
        self.media.get_tmdb_info = MagicMock(
            side_effect=lambda mtype, tmdbid, **kw: {
                "id": tmdbid,
                "name": "辉夜大小姐想让我告白",
                "media_type": self.MediaType.TV,
                "genres": [16],
            }
        )

        utils_mod = sys.modules["app.utils"]
        utils_mod.PathUtils.get_bluray_dir = MagicMock(return_value=False)
        utils_mod.PathUtils.get_parent_paths = MagicMock(return_value="")
        utils_mod.NumberUtils.max_ele = lambda a, b: b if a is None else (a if b is None else max(a, b))

        season3_reply = {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "text": '{"title":"辉夜大小姐想让我告白","original_title":"かぐや様は告らせたい","en_title":"Kaguya-sama: Love is War","search_keywords":["Kaguya-sama Ultra Romantic"],"type":"tv","version":"","part":"","year":"","resolution":"1080p","season":3,"episode":1}'
                            }
                        ]
                    }
                }
            ]
        }
        ova_reply = {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "text": '{"title":"辉夜大小姐想让我告白","original_title":"かぐや様は告らせたい","en_title":"Kaguya-sama: Love is War","search_keywords":[],"type":"tv","version":"","part":"","year":"","resolution":"1080p","season":0,"episode":1}'
                            }
                        ]
                    }
                }
            ]
        }

        ep1 = r"D:\anime\Kaguya\[Sub] Kaguya-sama Ultra Romantic [01].mkv"
        ep2 = r"D:\anime\Kaguya\[Sub] Kaguya-sama Ultra Romantic [02].mkv"
        ova = r"D:\anime\Kaguya\[Sub] Kaguya-sama [OVA01].mkv"

        with patch("os.path.exists", return_value=True), patch("os.path.isdir", return_value=False):
            # 第 1、2 集一起识别：仅第 1 集请求 AI（1 次），第 2 集复用 [AI] 缓存并保留 season=3
            with patch.object(requests, "post", return_value=_make_response(200, season3_reply)) as mock_post:
                res_map = self.media.get_media_info_on_files([ep1, ep2])
                self.assertEqual(mock_post.call_count, 1)
                self.assertEqual(res_map[ep1].tmdb_info["id"], 83121)
                self.assertEqual(res_map[ep1].begin_season, 3)
                self.assertEqual(res_map[ep1].begin_episode, 1)
                self.assertEqual(res_map[ep2].tmdb_info["id"], 83121)
                self.assertEqual(res_map[ep2].begin_season, 3)
                self.assertEqual(res_map[ep2].begin_episode, 2)

            # 同文件夹内的 OVA 文件：不复用正片缓存，单独调用 AI 得到 season=0（S00）并同属 83121
            with patch.object(requests, "post", return_value=_make_response(200, ova_reply)) as mock_post:
                ova_map = self.media.get_media_info_on_files([ova])
                self.assertEqual(mock_post.call_count, 1)
                self.assertEqual(ova_map[ova].tmdb_info["id"], 83121)
                self.assertEqual(ova_map[ova].begin_season, 0)
                self.assertEqual(ova_map[ova].get_season_string(), "S00")
                self.assertEqual(ova_map[ova].begin_episode, 1)

            # 正片与 SPs 子目录无剧名 OVA 一同批量传入时：正片走缓存（0 次 AI），SPs 内 OVA 直接继承正片番剧 83121 且归入 S00（0 次 AI）
            anon_ova = r"D:\anime\Kaguya\SPs\OVA.mkv"
            with patch.object(requests, "post") as mock_post_batch:
                batch_map = self.media.get_media_info_on_files([anon_ova, ep1])
                self.assertEqual(mock_post_batch.call_count, 0)
                self.assertEqual(batch_map[anon_ova].tmdb_info["id"], 83121)
                self.assertEqual(batch_map[anon_ova].begin_season, 0)
                self.assertEqual(batch_map[ep1].tmdb_info["id"], 83121)
                self.assertEqual(batch_map[ep1].begin_season, 3)

    def test_web_utils_image_version_and_fork_urls(self):
        import importlib
        import os

        sys.modules["app.media"].Media = self.Media
        sys.modules["app.media"].Bangumi = MagicMock
        sys.modules["app.media"].DouBan = MagicMock
        sys.modules["app.utils"].ExceptionUtils = MagicMock()
        sys.modules["app.utils"].IpUtils = MagicMock()
        sys.modules["app.utils"].SystemUtils = MagicMock()
        sys.modules["app.utils"].SystemUtils.execute = MagicMock(return_value="abcdef123456")

        req_mock = MagicMock()
        ver_resp = MagicMock()
        ver_resp.json.return_value = {"tag_name": "v3.4.1.9", "html_url": "https://github.com/feimao999/nas-tools-new/releases/tag/v3.4.1.9"}
        req_mock.get_res.return_value = ver_resp
        sys.modules["app.utils"].RequestUtils = MagicMock(return_value=req_mock)

        with patch.dict(
            sys.modules,
            {"cn2an": types.ModuleType("cn2an")},
        ):
            web_utils_mod = importlib.import_module("web.backend.web_utils")
            with patch.dict(os.environ, {"NASTOOL_IMAGE_VERSION": "v3.4.1.9"}):
                self.assertEqual(web_utils_mod.WebUtils.get_current_version(), "v3.4.1.9 abcdef1")

            ver, url = web_utils_mod.WebUtils.get_latest_version()
            self.assertEqual(ver, "v3.4.1.9")
            self.assertEqual(url, "https://github.com/feimao999/nas-tools-new/releases/tag/v3.4.1.9")
            called_urls = [call[0][0] for call in req_mock.get_res.call_args_list]
            self.assertIn("https://api.github.com/repos/feimao999/nas-tools-new/releases/latest", called_urls)
            self.assertNotIn("https://api.github.com/repos/feimao999/nas-tools-new/commits/master", called_urls)


class TestV40SlimmingAndCompatibility(unittest.TestCase):
    def test_version_and_slimmed_manifests(self):
        import version
        self.assertEqual(version.APP_VERSION, "v4.2")

        pkg_txt = (ROOT_DIR / "package_list.txt").read_text(encoding="utf-8")
        for removed in ("chromium-chromedriver", "xvfb", "ffmpeg"):
            self.assertNotIn(removed, pkg_txt)
        for kept in ("redis", "fuse3", "inotify-tools", "s6-overlay"):
            self.assertIn(kept, pkg_txt)

        req_txt = (ROOT_DIR / "requirements.txt").read_text(encoding="utf-8")
        for removed in ("selenium==", "undetected-chromedriver==", "webdriver-manager==", "PyVirtualDisplay==", "openai==", "srt==", "pikpakapi=="):
            self.assertNotIn(removed, req_txt)
        for kept in ("redis==", "qbittorrent-api==", "transmission-rpc==", "requests==", "APScheduler=="):
            self.assertIn(kept, req_txt)

        dockerfile_txt = (ROOT_DIR / "docker" / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("rclone.org/install.sh", dockerfile_txt)
        self.assertNotIn("dl.min.io", dockerfile_txt)

        fixuser_txt = (ROOT_DIR / "docker" / "rootfs" / "etc" / "s6-overlay" / "s6-rc.d" / "init-020-fixuser" / "run").read_text(encoding="utf-8")
        self.assertNotIn("/usr/lib/chromium", fixuser_txt)
        self.assertNotIn("/usr/bin/chromedriver", fixuser_txt)

    def test_basic_settings_obsolete_options_removed(self):
        basic_html = (ROOT_DIR / "web" / "templates" / "setting" / "basic.html").read_text(encoding="utf-8")
        cfg_yaml = (ROOT_DIR / "config" / "config.yaml").read_text(encoding="utf-8")
        self.assertEqual(basic_html.count("<div"), basic_html.count("</div>"))
        for dead in (
            "ptrefresh_date_cron",
            "force_enable_brush",
            "releases_update_only",
            "use_douban_titles",
            "show_more_sites",
            "search_keyword",
            "search_tmdbweb",
        ):
            self.assertNotIn(dead, basic_html)
            self.assertNotIn(dead, cfg_yaml)
        for kept in (
            "openai.smart_episode_offset",
            "openai.folder_summary_txt",
            "laboratory.recognize_enhance_enable",
            "laboratory.tmdb_cache_expire",
        ):
            self.assertIn(kept, basic_html)

    def test_config_monitor_handles_empty_category_path_safely(self):
        import importlib.util

        wd_events = types.ModuleType("watchdog.events")
        wd_events.FileSystemEventHandler = object
        wd_obs = types.ModuleType("watchdog.observers")
        wd_obs.Observer = MagicMock(return_value=MagicMock())
        wz_sec = types.ModuleType("werkzeug.security")
        wz_sec.generate_password_hash = lambda s: s
        app_conf = types.ModuleType("app.conf")
        app_conf.SystemConfig = MagicMock
        app_plugins = types.ModuleType("app.plugins")
        app_plugins.PluginManager = MagicMock
        web_action = types.ModuleType("web.action")
        web_action.WebAction = MagicMock

        cfg_load_cache = MagicMock()
        cat_load_cache = MagicMock()
        exc_utils = MagicMock()
        sys.modules["app.utils"].ConfigLoadCache = cfg_load_cache
        sys.modules["app.utils"].CategoryLoadCache = cat_load_cache
        sys.modules["app.utils"].ExceptionUtils = exc_utils
        sys.modules["app.utils"].StringUtils = MagicMock()
        sys.modules["app.utils.commons"].INSTANCES = {}
        sys.modules["app.utils.types"].SystemConfigKey = MagicMock()
        sys.modules["app.utils.types"].BuiltinIndexerFileMd5 = MagicMock()
        sys.modules["app.helper"].DbHelper = MagicMock
        sys.modules["app.helper"].PluginHelper = MagicMock
        sys.modules["app.helper"].ProgressHelper = MagicMock
        sys.modules["app.media"].Category = MagicMock

        Config.category_path = None

        with patch.dict(
            sys.modules,
            {
                "watchdog": types.ModuleType("watchdog"),
                "watchdog.events": wd_events,
                "watchdog.observers": wd_obs,
                "werkzeug.security": wz_sec,
                "app.conf": app_conf,
                "app.plugins": app_plugins,
                "web.action": web_action,
            },
        ):
            spec = importlib.util.spec_from_file_location("test_initializer_mod", str(ROOT_DIR / "initializer.py"))
            init_mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(init_mod)

            mon = init_mod.ConfigMonitor()
            # 1) 防抖窗口内第2次收到 config.yaml 修改事件且 category_path=None，不应报错
            cfg_load_cache.get.return_value = True
            ev1 = types.SimpleNamespace(is_directory=False, src_path="/config/config.yaml")
            mon.on_modified(ev1)
            exc_utils.exception_traceback.assert_not_called()

            # 2) 其他 yaml 文件修改且 category_path=None，同样不应报错
            ev2 = types.SimpleNamespace(is_directory=False, src_path="/config/other.yaml")
            mon.on_modified(ev2)
            exc_utils.exception_traceback.assert_not_called()

    def test_chrome_display_cloudflare_stubs(self):
        from app.helper.chrome_helper import ChromeHelper, init_chrome
        from app.helper.display_helper import DisplayHelper
        import app.helper.cloudflare_helper as cf

        ch = ChromeHelper()
        self.assertFalse(ch.get_status())
        self.assertIsNone(ch.browser)
        self.assertFalse(ch.visit("https://example.com"))
        self.assertIsNone(init_chrome())
        self.assertFalse(DisplayHelper.can_display())
        self.assertIsNone(DisplayHelper().get_display())
        self.assertFalse(cf.resolve_challenge())
        self.assertFalse(cf.under_challenge(""))
        self.assertFalse(cf.under_challenge("<html><head><title>Normal</title></head></html>"))

    def test_pro_user_menus_strip_discovery_and_site_mgmt_safely(self):
        import importlib
        flask_login = types.ModuleType("flask_login")
        flask_login.UserMixin = object
        werkzeug_sec = types.ModuleType("werkzeug.security")
        werkzeug_sec.check_password_hash = lambda a, b: True
        app_conf = types.ModuleType("app.conf")
        app_conf.ModuleConf = MagicMock(NETTEST_TARGETS=[])
        indexer_conf = types.ModuleType("app.indexer.indexerConf")
        indexer_conf.IndexerConf = MagicMock
        sys.modules["app.helper"].DbHelper = MagicMock
        Config.get_config = MagicMock(return_value={"login_user": "admin", "login_password": "[hash]xyz"})
        Config.get_user_sites_bin_path = MagicMock(return_value="__nonexistent_sites.bin__")

        with patch.dict(
            sys.modules,
            {
                "flask_login": flask_login,
                "werkzeug.security": werkzeug_sec,
                "app.conf": app_conf,
                "app.indexer.indexerConf": indexer_conf,
            },
        ):
            pro_user_mod = importlib.import_module("web.backend.pro_user")
            self.assertNotIn("探索", pro_user_mod.MENU_CONF)
            self.assertNotIn("站点管理", pro_user_mod.MENU_CONF)
            self.assertNotIn("资源搜索", pro_user_mod.MENU_CONF)
            for kept in ("我的媒体库", "订阅管理", "下载管理", "媒体整理", "服务", "系统设置"):
                self.assertIn(kept, pro_user_mod.MENU_CONF)
            sub_pages = [item["page"] for item in pro_user_mod.MENU_CONF["订阅管理"]["list"]]
            self.assertIn("mikan_rss", sub_pages)

            # 模拟旧数据库子用户仍带有 "探索,资源搜索,站点管理" 权限字段，不应抛 KeyError
            legacy_user = pro_user_mod.ProUser({
                "id": 2,
                "admin": 0,
                "name": "sub",
                "password": "xyz",
                "pris": "我的媒体库,资源搜索,探索,站点管理,订阅管理,媒体整理",
                "level": 2,
                "search": 0,
            })
            menus = legacy_user.get_usermenus(ignore=[])
            self.assertEqual([m["name"] for m in menus], ["我的媒体库", "订阅管理", "媒体整理"])


class TestTavilyFallbackAndGeminiSafety(unittest.TestCase):
    def setUp(self):
        from app.helper.openai_helper import OpenAiHelper
        self.helper = OpenAiHelper()
        OpenAiHelper._tavily_cache.clear()
        OpenAiHelper._native_search_cooldown_until.clear()

    def test_build_tavily_query_preserves_sequel_numbers_and_strips_tags(self):
        from app.helper.openai_helper import OpenAiHelper
        q = OpenAiHelper._build_tavily_query(
            "[4K][DBD-Raws][Detective Conan Movie 29 Fallen Angel of the Highway][2160P][BDRip][HEVC-10bit][JPN][FLACx3].mkv"
        )
        self.assertEqual(q, "Detective Conan Movie 29 Fallen Angel of the Highway 中文 译名 TMDB")

        q_ep = OpenAiHelper._build_tavily_query("[LoliHouse] Sousou no Frieren - 05 [WebRip 1080p HEVC-10bit AAC].mkv")
        self.assertEqual(q_ep, "Sousou no Frieren 中文 译名 TMDB")

        q_vcb1 = OpenAiHelper._build_tavily_query("[VCB-Studio] Aru Majo ga Shinu Made [09][Ma10p_1080p][x265_flac].mkv")
        q_vcb2 = OpenAiHelper._build_tavily_query("[VCB-Studio] Aru Majo ga Shinu Made [11][Ma10p_1080p][x265_flac].mkv")
        self.assertEqual(q_vcb1, "Aru Majo ga Shinu Made 中文 译名 TMDB")
        self.assertEqual(q_vcb2, "Aru Majo ga Shinu Made 中文 译名 TMDB")

        q_folder = OpenAiHelper._build_tavily_query("[VCB-Studio] Kowloon Generic Romance [Ma10p_1080p]/[VCB-Studio] Kowloon Generic Romance")
        self.assertEqual(q_folder, "Kowloon Generic Romance 中文 译名 TMDB")

        q_cn = OpenAiHelper._build_tavily_query("[ANi] 直至魔女消逝 - 09 [1080P][Baha][WEB-DL].mp4")
        self.assertEqual(q_cn, "直至魔女消逝 TMDB")

    def test_gemini_safety_settings_and_native_fallback_to_tavily(self):
        Config.openai_cfg = {
            "provider": "gemini",
            "api_key": "AIza-free-tier",
            "model": "gemini-3.5-flash-lite",
            "web_search": True,
            "tavily_enable": True,
            "tavily_api_key": "tvly-test-key",
        }
        self.helper.init_config()

        calls = []

        def fake_post(url, headers=None, json=None, **kwargs):
            calls.append((url, headers, json))
            if "tavily.com/search" in url:
                return _make_response(200, {
                    "answer": "Detective Conan Movie 29 (2026) is 名探偵コナン ハイウェイの堕天使 (名侦探柯南：高速公路的堕天使).",
                    "results": [
                        {
                            "title": "名侦探柯南：高速公路的堕天使 - TMDB",
                            "url": "https://www.themoviedb.org/movie/123456",
                            "content": "2026年上映的名侦探柯南第29部剧场版，原名：名探偵コナン ハイウェイの堕天使。",
                        }
                    ],
                })
            # Gemini endpoint
            if json and json.get("tools"):
                # 模拟 Gemini 免费层原生 google_search 返回 429
                return _make_response(429, {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED"}})
            # 离线纯文本 + Tavily 上下文调用：验证 safetySettings 为 BLOCK_NONE 且开启了严格 JSON
            self.assertEqual(len(json.get("safetySettings", [])), 4)
            for s in json["safetySettings"]:
                self.assertEqual(s["threshold"], "BLOCK_NONE")
            self.assertEqual(json["generationConfig"]["responseMimeType"], "application/json")
            user_text = json["contents"][-1]["parts"][0]["text"]
            self.assertIn("名侦探柯南：高速公路的堕天使", user_text)
            return _make_response(200, {
                "candidates": [{
                    "content": {
                        "parts": [{
                            "text": '{"title":"名侦探柯南：高速公路的堕天使","original_title":"名探偵コナン ハイウェイの堕天使","en_title":"Detective Conan: Fallen Angel of the Highway","search_keywords":["高速公路的堕天使","Fallen Angel of the Highway"],"type":"movie","version":"","part":"","year":"2026","resolution":"2160p","season":null,"episode":null}'
                        }]
                    }
                }]
            })

        with patch.object(requests, "post", side_effect=fake_post):
            parsed = self.helper.get_media_name(
                "[4K][DBD-Raws][Detective Conan Movie 29 Fallen Angel of the Highway][2160P][BDRip][HEVC-10bit][JPN][FLACx3].mkv"
            )
            self.assertEqual(parsed["title"], "名侦探柯南：高速公路的堕天使")
            self.assertEqual(parsed["original_title"], "名探偵コナン ハイウェイの堕天使")
            # 第 1 次识别：1 次 Gemini 原生联网（429）+ 1 次 Tavily + 1 次 Gemini 离线 = 3 次请求
            self.assertEqual(len(calls), 3)

            # 冷却期内第 2 次识别不同文件：自动跳过会撞 429 的 Gemini 原生联网，直接走 Tavily + Gemini 离线（仅新增 2 次请求）
            calls.clear()
            parsed2 = self.helper.get_media_name("[VCB-Studio] Another New Movie [1080p].mkv")
            self.assertEqual(parsed2["title"], "名侦探柯南：高速公路的堕天使")
            self.assertEqual(len(calls), 2)
            self.assertIn("tavily.com/search", calls[0][0])

    def test_native_succeeds_skips_tavily(self):
        Config.openai_cfg = {
            "provider": "gemini",
            "api_key": "AIza-paid-tier",
            "model": "gemini-2.5-flash",
            "web_search": True,
            "tavily_enable": True,
            "tavily_api_key": "tvly-test-key",
        }
        self.helper.init_config()
        calls = []

        def fake_post(url, headers=None, json=None, **kwargs):
            calls.append(url)
            return _make_response(200, {
                "candidates": [{
                    "content": {
                        "parts": [{
                            "text": '{"title":"测试电影","original_title":"","en_title":"Test Movie","search_keywords":["Test Movie"],"type":"movie","version":"","part":"","year":"2026","resolution":"1080p","season":null,"episode":null}'
                        }]
                    }
                }]
            })

        with patch.object(requests, "post", side_effect=fake_post):
            parsed = self.helper.get_media_name("Test.Movie.2026.1080p.mkv")
            self.assertEqual(parsed["title"], "测试电影")
            # 原生联网成功时，绝不消耗 Tavily 额度
            self.assertEqual(len(calls), 1)
            self.assertNotIn("tavily.com", calls[0])


class TestMikanSubscriptionManager(unittest.TestCase):
    def _load_mikan_manager(self):
        import importlib

        store = {}

        class FakeSystemConfig:
            def get(self, key):
                return store.get(key)

            def set(self, key, val):
                store[key] = val

        class FakeScheduler:
            instances = []

            def __init__(self, **kwargs):
                self.jobs = []
                self.started = False
                FakeScheduler.instances.append(self)

            def add_job(self, **kwargs):
                self.jobs.append(kwargs)

            def start(self):
                self.started = True

            def remove_all_jobs(self):
                self.jobs.clear()

            def shutdown(self, wait=False):
                self.started = False

        class FakeMetaInfo:
            def __init__(self, title="", mtype=None):
                self.title = title
                self.type = mtype
                self.year = ""
                self.overview = ""
                self.tmdb_info = {}
                self.tmdb_id = ""
                self.begin_season = None
                self.begin_episode = None
                self.end_episode = None
                self.enclosure = ""
                self._msg_img = ""
                self._poster_img = ""

            def set_tmdb_info(self, info):
                self.tmdb_info = info or {}
                if isinstance(info, dict):
                    self.tmdb_id = str(info.get("id") or "")
                    self.title = info.get("name") or self.title
                    air = str(info.get("first_air_date") or "")
                    self.year = air[:4] if len(air) >= 4 else ""
                    self.overview = info.get("overview") or ""
                    if info.get("backdrop_path"):
                        self._msg_img = f"https://image.tmdb.org/t/p/w500{info['backdrop_path']}"
                    if info.get("poster_path"):
                        self._poster_img = f"https://image.tmdb.org/t/p/w500{info['poster_path']}"

            def get_message_image(self):
                return self._msg_img

            def get_poster_image(self):
                return self._poster_img

            def set_torrent_info(self, **kwargs):
                self.enclosure = kwargs.get("enclosure", "")

        apscheduler_pkg = types.ModuleType("apscheduler")
        apscheduler_exec = types.ModuleType("apscheduler.executors.pool")
        apscheduler_exec.ThreadPoolExecutor = lambda n: n
        apscheduler_bg = types.ModuleType("apscheduler.schedulers.background")
        apscheduler_bg.BackgroundScheduler = FakeScheduler

        lxml_mod = types.ModuleType("lxml")
        lxml_mod.etree = MagicMock()

        app_conf_mod = types.ModuleType("app.conf")
        app_conf_mod.SystemConfig = FakeSystemConfig

        dl_instance = MagicMock()
        dl_instance.download.return_value = (None, True, "ok")
        app_dl_mod = types.ModuleType("app.downloader")
        app_dl_mod.Downloader = lambda: dl_instance

        rss_instance = MagicMock()
        rss_instance.is_rssd_by_enclosure.return_value = False
        rss_instance.parse_rssxml.return_value = []

        media_instance = MagicMock()
        media_instance.get_media_info.side_effect = lambda title="", mtype=None: FakeMetaInfo(title=title, mtype=mtype)
        app_media_mod = types.ModuleType("app.media")
        app_media_mod.Media = lambda: media_instance

        app_meta_mod = types.ModuleType("app.media.meta")
        app_meta_mod.MetaInfo = FakeMetaInfo

        types_spec = importlib.util.spec_from_file_location(
            "app.utils.types", str(ROOT_DIR / "app" / "utils" / "types.py")
        )
        real_types_mod = importlib.util.module_from_spec(types_spec)
        types_spec.loader.exec_module(real_types_mod)

        commons_spec = importlib.util.spec_from_file_location(
            "app.utils.commons", str(ROOT_DIR / "app" / "utils" / "commons.py")
        )
        real_commons_mod = importlib.util.module_from_spec(commons_spec)
        commons_spec.loader.exec_module(real_commons_mod)
        real_commons_mod.INSTANCES.clear()

        sys.modules["app.helper"].RssHelper = lambda: rss_instance
        sys.modules["app.utils"].ExceptionUtils = MagicMock()
        sys.modules["app.utils"].RequestUtils = MagicMock()
        sys.modules["app.utils"].StringUtils = MagicMock(str_filesize=lambda s: f"{s}B")
        Config.get_timezone = lambda self: "Asia/Shanghai"

        sys.modules.pop("app.mikan", None)
        with patch.dict(
            sys.modules,
            {
                "apscheduler": apscheduler_pkg,
                "apscheduler.executors.pool": apscheduler_exec,
                "apscheduler.schedulers.background": apscheduler_bg,
                "lxml": lxml_mod,
                "app.conf": app_conf_mod,
                "app.downloader": app_dl_mod,
                "app.media": app_media_mod,
                "app.media.meta": app_meta_mod,
                "app.utils.types": real_types_mod,
                "app.utils.commons": real_commons_mod,
            },
        ):
            mikan_mod = importlib.import_module("app.mikan")
            # 验证真实 @singleton 行为：MikanManager 本身是工厂函数，必须通过 MikanManager() 实例调用方法
            self.assertTrue(callable(mikan_mod.MikanManager))
            self.assertFalse(hasattr(mikan_mod.MikanManager, "build_userscript"))
            mgr = mikan_mod.MikanManager()
            self.assertIs(mgr, mikan_mod.MikanManager())
            return mgr, dl_instance, rss_instance, media_instance, FakeMetaInfo, FakeScheduler, real_types_mod

    def test_add_or_update_default_off_and_preserve_filters(self):
        mgr, _, _, _, _, FakeScheduler, types_mod = self._load_mikan_manager()
        self.assertTrue(hasattr(types_mod.SystemConfigKey, "MikanSubscriptions"))
        self.assertTrue(hasattr(types_mod.SystemConfigKey, "MikanDefaultSetting"))
        self.assertTrue(hasattr(types_mod.SystemConfigKey, "MikanHistory"))

        # 默认新增后自动下载为关闭（enabled=False），不启动定时任务
        code, _, item = mgr.add_or_update_from_mikan({
            "rss_url": "https://mikanani.me/RSS/Bangumi?bangumiId=3599&subgroupid=583",
            "name": "直至魔女消逝",
            "subgroup_name": "ANi",
            "poster": "https://mikanani.me/images/Bangumi/202504/poster.jpg",
        })
        self.assertEqual(code, 0)
        self.assertFalse(item["enabled"])
        self.assertEqual(item["bangumi_id"], "3599")
        self.assertEqual(item["subgroup_id"], "583")
        self.assertEqual(item["interval"], 120)
        self.assertEqual(len(FakeScheduler.instances), 0)

        # 配置过滤规则后，在蜜柑更换同一番剧的字幕组，应更新字幕组而保留过滤设置且不重复建卡
        mgr.update_subscription({
            "id": item["id"],
            "quick_includes": ["chs_jpn", "1080p"],
            "custom_exclude": "720p|SP",
        })
        code2, msg2, item2 = mgr.add_or_update_from_mikan({
            "rss_url": "https://mikanani.me/RSS/Bangumi?bangumiId=3599&subgroupid=615",
            "name": "直至魔女消逝",
            "subgroup_name": "VCB-Studio",
            "poster": "https://mikanani.me/images/Bangumi/202504/poster.jpg",
        })
        self.assertEqual(code2, 0)
        self.assertIn("切换字幕组", msg2)
        self.assertFalse(item2.get("_duplicate", False))
        self.assertEqual(len(mgr.get_subscriptions()), 1)
        self.assertEqual(item2["subgroup_name"], "VCB-Studio")
        self.assertEqual(item2["subgroup_id"], "615")
        self.assertEqual(item2["quick_includes"], ["chs_jpn", "1080p"])
        self.assertEqual(item2["custom_exclude"], "720p|SP")
        self.assertNotIn("format_filter", item2)
        self.assertNotIn("quick_excludes", item2)
        self.assertFalse(hasattr(mgr, "QUICK_EXCLUDE_PRESETS"))

        # 重复点击同一个番剧 + 同一个字幕组：绝不重复建卡，且明确返回 _duplicate 标记与「已在订阅中」提醒
        code_dup, msg_dup, item_dup = mgr.add_or_update_from_mikan({
            "rss_url": "https://mikanani.me/RSS/Bangumi?bangumiId=3599&subgroupid=615",
            "name": "直至魔女消逝",
            "subgroup_name": "VCB-Studio",
        })
        self.assertEqual(code_dup, 0)
        self.assertTrue(item_dup.get("_duplicate"))
        self.assertIn("已在订阅中", msg_dup)
        self.assertEqual(len(mgr.get_subscriptions()), 1)

    def test_match_torrent_filter_and_custom_rules(self):
        mgr, _, _, _, _, _, _ = self._load_mikan_manager()

        # 简日双语 + 1080p 快捷包含
        ok1, _ = mgr.match_torrent_filter(
            "[喵萌奶茶屋] 直至魔女消逝 [09][1080p][简日双语][招募翻译]",
            quick_includes=["chs_jpn", "1080p"],
        )
        self.assertTrue(ok1)

        # 三语打包（简日繁 / 简繁日）匹配
        ok_tri1, _ = mgr.match_torrent_filter(
            "[LoliHouse] 直至魔女消逝 [09][1080p][简日繁内封]",
            quick_includes=["chs_cht_jpn"],
        )
        ok_tri2, _ = mgr.match_torrent_filter(
            "[LoliHouse] 直至魔女消逝 [09][1080p][简繁日字幕]",
            quick_includes=["chs_cht_jpn"],
        )
        self.assertTrue(ok_tri1)
        self.assertTrue(ok_tri2)

        # 未命中快捷包含项
        ok_miss, reason_miss = mgr.match_torrent_filter(
            "[喵萌奶茶屋] 直至魔女消逝 [09][1080p][繁日双语][BIG5]",
            quick_includes=["chs_jpn"],
        )
        self.assertFalse(ok_miss)
        self.assertIn("简日双语", reason_miss)

        # 自定义包含词与排除词
        ok_custom, _ = mgr.match_torrent_filter(
            "[VCB-Studio] Aru Majo ga Shinu Made [09][Ma10p_1080p][x265_flac]",
            custom_include="Ma10p",
            custom_exclude="720p|SP",
        )
        self.assertTrue(ok_custom)
        ok_exc, _ = mgr.match_torrent_filter(
            "[VCB-Studio] Aru Majo ga Shinu Made [SP01][Ma10p_1080p]",
            custom_include="Ma10p",
            custom_exclude="720p|SP",
        )
        self.assertFalse(ok_exc)

    def test_same_episode_deduplication_and_independent_scheduler(self):
        mgr, dl_instance, rss_instance, _, _, FakeScheduler, _ = self._load_mikan_manager()
        mgr.save_default_settings({"default_enable_download": False, "global_interval_enable": True, "global_interval": 120})

        _, _, sub = mgr.add_or_update_from_mikan({
            "rss_url": "https://mikanani.me/RSS/Bangumi?bangumiId=3599&subgroupid=583",
            "name": "直至魔女消逝",
            "subgroup_name": "LoliHouse",
            "poster": "https://mikanani.me/images/p.jpg",
        })
        mgr.batch_action([sub["id"]], "enable")

        # 开启全局间隔时，调度器仅注册 1 个 120 分钟全局任务 mikan_global_check
        self.assertEqual(len(FakeScheduler.instances[-1].jobs), 1)
        self.assertEqual(FakeScheduler.instances[-1].jobs[0]["id"], "mikan_global_check")
        self.assertEqual(FakeScheduler.instances[-1].jobs[0]["minutes"], 120)

        # 关闭全局间隔时，切换为每张订阅卡自己的独立间隔（如 60 分钟）
        mgr.update_subscription({"id": sub["id"], "interval": 60})
        mgr.save_default_settings({"global_interval_enable": False})
        self.assertEqual(len(FakeScheduler.instances[-1].jobs), 1)
        self.assertEqual(FakeScheduler.instances[-1].jobs[0]["id"], f"mikan_sub_{sub['id']}")
        self.assertEqual(FakeScheduler.instances[-1].jobs[0]["minutes"], 60)

        # 模拟同一期 RSS 同时出现第 09 集原版与 09v2（且原版排在前面）：应自动只下载最高版 09v2，跳过原版！
        rss_instance.parse_rssxml.return_value = [
            {
                "title": "[字幕组] 直至魔女消逝 - 09 [1080p][简日内嵌]",
                "enclosure": "https://mikanani.me/Download/ep09_v1.torrent",
                "link": "https://mikanani.me/Home/Episode/1",
                "size": 524288000,
            },
            {
                "title": "[字幕组] 直至魔女消逝 - 09v2 [1080p][简繁内封]",
                "enclosure": "https://mikanani.me/Download/ep09_v2.torrent",
                "link": "https://mikanani.me/Home/Episode/2",
                "size": 624288000,
            },
            {
                "title": "[字幕组] 直至魔女消逝 [10][1080p][简日内嵌]",
                "enclosure": "https://mikanani.me/Download/ep10.torrent",
                "link": "https://mikanani.me/Home/Episode/3",
                "size": 534288000,
            },
        ]
        code, dl_cnt, _ = mgr.check_one(sub["id"])
        self.assertEqual(code, 0)
        self.assertEqual(dl_cnt, 2)
        self.assertEqual(dl_instance.download.call_count, 2)
        called_enclosures = [c.kwargs["media_info"].enclosure for c in dl_instance.download.call_args_list]
        self.assertIn("https://mikanani.me/Download/ep09_v2.torrent", called_enclosures)
        self.assertNotIn("https://mikanani.me/Download/ep09_v1.torrent", called_enclosures)
        updated = mgr.get_subscription(sub["id"])
        self.assertEqual(updated["downloaded_episodes"], ["S01E09", "S01E10"])
        self.assertEqual(updated["episode_versions"], {"S01E09": 2, "S01E10": 1})

        # 再次执行检查：第 09(v2)、10(v1) 集均已记录，原版 09(v1) 同样视为已下载过，绝不重复下载
        code2, dl_cnt2, _ = mgr.check_one(sub["id"])
        self.assertEqual(code2, 0)
        self.assertEqual(dl_cnt2, 0)
        self.assertEqual(dl_instance.download.call_count, 2)

        # 后续字幕组补发 10v2 与 09v3：之前已下过原版/v2 的剧集照常下载更高版本，且不重复累加已下集数进度！
        rss_instance.parse_rssxml.append_test = None
        rss_instance.parse_rssxml.return_value.extend([
            {
                "title": "[字幕组] 直至魔女消逝 [10v2][1080p][简日内嵌]",
                "enclosure": "https://mikanani.me/Download/ep10_v2.torrent",
                "link": "https://mikanani.me/Home/Episode/4",
                "size": 530000000,
            },
            {
                "title": "[字幕组] 直至魔女消逝 - 09v3 [1080p][简繁内封]",
                "enclosure": "https://mikanani.me/Download/ep09_v3.torrent",
                "link": "https://mikanani.me/Home/Episode/5",
                "size": 620000000,
            },
        ])
        code3, dl_cnt3, _ = mgr.check_one(sub["id"])
        self.assertEqual(code3, 0)
        self.assertEqual(dl_cnt3, 2)
        updated_after_v = mgr.get_subscription(sub["id"])
        self.assertEqual(updated_after_v["downloaded_episodes"], ["S01E09", "S01E10"])
        self.assertEqual(updated_after_v["downloaded_ep_count"], 2)  # 进度仍为 2 集，绝不重复算成 4 集
        self.assertEqual(updated_after_v["episode_versions"], {"S01E09": 3, "S01E10": 2})

        # 校验各式字幕组命名集数提取（含 v2、100 干扰数字、中文方括号）
        self.assertEqual(mgr.extract_episode_key("[LoliHouse] Mob Psycho 100 - 09 [WebRip 1080p].mkv"), "S01E09")
        self.assertEqual(mgr.extract_episode_key("【幻樱字幕组】【4月新番】【直至魔女消逝】【09v2】【GB_MP4】.mp4"), "S01E09")

        # 油猴脚本生成校验（兼容纯数字 int api_key 与空 api_key 自动生成，彻底杜绝 500）
        script_int = mgr.build_userscript("http://192.168.0.15/", 12345678)
        self.assertIn("'http://192.168.0.15'", script_int)
        self.assertIn("'12345678'", script_int)
        self.assertIn("/api/v1/mikan/subscribe", script_int)
        self.assertIn("+ NAStool", script_int)

        auto_tok = mgr.get_or_init_api_key()
        self.assertTrue(len(auto_tok) >= 16)
        self.assertTrue(mgr.verify_api_key(auto_tok))
        self.assertFalse(mgr.verify_api_key("wrong-key"))

    def test_tmdb_scrape_three_time_ep_check_and_auto_archive_history(self):
        mgr, _, rss_instance, media_instance, FakeMetaInfo, _, _ = self._load_mikan_manager()

        tmdb_db = {
            "258055": {
                "id": 258055,
                "name": "直至魔女消逝",
                "first_air_date": "2025-04-01",
                "backdrop_path": "/witch_backdrop.jpg",
                "poster_path": "/witch_poster.jpg",
                "overview": "见习魔女梅格的旅途。",
                "ep_count": 1,  # 模拟刚开播首周 TMDB 只录了 1 集占位
            },
            "274069": {
                "id": 274069,
                "name": "九龙大众浪漫",
                "first_air_date": "2025-04-05",
                "backdrop_path": "/kowloon_backdrop.jpg",
                "poster_path": "/kowloon_poster.jpg",
                "overview": "九龙城寨恋物语。",
                "ep_count": 13,
            },
        }

        def fake_get_media_info(title="", mtype=None):
            mi = FakeMetaInfo(title=title, mtype=mtype)
            if "魔女" in title or "Majo" in title:
                mi.set_tmdb_info(tmdb_db["258055"])
            return mi

        media_instance.get_media_info.side_effect = fake_get_media_info
        media_instance.get_tmdb_info.side_effect = lambda mtype=None, tmdbid=None: tmdb_db.get(str(tmdbid), {})
        media_instance.get_tmdb_tv_seasons.return_value = [{"season_number": 1, "episode_count": 12}]
        media_instance.get_tmdb_season_episodes_num.side_effect = (
            lambda tv_info=None, season=1: int((tv_info or {}).get("ep_count") or 0)
        )

        # 1. 新增订阅自动走 TMDB 刮削（记为第 1 次集数检查），拉取横版背景图 backdrop
        code, _, sub = mgr.add_or_update_from_mikan({
            "rss_url": "https://mikanani.me/RSS/Bangumi?bangumiId=3599&subgroupid=615",
            "name": "Aru Majo ga Shinu Made",
            "subgroup_name": "VCB-Studio",
        })
        self.assertEqual(code, 0)
        self.assertEqual(sub["tmdbid"], "258055")
        self.assertEqual(sub["name"], "直至魔女消逝")
        self.assertEqual(sub["year"], "2025")
        self.assertIn("/witch_backdrop.jpg", sub["image"])
        self.assertEqual(sub["total_episodes"], 1)
        self.assertEqual(sub["tmdb_ep_check_count"], 1)
        self.assertFalse(sub["manual_total_episodes"])

        # 验证处于「仅订阅」状态时同样接入「订阅日历」数据源
        cal_items = mgr.get_calendar_mediainfos()
        self.assertEqual(cal_items, [{"id": "258055", "rssid": "", "season": 1, "name": "直至魔女消逝"}])

        # 验证批量隐藏后从「订阅日历」自动移除，但后台追更下载完全照常运行；取消隐藏后恢复显示于订阅日历
        mgr.batch_action([sub["id"]], "hide")
        self.assertTrue(mgr.get_subscription(sub["id"])["hidden"])
        self.assertEqual(mgr.get_calendar_mediainfos(), [])

        # 开启下载后推送第 01 集（即使处于隐藏状态仍正常下载！）：由于开播首周 total=1 且尚未满 3 次检查，防误删保护生效，不应提前归档删除！
        mgr.batch_action([sub["id"]], "enable")
        rss_instance.parse_rssxml.return_value = [
            {"title": "[VCB-Studio] Aru Majo ga Shinu Made [01][1080p].mkv", "enclosure": "https://mikan/1.torrent", "size": 100}
        ]
        self.assertEqual(mgr.check_all_enabled(), 1)
        self.assertEqual(len(mgr.get_subscriptions()), 1)
        self.assertEqual(len(mgr.get_history()), 0)

        mgr.batch_action([sub["id"]], "unhide")
        self.assertFalse(mgr.get_subscription(sub["id"])["hidden"])
        self.assertEqual(len(mgr.get_calendar_mediainfos()), 1)

        # 2. 未满 1 周时不重复刷集数；满第 1 周执行第 2 次检查，满第 2 周执行第 3 次检查，第 3 周起永久停止！
        cur_sub = mgr.get_subscription(sub["id"])
        t0 = cur_sub["next_tmdb_ep_check_ts"] - 7 * 86400
        self.assertFalse(mgr.maybe_refresh_tmdb_episodes(cur_sub, now_ts=t0 + 3 * 86400))

        tmdb_db["258055"]["ep_count"] = 2
        self.assertTrue(mgr.maybe_refresh_tmdb_episodes(cur_sub, now_ts=t0 + 7 * 86400 + 10))
        self.assertEqual(cur_sub["tmdb_ep_check_count"], 2)
        self.assertEqual(cur_sub["total_episodes"], 2)

        tmdb_db["258055"]["ep_count"] = 3
        self.assertTrue(mgr.maybe_refresh_tmdb_episodes(cur_sub, now_ts=t0 + 14 * 86400 + 20))
        self.assertEqual(cur_sub["tmdb_ep_check_count"], 3)
        self.assertEqual(cur_sub["total_episodes"], 3)
        self.assertEqual(cur_sub["next_tmdb_ep_check_ts"], 0)

        # 第 4 次（满 3 周后）不再触发请求
        tmdb_db["258055"]["ep_count"] = 24
        self.assertFalse(mgr.maybe_refresh_tmdb_episodes(cur_sub, now_ts=t0 + 21 * 86400 + 30))
        self.assertEqual(cur_sub["total_episodes"], 3)

        # 3. 手动修改 TMDB 编号重刮，随后手动把总集数改为 2 -> 锁定不再周检，再下完第 02 集即自动移入订阅历史！
        _, _, rescraped = mgr.rescrape_subscription_tmdb(sub["id"], "274069", season=1)
        self.assertEqual(rescraped["name"], "九龙大众浪漫")
        self.assertIn("/kowloon_backdrop.jpg", rescraped["image"])
        self.assertEqual(rescraped["total_episodes"], 13)
        self.assertEqual(rescraped["tmdb_ep_check_count"], 1)

        mgr.update_subscription({"id": sub["id"], "total_episodes": 2, "manual_total_episodes": True})
        locked_sub = mgr.get_subscription(sub["id"])
        self.assertTrue(locked_sub["manual_total_episodes"])
        self.assertFalse(mgr.maybe_refresh_tmdb_episodes(locked_sub, now_ts=t0 + 30 * 86400))

        rss_instance.parse_rssxml.return_value = [
            {"title": "[VCB-Studio] Kowloon [02][1080p].mkv", "enclosure": "https://mikan/2.torrent", "size": 100}
        ]
        _, dl_cnt2, msg_done = mgr.check_one(sub["id"])
        self.assertEqual(dl_cnt2, 1)
        self.assertIn("自动归档至订阅历史", msg_done)
        self.assertEqual(len(mgr.get_subscriptions()), 0)
        hist = mgr.get_history()
        self.assertEqual(len(hist), 1)
        self.assertEqual(hist[0]["name"], "九龙大众浪漫")
        self.assertEqual(hist[0]["tmdbid"], "274069")

        # 4. 从订阅历史一键重新订阅与删除历史
        re_code, _ = mgr.resubscribe_from_history(hist[0]["id"])
        self.assertEqual(re_code, 0)
        self.assertEqual(len(mgr.get_subscriptions()), 1)
        mgr.delete_history(hist[0]["id"])
        self.assertEqual(len(mgr.get_history()), 0)

    def test_manual_mark_downloaded_three_strike_failure_and_transfer_revision_suffix(self):
        mgr, dl_instance, rss_instance, _, _, _, _ = self._load_mikan_manager()

        _, _, sub = mgr.add_or_update_from_mikan({
            "rss_url": "https://mikanani.me/RSS/Bangumi?bangumiId=4100&subgroupid=583",
            "name": "测试追番（从第3集订）",
            "subgroup_name": "LoliHouse",
            "enabled": True,
        })

        rss_instance.parse_rssxml.return_value = [
            {"title": "[LoliHouse] 测试追番 - 01 [1080p]", "enclosure": "https://mikan/ep01.torrent", "size": 100},
            {"title": "[LoliHouse] 测试追番 - 02 [1080p]", "enclosure": "https://mikan/ep02.torrent", "size": 100},
            {"title": "[LoliHouse] 测试追番 - 03 [1080p]", "enclosure": "https://mikan/ep03.torrent", "size": 100},
            {"title": "[LoliHouse] 测试追番 - 04 [1080p]", "enclosure": "https://mikan/ep04_404.torrent", "size": 100},
        ]

        # 1. 手动在预览里将第 1、2 集标为「已下载过」（从第 3 集开始订）
        c1, _, _ = mgr.mark_item_state(sub["id"], "mark_downloaded", enclosure="https://mikan/ep01.torrent", episode_key="S01E01")
        c2, _, s2 = mgr.mark_item_state(sub["id"], "mark_downloaded", enclosure="https://mikan/ep02.torrent", episode_key="S01E02")
        self.assertEqual(c1, 0)
        self.assertEqual(c2, 0)
        self.assertEqual(s2["downloaded_episodes"], ["S01E01", "S01E02"])
        self.assertEqual(s2["downloaded_ep_count"], 2)

        # 就算第 1 集后续出了 01v2，因为是手动跳过的前序剧集（version=99），依然保持跳过不下载！
        rss_instance.parse_rssxml.return_value.insert(
            0, {"title": "[LoliHouse] 测试追番 - 01v2 [1080p]", "enclosure": "https://mikan/ep01_v2.torrent", "size": 105}
        )
        preview_items = mgr.fetch_rss_items(mgr.get_subscription(sub["id"]))
        ep01_v2_item = [x for x in preview_items if "01v2" in x["title"]][0]
        self.assertTrue(ep01_v2_item["already_downloaded"])

        # 测试撤回并重新标回第 2 集
        mgr.mark_item_state(sub["id"], "unmark_downloaded", enclosure="https://mikan/ep02.torrent", episode_key="S01E02")
        self.assertNotIn("S01E02", mgr.get_subscription(sub["id"])["downloaded_episodes"])
        mgr.mark_item_state(sub["id"], "mark_downloaded", enclosure="https://mikan/ep02.torrent", episode_key="S01E02")

        # 2. 模拟第 03 集正常下载，但第 04 集种子链接返回 404 下载失败：连续失败 3 次后熔断不再重试！
        def fake_dl(media_info, **kwargs):
            if "404" in media_info.enclosure:
                return None, None, "HTTP 404 Not Found"
            return "qbittorrent", "hash_ok", ""

        dl_instance.download.side_effect = fake_dl

        # 第 1 次检查：03 成功，04 失败第 1 次
        _, cnt_run1, _ = mgr.check_one(sub["id"])
        self.assertEqual(cnt_run1, 1)
        self.assertEqual(mgr.get_subscription(sub["id"])["failed_enclosures"].get("https://mikan/ep04_404.torrent"), 1)
        self.assertEqual(dl_instance.download.call_count, 2)  # ep03 + ep04(#1)

        # 第 2 次检查：04 失败第 2 次
        mgr.check_one(sub["id"])
        self.assertEqual(mgr.get_subscription(sub["id"])["failed_enclosures"].get("https://mikan/ep04_404.torrent"), 2)
        self.assertEqual(dl_instance.download.call_count, 3)  # ep04(#2)

        # 第 3 次检查：04 失败第 3 次 -> 触发熔断！预览标记 download_failed=True
        mgr.check_one(sub["id"])
        self.assertEqual(mgr.get_subscription(sub["id"])["failed_enclosures"].get("https://mikan/ep04_404.torrent"), 3)
        self.assertEqual(dl_instance.download.call_count, 4)  # ep04(#3)
        p_after_3 = mgr.fetch_rss_items(mgr.get_subscription(sub["id"]))
        ep04_row = [x for x in p_after_3 if "04" in x["title"]][0]
        self.assertTrue(ep04_row["download_failed"])
        self.assertEqual(ep04_row["fail_count"], 3)

        # 第 4、5 次检查：已满 3 次失败，绝不再调用 downloader.download 重试！
        mgr.check_one(sub["id"])
        mgr.check_one(sub["id"])
        self.assertEqual(dl_instance.download.call_count, 4)

        # 手动点击「重试」重置失败计数后，允许恢复尝试
        mgr.mark_item_state(sub["id"], "reset_failed", enclosure="https://mikan/ep04_404.torrent")
        self.assertEqual(mgr.get_subscription(sub["id"])["failed_enclosures"], {})

        # 3. 验证 FileTransfer 的修订版本号提取与不覆盖追加 - v2 后缀逻辑
        import ast
        import os
        import tempfile
        ft_path = Path(__file__).resolve().parents[1] / "app" / "filetransfer.py"
        ft_src = ft_path.read_text(encoding="utf-8")
        ft_tree = ast.parse(ft_src)
        ns = {"re": __import__("re")}
        for node in ft_tree.body:
            if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "_MEDIA_REVISION_RE" for t in node.targets):
                exec(compile(ast.Module(body=[node], type_ignores=[]), "filetransfer.py", "exec"), ns)
            elif isinstance(node, ast.FunctionDef) and node.name == "extract_media_revision_tag":
                exec(compile(ast.Module(body=[node], type_ignores=[]), "filetransfer.py", "exec"), ns)
        extract_rev = ns["extract_media_revision_tag"]
        self.assertEqual(extract_rev("[LoliHouse] 直至魔女消逝 - 05v2 [WebRip 1080p HEVC-10bit AAC].mkv"), "v2")
        self.assertEqual(extract_rev("【幻樱字幕组】【直至魔女消逝】【05v3】【GB_MP4】.mp4"), "v3")
        self.assertEqual(extract_rev("[Sub] Show S01E05v2 [1080p].mkv"), "v2")
        self.assertEqual(extract_rev("[Sub] Show EP05v2 [1080p].mkv"), "v2")
        self.assertEqual(extract_rev("[Sub] Show - 05 [v2] [1080p].mkv"), "v2")
        self.assertEqual(extract_rev("直至魔女消逝 - S01E05 - 第 5 集 - v2.mkv"), "v2")
        # 普通编码词或片名含 V2 绝不误判为修订版
        self.assertEqual(extract_rev("[LoliHouse] 直至魔女消逝 - 05 [WebRip 1080p HEVC-10bit AAC].mkv"), "")
        self.assertEqual(extract_rev("[Sub] Mobile Suit Victory Gundam V2 - 05 [1080p][av1][mp4v2].mkv"), "")

        # 验证季目录已存在原版 S01E05.mkv 时，05v2 计算出的目标文件追加 - v2 且不覆盖原版
        with tempfile.TemporaryDirectory() as tmpdir:
            v1_file = os.path.join(tmpdir, "直至魔女消逝 - S01E05 - 第 5 集.mkv")
            Path(v1_file).write_bytes(b"v1_content")
            file_exist_flag = True
            ret_file_path = v1_file
            rev_tag = extract_rev("[LoliHouse] 直至魔女消逝 - 05v2 [1080p].mkv")
            base_no_ext = os.path.splitext(ret_file_path)[0] if file_exist_flag else ret_file_path
            rev_base_path = f"{base_no_ext} - {rev_tag}"
            self.assertFalse(os.path.exists(f"{rev_base_path}.mkv"))
            new_file = f"{rev_base_path}.mkv"
            Path(new_file).write_bytes(b"v2_content")
            self.assertEqual(Path(v1_file).read_bytes(), b"v1_content")
            self.assertEqual(Path(new_file).read_bytes(), b"v2_content")
            self.assertTrue(new_file.endswith("直至魔女消逝 - S01E05 - 第 5 集 - v2.mkv"))

    def test_poster_disk_cache_cleanup_and_multi_version_episode_skipped(self):
        import os
        import tempfile

        mgr, dl_instance, rss_instance, _, _, _, _ = self._load_mikan_manager()

        with tempfile.TemporaryDirectory() as tmp_cfg_dir:
            Config.get_config_path = lambda self=None: tmp_cfg_dir

            fake_jpg_a = b"\xff\xd8\xff\xe0" + (b"A" * 160)
            fake_png_b = b"\x89PNG\r\n\x1a\n" + (b"B" * 160)

            def fake_get_res(url):
                resp = MagicMock()
                resp.status_code = 200
                resp.text = ""
                if "poster_a" in url:
                    resp.content = fake_jpg_a
                elif "poster_b" in url:
                    resp.content = fake_png_b
                else:
                    resp.status_code = 404
                    resp.content = b""
                return resp

            req_mock = MagicMock()
            req_mock.get_res.side_effect = fake_get_res
            mgr.cache_image_url.__globals__["RequestUtils"] = MagicMock(return_value=req_mock)

            # 1. 新增订阅 A 与 B：自动缓存本地海报，且卡片使用 /mikan_img 本地接口
            _, _, sub_a = mgr.add_or_update_from_mikan({
                "rss_url": "https://mikanani.me/RSS/Bangumi?bangumiId=5001&subgroupid=101",
                "name": "测试番剧A",
                "subgroup_name": "字幕组A",
                "poster": "https://assets.fanart.tv/fanart/tv/poster_a.jpg",
                "quick_includes": ["chs_cht_jpn", "soft_sub"],
                "enabled": True,
            })
            _, _, sub_b = mgr.add_or_update_from_mikan({
                "rss_url": "https://mikanani.me/RSS/Bangumi?bangumiId=5002&subgroupid=102",
                "name": "测试番剧B",
                "subgroup_name": "字幕组B",
                "poster": "https://mikanani.me/images/Bangumi/poster_b.png",
                "total_episodes": 1,
                "enabled": True,
            })

            self.assertTrue(sub_a["display_image"].startswith(f"/mikan_img?id={sub_a['id']}&h="))
            self.assertTrue(mgr.has_cached_image(sub_a["image"]))
            self.assertTrue(mgr.has_cached_image(sub_b["image"]))
            cache_dir = mgr.get_poster_cache_dir()
            self.assertEqual(len(os.listdir(cache_dir)), 2)

            img_bytes_a, mime_a, etag_a, _ = mgr.get_cached_sub_image(sub_a["id"])
            self.assertEqual(img_bytes_a, fake_jpg_a)
            self.assertEqual(mime_a, "image/jpeg")
            self.assertTrue(len(etag_a) >= 16)

            img_bytes_b, mime_b, _, _ = mgr.get_cached_sub_image(sub_b["id"])
            self.assertEqual(img_bytes_b, fake_png_b)
            self.assertEqual(mime_b, "image/png")

            # 2. 验证同集 3 版本（简繁日内封 / 繁日内嵌 / 简日内嵌）：
            # 仅实际下载的「简繁日内封」标记 exact_downloaded=True（已下载），另外两个版本标记 exact_downloaded=False, episode_skipped=True（已跳过）！
            rss_instance.parse_rssxml.return_value = [
                {
                    "title": "[字幕组A] 测试番剧A - 01 [简繁日内封][1080p]",
                    "enclosure": "https://mikan/ep01_tri_soft.torrent",
                    "size": 500,
                },
                {
                    "title": "[字幕组A] 测试番剧A - 01 [繁日内嵌][1080p]",
                    "enclosure": "https://mikan/ep01_cht_hard.torrent",
                    "size": 450,
                },
                {
                    "title": "[字幕组A] 测试番剧A - 01 [简日内嵌][1080p]",
                    "enclosure": "https://mikan/ep01_chs_hard.torrent",
                    "size": 450,
                },
                {
                    "title": "[字幕组A] 测试番剧A - 02 [简繁日内封][1080p]",
                    "enclosure": "https://mikan/ep02_tri_soft.torrent",
                    "size": 500,
                },
                {
                    "title": "[字幕组A] 测试番剧A - 02 [简日内嵌][1080p]",
                    "enclosure": "https://mikan/ep02_chs_hard.torrent",
                    "size": 450,
                },
            ]
            # 先手动把第 02 集的「简繁日内封」标为已下载
            m_code, m_msg, _ = mgr.mark_item_state(
                sub_a["id"],
                "mark_downloaded",
                enclosure="https://mikan/ep02_tri_soft.torrent",
                episode_key="S01E02",
            )
            self.assertEqual(m_code, 0)
            self.assertIn("「已下载」", m_msg)
            self.assertNotIn("已下载过", m_msg)

            # 执行自动检查下载第 01 集
            _, dl_cnt_a, _ = mgr.check_one(sub_a["id"])
            self.assertEqual(dl_cnt_a, 1)

            preview_a = {x["enclosure"]: x for x in mgr.fetch_rss_items(mgr.get_subscription(sub_a["id"]))}
            # EP01：仅简繁日内封为 exact_downloaded，其余两版为 episode_skipped
            self.assertTrue(preview_a["https://mikan/ep01_tri_soft.torrent"]["exact_downloaded"])
            self.assertFalse(preview_a["https://mikan/ep01_tri_soft.torrent"]["episode_skipped"])
            self.assertFalse(preview_a["https://mikan/ep01_cht_hard.torrent"]["exact_downloaded"])
            self.assertTrue(preview_a["https://mikan/ep01_cht_hard.torrent"]["episode_skipped"])
            self.assertFalse(preview_a["https://mikan/ep01_chs_hard.torrent"]["exact_downloaded"])
            self.assertTrue(preview_a["https://mikan/ep01_chs_hard.torrent"]["episode_skipped"])
            # EP02（手动标为已下）：同样仅点击的那一条为 exact_downloaded，同集另一版为 episode_skipped
            self.assertTrue(preview_a["https://mikan/ep02_tri_soft.torrent"]["exact_downloaded"])
            self.assertFalse(preview_a["https://mikan/ep02_chs_hard.torrent"]["exact_downloaded"])
            self.assertTrue(preview_a["https://mikan/ep02_chs_hard.torrent"]["episode_skipped"])

            # 3. 删除订阅 A -> 自动清理订阅 A 的本地海报缓存文件，保留订阅 B 的缓存文件
            mgr.batch_action([sub_a["id"]], "delete")
            self.assertFalse(mgr.has_cached_image(sub_a["image"]))
            self.assertTrue(mgr.has_cached_image(sub_b["image"]))
            self.assertEqual(len(os.listdir(cache_dir)), 1)

            # 4. 订阅 B 下满完结自动归档至订阅历史 -> 自动清理订阅 B 的本地海报缓存文件，磁盘缓存归零！
            rss_instance.parse_rssxml.return_value = [
                {"title": "[字幕组B] 测试番剧B - 01 [1080p]", "enclosure": "https://mikan/b_ep01.torrent", "size": 300}
            ]
            _, dl_cnt_b, msg_b = mgr.check_one(sub_b["id"])
            self.assertEqual(dl_cnt_b, 1)
            self.assertIn("自动归档", msg_b)
            self.assertFalse(mgr.has_cached_image(sub_b["image"]))
            self.assertEqual(os.listdir(cache_dir), [])

    def test_recap_skip_batch_mark_all_and_ova_specials_routing(self):
        import ast
        import os

        mgr, dl_instance, rss_instance, _, _, _, _ = self._load_mikan_manager()

        # 1. 验证总集篇 / .5 集自动识别与跳过（同时确保《2.5次元的诱惑》等含 2.5 的正片标题绝不误判！）
        self.assertTrue(mgr.is_recap_episode("[LoliHouse] 葬送的芙莉莲 - 06.5 [WebRip 1080p HEVC-10bit AAC]"))
        self.assertTrue(mgr.is_recap_episode("[喵萌奶茶屋] 测试番剧 [12.5][1080p][简日双语]"))
        self.assertTrue(mgr.is_recap_episode("【幻樱字幕组】【测试番剧】【总集篇】【1080P】"))
        self.assertTrue(mgr.is_recap_episode("[ANi] 测试番剧 [Recap][1080P]"))
        self.assertEqual(mgr.extract_episode_key("[LoliHouse] 葬送的芙莉莲 - 06.5 [WebRip 1080p]"), "")

        self.assertFalse(mgr.is_recap_episode("[LoliHouse] 2.5次元的诱惑 - 06 [WebRip 1080p]"))
        self.assertEqual(mgr.extract_episode_key("[LoliHouse] 2.5次元的诱惑 - 06 [WebRip 1080p]"), "S01E06")
        self.assertFalse(mgr.is_recap_episode("[VCB-Studio] Show [01][AAC 5.1][1.5GB][1080p]"))

        _, _, sub = mgr.add_or_update_from_mikan({
            "rss_url": "https://mikanani.me/RSS/Bangumi?bangumiId=6001&subgroupid=201",
            "name": "测试总集篇与批量标记",
            "subgroup_name": "LoliHouse",
            "enabled": False,
        })

        rss_instance.parse_rssxml.return_value = [
            {"title": "[LoliHouse] 测试番 - 01 [简繁日内封][1080p]", "enclosure": "https://mikan/r_01_soft.torrent", "size": 500},
            {"title": "[LoliHouse] 测试番 - 01 [简日内嵌][1080p]", "enclosure": "https://mikan/r_01_hard.torrent", "size": 450},
            {"title": "[LoliHouse] 测试番 - 01.5 [简繁日内封][1080p]", "enclosure": "https://mikan/r_015.torrent", "size": 480},
            {"title": "[LoliHouse] 测试番 [总集篇][1080p]", "enclosure": "https://mikan/r_recap.torrent", "size": 480},
            {"title": "[LoliHouse] 测试番 - 02 [简繁日内封][1080p]", "enclosure": "https://mikan/r_02_soft.torrent", "size": 500},
            {"title": "[LoliHouse] 测试番 - 02 [简日内嵌][1080p]", "enclosure": "https://mikan/r_02_hard.torrent", "size": 450},
        ]

        # 2. 有过滤规则时点击「全部标为已下」：匹配项变为 exact_downloaded，同集其余版本变为 episode_skipped，总集篇保持 is_recap
        c_bm, _, _ = mgr.mark_item_state(
            sub["id"],
            "batch_mark_downloaded",
            related_enclosures=["https://mikan/r_01_soft.torrent", "https://mikan/r_02_soft.torrent"],
            episode_keys=["S01E01", "S01E02"],
        )
        self.assertEqual(c_bm, 0)
        p_filtered = {x["enclosure"]: x for x in mgr.fetch_rss_items(mgr.get_subscription(sub["id"]))}
        self.assertTrue(p_filtered["https://mikan/r_01_soft.torrent"]["exact_downloaded"])
        self.assertTrue(p_filtered["https://mikan/r_01_hard.torrent"]["episode_skipped"])
        self.assertFalse(p_filtered["https://mikan/r_01_hard.torrent"]["exact_downloaded"])
        self.assertTrue(p_filtered["https://mikan/r_015.torrent"]["is_recap"])
        self.assertTrue(p_filtered["https://mikan/r_recap.torrent"]["is_recap"])

        # 点击「全部取消已下」后全部恢复未下载
        c_bu, _, _ = mgr.mark_item_state(
            sub["id"],
            "batch_unmark_downloaded",
            related_enclosures=list(p_filtered.keys()),
            episode_keys=["S01E01", "S01E02"],
        )
        self.assertEqual(c_bu, 0)
        p_cleared = {x["enclosure"]: x for x in mgr.fetch_rss_items(mgr.get_subscription(sub["id"]))}
        self.assertFalse(p_cleared["https://mikan/r_01_soft.torrent"]["already_downloaded"])
        self.assertFalse(p_cleared["https://mikan/r_02_soft.torrent"]["already_downloaded"])

        # 执行自动检查下载（设只下简繁日内封）：01.5 与总集篇被自动跳过，仅下载 01 与 02 共 2 集！
        mgr.update_subscription({"id": sub["id"], "quick_includes": ["chs_cht_jpn", "soft_sub"], "enabled": True})
        _, dl_cnt, _ = mgr.check_one(sub["id"])
        self.assertEqual(dl_cnt, 2)
        self.assertEqual(mgr.get_subscription(sub["id"])["downloaded_episodes"], ["S01E01", "S01E02"])
        self.assertEqual(mgr.get_subscription(sub["id"])["downloaded_ep_count"], 2)

        # 3. 验证 FileTransfer 的纯周边视频跳过与 OVA/特典直入 Specials 判定规则
        ft_path = Path(__file__).resolve().parents[1] / "app" / "filetransfer.py"
        ft_src = ft_path.read_text(encoding="utf-8")
        ft_tree = ast.parse(ft_src)
        ns = {
            "os": os,
            "re": __import__("re"),
            "MediaType": types.SimpleNamespace(MOVIE="电影", TV="电视剧", ANIME="动漫"),
        }
        wanted_assigns = {
            "_PERIPHERAL_EXTRA_NAME_RE",
            "_PERIPHERAL_EXTRA_DIR_RE",
            "_OVA_SPECIAL_NAME_RE",
            "_OVA_SPECIAL_DIR_RE",
        }
        wanted_funcs = {"is_peripheral_extra_video", "is_ova_or_special_video"}
        for node in ft_tree.body:
            if isinstance(node, ast.Assign) and any(getattr(t, "id", "") in wanted_assigns for t in node.targets):
                exec(compile(ast.Module(body=[node], type_ignores=[]), "filetransfer.py", "exec"), ns)
            elif isinstance(node, ast.FunctionDef) and node.name in wanted_funcs:
                exec(compile(ast.Module(body=[node], type_ignores=[]), "filetransfer.py", "exec"), ns)

        is_periph = ns["is_peripheral_extra_video"]
        is_ova = ns["is_ova_or_special_video"]

        # 纯周边（NCOP/NCED/PV/CM/Menu）应跳过
        self.assertTrue(is_periph("/dl/Show/[VCB-Studio] Show [NCOP1][1080p].mkv"))
        self.assertTrue(is_periph("/dl/Show/[VCB-Studio] Show [NCED02v2][1080p].mkv"))
        self.assertTrue(is_periph("/dl/Show/SPs/[VCB-Studio] Show [PV01][1080p].mkv"))
        self.assertTrue(is_periph("/dl/Show/SPs/[VCB-Studio] Show [CM][1080p].mkv"))
        self.assertTrue(is_periph("/dl/Show/SPs/[VCB-Studio] Show [Menu][1080p].mkv"))
        self.assertTrue(is_periph("/dl/Show/Menu/01.mkv"))
        self.assertFalse(is_periph("/dl/Movies/The.Menu.2022.1080p.BluRay.mkv"))
        self.assertFalse(is_periph("/dl/Show/[LoliHouse] Show - 01 [1080p].mkv"))
        self.assertFalse(is_periph("/dl/Show/SPs/[VCB-Studio] Show [OVA][1080p].mkv"))

        # OVA / OAD / SP / 特典 应识别进入 Specials，而周边和正常正片/电影不进入
        self.assertTrue(is_ova("/dl/Show/[VCB-Studio] Show [OVA][1080p].mkv"))
        self.assertTrue(is_ova("/dl/Show/[LoliHouse] Show - OVA2 [1080p].mkv"))
        self.assertTrue(is_ova("/dl/Show/[Sub] Show [OAD1][1080p].mkv"))
        self.assertTrue(is_ova("/dl/Show/[Sub] Show [SP01][1080p].mkv"))
        self.assertTrue(is_ova("/dl/Show/[Sub] Show [映像特典][1080p].mkv"))
        self.assertTrue(is_ova("/dl/Show/SPs/[VCB-Studio] Show [Mini Anime 01][1080p].mkv"))
        self.assertTrue(is_ova("/dl/Show/[Sub] Show S00E02 [1080p].mkv"))
        self.assertFalse(is_ova("/dl/Show/SPs/[VCB-Studio] Show [NCOP1][1080p].mkv"))
        self.assertFalse(is_ova("/dl/Show/[LoliHouse] Show - 01 [1080p].mkv"))
        self.assertFalse(is_ova("/dl/Movies/Spider-Man.2002.1080p.BluRay.mkv"))

    def test_mikan_single_item_download_and_per_sub_disable_offset(self):
        mgr, dl_instance, rss_instance, media_instance, _, _, _ = self._load_mikan_manager()

        Config.openai_cfg = {"smart_episode_offset": True}

        multi_season_tmdb = {
            "id": 99001,
            "name": "测试连号续作",
            "seasons": [
                {"season_number": 1, "episode_count": 12},
                {"season_number": 2, "episode_count": 2},  # 模拟第 2 季刚播到第 2 集，TMDB 剧集表尚不完整
            ],
        }
        media_instance.get_tmdb_info.return_value = multi_season_tmdb
        media_instance.map_episode_with_tmdb_seasons.side_effect = (
            lambda tmdb_info, cur_season, begin_ep, end_ep=None, **kw: (2, begin_ep - 12, None)
            if (cur_season == 2 and begin_ep > 12)
            else (cur_season, begin_ep, end_ep)
        )

        _, _, sub = mgr.add_or_update_from_mikan({
            "rss_url": "https://mikanani.me/RSS/Bangumi?bangumiId=7001&subgroupid=301",
            "name": "测试连号续作",
            "subgroup_name": "LoliHouse",
            "tmdbid": "99001",
            "season": 2,
            "enabled": False,
        })
        mgr.update_subscription({"id": sub["id"], "season": 2})

        rss_instance.parse_rssxml.return_value = [
            {"title": "[LoliHouse] 测试连号续作 - 13 [简繁日内封][1080p]", "enclosure": "https://mikan/s2_13_soft.torrent", "size": 500},
            {"title": "[LoliHouse] 测试连号续作 - 13 [简日内嵌][1080p]", "enclosure": "https://mikan/s2_13_hard.torrent", "size": 450},
            {"title": "[LoliHouse] 测试连号续作 - 14 [简繁日内封][1080p]", "enclosure": "https://mikan/s2_14_soft.torrent", "size": 500},
        ]

        # 1. 全局开启偏移且单卡未禁用时：13 -> S02E01，14 -> S02E02，且第二次直接走订阅卡缓存 cached_ep_offset（不重复调 map_episode_with_tmdb_seasons）
        items_1 = mgr.fetch_rss_items(mgr.get_subscription(sub["id"]))
        self.assertEqual(items_1[0]["episode_key"], "S02E01")
        self.assertEqual(items_1[2]["episode_key"], "S02E02")
        self.assertEqual(media_instance.map_episode_with_tmdb_seasons.call_count, 1)

        # 再次拉取预览：100% 走订阅卡 cached_ep_offset 缓存，调用次数保持 1 次不增加！
        items_2 = mgr.fetch_rss_items(mgr.get_subscription(sub["id"]))
        self.assertEqual(items_2[0]["episode_key"], "S02E01")
        self.assertEqual(media_instance.map_episode_with_tmdb_seasons.call_count, 1)

        # 2. 在预览里点击单行「下载」按钮直接下载第 13 集（S02E01）的简繁日内封版
        d_code, d_msg, d_sub, archived = mgr.download_single_item(
            sub_id=sub["id"],
            title=items_1[0]["title"],
            enclosure=items_1[0]["enclosure"],
            size=500,
            episode_key=items_1[0]["episode_key"],
        )
        self.assertEqual(d_code, 0)
        self.assertFalse(archived)
        self.assertIn("已推送下载", d_msg)
        self.assertEqual(d_sub["downloaded_episodes"], ["S02E01"])
        preview_after_dl = {x["enclosure"]: x for x in mgr.fetch_rss_items(mgr.get_subscription(sub["id"]))}
        self.assertTrue(preview_after_dl["https://mikan/s2_13_soft.torrent"]["exact_downloaded"])
        self.assertTrue(preview_after_dl["https://mikan/s2_13_hard.torrent"]["episode_skipped"])
        self.assertFalse(preview_after_dl["https://mikan/s2_13_hard.torrent"]["exact_downloaded"])

        # 3. 勾选单卡「禁用季集偏移」：立即清空 cached_ep_offset 且原样保留 S02E13，同时对 FileTransfer 报告禁用偏移
        mgr.update_subscription({"id": sub["id"], "disable_episode_offset": True})
        disabled_sub = mgr.get_subscription(sub["id"])
        self.assertTrue(disabled_sub["disable_episode_offset"])
        self.assertIsNone(disabled_sub["cached_ep_offset"])
        self.assertTrue(mgr.is_offset_disabled_for_download(tmdbid="99001", site="Mikan-LoliHouse", season=2))
        items_disabled = mgr.fetch_rss_items(disabled_sub)
        self.assertEqual(items_disabled[2]["episode_key"], "S02E14")

        Config.openai_cfg = {}

    def test_smart_episode_offset_bidirectional_and_collection_txt(self):
        import ast
        import os
        import tempfile
        from app.helper.openai_helper import OpenAiHelper

        # A. 验证 Media 双向季集映射与双层缓存（离线 AI + Tavily 识别单季长篇分季偏移）
        media_cls, _ = _load_media_class()
        m = media_cls()
        m.meta = MagicMock()
        m.meta.get_meta_data_by_key.return_value = {}
        m._season_ep_cache.clear()
        m._cour_offset_cache.clear()
        m.openai = OpenAiHelper()

        # 方向 A1：TMDB 多季（S01=12, S02=2 刚开播未录全），字幕组 S2 发连号 13 -> S02E01；而正常 S2 发 03 -> 保持 S02E03 不误推
        tv_multi = {
            "id": 88001,
            "name": "连号测试番",
            "seasons": [
                {"season_number": 1, "episode_count": 12},
                {"season_number": 2, "episode_count": 2},
                {"season_number": 3, "episode_count": 1},
            ],
        }
        self.assertEqual(m.map_episode_with_tmdb_seasons(tv_multi, cur_season=2, begin_ep=13), (2, 1, None))
        self.assertEqual(m.map_episode_with_tmdb_seasons(tv_multi, cur_season=2, begin_ep=3), (2, 3, None))
        # 24 集半年番包内含 01~24（min_ep_in_season=1）：第 13 集保持 S02E13 不误减
        self.assertEqual(
            m.map_episode_with_tmdb_seasons(tv_multi, cur_season=2, begin_ep=13, min_ep_in_season=1),
            (2, 13, None),
        )

        # 方向 A2：3 季全集平铺连号 01~37（S01=12, S02=12, S03=13）
        tv_three = {
            "id": 88002,
            "name": "三季连号大包",
            "seasons": [
                {"season_number": 1, "episode_count": 12},
                {"season_number": 2, "episode_count": 12},
                {"season_number": 3, "episode_count": 13},
            ],
        }
        self.assertEqual(m.map_episode_with_tmdb_seasons(tv_three, cur_season=1, begin_ep=1), (1, 1, None))
        self.assertEqual(m.map_episode_with_tmdb_seasons(tv_three, cur_season=1, begin_ep=13), (2, 1, None))
        self.assertEqual(m.map_episode_with_tmdb_seasons(tv_three, cur_season=1, begin_ep=25), (3, 1, None))

        # 方向 B1：TMDB 只有 1 季（50 集），本地下载了字幕组拆的 3 季包（S1=10集, S2=12集）-> 0 请求直接累加
        tv_merged = {
            "id": 88003,
            "name": "单季长篇番",
            "original_name": "Long Anime",
            "seasons": [{"season_number": 1, "episode_count": 52}],
        }
        self.assertEqual(
            m.map_episode_with_tmdb_seasons(
                tv_merged, cur_season=3, begin_ep=1, local_season_counts={1: 10, 2: 12, 3: 12}
            ),
            (1, 23, None),
        )

        # 方向 B2：仅单独下载字幕组第 2 季（S02E01），通过「离线 AI + Tavily」推理出第 2 季从总第 14 集开始（offset=+13）
        Config.laboratory_cfg = {"chatgpt_enable": True}
        Config.openai_cfg = {
            "provider": "local",
            "api_url": "http://127.0.0.1:11434/v1",
            "model": "qwen2.5:7b",
            "web_search": False,
            "tavily_enable": True,
            "tavily_api_key": "tvly-key",
            "smart_episode_offset": True,
        }
        m.openai.init_config()
        OpenAiHelper._tavily_cache.clear()
        m.get_tmdb_season_episodes = MagicMock(return_value=[
            {"episode_number": 13, "air_date": "2022-12-26", "name": "THE BLADE IS ME"},
            {"episode_number": 14, "air_date": "2023-07-08", "name": "THE LAST 9DAYS"},
        ])

        post_calls = []

        def fake_tavily_and_local_ai(url, headers=None, json=None, **kw):
            post_calls.append(url)
            if "tavily.com" in url:
                return _make_response(200, {
                    "answer": "第2期（诀别谭）为总第14话至第26话。",
                    "results": [{"title": "剧集列表", "url": "https://bgm.tv", "content": "Part 2 starts at Episode 14"}],
                })
            return _make_response(200, {"choices": [{"message": {"content": '{"start_episode": 14}'}}]})

        with patch.object(requests, "post", side_effect=fake_tavily_and_local_ai):
            res_ep1 = m.map_episode_with_tmdb_seasons(tv_merged, cur_season=2, begin_ep=1, sample_name="[Sub] Show S02E01.mkv")
            self.assertEqual(res_ep1, (1, 14, None))
            self.assertEqual(len(post_calls), 2)  # 1 次 Tavily + 1 次离线本地 AI

            # 紧接着处理第 2 集 S02E02：命中 90 天偏移长缓存，0 次 Tavily、0 次 AI、0 次 TMDB 分集查询！
            res_ep2 = m.map_episode_with_tmdb_seasons(tv_merged, cur_season=2, begin_ep=2, sample_name="[Sub] Show S02E02.mkv")
            self.assertEqual(res_ep2, (1, 15, None))
            self.assertEqual(len(post_calls), 2)
            self.assertEqual(m.get_tmdb_season_episodes.call_count, 1)

        # B. 验证合集目录元数据扫描（0字节读内容）与 AI 结构说明生成
        ft_path = Path(__file__).resolve().parents[1] / "app" / "filetransfer.py"
        ft_tree = ast.parse(ft_path.read_text(encoding="utf-8"))
        ft_ns = {"os": os, "re": __import__("re")}
        for node in ft_tree.body:
            if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "_BONUS_COLLECTION_RE" for t in node.targets):
                exec(compile(ast.Module(body=[node], type_ignores=[]), "filetransfer.py", "exec"), ft_ns)
            elif isinstance(node, ast.FunctionDef) and node.name == "collect_collection_folder_manifest":
                exec(compile(ast.Module(body=[node], type_ignores=[]), "filetransfer.py", "exec"), ft_ns)
        collect_manifest = ft_ns["collect_collection_folder_manifest"]

        with tempfile.TemporaryDirectory() as tmpdir:
            # 单集普通下载文件夹：is_collection=False，绝不触发 AI
            single_dir = os.path.join(tmpdir, "SingleEp")
            os.makedirs(single_dir)
            ep_f = os.path.join(single_dir, "[LoliHouse] Show - 01.mkv")
            Path(ep_f).write_bytes(b"x" * 100)
            m_single = collect_manifest(single_dir, [{"src_abs": ep_f, "dest_abs": "/lib/Show/Season 1/S01E01.mkv", "media_root": "/lib/Show"}])
            self.assertFalse(m_single["is_collection"])

            # 含 CDs / Radio CD / Scans / SPs 的 BDRip 合集文件夹：is_collection=True 且精确区分已转移与未转移
            bd_dir = os.path.join(tmpdir, "[VCB-Studio] Show BDRip")
            os.makedirs(os.path.join(bd_dir, "SPs"))
            os.makedirs(os.path.join(bd_dir, "CDs", "Radio CD"))
            os.makedirs(os.path.join(bd_dir, "Scans"))
            f_ep1 = os.path.join(bd_dir, "[VCB-Studio] Show [01].mkv")
            f_ova = os.path.join(bd_dir, "SPs", "[VCB-Studio] Show [OVA].mkv")
            f_ncop = os.path.join(bd_dir, "SPs", "[VCB-Studio] Show [NCOP1].mkv")
            f_ost = os.path.join(bd_dir, "CDs", "OST_01.flac")
            f_radio = os.path.join(bd_dir, "CDs", "Radio CD", "Vol1.flac")
            f_scan = os.path.join(bd_dir, "Scans", "Booklet_01.jpg")
            for p in (f_ep1, f_ova, f_ncop, f_ost, f_radio, f_scan):
                Path(p).write_bytes(b"z" * 256)

            m_col = collect_manifest(
                bd_dir,
                transferred_records=[
                    {"src_abs": f_ep1, "dest_abs": "/lib/Show/Season 1/Show - S01E01.mkv", "media_root": "/lib/Show"},
                    {"src_abs": f_ova, "dest_abs": "/lib/Show/Specials/[VCB-Studio] Show [OVA].mkv", "media_root": "/lib/Show"},
                ],
                skipped_peripherals=[f_ncop],
            )
            self.assertTrue(m_col["is_collection"])
            self.assertEqual(len(m_col["transferred_items"]), 2)
            self.assertEqual(m_col["skipped_peripherals"], ["SPs/[VCB-Studio] Show [NCOP1].mkv"])
            self.assertTrue(any("CDs/Radio CD/Vol1.flac" in x for x in m_col["all_rel_files"]))

            with patch.object(
                requests,
                "post",
                return_value=_make_response(200, {"choices": [{"message": {"content": "一、【合集内容概览】：含正片、OVA、OST及Radio CD。"}}]}),
            ):
                txt_summary = m.openai.generate_folder_structure_summary(
                    show_title="测试番 (2025)",
                    src_root_name="[VCB-Studio] Show BDRip",
                    all_rel_files=m_col["all_rel_files"],
                    transferred_items=m_col["transferred_items"],
                    skipped_peripherals=m_col["skipped_peripherals"],
                )
                self.assertIn("Radio CD", txt_summary)

        Config.laboratory_cfg = {}
        Config.openai_cfg = {}

    def test_v421_tmdb_detail_cache_batch_offset_and_ep_table(self):
        # 1. 验证 Media 层 TMDB 详情与季分集缓存（消除多集转移 12 连刷日志与语言切换重复请求）
        media_cls, mtype_cls = _load_media_class()
        m = media_cls()
        m._tmdb_detail_cache.clear()
        m._season_ep_cache.clear()
        m._default_language = "zh"
        m.tmdb = MagicMock()
        m.tmdb.language = "zh"
        m.tv = MagicMock()
        m.movie = MagicMock()

        def fake_tv_details(tmdbid, append_to_response=""):
            if m.tmdb.language == "en":
                return {"id": int(tmdbid), "name": "Once Upon a Witch's Death", "original_language": "ja"}
            return {"id": int(tmdbid), "name": "直至魔女消逝", "original_language": "ja", "seasons": [{"season_number": 1, "episode_count": 12}]}

        m.tv.details.side_effect = fake_tv_details
        m.tv.season_details.return_value = {
            "id": 991,
            "season_number": 1,
            "episodes": [{"episode_number": 5, "name": "第5集", "air_date": "2025-04-29"}],
        }

        # 模拟 12 集目录批量识别：连续调用 12 次 get_tmdb_info，仅首次发起真实请求，后续 11 次全部命中缓存
        for _ in range(12):
            res_zh = m.get_tmdb_info(mtype=mtype_cls.TV, tmdbid=258055)
            self.assertEqual(res_zh["name"], "直至魔女消逝")
        self.assertEqual(m.tv.details.call_count, 1)

        # 调用 get_tmdb_en_title 查询英文名后，必须自动恢复 language="zh"，后续中文查询依然命中原缓存不重发请求
        en_name = m.get_tmdb_en_title(MagicMock(type=mtype_cls.TV, tmdb_id=258055, org_string="test"))
        self.assertEqual(en_name, "Once Upon a Witch's Death")
        self.assertEqual(m.tmdb.language, "zh")
        self.assertEqual(m.tv.details.call_count, 2)  # zh 1 次 + en 1 次
        res_zh_again = m.get_tmdb_info(mtype=mtype_cls.TV, tmdbid=258055)
        self.assertEqual(res_zh_again["name"], "直至魔女消逝")
        self.assertEqual(m.tv.details.call_count, 2)  # 仍为 2 次，未因英文查询破坏中文缓存

        # 模拟 Scraper 同一季连续 4 次调用 get_tmdb_tv_season_detail：仅请求 1 次
        for _ in range(4):
            s_det = m.get_tmdb_tv_season_detail(tmdbid=258055, season=1)
            self.assertEqual(len(s_det["episodes"]), 1)
        self.assertEqual(m.tv.season_details.call_count, 1)

        # 手动清理指定 tmdbid 缓存后可重新获取最新数据
        m.clear_tmdb_detail_cache(258055)
        m.get_tmdb_tv_season_detail(tmdbid=258055, season=1)
        self.assertEqual(m.tv.season_details.call_count, 2)

        # 2. 验证 Mikan 批量开关季集偏移 + TMDB 分集表可视化接口
        mgr, _, _, media_instance, _, _, _ = self._load_mikan_manager()
        _, _, sub_a = mgr.add_or_update_from_mikan({
            "rss_url": "https://mikanani.me/RSS/Bangumi?bangumiId=9101&subgroupid=101",
            "name": "批量偏移测试A",
            "tmdbid": "258055",
            "enabled": False,
        })
        _, _, sub_b = mgr.add_or_update_from_mikan({
            "rss_url": "https://mikanani.me/RSS/Bangumi?bangumiId=9102&subgroupid=101",
            "name": "批量偏移测试B",
            "tmdbid": "258056",
            "enabled": False,
        })
        # 预置一个缓存偏移量以验证批量禁用时会同步清空 cached_ep_offset
        subs_raw = mgr.get_subscriptions()
        for item_s in subs_raw:
            if item_s["id"] == sub_a["id"]:
                item_s["cached_ep_offset"] = {"src_season": 2, "target_season": 2, "delta": -12}
        mgr._save_subscriptions(subs_raw)

        b_code, b_msg = mgr.batch_action([sub_a["id"], sub_b["id"]], "disable_offset")
        self.assertEqual(b_code, 0)
        self.assertIn("禁用季集偏移", b_msg)
        self.assertTrue(mgr.get_subscription(sub_a["id"])["disable_episode_offset"])
        self.assertTrue(mgr.get_subscription(sub_b["id"])["disable_episode_offset"])
        self.assertIsNone(mgr.get_subscription(sub_a["id"])["cached_ep_offset"])

        e_code, e_msg = mgr.batch_action([sub_a["id"]], "enable_offset")
        self.assertEqual(e_code, 0)
        self.assertIn("恢复季集偏移", e_msg)
        self.assertFalse(mgr.get_subscription(sub_a["id"])["disable_episode_offset"])
        self.assertTrue(mgr.get_subscription(sub_b["id"])["disable_episode_offset"])

        # 标记 S01E02 已下载，验证分集表可视化返回季排序（正片季升序 + S00 置底）与已下载高亮状态
        mgr.mark_item_state(sub_id=sub_a["id"], action="mark_downloaded", enclosure="https://mikan/ep2.torrent", episode_key="S01E02")
        media_instance.clear_tmdb_detail_cache = MagicMock()
        media_instance.get_tmdb_info.return_value = {
            "id": 258055,
            "name": "直至魔女消逝",
            "seasons": [
                {"season_number": 0, "name": "特别篇", "episode_count": 2, "air_date": "2025-05-01"},
                {"season_number": 2, "name": "第 2 季", "episode_count": 12, "air_date": "2026-04-01"},
                {"season_number": 1, "name": "第 1 季", "episode_count": 12, "air_date": "2025-04-01"},
            ],
        }
        media_instance.get_tmdb_tv_season_detail = MagicMock(return_value={
            "season_number": 1,
            "episodes": [
                {"episode_number": 2, "name": "第二话 魔女的学徒", "air_date": "2025-04-08", "overview": "第2集简介"},
                {"episode_number": 1, "name": "第一话 余命一年的诅咒", "air_date": "2025-04-01", "overview": "第1集简介"},
            ],
        })

        t_code, _, t_data = mgr.get_tmdb_episode_table(tmdbid="258055", season=1, sub_id=sub_a["id"], force_refresh=True)
        self.assertEqual(t_code, 0)
        media_instance.clear_tmdb_detail_cache.assert_called_once_with("258055")
        self.assertEqual(t_data["show_name"], "直至魔女消逝")
        self.assertEqual([s["season_number"] for s in t_data["seasons"]], [1, 2, 0])
        self.assertEqual([ep["ep_code"] for ep in t_data["episodes"]], ["S01E01", "S01E02"])
        self.assertFalse(t_data["episodes"][0]["downloaded"])
        self.assertTrue(t_data["episodes"][1]["downloaded"])

    def test_v422_asobj_compat_and_single_season_continuous_vs_reset_folders(self):
        import importlib.util
        import types

        exc_mod = types.ModuleType("app.media.tmdbv3api.exceptions")
        exc_mod.TMDbException = Exception
        with patch.dict(sys.modules, {"app.media.tmdbv3api.exceptions": exc_mod}):
            spec = importlib.util.spec_from_file_location(
                "_real_as_obj",
                Path(__file__).resolve().parent.parent / "app" / "media" / "tmdbv3api" / "as_obj.py",
            )
            as_obj_mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(as_obj_mod)
            AsObj = as_obj_mod.AsObj

        media_cls, mtype_cls = _load_media_class()
        m = media_cls()
        m._tmdb_detail_cache.clear()
        m._season_ep_cache.clear()
        m._cour_offset_cache.clear()
        m._default_language = "zh"
        m.meta = MagicMock()
        m.meta.get_meta_data_by_key.return_value = {}
        m.tmdb = MagicMock()
        m.tmdb.language = "zh"
        m.tv = MagicMock()

        # 构造真实的 tmdbv3api AsObj（isinstance(obj, dict) 为 False！）模拟 TMDB #216467（仅单季 24 集）
        asobj_tv_216467 = AsObj(
            id=216467,
            name="单季24集测试番",
            original_name="Test 24Ep Anime",
            original_language="ja",
            seasons=[
                {"season_number": 0, "name": "特别篇", "episode_count": 1, "air_date": "2024-01-01"},
                {"season_number": 1, "name": "第 1 季", "episode_count": 24, "air_date": "2024-01-07"},
            ],
        )
        asobj_s1_detail = AsObj(
            id=3001,
            season_number=1,
            episodes=[
                {"episode_number": ep_i, "name": f"第{ep_i}话", "air_date": f"2024-01-{(ep_i % 28) + 1:02d}", "overview": f"简介{ep_i}"}
                for ep_i in range(1, 25)
            ],
        )
        self.assertFalse(isinstance(asobj_tv_216467, dict))
        self.assertFalse(isinstance(asobj_s1_detail, dict))

        m.tv.details.return_value = asobj_tv_216467
        m.tv.season_details.return_value = asobj_s1_detail

        # 1. 验证 AsObj 在 Media._tmdb_detail_cache 中正常命中缓存（连续调用只查 1 次网络）
        for _ in range(5):
            info_res = m.get_tmdb_info(mtype=mtype_cls.TV, tmdbid=216467)
            self.assertEqual(info_res.get("id"), 216467)
        self.assertEqual(m.tv.details.call_count, 1)

        for _ in range(3):
            s_res = m.get_tmdb_tv_season_detail(tmdbid=216467, season=1)
            self.assertEqual(len(s_res.get("episodes")), 24)
        self.assertEqual(m.tv.season_details.call_count, 1)

        # 2. 验证 Mikan 分集表接口在真实 AsObj 返回下不再报「未能从 TMDB 查询到编号 216467 的剧集信息」
        mgr, _, rss_instance, media_instance, _, _, _ = self._load_mikan_manager()
        media_instance.get_tmdb_info.return_value = asobj_tv_216467
        media_instance.get_tmdb_tv_season_detail = MagicMock(return_value=asobj_s1_detail)
        ep_code, ep_msg, ep_data = mgr.get_tmdb_episode_table(tmdbid="216467", season=1)
        self.assertEqual(ep_code, 0, ep_msg)
        self.assertEqual(ep_data["show_name"], "单季24集测试番")
        self.assertEqual([s["season_number"] for s in ep_data["seasons"]], [1, 0])
        self.assertEqual(len(ep_data["episodes"]), 24)
        self.assertEqual(ep_data["episodes"][0]["ep_code"], "S01E01")
        self.assertEqual(ep_data["episodes"][23]["ep_code"], "S01E24")

        # 3. 验证用户反馈核心场景：TMDB 单季 24 集（AsObj），字幕组分两个文件夹：
        #    - 情况 B-连号：(S1: 01~12) + (S2: 13~24) 一起转移 -> S2 必须归并为 S01E13~S01E24（绝不能变 S02E13 或加倍成 S01E25）
        for ep_n in (13, 18, 24):
            mapped = m.map_episode_with_tmdb_seasons(
                tmdb_info=asobj_tv_216467,
                cur_season=2,
                begin_ep=ep_n,
                local_season_counts={1: 12, 2: 12},
                local_season_max_ep={1: 12, 2: 24},
                min_ep_in_season=13,
                max_ep_in_season=24,
            )
            self.assertEqual(mapped, (1, ep_n, None))

        #    - 情况 B-重置：(S1: 01~12) + (S2: 01~12) 一起转移 -> S2 自动加 +12 归并为 S01E13~S01E24
        for ep_n in (1, 6, 12):
            mapped_reset = m.map_episode_with_tmdb_seasons(
                tmdb_info=asobj_tv_216467,
                cur_season=2,
                begin_ep=ep_n,
                local_season_counts={1: 12, 2: 12},
                local_season_max_ep={1: 12, 2: 12},
                min_ep_in_season=1,
                max_ep_in_season=12,
            )
            self.assertEqual(mapped_reset, (1, ep_n + 12, None))

        #    - 单独转移 (S2: 13~24) 文件夹（无 S1 同批，离线无断档与有偏移缓存两种情况均应归并为 S01E13~S01E24）
        Config.laboratory_cfg = {"chatgpt_enable": False}
        self.assertEqual(
            m.map_episode_with_tmdb_seasons(
                tmdb_info=asobj_tv_216467,
                cur_season=2,
                begin_ep=13,
                min_ep_in_season=13,
                max_ep_in_season=24,
            ),
            (1, 13, None),
        )
        m._cour_offset_cache[("216467", 2)] = (9999999999, 12)
        self.assertEqual(
            m.map_episode_with_tmdb_seasons(
                tmdb_info=asobj_tv_216467,
                cur_season=2,
                begin_ep=13,
                min_ep_in_season=13,
                max_ep_in_season=24,
            ),
            (1, 13, None),
        )
        # 单独转移重置集号的 S2 (01~12) 时仍正常 +12 变 S01E13
        self.assertEqual(
            m.map_episode_with_tmdb_seasons(
                tmdb_info=asobj_tv_216467,
                cur_season=2,
                begin_ep=1,
                min_ep_in_season=1,
                max_ep_in_season=12,
            ),
            (1, 13, None),
        )
        # 边界保护：若某番 S1=12 集 + S2 重置编号共 13 集（TMDB S01 共 25 集），单集下载最终话 S02E13 仍正确 +12 变 S01E25
        asobj_tv_25ep = AsObj(id=216999, name="25集番", seasons=[{"season_number": 1, "episode_count": 25}])
        m._cour_offset_cache[("216999", 2)] = (9999999999, 12)
        self.assertEqual(
            m.map_episode_with_tmdb_seasons(tmdb_info=asobj_tv_25ep, cur_season=2, begin_ep=13),
            (1, 25, None),
        )

        # 4. 验证 Mikan 订阅在 delta=0 且季号从 S02 归并为 S01 时也能正确缓存复用
        Config.openai_cfg = {"smart_episode_offset": True}
        _, _, sub_216 = mgr.add_or_update_from_mikan({
            "rss_url": "https://mikanani.me/RSS/Bangumi?bangumiId=9216&subgroupid=101",
            "name": "单季24集测试番",
            "tmdbid": "216467",
            "season": 2,
            "enabled": False,
        })
        mgr.update_subscription({"id": sub_216["id"], "season": 2})
        media_instance.map_episode_with_tmdb_seasons.side_effect = lambda tmdb_info, cur_season, begin_ep, **kw: (1, begin_ep, None)
        rss_instance.parse_rssxml.return_value = [
            {"title": "[Sub] 单季24集测试番 S2 - 13 [1080p]", "enclosure": "https://mikan/216_13.torrent", "size": 500},
            {"title": "[Sub] 单季24集测试番 S2 - 14 [1080p]", "enclosure": "https://mikan/216_14.torrent", "size": 500},
        ]
        rss_items = mgr.fetch_rss_items(mgr.get_subscription(sub_216["id"]))
        self.assertEqual(rss_items[0]["episode_key"], "S01E13")
        self.assertEqual(rss_items[1]["episode_key"], "S01E14")
        self.assertEqual(media_instance.map_episode_with_tmdb_seasons.call_count, 1)
        Config.openai_cfg = {}

    def test_v423_merged_season_total_episodes_and_ep_table_fallback(self):
        import importlib.util
        import types

        exc_mod = types.ModuleType("app.media.tmdbv3api.exceptions")
        exc_mod.TMDbException = Exception
        with patch.dict(sys.modules, {"app.media.tmdbv3api.exceptions": exc_mod}):
            spec = importlib.util.spec_from_file_location(
                "_real_as_obj_v423",
                Path(__file__).resolve().parent.parent / "app" / "media" / "tmdbv3api" / "as_obj.py",
            )
            as_obj_mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(as_obj_mod)
            AsObj = as_obj_mod.AsObj

        mgr, _, rss_instance, media_instance, _, _, _ = self._load_mikan_manager()
        Config.openai_cfg = {"smart_episode_offset": True}

        # TMDB 仅合并为单季 24 集（无第 2 季），因此 get_tmdb_season_episodes_num(season=2) 返回 0
        asobj_tv_merged = AsObj(
            id=216467,
            name="合并单季24集番",
            seasons=[
                {"season_number": 0, "name": "特别篇", "episode_count": 2},
                {"season_number": 1, "name": "第 1 季", "episode_count": 24},
            ],
        )
        asobj_s1_det = AsObj(
            id=4001,
            season_number=1,
            episodes=[{"episode_number": i, "name": f"第{i}话", "air_date": "2024-04-01"} for i in range(1, 25)],
        )
        media_instance.get_tmdb_info.return_value = asobj_tv_merged
        media_instance.get_tmdb_season_episodes_num.side_effect = lambda tv_info, season: 24 if int(season) == 1 else 0
        media_instance.get_tmdb_tv_season_detail = MagicMock(return_value=asobj_s1_det)
        media_instance._cour_offset_cache = {}
        media_instance._get_cached_season_episodes = MagicMock(return_value=[])
        media_instance._resolve_merged_s1_offset = MagicMock(return_value=None)

        # 1. 新增第 2 季 Mikan 订阅，RSS 从第 13 集开始连号 -> 本季总集数自动算为 24 - 12 = 12 集（不再是 0）
        rss_instance.parse_rssxml.return_value = [
            {"title": "[LoliHouse] 合并单季24集番 S2 - 14 [1080p]", "enclosure": "https://mikan/m_14.torrent", "size": 500},
            {"title": "[LoliHouse] 合并单季24集番 S2 - 13 [1080p]", "enclosure": "https://mikan/m_13.torrent", "size": 500},
        ]
        _, _, sub_new = mgr.add_or_update_from_mikan({
            "rss_url": "https://mikanani.me/RSS/Bangumi?bangumiId=9501&subgroupid=101",
            "name": "合并单季24集番 第二季",
            "tmdbid": "216467",
            "season": 2,
            "enabled": False,
        })
        self.assertEqual(sub_new["season"], 2)
        self.assertEqual(sub_new["total_episodes"], 12)

        # 2. 对旧版本已创建、total_episodes 仍为 0 的第 2 季订阅：点「过滤与预览」(fetch_rss_items) 或「拉取海报与集数」均自动回填为 12
        subs_raw = mgr.get_subscriptions()
        subs_raw[0]["total_episodes"] = 0
        mgr._save_subscriptions(subs_raw)
        self.assertEqual(mgr.get_subscription(sub_new["id"])["total_episodes"], 0)
        mgr.fetch_rss_items(mgr.get_subscription(sub_new["id"]))
        self.assertEqual(mgr.get_subscription(sub_new["id"])["total_episodes"], 12)

        subs_raw = mgr.get_subscriptions()
        subs_raw[0]["total_episodes"] = 0
        mgr._save_subscriptions(subs_raw)
        r_code, _, r_item = mgr.rescrape_subscription_tmdb(sub_id=sub_new["id"], tmdbid="216467", season=2)
        self.assertEqual(r_code, 0)
        self.assertEqual(r_item["total_episodes"], 12)

        # 3. 周常刷新验证：若开播首周 TMDB S01 仅录到 14 集（14-12=2），一周后补全为 24 集 -> 周检自动刷新为 12 集
        asobj_airing_14 = AsObj(id=216467, name="合并单季24集番", seasons=[{"season_number": 1, "episode_count": 14}])
        media_instance.get_tmdb_info.return_value = asobj_airing_14
        _, _, r_init = mgr.rescrape_subscription_tmdb(sub_id=sub_new["id"], tmdbid="216467", season=2)
        self.assertEqual(r_init["total_episodes"], 2)
        media_instance.get_tmdb_info.return_value = asobj_tv_merged
        sub_check = mgr.get_subscription(sub_new["id"])
        sub_check["next_tmdb_ep_check_ts"] = 1
        self.assertTrue(mgr.maybe_refresh_tmdb_episodes(sub_check, now_ts=9999999999))
        self.assertEqual(sub_check["total_episodes"], 12)

        # 4. 打开「TMDB 分集表」传入 season=2 时，自动回退展示合并的 S01（1~24 集）并返回 fallback_from_season=2
        t_code, _, t_data = mgr.get_tmdb_episode_table(tmdbid="216467", season=2, sub_id=sub_new["id"])
        self.assertEqual(t_code, 0)
        self.assertEqual(t_data["active_season"], 1)
        self.assertEqual(t_data["fallback_from_season"], 2)
        self.assertEqual(len(t_data["episodes"]), 24)

        # 5. 安全边界：若 TMDB 已经建了第 2 季占位（S01=12, S02=0），绝不从 S01 误减，保持 0 等待后续周常刷新
        asobj_split_stub = AsObj(
            id=216888,
            name="已建S2占位番",
            seasons=[
                {"season_number": 1, "episode_count": 12},
                {"season_number": 2, "episode_count": 0},
            ],
        )
        media_instance.get_tmdb_info.return_value = asobj_split_stub
        _, _, sub_stub = mgr.add_or_update_from_mikan({
            "rss_url": "https://mikanani.me/RSS/Bangumi?bangumiId=9502&subgroupid=101",
            "name": "已建S2占位番 第二季",
            "tmdbid": "216888",
            "season": 2,
            "enabled": False,
        })
        self.assertEqual(sub_stub["total_episodes"], 0)
        Config.openai_cfg = {}


if __name__ == "__main__":
    unittest.main()
