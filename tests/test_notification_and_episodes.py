import sys
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock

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

    if "regex" not in sys.modules:
        import re as _re
        sys.modules["regex"] = _re

    if "cn2an" not in sys.modules:
        cn2an_mod = types.ModuleType("cn2an")
        cn2an_mod.cn2an = lambda x, mode="smart": int(x)
        sys.modules["cn2an"] = cn2an_mod

    if "config" not in sys.modules:
        cfg_mod = types.ModuleType("config")

        class _StubConfig:
            def get_domain(self):
                return ""

            def get_config(self, node=None):
                return {}

            def get_tmdbimage_url(self, path, prefix="w500"):
                return path or ""

        cfg_mod.Config = _StubConfig
        cfg_mod.RMT_MEDIAEXT = [".mp4", ".mkv"]
        cfg_mod.ANIME_GENREIDS = [16]
        cfg_mod.DEFAULT_TMDB_IMAGE = ""
        sys.modules["config"] = cfg_mod

    if "app.helper" not in sys.modules:
        helper_mod = types.ModuleType("app.helper")
        helper_mod.DbHelper = MagicMock
        helper_mod.DictHelper = MagicMock
        helper_mod.SubmoduleHelper = MagicMock()
        helper_mod.SubmoduleHelper.import_submodules = lambda *a, **k: []
        sys.modules["app.helper"] = helper_mod

    if "app.message.message_center" not in sys.modules:
        mc_mod = types.ModuleType("app.message.message_center")

        class _StubMC:
            def insert_system_message(self, title="", content=""):
                pass

        mc_mod.MessageCenter = _StubMC
        sys.modules["app.message.message_center"] = mc_mod

    if "web.backend.web_utils" not in sys.modules:
        web_mod = types.ModuleType("web")
        backend_mod = types.ModuleType("web.backend")
        wu_mod = types.ModuleType("web.backend.web_utils")

        class _StubWebUtils:
            @staticmethod
            def get_location(ip):
                return ""

        wu_mod.WebUtils = _StubWebUtils
        sys.modules.setdefault("web", web_mod)
        sys.modules.setdefault("web.backend", backend_mod)
        sys.modules["web.backend.web_utils"] = wu_mod

    if "app.utils" not in sys.modules:
        utils_mod = types.ModuleType("app.utils")
        utils_mod.__path__ = [str(ROOT_DIR / "app" / "utils")]

        class _StringUtils:
            @staticmethod
            def is_string_and_not_empty(s):
                return isinstance(s, str) and bool(s.strip())

            @staticmethod
            def str_filesize(size):
                if not size:
                    return "0B"
                val = float(size)
                for unit in ("B", "K", "M", "G", "T"):
                    if val < 1024.0 or unit == "T":
                        return f"{val:.2f}{unit}" if unit != "B" else f"{int(val)}B"
                    val /= 1024.0
                return f"{val:.2f}T"

            @staticmethod
            def split_text(text, max_length):
                return [text]

        class _ExceptionUtils:
            @staticmethod
            def exception_traceback(err):
                pass

        utils_mod.StringUtils = _StringUtils
        utils_mod.ExceptionUtils = _ExceptionUtils
        sys.modules["app.utils"] = utils_mod

    if "app.utils.commons" not in sys.modules:
        commons_mod = types.ModuleType("app.utils.commons")
        commons_mod.singleton = lambda cls: cls
        sys.modules["app.utils.commons"] = commons_mod

    for pkg_name, rel_parts in (
        ("app.media", ("app", "media")),
        ("app.media.meta", ("app", "media", "meta")),
        ("app.message", ("app", "message")),
    ):
        if pkg_name not in sys.modules:
            pkg = types.ModuleType(pkg_name)
            pkg.__path__ = [str(ROOT_DIR.joinpath(*rel_parts))]
            sys.modules[pkg_name] = pkg

    if "app.media.fanart" not in sys.modules:
        fanart_mod = types.ModuleType("app.media.fanart")
        fanart_mod.Fanart = MagicMock
        sys.modules["app.media.fanart"] = fanart_mod

    if "app.media.category" not in sys.modules:
        cat_mod = types.ModuleType("app.media.category")
        cat_mod.Category = MagicMock
        sys.modules["app.media.category"] = cat_mod


