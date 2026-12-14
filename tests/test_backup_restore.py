import os
import sqlite3
import sys
import tempfile
import types
import unittest
import zipfile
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

    if "cn2an" not in sys.modules:
        m = types.ModuleType("cn2an")
        m.cn2an = lambda x, mode="smart": int(x)
        sys.modules["cn2an"] = m

    if "flask_login" not in sys.modules:
        m = types.ModuleType("flask_login")
        m.logout_user = MagicMock()
        m.current_user = MagicMock()
        sys.modules["flask_login"] = m

    if "werkzeug.security" not in sys.modules:
        w = types.ModuleType("werkzeug")
        ws = types.ModuleType("werkzeug.security")
        ws.generate_password_hash = lambda p: p
        sys.modules["werkzeug"] = w
        sys.modules["werkzeug.security"] = ws

    stub_specs = {
        "config": {
            "Config": MagicMock,
            "RMT_MEDIAEXT": [".mp4", ".mkv"],
            "RMT_SUBEXT": [".srt", ".ass"],
            "RMT_AUDIO_TRACK_EXT": [".mka"],
            "PT_TAG": "NAStool",
            "DEFAULT_TMDB_IMAGE": "",
        },
        "app.apis": {"MTeamApi": MagicMock},
        "version": {"APP_VERSION": "v4.2"},
        "app.brushtask": {"BrushTask": MagicMock},
        "app.conf": {"SystemConfig": MagicMock, "ModuleConf": MagicMock},
        "app.downloader": {"Downloader": MagicMock},
        "app.filetransfer": {"FileTransfer": MagicMock},
        "app.filter": {"Filter": MagicMock},
        "app.helper": {
            "DbHelper": MagicMock,
            "ProgressHelper": MagicMock,
            "ThreadHelper": MagicMock,
            "MetaHelper": MagicMock,
            "DisplayHelper": MagicMock,
            "WordsHelper": MagicMock,
            "RssHelper": MagicMock,
            "PluginHelper": MagicMock,
            "ChromeHelper": MagicMock,
            "SubmoduleHelper": MagicMock,
        },
        "app.indexer": {"Indexer": MagicMock},
        "app.media": {
            "Category": MagicMock,
            "Media": MagicMock,
            "Bangumi": MagicMock,
            "DouBan": MagicMock,
            "Scraper": MagicMock,
        },
        "app.media.meta": {"MetaInfo": MagicMock, "MetaBase": MagicMock},
        "app.mediaserver": {"MediaServer": MagicMock},
        "app.message": {"Message": MagicMock, "MessageCenter": MagicMock},
        "app.plugins": {"PluginManager": MagicMock, "EventManager": MagicMock},
        "app.rss": {"Rss": MagicMock},
        "app.rsschecker": {"RssChecker": MagicMock},
        "app.mikan": {"MikanManager": MagicMock},
        "app.scheduler": {"Scheduler": MagicMock},
        "app.searcher": {"Searcher": MagicMock},
        "app.sites": {
            "Sites": MagicMock,
            "SiteUserInfo": MagicMock,
            "SiteCookie": MagicMock,
            "SiteConf": MagicMock,
        },
        "app.subscribe": {"Subscribe": MagicMock},
        "app.sync": {"Sync": MagicMock},
        "app.torrentremover": {"TorrentRemover": MagicMock},
        "app.utils": {
            "SystemUtils": MagicMock,
            "StringUtils": MagicMock,
            "EpisodeFormat": MagicMock,
            "ExceptionUtils": MagicMock(),
            "PathUtils": MagicMock,
            "RequestUtils": MagicMock,
            "Torrent": MagicMock,
            "NumberUtils": MagicMock,
        },
        "app.utils.commons": {"singleton": lambda cls: cls},
        "app.utils.types": {
            "MediaType": MagicMock(),
            "MovieTypes": MagicMock(),
            "TvTypes": MagicMock(),
            "RssType": MagicMock(),
            "SearchType": MagicMock(),
            "SyncType": MagicMock(),
            "RmtMode": MagicMock(),
            "DownloaderType": MagicMock(),
            "SystemConfigKey": MagicMock(),
            "EventType": MagicMock(),
            "MediaServerType": MagicMock(),
            "IndexType": MagicMock(),
            "MessageType": MagicMock(),
            "BrushDeleteType": MagicMock(),
            "OsType": MagicMock(),
        },
        "web.backend.authentik": {
            "clear_discovery_cache": MagicMock(),
            "test_connection": MagicMock(),
            "clear_binding": MagicMock(),
        },
        "web.backend.pro_user": {"ProUser": MagicMock},
        "web.backend.search_torrents": {
            "search_medias_for_web": MagicMock,
            "search_media_by_message": MagicMock,
        },
        "web.backend.user": {"User": MagicMock},
        "web.backend.web_utils": {"WebUtils": MagicMock},
    }
    for mod_name, attrs in stub_specs.items():
        if mod_name not in sys.modules:
            m = types.ModuleType(mod_name)
            for k, v in attrs.items():
                setattr(m, k, v)
            sys.modules[mod_name] = m


