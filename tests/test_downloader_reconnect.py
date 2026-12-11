import sys
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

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

    if "apscheduler.schedulers.background" not in sys.modules:
        aps = types.ModuleType("apscheduler")
        scheds = types.ModuleType("apscheduler.schedulers")
        bg = types.ModuleType("apscheduler.schedulers.background")
        bg.BackgroundScheduler = MagicMock
        sys.modules["apscheduler"] = aps
        sys.modules["apscheduler.schedulers"] = scheds
        sys.modules["apscheduler.schedulers.background"] = bg

    if "qbittorrentapi" not in sys.modules:
        qb_mod = types.ModuleType("qbittorrentapi")

        class LoginFailed(Exception):
            pass

        qb_mod.LoginFailed = LoginFailed
        qb_mod.Client = MagicMock
        sys.modules["qbittorrentapi"] = qb_mod

    if "transmission_rpc" not in sys.modules:
        tr_mod = types.ModuleType("transmission_rpc")
        tr_mod.Client = MagicMock
        sys.modules["transmission_rpc"] = tr_mod

    if "config" not in sys.modules:
        cfg_mod = types.ModuleType("config")
        cfg_mod.Config = MagicMock
        cfg_mod.PT_TAG = "NAStool"
        cfg_mod.RMT_MEDIAEXT = [".mp4", ".mkv"]
        cfg_mod.PT_TRANSFER_INTERVAL = 300
        sys.modules["config"] = cfg_mod

    for mod_name, attrs in [
        ("app.conf", {"ModuleConf": MagicMock(), "SystemConfig": MagicMock}),
        ("app.filetransfer", {"FileTransfer": MagicMock}),
        ("app.helper", {"DbHelper": MagicMock, "ThreadHelper": MagicMock, "SubmoduleHelper": MagicMock()}),
        ("app.media", {"Media": MagicMock}),
        ("app.media.meta", {"MetaInfo": MagicMock}),
        ("app.mediaserver", {"MediaServer": MagicMock}),
        ("app.message", {"Message": MagicMock}),
        ("app.plugins", {"EventManager": MagicMock}),
        ("app.sites", {"Sites": MagicMock, "SiteSubtitle": MagicMock}),
        ("app.apis", {"MTeamApi": MagicMock}),
    ]:
        if mod_name not in sys.modules:
            m = types.ModuleType(mod_name)
            for k, v in attrs.items():
                setattr(m, k, v)
            sys.modules[mod_name] = m

    if "app.utils" not in sys.modules:
        utils_mod = types.ModuleType("app.utils")
        utils_mod.__path__ = [str(ROOT_DIR / "app" / "utils")]
        utils_mod.Torrent = MagicMock
        utils_mod.StringUtils = MagicMock
        utils_mod.SystemUtils = MagicMock
        utils_mod.ExceptionUtils = MagicMock()
        utils_mod.NumberUtils = MagicMock
        utils_mod.PathUtils = MagicMock
        sys.modules["app.utils"] = utils_mod


_ensure_stubs()

from app.utils.types import DownloaderType  # noqa: E402
from app.downloader.client.qbittorrent import Qbittorrent  # noqa: E402
from app.downloader.client.transmission import Transmission  # noqa: E402
from app.downloader import downloader as downloader_mod  # noqa: E402


class FakeClock:
    def __init__(self, start=1000.0):
        self.now = float(start)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class FakeClient:
    client_id = "qbittorrent"
    client_type = DownloaderType.QB
    client_name = DownloaderType.QB.value

    def __init__(self, connected=True):
        self._connected = connected

    @classmethod
    def match(cls, ctype):
        return ctype in [cls.client_id, cls.client_type, cls.client_name]

    def get_type(self):
        return self.client_type

    def is_connected(self):
        return self._connected

    def get_status(self):
        return self._connected