_ensure_stubs()

from app.conf.moduleconf import ModuleConf  # noqa: E402
from app.media.meta._base import MetaBase  # noqa: E402
from app.message.message import Message  # noqa: E402
from app.utils.types import DownloaderType, MediaType, SearchType  # noqa: E402


class _DummyMessage(Message):
    def __init__(self):
        self.dbhelper = MagicMock()
        self.messagecenter = MagicMock()
        self._domain = ""
        self.sent = []
        self._active_clients = [
            {
                "name": "ntfy",
                "switchs": ["download_start", "transfer_finished"],
                "max_length": None,
                "client": self._make_client(),
            }
        ]

    def _make_client(self):
        client = MagicMock()

        def _send(title="", text="", image="", url="", user_id=""):
            self.sent.append({"title": title, "text": text})
            return True, ""

        client.send_msg.side_effect = _send
        return client


class TestNotificationAndEpisodes(unittest.TestCase):
    def test_meta_set_episode_and_season_sync_totals(self):
        meta = MetaBase(title="[LoliHouse] Tantei wa Mou, Shindeiru. S2 - 10.mkv")
        self.assertEqual(meta.total_episodes, 0)
        meta.set_season(2)
        meta.set_episode(10)
        self.assertEqual(meta.begin_season, 2)
        self.assertEqual(meta.total_seasons, 1)
        self.assertEqual(meta.begin_episode, 10)
        self.assertIsNone(meta.end_episode)
        self.assertEqual(meta.total_episodes, 1)
        self.assertEqual(meta.get_episode_string(), "E10")

        meta.set_episode([9, 10])
        self.assertEqual(meta.begin_episode, 9)
        self.assertEqual(meta.end_episode, 10)
        self.assertEqual(meta.total_episodes, 2)

        meta.set_episode([10, 10])
        self.assertEqual(meta.begin_episode, 10)
        self.assertIsNone(meta.end_episode)
        self.assertEqual(meta.total_episodes, 1)

        meta.set_season([1, 2])
        self.assertEqual(meta.begin_season, 1)
        self.assertEqual(meta.end_season, 2)
        self.assertEqual(meta.total_seasons, 2)

    def test_send_transfer_tv_message_never_shows_zero_episodes(self):
        msg = _DummyMessage()

        # 场景1：AI识别通过 set_episode 赋值的单集
        m1 = MetaBase(title="[LoliHouse] Tantei wa Mou, Shindeiru. S2 - 10.mkv")
        m1.type = MediaType.ANIME
        m1.title = "侦探已死"
        m1.year = "2021"
        m1.vote_average = 5.8
        m1.resource_type = "WEB-DL Rip"
        m1.resource_pix = "1080p"
        m1.resource_team = "LoliHouse"
        m1.size = 338155000
        m1.set_season(2)
        m1.set_episode(10)

        msg.send_transfer_tv_message({"k1": m1}, DownloaderType.QB)
        self.assertEqual(len(msg.sent), 1)
        self.assertEqual(msg.sent[0]["title"], "侦探已死 (2021) S02 E10 已入库")
        self.assertIn("大小：", msg.sent[0]["text"])
        self.assertNotIn("总大小：", msg.sent[0]["text"])
        self.assertIn("质量：WEB-DL Rip 1080p", msg.sent[0]["text"])

        # 场景2：即使外部直接赋值导致 total_episodes=0，但有 begin_episode=10，兜底也应显示 S02 E10
        msg.sent.clear()
        m1.total_episodes = 0
        msg.send_transfer_tv_message({"k1": m1}, DownloaderType.QB)
        self.assertEqual(msg.sent[0]["title"], "侦探已死 (2021) S02 E10 已入库")
        self.assertNotIn("共0集", msg.sent[0]["title"])

        # 场景3：彻底无集号（如 OVA/SP）也不应出现「共0集」
        msg.sent.clear()
        m_ova = MetaBase(title="OVA.mkv")
        m_ova.type = MediaType.ANIME
        m_ova.title = "侦探已死"
        m_ova.year = "2021"
        m_ova.size = 104857600
        m_ova.set_season(0)
        m_ova.begin_episode = None
        m_ova.total_episodes = 0
        msg.send_transfer_tv_message({"k_ova": m_ova}, DownloaderType.QB)
        self.assertEqual(msg.sent[0]["title"], "侦探已死 (2021) S00 已入库")
        self.assertNotIn("共0集", msg.sent[0]["title"])

        # 场景4：多集汇总显示「共2集」与「总大小」
        msg.sent.clear()
        m_multi = MetaBase(title="Conan.mkv")
        m_multi.type = MediaType.ANIME
        m_multi.title = "名侦探柯南"
        m_multi.year = "1996"
        m_multi.size = 2512555000
        m_multi.set_season(1)
        m_multi.set_episode([130, 131])
        msg.send_transfer_tv_message({"k_multi": m_multi}, DownloaderType.QB)
        self.assertEqual(msg.sent[0]["title"], "名侦探柯南 (1996) S01 共2集 已入库")
        self.assertIn("总大小：", msg.sent[0]["text"])

        # 场景5：精简通知同样不会出现「共0集」
        msg.sent.clear()
        m1.total_episodes = 0
        msg.send_simplify_transfer_tv_message({"k1": m1}, DownloaderType.QB)
        self.assertEqual(msg.sent[0]["title"], "侦探已死 (2021) S02 E10 已入库")
        self.assertNotIn("共0集", msg.sent[0]["title"])

    def test_send_download_message_has_no_pt_promo_or_hr(self):
        msg = _DummyMessage()
        item = MetaBase(title="[LoliHouse] 侦探已经，死了。 第二季 - 10.mkv")
        item.type = MediaType.ANIME
        item.title = "侦探已死"
        item.year = "2021"
        item.vote_average = 5.8
        item.site = "Mikan-LoliHouse"
        item.resource_type = "WEB-DL Rip"
        item.resource_pix = "1080p"
        item.size = 354586000
        item.hit_and_run = True
        item.set_season(2)
        item.set_episode(10)

        msg.send_download_message(
            in_from=SearchType.USERRSS,
            can_item=item,
            download_setting_name="qbittorent",
            downloader_name="Qbittorrent",
        )
        self.assertEqual(len(msg.sent), 1)
        self.assertEqual(msg.sent[0]["title"], "侦探已死 (2021) S02 E10 开始下载")
        text = msg.sent[0]["text"]
        self.assertNotIn("促销", text)
        self.assertNotIn("Hit&Run", text)
        self.assertIn("质量：WEB-DL Rip 1080p", text)
        self.assertIn("任务：Mikan-LoliHouse", text)

    def test_pt_switches_removed_and_template_guarded(self):
        switches = ModuleConf.MESSAGE_CONF["switch"]
        for removed_key in ("site_signin", "site_message", "brushtask_added", "brushtask_remove", "ptrefresh_date_message"):
            self.assertNotIn(removed_key, switches)
        for active_key in ("download_start", "download_fail", "transfer_finished", "transfer_fail", "rss_added", "rss_finished", "auto_remove_torrents", "mediaserver_message", "custom_message"):
            self.assertIn(active_key, switches)

        tpl = (ROOT_DIR / "web" / "templates" / "setting" / "notification.html").read_text(encoding="utf-8")
        self.assertIn("{% if swid in Switchs %}", tpl)


if __name__ == "__main__":
    unittest.main()