_ensure_stubs()

from web import action as action_mod  # noqa: E402
from web.action import WebAction  # noqa: E402


class _FakeConfig:
    def __init__(self, cfg_dir: Path, tmp_dir: Path, category_path: Path = None):
        self._cfg_dir = cfg_dir
        self._tmp_dir = tmp_dir
        self.category_path = str(category_path) if category_path else ""

    def get_config_path(self):
        return str(self._cfg_dir)

    def get_temp_path(self):
        return str(self._tmp_dir)


def _create_sample_db(db_path: Path):
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("CREATE TABLE SYSTEM_CONFIG (KEY TEXT, VALUE TEXT)")
        conn.execute("INSERT INTO SYSTEM_CONFIG VALUES ('MikanSubscriptions', '[{\"id\":\"1\"}]')")
        conn.execute("CREATE TABLE DOWNLOAD_HISTORY (ID INTEGER, TITLE TEXT)")
        conn.execute("INSERT INTO DOWNLOAD_HISTORY VALUES (1, 'Anime Ep 1')")
        conn.execute("CREATE TABLE TRANSFER_HISTORY (ID INTEGER, TITLE TEXT)")
        conn.execute("INSERT INTO TRANSFER_HISTORY VALUES (1, 'Anime Ep 1')")
        conn.commit()
    finally:
        conn.close()


def _list_tables(db_path: Path):
    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        return {r[0] for r in rows}
    finally:
        conn.close()