class TestDownloaderReconnect(unittest.TestCase):
    def _make_downloader(self):
        downloader_mod.SubmoduleHelper.import_submodules = lambda *a, **k: []
        cls = type(downloader_mod.Downloader())
        dl = object.__new__(cls)
        dl.clients = {}
        dl._client_retry_after = {}
        dl._downloader_schema = [FakeClient]
        dl._downloader_confs = {
            "1": {
                "id": 1,
                "name": "Qbittorrent",
                "type": "qbittorrent",
                "enabled": 1,
                "config": {"host": "qbittorrent", "port": 10095},
                "download_dir": [],
            }
        }
        dl._download_settings = {
            "-1": {
                "id": -1,
                "name": "预设",
                "downloader": "1",
                "category": "",
                "tags": "",
                "is_paused": 0,
                "upload_limit": 0,
                "download_limit": 0,
                "ratio_limit": 0,
                "seeding_time_limit": 0,
            }
        }
        dl.message = MagicMock()
        dl.eventmanager = MagicMock()
        dl.sites = MagicMock()
        dl.sites.get_site_by_url.return_value = {}
        dl.sites.get_site_download_tags.return_value = None
        return dl

    def test_failed_client_not_cached_and_respects_15min_cooldown_then_recovers(self):
        dl = self._make_downloader()
        clock = FakeClock(1000.0)
        build_calls = []
        online = {"state": False}

        def fake_build(ctype, conf=None):
            build_calls.append((ctype, conf))
            return FakeClient(connected=online["state"])

        dl._Downloader__build_class = fake_build

        with patch.object(downloader_mod.time, "monotonic", side_effect=clock):
            # 1. First attempt while qBittorrent is offline -> fails, not cached
            self.assertIsNone(dl._Downloader__get_client("1"))
            self.assertEqual(len(build_calls), 1)
            self.assertNotIn("1", dl.clients)

            # 2. 10 concurrent/repeated calls within 15 minutes -> skipped by cooldown
            for _ in range(10):
                clock.advance(60)  # 10 minutes total (< 15 min)
                self.assertIsNone(dl._Downloader__get_client("1"))
            self.assertEqual(len(build_calls), 1)

            # 3. After 15 minutes total, qBittorrent is back online -> reconnects & caches
            online["state"] = True
            clock.advance(301)  # now 15m01s elapsed
            client = dl._Downloader__get_client("1")
            self.assertIsNotNone(client)
            self.assertTrue(client.is_connected())
            self.assertEqual(len(build_calls), 2)
            self.assertIn("1", dl.clients)

            # 4. Subsequent calls reuse cached client without rebuilding
            self.assertIs(dl._Downloader__get_client("1"), client)
            self.assertEqual(len(build_calls), 2)

    def test_manual_get_status_success_clears_cooldown(self):
        dl = self._make_downloader()
        clock = FakeClock(2000.0)
        online = {"state": False}
        build_calls = []

        def fake_build(ctype, conf=None):
            build_calls.append(ctype)
            return FakeClient(connected=online["state"])

        dl._Downloader__build_class = fake_build

        with patch.object(downloader_mod.time, "monotonic", side_effect=clock):
            self.assertIsNone(dl._Downloader__get_client("1"))
            self.assertIn("1", dl._client_retry_after)

            # User turns on qBittorrent and clicks "Test" in Web UI
            online["state"] = True
            self.assertTrue(dl.get_status(dtype="qbittorrent", config={"host": "qbittorrent", "port": 10095}))
            self.assertEqual(dl._client_retry_after, {})

            # Immediately reconnects without waiting 15 minutes
            client = dl._Downloader__get_client("1")
            self.assertIsNotNone(client)

    def test_get_downloader_type_safe_when_offline(self):
        dl = self._make_downloader()
        dl._Downloader__build_class = lambda ctype, conf=None: FakeClient(connected=False)
        self.assertEqual(dl.get_downloader_type("1"), DownloaderType.QB)

    def test_download_reports_offline_message_not_duplicate_task(self):
        dl = self._make_downloader()
        dl._Downloader__build_class = lambda ctype, conf=None: FakeClient(connected=False)
        media = MagicMock()
        media.enclosure = "https://example.com/test.torrent"
        media.page_url = None
        media.site = "Mikan"
        media.title = "测试番剧"
        media.get_title_string.return_value = "测试番剧"
        media.get_season_episode_string.return_value = "S01 E01"

        fake_torrent = MagicMock()
        fake_torrent.get_torrent_info.return_value = (None, b"torrent-bytes", None, [], "")
        with patch.object(downloader_mod, "Torrent", return_value=fake_torrent):
            did, dl_id, err = dl.download(media_info=media, downloader_id="1", download_setting="-1")

        self.assertEqual(did, "1")
        self.assertIsNone(dl_id)
        self.assertIn("无法连接到下载器 Qbittorrent", err)
        self.assertNotIn("是否已存在", err)

    def test_qbittorrent_is_connected_and_login_failed_returns_none(self):
        import qbittorrentapi

        mock_client = MagicMock()
        mock_client.auth_log_in.side_effect = qbittorrentapi.LoginFailed("bad credentials")
        with patch.object(qbittorrentapi, "Client", return_value=mock_client):
            qb = Qbittorrent({"host": "qbittorrent", "port": 10095, "username": "u", "password": "p", "name": "QB"})
            self.assertFalse(qb.is_connected())
            self.assertIsNone(qb.qbc)

        mock_client_ok = MagicMock()
        mock_client_ok.app_version.return_value = "v4.6.0"
        with patch.object(qbittorrentapi, "Client", return_value=mock_client_ok):
            qb_ok = Qbittorrent({"host": "qbittorrent", "port": 10095, "username": "u", "password": "p", "name": "QB"})
            self.assertTrue(qb_ok.is_connected())

    def test_transmission_init_safe_when_offline(self):
        import transmission_rpc

        with patch.object(transmission_rpc, "Client", side_effect=ConnectionError("refused")):
            tr = Transmission({"host": "tr", "port": 9091, "username": "u", "password": "p", "name": "TR"})
            self.assertFalse(tr.is_connected())
            self.assertIsNone(tr.trc)


if __name__ == "__main__":
    unittest.main()
