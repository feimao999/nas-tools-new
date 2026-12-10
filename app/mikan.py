import hashlib
import os
import re
import tempfile
import time
import uuid
from threading import Lock, Thread
from urllib.parse import parse_qs, urljoin, urlparse

from apscheduler.executors.pool import ThreadPoolExecutor
from apscheduler.schedulers.background import BackgroundScheduler
from lxml import etree

try:
    import log
except ImportError:
    log = None

from app.conf import SystemConfig
from app.downloader import Downloader
from app.helper import RssHelper
from app.media import Media
from app.media.meta import MetaInfo
from app.utils import ExceptionUtils, RequestUtils, StringUtils
from app.utils.commons import singleton
from app.utils.types import MediaType, SearchType, SystemConfigKey
from config import Config

_mikan_lock = Lock()
_poster_locks_guard = Lock()
_poster_locks = {}
WEEK_SECONDS = 7 * 86400
MAX_TMDB_EP_CHECKS = 3  # 共检查 3 次：订阅时第 1 次 + 接下来 2 个星期各 1 次
MAX_DOWNLOAD_RETRIES = 3  # 同一条种子连续下载失败满 3 次后停止自动重试并标为「下载失败」


@singleton
class MikanManager:
    """
    独立的 Mikan（蜜柑计划）订阅管理与定时追更下载引擎
    拥有独立调度器、TMDB 横版刮削、总集数三段式检查与完结自动归档历史，完全不干扰「自定义订阅」或「电视剧订阅」
    """

    QUICK_INCLUDE_PRESETS = [
        {"key": "chs_jpn", "label": "简日双语", "pattern": r"简日|简中双语|JPSC|CHS[&_+\-\s]?JPN|JPN[&_+\-\s]?CHS"},
        {"key": "chs", "label": "简体/简中", "pattern": r"简体|简中|简日|\bCHS\b|\bGB\b|\bJPSC\b"},
        {"key": "chs_cht", "label": "简繁双语", "pattern": r"简繁|双语字幕|CHS[&_+\-\s]?CHT|CHT[&_+\-\s]?CHS"},
        {
            "key": "chs_cht_jpn",
            "label": "简日繁/简繁日",
            "pattern": r"简日繁|简繁日|繁简日|繁日简|日简繁|三语|CHS[&_+\-\s]*CHT[&_+\-\s]*JPN|JPSC[&_+\-\s]*JPTC",
        },
        {"key": "cht", "label": "繁体/繁日", "pattern": r"繁体|繁中|繁日|\bCHT\b|\bBIG5\b|\bJPTC\b"},
        {"key": "soft_sub", "label": "内封", "pattern": r"内封|软字幕"},
        {"key": "hard_sub", "label": "内嵌", "pattern": r"内嵌|硬字幕"},
        {"key": "1080p", "label": "1080P", "pattern": r"1080[pi]|1920[x×]1080|\bFHD\b"},
        {"key": "2160p", "label": "4K/2160P", "pattern": r"2160p|\b4K\b|3840[x×]2160|\bUHD\b"},
    ]

    _REVISION_RE = re.compile(
        r"(?:"
        r"[\[【]\s*\d{1,4}\s*v([2-9])(?:\s*(?:END|FIN))?\s*[\]】]"
        r"|\s-\s*\d{1,4}\s*v([2-9])(?=\s|[\[【(._]|$)"
        r"|\bS\d{1,2}E\d{1,4}v([2-9])\b"
        r"|\bEP?\d{1,4}v([2-9])\b"
        r"|第\s*\d{1,4}\s*(?:v([2-9])\s*[话話集]|[话話集]\s*v([2-9]))"
        r"|[\[【(]\s*v([2-9])\s*[\]】)]"
        r")",
        re.I,
    )

    _RECAP_RE = re.compile(
        r"(?:"
        r"[\[【]\s*\d{1,3}\.5(?:\s*(?:v\d+|END|FIN))?\s*[\]】]"
        r"|\s-\s*\d{1,3}\.5(?=\s|[\[【(._v]|$)"
        r"|\b(?:S\d{1,2}E|EP)\d{1,3}\.5\b"
        r"|第\s*\d{1,3}\.5\s*[话話集]"
        r"|总集篇|總集篇|総集編|回顾篇|回顧篇|\bRecap\b"
        r")",
        re.I,
    )

    DEFAULT_SETTINGS = {
        "default_enable_download": False,
        "global_interval_enable": True,
        "global_interval": 120,
        "auto_complete_delete": True,
        "download_setting": "",
        "save_path": "",
        "proxy": False,
        "recognization": "Y",
        "mikan_domain": "",
        "mikan_token": "",
    }

    _scheduler = None

    def __init__(self):
        self.systemconfig = SystemConfig()
        self.rsshelper = RssHelper()
        self.media = Media()
        self.downloader = Downloader()
        self.reload_scheduler()

    # -------------------- 配置与 API 密钥安全读写 --------------------

    def get_default_settings(self) -> dict:
        saved = self.systemconfig.get(SystemConfigKey.MikanDefaultSetting)
        merged = dict(self.DEFAULT_SETTINGS)
        if isinstance(saved, dict):
            merged.update(saved)
        merged["default_enable_download"] = self._to_bool(merged.get("default_enable_download", False))
        merged["global_interval_enable"] = self._to_bool(merged.get("global_interval_enable", True))
        merged["auto_complete_delete"] = self._to_bool(merged.get("auto_complete_delete", True))
        merged["proxy"] = self._to_bool(merged.get("proxy", False))
        merged["global_interval"] = self._safe_interval(merged.get("global_interval"), 120)
        merged["recognization"] = "N" if str(merged.get("recognization", "Y")).upper() == "N" else "Y"
        merged["download_setting"] = str(merged.get("download_setting") or "").strip()
        merged["save_path"] = str(merged.get("save_path") or "").strip()
        merged["mikan_domain"] = str(merged.get("mikan_domain") or "").strip().rstrip("/")
        merged["mikan_token"] = str(merged.get("mikan_token") or "").strip()
        return merged

    def get_or_init_api_key(self) -> str:
        """
        安全获取油猴脚本通信密钥：
        优先读取系统 security.api_key（兼容 YAML 纯数字 int 类型）；
        若系统未配置 api_key，则自动生成并持久化专属 mikan_token，确保油猴开箱即用不报 500/401。
        """
        sec_cfg = Config().get_config("security") or {}
        sys_key = str(sec_cfg.get("api_key") if sec_cfg.get("api_key") is not None else "").strip()
        if sys_key:
            return sys_key
        settings = self.get_default_settings()
        if not settings.get("mikan_token"):
            settings["mikan_token"] = uuid.uuid4().hex[:20]
            self.systemconfig.set(SystemConfigKey.MikanDefaultSetting, settings)
        return settings["mikan_token"]

    def verify_api_key(self, req_key: str) -> bool:
        candidate = str(req_key or "").strip()
        if not candidate:
            return False
        sec_cfg = Config().get_config("security") or {}
        sys_key = str(sec_cfg.get("api_key") if sec_cfg.get("api_key") is not None else "").strip()
        if sys_key and candidate == sys_key:
            return True
        mikan_tok = self.get_default_settings().get("mikan_token") or ""
        if mikan_tok and candidate == mikan_tok:
            return True
        return False

    def save_default_settings(self, data: dict) -> dict:
        current = self.get_default_settings()
        if isinstance(data, dict):
            if "default_enable_download" in data:
                current["default_enable_download"] = self._to_bool(data.get("default_enable_download"))
            if "global_interval_enable" in data:
                current["global_interval_enable"] = self._to_bool(data.get("global_interval_enable"))
            if "global_interval" in data:
                current["global_interval"] = self._safe_interval(data.get("global_interval"), 120)
            if "auto_complete_delete" in data:
                current["auto_complete_delete"] = self._to_bool(data.get("auto_complete_delete"))
            if "download_setting" in data:
                current["download_setting"] = str(data.get("download_setting") or "").strip()
            if "save_path" in data:
                current["save_path"] = str(data.get("save_path") or "").strip()
            if "proxy" in data:
                current["proxy"] = self._to_bool(data.get("proxy"))
            if "recognization" in data:
                current["recognization"] = "N" if str(data.get("recognization")).upper() == "N" else "Y"
            if "mikan_domain" in data:
                current["mikan_domain"] = str(data.get("mikan_domain") or "").strip().rstrip("/")
        self.systemconfig.set(SystemConfigKey.MikanDefaultSetting, current)
        self.reload_scheduler()
        return current

    # -------------------- 订阅与历史数据读写 --------------------

    def get_subscriptions(self) -> list:
        raw = self.systemconfig.get(SystemConfigKey.MikanSubscriptions)
        if not isinstance(raw, list):
            return []
        return [self._normalize_item(item) for item in raw if isinstance(item, dict)]

    def get_subscription(self, sub_id: str) -> dict:
        for item in self.get_subscriptions():
            if item.get("id") == sub_id:
                return item
        return {}

    def get_calendar_mediainfos(self) -> list:
        """
        返回所有未隐藏且已识别 TMDB 编号的 Mikan 订阅（含「仅订阅」与「订阅和下载」），供「订阅日历」与 iCal 展示当月播出排期
        """
        items = []
        for sub in self.get_subscriptions():
            if sub.get("hidden"):
                continue
            tmdbid = str(sub.get("tmdbid") or "").strip()
            if not tmdbid or not tmdbid.isdigit():
                continue
            items.append({
                "id": tmdbid,
                "rssid": "",
                "season": self._safe_positive_int(sub.get("season"), 1),
                "name": sub.get("name") or "",
            })
        return items

    def _save_subscriptions(self, items: list):
        self.systemconfig.set(SystemConfigKey.MikanSubscriptions, items)

    def get_history(self) -> list:
        raw = self.systemconfig.get(SystemConfigKey.MikanHistory)
        if not isinstance(raw, list):
            return []
        return [h for h in raw if isinstance(h, dict)]

    def _save_history(self, items: list):
        self.systemconfig.set(SystemConfigKey.MikanHistory, items)

    def delete_history(self, hist_id: str) -> tuple:
        hid = str(hist_id or "").strip()
        with _mikan_lock:
            hist = [h for h in self.get_history() if str(h.get("id")) != hid]
            self._save_history(hist)
        return 0, "已删除历史记录"

    def resubscribe_from_history(self, hist_id: str) -> tuple:
        hid = str(hist_id or "").strip()
        target = None
        for h in self.get_history():
            if str(h.get("id")) == hid:
                target = dict(h)
                break
        if not target:
            return 1, "未找到该历史记录"
        payload = {
            "rss_url": target.get("rss_url") or "",
            "bangumi_id": target.get("bangumi_id") or "",
            "subgroup_id": target.get("subgroup_id") or "",
            "name": target.get("name") or "",
            "subgroup_name": target.get("subgroup_name") or "",
            "tmdbid": target.get("tmdbid") or "",
            "season": target.get("season_num") or 1,
            "poster": target.get("poster") or "",
            "image": target.get("image") or "",
            "bangumi_url": target.get("bangumi_url") or "",
            "quick_includes": target.get("quick_includes") or [],
            "custom_include": target.get("custom_include") or "",
            "custom_exclude": target.get("custom_exclude") or "",
            "enabled": False,
        }
        code, msg, _ = self.add_or_update_from_mikan(payload)
        return code, msg

    @classmethod
    def _normalize_item(cls, item: dict) -> dict:
        rss_url = str(item.get("rss_url") or "").strip()
        bg_id, sg_id = cls.parse_mikan_ids(rss_url)
        bangumi_id = str(item.get("bangumi_id") or bg_id or "").strip()
        subgroup_id = str(item.get("subgroup_id") or sg_id or "").strip()
        sub_id = str(item.get("id") or "").strip()
        if not sub_id:
            sub_id = f"mikan_{bangumi_id}" if bangumi_id else f"mikan_{uuid.uuid4().hex[:10]}"
        bangumi_url = str(item.get("bangumi_url") or "").strip()
        if not bangumi_url and bangumi_id and rss_url:
            parsed = urlparse(rss_url)
            if parsed.scheme and parsed.netloc:
                bangumi_url = f"{parsed.scheme}://{parsed.netloc}/Home/Bangumi/{bangumi_id}"

        season_num = cls._safe_positive_int(item.get("season"), 1)
        season_str = f"S{season_num:02d}"
        poster = str(item.get("poster") or "").strip()
        if "s3.bmp.ovh" in poster:
            poster = ""
        image = str(item.get("image") or "").strip()
        if "s3.bmp.ovh" in image:
            image = ""
        image = image or poster
        card_img = image or poster
        if cls._is_valid_remote_image(card_img):
            img_hash = cls._image_url_hash(card_img)
            display_image = f"/mikan_img?id={sub_id}&h={img_hash[:16]}"
        else:
            display_image = card_img
        total_ep = cls._safe_nonneg_int(item.get("total_episodes"), 0)

        raw_ep_vers = item.get("episode_versions")
        ep_versions = {}
        if isinstance(raw_ep_vers, dict):
            for k, v in raw_ep_vers.items():
                ks = str(k or "").strip().upper()
                if ks:
                    ep_versions[ks] = max(1, cls._safe_positive_int(v, 1))

        dl_eps = []
        seen_eps = set()
        for ep in (item.get("downloaded_episodes") or []):
            es = str(ep or "").strip().upper()
            if es and es not in seen_eps:
                seen_eps.add(es)
                dl_eps.append(es)
                if es not in ep_versions:
                    ep_versions[es] = 1
        for k in ep_versions:
            if k not in seen_eps:
                seen_eps.add(k)
                dl_eps.append(k)
        dl_eps.sort()

        raw_failed = item.get("failed_enclosures")
        failed_enclosures = {}
        if isinstance(raw_failed, dict):
            for enc, cnt in raw_failed.items():
                enc_s = str(enc or "").strip()
                c_val = cls._safe_nonneg_int(cnt, 0)
                if enc_s and c_val > 0:
                    failed_enclosures[enc_s] = c_val

        return {
            "id": sub_id,
            "bangumi_id": bangumi_id,
            "subgroup_id": subgroup_id,
            "name": str(item.get("name") or "未命名番剧").strip(),
            "raw_name": str(item.get("raw_name") or item.get("name") or "").strip(),
            "subgroup_name": str(item.get("subgroup_name") or "").strip(),
            "rss_url": rss_url,
            "bangumi_url": bangumi_url,
            "tmdbid": str(item.get("tmdbid") if item.get("tmdbid") is not None else "").strip(),
            "year": str(item.get("year") if item.get("year") is not None else "").strip(),
            "season": season_num,
            "season_str": season_str,
            "image": image,
            "poster": poster,
            "display_image": display_image,
            "overview": str(item.get("overview") or "").strip(),
            "total_episodes": total_ep,
            "manual_total_episodes": cls._to_bool(item.get("manual_total_episodes", False)),
            "tmdb_ep_check_count": cls._safe_nonneg_int(item.get("tmdb_ep_check_count"), 0),
            "next_tmdb_ep_check_ts": cls._safe_nonneg_int(item.get("next_tmdb_ep_check_ts"), 0),
            "auto_delete_on_complete": cls._to_bool(item.get("auto_delete_on_complete", True)),
            "hidden": cls._to_bool(item.get("hidden", False)),
            "disable_episode_offset": cls._to_bool(item.get("disable_episode_offset", False)),
            "cached_ep_offset": item.get("cached_ep_offset") if isinstance(item.get("cached_ep_offset"), dict) else None,
            "enabled": cls._to_bool(item.get("enabled", False)),
            "interval": cls._safe_interval(item.get("interval"), 120),
            "quick_includes": list(item.get("quick_includes") or []),
            "custom_include": str(item.get("custom_include") or "").strip(),
            "custom_exclude": str(item.get("custom_exclude") or "").strip(),
            "download_setting": str(item.get("download_setting") or "").strip(),
            "save_path": str(item.get("save_path") or "").strip(),
            "proxy": item.get("proxy", None),
            "recognization": str(item.get("recognization") or "").strip().upper(),
            "downloaded_enclosures": list(item.get("downloaded_enclosures") or []),
            "downloaded_episodes": dl_eps,
            "episode_versions": ep_versions,
            "failed_enclosures": failed_enclosures,
            "downloaded_ep_count": len(dl_eps),
            "download_count": cls._safe_nonneg_int(item.get("download_count"), 0),
            "last_check": str(item.get("last_check") or ""),
            "created_at": str(item.get("created_at") or time.strftime("%Y-%m-%d %H:%M:%S")),
        }

    # -------------------- TMDB 横版刮削与三段式总集数检查 --------------------

    def _extract_rss_hints(self, rss_url: str, use_proxy: bool = False) -> dict:
        """
        从 Mikan RSS 提取频道番剧标题与最新一条真实种子名，辅助自动 TMDB 识别
        """
        hints = {"channel_title": "", "sample_torrent": "", "subgroup_name": "", "articles": None}
        if not rss_url:
            return hints
        defaults = self.get_default_settings()
        target_url = self._resolve_rss_url(rss_url, defaults)
        try:
            articles = self.rsshelper.parse_rssxml(target_url, proxy=use_proxy) or []
            hints["articles"] = articles
            if articles:
                first_title = str(articles[0].get("title") or "").strip()
                hints["sample_torrent"] = first_title
                m_grp = re.match(r"^[\[【]([^\]】]{1,35})[\]】]", first_title)
                if m_grp:
                    hints["subgroup_name"] = m_grp.group(1).strip()
        except Exception:
            pass

        if not hints["channel_title"]:
            try:
                proxies = Config().get_proxies() if use_proxy else None
                res = RequestUtils(proxies=proxies, timeout=10).get_res(target_url)
                if res and res.status_code == 200 and res.content:
                    root = etree.fromstring(res.content)
                    ch_titles = root.xpath("//channel/title/text()")
                    if ch_titles:
                        raw_ch = str(ch_titles[0]).strip()
                        raw_ch = re.sub(r"^Mikan\s*Project\s*-\s*", "", raw_ch, flags=re.I).strip()
                        hints["channel_title"] = raw_ch
            except Exception:
                pass
        return hints

    def _calc_merged_s1_season_episodes(
        self,
        tmdb_info,
        season_num: int,
        rss_url: str = "",
        rss_articles: list = None,
        sample_title: str = "",
        use_proxy: bool = False,
        disable_offset: bool = False,
        sub: dict = None,
    ) -> int:
        """
        当 TMDB 仅合并为单季（仅存在 Season 1，无第 2 季等），而 Mikan 订阅词条为第 2 季+ 时：
        结合智能季集偏移推导本季在 TMDB Season 1 中的起始集偏移（如 12），自动算出本季实际集数（如 24 - 12 = 12）。
        """
        if disable_offset or int(season_num or 0) < 2:
            return 0
        if not bool((Config().get_config("openai") or {}).get("smart_episode_offset")):
            return 0
        if not self._is_map_like(tmdb_info) or not tmdb_info.get("id"):
            return 0

        reg_seasons = [
            s for s in (tmdb_info.get("seasons") or [])
            if self._is_map_like(s) and int(s.get("season_number") or 0) > 0
        ]
        if len(reg_seasons) != 1 or int(reg_seasons[0].get("season_number") or 0) != 1:
            return 0

        s1_total = self._safe_nonneg_int(reg_seasons[0].get("episode_count"), 0)
        if s1_total <= 0:
            return 0

        tid = str(tmdb_info.get("id"))
        s_num = int(season_num)
        offset = None

        # 1) 优先复用订阅卡已持久化的正向偏移（如重置编号 S02E01 -> S01E13，delta=12）
        if isinstance(sub, dict):
            cached = sub.get("cached_ep_offset")
            if isinstance(cached, dict) and cached.get("src_season") == s_num and cached.get("target_season") == 1:
                c_delta = int(cached.get("delta") or 0)
                if 0 < c_delta < s1_total:
                    offset = c_delta

        # 2) 检查 Media 90 天偏移缓存与 TMDB S01 播出日期断档（>=75天），0 AI 消耗
        s1_eps = []
        mem_cache_dict = getattr(self.media, "_cour_offset_cache", None)
        if offset is None and isinstance(mem_cache_dict, dict):
            mem_hit = mem_cache_dict.get((tid, s_num))
            if isinstance(mem_hit, tuple) and len(mem_hit) >= 2 and mem_hit[0] > time.time() and 0 < int(mem_hit[1]) < s1_total:
                offset = int(mem_hit[1])
        if offset is None and getattr(self.media, "meta", None):
            try:
                persisted = self.media.meta.get_meta_data_by_key(f"[OFFSET]{tid}-S{s_num:02d}")
                if isinstance(persisted, dict):
                    raw_poff = persisted.get("offset")
                    if isinstance(raw_poff, int) and not isinstance(raw_poff, bool) and 0 < raw_poff < s1_total:
                        offset = raw_poff
            except Exception:
                pass
        if hasattr(self.media, "_get_cached_season_episodes"):
            try:
                cand_eps_list = self.media._get_cached_season_episodes(tid, season=1)
                if isinstance(cand_eps_list, list):
                    s1_eps = cand_eps_list
            except Exception:
                s1_eps = []
        if offset is None and s1_eps and hasattr(self.media, "_infer_offset_from_air_date_gaps"):
            gap_off = self.media._infer_offset_from_air_date_gaps(s1_eps, s_num)
            if isinstance(gap_off, int) and not isinstance(gap_off, bool) and 0 < gap_off < s1_total:
                offset = gap_off

        # 3) 检查当前 Mikan RSS 种子的起始集号（针对连续半年番无停播断档、字幕组直接从 13 集开始发连号的场景，0 AI 消耗）
        articles = rss_articles
        if offset is None and articles is None and rss_url:
            try:
                target_url = self._resolve_rss_url(rss_url, self.get_default_settings())
                articles = self.rsshelper.parse_rssxml(target_url, proxy=use_proxy) or []
            except Exception:
                articles = []
        if offset is None and articles:
            single_eps = []
            range_eps = []
            for art in articles:
                t_str = str((art or {}).get("title") or "").strip()
                if not t_str or self.is_recap_episode(t_str):
                    continue
                if not sample_title:
                    sample_title = t_str
                ek = self.extract_episode_key(t_str, default_season=s_num)
                m_single = re.match(r"^S\d+E(\d+)$", ek or "", re.I)
                if m_single:
                    single_eps.append(int(m_single.group(1)))
                else:
                    m_rng = re.match(r"^S\d+E(\d+)-E(\d+)$", ek or "", re.I)
                    if m_rng:
                        range_eps.append(int(m_rng.group(1)))
            cand_eps = single_eps or range_eps
            if cand_eps:
                min_rss_ep = min(cand_eps)
                if 1 < min_rss_ep <= s1_total and (min_rss_ep >= 10 or max(cand_eps) > 12):
                    offset = min_rss_ep - 1

        # 4) 若字幕组从 01 重置编号且无 75 天断档，调用 Media 单季偏移解析（AI 原生联网 / Tavily，命中后自动缓存 90 天）
        if offset is None and hasattr(self.media, "_resolve_merged_s1_offset"):
            resolved = self.media._resolve_merged_s1_offset(
                tmdb_info,
                sub_season=s_num,
                sample_name=sample_title,
            )
            if isinstance(resolved, int) and not isinstance(resolved, bool) and 0 < resolved < s1_total:
                offset = resolved

        if offset is None or offset <= 0 or offset >= s1_total:
            return 0

        end_ep = s1_total
        if s1_eps and hasattr(self.media, "_infer_offset_from_air_date_gaps"):
            next_off = self.media._infer_offset_from_air_date_gaps(s1_eps, s_num + 1)
            if isinstance(next_off, int) and not isinstance(next_off, bool) and offset < next_off <= s1_total:
                end_ep = next_off

        return max(0, end_ep - offset)

    def _pick_season_and_episodes(
        self,
        tmdb_info,
        hint_season=None,
        hint_title: str = "",
        rss_url: str = "",
        rss_articles: list = None,
        use_proxy: bool = False,
        disable_offset: bool = False,
        sub: dict = None,
    ) -> tuple:
        """
        根据 TMDB 详情确定季号与该季当前总集数（当 TMDB 合并为单季而 Mikan 为第 2 季+ 时，结合偏移量自动换算本季集数）
        """
        season_num = None
        if hint_season is not None and str(hint_season).strip() != "":
            season_num = self._safe_positive_int(hint_season, 1)

        if season_num is None and hint_title:
            try:
                m_meta = MetaInfo(title=hint_title, mtype=MediaType.TV)
                if m_meta and m_meta.begin_season is not None and int(m_meta.begin_season) > 0:
                    season_num = int(m_meta.begin_season)
            except Exception:
                pass

        if season_num is None:
            try:
                seasons = self.media.get_tmdb_tv_seasons(tv_info=tmdb_info) or []
                reg_seasons = [s for s in seasons if int(s.get("season_number") or 0) > 0]
                if len(reg_seasons) == 1:
                    season_num = int(reg_seasons[0].get("season_number") or 1)
                elif len(reg_seasons) > 1:
                    reg_seasons_sorted = sorted(reg_seasons, key=lambda x: int(x.get("season_number") or 0), reverse=True)
                    season_num = int(reg_seasons_sorted[0].get("season_number") or 1)
            except Exception:
                pass

        if not season_num:
            season_num = 1

        ep_count = 0
        try:
            cnt = self.media.get_tmdb_season_episodes_num(tv_info=tmdb_info, season=int(season_num))
            if cnt and int(cnt) > 0:
                ep_count = int(cnt)
            elif int(season_num) >= 2 and not disable_offset:
                ep_count = self._calc_merged_s1_season_episodes(
                    tmdb_info=tmdb_info,
                    season_num=int(season_num),
                    rss_url=rss_url,
                    rss_articles=rss_articles,
                    sample_title=hint_title,
                    use_proxy=use_proxy,
                    disable_offset=disable_offset,
                    sub=sub,
                )
        except Exception:
            pass

        return int(season_num), int(ep_count)

    # -------------------- 本地海报磁盘缓存与自动清理 --------------------

    @staticmethod
    def _is_valid_remote_image(url: str) -> bool:
        u = str(url or "").strip()
        if not (u.startswith("http://") or u.startswith("https://")):
            return False
        if "s3.bmp.ovh" in u:
            return False
        return True

    @staticmethod
    def _image_url_hash(url: str) -> str:
        return hashlib.sha256(str(url or "").strip().encode("utf-8")).hexdigest()[:32]

    @classmethod
    def get_image_etag(cls, url: str) -> str:
        if not cls._is_valid_remote_image(url):
            return ""
        return cls._image_url_hash(url)

    @staticmethod
    def _detect_image_mime(data: bytes) -> str:
        if not data:
            return "image/jpeg"
        if data.startswith(b"\x89PNG\r\n\x1a\n"):
            return "image/png"
        if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            return "image/webp"
        if data.startswith((b"GIF87a", b"GIF89a")):
            return "image/gif"
        return "image/jpeg"

    def get_poster_cache_dir(self) -> str:
        cfg_dir = ""
        try:
            cfg_dir = Config().get_config_path()
        except Exception:
            cfg_dir = ""
        if isinstance(cfg_dir, str) and cfg_dir.strip():
            cache_dir = os.path.join(cfg_dir.strip(), "mikan_posters")
        else:
            cache_dir = os.path.join(tempfile.gettempdir(), "nastool_mikan_posters")
        os.makedirs(cache_dir, exist_ok=True)
        return cache_dir

    def _poster_cache_filepath(self, url: str) -> str:
        if not self._is_valid_remote_image(url):
            return ""
        return os.path.join(self.get_poster_cache_dir(), f"{self._image_url_hash(url)}.img")

    def has_cached_image(self, url: str) -> bool:
        path = self._poster_cache_filepath(url)
        return bool(path and os.path.isfile(path) and os.path.getsize(path) > 64)

    def cache_image_url(self, url: str) -> str:
        """
        将远程海报下载并持久化到 /config/mikan_posters/<hash>.img，供内网毫秒级秒读
        """
        clean_url = str(url or "").strip()
        if not self._is_valid_remote_image(clean_url):
            return ""
        cache_path = self._poster_cache_filepath(clean_url)
        if os.path.isfile(cache_path) and os.path.getsize(cache_path) > 64:
            return cache_path

        url_hash = self._image_url_hash(clean_url)
        with _poster_locks_guard:
            item_lock = _poster_locks.setdefault(url_hash, Lock())

        with item_lock:
            if os.path.isfile(cache_path) and os.path.getsize(cache_path) > 64:
                return cache_path

            proxy_candidates = [None]
            try:
                sys_proxies = Config().get_proxies()
                if isinstance(sys_proxies, dict) and (sys_proxies.get("http") or sys_proxies.get("https")):
                    proxy_candidates = [sys_proxies, None]
            except Exception:
                proxy_candidates = [None]

            for px in proxy_candidates:
                try:
                    res = RequestUtils(proxies=px, timeout=10).get_res(clean_url)
                    if not res or getattr(res, "status_code", None) != 200:
                        continue
                    raw_bytes = getattr(res, "content", None)
                    if not isinstance(raw_bytes, (bytes, bytearray)) or len(raw_bytes) <= 64:
                        continue
                    head_lower = bytes(raw_bytes[:48]).lstrip().lower()
                    if head_lower.startswith((b"<!doctype", b"<html")):
                        continue
                    tmp_path = f"{cache_path}.{uuid.uuid4().hex[:6]}.tmp"
                    with open(tmp_path, "wb") as f:
                        f.write(raw_bytes)
                    os.replace(tmp_path, cache_path)
                    return cache_path
                except Exception:
                    continue
        return ""

    def cache_subscription_image(self, sub: dict) -> str:
        if not isinstance(sub, dict):
            return ""
        card_url = str(sub.get("image") or sub.get("poster") or "").strip()
        if not self._is_valid_remote_image(card_url):
            return ""
        return self.cache_image_url(card_url)

    def get_cached_sub_image(self, sub_id: str) -> tuple:
        """
        返回 (img_bytes, mime_type, etag, fallback_url)
        """
        sub = self.get_subscription(sub_id)
        if not sub:
            return None, "", "", "../static/img/no-image.png"
        raw_url = str(sub.get("image") or sub.get("poster") or "").strip()
        if not raw_url:
            return None, "", "", "../static/img/no-image.png"
        if not self._is_valid_remote_image(raw_url):
            return None, "", "", raw_url
        etag = self._image_url_hash(raw_url)
        cache_path = self.cache_image_url(raw_url)
        if cache_path and os.path.isfile(cache_path):
            try:
                with open(cache_path, "rb") as f:
                    data = f.read()
                if data:
                    return data, self._detect_image_mime(data), etag, raw_url
            except Exception:
                pass
        return None, "", etag, raw_url

    def purge_unused_poster_cache(self, active_subs: list = None) -> int:
        """
        清理已删除、已完结归档或更换了海报的订阅残留本地图片缓存
        """
        try:
            subs = self.get_subscriptions() if active_subs is None else active_subs
            valid_filenames = set()
            for s in (subs or []):
                if not isinstance(s, dict):
                    continue
                card_url = str(s.get("image") or s.get("poster") or "").strip()
                if self._is_valid_remote_image(card_url):
                    valid_filenames.add(f"{self._image_url_hash(card_url)}.img")

            cache_dir = self.get_poster_cache_dir()
            removed = 0
            for fname in os.listdir(cache_dir):
                if fname not in valid_filenames:
                    fpath = os.path.join(cache_dir, fname)
                    if os.path.isfile(fpath):
                        try:
                            os.remove(fpath)
                            removed += 1
                        except OSError:
                            pass
            return removed
        except Exception:
            return 0

    def warm_missing_posters_async(self, items: list = None):
        """
        后台异步预热尚未缓存到本地的 Mikan 海报，不阻塞主线程或页面渲染
        """
        subs = self.get_subscriptions() if items is None else list(items)
        missing = [
            s for s in subs
            if isinstance(s, dict)
            and self._is_valid_remote_image(s.get("image") or s.get("poster") or "")
            and not self.has_cached_image(s.get("image") or s.get("poster") or "")
        ]
        if not missing:
            return

        def _worker(targets):
            for it in targets:
                try:
                    self.cache_subscription_image(it)
                except Exception:
                    pass
            try:
                self.purge_unused_poster_cache()
            except Exception:
                pass

        Thread(target=_worker, args=(missing,), daemon=True).start()

    @staticmethod
    def _is_map_like(obj) -> bool:
        """
        兼容原生 dict 与 tmdbv3api 返回的 AsObj 对象
        """
        return isinstance(obj, dict) or (obj is not None and hasattr(obj, "get"))

    @classmethod
    def _extract_images_from_mediainfo(cls, media_info, tmdb_info=None) -> tuple:
        """
        返回 (横版背景图 image, 竖版海报图 poster)，与「电视剧订阅」保持完全一致
        """
        horiz = ""
        vert = ""
        if media_info:
            for attr_fn in ("get_message_image", "get_backdrop_image", "get_poster_image"):
                fn = getattr(media_info, attr_fn, None)
                if callable(fn):
                    try:
                        val = str(fn() or "").strip()
                        if val and "s3.bmp.ovh" not in val and not val.startswith("../static/") and not horiz:
                            horiz = val
                    except Exception:
                        pass
            fn_poster = getattr(media_info, "get_poster_image", None)
            if callable(fn_poster):
                try:
                    p_val = str(fn_poster() or "").strip()
                    if p_val and "s3.bmp.ovh" not in p_val and not p_val.startswith("../static/"):
                        vert = p_val
                except Exception:
                    pass

        if cls._is_map_like(tmdb_info):
            if not horiz and tmdb_info.get("backdrop_path"):
                try:
                    horiz = Config().get_tmdbimage_url(tmdb_info.get("backdrop_path"), prefix="w500")
                except Exception:
                    pass
            if not vert and tmdb_info.get("poster_path"):
                try:
                    vert = Config().get_tmdbimage_url(tmdb_info.get("poster_path"), prefix="w500")
                except Exception:
                    pass
            if not horiz and vert:
                horiz = vert

        return str(horiz or "").strip(), str(vert or "").strip()

    def scrape_tmdb_meta(
        self,
        name: str = "",
        rss_url: str = "",
        tmdbid: str = "",
        season=None,
        use_proxy: bool = False,
        disable_offset: bool = False,
        sub: dict = None,
    ) -> dict:
        """
        通过指定 TMDB 编号或自动识别（RSS 番剧名 / 种子名 -> AI+Tavily+TMDB）刮削横版剧照、中文名、年份与总集数
        """
        result = {
            "matched": False,
            "tmdbid": "",
            "name": "",
            "year": "",
            "season": self._safe_positive_int(season, 1) if season else 1,
            "total_episodes": 0,
            "image": "",
            "poster": "",
            "overview": "",
            "subgroup_hint": "",
        }
        clean_tmdbid = str(tmdbid if tmdbid is not None else "").strip()
        media_info = None
        tmdb_info = None
        hint_title_for_season = name or ""
        rss_hints = {}

        if clean_tmdbid and clean_tmdbid.isdigit():
            try:
                tmdb_info = self.media.get_tmdb_info(mtype=MediaType.TV, tmdbid=clean_tmdbid)
                if tmdb_info and tmdb_info.get("id"):
                    media_info = MetaInfo(title=name or tmdb_info.get("name") or "", mtype=MediaType.TV)
                    media_info.set_tmdb_info(tmdb_info)
            except Exception as e:
                ExceptionUtils.exception_traceback(e)
        else:
            candidates = []
            if name and name != "未命名番剧":
                candidates.append(name)
            rss_hints = self._extract_rss_hints(rss_url, use_proxy=use_proxy) if rss_url else {}
            if rss_hints.get("subgroup_name"):
                result["subgroup_hint"] = rss_hints["subgroup_name"]
            if rss_hints.get("channel_title") and rss_hints["channel_title"] not in candidates:
                candidates.append(rss_hints["channel_title"])
            if rss_hints.get("sample_torrent") and rss_hints["sample_torrent"] not in candidates:
                candidates.append(rss_hints["sample_torrent"])

            for cand in candidates:
                try:
                    mi = self.media.get_media_info(title=cand, mtype=MediaType.TV)
                    if mi and getattr(mi, "tmdb_info", None) and mi.tmdb_info.get("id"):
                        media_info = mi
                        tmdb_info = mi.tmdb_info
                        hint_title_for_season = cand
                        break
                except Exception as e:
                    ExceptionUtils.exception_traceback(e)

        if not tmdb_info or not tmdb_info.get("id"):
            return result

        explicit_season = season if (season is not None and str(season).strip() != "") else getattr(media_info, "begin_season", None)
        sea_num, ep_cnt = self._pick_season_and_episodes(
            tmdb_info=tmdb_info,
            hint_season=explicit_season,
            hint_title=hint_title_for_season,
            rss_url=rss_url,
            rss_articles=rss_hints.get("articles") if isinstance(rss_hints, dict) else None,
            use_proxy=use_proxy,
            disable_offset=disable_offset,
            sub=sub,
        )
        horiz_img, vert_poster = self._extract_images_from_mediainfo(media_info, tmdb_info)
        first_air = str(tmdb_info.get("first_air_date") or "")
        year_str = str(getattr(media_info, "year", "") or (first_air[:4] if len(first_air) >= 4 else "")).strip()
        tmdb_title = str(getattr(media_info, "title", "") or tmdb_info.get("name") or name or "").strip()
        overview = str(getattr(media_info, "overview", "") or tmdb_info.get("overview") or "").strip()

        result.update({
            "matched": True,
            "tmdbid": str(tmdb_info.get("id")),
            "name": tmdb_title,
            "year": year_str,
            "season": sea_num,
            "total_episodes": ep_cnt,
            "image": horiz_img,
            "poster": vert_poster,
            "overview": overview,
        })
        return result

    def maybe_refresh_tmdb_episodes(self, sub: dict, now_ts: int = None) -> bool:
        """
        新番动态集数检查：
        订阅时算第 1 次，之后每隔 1 个星期（7 天）检查 1 次，最多再检查 2 次（累计满 3 次即永久停止）；
        若用户手动修改过总集数（manual_total_episodes=True），则绝不再自动检查。
        """
        if not sub or sub.get("manual_total_episodes"):
            return False
        tmdbid = str(sub.get("tmdbid") or "").strip()
        if not tmdbid or not tmdbid.isdigit():
            return False
        check_cnt = int(sub.get("tmdb_ep_check_count") or 0)
        if check_cnt >= MAX_TMDB_EP_CHECKS:
            return False
        now = int(now_ts if now_ts is not None else time.time())
        next_ts = int(sub.get("next_tmdb_ep_check_ts") or 0)
        if next_ts > 0 and now < next_ts:
            return False

        try:
            if hasattr(self.media, "clear_tmdb_detail_cache"):
                self.media.clear_tmdb_detail_cache(tmdbid)
            tmdb_info = self.media.get_tmdb_info(mtype=MediaType.TV, tmdbid=tmdbid)
            if not tmdb_info or not tmdb_info.get("id"):
                return False
            sea_num = self._safe_positive_int(sub.get("season"), 1)
            new_ep = self.media.get_tmdb_season_episodes_num(tv_info=tmdb_info, season=sea_num)
            if (not new_ep or int(new_ep) <= 0) and sea_num >= 2 and not sub.get("disable_episode_offset"):
                defaults = self.get_default_settings()
                use_proxy = defaults.get("proxy", False) if sub.get("proxy") is None else bool(sub.get("proxy"))
                new_ep = self._calc_merged_s1_season_episodes(
                    tmdb_info=tmdb_info,
                    season_num=sea_num,
                    rss_url=sub.get("rss_url") or "",
                    sample_title=sub.get("name") or "",
                    use_proxy=use_proxy,
                    disable_offset=False,
                    sub=sub,
                )
            if new_ep and int(new_ep) > 0:
                sub["total_episodes"] = int(new_ep)
            if not sub.get("image"):
                horiz, vert = self._extract_images_from_mediainfo(None, tmdb_info)
                if horiz:
                    sub["image"] = horiz
                if vert and not sub.get("poster"):
                    sub["poster"] = vert
            new_cnt = check_cnt + 1
            sub["tmdb_ep_check_count"] = new_cnt
            sub["next_tmdb_ep_check_ts"] = (now + WEEK_SECONDS) if new_cnt < MAX_TMDB_EP_CHECKS else 0
            if log:
                log.info(
                    f"【Mikan】周常刷新 TMDB 总集数（第 {new_cnt}/{MAX_TMDB_EP_CHECKS} 次）："
                    f"《{sub.get('name')}》S{sea_num:02d} -> 共 {sub.get('total_episodes')} 集"
                )
            return True
        except Exception as e:
            ExceptionUtils.exception_traceback(e)
            return False

    def refresh_due_tmdb_episodes_all(self, now_ts: int = None) -> int:
        updated_cnt = 0
        with _mikan_lock:
            subs = self.get_subscriptions()
            changed = False
            for idx, s in enumerate(subs):
                if self.maybe_refresh_tmdb_episodes(s, now_ts=now_ts):
                    subs[idx] = self._normalize_item(s)
                    changed = True
                    updated_cnt += 1
            if changed:
                self._save_subscriptions(subs)
        return updated_cnt

    # -------------------- 油猴一键订阅与手动增删改 --------------------

    @staticmethod
    def parse_mikan_ids(url: str):
        try:
            parsed = urlparse(url or "")
            qs = parse_qs(parsed.query)
            bg_id = (qs.get("bangumiId") or qs.get("bangumiid") or [""])[0]
            sg_id = (qs.get("subgroupid") or qs.get("subgroupId") or [""])[0]
            if not bg_id:
                m = re.search(r"/Home/Bangumi/(\d+)", parsed.path, re.I)
                if m:
                    bg_id = m.group(1)
            return str(bg_id).strip(), str(sg_id).strip()
        except Exception:
            return "", ""

    def fetch_mikan_page_meta(self, rss_url: str, use_proxy: bool = False) -> dict:
        meta = {"name": "", "subgroup_name": "", "poster": "", "bangumi_url": ""}
        if not rss_url:
            return meta
        bg_id, _ = self.parse_mikan_ids(rss_url)
        parsed = urlparse(rss_url)
        origin = f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme and parsed.netloc else "https://mikanani.me"
        proxies = Config().get_proxies() if use_proxy else None

        if bg_id:
            detail_url = f"{origin}/Home/Bangumi/{bg_id}"
            meta["bangumi_url"] = detail_url
            try:
                res = RequestUtils(proxies=proxies, timeout=12).get_res(detail_url)
                if res and res.status_code == 200 and res.text:
                    html_doc = etree.HTML(res.text)
                    if html_doc is not None:
                        titles = html_doc.xpath('//p[contains(@class,"bangumi-title")]/text()')
                        if titles:
                            meta["name"] = "".join(titles).strip()
                        posters = html_doc.xpath('//div[contains(@class,"bangumi-poster")]/@style')
                        if posters:
                            m = re.search(r"url\(['\"]?([^'\")]+)['\"]?\)", posters[0])
                            if m:
                                meta["poster"] = urljoin(origin, m.group(1).split("?")[0])
            except Exception:
                pass
        return meta

    def add_or_update_from_mikan(self, payload: dict) -> tuple:
        """
        供油猴脚本或手动新增调用：
        自动通过 RSS 剧名/种子名执行第 1 次 TMDB 识别刮削，获取横版海报、年份、季号与本季总集数；
        若同一个 bangumi_id 已存在，则更新其字幕组与 RSS 链接并保留过滤与已下记录。
        """
        rss_url = str(payload.get("rss_url") or "").strip()
        if not rss_url:
            return 1, "RSS 链接不能为空", None

        defaults = self.get_default_settings()
        use_proxy = defaults.get("proxy", False)
        bg_id, sg_id = self.parse_mikan_ids(rss_url)
        bangumi_id = str(payload.get("bangumi_id") or bg_id or "").strip()
        subgroup_id = str(payload.get("subgroup_id") or sg_id or "").strip()
        raw_name = str(payload.get("name") or "").strip()
        subgroup_name = str(payload.get("subgroup_name") or "").strip()
        mikan_poster = str(payload.get("poster") or "").strip()
        bangumi_url = str(payload.get("bangumi_url") or "").strip()
        explicit_tmdbid = str(payload.get("tmdbid") if payload.get("tmdbid") is not None else "").strip()
        explicit_season = payload.get("season")

        if mikan_poster and mikan_poster.startswith("/"):
            parsed = urlparse(rss_url)
            if parsed.scheme and parsed.netloc:
                mikan_poster = f"{parsed.scheme}://{parsed.netloc}{mikan_poster}"

        if not raw_name or not mikan_poster:
            fetched = self.fetch_mikan_page_meta(rss_url, use_proxy=use_proxy)
            if not raw_name:
                raw_name = fetched.get("name") or ""
            if not mikan_poster:
                mikan_poster = fetched.get("poster") or ""
            if not bangumi_url:
                bangumi_url = fetched.get("bangumi_url") or ""

        # 检查是否已存在同 bangumi_id 或同 rss_url 订阅
        existing_sub = None
        for s in self.get_subscriptions():
            if (bangumi_id and s.get("bangumi_id") == bangumi_id) or s.get("rss_url") == rss_url:
                existing_sub = s
                break

        now_ts = int(time.time())
        now_str = time.strftime("%Y-%m-%d %H:%M:%S")

        # 仅对新订阅或之前尚未识别到 TMDB 的订阅执行第 1 次 TMDB 刮削
        scraped = {"matched": False}
        init_disable_off = (
            self._to_bool(payload.get("disable_episode_offset"))
            if "disable_episode_offset" in payload
            else bool((existing_sub or {}).get("disable_episode_offset", False))
        )
        if not existing_sub or not existing_sub.get("tmdbid") or explicit_tmdbid:
            scraped = self.scrape_tmdb_meta(
                name=raw_name,
                rss_url=rss_url,
                tmdbid=explicit_tmdbid,
                season=explicit_season,
                use_proxy=use_proxy,
                disable_offset=init_disable_off,
                sub=existing_sub,
            )

        if not subgroup_name and scraped.get("subgroup_hint"):
            subgroup_name = scraped["subgroup_hint"]

        with _mikan_lock:
            subs = self.get_subscriptions()
            existing_idx = None
            if bangumi_id:
                for idx, s in enumerate(subs):
                    if s.get("bangumi_id") == bangumi_id:
                        existing_idx = idx
                        break
            if existing_idx is None:
                for idx, s in enumerate(subs):
                    if s.get("rss_url") == rss_url:
                        existing_idx = idx
                        break

            if existing_idx is not None:
                target = subs[existing_idx]
                old_rss = str(target.get("rss_url") or "").strip()
                old_bg = str(target.get("bangumi_id") or "").strip()
                old_sg = str(target.get("subgroup_id") or "").strip()
                is_exact_same = (
                    (old_rss and old_rss == rss_url)
                    or (bangumi_id and old_bg == bangumi_id and subgroup_id and old_sg == subgroup_id)
                ) and not explicit_tmdbid

                target["rss_url"] = rss_url
                if bangumi_id:
                    target["bangumi_id"] = bangumi_id
                if subgroup_id:
                    target["subgroup_id"] = subgroup_id
                if subgroup_name:
                    target["subgroup_name"] = subgroup_name
                if bangumi_url:
                    target["bangumi_url"] = bangumi_url
                if scraped.get("matched"):
                    target["tmdbid"] = scraped["tmdbid"]
                    target["name"] = scraped["name"] or target["name"]
                    target["year"] = scraped["year"]
                    target["season"] = scraped["season"]
                    target["image"] = scraped["image"] or mikan_poster or target.get("image") or ""
                    target["poster"] = scraped["poster"] or mikan_poster or target.get("poster") or ""
                    target["overview"] = scraped["overview"]
                    if not target.get("manual_total_episodes"):
                        target["total_episodes"] = scraped["total_episodes"]
                        target["tmdb_ep_check_count"] = 1
                        target["next_tmdb_ep_check_ts"] = now_ts + WEEK_SECONDS
                else:
                    if raw_name and target.get("name") == "未命名番剧":
                        target["name"] = raw_name
                    if mikan_poster and not target.get("image"):
                        target["image"] = mikan_poster
                        target["poster"] = mikan_poster

                subs[existing_idx] = self._normalize_item(target)
                saved_item = dict(subs[existing_idx])
                if is_exact_same:
                    saved_item["_duplicate"] = True
                    sg_tip = f"（{saved_item['subgroup_name']}）" if saved_item.get("subgroup_name") else ""
                    action_msg = f"《{saved_item['name']}》{sg_tip}已在订阅中，无需重复添加"
                else:
                    sg_tip = saved_item.get("subgroup_name") or subgroup_id or "新字幕组"
                    action_msg = f"该番剧已在订阅中，已切换字幕组为「{sg_tip}」：《{saved_item['name']}》"
            else:
                enabled_init = (
                    self._to_bool(payload["enabled"])
                    if "enabled" in payload and payload["enabled"] is not None
                    else bool(defaults.get("default_enable_download", False))
                )
                manual_ep = payload.get("total_episodes")
                has_manual_ep = manual_ep is not None and str(manual_ep).strip() != ""

                if scraped.get("matched"):
                    final_name = scraped["name"] or raw_name or "未命名番剧"
                    final_tmdbid = scraped["tmdbid"]
                    final_year = scraped["year"]
                    final_season = scraped["season"]
                    final_total_ep = self._safe_nonneg_int(manual_ep, 0) if has_manual_ep else scraped["total_episodes"]
                    final_image = scraped["image"] or str(payload.get("image") or "") or mikan_poster
                    final_poster = scraped["poster"] or mikan_poster or final_image
                    final_overview = scraped["overview"]
                    ep_check_cnt = 0 if has_manual_ep else 1
                    next_check_ts = 0 if has_manual_ep else (now_ts + WEEK_SECONDS)
                else:
                    final_name = raw_name or "未命名番剧"
                    final_tmdbid = explicit_tmdbid
                    final_year = ""
                    final_season = self._safe_positive_int(explicit_season, 1)
                    final_total_ep = self._safe_nonneg_int(manual_ep, 0) if has_manual_ep else 0
                    final_image = str(payload.get("image") or "") or mikan_poster
                    final_poster = mikan_poster or final_image
                    final_overview = ""
                    ep_check_cnt = 0
                    next_check_ts = 0

                new_item = self._normalize_item({
                    "bangumi_id": bangumi_id,
                    "subgroup_id": subgroup_id,
                    "name": final_name,
                    "raw_name": raw_name or final_name,
                    "subgroup_name": subgroup_name,
                    "rss_url": rss_url,
                    "bangumi_url": bangumi_url,
                    "tmdbid": final_tmdbid,
                    "year": final_year,
                    "season": final_season,
                    "image": final_image,
                    "poster": final_poster,
                    "overview": final_overview,
                    "total_episodes": final_total_ep,
                    "manual_total_episodes": has_manual_ep,
                    "tmdb_ep_check_count": ep_check_cnt,
                    "next_tmdb_ep_check_ts": next_check_ts,
                    "auto_delete_on_complete": defaults.get("auto_complete_delete", True),
                    "hidden": self._to_bool(payload.get("hidden", False)),
                    "disable_episode_offset": self._to_bool(payload.get("disable_episode_offset", False)),
                    "enabled": enabled_init,
                    "interval": 120,
                    "quick_includes": payload.get("quick_includes") or [],
                    "custom_include": payload.get("custom_include") or "",
                    "custom_exclude": payload.get("custom_exclude") or "",
                    "downloaded_enclosures": payload.get("downloaded_enclosures") or [],
                    "downloaded_episodes": payload.get("downloaded_episodes") or [],
                    "episode_versions": payload.get("episode_versions") or {},
                    "created_at": now_str,
                })
                subs.insert(0, new_item)
                saved_item = new_item
                action_msg = f"已添加订阅：《{saved_item['name']}》"

            self._save_subscriptions(subs)

        self.cache_subscription_image(saved_item)
        self.purge_unused_poster_cache()
        self.reload_scheduler()
        if saved_item.get("enabled"):
            try:
                self.check_one(saved_item["id"])
            except Exception as e:
                ExceptionUtils.exception_traceback(e)
        return 0, action_msg, saved_item

    def rescrape_subscription_tmdb(self, sub_id: str, tmdbid: str, season=None) -> tuple:
        """
        用户在编辑弹窗输入新的 TMDB 编号并点击「拉取 TMDB 信息」时即时返回刮削结果（也支持保存时自动触发）
        """
        clean_id = str(tmdbid or "").strip()
        if not clean_id or not clean_id.isdigit():
            return 1, "请输入纯数字 TMDB 编号", None
        if hasattr(self.media, "clear_tmdb_detail_cache"):
            self.media.clear_tmdb_detail_cache(clean_id)
        existing_sub = self.get_subscription(sub_id) if sub_id else {}
        defaults = self.get_default_settings()
        sub_proxy = existing_sub.get("proxy") if isinstance(existing_sub, dict) else None
        use_proxy = defaults.get("proxy", False) if sub_proxy is None else bool(sub_proxy)
        scraped = self.scrape_tmdb_meta(
            name=(existing_sub.get("name") or "") if isinstance(existing_sub, dict) else "",
            rss_url=(existing_sub.get("rss_url") or "") if isinstance(existing_sub, dict) else "",
            tmdbid=clean_id,
            season=season,
            use_proxy=use_proxy,
            disable_offset=bool(existing_sub.get("disable_episode_offset")) if isinstance(existing_sub, dict) else False,
            sub=existing_sub if isinstance(existing_sub, dict) else None,
        )
        if not scraped.get("matched"):
            return 1, f"未能从 TMDB 查询到编号 {clean_id} 的剧集信息", None

        if sub_id:
            updated_sub = None
            with _mikan_lock:
                subs = self.get_subscriptions()
                for idx, s in enumerate(subs):
                    if s.get("id") == sub_id:
                        s["tmdbid"] = scraped["tmdbid"]
                        s["name"] = scraped["name"] or s["name"]
                        s["year"] = scraped["year"]
                        s["season"] = scraped["season"]
                        if scraped["image"]:
                            s["image"] = scraped["image"]
                        if scraped["poster"]:
                            s["poster"] = scraped["poster"]
                        s["overview"] = scraped["overview"]
                        s["total_episodes"] = scraped["total_episodes"]
                        s["manual_total_episodes"] = False
                        s["tmdb_ep_check_count"] = 1
                        s["next_tmdb_ep_check_ts"] = int(time.time()) + WEEK_SECONDS
                        subs[idx] = self._normalize_item(s)
                        updated_sub = subs[idx]
                        self._save_subscriptions(subs)
                        break
            if updated_sub is not None:
                self.cache_subscription_image(updated_sub)
                self.purge_unused_poster_cache()
                return 0, f"已从 TMDB 更新：《{updated_sub['name']}》", updated_sub
        return 0, f"已获取 TMDB 信息：《{scraped['name']}》", scraped

    def get_tmdb_episode_table(self, tmdbid: str, season=None, sub_id: str = "", force_refresh: bool = False) -> tuple:
        """
        查询指定 TMDB 电视剧的所有季概览与当前指定季的完整分集表（集号、分集标题、首播日期、是否已下载），供订阅弹窗可视化核对
        """
        clean_id = str(tmdbid or "").strip()
        if not clean_id or not clean_id.isdigit():
            return 1, "请先填写有效的纯数字 TMDB 编号", None

        if force_refresh and hasattr(self.media, "clear_tmdb_detail_cache"):
            self.media.clear_tmdb_detail_cache(clean_id)

        try:
            tmdb_info = self.media.get_tmdb_info(mtype=MediaType.TV, tmdbid=clean_id)
        except Exception as e:
            ExceptionUtils.exception_traceback(e)
            tmdb_info = None
        if not self._is_map_like(tmdb_info) or not tmdb_info.get("id"):
            return 1, f"未能从 TMDB 查询到编号 {clean_id} 的剧集信息", None

        regular_seasons = []
        special_season = None
        for s in (tmdb_info.get("seasons") or []):
            if not self._is_map_like(s):
                continue
            try:
                s_no = int(s.get("season_number"))
            except (TypeError, ValueError):
                continue
            ep_cnt = self._safe_nonneg_int(s.get("episode_count"), 0)
            s_item = {
                "season_number": s_no,
                "name": str(s.get("name") or (f"第 {s_no} 季" if s_no > 0 else "特别篇 (Specials)")),
                "episode_count": ep_cnt,
                "air_date": str(s.get("air_date") or ""),
            }
            if s_no == 0:
                if ep_cnt > 0:
                    special_season = s_item
            elif s_no > 0:
                regular_seasons.append(s_item)

        regular_seasons.sort(key=lambda x: x["season_number"])
        seasons_list = list(regular_seasons)
        if special_season:
            seasons_list.append(special_season)

        active_season = None
        fallback_from_season = None
        if season is not None and str(season).strip() != "":
            try:
                cand_s = int(season)
                if cand_s >= 0:
                    active_season = cand_s
            except (TypeError, ValueError):
                active_season = None
        valid_season_nums = {s["season_number"] for s in seasons_list}
        if active_season is not None and active_season > 0 and regular_seasons and active_season not in valid_season_nums:
            fallback_from_season = active_season
            active_season = regular_seasons[0]["season_number"]
        if active_season is None:
            active_season = regular_seasons[0]["season_number"] if regular_seasons else 1

        try:
            season_detail = self.media.get_tmdb_tv_season_detail(tmdbid=clean_id, season=active_season) or {}
        except Exception as e:
            ExceptionUtils.exception_traceback(e)
            season_detail = {}

        dl_eps = set()
        sid = str(sub_id or "").strip()
        if sid:
            sub = self.get_subscription(sid)
            if isinstance(sub, dict):
                dl_eps = {str(x).strip().upper() for x in (sub.get("downloaded_episodes") or []) if str(x).strip()}

        episodes_list = []
        for ep in (season_detail.get("episodes") or []):
            if not self._is_map_like(ep):
                continue
            try:
                ep_no = int(ep.get("episode_number"))
            except (TypeError, ValueError):
                continue
            if ep_no < 0:
                continue
            ep_code = f"S{active_season:02d}E{ep_no:02d}"
            episodes_list.append({
                "episode_number": ep_no,
                "ep_code": ep_code,
                "name": str(ep.get("name") or ""),
                "air_date": str(ep.get("air_date") or ""),
                "overview": str(ep.get("overview") or ""),
                "downloaded": ep_code in dl_eps,
            })
        episodes_list.sort(key=lambda x: x["episode_number"])

        return 0, "ok", {
            "tmdbid": clean_id,
            "show_name": str(tmdb_info.get("name") or tmdb_info.get("original_name") or ""),
            "active_season": active_season,
            "fallback_from_season": fallback_from_season,
            "seasons": seasons_list,
            "episodes": episodes_list,
        }

    def update_subscription(self, data: dict) -> tuple:
        sub_id = str(data.get("id") or "").strip()
        if not sub_id:
            return self.add_or_update_from_mikan(data)

        with _mikan_lock:
            subs = self.get_subscriptions()
            target_idx = None
            for idx, item in enumerate(subs):
                if item.get("id") == sub_id:
                    target_idx = idx
                    break
            if target_idx is None:
                return 1, "未找到该 Mikan 订阅", None

            cur = subs[target_idx]
            old_tmdbid = str(cur.get("tmdbid") or "").strip()
            old_season = int(cur.get("season") or 1)
            old_total_ep = int(cur.get("total_episodes") or 0)

            for str_field in (
                "name",
                "subgroup_name",
                "rss_url",
                "poster",
                "image",
                "bangumi_url",
                "custom_include",
                "custom_exclude",
                "download_setting",
                "save_path",
            ):
                if str_field in data and data[str_field] is not None:
                    cur[str_field] = str(data[str_field]).strip()

            new_tmdbid = str(data.get("tmdbid") if "tmdbid" in data and data.get("tmdbid") is not None else old_tmdbid).strip()
            new_season = self._safe_positive_int(data.get("season"), old_season) if "season" in data else old_season
            cur["tmdbid"] = new_tmdbid
            cur["season"] = new_season

            # 判断用户是否手动修改了总集数
            user_changed_total_ep = False
            if "total_episodes" in data and data.get("total_episodes") is not None and str(data.get("total_episodes")).strip() != "":
                submitted_ep = self._safe_nonneg_int(data.get("total_episodes"), old_total_ep)
                if submitted_ep != old_total_ep or self._to_bool(data.get("manual_total_episodes", False)):
                    cur["total_episodes"] = submitted_ep
                    cur["manual_total_episodes"] = True
                    cur["next_tmdb_ep_check_ts"] = 0
                    user_changed_total_ep = True

            next_disable_off = (
                self._to_bool(data.get("disable_episode_offset"))
                if "disable_episode_offset" in data
                else bool(cur.get("disable_episode_offset", False))
            )
            re_enabled_offset = bool(cur.get("disable_episode_offset")) and not next_disable_off

            # 若用户修改了 TMDB 编号或季号（或之前因 TMDB 单季合并导致集数为 0 且未手动锁定），自动重新拉取集数
            need_rescrape = bool(
                new_tmdbid
                and new_tmdbid.isdigit()
                and (
                    new_tmdbid != old_tmdbid
                    or new_season != old_season
                    or (re_enabled_offset and not user_changed_total_ep and not cur.get("manual_total_episodes") and old_total_ep == 0)
                )
            )
            if need_rescrape:
                defaults = self.get_default_settings()
                sub_proxy = cur.get("proxy")
                use_proxy = defaults.get("proxy", False) if sub_proxy is None else bool(sub_proxy)
                scraped = self.scrape_tmdb_meta(
                    name=cur.get("name") or "",
                    rss_url=cur.get("rss_url") or "",
                    tmdbid=new_tmdbid,
                    season=new_season,
                    use_proxy=use_proxy,
                    disable_offset=next_disable_off,
                    sub=cur,
                )
                if scraped.get("matched"):
                    # 若用户未同时手改标题，则同步更新为 TMDB 正确片名
                    if new_tmdbid != old_tmdbid:
                        cur["name"] = scraped["name"] or cur["name"]
                    cur["year"] = scraped["year"]
                    cur["season"] = scraped["season"]
                    if scraped["image"]:
                        cur["image"] = scraped["image"]
                    if scraped["poster"]:
                        cur["poster"] = scraped["poster"]
                    cur["overview"] = scraped["overview"]
                    if not user_changed_total_ep:
                        cur["total_episodes"] = scraped["total_episodes"]
                        cur["manual_total_episodes"] = False
                        cur["tmdb_ep_check_count"] = 1
                        cur["next_tmdb_ep_check_ts"] = int(time.time()) + WEEK_SECONDS

            if "quick_includes" in data:
                qi = data.get("quick_includes") or []
                if isinstance(qi, str):
                    qi = [x.strip() for x in qi.split(",") if x.strip()]
                cur["quick_includes"] = list(qi)
            if "enabled" in data:
                cur["enabled"] = self._to_bool(data.get("enabled"))
            if "hidden" in data:
                cur["hidden"] = self._to_bool(data.get("hidden"))
            if "disable_episode_offset" in data:
                cur["disable_episode_offset"] = self._to_bool(data.get("disable_episode_offset"))
                if cur["disable_episode_offset"]:
                    cur["cached_ep_offset"] = None
            if new_tmdbid != old_tmdbid or new_season != old_season:
                cur["cached_ep_offset"] = None
            if "auto_delete_on_complete" in data:
                cur["auto_delete_on_complete"] = self._to_bool(data.get("auto_delete_on_complete"))
            if "interval" in data and data.get("interval") is not None:
                cur["interval"] = self._safe_interval(data.get("interval"), 120)
            if "proxy" in data:
                p_val = data.get("proxy")
                if p_val in ("", None, "default"):
                    cur["proxy"] = None
                else:
                    cur["proxy"] = self._to_bool(p_val)
            if "recognization" in data:
                r_val = str(data.get("recognization") or "").strip().upper()
                cur["recognization"] = r_val if r_val in ("Y", "N") else ""

            bg_id, sg_id = self.parse_mikan_ids(cur.get("rss_url", ""))
            if bg_id:
                cur["bangumi_id"] = bg_id
            if sg_id:
                cur["subgroup_id"] = sg_id

            subs[target_idx] = self._normalize_item(cur)
            saved = subs[target_idx]
            self._save_subscriptions(subs)

        # 若用户在弹窗将总集数改小且当前已下集数已满足完结条件，自动归档
        if self._check_and_archive_if_completed(saved["id"]):
            self.reload_scheduler()
            return 0, f"《{saved['name']}》已达到总集数，自动完成并移入订阅历史", saved

        self.cache_subscription_image(saved)
        self.purge_unused_poster_cache()
        self.reload_scheduler()
        return 0, "保存成功", saved

    def batch_action(self, ids: list, action: str) -> tuple:
        if not ids or not isinstance(ids, list):
            return 1, "请先选择订阅项"
        id_set = set(str(x) for x in ids)
        run_ids = []
        with _mikan_lock:
            subs = self.get_subscriptions()
            if action == "delete":
                subs = [s for s in subs if s.get("id") not in id_set]
                self._save_subscriptions(subs)
                self.purge_unused_poster_cache(subs)
                self.reload_scheduler()
                return 0, f"已批量删除 {len(id_set)} 项订阅"
            for s in subs:
                if s.get("id") in id_set:
                    if action == "enable":
                        s["enabled"] = True
                    elif action == "disable":
                        s["enabled"] = False
                    elif action == "hide":
                        s["hidden"] = True
                    elif action == "unhide":
                        s["hidden"] = False
                    elif action == "disable_offset":
                        s["disable_episode_offset"] = True
                        s["cached_ep_offset"] = None
                    elif action == "enable_offset":
                        s["disable_episode_offset"] = False
                    elif action == "run":
                        run_ids.append(s.get("id"))
                    elif action == "clear_history":
                        s["downloaded_enclosures"] = []
                        s["downloaded_episodes"] = []
                        s["episode_versions"] = {}
                        s["failed_enclosures"] = {}
                        s["download_count"] = 0
            if action != "run":
                self._save_subscriptions(subs)

        if action in ("enable", "disable"):
            self.reload_scheduler()
            return 0, "批量更新状态成功"
        if action == "hide":
            return 0, f"已隐藏选中的 {len(id_set)} 项订阅"
        if action == "unhide":
            return 0, f"已取消隐藏选中的 {len(id_set)} 项订阅"
        if action == "disable_offset":
            return 0, f"已对选中的 {len(id_set)} 项订阅禁用季集偏移"
        if action == "enable_offset":
            return 0, f"已对选中的 {len(id_set)} 项订阅恢复季集偏移"
        if action == "clear_history":
            return 0, "已清空选中项的已下载集数与失败记录"
        if action == "run":
            total_dl = 0
            for sid in run_ids:
                _, dl_cnt, _ = self.check_one(sid)
                total_dl += dl_cnt
            return 0, f"执行完成，本次共推送下载 {total_dl} 个种子"
        return 1, f"未知操作：{action}"

    def mark_item_state(
        self,
        sub_id: str,
        action: str,
        enclosure: str = "",
        episode_key: str = "",
        related_enclosures: list = None,
        episode_keys: list = None,
    ) -> tuple:
        """
        在「过滤规则与 RSS 实时命中预览」中手动将单条/批量切换为「已下载」、撤回「已下载」或重置「下载失败」重试计数
        """
        sid = str(sub_id or "").strip()
        act = str(action or "").strip()
        enc = str(enclosure or "").strip()
        ep_k = str(episode_key or "").strip().upper()
        rel_encs = [str(x).strip() for x in (related_enclosures or []) if str(x).strip()]
        if enc and enc not in rel_encs:
            rel_encs.insert(0, enc)
        rel_enc_set = set(rel_encs)
        ep_k_set = {str(x).strip().upper() for x in (episode_keys or []) if str(x).strip()}
        if ep_k:
            ep_k_set.add(ep_k)

        if not sid:
            return 1, "订阅尚未保存", None
        if act not in (
            "mark_downloaded",
            "unmark_downloaded",
            "batch_mark_downloaded",
            "batch_unmark_downloaded",
            "reset_failed",
        ):
            return 1, f"不支持的操作：{act}", None

        with _mikan_lock:
            subs = self.get_subscriptions()
            target_idx = None
            for idx, s in enumerate(subs):
                if s.get("id") == sid:
                    target_idx = idx
                    break
            if target_idx is None:
                return 1, "未找到该订阅", None

            cur = subs[target_idx]
            dl_encs = list(cur.get("downloaded_enclosures") or [])
            dl_eps = set(cur.get("downloaded_episodes") or [])
            ep_vers = dict(cur.get("episode_versions") or {})
            failed_map = dict(cur.get("failed_enclosures") or {})

            if act == "mark_downloaded":
                # 仅将当前点击的这一条种子加入 downloaded_enclosures（显示「已下载」），同集其他版本自动走 episode_skipped 显示「已跳过」
                if enc:
                    if enc not in dl_encs:
                        dl_encs.append(enc)
                else:
                    for e_url in rel_encs:
                        if e_url not in dl_encs:
                            dl_encs.append(e_url)
                for e_url in rel_enc_set:
                    failed_map.pop(e_url, None)
                if ep_k:
                    dl_eps.add(ep_k)
                    # 手动标记为「已下载」时设为高版本号 99，确保后续就算出同集 v2/v3 也保持跳过不下载
                    ep_vers[ep_k] = 99
                msg = f"已将 {ep_k or '该条目'} 标记为「已下载」"
            elif act == "batch_mark_downloaded":
                for e_url in rel_encs:
                    if e_url not in dl_encs:
                        dl_encs.append(e_url)
                    failed_map.pop(e_url, None)
                for ek in ep_k_set:
                    dl_eps.add(ek)
                    ep_vers[ek] = 99
                msg = "已批量标记为「已下载」"
            elif act in ("unmark_downloaded", "batch_unmark_downloaded"):
                if rel_enc_set:
                    dl_encs = [x for x in dl_encs if x not in rel_enc_set]
                elif act == "batch_unmark_downloaded" and not ep_k_set:
                    dl_encs = []
                    dl_eps.clear()
                    ep_vers.clear()
                for ek in ep_k_set:
                    dl_eps.discard(ek)
                    ep_vers.pop(ek, None)
                msg = "已全部取消「已下载」标记" if act == "batch_unmark_downloaded" else f"已取消 {ep_k or '该条目'} 的已下载标记"
            else:  # reset_failed
                for e_url in rel_enc_set:
                    failed_map.pop(e_url, None)
                msg = "已重置下载失败计数，下次检查将重新尝试下载"

            cur["downloaded_enclosures"] = dl_encs[-500:]
            cur["downloaded_episodes"] = sorted(dl_eps)
            cur["episode_versions"] = ep_vers
            cur["failed_enclosures"] = failed_map
            subs[target_idx] = self._normalize_item(cur)
            saved = subs[target_idx]
            self._save_subscriptions(subs)

        return 0, msg, saved

    # -------------------- 完结归档至 Mikan 订阅历史 --------------------

    @classmethod
    def _should_auto_complete(cls, sub: dict, default_auto_complete: bool = True) -> bool:
        if not sub or not sub.get("enabled"):
            return False
        if not sub.get("auto_delete_on_complete", default_auto_complete):
            return False
        total_ep = int(sub.get("total_episodes") or 0)
        if total_ep <= 0:
            return False
        dl_ep_cnt = len(sub.get("downloaded_episodes") or [])
        if dl_ep_cnt < total_ep:
            return False
        # 防开播首周误删保护：若非手动修改，且 TMDB 当前仅建了 1~2 集占位且尚未完成 3 次集数检查，暂不判完结
        if not sub.get("manual_total_episodes") and total_ep < 3 and int(sub.get("tmdb_ep_check_count") or 0) < MAX_TMDB_EP_CHECKS:
            return False
        return True

    def _check_and_archive_if_completed(self, sub_id: str) -> bool:
        defaults = self.get_default_settings()
        default_auto = defaults.get("auto_complete_delete", True)
        with _mikan_lock:
            subs = self.get_subscriptions()
            target_idx = None
            for idx, s in enumerate(subs):
                if s.get("id") == sub_id:
                    target_idx = idx
                    break
            if target_idx is None:
                return False
            sub = subs[target_idx]
            if not self._should_auto_complete(sub, default_auto_complete=default_auto):
                return False

            hist = self.get_history()
            hist_entry = {
                "id": f"mh_{uuid.uuid4().hex[:10]}",
                "sub_id": sub.get("id"),
                "bangumi_id": sub.get("bangumi_id") or "",
                "subgroup_id": sub.get("subgroup_id") or "",
                "name": sub.get("name") or "",
                "year": sub.get("year") or "",
                "season": sub.get("season_str") or f"S{int(sub.get('season') or 1):02d}",
                "season_num": int(sub.get("season") or 1),
                "tmdbid": sub.get("tmdbid") or "",
                "subgroup_name": sub.get("subgroup_name") or "",
                "rss_url": sub.get("rss_url") or "",
                "bangumi_url": sub.get("bangumi_url") or "",
                "image": sub.get("image") or sub.get("poster") or "",
                "poster": sub.get("poster") or sub.get("image") or "",
                "overview": sub.get("overview") or "",
                "total_episodes": int(sub.get("total_episodes") or 0),
                "downloaded_count": len(sub.get("downloaded_episodes") or []),
                "quick_includes": sub.get("quick_includes") or [],
                "custom_include": sub.get("custom_include") or "",
                "custom_exclude": sub.get("custom_exclude") or "",
                "finish_time": time.strftime("%Y-%m-%d %H:%M:%S"),
            }
            hist.insert(0, hist_entry)
            self._save_history(hist[:500])
            subs.pop(target_idx)
            self._save_subscriptions(subs)
            self.purge_unused_poster_cache(subs)

        if log:
            log.info(
                f"【Mikan】《{sub.get('name')}》{sub.get('season_str', '')} 已下满 {sub.get('total_episodes')} 集，"
                "自动归档至订阅历史并移除订阅"
            )
        return True

    # -------------------- 过滤匹配与同集去重逻辑 --------------------

    def is_offset_disabled_for_download(self, tmdbid, site: str = "", season=None) -> bool:
        """
        判断某个下载记录对应的 Mikan 订阅是否勾选了「禁用季集偏移」
        """
        tid = str(tmdbid or "").strip()
        if not tid:
            return False
        site_s = str(site or "").strip()
        if site_s and not site_s.startswith("Mikan-"):
            return False
        for s in self.get_subscriptions():
            if str(s.get("tmdbid") or "").strip() == tid:
                if season is not None and int(s.get("season") or 1) != int(season):
                    continue
                if s.get("disable_episode_offset"):
                    return True
        return False

    def _apply_sub_smart_offset(self, sub: dict, ep_key: str, title: str = "") -> str:
        """
        在 Mikan 订阅维度应用智能季集偏移（算过 1 次后直接写入订阅卡 cached_ep_offset 复用，0 重复查询）：
        若全局开关关闭或该订阅勾选了「禁用季集偏移」，则原样返回 ep_key。
        """
        if not ep_key or not isinstance(sub, dict) or sub.get("disable_episode_offset"):
            return ep_key
        if not bool((Config().get_config("openai") or {}).get("smart_episode_offset")):
            return ep_key
        tmdbid = str(sub.get("tmdbid") or "").strip()
        if not tmdbid or not tmdbid.isdigit():
            return ep_key
        m = re.match(r"^S(\d+)E(\d+)$", ep_key, re.I)
        if not m:
            return ep_key
        sea_num = int(m.group(1))
        ep_num = int(m.group(2))
        if sea_num <= 0 or ep_num <= 0:
            return ep_key

        cached = sub.get("cached_ep_offset")
        if isinstance(cached, dict) and cached.get("src_season") == sea_num:
            delta = int(cached.get("delta") or 0)
            target_sea = int(cached.get("target_season") or sea_num)
            if delta < 0 and ep_num > abs(delta):
                return f"S{target_sea:02d}E{ep_num + delta:02d}"
            if delta > 0:
                return f"S{target_sea:02d}E{ep_num + delta:02d}"
            if delta == 0 and target_sea != sea_num:
                return f"S{target_sea:02d}E{ep_num:02d}"

        # 仅在出现异常信号（季号 >= 2 或集号超出本季合理集数）时才首次查询换算并持久化到该卡
        total_ep = int(sub.get("total_episodes") or 0)
        needs_probe = (sea_num >= 2) or (total_ep > 0 and ep_num > total_ep) or (ep_num > 12 and total_ep == 0)
        if not needs_probe or not hasattr(self.media, "map_episode_with_tmdb_seasons"):
            return ep_key

        try:
            tmdb_info = self.media.get_tmdb_info(mtype=MediaType.TV, tmdbid=tmdbid)
            if not self._is_map_like(tmdb_info) or not tmdb_info.get("id"):
                return ep_key
            new_s, new_ep, _ = self.media.map_episode_with_tmdb_seasons(
                tmdb_info=tmdb_info,
                cur_season=sea_num,
                begin_ep=ep_num,
                sample_name=title,
            )
            if (new_s, new_ep) != (sea_num, ep_num) and new_s > 0 and new_ep > 0:
                new_off_obj = {
                    "src_season": sea_num,
                    "target_season": int(new_s),
                    "delta": int(new_ep) - int(ep_num),
                }
                sub["cached_ep_offset"] = new_off_obj
                if sub.get("id"):
                    with _mikan_lock:
                        subs_all = self.get_subscriptions()
                        for i_s, item_s in enumerate(subs_all):
                            if item_s.get("id") == sub["id"]:
                                item_s["cached_ep_offset"] = new_off_obj
                                subs_all[i_s] = self._normalize_item(item_s)
                                self._save_subscriptions(subs_all)
                                break
                return f"S{int(new_s):02d}E{int(new_ep):02d}"
        except Exception:
            pass
        return ep_key

    @classmethod
    def is_recap_episode(cls, title: str) -> bool:
        """
        判断种子标题是否为总集篇 / .5 半集（如 06.5、12.5、总集篇、総集編、Recap），自动跳过不下载且不计入正片集数
        """
        if not title:
            return False
        return bool(cls._RECAP_RE.search(title))

    @classmethod
    def extract_episode_key(cls, title: str, default_season: int = 1) -> str:
        """
        从种子标题中提取统一的季集唯一键（如 S01E09），用于保证同一张订阅卡绝不重复下载同一集
        """
        if not title or cls.is_recap_episode(title):
            return ""
        def_sea = cls._safe_positive_int(default_season, 1)
        try:
            meta = MetaInfo(title=title)
            if meta and meta.begin_episode is not None:
                sea = meta.begin_season if meta.begin_season is not None else def_sea
                if meta.end_episode and meta.end_episode != meta.begin_episode:
                    return f"S{int(sea):02d}E{int(meta.begin_episode):02d}-E{int(meta.end_episode):02d}"
                return f"S{int(sea):02d}E{int(meta.begin_episode):02d}"
        except Exception:
            pass
        m_se = re.search(r"\bS(\d{1,2})E(\d{1,3})(?:v\d+)?\b", title, re.I)
        if m_se:
            return f"S{int(m_se.group(1)):02d}E{int(m_se.group(2)):02d}"
        m = re.search(
            r"(?:[\[【]\s*(\d{1,3})(?:v\d+|[\s_]*(?:END|FIN))?\s*[\]】]"
            r"|\s-\s*(\d{1,3})(?:v\d+|[\s_]*(?:END|FIN))?(?=\s|[\[【(.]|$)"
            r"|第\s*(\d{1,3})(?:v\d+)?\s*[话話集](?:\s*v\d+)?"
            r"|\bEP(\d{1,3})(?:v\d+)?\b)",
            title,
            re.I,
        )
        if m:
            ep = next(g for g in m.groups() if g is not None)
            return f"S{int(def_sea):02d}E{int(ep):02d}"
        return ""

    @classmethod
    def extract_revision_version(cls, title: str) -> int:
        """
        从字幕组种子标题提取剧集修正版号：普通原版返回 1，v2 返回 2，v3 返回 3...
        """
        if not title:
            return 1
        max_ver = 1
        for m in cls._REVISION_RE.finditer(title):
            for g in m.groups():
                if g and g.isdigit():
                    max_ver = max(max_ver, int(g))
        return max_ver

    @classmethod
    def match_torrent_filter(
        cls,
        title: str,
        enclosure: str = "",
        quick_includes: list = None,
        custom_include: str = "",
        custom_exclude: str = "",
    ) -> tuple:
        title_only = title or ""

        inc_map = {p["key"]: p for p in cls.QUICK_INCLUDE_PRESETS}
        for key in (quick_includes or []):
            preset = inc_map.get(key)
            if preset and not re.search(preset["pattern"], title_only, re.I):
                return False, f"不含「{preset['label']}」"

        if custom_include:
            try:
                if not re.search(custom_include, title_only, re.I):
                    return False, f"未命中包含词：{custom_include}"
            except re.error:
                if custom_include.lower() not in title_only.lower():
                    return False, f"未命中包含词：{custom_include}"

        if custom_exclude:
            try:
                if re.search(custom_exclude, title_only, re.I):
                    return False, f"命中排除词：{custom_exclude}"
            except re.error:
                if custom_exclude.lower() in title_only.lower():
                    return False, f"命中排除词：{custom_exclude}"

        return True, "匹配通过"

    def _resolve_rss_url(self, rss_url: str, defaults: dict) -> str:
        custom_domain = (defaults or {}).get("mikan_domain") or ""
        if custom_domain and rss_url:
            try:
                parsed = urlparse(rss_url)
                custom_parsed = urlparse(custom_domain if "://" in custom_domain else f"https://{custom_domain}")
                if parsed.path and custom_parsed.netloc:
                    return parsed._replace(scheme=custom_parsed.scheme or "https", netloc=custom_parsed.netloc).geturl()
            except Exception:
                pass
        return rss_url

    def fetch_rss_items(self, sub_or_url, proxy_override=None) -> list:
        """
        拉取指定 Mikan RSS 链接中的全部真实种子条目（仅在手动点「过滤与预览」或定时下载任务触发时调用）
        """
        defaults = self.get_default_settings()
        if isinstance(sub_or_url, dict):
            raw_url = sub_or_url.get("rss_url") or ""
            sub_proxy = sub_or_url.get("proxy")
            use_proxy = defaults.get("proxy", False) if sub_proxy is None else bool(sub_proxy)
            dl_enclosures = set(sub_or_url.get("downloaded_enclosures") or [])
            dl_episodes = set(sub_or_url.get("downloaded_episodes") or [])
            ep_versions = dict(sub_or_url.get("episode_versions") or {})
            failed_enclosures = dict(sub_or_url.get("failed_enclosures") or {})
            def_season = self._safe_positive_int(sub_or_url.get("season"), 1)
        else:
            raw_url = str(sub_or_url or "").strip()
            use_proxy = defaults.get("proxy", False) if proxy_override is None else bool(proxy_override)
            dl_enclosures = set()
            dl_episodes = set()
            ep_versions = {}
            failed_enclosures = {}
            def_season = 1

        target_url = self._resolve_rss_url(raw_url, defaults)
        if not target_url:
            return []

        articles = self.rsshelper.parse_rssxml(target_url, proxy=use_proxy) or []
        if (
            articles
            and isinstance(sub_or_url, dict)
            and def_season >= 2
            and int(sub_or_url.get("total_episodes") or 0) == 0
            and not sub_or_url.get("manual_total_episodes")
            and not sub_or_url.get("disable_episode_offset")
            and str(sub_or_url.get("tmdbid") or "").isdigit()
        ):
            try:
                t_info = self.media.get_tmdb_info(mtype=MediaType.TV, tmdbid=str(sub_or_url.get("tmdbid")))
                inferred_ep = self._calc_merged_s1_season_episodes(
                    tmdb_info=t_info,
                    season_num=def_season,
                    rss_url=raw_url,
                    rss_articles=articles,
                    sample_title=sub_or_url.get("name") or "",
                    use_proxy=use_proxy,
                    disable_offset=False,
                    sub=sub_or_url,
                )
                if inferred_ep > 0:
                    sub_or_url["total_episodes"] = inferred_ep
                    if sub_or_url.get("id"):
                        with _mikan_lock:
                            subs_all = self.get_subscriptions()
                            for i_s, item_s in enumerate(subs_all):
                                if item_s.get("id") == sub_or_url["id"] and not item_s.get("manual_total_episodes"):
                                    item_s["total_episodes"] = inferred_ep
                                    subs_all[i_s] = self._normalize_item(item_s)
                                    self._save_subscriptions(subs_all)
                                    break
            except Exception:
                pass
        items = []
        for art in articles:
            title = (art.get("title") or "").strip()
            enclosure = (art.get("enclosure") or "").strip()
            if not title:
                continue
            is_recap = self.is_recap_episode(title)
            ep_key = "" if is_recap else self.extract_episode_key(title, default_season=def_season)
            if ep_key and isinstance(sub_or_url, dict):
                ep_key = self._apply_sub_smart_offset(sub_or_url, ep_key, title=title)
            rev = self.extract_revision_version(title)
            recorded_ver = 0
            if ep_key:
                recorded_ver = int(ep_versions.get(ep_key, 1 if ep_key in dl_episodes else 0))
            size_bytes = art.get("size") or 0
            size_str = StringUtils.str_filesize(size_bytes) if size_bytes else ""
            exact_dl = bool(enclosure and enclosure in dl_enclosures)
            ep_skipped = bool(not exact_dl and ep_key and recorded_ver >= rev)
            already_dl = bool(exact_dl or ep_skipped)
            fail_cnt = int(failed_enclosures.get(enclosure, 0)) if enclosure else 0
            dl_failed = bool(not already_dl and not is_recap and fail_cnt >= MAX_DOWNLOAD_RETRIES)
            items.append({
                "title": title,
                "enclosure": enclosure,
                "link": art.get("link") or "",
                "size": size_bytes,
                "size_str": size_str,
                "episode_key": ep_key,
                "revision": rev,
                "recorded_version": recorded_ver,
                "is_recap": is_recap,
                "exact_downloaded": exact_dl,
                "episode_skipped": ep_skipped,
                "already_downloaded": already_dl,
                "fail_count": fail_cnt,
                "download_failed": dl_failed,
            })
        return items

    # -------------------- 独立定时调度与下载执行 --------------------

    def reload_scheduler(self):
        self.stop_service()
        defaults = self.get_default_settings()
        all_subs = self.get_subscriptions()
        enabled_subs = [s for s in all_subs if s.get("enabled") and s.get("rss_url")]
        pending_ep_refresh = [
            s for s in all_subs
            if not s.get("manual_total_episodes")
            and s.get("tmdbid")
            and int(s.get("tmdb_ep_check_count") or 0) < MAX_TMDB_EP_CHECKS
        ]
        if not enabled_subs and not pending_ep_refresh:
            return

        self._scheduler = BackgroundScheduler(
            timezone=Config().get_timezone(),
            executors={"default": ThreadPoolExecutor(3)},
        )
        if enabled_subs:
            if defaults.get("global_interval_enable", True):
                g_min = self._safe_interval(defaults.get("global_interval"), 120)
                self._scheduler.add_job(
                    func=self.check_all_enabled,
                    trigger="interval",
                    minutes=g_min,
                    id="mikan_global_check",
                    replace_existing=True,
                )
                if log:
                    log.info(f"【Mikan】全局定时检查服务已启动（每 {g_min} 分钟，共 {len(enabled_subs)} 个订阅和下载任务）")
            else:
                for sub in enabled_subs:
                    s_min = self._safe_interval(sub.get("interval"), 120)
                    self._scheduler.add_job(
                        func=self.check_one,
                        args=[sub["id"]],
                        trigger="interval",
                        minutes=s_min,
                        id=f"mikan_sub_{sub['id']}",
                        replace_existing=True,
                    )
                if log:
                    log.info(f"【Mikan】独立间隔定时检查服务已启动（共 {len(enabled_subs)} 个订阅和下载任务）")

        if pending_ep_refresh:
            self._scheduler.add_job(
                func=self.refresh_due_tmdb_episodes_all,
                trigger="interval",
                hours=12,
                id="mikan_weekly_ep_refresh",
                replace_existing=True,
            )

        self._scheduler.start()

    def stop_service(self):
        try:
            if self._scheduler:
                self._scheduler.remove_all_jobs()
                self._scheduler.shutdown(wait=False)
                self._scheduler = None
        except Exception as e:
            ExceptionUtils.exception_traceback(e)

    def check_all_enabled(self):
        self.refresh_due_tmdb_episodes_all()
        subs = [s for s in self.get_subscriptions() if s.get("enabled") and s.get("rss_url")]
        total_dl = 0
        for s in subs:
            _, cnt, _ = self.check_one(s["id"])
            total_dl += cnt
        return total_dl

    def check_one(self, sub_id: str) -> tuple:
        """
        检查单个 Mikan 订阅并将通过过滤且未下载过的集数推送给下载器；
        若已达总集数则自动归档至 Mikan 订阅历史并移除卡片。
        """
        sub = self.get_subscription(sub_id)
        if not sub:
            return 1, 0, "未找到该订阅"
        if not sub.get("rss_url"):
            return 1, 0, "未配置 RSS 链接"

        # 先检查是否到了第 2 / 第 3 次周常总集数刷新时间
        with _mikan_lock:
            subs_now = self.get_subscriptions()
            for idx, s in enumerate(subs_now):
                if s.get("id") == sub_id and self.maybe_refresh_tmdb_episodes(s):
                    subs_now[idx] = self._normalize_item(s)
                    sub = subs_now[idx]
                    self._save_subscriptions(subs_now)
                    break

        defaults = self.get_default_settings()
        use_proxy = defaults.get("proxy", False) if sub.get("proxy") is None else bool(sub.get("proxy"))
        dl_setting = sub.get("download_setting") or defaults.get("download_setting") or ""
        save_path = sub.get("save_path") or defaults.get("save_path") or ""
        recog = sub.get("recognization") or defaults.get("recognization") or "Y"
        def_season = self._safe_positive_int(sub.get("season"), 1)

        rss_items = self.fetch_rss_items(sub)
        now_str = time.strftime("%Y-%m-%d %H:%M:%S")
        if not rss_items:
            self._touch_last_check(sub_id, now_str)
            return 0, 0, "RSS 未获取到种子数据"

        dl_enclosures = set(sub.get("downloaded_enclosures") or [])
        dl_episodes = set(sub.get("downloaded_episodes") or [])
        ep_versions = dict(sub.get("episode_versions") or {})
        for ep in dl_episodes:
            if ep not in ep_versions:
                ep_versions[ep] = 1
        failed_enclosures = dict(sub.get("failed_enclosures") or {})
        batch_episodes = set()
        downloaded_now = 0
        state_dirty = False

        # 第一遍：筛出通过过滤的候选条目，并找出每一集的最高修订版本（如同时有 05 与 05v2 时，锁定最高版 v2，跳过原版）
        matched_candidates = []
        best_rev_by_ep = {}
        for item in rss_items:
            title = item["title"]
            enclosure = item["enclosure"]
            ep_key = item["episode_key"]
            rev = int(item.get("revision") or 1)
            if not enclosure:
                continue
            if item.get("is_recap") or self.is_recap_episode(title):
                continue
            recorded_ver = int(ep_versions.get(ep_key, 0)) if ep_key else 0
            if item.get("already_downloaded") or enclosure in dl_enclosures or (ep_key and recorded_ver >= rev):
                continue

            matched, _ = self.match_torrent_filter(
                title=title,
                enclosure=enclosure,
                quick_includes=sub.get("quick_includes") or [],
                custom_include=sub.get("custom_include", ""),
                custom_exclude=sub.get("custom_exclude", ""),
            )
            if not matched:
                continue

            if ep_key:
                best_rev_by_ep[ep_key] = max(best_rev_by_ep.get(ep_key, 1), rev)
            matched_candidates.append(item)

        # 按版本从高到低优先处理（同版本保持原 RSS 顺序），确保同集多条时优先下载最高版本
        matched_candidates.sort(key=lambda x: -int(x.get("revision") or 1))

        for item in matched_candidates:
            title = item["title"]
            enclosure = item["enclosure"]
            ep_key = item["episode_key"]
            rev = int(item.get("revision") or 1)

            if enclosure in dl_enclosures:
                continue
            if int(failed_enclosures.get(enclosure, 0)) >= MAX_DOWNLOAD_RETRIES:
                continue
            if ep_key:
                if ep_key in batch_episodes:
                    continue
                if int(ep_versions.get(ep_key, 0)) >= rev:
                    continue
                if rev < best_rev_by_ep.get(ep_key, 1):
                    continue

            try:
                media_info = None
                if recog == "Y":
                    if sub.get("tmdbid") and str(sub.get("tmdbid")).isdigit():
                        tmdb_info = self.media.get_tmdb_info(mtype=MediaType.TV, tmdbid=str(sub.get("tmdbid")))
                        if tmdb_info and tmdb_info.get("id"):
                            media_info = MetaInfo(title=title, mtype=MediaType.TV)
                            media_info.set_tmdb_info(tmdb_info)
                            if media_info.begin_season is None:
                                media_info.begin_season = def_season
                    if not media_info:
                        media_info = self.media.get_media_info(title=title, mtype=MediaType.TV)
                        if not media_info or not getattr(media_info, "tmdb_info", None):
                            media_info = MetaInfo(title=title, mtype=MediaType.TV)
                else:
                    media_info = MetaInfo(title=title, mtype=MediaType.TV)

                if not ep_key and media_info and media_info.begin_episode is not None:
                    sea = media_info.begin_season if media_info.begin_season is not None else def_season
                    ep_key = f"S{int(sea):02d}E{int(media_info.begin_episode):02d}"
                    ep_key = self._apply_sub_smart_offset(sub, ep_key, title=title)
                    if ep_key in batch_episodes or int(ep_versions.get(ep_key, 0)) >= rev:
                        continue
                if ep_key and media_info:
                    m_se_push = re.match(r"^S(\d+)E(\d+)", ep_key, re.I)
                    if m_se_push:
                        media_info.begin_season = int(m_se_push.group(1))
                        media_info.end_season = None
                        media_info.total_seasons = 1
                        media_info.begin_episode = int(m_se_push.group(2))
                        media_info.end_episode = None
                        media_info.total_episodes = 1

                media_info.set_torrent_info(
                    size=item.get("size") or 0,
                    page_url=item.get("link") or "",
                    site=f"Mikan-{sub.get('subgroup_name') or sub.get('name')}",
                    enclosure=enclosure,
                )
                _, ret, ret_msg = self.downloader.download(
                    media_info=media_info,
                    download_dir=save_path,
                    download_setting=dl_setting,
                    in_from=SearchType.USERRSS,
                    proxy=use_proxy,
                )
                if ret:
                    dl_enclosures.add(enclosure)
                    if enclosure in failed_enclosures:
                        failed_enclosures.pop(enclosure, None)
                    if ep_key:
                        dl_episodes.add(ep_key)
                        ep_versions[ep_key] = max(int(ep_versions.get(ep_key, 0)), rev)
                        batch_episodes.add(ep_key)
                    downloaded_now += 1
                    state_dirty = True
                    try:
                        self.rsshelper.insert_rss_torrents(media_info)
                    except Exception:
                        pass
                    if log:
                        ver_tip = f" (v{rev}修正版)" if rev > 1 else ""
                        log.info(f"【Mikan】成功推送下载{ver_tip}：{title}")
                else:
                    cur_fail = int(failed_enclosures.get(enclosure, 0)) + 1
                    failed_enclosures[enclosure] = cur_fail
                    state_dirty = True
                    if log:
                        stop_tip = "（已连续失败满 3 次，后续停止自动重试）" if cur_fail >= MAX_DOWNLOAD_RETRIES else ""
                        log.warn(f"【Mikan】推送下载失败 ({cur_fail}/{MAX_DOWNLOAD_RETRIES}){stop_tip} {title}：{ret_msg}")
            except Exception as e:
                cur_fail = int(failed_enclosures.get(enclosure, 0)) + 1
                failed_enclosures[enclosure] = cur_fail
                state_dirty = True
                ExceptionUtils.exception_traceback(e)

        with _mikan_lock:
            subs = self.get_subscriptions()
            for idx, s in enumerate(subs):
                if s.get("id") == sub_id:
                    s["downloaded_enclosures"] = list(dl_enclosures)[-500:]
                    s["downloaded_episodes"] = sorted(dl_episodes)
                    s["episode_versions"] = ep_versions
                    s["failed_enclosures"] = failed_enclosures
                    s["download_count"] = int(s.get("download_count") or 0) + downloaded_now
                    s["last_check"] = now_str
                    subs[idx] = self._normalize_item(s)
                    break
            self._save_subscriptions(subs)

        completed = self._check_and_archive_if_completed(sub_id)
        if completed:
            self.reload_scheduler()
            return 0, downloaded_now, f"检查完成，新增下载 {downloaded_now} 集，已满集自动归档至订阅历史"

        return 0, downloaded_now, f"检查完成，新增下载 {downloaded_now} 集"

    def download_single_item(
        self,
        sub_id: str,
        title: str,
        enclosure: str,
        link: str = "",
        size: int = 0,
        episode_key: str = "",
    ) -> tuple:
        """
        在「过滤规则与 RSS 实时命中预览」中点击单行「下载」按钮时立即推送该条种子下载，并同步更新为「已下载」
        返回: (code, msg, updated_sub, archived_bool)
        """
        sid = str(sub_id or "").strip()
        enc = str(enclosure or "").strip()
        raw_title = str(title or "").strip()
        if not sid:
            return 1, "请先保存该订阅后再下载", None, False
        if not enc:
            return 1, "该条目缺少种子下载链接", None, False

        sub = self.get_subscription(sid)
        if not sub:
            return 1, "未找到该 Mikan 订阅", None, False

        defaults = self.get_default_settings()
        use_proxy = defaults.get("proxy", False) if sub.get("proxy") is None else bool(sub.get("proxy"))
        dl_setting = sub.get("download_setting") or defaults.get("download_setting") or ""
        save_path = sub.get("save_path") or defaults.get("save_path") or ""
        recog = sub.get("recognization") or defaults.get("recognization") or "Y"
        def_season = self._safe_positive_int(sub.get("season"), 1)

        is_recap = self.is_recap_episode(raw_title)
        ep_key = str(episode_key or "").strip().upper()
        if not ep_key and not is_recap:
            ep_key = self.extract_episode_key(raw_title, default_season=def_season)
            if ep_key:
                ep_key = self._apply_sub_smart_offset(sub, ep_key, title=raw_title)
        rev = self.extract_revision_version(raw_title)

        try:
            media_info = None
            if recog == "Y":
                if sub.get("tmdbid") and str(sub.get("tmdbid")).isdigit():
                    tmdb_info = self.media.get_tmdb_info(mtype=MediaType.TV, tmdbid=str(sub.get("tmdbid")))
                    if tmdb_info and tmdb_info.get("id"):
                        media_info = MetaInfo(title=raw_title, mtype=MediaType.TV)
                        media_info.set_tmdb_info(tmdb_info)
                        if media_info.begin_season is None:
                            media_info.begin_season = def_season
                if not media_info:
                    media_info = self.media.get_media_info(title=raw_title, mtype=MediaType.TV)
                    if not media_info or not getattr(media_info, "tmdb_info", None):
                        media_info = MetaInfo(title=raw_title, mtype=MediaType.TV)
            else:
                media_info = MetaInfo(title=raw_title, mtype=MediaType.TV)

            if ep_key:
                m_se = re.match(r"^S(\d+)E(\d+)", ep_key, re.I)
                if m_se:
                    media_info.begin_season = int(m_se.group(1))
                    media_info.end_season = None
                    media_info.total_seasons = 1
                    media_info.begin_episode = int(m_se.group(2))
                    media_info.end_episode = None
                    media_info.total_episodes = 1

            media_info.set_torrent_info(
                size=self._safe_nonneg_int(size, 0),
                page_url=str(link or ""),
                site=f"Mikan-{sub.get('subgroup_name') or sub.get('name')}",
                enclosure=enc,
            )
            _, ret, ret_msg = self.downloader.download(
                media_info=media_info,
                download_dir=save_path,
                download_setting=dl_setting,
                in_from=SearchType.USERRSS,
                proxy=use_proxy,
            )
        except Exception as e:
            ExceptionUtils.exception_traceback(e)
            ret = False
            ret_msg = str(e)

        now_str = time.strftime("%Y-%m-%d %H:%M:%S")
        updated_sub = None
        with _mikan_lock:
            subs = self.get_subscriptions()
            for idx, s in enumerate(subs):
                if s.get("id") == sid:
                    dl_encs = list(s.get("downloaded_enclosures") or [])
                    dl_eps = set(s.get("downloaded_episodes") or [])
                    ep_vers = dict(s.get("episode_versions") or {})
                    failed_map = dict(s.get("failed_enclosures") or {})
                    if ret:
                        if enc not in dl_encs:
                            dl_encs.append(enc)
                        failed_map.pop(enc, None)
                        if ep_key and not is_recap:
                            dl_eps.add(ep_key)
                            ep_vers[ep_key] = max(int(ep_vers.get(ep_key, 0)), rev)
                        s["download_count"] = int(s.get("download_count") or 0) + 1
                    else:
                        failed_map[enc] = int(failed_map.get(enc, 0)) + 1
                    s["downloaded_enclosures"] = dl_encs[-500:]
                    s["downloaded_episodes"] = sorted(dl_eps)
                    s["episode_versions"] = ep_vers
                    s["failed_enclosures"] = failed_map
                    s["last_check"] = now_str
                    subs[idx] = self._normalize_item(s)
                    updated_sub = subs[idx]
                    break
            self._save_subscriptions(subs)

        if not ret:
            return 1, f"推送下载失败：{ret_msg}", updated_sub, False

        try:
            self.rsshelper.insert_rss_torrents(media_info)
        except Exception:
            pass
        archived = self._check_and_archive_if_completed(sid)
        if archived:
            self.reload_scheduler()
            return 0, f"已推送下载，且该番剧已满集自动归档至订阅历史", updated_sub, True
        return 0, f"已推送下载：{raw_title}", updated_sub, False

    def _touch_last_check(self, sub_id: str, now_str: str):
        with _mikan_lock:
            subs = self.get_subscriptions()
            for s in subs:
                if s.get("id") == sub_id:
                    s["last_check"] = now_str
                    break
            self._save_subscriptions(subs)

    # -------------------- 油猴脚本生成器 --------------------

    @staticmethod
    def build_userscript(server_url, api_key) -> str:
        base_url = str(server_url if server_url is not None else "").strip().rstrip("/")
        key_str = str(api_key if api_key is not None else "").strip()
        return f"""// ==UserScript==
// @name         NAStool - Mikan 蜜柑一键订阅助手
// @namespace    https://github.com/feimao999/nas-tools-new
// @version      1.1.1
// @description  在蜜柑计划（mikanani.me / mikanime.tv）每个字幕组旁添加 [+ NAStool] 按钮，一键发送字幕组 RSS 到 NAStool Mikan 订阅
// @match        https://mikanani.me/*
// @match        https://*.mikanani.me/*
// @match        https://mikanime.tv/*
// @match        https://*.mikanime.tv/*
// @grant        GM_xmlhttpRequest
// @connect      *
// @run-at       document-end
// ==/UserScript==

(function () {{
  'use strict';

  const NASTOOL_URL = {repr(base_url)};
  const NASTOOL_API_KEY = {repr(key_str)};

  function showToast(msg, level = 'ok') {{
    const bgMap = {{ ok: '#2fb344', warn: '#f59f00', err: '#d63939' }};
    const bgColor = level === true ? bgMap.ok : (level === false ? bgMap.err : (bgMap[level] || bgMap.ok));
    const el = document.createElement('div');
    el.textContent = msg;
    Object.assign(el.style, {{
      position: 'fixed',
      top: '20px',
      right: '20px',
      zIndex: '999999',
      padding: '10px 16px',
      borderRadius: '8px',
      color: '#fff',
      fontSize: '13px',
      fontWeight: '600',
      boxShadow: '0 4px 14px rgba(0,0,0,0.25)',
      backgroundColor: bgColor,
      transition: 'opacity 0.3s ease'
    }});
    document.body.appendChild(el);
    setTimeout(() => {{ el.style.opacity = '0'; setTimeout(() => el.remove(), 350); }}, 2800);
  }}

  function extractPosterFromStyle(el) {{
    if (!el) return '';
    const bg = el.style?.backgroundImage || window.getComputedStyle(el).backgroundImage || '';
    const m = bg.match(/url\\(["']?([^"')]+)["']?\\)/i);
    if (m && m[1]) {{
      try {{ return new URL(m[1].split('?')[0], location.origin).href; }} catch (e) {{ return m[1]; }}
    }}
    const img = el.querySelector?.('img');
    if (img && (img.dataset?.src || img.src)) {{
      try {{ return new URL((img.dataset.src || img.src).split('?')[0], location.origin).href; }} catch (e) {{}}
    }}
    return '';
  }}

  function collectContext(rssAnchor) {{
    const rssUrl = new URL(rssAnchor.getAttribute('href'), location.origin).href;
    const u = new URL(rssUrl);
    const bangumiId = u.searchParams.get('bangumiId') || u.searchParams.get('bangumiid') || '';
    const subgroupId = u.searchParams.get('subgroupid') || u.searchParams.get('subgroupId') || '';

    let subgroupName = '';
    const container = rssAnchor.closest('.subgroup-text, .table-header, div, li, td, p');
    if (container) {{
      const sgLink = container.querySelector('a[href*="/Home/PublishGroup/"]');
      if (sgLink && sgLink.textContent.trim()) {{
        subgroupName = sgLink.textContent.trim();
      }} else {{
        const clone = container.cloneNode(true);
        clone.querySelectorAll('a, button, span.nastool-mikan-btn').forEach(n => n.remove());
        const raw = clone.textContent.replace(/[\\[\\]【】]/g, '').trim();
        if (raw && raw.length < 40) subgroupName = raw;
      }}
    }}
    if (!subgroupName && subgroupId) {{
      const tab = document.querySelector(`.subgroup-name[data-anchor*="${{subgroupId}}"], a[data-anchor*="${{subgroupId}}"]`);
      if (tab) subgroupName = tab.textContent.trim();
    }}

    let animeName = '';
    let posterUrl = '';
    let bangumiUrl = bangumiId ? `${{location.origin}}/Home/Bangumi/${{bangumiId}}` : location.href;

    const detailTitle = document.querySelector('.bangumi-title');
    if (detailTitle) {{
      const cloneT = detailTitle.cloneNode(true);
      cloneT.querySelectorAll('a').forEach(a => a.remove());
      animeName = cloneT.textContent.trim() || detailTitle.textContent.trim();
      posterUrl = extractPosterFromStyle(document.querySelector('.bangumi-poster'));
    }} else {{
      const expandBox = rssAnchor.closest('.an-res-row-frame, .js-expand_bangumi');
      if (expandBox) {{
        const titleEl = expandBox.querySelector('.an-text, a[href*="/Home/Bangumi/"]');
        if (titleEl) animeName = titleEl.getAttribute('title') || titleEl.textContent.trim();
      }}
      if (bangumiId) {{
        const li = document.querySelector(`li [data-bangumiid="${{bangumiId}}"]`)?.closest('li')
                || document.querySelector(`a[href="/Home/Bangumi/${{bangumiId}}"]`)?.closest('li');
        if (li) {{
          if (!animeName) {{
            const t = li.querySelector('.an-text');
            if (t) animeName = t.getAttribute('title') || t.textContent.trim();
          }}
          posterUrl = extractPosterFromStyle(li.querySelector('span[data-src], .b-lazy, img'));
          const dataSrc = li.querySelector('[data-src]')?.getAttribute('data-src');
          if (!posterUrl && dataSrc) {{
            posterUrl = new URL(dataSrc.split('?')[0], location.origin).href;
          }}
        }}
      }}
    }}

    return {{
      rss_url: rssUrl,
      bangumi_id: bangumiId,
      subgroup_id: subgroupId,
      name: animeName,
      subgroup_name: subgroupName,
      poster: posterUrl,
      bangumi_url: bangumiUrl
    }};
  }}

  function injectButtons() {{
    const links = document.querySelectorAll('a[href*="/RSS/Bangumi?"]');
    links.forEach(a => {{
      if (a.dataset.nastoolInjected === '1') return;
      a.dataset.nastoolInjected = '1';

      const btn = document.createElement('a');
      btn.href = 'javascript:void(0)';
      btn.className = 'nastool-mikan-btn';
      btn.textContent = '+ NAStool';
      Object.assign(btn.style, {{
        display: 'inline-block',
        marginLeft: '8px',
        padding: '2px 8px',
        fontSize: '12px',
        lineHeight: '18px',
        borderRadius: '4px',
        backgroundColor: '#206bc4',
        color: '#ffffff',
        textDecoration: 'none',
        fontWeight: '600',
        cursor: 'pointer',
        verticalAlign: 'middle'
      }});

      btn.addEventListener('click', (e) => {{
        e.preventDefault();
        e.stopPropagation();
        const payload = collectContext(a);
        const origText = btn.textContent;
        btn.textContent = '发送中...';
        btn.style.opacity = '0.7';

        GM_xmlhttpRequest({{
          method: 'POST',
          url: `${{NASTOOL_URL}}/api/v1/mikan/subscribe?apikey=${{encodeURIComponent(NASTOOL_API_KEY)}}`,
          headers: {{ 'Content-Type': 'application/json' }},
          data: JSON.stringify(payload),
          timeout: 25000,
          onload: function (res) {{
            btn.style.opacity = '1';
            try {{
              const data = JSON.parse(res.responseText || '{{}}');
              if (res.status === 200 && data.code === 0) {{
                if (data.duplicate) {{
                  btn.textContent = '✓ 已在订阅';
                  btn.style.backgroundColor = '#f59f00';
                  showToast(data.message || data.msg || '该番剧已在订阅中，无需重复添加', 'warn');
                }} else {{
                  btn.textContent = '✓ 已订阅';
                  btn.style.backgroundColor = '#2fb344';
                  showToast(data.message || data.msg || '已同步到 NAStool Mikan 订阅', 'ok');
                }}
              }} else {{
                btn.textContent = origText;
                showToast('添加失败：' + (data.message || data.msg || res.statusText), false);
              }}
            }} catch (err) {{
              btn.textContent = origText;
              showToast('解析响应失败：HTTP ' + res.status, false);
            }}
          }},
          onerror: function () {{
            btn.style.opacity = '1';
            btn.textContent = origText;
            showToast('无法连接 NAStool：请检查地址 ' + NASTOOL_URL, false);
          }},
          ontimeout: function () {{
            btn.style.opacity = '1';
            btn.textContent = origText;
            showToast('连接 NAStool 超时', false);
          }}
        }});
      }});

      a.insertAdjacentElement('afterend', btn);
    }});
  }}

  injectButtons();
  const obs = new MutationObserver(() => injectButtons());
  obs.observe(document.body, {{ childList: true, subtree: true }});
}})();
"""

    # -------------------- 辅助类型转换 --------------------

    @staticmethod
    def _to_bool(val) -> bool:
        if isinstance(val, bool):
            return val
        if isinstance(val, (int, float)):
            return val != 0
        return str(val or "").strip().lower() in ("1", "true", "yes", "y", "on")

    @staticmethod
    def _safe_interval(val, default=120) -> int:
        try:
            n = int(float(str(val).strip()))
            return max(5, n) if n > 0 else default
        except Exception:
            return default

    @staticmethod
    def _safe_positive_int(val, default=1) -> int:
        try:
            n = int(float(str(val).replace("S", "").replace("s", "").strip()))
            return n if n > 0 else default
        except Exception:
            return default

    @staticmethod
    def _safe_nonneg_int(val, default=0) -> int:
        try:
            n = int(float(str(val).strip()))
            return n if n >= 0 else default
        except Exception:
            return default