class TestBackupAndRestore(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cfg_dir = self.root / "config"
        self.tmp_dir = self.cfg_dir / "temp"
        self.cfg_dir.mkdir(parents=True)
        self.tmp_dir.mkdir(parents=True)

        (self.cfg_dir / "config.yaml").write_text("app:\n  login_user: feimao999\n", encoding="utf-8")
        (self.cfg_dir / "my-category.yaml").write_text("tv:\n  anime: {}\n", encoding="utf-8")
        # Intentionally omit default-category.yaml to verify missing default file does not fail
        _create_sample_db(self.cfg_dir / "user.db")

    def tearDown(self):
        self._tmp.cleanup()

    def _patch_config(self, cat_path=None):
        fake = _FakeConfig(self.cfg_dir, self.tmp_dir, cat_path or (self.cfg_dir / "my-category.yaml"))
        return patch.object(action_mod, "Config", return_value=fake)

    def test_lightweight_backup_handles_missing_default_category_and_drops_history(self):
        with self._patch_config():
            # Keep an open connection to user.db to verify SQLite hot backup works while DB is active
            live_conn = sqlite3.connect(str(self.cfg_dir / "user.db"))
            try:
                zip_path = WebAction.backup(full_backup=False)
            finally:
                live_conn.close()

        self.assertIsNotNone(zip_path)
        self.assertTrue(os.path.exists(zip_path))

        with zipfile.ZipFile(zip_path, "r") as zf:
            names = set(zf.namelist())
            self.assertIn("config.yaml", names)
            self.assertIn("my-category.yaml", names)
            self.assertIn("user.db", names)

            extracted_db = self.root / "extracted_light.db"
            extracted_db.write_bytes(zf.read("user.db"))
            tables = _list_tables(extracted_db)
            self.assertIn("SYSTEM_CONFIG", tables)
            self.assertNotIn("DOWNLOAD_HISTORY", tables)
            self.assertNotIn("TRANSFER_HISTORY", tables)

    def test_full_backup_preserves_history_and_avoids_same_second_collision(self):
        with self._patch_config():
            zip1 = WebAction.backup(full_backup=True)
            zip2 = WebAction.backup(full_backup=True)

        self.assertIsNotNone(zip1)
        self.assertIsNotNone(zip2)
        self.assertNotEqual(zip1, zip2)

        with zipfile.ZipFile(zip1, "r") as zf:
            extracted_db = self.root / "extracted_full.db"
            extracted_db.write_bytes(zf.read("user.db"))
            tables = _list_tables(extracted_db)
            self.assertIn("SYSTEM_CONFIG", tables)
            self.assertIn("DOWNLOAD_HISTORY", tables)
            self.assertIn("TRANSFER_HISTORY", tables)

    def test_restore_rejects_invalid_and_zip_slip_archives(self):
        with self._patch_config():
            # 1. Non-zip file
            bad_file = self.tmp_dir / "not_a_zip.zip"
            bad_file.write_text("hello", encoding="utf-8")
            ret = WebAction._WebAction__restory_backup({"file_name": "not_a_zip.zip"})
            self.assertEqual(ret["code"], 1)
            self.assertIn("不是有效的 ZIP", ret["msg"])

            # 2. Valid zip but missing nastool config/db
            unrelated = self.tmp_dir / "random.zip"
            with zipfile.ZipFile(unrelated, "w") as zf:
                zf.writestr("readme.txt", "unrelated")
            ret = WebAction._WebAction__restory_backup({"file_name": "random.zip"})
            self.assertEqual(ret["code"], 1)
            self.assertIn("缺少 config.yaml 或 user.db", ret["msg"])

            # 3. Zip Slip traversal attempt
            slip = self.tmp_dir / "slip.zip"
            with zipfile.ZipFile(slip, "w") as zf:
                zf.writestr("config.yaml", "ok: true")
                zf.writestr("../escape.txt", "bad")
            ret = WebAction._WebAction__restory_backup({"file_name": "slip.zip"})
            self.assertEqual(ret["code"], 1)
            self.assertIn("非法路径", ret["msg"])
            self.assertFalse((self.root / "escape.txt").exists())

    def test_restore_creates_pre_restore_snapshot_and_restores_files(self):
        with self._patch_config():
            # Create a backup of the original state
            orig_zip = WebAction.backup(full_backup=True)
            self.assertIsNotNone(orig_zip)

            # Mutate current config
            (self.cfg_dir / "config.yaml").write_text("app:\n  login_user: mutated\n", encoding="utf-8")

            # Upload original zip into temp dir
            upload_zip = self.tmp_dir / "upload_bk.zip"
            upload_zip.write_bytes(Path(orig_zip).read_bytes())

            ret = WebAction._WebAction__restory_backup({"file_name": "upload_bk.zip"})

        self.assertEqual(ret["code"], 0)
        self.assertIn("已自动留存恢复前备份", ret["msg"])
        # Original config restored
        self.assertIn("feimao999", (self.cfg_dir / "config.yaml").read_text(encoding="utf-8"))
        # Temp uploaded zip cleaned up
        self.assertFalse(upload_zip.exists())
        # Pre-restore snapshot exists in backup_file/
        zips = list((self.cfg_dir / "backup_file").glob("bk_*.zip"))
        self.assertGreaterEqual(len(zips), 2)


if __name__ == "__main__":
    unittest.main()
