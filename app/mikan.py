import re
import time
import uuid
from threading import Lock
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


@singleton
class MikanManager:
    """
    独立的 Mikan（蜜柑计划）订阅管理与定时追更下载引擎
    拥有独立调度器与数据存储，完全不干扰「自定义订阅」或「电视剧订阅」
    """

    QUICK_INCLUDE_PRESETS = [
        {"key": "chs_jpn", "label": "简日双语", "pattern": r"简日|简中双语|JPSC|CHS[&_+\-\s]?JPN|JPN[&_+\-\s]?CHS"},
        {"key": "chs", "label": "简体/简中", "pattern": r"简体|简中|简日|\bCHS\b|\bGB\b|\bJPSC\b"},
        {"key": "chs_cht", "label": "简繁双语", "pattern": r"简繁|双语字幕|CHS[&_+\-\s]?CHT|CHT[&_+\-\s]?CHS"},
        {"key": "cht", "label": "繁体/繁日", "pattern": r"繁体|繁中|繁日|\bCHT\b|\bBIG5\b|\bJPTC\b"},
        {"key": "soft_sub", "label": "内封", "pattern": r"内封|软字幕"},
        {"key": "hard_sub", "label": "内嵌", "pattern": r"内嵌|硬字幕"},
        {"key": "1080p", "label": "1080P", "pattern": r"1080[pi]|1920[x×]1080|\bFHD\b"},
        {"key": "2160p", "label": "4K/2160P", "pattern": r"2160p|\b4K\b|3840[x×]2160|\bUHD\b"},
    ]

    QUICK_EXCLUDE_PRESETS = [
        {"key": "no_cht_only", "label": "排除纯繁体", "pattern": "__NO_CHT_ONLY__"},
        {"key": "no_720p", "label": "排除720P/低清", "pattern": r"720p|480p|576p|1280[x×]720"},
        {"key": "no_archive", "label": "排除外挂压缩包", "pattern": r"\.(zip|rar|7z)\b|外挂字幕"},
    ]

    DEFAULT_SETTINGS = {
        "default_enable_download": False,
        "global_interval_enable": True,
        "global_interval": 120,
        "default_interval": 120,
        "download_setting": "",
        "save_path": "",
        "proxy": False,
        "recognization": "Y",
        "mikan_domain": "",
    }

    _scheduler = None

    def __init__(self):
        self.systemconfig = SystemConfig()
        self.rsshelper = RssHelper()
        self.media = Media()
        self.downloader = Downloader()
        self.reload_scheduler()

    # -------------------- 配置与数据读写 --------------------

    def get_default_settings(self) -> dict:
        saved = self.systemconfig.get(SystemConfigKey.MikanDefaultSetting)
        merged = dict(self.DEFAULT_SETTINGS)
        if isinstance(saved, dict):
            merged.update(saved)
        merged["default_enable_download"] = bool(merged.get("default_enable_download", False))
        merged["global_interval_enable"] = bool(merged.get("global_interval_enable", True))
        merged["proxy"] = bool(merged.get("proxy", False))
        merged["global_interval"] = self._safe_interval(merged.get("global_interval"), 120)
        merged["default_interval"] = self._safe_interval(merged.get("default_interval"), 120)
        merged["recognization"] = "N" if str(merged.get("recognization", "Y")).upper() == "N" else "Y"
        merged["mikan_domain"] = str(merged.get("mikan_domain") or "").strip().rstrip("/")
        return merged

    def save_default_settings(self, data: dict) -> dict:
        current = self.get_default_settings()
        if isinstance(data, dict):
            if "default_enable_download" in data:
                current["default_enable_download"] = self._to_bool(data.get("default_enable_download"))
            if "global_interval_enable" in data:
                current["global_interval_enable"] = self._to_bool(data.get("global_interval_enable"))
            if "global_interval" in data:
                current["global_interval"] = self._safe_interval(data.get("global_interval"), 120)
            if "default_interval" in data:
                current["default_interval"] = self._safe_interval(data.get("default_interval"), 120)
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

    def _save_subscriptions(self, items: list):
        self.systemconfig.set(SystemConfigKey.MikanSubscriptions, items)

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
        return {
            "id": sub_id,
            "bangumi_id": bangumi_id,
            "subgroup_id": subgroup_id,
            "name": str(item.get("name") or "未命名番剧").strip(),
            "subgroup_name": str(item.get("subgroup_name") or "").strip(),
            "rss_url": rss_url,
            "bangumi_url": bangumi_url,
            "poster": str(item.get("poster") or "").strip(),
            "enabled": bool(item.get("enabled", False)),
            "interval": cls._safe_interval(item.get("interval"), 120),
            "format_filter": str(item.get("format_filter") or "").strip().lower(),
            "quick_includes": list(item.get("quick_includes") or []),
            "quick_excludes": list(item.get("quick_excludes") or []),
            "custom_include": str(item.get("custom_include") or "").strip(),
            "custom_exclude": str(item.get("custom_exclude") or "").strip(),
            "download_setting": str(item.get("download_setting") or "").strip(),
            "save_path": str(item.get("save_path") or "").strip(),
            "proxy": item.get("proxy", None),
            "recognization": str(item.get("recognization") or "").strip().upper(),
            "downloaded_enclosures": list(item.get("downloaded_enclosures") or []),
            "downloaded_episodes": list(item.get("downloaded_episodes") or []),
            "download_count": int(item.get("download_count") or 0),
            "last_check": str(item.get("last_check") or ""),
            "created_at": str(item.get("created_at") or time.strftime("%Y-%m-%d %H:%M:%S")),
        }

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
        """
        当手动只填了 RSS 链接而未提供海报/标题时，尝试从 RSS 标题或蜜柑详情页补全番剧名与海报
        """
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
        若同一个 bangumi_id 已存在，则更新其字幕组与 RSS 链接（保留原有过滤配置与已下载集数去重记录）
        """
        rss_url = str(payload.get("rss_url") or "").strip()
        if not rss_url:
            return 1, "RSS 链接不能为空", None

        defaults = self.get_default_settings()
        bg_id, sg_id = self.parse_mikan_ids(rss_url)
        bangumi_id = str(payload.get("bangumi_id") or bg_id or "").strip()
        subgroup_id = str(payload.get("subgroup_id") or sg_id or "").strip()
        name = str(payload.get("name") or "").strip()
        subgroup_name = str(payload.get("subgroup_name") or "").strip()
        poster = str(payload.get("poster") or "").strip()
        bangumi_url = str(payload.get("bangumi_url") or "").strip()

        if poster and poster.startswith("/"):
            parsed = urlparse(rss_url)
            if parsed.scheme and parsed.netloc:
                poster = f"{parsed.scheme}://{parsed.netloc}{poster}"

        if not name or not poster:
            fetched = self.fetch_mikan_page_meta(rss_url, use_proxy=defaults.get("proxy", False))
            if not name:
                name = fetched.get("name") or "未命名番剧"
            if not poster:
                poster = fetched.get("poster") or ""
            if not bangumi_url:
                bangumi_url = fetched.get("bangumi_url") or ""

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

            now_str = time.strftime("%Y-%m-%d %H:%M:%S")
            if existing_idx is not None:
                target = subs[existing_idx]
                target["rss_url"] = rss_url
                if bangumi_id:
                    target["bangumi_id"] = bangumi_id
                if subgroup_id:
                    target["subgroup_id"] = subgroup_id
                if name and name != "未命名番剧":
                    target["name"] = name
                if subgroup_name:
                    target["subgroup_name"] = subgroup_name
                if poster:
                    target["poster"] = poster
                if bangumi_url:
                    target["bangumi_url"] = bangumi_url
                subs[existing_idx] = self._normalize_item(target)
                saved_item = subs[existing_idx]
                action_msg = f"已更新订阅：《{saved_item['name']}》"
            else:
                enabled_init = (
                    self._to_bool(payload["enabled"])
                    if "enabled" in payload and payload["enabled"] is not None
                    else bool(defaults.get("default_enable_download", False))
                )
                new_item = self._normalize_item({
                    "bangumi_id": bangumi_id,
                    "subgroup_id": subgroup_id,
                    "name": name,
                    "subgroup_name": subgroup_name,
                    "rss_url": rss_url,
                    "bangumi_url": bangumi_url,
                    "poster": poster,
                    "enabled": enabled_init,
                    "interval": defaults.get("default_interval", 120),
                    "created_at": now_str,
                })
                subs.insert(0, new_item)
                saved_item = new_item
                action_msg = f"已添加订阅：《{saved_item['name']}》"

            self._save_subscriptions(subs)

        self.reload_scheduler()
        if saved_item.get("enabled"):
            # 若默认开启下载，后台异步或立即检查一次
            try:
                self.check_one(saved_item["id"])
            except Exception as e:
                ExceptionUtils.exception_traceback(e)
        return 0, action_msg, saved_item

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
            for str_field in ("name", "subgroup_name", "rss_url", "poster", "bangumi_url",
                              "custom_include", "custom_exclude", "download_setting", "save_path"):
                if str_field in data and data[str_field] is not None:
                    cur[str_field] = str(data[str_field]).strip()
            if "format_filter" in data:
                fmt = str(data.get("format_filter") or "").strip().lower()
                cur["format_filter"] = fmt if fmt in ("mkv", "mp4") else ""
            if "quick_includes" in data:
                qi = data.get("quick_includes") or []
                if isinstance(qi, str):
                    qi = [x.strip() for x in qi.split(",") if x.strip()]
                cur["quick_includes"] = list(qi)
            if "quick_excludes" in data:
                qe = data.get("quick_excludes") or []
                if isinstance(qe, str):
                    qe = [x.strip() for x in qe.split(",") if x.strip()]
                cur["quick_excludes"] = list(qe)
            if "enabled" in data:
                cur["enabled"] = self._to_bool(data.get("enabled"))
            if "interval" in data:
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
                self.reload_scheduler()
                return 0, f"已批量删除 {len(id_set)} 项订阅"
            for s in subs:
                if s.get("id") in id_set:
                    if action == "enable":
                        s["enabled"] = True
                    elif action == "disable":
                        s["enabled"] = False
                    elif action == "run":
                        run_ids.append(s.get("id"))
                    elif action == "clear_history":
                        s["downloaded_enclosures"] = []
                        s["downloaded_episodes"] = []
                        s["download_count"] = 0
            if action != "run":
                self._save_subscriptions(subs)

        if action in ("enable", "disable"):
            self.reload_scheduler()
            return 0, "批量更新状态成功"
        if action == "clear_history":
            return 0, "已清空选中项的已下载集数记录"
        if action == "run":
            total_dl = 0
            for sid in run_ids:
                _, dl_cnt, _ = self.check_one(sid)
                total_dl += dl_cnt
            return 0, f"执行完成，本次共推送下载 {total_dl} 个种子"
        return 1, f"未知操作：{action}"

    # -------------------- 过滤匹配与同集去重逻辑 --------------------

    @classmethod
    def extract_episode_key(cls, title: str) -> str:
        """
        从种子标题中提取统一的季集唯一键（如 S01E09），用于保证同一张订阅卡绝不重复下载同一集
        """
        if not title:
            return ""
        try:
            meta = MetaInfo(title=title)
            if meta and meta.begin_episode is not None:
                sea = meta.begin_season if meta.begin_season is not None else 1
                if meta.end_episode and meta.end_episode != meta.begin_episode:
                    return f"S{int(sea):02d}E{int(meta.begin_episode):02d}-E{int(meta.end_episode):02d}"
                return f"S{int(sea):02d}E{int(meta.begin_episode):02d}"
        except Exception:
            pass
        # 正则兜底：匹配常见的 S01E09、[09]/[09v2]、【09】、- 09/- 09v2、第09话、EP09
        m_se = re.search(r"\bS(\d{1,2})E(\d{1,3})(?:v\d+)?\b", title, re.I)
        if m_se:
            return f"S{int(m_se.group(1)):02d}E{int(m_se.group(2)):02d}"
        m = re.search(
            r"(?:[\[【]\s*(\d{1,3})(?:v\d+|[\s_]*(?:END|FIN))?\s*[\]】]"
            r"|\s-\s*(\d{1,3})(?:v\d+|[\s_]*(?:END|FIN))?(?=\s|[\[【(.]|$)"
            r"|第\s*(\d{1,3})(?:v\d+)?\s*[话話集]"
            r"|\bEP(\d{1,3})(?:v\d+)?\b)",
            title,
            re.I,
        )
        if m:
            ep = next(g for g in m.groups() if g is not None)
            return f"S01E{int(ep):02d}"
        return ""

    @classmethod
    def match_torrent_filter(
        cls,
        title: str,
        enclosure: str = "",
        format_filter: str = "",
        quick_includes: list = None,
        quick_excludes: list = None,
        custom_include: str = "",
        custom_exclude: str = "",
    ) -> tuple:
        """
        判断单个种子是否通过 Mikan 过滤条件
        :return: (matched: bool, reason: str)
        """
        text = f"{title or ''} {enclosure or ''}".strip()
        title_only = title or ""
        fmt = (format_filter or "").strip().lower()
        if fmt == "mkv":
            if not re.search(r"(\.mkv\b|\bmkv\b)", text, re.I):
                return False, "非 MKV 格式"
        elif fmt == "mp4":
            if not re.search(r"(\.mp4\b|\bmp4\b)", text, re.I):
                return False, "非 MP4 格式"

        inc_map = {p["key"]: p for p in cls.QUICK_INCLUDE_PRESETS}
        for key in (quick_includes or []):
            preset = inc_map.get(key)
            if preset and not re.search(preset["pattern"], title_only, re.I):
                return False, f"不含「{preset['label']}」"

        exc_map = {p["key"]: p for p in cls.QUICK_EXCLUDE_PRESETS}
        for key in (quick_excludes or []):
            preset = exc_map.get(key)
            if not preset:
                continue
            if key == "no_cht_only":
                has_cht = bool(re.search(r"繁体|繁中|繁日|\bCHT\b|\bBIG5\b|\bJPTC\b", title_only, re.I))
                has_chs = bool(re.search(r"简体|简中|简日|简繁|\bCHS\b|\bGB\b|\bJPSC\b", title_only, re.I))
                if has_cht and not has_chs:
                    return False, "排除纯繁体"
            elif re.search(preset["pattern"], text, re.I):
                return False, preset["label"]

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
        else:
            raw_url = str(sub_or_url or "").strip()
            use_proxy = defaults.get("proxy", False) if proxy_override is None else bool(proxy_override)
            dl_enclosures = set()
            dl_episodes = set()

        target_url = self._resolve_rss_url(raw_url, defaults)
        if not target_url:
            return []

        articles = self.rsshelper.parse_rssxml(target_url, proxy=use_proxy) or []
        items = []
        for art in articles:
            title = (art.get("title") or "").strip()
            enclosure = (art.get("enclosure") or "").strip()
            if not title:
                continue
            ep_key = self.extract_episode_key(title)
            size_bytes = art.get("size") or 0
            size_str = StringUtils.str_filesize(size_bytes) if size_bytes else ""
            already_dl = bool(
                (enclosure and (enclosure in dl_enclosures or self.rsshelper.is_rssd_by_enclosure(enclosure)))
                or (ep_key and ep_key in dl_episodes)
            )
            items.append({
                "title": title,
                "enclosure": enclosure,
                "link": art.get("link") or "",
                "size": size_bytes,
                "size_str": size_str,
                "episode_key": ep_key,
                "already_downloaded": already_dl,
            })
        return items

    # -------------------- 独立定时调度与下载执行 --------------------

    def reload_scheduler(self):
        self.stop_service()
        defaults = self.get_default_settings()
        subs = [s for s in self.get_subscriptions() if s.get("enabled") and s.get("rss_url")]
        if not subs:
            return

        self._scheduler = BackgroundScheduler(
            timezone=Config().get_timezone(),
            executors={"default": ThreadPoolExecutor(3)},
        )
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
                log.info(f"【Mikan】全局定时检查服务已启动（每 {g_min} 分钟，共 {len(subs)} 个启用订阅）")
        else:
            for sub in subs:
                s_min = self._safe_interval(sub.get("interval") or defaults.get("default_interval"), 120)
                self._scheduler.add_job(
                    func=self.check_one,
                    args=[sub["id"]],
                    trigger="interval",
                    minutes=s_min,
                    id=f"mikan_sub_{sub['id']}",
                    replace_existing=True,
                )
            if log:
                log.info(f"【Mikan】独立间隔定时检查服务已启动（共 {len(subs)} 个启用订阅）")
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
        subs = [s for s in self.get_subscriptions() if s.get("enabled") and s.get("rss_url")]
        total_dl = 0
        for s in subs:
            _, cnt, _ = self.check_one(s["id"])
            total_dl += cnt
        return total_dl

    def check_one(self, sub_id: str) -> tuple:
        """
        检查单个 Mikan 订阅并将通过过滤且未下载过的集数推送给下载器
        :return: (code, downloaded_count, msg)
        """
        sub = self.get_subscription(sub_id)
        if not sub:
            return 1, 0, "未找到该订阅"
        if not sub.get("rss_url"):
            return 1, 0, "未配置 RSS 链接"

        defaults = self.get_default_settings()
        use_proxy = defaults.get("proxy", False) if sub.get("proxy") is None else bool(sub.get("proxy"))
        dl_setting = sub.get("download_setting") or defaults.get("download_setting") or ""
        save_path = sub.get("save_path") or defaults.get("save_path") or ""
        recog = sub.get("recognization") or defaults.get("recognization") or "Y"

        rss_items = self.fetch_rss_items(sub)
        now_str = time.strftime("%Y-%m-%d %H:%M:%S")
        if not rss_items:
            self._touch_last_check(sub_id, now_str)
            return 0, 0, "RSS 未获取到种子数据"

        dl_enclosures = set(sub.get("downloaded_enclosures") or [])
        dl_episodes = set(sub.get("downloaded_episodes") or [])
        batch_episodes = set()
        downloaded_now = 0

        for item in rss_items:
            title = item["title"]
            enclosure = item["enclosure"]
            ep_key = item["episode_key"]
            if not enclosure:
                continue
            if item["already_downloaded"] or enclosure in dl_enclosures or (ep_key and (ep_key in dl_episodes or ep_key in batch_episodes)):
                continue

            matched, _ = self.match_torrent_filter(
                title=title,
                enclosure=enclosure,
                format_filter=sub.get("format_filter", ""),
                quick_includes=sub.get("quick_includes") or [],
                quick_excludes=sub.get("quick_excludes") or [],
                custom_include=sub.get("custom_include", ""),
                custom_exclude=sub.get("custom_exclude", ""),
            )
            if not matched:
                continue

            try:
                if recog == "Y":
                    media_info = self.media.get_media_info(title=title, mtype=MediaType.TV)
                    if not media_info or not media_info.tmdb_info:
                        media_info = MetaInfo(title=title, mtype=MediaType.TV)
                else:
                    media_info = MetaInfo(title=title, mtype=MediaType.TV)

                if not ep_key and media_info and media_info.begin_episode is not None:
                    sea = media_info.begin_season if media_info.begin_season is not None else 1
                    ep_key = f"S{int(sea):02d}E{int(media_info.begin_episode):02d}"
                    if ep_key in dl_episodes or ep_key in batch_episodes:
                        continue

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
                    if ep_key:
                        dl_episodes.add(ep_key)
                        batch_episodes.add(ep_key)
                    downloaded_now += 1
                    try:
                        self.rsshelper.insert_rss_torrents(media_info)
                    except Exception:
                        pass
                    if log:
                        log.info(f"【Mikan】成功推送下载：{title}")
                else:
                    if log:
                        log.warn(f"【Mikan】推送下载失败 {title}：{ret_msg}")
            except Exception as e:
                ExceptionUtils.exception_traceback(e)

        with _mikan_lock:
            subs = self.get_subscriptions()
            for s in subs:
                if s.get("id") == sub_id:
                    s["downloaded_enclosures"] = list(dl_enclosures)[-500:]
                    s["downloaded_episodes"] = sorted(dl_episodes)
                    s["download_count"] = int(s.get("download_count") or 0) + downloaded_now
                    s["last_check"] = now_str
                    break
            self._save_subscriptions(subs)

        return 0, downloaded_now, f"检查完成，新增下载 {downloaded_now} 集"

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
    def build_userscript(server_url: str, api_key: str) -> str:
        base_url = (server_url or "").strip().rstrip("/")
        key_str = (api_key or "").strip()
        return f"""// ==UserScript==
// @name         NAStool - Mikan 蜜柑一键订阅助手
// @namespace    https://github.com/feimao999/nas-tools-new
// @version      1.0.0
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

  function showToast(msg, ok = true) {{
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
      backgroundColor: ok ? '#2fb344' : '#d63939',
      transition: 'opacity 0.3s ease'
    }});
    document.body.appendChild(el);
    setTimeout(() => {{ el.style.opacity = '0'; setTimeout(() => el.remove(), 350); }}, 2600);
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
          timeout: 15000,
          onload: function (res) {{
            btn.style.opacity = '1';
            try {{
              const data = JSON.parse(res.responseText || '{{}}');
              if (res.status === 200 && data.code === 0) {{
                btn.textContent = '✓ 已订阅';
                btn.style.backgroundColor = '#2fb344';
                showToast(data.message || data.msg || '已同步到 NAStool Mikan 订阅', true);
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
