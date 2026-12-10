import datetime
import difflib
import os
import random
import re
import time
import traceback
from functools import lru_cache

import zhconv
from lxml import etree

import log
from app.helper import MetaHelper
from app.helper.openai_helper import OpenAiHelper
from app.media.meta.metainfo import MetaInfo
from app.media.tmdbv3api import TMDb, Search, Movie, TV, Person, Find, TMDbException, Discover, Trending, Episode, Genre
from app.utils import PathUtils, EpisodeFormat, RequestUtils, NumberUtils, StringUtils, cacheman
from app.utils.types import MediaType, MatchMode
from config import Config, KEYWORD_BLACKLIST, KEYWORD_SEARCH_WEIGHT_3, KEYWORD_SEARCH_WEIGHT_2, KEYWORD_SEARCH_WEIGHT_1, \
    KEYWORD_STR_SIMILARITY_THRESHOLD, KEYWORD_DIFF_SCORE_THRESHOLD


class Media:
    # TheMovieDB
    tmdb = None
    search = None
    movie = None
    tv = None
    episode = None
    person = None
    find = None
    trending = None
    discover = None
    genre = None
    meta = None
    openai = None
    _season_ep_cache = {}       # (str(tmdbid), int(season)) -> (expire_ts, [ep_dicts_asc])，短缓存 6 小时
    _cour_offset_cache = {}     # (str(tmdbid), int(sub_season)) -> (expire_ts, int_offset)，成功结果长缓存 90 天
    _tmdb_detail_cache = {}     # TMDB 详情与季分集响应内存缓存（6小时有效，避免多集转移中英文切换反复请求与刷屏日志）
    _SEASON_EP_TTL = 6 * 3600
    _COUR_OFFSET_TTL = 90 * 86400
    _TMDB_DETAIL_TTL = 6 * 3600
    _rmt_match_mode = None
    _search_keyword = None
    _search_tmdbweb = None
    _chatgpt_enable = None
    _ai_priority = False
    _ai_mem_cache = {}
    _default_language = None
    _tmdb_include_adult = None

    def __init__(self):
        self.init_config()

    def init_config(self):
        app = Config().get_config('app') or {}
        media = Config().get_config('media') or {}
        laboratory = Config().get_config('laboratory') or {}
        openai_cfg = Config().get_config('openai') or {}
        # 旧版辅助识别与WEB爬虫识别已下线（统一由 AI 辅助识别接管）
        self._search_keyword = False
        self._search_tmdbweb = False
        # AI辅助与优先模式
        self._ai_priority = bool(openai_cfg.get("ai_priority"))
        self._chatgpt_enable = bool(laboratory.get("chatgpt_enable")) or self._ai_priority
        # 默认语言
        self._default_language = media.get("tmdb_language", "zh") or "zh"
        # TMDB是否包含成人内容
        self._tmdb_include_adult = media.get("tmdb_include_adult")
        # TMDB
        if app.get('rmt_tmdbkey'):
            # TMDB主体
            self.tmdb = TMDb()
            # 域名
            self.tmdb.domain = Config().get_tmdbapi_url()
            # 开启缓存
            self.tmdb.cache = True
            # APIKEY
            self.tmdb.api_key = app.get('rmt_tmdbkey')
            # 语种
            self.tmdb.language = self._default_language
            # 代理
            self.tmdb.proxies = Config().get_proxies()
            # TMDB是否包含成人内容
            self.tmdb.include_adult = self._tmdb_include_adult
            # 调试模式
            self.tmdb.debug = False
            # 查询对象
            self.search = Search()
            self.movie = Movie()
            self.tv = TV()
            self.episode = Episode()
            self.find = Find()
            self.person = Person()
            self.trending = Trending()
            self.discover = Discover()
            self.genre = Genre()
        # 元数据缓存
        self.meta = MetaHelper()
        # ChatGPT
        self.openai = OpenAiHelper()
        # 匹配模式
        rmt_match_mode = app.get('rmt_match_mode', 'normal')
        if rmt_match_mode:
            rmt_match_mode = rmt_match_mode.upper()
        else:
            rmt_match_mode = "NORMAL"
        if rmt_match_mode == "STRICT":
            self._rmt_match_mode = MatchMode.STRICT
        else:
            self._rmt_match_mode = MatchMode.NORMAL

    def __set_language(self, language):
        """
        设置语言
        :param language: zh/en
        """
        if not self.tmdb:
            return
        if language:
            self.tmdb.language = language
        else:
            self.tmdb.language = self._default_language

    @staticmethod
    def __compare_tmdb_names(file_name, tmdb_names):
        """
        比较文件名是否匹配，忽略大小写和特殊字符
        :param file_name: 识别的文件名或者种子名
        :param tmdb_names: TMDB返回的译名
        :return: True or False
        """
        if not file_name or not tmdb_names:
            return False
        if not isinstance(tmdb_names, list):
            tmdb_names = [tmdb_names]
        file_name = StringUtils.handler_special_chars(file_name).upper()
        for tmdb_name in tmdb_names:
            tmdb_name = StringUtils.handler_special_chars(tmdb_name).strip().upper()
            if file_name == tmdb_name or (StringUtils.is_eng_media_name_format(file_name) and file_name in tmdb_name):
                return True
        return False

    def __search_tmdb_allnames(self, mtype: MediaType, tmdb_id):
        """
        搜索tmdb中所有的标题和译名，用于名称匹配
        :param mtype: 类型：电影、电视剧、动漫
        :param tmdb_id: TMDB的ID
        :return: 所有译名的清单
        """
        if not mtype or not tmdb_id:
            return {}, []
        ret_names = []
        tmdb_info = self.get_tmdb_info(mtype=mtype, tmdbid=tmdb_id)
        if not tmdb_info:
            return tmdb_info, []
        if mtype == MediaType.MOVIE:
            alternative_titles = tmdb_info.get("alternative_titles", {}).get("titles", [])
            for alternative_title in alternative_titles:
                title = alternative_title.get("title")
                if title and title not in ret_names:
                    ret_names.append(title)
            translations = tmdb_info.get("translations", {}).get("translations", [])
            for translation in translations:
                title = translation.get("data", {}).get("title")
                if title and title not in ret_names:
                    ret_names.append(title)
        else:
            alternative_titles = tmdb_info.get("alternative_titles", {}).get("results", [])
            for alternative_title in alternative_titles:
                name = alternative_title.get("title")
                if name and name not in ret_names:
                    ret_names.append(name)
            translations = tmdb_info.get("translations", {}).get("translations", [])
            for translation in translations:
                name = translation.get("data", {}).get("name")
                if name and name not in ret_names:
                    ret_names.append(name)
        return tmdb_info, ret_names

    def __search_tmdb(self, file_media_name,
                      search_type,
                      first_media_year=None,
                      media_year=None,
                      season_number=None):
        """
        搜索tmdb中的媒体信息，匹配返回一条尽可能正确的信息
        :param file_media_name: 剑索的名称
        :param search_type: 类型：电影、电视剧、动漫
        :param first_media_year: 年份，如要是季集需要是首播年份(first_air_date)
        :param media_year: 当前季集年份
        :param season_number: 季集，整数
        :return: TMDB的INFO，同时会将search_type赋值到media_type中
        """
        if not self.search:
            return None
        if not file_media_name:
            return None
        # TMDB搜索
        info = {}
        if search_type == MediaType.MOVIE:
            year_range = [first_media_year]
            if first_media_year:
                year_range.append(str(int(first_media_year) + 1))
                year_range.append(str(int(first_media_year) - 1))
            for year in year_range:
                log.debug(
                    f"【Meta】正在识别{search_type.value}：{file_media_name}, 年份={year} ...")
                info = self.__search_movie_by_name(file_media_name, year)
                if info:
                    info['media_type'] = MediaType.MOVIE
                    log.info("【Meta】%s 识别到 电影：TMDBID=%s, 名称=%s, 上映日期=%s" % (
                        file_media_name,
                        info.get('id'),
                        info.get('title'),
                        info.get('release_date')))
                    break
        else:
            # 有当前季和当前季集年份，使用精确匹配
            if media_year and season_number:
                log.debug(
                    f"【Meta】正在识别{search_type.value}：{file_media_name}, 季集={season_number}, 季集年份={media_year} ...")
                info = self.__search_tv_by_season(file_media_name,
                                                  media_year,
                                                  season_number)
            if not info:
                log.debug(
                    f"【Meta】正在识别{search_type.value}：{file_media_name}, 年份={StringUtils.xstr(first_media_year)} ...")
                info = self.__search_tv_by_name(file_media_name,
                                                first_media_year)
            if info:
                info['media_type'] = MediaType.TV
                log.info("【Meta】%s 识别到 电视剧：TMDBID=%s, 名称=%s, 首播日期=%s" % (
                    file_media_name,
                    info.get('id'),
                    info.get('name'),
                    info.get('first_air_date')))
        # 返回
        if not info:
            log.info("【Meta】%s 以年份 %s 在TMDB中未找到%s信息!" % (
                file_media_name, StringUtils.xstr(first_media_year), search_type.value if search_type else ""))
        return info

    def __search_movie_by_name(self, file_media_name, first_media_year):
        """
        根据名称查询电影TMDB匹配
        :param file_media_name: 识别的文件名或种子名
        :param first_media_year: 电影上映日期
        :return: 匹配的媒体信息
        """
        try:
            if first_media_year:
                movies = self.search.movies({"query": file_media_name, "year": first_media_year})
            else:
                movies = self.search.movies({"query": file_media_name})
        except TMDbException as err:
            log.error(f"【Meta】连接TMDB出错：{str(err)}")
            return None
        except Exception as e:
            log.error(f"【Meta】连接TMDB出错：{str(e)}")
            return None
        log.debug(f"【Meta】API返回：{str(self.search.total_results)}")
        if len(movies) == 0:
            log.debug(f"【Meta】{file_media_name} 未找到相关电影信息!")
            return {}
        else:
            info = {}
            if first_media_year:
                for movie in movies:
                    if movie.get('release_date'):
                        if self.__compare_tmdb_names(file_media_name, movie.get('title')) \
                                and movie.get('release_date')[0:4] == str(first_media_year):
                            return movie
                        if self.__compare_tmdb_names(file_media_name, movie.get('original_title')) \
                                and movie.get('release_date')[0:4] == str(first_media_year):
                            return movie
            else:
                for movie in movies:
                    if self.__compare_tmdb_names(file_media_name, movie.get('title')) \
                            or self.__compare_tmdb_names(file_media_name, movie.get('original_title')):
                        return movie
            if not info:
                index = 0
                for movie in movies:
                    if first_media_year:
                        if not movie.get('release_date'):
                            continue
                        if movie.get('release_date')[0:4] != str(first_media_year):
                            continue
                        index += 1
                        info, names = self.__search_tmdb_allnames(MediaType.MOVIE, movie.get("id"))
                        if self.__compare_tmdb_names(file_media_name, names):
                            return info
                    else:
                        index += 1
                        info, names = self.__search_tmdb_allnames(MediaType.MOVIE, movie.get("id"))
                        if self.__compare_tmdb_names(file_media_name, names):
                            return info
                    if index > 5:
                        break
        return {}

    def __search_tv_by_name(self, file_media_name, first_media_year):
        """
        根据名称查询电视剧TMDB匹配
        :param file_media_name: 识别的文件名或者种子名
        :param first_media_year: 电视剧的首播年份
        :return: 匹配的媒体信息
        """
        try:
            if first_media_year:
                tvs = self.search.tv_shows({"query": file_media_name, "first_air_date_year": first_media_year})
            else:
                tvs = self.search.tv_shows({"query": file_media_name})
        except TMDbException as err:
            log.error(f"【Meta】连接TMDB出错：{str(err)}")
            return None
        except Exception as e:
            log.error(f"【Meta】连接TMDB出错：{str(e)}")
            return None
        log.debug(f"【Meta】API返回：{str(self.search.total_results)}")
        if len(tvs) == 0:
            log.debug(f"【Meta】{file_media_name} 未找到相关剧集信息!")
            return {}
        else:
            info = {}
            if first_media_year:
                for tv in tvs:
                    if tv.get('first_air_date'):
                        if self.__compare_tmdb_names(file_media_name, tv.get('name')) \
                                and tv.get('first_air_date')[0:4] == str(first_media_year):
                            return tv
                        if self.__compare_tmdb_names(file_media_name, tv.get('original_name')) \
                                and tv.get('first_air_date')[0:4] == str(first_media_year):
                            return tv
            else:
                for tv in tvs:
                    if self.__compare_tmdb_names(file_media_name, tv.get('name')) \
                            or self.__compare_tmdb_names(file_media_name, tv.get('original_name')):
                        return tv
            if not info:
                index = 0
                for tv in tvs:
                    if first_media_year:
                        if not tv.get('first_air_date'):
                            continue
                        if tv.get('first_air_date')[0:4] != str(first_media_year):
                            continue
                        index += 1
                        info, names = self.__search_tmdb_allnames(MediaType.TV, tv.get("id"))
                        if self.__compare_tmdb_names(file_media_name, names):
                            return info
                    else:
                        index += 1
                        info, names = self.__search_tmdb_allnames(MediaType.TV, tv.get("id"))
                        if self.__compare_tmdb_names(file_media_name, names):
                            return info
                    if index > 5:
                        break
        return {}

    def __search_tv_by_season(self, file_media_name, media_year, season_number):
        """
        根据电视剧的名称和季的年份及序号匹配TMDB
        :param file_media_name: 识别的文件名或者种子名
        :param media_year: 季的年份
        :param season_number: 季序号
        :return: 匹配的媒体信息
        """

        def __season_match(tv_info, season_year):
            if not tv_info:
                return False
            try:
                seasons = self.get_tmdb_tv_seasons(tv_info=tv_info)
                for season in seasons:
                    if season.get("air_date") and season.get("season_number"):
                        if season.get("air_date")[0:4] == str(season_year) \
                                and season.get("season_number") == int(season_number):
                            return True
            except Exception as e1:
                log.error(f"【Meta】连接TMDB出错：{e1}")
                return False
            return False

        try:
            tvs = self.search.tv_shows({"query": file_media_name})
        except TMDbException as err:
            log.error(f"【Meta】连接TMDB出错：{str(err)}")
            return None
        except Exception as e:
            log.error(f"【Meta】连接TMDB出错：{e}")
            return None

        if len(tvs) == 0:
            log.debug("【Meta】%s 未找到季%s相关信息!" % (file_media_name, season_number))
            return {}
        else:
            for tv in tvs:
                if (self.__compare_tmdb_names(file_media_name, tv.get('name'))
                    or self.__compare_tmdb_names(file_media_name, tv.get('original_name'))) \
                        and (tv.get('first_air_date') and tv.get('first_air_date')[0:4] == str(media_year)):
                    return tv

            for tv in tvs[:5]:
                info, names = self.__search_tmdb_allnames(MediaType.TV, tv.get("id"))
                if not self.__compare_tmdb_names(file_media_name, names):
                    continue
                if __season_match(tv_info=info, season_year=media_year):
                    return info
        return {}

    def __search_multi_tmdb(self, file_media_name):
        """
        根据名称同时查询电影和电视剧，不带年份
        :param file_media_name: 识别的文件名或种子名
        :return: 匹配的媒体信息
        """
        try:
            multis = self.search.multi({"query": file_media_name}) or []
        except TMDbException as err:
            log.error(f"【Meta】连接TMDB出错：{str(err)}")
            return None
        except Exception as e:
            log.error(f"【Meta】连接TMDB出错：{str(e)}")
            return None
        log.debug(f"【Meta】API返回：{str(self.search.total_results)}")
        if len(multis) == 0:
            log.debug(f"【Meta】{file_media_name} 未找到相关媒体息!")
            return {}
        else:
            info = {}
            for multi in multis:
                if multi.get("media_type") == "movie":
                    if self.__compare_tmdb_names(file_media_name, multi.get('title')) \
                            or self.__compare_tmdb_names(file_media_name, multi.get('original_title')):
                        info = multi
                elif multi.get("media_type") == "tv":
                    if self.__compare_tmdb_names(file_media_name, multi.get('name')) \
                            or self.__compare_tmdb_names(file_media_name, multi.get('original_name')):
                        info = multi
            if not info:
                for multi in multis[:5]:
                    if multi.get("media_type") == "movie":
                        movie_info, names = self.__search_tmdb_allnames(MediaType.MOVIE, multi.get("id"))
                        if self.__compare_tmdb_names(file_media_name, names):
                            info = movie_info
                    elif multi.get("media_type") == "tv":
                        tv_info, names = self.__search_tmdb_allnames(MediaType.TV, multi.get("id"))
                        if self.__compare_tmdb_names(file_media_name, names):
                            info = tv_info
        # 返回
        if info:
            info['media_type'] = MediaType.MOVIE if info.get('media_type') in ['movie',
                                                                               MediaType.MOVIE] else MediaType.TV
        else:
            log.info("【Meta】%s 在TMDB中未找到媒体信息!" % file_media_name)
        return info

    @staticmethod
    def _get_ai_flags():
        """
        实时读取 AI 辅助识别与 AI 优先识别开关（页面保存后无需重启容器即生效）
        """
        laboratory = Config().get_config('laboratory') or {}
        openai_cfg = Config().get_config('openai') or {}
        ai_priority = bool(openai_cfg.get("ai_priority"))
        ai_enable = bool(laboratory.get("chatgpt_enable")) or ai_priority
        return ai_enable, ai_priority

    @staticmethod
    def _is_map_like(obj) -> bool:
        """
        兼容原生 dict 与 tmdbv3api 返回的 AsObj 对象（AsObj 未继承 dict，但支持 .get / .copy / 下标访问）
        """
        return isinstance(obj, dict) or (obj is not None and hasattr(obj, "get"))

    @staticmethod
    def _copy_tmdb_obj(obj):
        if isinstance(obj, dict):
            return dict(obj)
        if obj is not None and hasattr(obj, "copy"):
            return obj.copy()
        return obj

    @staticmethod
    def is_smart_offset_enabled() -> bool:
        openai_cfg = Config().get_config('openai') or {}
        return bool(openai_cfg.get("smart_episode_offset"))

    def _get_cached_season_episodes(self, tmdbid, season: int = 1) -> list:
        """
        带 6 小时短缓存读取 TMDB 指定季分集列表（按集号升序）；
        若新番首日 TMDB 分集尚未录全，6 小时后自动过期重拉，绝不永久锁死残缺数据。
        """
        if not tmdbid:
            return []
        key = (str(tmdbid), int(season))
        now = time.time()
        cached = self._season_ep_cache.get(key)
        if cached and cached[0] > now:
            return cached[1]
        raw_eps = self.get_tmdb_season_episodes(tmdbid=tmdbid, season=int(season)) or []
        asc_eps = sorted(
            [e for e in raw_eps if self._is_map_like(e) and e.get("episode_number")],
            key=lambda x: int(x.get("episode_number") or 0),
        )
        if asc_eps:
            if len(self._season_ep_cache) >= 256:
                self._season_ep_cache.pop(next(iter(self._season_ep_cache)), None)
            self._season_ep_cache[key] = (now + self._SEASON_EP_TTL, asc_eps)
        return asc_eps

    @staticmethod
    def _infer_offset_from_air_date_gaps(s1_episodes: list, sub_season: int):
        """
        离线兜底：当 TMDB Season 1 合并了分割放送多期时，根据相邻两集播出日期间隔 >= 75 天定位第 N 期起始集偏移
        """
        if not s1_episodes or int(sub_season) < 2:
            return None
        cour_starts = [1]
        prev_date = None
        for ep_obj in s1_episodes:
            ep_num = int(ep_obj.get("episode_number") or 0)
            ad = str(ep_obj.get("air_date") or "").strip()
            if ep_num <= 0 or len(ad) < 10:
                continue
            try:
                cur_date = datetime.date.fromisoformat(ad[:10])
            except ValueError:
                continue
            if prev_date is not None and (cur_date - prev_date).days >= 75 and ep_num > cour_starts[-1]:
                cour_starts.append(ep_num)
            prev_date = cur_date
        target_idx = int(sub_season) - 1
        if target_idx < len(cour_starts):
            start_ep = cour_starts[target_idx]
            return (start_ep - 1) if start_ep > 1 else None
        return None

    def _resolve_merged_s1_offset(self, tmdb_info, sub_season: int, sample_name: str = ""):
        """
        解析「TMDB 仅单季（Season 1 多集）、字幕组标 S02/S03...」的正向集数偏移：
        命中结果长效缓存 90 天（且写入 MetaHelper 持久化）；未命中时不缓存失败结果。
        """
        if not self._is_map_like(tmdb_info) or not tmdb_info.get("id") or int(sub_season) < 2:
            return None
        tid = str(tmdb_info.get("id"))
        s_num = int(sub_season)
        cache_key = (tid, s_num)
        now = time.time()

        mem_hit = self._cour_offset_cache.get(cache_key)
        if mem_hit and mem_hit[0] > now and int(mem_hit[1]) > 0:
            return int(mem_hit[1])

        meta_key = f"[OFFSET]{tid}-S{s_num:02d}"
        if self.meta:
            try:
                persisted = self.meta.get_meta_data_by_key(meta_key) or {}
                if persisted.get("offset") and int(persisted.get("offset")) > 0:
                    saved_ts = float(persisted.get("ts") or 0)
                    if saved_ts <= 0 or (now - saved_ts) < self._COUR_OFFSET_TTL:
                        off_val = int(persisted["offset"])
                        self._cour_offset_cache[cache_key] = (now + self._COUR_OFFSET_TTL, off_val)
                        return off_val
            except Exception:
                pass

        s1_eps = self._get_cached_season_episodes(tid, season=1)
        offset = None
        ai_enable, _ = self._get_ai_flags()
        if ai_enable and self.openai and hasattr(self.openai, "resolve_cour_episode_offset"):
            show_title = str(tmdb_info.get("name") or tmdb_info.get("title") or "").strip()
            orig_title = str(tmdb_info.get("original_name") or tmdb_info.get("original_title") or "").strip()
            offset = self.openai.resolve_cour_episode_offset(
                show_title=show_title,
                original_title=orig_title,
                sub_season=s_num,
                sample_filename=sample_name,
                s1_episodes=s1_eps,
            )

        if (offset is None or int(offset) <= 0) and s1_eps:
            offset = self._infer_offset_from_air_date_gaps(s1_eps, s_num)

        if offset is not None and int(offset) > 0:
            final_off = int(offset)
            self._cour_offset_cache[cache_key] = (now + self._COUR_OFFSET_TTL, final_off)
            if self.meta:
                try:
                    self.meta.update_meta_data({meta_key: {"id": int(tid), "offset": final_off, "ts": int(now)}})
                except Exception:
                    pass
            log.info(f"【Meta】智能季集换算：《{tmdb_info.get('name')}》字幕组 S{s_num:02d} -> TMDB S01 偏移 +{final_off}")
            return final_off
        return None

    def map_episode_with_tmdb_seasons(
        self,
        tmdb_info,
        cur_season: int,
        begin_ep: int,
        end_ep=None,
        local_season_counts: dict = None,
        local_season_max_ep: dict = None,
        min_ep_in_season: int = None,
        max_ep_in_season: int = None,
        sample_name: str = "",
    ) -> tuple:
        """
        双向智能季集换算：
        1) TMDB 分多季（如 S01=12, S02=12）、字幕组发连号（如 13~24 或全集 01~37）-> 自动减前序季集数映射为 S02E01 等；
        2) TMDB 合并为单季（仅 S01 共 24/50 集）、字幕组自拆多季（S02...）：
           - 若字幕组 S2 从 01 重新编号（01~12）-> 季号归并为 S01 且累加前序季偏移（S01E13~S01E24）；
           - 若字幕组虽分了 S1/S2 文件夹但集号本身已是连号（S1: 01~12, S2: 13~24）-> 只将季号归并为 S01、不重复加集数（S01E13~S01E24）。
        返回: (new_season, new_begin_ep, new_end_ep)
        """
        if not self._is_map_like(tmdb_info) or begin_ep is None:
            return cur_season, begin_ep, end_ep
        sea = int(cur_season if cur_season is not None else 1)
        b_ep = int(begin_ep)
        e_ep = int(end_ep) if end_ep is not None else None
        if sea <= 0 or b_ep <= 0:
            return sea, b_ep, e_ep

        raw_seasons = tmdb_info.get("seasons")
        if raw_seasons is None and tmdb_info.get("id"):
            full_info = self.get_tmdb_info(mtype=MediaType.TV, tmdbid=tmdb_info.get("id"))
            if self._is_map_like(full_info):
                raw_seasons = full_info.get("seasons")
                tmdb_info["seasons"] = raw_seasons or []

        reg_seasons = sorted(
            [
                {"season_number": int(s.get("season_number") or 0), "episode_count": int(s.get("episode_count") or 0)}
                for s in (raw_seasons or [])
                if self._is_map_like(s) and int(s.get("season_number") or 0) > 0
            ],
            key=lambda x: x["season_number"],
        )
        if not reg_seasons:
            return sea, b_ep, e_ep

        season_ep_map = {s["season_number"]: s["episode_count"] for s in reg_seasons}
        max_tmdb_season = reg_seasons[-1]["season_number"]

        # 方向 B：TMDB 只有第 1 季（max_tmdb_season == 1），但字幕组标了 S02 / S03...
        if len(reg_seasons) == 1 and max_tmdb_season == 1 and sea >= 2:
            s1_total = season_ep_map.get(1, 0)
            cur_min = int(min_ep_in_season) if min_ep_in_season is not None else b_ep
            cur_max = int(max_ep_in_season) if max_ep_in_season is not None else (e_ep if e_ep is not None else b_ep)

            # B1：若当前同批次包含 S01..S(sea) 多个文件夹（0 网络请求直接区分「连号」与「重置集号」）
            if isinstance(local_season_counts, dict) and all(
                local_season_counts.get(prev_s, 0) > 0 for prev_s in range(1, sea)
            ):
                local_off = sum(int(local_season_counts[prev_s]) for prev_s in range(1, sea))
                prev_max = (
                    max((int(local_season_max_ep.get(prev_s) or 0) for prev_s in range(1, sea)), default=local_off)
                    if isinstance(local_season_max_ep, dict)
                    else local_off
                )
                if cur_min > prev_max and prev_max > 0:
                    return 1, b_ep, e_ep
                new_e = (e_ep + local_off) if e_ep is not None else None
                return 1, b_ep + local_off, new_e

            # B2：单独下载/转移第 N 季或 Mikan 追更 -> 查 90 天偏移缓存 / 6 小时分集表 + AI/Tavily/断档期
            resolved_off = self._resolve_merged_s1_offset(tmdb_info, sub_season=sea, sample_name=sample_name)
            if resolved_off and resolved_off > 0:
                if cur_min > resolved_off and (
                    cur_max > cur_min or (s1_total > 0 and b_ep <= s1_total and b_ep + resolved_off > s1_total)
                ):
                    return 1, b_ep, e_ep
                new_e = (e_ep + resolved_off) if e_ep is not None else None
                return 1, b_ep + resolved_off, new_e

            # B3：无停播断档的连续多期单季番离线兜底（TMDB 不存在第 2 季，且当前 S2 起始集号已是 >=10 的后半程连号并落在 S01 总集数内）
            if cur_min >= 10 and (s1_total <= 0 or cur_max <= s1_total):
                return 1, b_ep, e_ep

            return sea, b_ep, e_ep

        # 方向 A：TMDB 有多季（len >= 2），字幕组按总集数连号命名
        if len(reg_seasons) >= 2:
            if sea >= 2 and sea in season_ep_map:
                # A1：已知属于第 sea 季（如 Mikan 订第2季或 S2 文件夹），但集号是总集数连号（如 13~24）
                prev_total = sum(s["episode_count"] for s in reg_seasons if s["season_number"] < sea)
                cur_ep_cnt = season_ep_map.get(sea, 0)
                # 若同季包内最小集号 <= prev_total（例如本身就是 01~24 的半年番），绝不误减
                if min_ep_in_season is not None and min_ep_in_season <= prev_total:
                    return sea, b_ep, e_ep
                if prev_total > 0 and b_ep > prev_total and (cur_ep_cnt <= 0 or b_ep > cur_ep_cnt):
                    shifted_b = b_ep - prev_total
                    shifted_e = (e_ep - prev_total) if (e_ep is not None and e_ep > prev_total) else None
                    return sea, shifted_b, shifted_e
            elif sea == 1:
                # A2：未标季号（默认落到 S01），但集号超出已完结第 1 季总集数（如单独下 13~24，或全集连号 01~37 平铺）
                s1_cnt = season_ep_map.get(1, 0)
                if s1_cnt > 0 and b_ep > s1_cnt:
                    running = 0
                    for idx_s, s_obj in enumerate(reg_seasons):
                        s_no = s_obj["season_number"]
                        s_cnt = s_obj["episode_count"]
                        is_last = idx_s == len(reg_seasons) - 1
                        if s_cnt > 0 and b_ep <= running + s_cnt:
                            shifted_b = b_ep - running
                            shifted_e = (
                                (e_ep - running)
                                if (e_ep is not None and running < e_ep <= running + s_cnt)
                                else None
                            )
                            return s_no, shifted_b, shifted_e
                        if is_last and b_ep > running:
                            shifted_b = b_ep - running
                            shifted_e = (e_ep - running) if (e_ep is not None and e_ep > running) else None
                            return s_no, shifted_b, shifted_e
                        running += max(0, s_cnt)

        return sea, b_ep, e_ep

    @staticmethod
    def _is_special_name(name):
        """
        判断名称或文件名中是否包含 SP / OVA / OAD / 特典 等特典标识（避免污染正片季级缓存）
        """
        return bool(
            re.search(
                r'(?:^|[\s._\-\[\(【（])(OVA\d*|OAD\d*|OAV\d*|SP\d*|SPECIALS?\s*\d*|特典\d*|映像特典|番外|小剧场|ミニアニメ|S0+E\d+)(?:$|[\s._\-\]\)】）])',
                name or '',
                re.IGNORECASE,
            )
        )

    @staticmethod
    def _apply_ai_meta(meta_info, ai_mtype, ai_season, ai_episode, override=False, lock_mtype=False):
        """
        将 AI 识别出的类型、季、集写回 MetaInfo
        """
        if ai_mtype and not lock_mtype:
            meta_info.type = ai_mtype
        if ai_season is not None and (override or meta_info.begin_season is None):
            meta_info.set_season(ai_season)
        if ai_episode is not None and (override or meta_info.begin_episode is None):
            meta_info.set_episode(ai_episode)

    @staticmethod
    def _extract_ai_queries(file_info):
        """
        从 AI 第一阶段结果中提取主标题列表（用于精确匹配）与扩展搜索词列表（用于候选召回）
        """
        def _clean_one(raw):
            s = str(raw or "").strip()
            if not s:
                return []
            parts = [p.strip() for p in s.split(" / ") if p.strip()] if " / " in s else [s]
            out = []
            for p in parts:
                if "." in p and " " not in p:
                    p = p.replace(".", " ").strip()
                if p and p not in out:
                    out.append(p)
            return out

        primary_titles = []
        for key in ("title", "original_title", "en_title"):
            for item in _clean_one(file_info.get(key)):
                if item not in primary_titles:
                    primary_titles.append(item)

        all_queries = list(primary_titles)
        raw_kws = file_info.get("search_keywords")
        if isinstance(raw_kws, list):
            for kw in raw_kws[:6]:
                for item in _clean_one(kw):
                    if item not in all_queries:
                        all_queries.append(item)
        return primary_titles, all_queries

    def _collect_tmdb_candidates(self, queries, prefer_mtype: MediaType = None):
        """
        使用多路关键词向 TMDB 检索原始候选结果（不经过死板全等过滤，供 AI 二次拍板）
        """
        if not self.search or not queries:
            return []
        seen = set()
        candidates = []

        def _add_item(item, default_type):
            if not self._is_map_like(item):
                return
            tmdb_id = item.get("id")
            raw_mt = item.get("media_type") or default_type
            if raw_mt in ("movie", MediaType.MOVIE):
                mt_str = "movie"
            elif raw_mt in ("tv", MediaType.TV):
                mt_str = "tv"
            else:
                return
            if not tmdb_id or (mt_str, tmdb_id) in seen:
                return
            seen.add((mt_str, tmdb_id))
            title = item.get("title") or item.get("name") or ""
            orig_title = item.get("original_title") or item.get("original_name") or ""
            date_str = item.get("release_date") or item.get("first_air_date") or ""
            overview = (item.get("overview") or "").strip().replace("\n", " ")[:140]
            candidates.append({
                "tmdb_id": tmdb_id,
                "type": mt_str,
                "title": title,
                "original_title": orig_title,
                "year": date_str[:4] if date_str else "",
                "overview": overview,
            })

        for q in queries[:5]:
            try:
                if prefer_mtype == MediaType.MOVIE:
                    items = self.search.movies({"query": q}) or []
                    for it in items[:5]:
                        _add_item(it, "movie")
                elif prefer_mtype == MediaType.TV:
                    items = self.search.tv_shows({"query": q}) or []
                    for it in items[:5]:
                        _add_item(it, "tv")
                if not candidates or prefer_mtype is None:
                    multis = self.search.multi({"query": q}) or []
                    for it in multis[:5]:
                        _add_item(it, None)
            except Exception as err:
                log.debug(f"【Meta】TMDB候选检索异常（{q}）：{err}")
            if len(candidates) >= 8:
                break
        return candidates[:8]

    def __search_chatgpt(self, file_name, mtype: MediaType = None, subtitle: str = None, use_cache: bool = True):
        """
        两阶段 AI 识别：
        1) AI 解析（支持可选联网检索）提取中/日/英片名与多路搜索词并尝试精确匹配 TMDB；
        2) 若字面全等未命中，则用多路搜索词召回 TMDB 候选列表交给 AI 二次确认选出准确 tmdb_id。
        （失败结果不缓存，避免额度恢复后仍不生效）
        """

        def __failed():
            return mtype, None, None, {}

        def __failed_none():
            return mtype, None, None, None

        if not file_name:
            return __failed_none()

        query_text = f"{file_name}\n副标题: {subtitle}" if subtitle else file_name
        cache_key = (query_text, mtype.value if mtype else "")
        if use_cache and cache_key in self._ai_mem_cache:
            return self._ai_mem_cache[cache_key]

        log.info("【Meta】正在通过AI识别：%s" % file_name)
        file_info = self.openai.get_media_name(query_text)
        if file_info is None:
            log.info("【Meta】AI未启用或未完成配置，跳过AI识别（请检查AI服务商、API Key或API Url）")
            return __failed_none()
        if not file_info:
            log.info("【Meta】AI识别未返回有效结果（可能达到API额度上限或网络超时）")
            return __failed()

        log.info("【Meta】AI识别结果：%s" % file_info)
        ai_type_str = str(file_info.get("type") or "").strip().lower()
        season_raw = file_info.get("season")
        episode_raw = file_info.get("episode")
        season_num = int(season_raw) if season_raw is not None and str(season_raw).isdigit() else None
        episode_num = int(episode_raw) if episode_raw is not None and str(episode_raw).isdigit() else None

        if ai_type_str == "movie" and season_num is None and episode_num is None:
            mtype = MediaType.MOVIE
        elif season_num is not None or episode_num is not None or ai_type_str == "tv":
            mtype = MediaType.TV
        elif ai_type_str == "movie":
            mtype = MediaType.MOVIE
        elif not mtype:
            mtype = MediaType.MOVIE

        primary_titles, all_queries = self._extract_ai_queries(file_info)
        if not all_queries:
            return __failed()

        file_year = None
        if file_info.get("year"):
            y = str(file_info.get("year")).split("/")[0].strip()
            if y.isdigit() and len(y) == 4:
                file_year = y

        # 第一阶段快速通道：尝试主标题在 TMDB 中的精确匹配（普通影片 1 次 AI 调用即可命中）
        tmdb_info = {}
        for cand_title in primary_titles[:3]:
            if mtype == MediaType.TV:
                tmdb_info = self.__search_tmdb(
                    file_media_name=cand_title,
                    search_type=MediaType.TV,
                    first_media_year=file_year,
                    media_year=file_year,
                    season_number=season_num,
                )
                if not tmdb_info and file_year:
                    tmdb_info = self.__search_tmdb(
                        file_media_name=cand_title,
                        search_type=MediaType.TV,
                    )
            else:
                if file_year:
                    tmdb_info = self.__search_tmdb(
                        file_media_name=cand_title,
                        search_type=MediaType.MOVIE,
                        first_media_year=file_year,
                    )
                if not tmdb_info:
                    tmdb_info = self.__search_multi_tmdb(file_media_name=cand_title)
            if tmdb_info:
                if tmdb_info.get("media_type"):
                    mtype = tmdb_info.get("media_type")
                break

        # 第二阶段候选二次拍板：字面全等未命中时（如剧场版译名差异 Case Closed / 日文原名），召回 TMDB 候选给 AI 挑选
        if not tmdb_info and hasattr(self.openai, "select_tmdb_candidate"):
            raw_candidates = self._collect_tmdb_candidates(all_queries, prefer_mtype=mtype)
            if raw_candidates:
                log.info("【Meta】常规字面匹配未命中，正在让AI从 %s 个TMDB候选中二次确认..." % len(raw_candidates))
                picked = self.openai.select_tmdb_candidate(
                    filename=query_text,
                    candidates=raw_candidates,
                    parsed_info=file_info,
                )
                picked_id = picked.get("tmdb_id") if isinstance(picked, dict) else None
                valid_map = {c["tmdb_id"]: c for c in raw_candidates}
                if picked_id in valid_map:
                    matched_cand = valid_map[picked_id]
                    picked_type_str = str(picked.get("type") or matched_cand["type"]).lower()
                    picked_mtype = MediaType.TV if picked_type_str == "tv" else MediaType.MOVIE
                    detail = self.get_tmdb_info(mtype=picked_mtype, tmdbid=picked_id)
                    if detail:
                        tmdb_info = detail
                        mtype = tmdb_info.get("media_type") or picked_mtype
                        log.info(
                            "【Meta】AI候选二次确认命中：TMDBID=%s, 名称=%s"
                            % (picked_id, tmdb_info.get("title") or tmdb_info.get("name"))
                        )

        ret = (mtype, season_num, episode_num, tmdb_info)
        if tmdb_info and use_cache:
            if len(self._ai_mem_cache) >= 512:
                self._ai_mem_cache.clear()
            self._ai_mem_cache[cache_key] = ret
        return ret

    @lru_cache(maxsize=512)
    def __search_tmdb_web(self, file_media_name, mtype: MediaType):
        """
        搜索TMDB网站，直接抓取结果，结果只有一条时才返回
        :param file_media_name: 名称
        """
        if not file_media_name:
            return None
        if StringUtils.is_chinese(file_media_name):
            return {}
        log.info("【Meta】正在从TheDbMovie网站查询：%s ..." % file_media_name)
        tmdb_url = "https://www.themoviedb.org/search?query=%s" % file_media_name
        res = RequestUtils(timeout=5).get_res(url=tmdb_url)
        if res and res.status_code == 200:
            html_text = res.text
            if not html_text:
                return None
            try:
                tmdb_links = []
                html = etree.HTML(html_text)
                if mtype == MediaType.TV:
                    links = html.xpath("//a[@data-id and @data-media-type='tv']/@href")
                else:
                    links = html.xpath("//a[@data-id]/@href")
                for link in links:
                    if not link or (not link.startswith("/tv") and not link.startswith("/movie")):
                        continue
                    if link not in tmdb_links:
                        tmdb_links.append(link)
                if len(tmdb_links) == 1:
                    tmdbinfo = self.get_tmdb_info(
                        mtype=MediaType.TV if tmdb_links[0].startswith("/tv") else MediaType.MOVIE,
                        tmdbid=tmdb_links[0].split("/")[-1])
                    if tmdbinfo:
                        if mtype == MediaType.TV and tmdbinfo.get('media_type') != MediaType.TV:
                            return {}
                        if tmdbinfo.get('media_type') == MediaType.MOVIE:
                            log.info("【Meta】%s 从WEB识别到 电影：TMDBID=%s, 名称=%s, 上映日期=%s" % (
                                file_media_name,
                                tmdbinfo.get('id'),
                                tmdbinfo.get('title'),
                                tmdbinfo.get('release_date')))
                        else:
                            log.info("【Meta】%s 从WEB识别到 电视剧：TMDBID=%s, 名称=%s, 首播日期=%s" % (
                                file_media_name,
                                tmdbinfo.get('id'),
                                tmdbinfo.get('name'),
                                tmdbinfo.get('first_air_date')))
                    return tmdbinfo
                elif len(tmdb_links) > 1:
                    log.info("【Meta】%s TMDB网站返回数据过多：%s" % (file_media_name, len(tmdb_links)))
                else:
                    log.info("【Meta】%s TMDB网站未查询到媒体信息！" % file_media_name)
            except Exception as err:
                print(str(err))
                return None
        return None

    def search_tmdb_person(self, name):
        """
        搜索TMDB演员信息
        """
        if not self.search:
            return []
        try:
            return self.__dict_tmdbpersons(self.search.people({"query": name}))
        except Exception as err:
            print(str(err))
            return []

    def get_tmdb_info(self, mtype: MediaType,
                      tmdbid,
                      language=None,
                      append_to_response=None,
                      chinese=True):
        """
        给定TMDB号，查询一条媒体信息
        :param mtype: 类型：电影、电视剧、动漫，为空时都查（此时用不上年份）
        :param tmdbid: TMDB的ID，有tmdbid时优先使用tmdbid，否则使用年份和标题
        :param language: 语种
        :param append_to_response: 附加信息
        :param chinese: 是否转换中文标题
        """
        if not self.tmdb:
            log.error("【Meta】TMDB API Key 未设置！")
            return None
        # 设置语言
        self.__set_language(language)
        if mtype == MediaType.MOVIE:
            tmdb_info = self.__get_tmdb_movie_detail(tmdbid, append_to_response)
            if tmdb_info:
                tmdb_info['media_type'] = MediaType.MOVIE
        else:
            tmdb_info = self.__get_tmdb_tv_detail(tmdbid, append_to_response)
            if tmdb_info:
                tmdb_info['media_type'] = MediaType.TV
        if tmdb_info:
            # 转换genreid
            tmdb_info['genre_ids'] = self.__get_genre_ids_from_detail(tmdb_info.get('genres'))
            # 转换中文标题
            if chinese:
                tmdb_info = self.__update_tmdbinfo_cn_title(tmdb_info)

        return tmdb_info

    def __update_tmdbinfo_cn_title(self, tmdb_info):
        """
        更新TMDB信息中的中文名称
        """
        # 查找中文名
        org_title = tmdb_info.get("title") \
            if tmdb_info.get("media_type") == MediaType.MOVIE \
            else tmdb_info.get("name")
        if not StringUtils.is_chinese(org_title) \
                and self._default_language == 'zh':
            cn_title = self.__get_tmdb_chinese_title(tmdbinfo=tmdb_info)
            if cn_title and cn_title != org_title:
                if tmdb_info.get("media_type") == MediaType.MOVIE:
                    tmdb_info['title'] = cn_title
                else:
                    tmdb_info['name'] = cn_title
        return tmdb_info

    def get_tmdb_infos(self, title, year=None, mtype: MediaType = None, language=None, page=1):
        """
        查询名称中有关键字的所有的TMDB信息并返回
        """
        if not self.tmdb:
            log.error("【Meta】TMDB API Key 未设置！")
            return []
        if not title:
            return []
        # 设置语言
        self.__set_language(language)
        if not mtype and not year:
            results = self.__search_multi_tmdbinfos(title)
        else:
            if not mtype:
                results = list(
                    set(self.__search_movie_tmdbinfos(title, year)).union(set(self.__search_tv_tmdbinfos(title, year))))
                # 组合结果的情况下要排序
                results = sorted(results,
                                 key=lambda x: x.get("release_date") or x.get("first_air_date") or "0000-00-00",
                                 reverse=True)
            elif mtype == MediaType.MOVIE:
                results = self.__search_movie_tmdbinfos(title, year)
            else:
                results = self.__search_tv_tmdbinfos(title, year)
        return results[(page - 1) * 20:page * 20]

    def __search_multi_tmdbinfos(self, title):
        """
        同时查询模糊匹配的电影、电视剧TMDB信息
        """
        if not title:
            return []
        ret_infos = []
        multis = self.search.multi({"query": title}) or []
        for multi in multis:
            if multi.get("media_type") in ["movie", "tv"]:
                multi['media_type'] = MediaType.MOVIE if multi.get("media_type") == "movie" else MediaType.TV
                ret_infos.append(multi)
        return ret_infos

    def __search_movie_tmdbinfos(self, title, year):
        """
        查询模糊匹配的所有电影TMDB信息
        """
        if not title:
            return []
        ret_infos = []
        if year:
            movies = self.search.movies({"query": title, "year": year}) or []
        else:
            movies = self.search.movies({"query": title}) or []
        for movie in movies:
            if title in movie.get("title"):
                movie['media_type'] = MediaType.MOVIE
                ret_infos.append(movie)
        return ret_infos

    def __search_tv_tmdbinfos(self, title, year):
        """
        查询模糊匹配的所有电视剧TMDB信息
        """
        if not title:
            return []
        ret_infos = []
        if year:
            tvs = self.search.tv_shows({"query": title, "first_air_date_year": year}) or []
        else:
            tvs = self.search.tv_shows({"query": title}) or []
        for tv in tvs:
            if title in tv.get("name"):
                tv['media_type'] = MediaType.TV
                ret_infos.append(tv)
        return ret_infos

    @staticmethod
    def __make_cache_key(meta_info):
        """
        生成缓存的key
        """
        if not meta_info:
            return None
        return f"[{meta_info.type.value}]{meta_info.get_name()}-{meta_info.year}-{meta_info.begin_season}"

    def get_cache_info(self, meta_info):
        """
        根据名称查询是否已经有缓存
        """
        if not meta_info:
            return {}
        return self.meta.get_meta_data_by_key(self.__make_cache_key(meta_info))

    def get_media_info(self, title,
                       subtitle=None,
                       mtype=None,
                       strict=None,
                       cache=True,
                       language=None,
                       chinese=True,
                       append_to_response=None):
        """
        只有名称信息，判别是电影还是电视剧并搜刮TMDB信息，用于种子名称识别
        :param title: 种子名称
        :param subtitle: 种子副标题
        :param mtype: 类型：电影、电视剧、动漫
        :param strict: 是否严格模式，为true时，不会再去掉年份再查一次
        :param cache: 是否使用缓存，默认TRUE
        :param language: 语言
        :param chinese: 原标题为英文时是否从别名中搜索中文名称
        :param append_to_response: 额外查询的信息
        :return: 带有TMDB信息的MetaInfo对象
        """
        if not self.tmdb:
            log.error("【Meta】TMDB API Key 未设置！")
            return None
        if not title:
            return None
        # 设置语言
        self.__set_language(language)
        ai_enable, ai_priority = self._get_ai_flags()
        # 识别
        meta_info = MetaInfo(title, subtitle=subtitle)
        if (not meta_info.get_name() or not meta_info.type) and not ai_enable:
            log.warn("【Rmt】%s 未识别出有效信息！" % meta_info.org_string)
            return None
        if mtype:
            meta_info.type = mtype
        elif not meta_info.type:
            meta_info.type = MediaType.MOVIE

        file_media_info = None
        used_ai_priority = False
        has_reg_name = bool(meta_info.get_name())
        media_key = self.__make_cache_key(meta_info) if has_reg_name else None

        # 开启「优先使用 AI 识别」时：先尝试 AI 专用缓存及 AI 识别，失败则自动回退到常规 TMDB 识别
        if ai_priority:
            is_special = self._is_special_name(title)
            ai_cache_key = f"[AI]{media_key}" if (media_key and not is_special) else None
            if cache and ai_cache_key and self.meta.get_meta_data_by_key(ai_cache_key):
                cache_info = self.meta.get_meta_data_by_key(ai_cache_key)
                if cache_info.get("id"):
                    if cache_info.get("type") and not mtype:
                        meta_info.type = cache_info.get("type")
                    if cache_info.get("ai_season") is not None:
                        meta_info.set_season(cache_info.get("ai_season"))
                    file_media_info = self.get_tmdb_info(mtype=cache_info.get("type"),
                                                         tmdbid=cache_info.get("id"),
                                                         chinese=chinese,
                                                         append_to_response=append_to_response)
                    used_ai_priority = bool(file_media_info)
            if not used_ai_priority:
                ai_mtype, seaons, episodes, ai_tmdb_info = self.__search_chatgpt(
                    file_name=title,
                    mtype=meta_info.type,
                    subtitle=subtitle,
                    use_cache=cache,
                )
                if ai_tmdb_info:
                    self._apply_ai_meta(meta_info, ai_mtype, seaons, episodes, override=True, lock_mtype=bool(mtype))
                    file_media_info = ai_tmdb_info
                    if not file_media_info.get("genres"):
                        file_media_info = self.get_tmdb_info(mtype=file_media_info.get("media_type"),
                                                             tmdbid=file_media_info.get("id"),
                                                             chinese=chinese,
                                                             append_to_response=append_to_response)
                    if file_media_info and ai_cache_key:
                        self.__insert_media_cache(media_key=ai_cache_key,
                                                  file_media_info=file_media_info,
                                                  ai_season=seaons)
                    used_ai_priority = True
                else:
                    log.info("【Meta】AI优先识别未获取到结果，自动回退到常规TMDB识别：%s" % title)
                    if not has_reg_name:
                        log.warn("【Rmt】%s 未识别出有效信息！" % meta_info.org_string)
                        return None

        if not used_ai_priority:
            if not cache or not media_key or not self.meta.get_meta_data_by_key(media_key):
                # 缓存没有或者强制不使用缓存
                if has_reg_name:
                    if meta_info.type != MediaType.TV and not meta_info.year:
                        file_media_info = self.__search_multi_tmdb(file_media_name=meta_info.get_name())
                    else:
                        if meta_info.type == MediaType.TV:
                            # 确定是电视
                            file_media_info = self.__search_tmdb(file_media_name=meta_info.get_name(),
                                                                 first_media_year=meta_info.year,
                                                                 search_type=meta_info.type,
                                                                 media_year=meta_info.year,
                                                                 season_number=meta_info.begin_season
                                                                 )
                            if not file_media_info and meta_info.year and self._rmt_match_mode == MatchMode.NORMAL and not strict:
                                # 非严格模式下去掉年份再查一次
                                file_media_info = self.__search_tmdb(file_media_name=meta_info.get_name(),
                                                                     search_type=meta_info.type
                                                                     )
                        else:
                            # 有年份先按电影查
                            file_media_info = self.__search_tmdb(file_media_name=meta_info.get_name(),
                                                                 first_media_year=meta_info.year,
                                                                 search_type=MediaType.MOVIE
                                                                 )
                            # 没有再按电视剧查
                            if not file_media_info:
                                file_media_info = self.__search_tmdb(file_media_name=meta_info.get_name(),
                                                                     first_media_year=meta_info.year,
                                                                     search_type=MediaType.TV
                                                                     )
                            if not file_media_info and self._rmt_match_mode == MatchMode.NORMAL and not strict:
                                # 非严格模式下去掉年份和类型再查一次
                                file_media_info = self.__search_multi_tmdb(file_media_name=meta_info.get_name())
                    if not file_media_info and self._search_tmdbweb:
                        # 从网站查询
                        file_media_info = self.__search_tmdb_web(file_media_name=meta_info.get_name(),
                                                                 mtype=meta_info.type)
                if not file_media_info and ai_enable and not ai_priority:
                    # 未开启 AI 优先时的兜底 AI 识别
                    ai_mtype, seaons, episodes, file_media_info = self.__search_chatgpt(
                        file_name=title,
                        mtype=meta_info.type,
                        subtitle=subtitle,
                        use_cache=cache,
                    )
                    self._apply_ai_meta(meta_info, ai_mtype, seaons, episodes, override=False, lock_mtype=bool(mtype))
                if not file_media_info and has_reg_name and self._search_keyword:
                    # 关键字猜测
                    cache_name = cacheman["tmdb_supply"].get(meta_info.get_name())
                    is_movie = False
                    if not cache_name:
                        cache_name, is_movie = self.__search_engine(meta_info.get_name())
                        cacheman["tmdb_supply"].set(meta_info.get_name(), cache_name)
                    if cache_name:
                        log.info("【Meta】开始辅助查询：%s ..." % cache_name)
                        if is_movie:
                            file_media_info = self.__search_tmdb(file_media_name=cache_name, search_type=MediaType.MOVIE)
                        else:
                            file_media_info = self.__search_multi_tmdb(file_media_name=cache_name)
                if not file_media_info and not has_reg_name:
                    log.warn("【Rmt】%s 未识别出有效信息！" % meta_info.org_string)
                    return None
                # 补充全量信息
                if file_media_info and not file_media_info.get("genres"):
                    file_media_info = self.get_tmdb_info(mtype=file_media_info.get("media_type"),
                                                         tmdbid=file_media_info.get("id"),
                                                         chinese=chinese,
                                                         append_to_response=append_to_response)
                # 保存到缓存
                if file_media_info is not None and media_key:
                    self.__insert_media_cache(media_key=media_key,
                                              file_media_info=file_media_info)
            else:
                # 使用缓存信息
                cache_info = self.meta.get_meta_data_by_key(media_key)
                if cache_info.get("id"):
                    file_media_info = self.get_tmdb_info(mtype=cache_info.get("type"),
                                                         tmdbid=cache_info.get("id"),
                                                         chinese=chinese,
                                                         append_to_response=append_to_response)
                else:
                    file_media_info = None
        # 赋值TMDB信息并返回
        meta_info.set_tmdb_info(file_media_info)
        return meta_info

    def __insert_media_cache(self, media_key, file_media_info, ai_season=None):
        """
        将TMDB信息插入缓存
        """
        if file_media_info:
            # 缓存标题
            cache_title = file_media_info.get(
                "title") if file_media_info.get(
                "media_type") == MediaType.MOVIE else file_media_info.get("name")
            # 缓存年份
            cache_year = file_media_info.get('release_date') if file_media_info.get(
                "media_type") == MediaType.MOVIE else file_media_info.get('first_air_date')
            if cache_year:
                cache_year = cache_year[:4]
            cache_item = {
                "id": file_media_info.get("id"),
                "type": file_media_info.get("media_type"),
                "year": cache_year,
                "title": cache_title,
                "poster_path": file_media_info.get("poster_path"),
                "backdrop_path": file_media_info.get("backdrop_path")
            }
            if ai_season is not None:
                cache_item["ai_season"] = ai_season
            self.meta.update_meta_data({media_key: cache_item})
        else:
            self.meta.update_meta_data({media_key: {'id': 0}})

    def get_media_info_on_files(self,
                                file_list,
                                tmdb_info=None,
                                media_type=None,
                                season=None,
                                episode_format: EpisodeFormat = None,
                                language=None,
                                chinese=True,
                                append_to_response=None,
                                allow_smart_offset=True):
        """
        根据文件清单，搜刮TMDB信息，用于文件名称的识别
        :param file_list: 文件清单，如果是列表也可以是单个文件，也可以是一个目录
        :param tmdb_info: 如有传入TMDB信息则以该TMDB信息赋于所有文件，否则按名称从TMDB搜索，用于手工识别时传入
        :param media_type: 媒体类型：电影、电视剧、动漫，如有传入以该类型赋于所有文件，否则按名称从TMDB搜索并识别
        :param season: 季号，如有传入以该季号赋于所有文件，否则从名称中识别
        :param episode_format: EpisodeFormat
        :param language: 语言
        :param chinese: 原标题为英文时是否从别名中搜索中文名称
        :param append_to_response: 附加信息
        :return: 带有TMDB信息的每个文件对应的MetaInfo对象字典
        """
        # 存储文件路径与媒体的对应关系
        if not self.tmdb:
            log.error("【Meta】TMDB API Key 未设置！")
            return {}
        # 设置语言
        self.__set_language(language)
        # 返回结果
        return_media_infos = {}
        # 不是list的转为list
        if not isinstance(file_list, list):
            file_list = [file_list]
        # 多文件批量目录处理时：先处理普通正片再处理 OVA/SP 特典，使同目录特典可直接复用正片已识别出的番剧 TMDB 信息
        batch_tv_tmdb_info = tmdb_info if (tmdb_info and tmdb_info.get("media_type") != MediaType.MOVIE) else None
        special_dir_re = re.compile(r"^(?:SPs?|Specials?|OVAs?|OADs?|OAVs?|特典|映像特典|Season[\s._\-]*0+|S0+)$", re.I)

        def _is_special_path(fp):
            bname = os.path.basename(fp)
            pname = os.path.basename(os.path.dirname(fp))
            return self._is_special_name(bname) or bool(special_dir_re.match(pname or ""))

        ordered_files = (
            sorted(file_list, key=lambda fp: 1 if _is_special_path(fp) else 0)
            if len(file_list) > 1
            else list(file_list)
        )
        temp_media_infos = {}
        # 遍历每个文件，看得出来的名称是不是不一样，不一样的先搜索媒体信息
        for file_path in ordered_files:
            try:
                if not os.path.exists(file_path):
                    log.warn("【Meta】%s 不存在" % file_path)
                    continue
                # 解析媒体名称
                # 先用自己的名称
                file_name = os.path.basename(file_path)
                parent_name = os.path.basename(os.path.dirname(file_path))
                parent_parent_name = os.path.basename(PathUtils.get_parent_paths(file_path, 2))
                # 过滤掉蓝光原盘目录下的子文件
                if not os.path.isdir(file_path) \
                        and PathUtils.get_bluray_dir(file_path):
                    log.info("【Meta】%s 跳过蓝光原盘文件：" % file_path)
                    continue
                # 没有自带TMDB信息
                if not tmdb_info:
                    # 识别名称
                    meta_info = MetaInfo(title=file_name, filePath=file_path)
                    # 识别不到则使用上级的名称
                    if not meta_info.get_name() or not meta_info.year:
                        parent_info = MetaInfo(parent_name)
                        if not parent_info.get_name() or not parent_info.year:
                            parent_parent_info = MetaInfo(parent_parent_name)
                            parent_info.type = parent_parent_info.type if parent_parent_info.type and parent_info.type != MediaType.TV else parent_info.type
                            parent_info.cn_name = parent_parent_info.cn_name if parent_parent_info.cn_name else parent_info.cn_name
                            parent_info.en_name = parent_parent_info.en_name if parent_parent_info.en_name else parent_info.en_name
                            parent_info.year = parent_parent_info.year if parent_parent_info.year else parent_info.year
                            parent_info.begin_season = NumberUtils.max_ele(parent_info.begin_season,
                                                                           parent_parent_info.begin_season)
                        if not meta_info.get_name():
                            meta_info.cn_name = parent_info.cn_name
                            meta_info.en_name = parent_info.en_name
                        if not meta_info.year:
                            meta_info.year = parent_info.year
                        if parent_info.type and parent_info.type == MediaType.TV \
                                and meta_info.type != MediaType.TV:
                            meta_info.type = parent_info.type
                        if meta_info.type == MediaType.TV:
                            meta_info.begin_season = NumberUtils.max_ele(parent_info.begin_season,
                                                                         meta_info.begin_season)
                    ai_enable, ai_priority = self._get_ai_flags()
                    is_special_item = _is_special_path(file_path)
                    # 多文件目录下若正片已成功识别出番剧 TMDB 信息，同目录的 OVA/特典 直接继承该番剧信息，免重复请求且避免进未识别
                    if is_special_item and batch_tv_tmdb_info:
                        meta_info.type = MediaType.TV
                        meta_info.set_season(0)
                        meta_info.set_tmdb_info(batch_tv_tmdb_info)
                        temp_media_infos[file_path] = meta_info
                        continue
                    if (not meta_info.get_name() or not meta_info.type) and not ai_enable:
                        log.warn("【Rmt】%s 未识别出有效信息！" % meta_info.org_string)
                        continue
                    if not meta_info.type:
                        meta_info.type = media_type or MediaType.MOVIE

                    file_media_info = None
                    used_ai_priority = False
                    has_reg_name = bool(meta_info.get_name())
                    media_key = self.__make_cache_key(meta_info) if has_reg_name else None

                    # 开启「优先使用 AI 识别」时：先走 AI 识别（同一剧集季若已提取到集号且非特典则复用 [AI] 缓存以节省配额），失败回退常规 TMDB
                    if ai_priority:
                        is_special = self._is_special_name(file_name)
                        can_reuse_ai_cache = has_reg_name and not is_special and (
                            meta_info.type == MediaType.MOVIE or meta_info.begin_episode is not None
                        )
                        ai_cache_key = f"[AI]{media_key}" if can_reuse_ai_cache else None
                        if ai_cache_key and self.meta.get_meta_data_by_key(ai_cache_key):
                            cache_info = self.meta.get_meta_data_by_key(ai_cache_key)
                            if cache_info.get("id"):
                                if cache_info.get("type") and not media_type:
                                    meta_info.type = cache_info.get("type")
                                if cache_info.get("ai_season") is not None:
                                    meta_info.set_season(cache_info.get("ai_season"))
                                file_media_info = self.get_tmdb_info(mtype=cache_info.get("type"),
                                                                     tmdbid=cache_info.get("id"),
                                                                     chinese=chinese,
                                                                     append_to_response=append_to_response)
                                used_ai_priority = bool(file_media_info)
                        if not used_ai_priority:
                            ai_mtype, seaons, episodes, ai_tmdb_info = self.__search_chatgpt(
                                file_name=file_path,
                                mtype=meta_info.type,
                            )
                            if ai_tmdb_info:
                                self._apply_ai_meta(
                                    meta_info, ai_mtype, seaons, episodes,
                                    override=True, lock_mtype=bool(media_type),
                                )
                                file_media_info = ai_tmdb_info
                                if not file_media_info.get("genres"):
                                    file_media_info = self.get_tmdb_info(mtype=file_media_info.get("media_type"),
                                                                         tmdbid=file_media_info.get("id"),
                                                                         chinese=chinese,
                                                                         append_to_response=append_to_response)
                                if file_media_info and ai_cache_key:
                                    self.__insert_media_cache(media_key=ai_cache_key,
                                                              file_media_info=file_media_info,
                                                              ai_season=seaons)
                                used_ai_priority = True
                            else:
                                log.info("【Meta】AI优先识别未获取到结果，自动回退到常规TMDB识别：%s" % file_name)
                                if not has_reg_name:
                                    log.warn("【Rmt】%s 未识别出有效信息！" % meta_info.org_string)
                                    continue

                    # 匹配缓存及常规TMDB（未开启AI优先，或AI优先失败回退时执行）
                    if not used_ai_priority:
                        if not media_key or not self.meta.get_meta_data_by_key(media_key):
                            # 没有缓存数据
                            if has_reg_name:
                                file_media_info = self.__search_tmdb(file_media_name=meta_info.get_name(),
                                                                     first_media_year=meta_info.year,
                                                                     search_type=meta_info.type,
                                                                     media_year=meta_info.year,
                                                                     season_number=meta_info.begin_season)
                                if not file_media_info:
                                    if self._rmt_match_mode == MatchMode.NORMAL:
                                        # 去掉年份再查一次，有可能是年份错误
                                        file_media_info = self.__search_tmdb(file_media_name=meta_info.get_name(),
                                                                             search_type=meta_info.type)
                            if not file_media_info and ai_enable and not ai_priority:
                                # 未开启 AI 优先时的兜底 AI 识别
                                ai_mtype, seaons, episodes, file_media_info = self.__search_chatgpt(
                                    file_name=file_path,
                                    mtype=meta_info.type,
                                )
                                self._apply_ai_meta(
                                    meta_info, ai_mtype, seaons, episodes,
                                    override=False, lock_mtype=bool(media_type),
                                )
                            if not file_media_info and has_reg_name and self._search_keyword:
                                cache_name = cacheman["tmdb_supply"].get(meta_info.get_name())
                                is_movie = False
                                if not cache_name:
                                    cache_name, is_movie = self.__search_engine(meta_info.get_name())
                                    cacheman["tmdb_supply"].set(meta_info.get_name(), cache_name)
                                if cache_name:
                                    log.info("【Meta】开始辅助查询：%s ..." % cache_name)
                                    if is_movie:
                                        file_media_info = self.__search_tmdb(file_media_name=cache_name,
                                                                             search_type=MediaType.MOVIE)
                                    else:
                                        file_media_info = self.__search_multi_tmdb(file_media_name=cache_name)
                            if not file_media_info and not has_reg_name:
                                log.warn("【Rmt】%s 未识别出有效信息！" % meta_info.org_string)
                                continue
                            # 补全TMDB信息
                            if file_media_info and not file_media_info.get("genres"):
                                file_media_info = self.get_tmdb_info(mtype=file_media_info.get("media_type"),
                                                                     tmdbid=file_media_info.get("id"),
                                                                     chinese=chinese,
                                                                     append_to_response=append_to_response)
                            # 保存到缓存
                            if file_media_info is not None and media_key:
                                self.__insert_media_cache(media_key=media_key,
                                                          file_media_info=file_media_info)
                        else:
                            # 使用缓存信息
                            cache_info = self.meta.get_meta_data_by_key(media_key)
                            if cache_info.get("id"):
                                file_media_info = self.get_tmdb_info(mtype=cache_info.get("type"),
                                                                     tmdbid=cache_info.get("id"),
                                                                     chinese=chinese,
                                                                     append_to_response=append_to_response)
                            else:
                                # 缓存为未识别
                                file_media_info = None
                    # 赋值TMDB信息
                    if not file_media_info and is_special_item and batch_tv_tmdb_info:
                        file_media_info = batch_tv_tmdb_info
                        meta_info.type = MediaType.TV
                        meta_info.set_season(0)
                    meta_info.set_tmdb_info(file_media_info)
                    if file_media_info and meta_info.type != MediaType.MOVIE and not is_special_item:
                        batch_tv_tmdb_info = file_media_info
                # 自带TMDB信息
                else:
                    meta_info = MetaInfo(title=file_name, mtype=media_type, filePath=file_path)
                    meta_info.set_tmdb_info(tmdb_info)
                    if _is_special_path(file_path) and meta_info.type != MediaType.MOVIE:
                        meta_info.set_season(0)
                    elif season and meta_info.type != MediaType.MOVIE and meta_info.begin_season is None:
                        meta_info.begin_season = int(season)
                    elif season and meta_info.type != MediaType.MOVIE and not re.search(r"(?:S\d{1,2}|Season\s*\d+|第\s*[0-9一二三四五六七八九十]+\s*[季期])", file_name, re.I):
                        meta_info.begin_season = int(season)
                    if episode_format:
                        begin_ep, end_ep, part = episode_format.split_episode(file_name)
                        if begin_ep is not None:
                            meta_info.begin_episode = begin_ep
                            meta_info.part = part
                            if end_ep is not None and end_ep != begin_ep:
                                meta_info.end_episode = end_ep
                                meta_info.total_episodes = (end_ep - begin_ep) + 1 if end_ep > begin_ep else 1
                            else:
                                meta_info.end_episode = None
                                meta_info.total_episodes = 1
                        elif end_ep is not None:
                            meta_info.end_episode = end_ep
                    # 加入缓存
                    self.save_rename_cache(file_name, tmdb_info)
                # 按文件路程存储
                temp_media_infos[file_path] = meta_info
            except Exception as err:
                print(str(err))
                log.error("【Rmt】发生错误：%s - %s" % (str(err), traceback.format_exc()))
        # 若启用了全局智能季集偏移换算且未被单任务禁用，对本批次已识别的剧集统一执行双向季集对齐
        if allow_smart_offset and self.is_smart_offset_enabled() and temp_media_infos:
            by_tid = {}
            for fp, mi in temp_media_infos.items():
                if (
                    mi
                    and mi.type != MediaType.MOVIE
                    and getattr(mi, "tmdb_info", None)
                    and mi.begin_episode is not None
                    and mi.begin_season != 0
                    and not _is_special_path(fp)
                ):
                    tid = str(mi.tmdb_info.get("id") or "")
                    if tid:
                        by_tid.setdefault(tid, []).append((fp, mi))

            for tid, pairs in by_tid.items():
                local_sea_eps = {}
                for _, mi in pairs:
                    s_val = int(mi.begin_season if mi.begin_season is not None else 1)
                    if s_val > 0 and mi.begin_episode is not None:
                        local_sea_eps.setdefault(s_val, set()).add(int(mi.begin_episode))
                        if mi.end_episode is not None:
                            local_sea_eps[s_val].add(int(mi.end_episode))
                local_sea_counts = {s_k: len(ep_set) for s_k, ep_set in local_sea_eps.items()}
                local_sea_max_ep = {s_k: max(ep_set) for s_k, ep_set in local_sea_eps.items() if ep_set}
                min_ep_by_sea = {s_k: min(ep_set) for s_k, ep_set in local_sea_eps.items() if ep_set}
                max_ep_by_sea = {s_k: max(ep_set) for s_k, ep_set in local_sea_eps.items() if ep_set}

                for fp, mi in pairs:
                    cur_s = int(mi.begin_season if mi.begin_season is not None else 1)
                    new_s, new_b_ep, new_e_ep = self.map_episode_with_tmdb_seasons(
                        tmdb_info=mi.tmdb_info,
                        cur_season=cur_s,
                        begin_ep=mi.begin_episode,
                        end_ep=mi.end_episode,
                        local_season_counts=local_sea_counts,
                        local_season_max_ep=local_sea_max_ep,
                        min_ep_in_season=min_ep_by_sea.get(cur_s),
                        max_ep_in_season=max_ep_by_sea.get(cur_s),
                        sample_name=os.path.basename(fp),
                    )
                    if new_s != cur_s:
                        mi.set_season(new_s)
                    else:
                        mi.begin_season = new_s
                    mi.begin_episode = new_b_ep
                    mi.end_episode = new_e_ep
                    if new_b_ep is not None:
                        if new_e_ep is not None and new_e_ep > new_b_ep:
                            mi.total_episodes = (new_e_ep - new_b_ep) + 1
                        else:
                            mi.total_episodes = 1

        # 按传入顺序返回
        for orig_fp in file_list:
            if orig_fp in temp_media_infos:
                return_media_infos[orig_fp] = temp_media_infos[orig_fp]
        return return_media_infos

    def __dict_tmdbpersons(self, infos, chinese=True):
        """
        TMDB人员信息转为字典
        """
        if not infos:
            return []
        ret_infos = []
        for info in infos:
            if chinese:
                name = self.get_tmdbperson_chinese_name(person_id=info.get("id")) or info.get("name")
            else:
                name = info.get("name")
            tmdbid = info.get("id")
            image = Config().get_tmdbimage_url(info.get("profile_path"), prefix="h632") \
                if info.get("profile_path") else ""
            ret_infos.append({
                "id": tmdbid,
                "name": name,
                "role": info.get("name") if info.get("name") != name else "",
                "image": image
            })
        return ret_infos

    @staticmethod
    def __dict_tmdbinfos(infos, mtype=None, poster_filter=False):
        """
        TMDB电影信息转为字典
        """
        if not infos:
            return []
        ret_infos = []
        for info in infos:
            tmdbid = info.get("id")
            vote = round(float(info.get("vote_average")), 1) if info.get("vote_average") else 0,
            image = Config().get_tmdbimage_url(info.get("poster_path"))
            if poster_filter and not image:
                continue
            overview = info.get("overview")
            if mtype:
                media_type = mtype.value
                year = info.get("release_date")[0:4] if info.get(
                    "release_date") and mtype == MediaType.MOVIE else info.get(
                    "first_air_date")[0:4] if info.get(
                    "first_air_date") else ""
                typestr = 'MOV' if mtype == MediaType.MOVIE else 'TV'
                title = info.get("title") if mtype == MediaType.MOVIE else info.get("name")
            else:
                media_type = MediaType.MOVIE.value if info.get(
                    "media_type") == "movie" else MediaType.TV.value
                year = info.get("release_date")[0:4] if info.get(
                    "release_date") and info.get(
                    "media_type") == "movie" else info.get(
                    "first_air_date")[0:4] if info.get(
                    "first_air_date") else ""
                typestr = 'MOV' if info.get("media_type") == "movie" else 'TV'
                title = info.get("title") if info.get("media_type") == "movie" else info.get("name")

            ret_infos.append({
                'id': tmdbid,
                'orgid': tmdbid,
                'tmdbid': tmdbid,
                'title': title,
                'type': typestr,
                'media_type': media_type,
                'year': year,
                'vote': vote,
                'image': image,
                'overview': overview
            })

        return ret_infos

    def get_tmdb_hot_movies(self, page):
        """
        获取热门电影
        :param page: 第几页
        :return: TMDB信息列表
        """
        if not self.movie:
            return []
        return self.__dict_tmdbinfos(self.movie.popular(page), MediaType.MOVIE)

    def get_tmdb_hot_tvs(self, page):
        """
        获取热门电视剧
        :param page: 第几页
        :return: TMDB信息列表
        """
        if not self.tv:
            return []
        return self.__dict_tmdbinfos(self.tv.popular(page), MediaType.TV)

    def get_tmdb_new_movies(self, page):
        """
        获取最新电影
        :param page: 第几页
        :return: TMDB信息列表
        """
        if not self.movie:
            return []
        return self.__dict_tmdbinfos(self.movie.now_playing(page), MediaType.MOVIE)

    def get_tmdb_new_tvs(self, page):
        """
        获取最新电视剧
        :param page: 第几页
        :return: TMDB信息列表
        """
        if not self.tv:
            return []
        return self.__dict_tmdbinfos(self.tv.on_the_air(page), MediaType.TV)

    def get_tmdb_upcoming_movies(self, page):
        """
        获取即将上映电影
        :param page: 第几页
        :return: TMDB信息列表
        """
        if not self.movie:
            return []
        return self.__dict_tmdbinfos(self.movie.upcoming(page), MediaType.MOVIE)

    def get_tmdb_trending_all_week(self, page=1):
        """
        获取即将上映电影
        :param page: 第几页
        :return: TMDB信息列表
        """
        if not self.movie:
            return []
        return self.__dict_tmdbinfos(self.trending.all_week(page=page))

    def __get_tmdb_movie_detail(self, tmdbid, append_to_response=None):
        """
        获取电影的详情
        :param tmdbid: TMDB ID
        :return: TMDB信息
        """
        """
        {
          "adult": false,
          "backdrop_path": "/r9PkFnRUIthgBp2JZZzD380MWZy.jpg",
          "belongs_to_collection": {
            "id": 94602,
            "name": "穿靴子的猫（系列）",
            "poster_path": "/anHwj9IupRoRZZ98WTBvHpTiE6A.jpg",
            "backdrop_path": "/feU1DWV5zMWxXUHJyAIk3dHRQ9c.jpg"
          },
          "budget": 90000000,
          "genres": [
            {
              "id": 16,
              "name": "动画"
            },
            {
              "id": 28,
              "name": "动作"
            },
            {
              "id": 12,
              "name": "冒险"
            },
            {
              "id": 35,
              "name": "喜剧"
            },
            {
              "id": 10751,
              "name": "家庭"
            },
            {
              "id": 14,
              "name": "奇幻"
            }
          ],
          "homepage": "",
          "id": 315162,
          "imdb_id": "tt3915174",
          "original_language": "en",
          "original_title": "Puss in Boots: The Last Wish",
          "overview": "时隔11年，臭屁自大又爱卖萌的猫大侠回来了！如今的猫大侠（安东尼奥·班德拉斯 配音），依旧幽默潇洒又不拘小节、数次“花式送命”后，九条命如今只剩一条，于是不得不请求自己的老搭档兼“宿敌”——迷人的软爪妞（萨尔玛·海耶克 配音）来施以援手来恢复自己的九条生命。",
          "popularity": 8842.129,
          "poster_path": "/rnn30OlNPiC3IOoWHKoKARGsBRK.jpg",
          "production_companies": [
            {
              "id": 33,
              "logo_path": "/8lvHyhjr8oUKOOy2dKXoALWKdp0.png",
              "name": "Universal Pictures",
              "origin_country": "US"
            },
            {
              "id": 521,
              "logo_path": "/kP7t6RwGz2AvvTkvnI1uteEwHet.png",
              "name": "DreamWorks Animation",
              "origin_country": "US"
            }
          ],
          "production_countries": [
            {
              "iso_3166_1": "US",
              "name": "United States of America"
            }
          ],
          "release_date": "2022-12-07",
          "revenue": 260725470,
          "runtime": 102,
          "spoken_languages": [
            {
              "english_name": "English",
              "iso_639_1": "en",
              "name": "English"
            },
            {
              "english_name": "Spanish",
              "iso_639_1": "es",
              "name": "Español"
            }
          ],
          "status": "Released",
          "tagline": "",
          "title": "穿靴子的猫2",
          "video": false,
          "vote_average": 8.614,
          "vote_count": 2291
        }
        """
        if not self.movie:
            return {}
        try:
            lang_key = str(getattr(self.tmdb, "language", "") or "")
            app_key = str(append_to_response or "")
            cache_key = ("movie", str(tmdbid), lang_key, app_key)
            now = time.time()
            cached = self._tmdb_detail_cache.get(cache_key)
            if not cached and not app_key:
                cached = self._tmdb_detail_cache.get(("movie", str(tmdbid), lang_key, "all"))
            if cached and cached[0] > now and self._is_map_like(cached[1]):
                return self._copy_tmdb_obj(cached[1])

            log.info("【Meta】正在查询TMDB电影：%s ..." % tmdbid)
            tmdbinfo = self.movie.details(tmdbid, append_to_response)
            if tmdbinfo:
                log.info(f"【Meta】{tmdbid} 查询结果：{tmdbinfo.get('title')}")
                if self._is_map_like(tmdbinfo):
                    if len(self._tmdb_detail_cache) >= 512:
                        self._tmdb_detail_cache.pop(next(iter(self._tmdb_detail_cache)), None)
                    self._tmdb_detail_cache[cache_key] = (now + self._TMDB_DETAIL_TTL, self._copy_tmdb_obj(tmdbinfo))
                    return self._copy_tmdb_obj(tmdbinfo)
            return tmdbinfo or {}
        except Exception as e:
            print(str(e))
            return None

    def __get_tmdb_tv_detail(self, tmdbid, append_to_response=None):
        """
        获取电视剧的详情
        :param tmdbid: TMDB ID
        :return: TMDB信息
        """
        """
        {
          "adult": false,
          "backdrop_path": "/uDgy6hyPd82kOHh6I95FLtLnj6p.jpg",
          "created_by": [
            {
              "id": 35796,
              "credit_id": "5e84f06a3344c600153f6a57",
              "name": "Craig Mazin",
              "gender": 2,
              "profile_path": "/uEhna6qcMuyU5TP7irpTUZ2ZsZc.jpg"
            },
            {
              "id": 1295692,
              "credit_id": "5e84f03598f1f10016a985c0",
              "name": "Neil Druckmann",
              "gender": 2,
              "profile_path": "/bVUsM4aYiHbeSYE1xAw2H5Z1ANU.jpg"
            }
          ],
          "episode_run_time": [],
          "first_air_date": "2023-01-15",
          "genres": [
            {
              "id": 18,
              "name": "剧情"
            },
            {
              "id": 10765,
              "name": "Sci-Fi & Fantasy"
            },
            {
              "id": 10759,
              "name": "动作冒险"
            }
          ],
          "homepage": "https://www.hbo.com/the-last-of-us",
          "id": 100088,
          "in_production": true,
          "languages": [
            "en"
          ],
          "last_air_date": "2023-01-15",
          "last_episode_to_air": {
            "air_date": "2023-01-15",
            "episode_number": 1,
            "id": 2181581,
            "name": "当你迷失在黑暗中",
            "overview": "在一场全球性的流行病摧毁了文明之后，一个顽强的幸存者负责照顾一个 14 岁的小女孩，她可能是人类最后的希望。",
            "production_code": "",
            "runtime": 81,
            "season_number": 1,
            "show_id": 100088,
            "still_path": "/aRquEWm8wWF1dfa9uZ1TXLvVrKD.jpg",
            "vote_average": 8,
            "vote_count": 33
          },
          "name": "最后生还者",
          "next_episode_to_air": {
            "air_date": "2023-01-22",
            "episode_number": 2,
            "id": 4071039,
            "name": "虫草变异菌",
            "overview": "",
            "production_code": "",
            "runtime": 55,
            "season_number": 1,
            "show_id": 100088,
            "still_path": "/jkUtYTmeap6EvkHI4n0j5IRFrIr.jpg",
            "vote_average": 10,
            "vote_count": 1
          },
          "networks": [
            {
              "id": 49,
              "name": "HBO",
              "logo_path": "/tuomPhY2UtuPTqqFnKMVHvSb724.png",
              "origin_country": "US"
            }
          ],
          "number_of_episodes": 9,
          "number_of_seasons": 1,
          "origin_country": [
            "US"
          ],
          "original_language": "en",
          "original_name": "The Last of Us",
          "overview": "不明真菌疫情肆虐之后的美国，被真菌感染的人都变成了可怕的怪物，乔尔（Joel）为了换回武器答应将小女孩儿艾莉（Ellie）送到指定地点，由此开始了两人穿越美国的漫漫旅程。",
          "popularity": 5585.639,
          "poster_path": "/nOY3VBFO0VnlN9nlRombnMTztyh.jpg",
          "production_companies": [
            {
              "id": 3268,
              "logo_path": "/tuomPhY2UtuPTqqFnKMVHvSb724.png",
              "name": "HBO",
              "origin_country": "US"
            },
            {
              "id": 11073,
              "logo_path": "/aCbASRcI1MI7DXjPbSW9Fcv9uGR.png",
              "name": "Sony Pictures Television Studios",
              "origin_country": "US"
            },
            {
              "id": 23217,
              "logo_path": "/kXBZdQigEf6QiTLzo6TFLAa7jKD.png",
              "name": "Naughty Dog",
              "origin_country": "US"
            },
            {
              "id": 115241,
              "logo_path": null,
              "name": "The Mighty Mint",
              "origin_country": "US"
            },
            {
              "id": 119645,
              "logo_path": null,
              "name": "Word Games",
              "origin_country": "US"
            },
            {
              "id": 125281,
              "logo_path": "/3hV8pyxzAJgEjiSYVv1WZ0ZYayp.png",
              "name": "PlayStation Productions",
              "origin_country": "US"
            }
          ],
          "production_countries": [
            {
              "iso_3166_1": "US",
              "name": "United States of America"
            }
          ],
          "seasons": [
            {
              "air_date": "2023-01-15",
              "episode_count": 9,
              "id": 144593,
              "name": "第 1 季",
              "overview": "",
              "poster_path": "/aUQKIpZZ31KWbpdHMCmaV76u78T.jpg",
              "season_number": 1
            }
          ],
          "spoken_languages": [
            {
              "english_name": "English",
              "iso_639_1": "en",
              "name": "English"
            }
          ],
          "status": "Returning Series",
          "tagline": "",
          "type": "Scripted",
          "vote_average": 8.924,
          "vote_count": 601
        }
        """
        if not self.tv:
            return {}
        try:
            lang_key = str(getattr(self.tmdb, "language", "") or "")
            app_key = str(append_to_response or "")
            cache_key = ("tv", str(tmdbid), lang_key, app_key)
            now = time.time()
            cached = self._tmdb_detail_cache.get(cache_key)
            if not cached and not app_key:
                cached = self._tmdb_detail_cache.get(("tv", str(tmdbid), lang_key, "all"))
            if cached and cached[0] > now and self._is_map_like(cached[1]):
                return self._copy_tmdb_obj(cached[1])

            log.info("【Meta】正在查询TMDB电视剧：%s ..." % tmdbid)
            tmdbinfo = self.tv.details(tmdbid, append_to_response)
            if tmdbinfo:
                log.info(f"【Meta】{tmdbid} 查询结果：{tmdbinfo.get('name')}")
                if self._is_map_like(tmdbinfo):
                    if len(self._tmdb_detail_cache) >= 512:
                        self._tmdb_detail_cache.pop(next(iter(self._tmdb_detail_cache)), None)
                    self._tmdb_detail_cache[cache_key] = (now + self._TMDB_DETAIL_TTL, self._copy_tmdb_obj(tmdbinfo))
                    return self._copy_tmdb_obj(tmdbinfo)
            return tmdbinfo or {}
        except Exception as e:
            print(str(e))
            return None

    def get_tmdb_tv_season_detail(self, tmdbid, season: int):
        """
        获取电视剧季的详情
        :param tmdbid: TMDB ID
        :param season: 季，数字
        :return: TMDB信息
        """
        """
        {
          "_id": "5e614cd3357c00001631a6ef",
          "air_date": "2023-01-15",
          "episodes": [
            {
              "air_date": "2023-01-15",
              "episode_number": 1,
              "id": 2181581,
              "name": "当你迷失在黑暗中",
              "overview": "在一场全球性的流行病摧毁了文明之后，一个顽强的幸存者负责照顾一个 14 岁的小女孩，她可能是人类最后的希望。",
              "production_code": "",
              "runtime": 81,
              "season_number": 1,
              "show_id": 100088,
              "still_path": "/aRquEWm8wWF1dfa9uZ1TXLvVrKD.jpg",
              "vote_average": 8,
              "vote_count": 33,
              "crew": [
                {
                  "job": "Writer",
                  "department": "Writing",
                  "credit_id": "619c370063536a00619a08ee",
                  "adult": false,
                  "gender": 2,
                  "id": 35796,
                  "known_for_department": "Writing",
                  "name": "Craig Mazin",
                  "original_name": "Craig Mazin",
                  "popularity": 15.211,
                  "profile_path": "/uEhna6qcMuyU5TP7irpTUZ2ZsZc.jpg"
                },
              ],
              "guest_stars": [
                {
                  "character": "Marlene",
                  "credit_id": "63c4ca5e5f2b8d00aed539fc",
                  "order": 500,
                  "adult": false,
                  "gender": 1,
                  "id": 1253388,
                  "known_for_department": "Acting",
                  "name": "Merle Dandridge",
                  "original_name": "Merle Dandridge",
                  "popularity": 21.679,
                  "profile_path": "/lKwHdTtDf6NGw5dUrSXxbfkZLEk.jpg"
                }
              ]
            },
          ],
          "name": "第 1 季",
          "overview": "",
          "id": 144593,
          "poster_path": "/aUQKIpZZ31KWbpdHMCmaV76u78T.jpg",
          "season_number": 1
        }
        """
        if not self.tv:
            return {}
        try:
            lang_key = str(getattr(self.tmdb, "language", "") or "") if self.tmdb else ""
            cache_key = ("tv_season", str(tmdbid), int(season), lang_key)
            now = time.time()
            cached = self._tmdb_detail_cache.get(cache_key)
            if cached and cached[0] > now and self._is_map_like(cached[1]):
                return self._copy_tmdb_obj(cached[1])

            log.info("【Meta】正在查询TMDB电视剧：%s，季：%s ..." % (tmdbid, season))
            tmdbinfo = self.tv.season_details(tmdbid, season)
            if tmdbinfo and self._is_map_like(tmdbinfo):
                if len(self._tmdb_detail_cache) >= 512:
                    self._tmdb_detail_cache.pop(next(iter(self._tmdb_detail_cache)), None)
                self._tmdb_detail_cache[cache_key] = (now + self._TMDB_DETAIL_TTL, self._copy_tmdb_obj(tmdbinfo))
                return self._copy_tmdb_obj(tmdbinfo)
            return tmdbinfo or {}
        except Exception as e:
            print(str(e))
            return {}

    def clear_tmdb_detail_cache(self, tmdbid=None):
        """
        清理指定或全部 TMDB 详情与季分集缓存（供手动重新拉取或周常刷新时获取最新数据）
        """
        if tmdbid is None:
            self._tmdb_detail_cache.clear()
            self._season_ep_cache.clear()
            return
        tid = str(tmdbid).strip()
        if not tid:
            return
        for k in [k for k in list(self._tmdb_detail_cache.keys()) if len(k) >= 2 and str(k[1]) == tid]:
            self._tmdb_detail_cache.pop(k, None)
        for k in [k for k in list(self._season_ep_cache.keys()) if len(k) >= 1 and str(k[0]) == tid]:
            self._season_ep_cache.pop(k, None)

    def get_tmdb_tv_seasons_byid(self, tmdbid):
        """
        根据TMDB查询TMDB电视剧的所有季
        """
        if not tmdbid:
            return []
        return self.get_tmdb_tv_seasons(
            tv_info=self.__get_tmdb_tv_detail(
                tmdbid=tmdbid
            )
        )

    @staticmethod
    def get_tmdb_tv_seasons(tv_info):
        """
        查询TMDB电视剧的所有季
        :param tv_info: TMDB 的季信息
        :return: 带有season_number、episode_count 的每季总集数的字典列表
        """
        """
        "seasons": [
            {
              "air_date": "2006-01-08",
              "episode_count": 11,
              "id": 3722,
              "name": "特别篇",
              "overview": "",
              "poster_path": "/snQYndfsEr3Sto2jOmkmsQuUXAQ.jpg",
              "season_number": 0
            },
            {
              "air_date": "2005-03-27",
              "episode_count": 9,
              "id": 3718,
              "name": "第 1 季",
              "overview": "",
              "poster_path": "/foM4ImvUXPrD2NvtkHyixq5vhPx.jpg",
              "season_number": 1
            }
        ]
        """
        if not tv_info:
            return []
        ret_info = []
        for info in tv_info.get("seasons") or []:
            if not info.get("season_number"):
                continue
            ret_info.append({
                "air_date": info.get("air_date"),
                "episode_count": info.get("episode_count"),
                "id": info.get("id"),
                "name": info.get("name"),
                "overview": info.get("overview"),
                "poster_path": Config().get_tmdbimage_url(info.get("poster_path")) if info.get("poster_path") else "",
                "season_number": info.get("season_number")
            })
        ret_info.reverse()
        return ret_info

    def get_tmdb_season_episodes(self, tmdbid, season: int):
        """
        :param: tmdbid: TMDB ID
        :param: season: 季号
        """
        """
        从TMDB的季集信息中获得某季的集信息
        """
        """
        "episodes": [
            {
              "air_date": "2023-01-15",
              "episode_number": 1,
              "id": 2181581,
              "name": "当你迷失在黑暗中",
              "overview": "在一场全球性的流行病摧毁了文明之后，一个顽强的幸存者负责照顾一个 14 岁的小女孩，她可能是人类最后的希望。",
              "production_code": "",
              "runtime": 81,
              "season_number": 1,
              "show_id": 100088,
              "still_path": "/aRquEWm8wWF1dfa9uZ1TXLvVrKD.jpg",
              "vote_average": 8,
              "vote_count": 33
            },
          ]
        """
        if not tmdbid:
            return []
        season_info = self.get_tmdb_tv_season_detail(tmdbid=tmdbid, season=season)
        if not season_info:
            return []
        ret_info = []
        for info in season_info.get("episodes") or []:
            ret_info.append({
                "air_date": info.get("air_date"),
                "episode_number": info.get("episode_number"),
                "id": info.get("id"),
                "name": info.get("name"),
                "overview": info.get("overview"),
                "production_code": info.get("production_code"),
                "runtime": info.get("runtime"),
                "season_number": info.get("season_number"),
                "show_id": info.get("show_id"),
                "still_path": Config().get_tmdbimage_url(info.get("still_path")) if info.get("still_path") else "",
                "vote_average": info.get("vote_average")
            })
        ret_info.reverse()
        return ret_info

    def get_tmdb_backdrop(self, mtype, tmdbid):
        """
        获取TMDB的背景图
        """
        if not tmdbid:
            return ""
        tmdbinfo = self.get_tmdb_info(mtype=mtype,
                                      tmdbid=tmdbid,
                                      append_to_response="images",
                                      chinese=False)
        if not tmdbinfo:
            return ""
        results = self.get_tmdb_backdrops(tmdbinfo=tmdbinfo, original=False)
        return results[0] if results else ""

    @staticmethod
    def get_tmdb_backdrops(tmdbinfo, original=True):
        """
        获取TMDB的背景图
        """
        """
        {
          "backdrops": [
            {
              "aspect_ratio": 1.778,
              "height": 2160,
              "iso_639_1": "en",
              "file_path": "/qUroDlCDUMwRWbkyjZGB9THkMgZ.jpg",
              "vote_average": 5.312,
              "vote_count": 1,
              "width": 3840
            },
            {
              "aspect_ratio": 1.778,
              "height": 2160,
              "iso_639_1": "en",
              "file_path": "/iyxvxEQIfQjzJJTfszZxmH5UV35.jpg",
              "vote_average": 0,
              "vote_count": 0,
              "width": 3840
            },
            {
              "aspect_ratio": 1.778,
              "height": 720,
              "iso_639_1": "en",
              "file_path": "/8SRY6IcMKO1E5p83w7bjvcqklp9.jpg",
              "vote_average": 0,
              "vote_count": 0,
              "width": 1280
            },
            {
              "aspect_ratio": 1.778,
              "height": 1080,
              "iso_639_1": "en",
              "file_path": "/erkJ7OxJWFdLBOcn2MvIdhTLHTu.jpg",
              "vote_average": 0,
              "vote_count": 0,
              "width": 1920
            }
          ]
        }
        """
        if not tmdbinfo:
            return []
        prefix_url = Config().get_tmdbimage_url(r"%s", prefix="original") \
            if original else Config().get_tmdbimage_url(r"%s")
        backdrops = tmdbinfo.get("images", {}).get("backdrops") or []
        result = [prefix_url % backdrop.get("file_path") for backdrop in backdrops]
        result.append(prefix_url % tmdbinfo.get("backdrop_path"))
        return result

    @staticmethod
    def get_tmdb_season_episodes_num(tv_info, season: int):
        """
        从TMDB的季信息中获得具体季有多少集
        :param season: 季号，数字
        :param tv_info: 已获取的TMDB季的信息
        :return: 该季的总集数
        """
        if not tv_info:
            return 0
        seasons = tv_info.get("seasons")
        if not seasons:
            return 0
        for sea in seasons:
            if sea.get("season_number") == int(season):
                return int(sea.get("episode_count"))
        return 0

    @staticmethod
    def __dict_media_crews(crews):
        """
        字典化媒体工作人员
        """
        return [{
            "id": crew.get("id"),
            "gender": crew.get("gender"),
            "known_for_department": crew.get("known_for_department"),
            "name": crew.get("name"),
            "original_name": crew.get("original_name"),
            "popularity": crew.get("popularity"),
            "image": Config().get_tmdbimage_url(crew.get("profile_path"), prefix="h632"),
            "credit_id": crew.get("credit_id"),
            "department": crew.get("department"),
            "job": crew.get("job"),
            "profile": 'https://www.themoviedb.org/person/%s' % crew.get('id')
        } for crew in crews or []]

    @staticmethod
    def __dict_media_casts(casts):
        """
        字典化媒体演职人员
        """
        return [{
            "id": cast.get("id"),
            "gender": cast.get("gender"),
            "known_for_department": cast.get("known_for_department"),
            "name": cast.get("name"),
            "original_name": cast.get("original_name"),
            "popularity": cast.get("popularity"),
            "image": Config().get_tmdbimage_url(cast.get("profile_path"), prefix="h632"),
            "cast_id": cast.get("cast_id"),
            "role": cast.get("character"),
            "credit_id": cast.get("credit_id"),
            "order": cast.get("order"),
            "profile": 'https://www.themoviedb.org/person/%s' % cast.get('id')
        } for cast in casts or []]

    def get_tmdb_directors_actors(self, tmdbinfo):
        """
        查询导演和演员
        :param tmdbinfo: TMDB元数据
        :return: 导演列表，演员列表
        """
        """
        "cast": [
          {
            "adult": false,
            "gender": 2,
            "id": 3131,
            "known_for_department": "Acting",
            "name": "Antonio Banderas",
            "original_name": "Antonio Banderas",
            "popularity": 60.896,
            "profile_path": "/iWIUEwgn2KW50MssR7tdPeFoRGW.jpg",
            "cast_id": 2,
            "character": "Puss in Boots (voice)",
            "credit_id": "6052480e197de4006bb47b9a",
            "order": 0
          }
        ],
        "crew": [
          {
            "adult": false,
            "gender": 2,
            "id": 5524,
            "known_for_department": "Production",
            "name": "Andrew Adamson",
            "original_name": "Andrew Adamson",
            "popularity": 9.322,
            "profile_path": "/qqIAVKAe5LHRbPyZUlptsqlo4Kb.jpg",
            "credit_id": "63b86b2224b33300a0585bf1",
            "department": "Production",
            "job": "Executive Producer"
          }
        ]
        """
        if not tmdbinfo:
            return [], []
        _credits = tmdbinfo.get("credits")
        if not _credits:
            return [], []
        directors = []
        actors = []
        for cast in self.__dict_media_casts(_credits.get("cast")):
            if cast.get("known_for_department") == "Acting":
                actors.append(cast)
        for crew in self.__dict_media_crews(_credits.get("crew")):
            if crew.get("job") == "Director":
                directors.append(crew)
        return directors, actors

    def get_tmdb_cats(self, mtype, tmdbid):
        """
        获取TMDB的演员列表
        :param: mtype: 媒体类型
        :param: tmdbid: TMDBID
        """
        try:
            if mtype == MediaType.MOVIE:
                if not self.movie:
                    return []
                return self.__dict_media_casts(self.movie.credits(tmdbid).get("cast"))
            else:
                if not self.tv:
                    return []
                return self.__dict_media_casts(self.tv.credits(tmdbid).get("cast"))
        except Exception as err:
            print(str(err))
        return []

    @staticmethod
    def get_tmdb_genres_names(tmdbinfo):
        """
        从TMDB数据中获取风格名称
        """
        """
        "genres": [
            {
              "id": 16,
              "name": "动画"
            },
            {
              "id": 28,
              "name": "动作"
            },
            {
              "id": 12,
              "name": "冒险"
            },
            {
              "id": 35,
              "name": "喜剧"
            },
            {
              "id": 10751,
              "name": "家庭"
            },
            {
              "id": 14,
              "name": "奇幻"
            }
          ]
        """
        if not tmdbinfo:
            return ""
        genres = tmdbinfo.get("genres") or []
        genres_list = [genre.get("name") for genre in genres]
        return ", ".join(genres_list) if genres_list else ""

    def get_tmdb_genres(self, mtype):
        """
        获取TMDB的风格列表
        :param: mtype: 媒体类型
        """
        if not self.genre:
            return []
        try:
            if mtype == MediaType.MOVIE:
                return self.genre.movie_list()
            else:
                return self.genre.tv_list()
        except Exception as err:
            print(str(err))
        return []

    @staticmethod
    def get_get_production_country_names(tmdbinfo):
        """
        从TMDB数据中获取制片国家名称
        """
        """
        "production_countries": [
            {
              "iso_3166_1": "US",
              "name": "美国"
            }
          ]
        """
        if not tmdbinfo:
            return ""
        countries = tmdbinfo.get("production_countries") or []
        countries_list = [country.get("name") for country in countries]
        return ", ".join(countries_list) if countries_list else ""

    @staticmethod
    def get_tmdb_production_company_names(tmdbinfo):
        """
        从TMDB数据中获取制片公司名称
        """
        """
        "production_companies": [
            {
              "id": 2,
              "logo_path": "/wdrCwmRnLFJhEoH8GSfymY85KHT.png",
              "name": "DreamWorks Animation",
              "origin_country": "US"
            }
          ]
        """
        if not tmdbinfo:
            return ""
        companies = tmdbinfo.get("production_companies") or []
        companies_list = [company.get("name") for company in companies]
        return ", ".join(companies_list) if companies_list else ""

    @staticmethod
    def get_tmdb_crews(tmdbinfo, nums=None):
        """
        从TMDB数据中获取制片人员
        """
        if not tmdbinfo:
            return ""
        crews = tmdbinfo.get("credits", {}).get("crew") or []
        result = [{crew.get("name"): crew.get("job")} for crew in crews]
        if nums:
            return result[:nums]
        else:
            return result

    def get_tmdb_en_title(self, media_info):
        """
        获取TMDB的英文名称（查询后自动恢复默认语言，防止污染后续中文季集刮削缓存）
        """
        try:
            en_info = self.get_tmdb_info(mtype=media_info.type,
                                         tmdbid=media_info.tmdb_id,
                                         language="en",
                                         chinese=False)
            if en_info:
                return en_info.get("title") if media_info.type == MediaType.MOVIE else en_info.get("name")
            return None
        finally:
            self.__set_language(None)

    def get_episode_title(self, media_info, language=None):
        """
        获取剧集的标题
        """
        if media_info.type == MediaType.MOVIE:
            return None
        # 设置语言
        self.__set_language(language)
        if media_info.tmdb_id:
            if not media_info.begin_episode:
                return None
            episodes = self.get_tmdb_season_episodes(tmdbid=media_info.tmdb_id,
                                                     season=int(media_info.get_season_seq()))
            for episode in episodes:
                if episode.get("episode_number") == media_info.begin_episode:
                    return episode.get("name")
        return None

    def get_movie_similar(self, tmdbid, page=1):
        """
        查询类似电影
        """
        if not self.movie:
            return []
        try:
            movies = self.movie.similar(movie_id=tmdbid, page=page) or []
            return self.__dict_tmdbinfos(movies, MediaType.MOVIE)
        except Exception as e:
            print(str(e))
            return []

    def get_movie_recommendations(self, tmdbid, page=1):
        """
        查询电影关联推荐
        """
        if not self.movie:
            return []
        try:
            movies = self.movie.recommendations(movie_id=tmdbid, page=page) or []
            return self.__dict_tmdbinfos(movies, MediaType.MOVIE)
        except Exception as e:
            print(str(e))
            return []

    def get_tv_similar(self, tmdbid, page=1):
        """
        查询类似电视剧
        """
        if not self.tv:
            return []
        try:
            tvs = self.tv.similar(tv_id=tmdbid, page=page) or []
            return self.__dict_tmdbinfos(tvs, MediaType.TV)
        except Exception as e:
            print(str(e))
            return []

    def get_tv_recommendations(self, tmdbid, page=1):
        """
        查询电视剧关联推荐
        """
        if not self.tv:
            return []
        try:
            tvs = self.tv.recommendations(tv_id=tmdbid, page=page) or []
            return self.__dict_tmdbinfos(tvs, MediaType.TV)
        except Exception as e:
            print(str(e))
            return []

    def get_tmdb_discover(self, mtype, params=None, page=1):
        """
        浏览电影、电视剧（复杂过滤条件）
        """
        if not self.discover:
            return []
        try:
            if mtype == MediaType.MOVIE:
                movies = self.discover.discover_movies(params=params, page=page)
                return self.__dict_tmdbinfos(infos=movies, mtype=mtype, poster_filter=True)
            elif mtype == MediaType.TV:
                tvs = self.discover.discover_tv_shows(params=params, page=page)
                return self.__dict_tmdbinfos(infos=tvs, mtype=mtype, poster_filter=True)
        except Exception as e:
            print(str(e))
        return []

    def get_tmdb_discover_movies_pages(self, params=None):
        """
        获取电影浏览的总页数
        """
        if not self.discover:
            return 0
        try:
            return self.discover.discover_movies_pages(params=params)
        except Exception as e:
            print(str(e))
        return 0

    def get_person_medias(self, personid, mtype=None, page=1):
        """
        查询人物相关影视作品
        """
        if not self.person:
            return []
        try:
            if mtype == MediaType.MOVIE:
                movies = self.person.movie_credits(person_id=personid) or []
                result = self.__dict_tmdbinfos(movies, mtype)
            elif mtype:
                tvs = self.person.tv_credits(person_id=personid) or []
                result = self.__dict_tmdbinfos(tvs, mtype)
            else:
                medias = self.person.combined_credits(person_id=personid) or []
                result = self.__dict_tmdbinfos(medias)
            return result[(page - 1) * 20: page * 20]
        except Exception as e:
            print(str(e))
        return []

    @staticmethod
    def __search_engine(feature_name):
        """
        辅助识别关键字
        """
        is_movie = False
        if not feature_name:
            return None, is_movie
        # 剔除不必要字符
        feature_name = re.compile(r"^\w+字幕[组社]?", re.IGNORECASE).sub("", feature_name)
        backlist = sorted(KEYWORD_BLACKLIST, key=lambda x: len(x), reverse=True)
        for single in backlist:
            feature_name = feature_name.replace(single, " ")
        if not feature_name:
            return None, is_movie

        def cal_score(strongs, r_dict):
            for i, s in enumerate(strongs):
                if len(strongs) < 5:
                    if i < 2:
                        score = KEYWORD_SEARCH_WEIGHT_3[0]
                    else:
                        score = KEYWORD_SEARCH_WEIGHT_3[1]
                elif len(strongs) < 10:
                    if i < 2:
                        score = KEYWORD_SEARCH_WEIGHT_2[0]
                    else:
                        score = KEYWORD_SEARCH_WEIGHT_2[1] if i < (len(strongs) >> 1) else KEYWORD_SEARCH_WEIGHT_2[2]
                else:
                    if i < 2:
                        score = KEYWORD_SEARCH_WEIGHT_1[0]
                    else:
                        score = KEYWORD_SEARCH_WEIGHT_1[1] if i < (len(strongs) >> 2) else KEYWORD_SEARCH_WEIGHT_1[
                            2] if i < (
                                len(strongs) >> 1) \
                            else KEYWORD_SEARCH_WEIGHT_1[3] if i < (len(strongs) >> 2 + len(strongs) >> 1) else \
                            KEYWORD_SEARCH_WEIGHT_1[
                                4]
                if r_dict.__contains__(s.lower()):
                    r_dict[s.lower()] += score
                    continue
                r_dict[s.lower()] = score

        bing_url = "https://www.cn.bing.com/search?q=%s&qs=n&form=QBRE&sp=-1" % feature_name
        baidu_url = "https://www.baidu.com/s?ie=utf-8&tn=baiduhome_pg&wd=%s" % feature_name
        res_bing = RequestUtils(timeout=5).get_res(url=bing_url)
        res_baidu = RequestUtils(timeout=5).get_res(url=baidu_url)
        ret_dict = {}
        if res_bing and res_bing.status_code == 200:
            html_text = res_bing.text
            if html_text:
                html = etree.HTML(html_text)
                strongs_bing = list(
                    filter(lambda x: (0 if not x else difflib.SequenceMatcher(None, feature_name,
                                                                              x).ratio()) > KEYWORD_STR_SIMILARITY_THRESHOLD,
                           map(lambda x: x.text, html.cssselect(
                               "#sp_requery strong, #sp_recourse strong, #tile_link_cn strong, .b_ad .ad_esltitle~div strong, h2 strong, .b_caption p strong, .b_snippetBigText strong, .recommendationsTableTitle+.b_slideexp strong, .recommendationsTableTitle+table strong, .recommendationsTableTitle+ul strong, .pageRecoContainer .b_module_expansion_control strong, .pageRecoContainer .b_title>strong, .b_rs strong, .b_rrsr strong, #dict_ans strong, .b_listnav>.b_ans_stamp>strong, #b_content #ans_nws .na_cnt strong, .adltwrnmsg strong"))))
                if strongs_bing:
                    title = html.xpath("//aside//h2[@class = \" b_entityTitle\"]/text()")
                    if len(title) > 0:
                        if title:
                            t = re.compile(r"\s*\(\d{4}\)$").sub("", title[0])
                            ret_dict[t] = 200
                            if html.xpath("//aside//div[@data-feedbk-ids = \"Movie\"]"):
                                is_movie = True
                    cal_score(strongs_bing, ret_dict)
        if res_baidu and res_baidu.status_code == 200:
            html_text = res_baidu.text
            if html_text:
                html = etree.HTML(html_text)
                ems = list(
                    filter(lambda x: (0 if not x else difflib.SequenceMatcher(None, feature_name,
                                                                              x).ratio()) > KEYWORD_STR_SIMILARITY_THRESHOLD,
                           map(lambda x: x.text, html.cssselect("em"))))
                if len(ems) > 0:
                    cal_score(ems, ret_dict)
        if not ret_dict:
            return None, False
        ret = sorted(ret_dict.items(), key=lambda d: d[1], reverse=True)
        log.info("【Meta】推断关键字为：%s ..." % ([k[0] for i, k in enumerate(ret) if i < 4]))
        if len(ret) == 1:
            keyword = ret[0][0]
        else:
            pre = ret[0]
            nextw = ret[1]
            if nextw[0].find(pre[0]) > -1:
                # 满分直接判定
                if int(pre[1]) >= 100:
                    keyword = pre[0]
                # 得分相差30 以上， 选分高
                elif int(pre[1]) - int(nextw[1]) > KEYWORD_DIFF_SCORE_THRESHOLD:
                    keyword = pre[0]
                # 重复的不选
                elif nextw[0].replace(pre[0], "").strip() == pre[0]:
                    keyword = pre[0]
                # 纯数字不选
                elif pre[0].isdigit():
                    keyword = nextw[0]
                else:
                    keyword = nextw[0]

            else:
                keyword = pre[0]
        log.info("【Meta】选择关键字为：%s " % keyword)
        return keyword, is_movie

    @staticmethod
    def __get_genre_ids_from_detail(genres):
        """
        从TMDB详情中获取genre_id列表
        """
        if not genres:
            return []
        genre_ids = []
        for genre in genres:
            genre_ids.append(genre.get('id'))
        return genre_ids

    @staticmethod
    def __get_tmdb_chinese_title(tmdbinfo):
        """
        从别名中获取中文标题
        """
        if not tmdbinfo:
            return None
        if tmdbinfo.get("media_type") == MediaType.MOVIE:
            alternative_titles = tmdbinfo.get("alternative_titles", {}).get("titles", [])
        else:
            alternative_titles = tmdbinfo.get("alternative_titles", {}).get("results", [])
        for alternative_title in alternative_titles:
            iso_3166_1 = alternative_title.get("iso_3166_1")
            if iso_3166_1 == "CN":
                title = alternative_title.get("title")
                if title and StringUtils.is_chinese(title) and zhconv.convert(title, "zh-hans") == title:
                    return title
        return tmdbinfo.get("title") if tmdbinfo.get("media_type") == MediaType.MOVIE else tmdbinfo.get("name")

    def get_tmdbperson_chinese_name(self, person_id=None, person_info=None):
        """
        查询TMDB人物中文名称
        """
        if not self.person:
            return ""
        if not person_info and not person_id:
            return ""
        # 返回中文名
        name = ""
        # 所有别名
        alter_names = []
        try:
            if not person_info:
                person_info = self.person.details(person_id)
            if person_info:
                aka_names = person_info.get("also_known_as", []) or []
            else:
                return ""
        except Exception as err:
            print(str(err))
            return ""
        for aka_name in aka_names:
            if StringUtils.is_chinese(aka_name):
                alter_names.append(aka_name)
        if len(alter_names) == 1:
            name = alter_names[0]
        elif len(alter_names) > 1:
            for alter_name in alter_names:
                if alter_name == zhconv.convert(alter_name, 'zh-hans'):
                    name = alter_name
        return name

    def get_tmdbperson_aka_names(self, person_id):
        """
        查询人物又名
        """
        if not self.person:
            return []
        try:
            aka_names = self.person.details(person_id).get("also_known_as", []) or []
            return aka_names
        except Exception as err:
            print(str(err))
            return []

    def get_random_discover_backdrop(self):
        """
        获取TMDB热门电影随机一张背景图
        """
        if not self.discover:
            return ""
        try:
            medias = self.discover.discover_movies(params={"sort_by": "popularity.desc"})
            if medias:
                # 随机一个电影
                media = random.choice(medias)
                img_url = Config().get_tmdbimage_url(media.get("backdrop_path"), prefix="original") \
                    if media.get("backdrop_path") else ''
                img_title = media.get('title', '')
                img_link = f"https://www.themoviedb.org/movie/{media.get('id')}" if media.get('id') else ''
                return img_url, img_title, img_link
        except Exception as err:
            print(str(err))
        return '', '', ''

    def save_rename_cache(self, file_name, cache_info):
        """
        将手动识别的信息加入缓存
        """
        if not file_name or not cache_info:
            return
        meta_info = MetaInfo(title=file_name)
        self.__insert_media_cache(self.__make_cache_key(meta_info), cache_info)

    @staticmethod
    def merge_media_info(target, source):
        """
        将soruce中有效的信息合并到target中并返回
        """
        target.set_tmdb_info(source.tmdb_info)
        target.fanart_poster = source.get_poster_image()
        target.fanart_backdrop = source.get_backdrop_image()
        target.set_download_info(download_setting=source.download_setting,
                                 save_path=source.save_path)
        return target

    def get_tmdbid_by_imdbid(self, imdbid):
        """
        根据IMDBID查询TMDB信息
        """
        if not self.find:
            return None
        try:
            result = self.find.find_by_imdbid(imdbid) or {}
            tmdbinfo = result.get('movie_results') or result.get("tv_results")
            if tmdbinfo:
                tmdbinfo = tmdbinfo[0]
                return tmdbinfo.get("id")
        except Exception as err:
            print(str(err))
        return None

    @staticmethod
    def get_detail_url(mtype, tmdbid):
        """
        获取TMDB/豆瓣详情页地址
        """
        if not tmdbid:
            return ""
        if str(tmdbid).startswith("DB:"):
            return "https://movie.douban.com/subject/%s" % str(tmdbid).replace("DB:", "")
        elif mtype == MediaType.MOVIE:
            return "https://www.themoviedb.org/movie/%s" % tmdbid
        else:
            return "https://www.themoviedb.org/tv/%s" % tmdbid

    def get_episode_images(self, tv_id, season_id, episode_id, orginal=False):
        """
        获取剧集中某一集封面
        """
        if not self.episode:
            return ""
        if not tv_id or not season_id or not episode_id:
            return ""
        res = self.episode.images(tv_id, season_id, episode_id)
        if res:
            if orginal:
                return Config().get_tmdbimage_url(res[-1].get("file_path"), prefix="original")
            else:
                return Config().get_tmdbimage_url(res[-1].get("file_path"))
        else:
            return ""

    def get_tmdb_factinfo(self, media_info):
        """
        获取TMDB发布信息
        """
        result = []
        if media_info.vote_average:
            result.append({"评分": media_info.vote_average})
        if media_info.original_title:
            result.append({"原始标题": media_info.original_title})
        status = media_info.tmdb_info.get("status")
        if status:
            result.append({"状态": status})
        if media_info.release_date:
            result.append({"上映日期": media_info.release_date})
        revenue = media_info.tmdb_info.get("revenue")
        if revenue:
            result.append({"收入": StringUtils.str_amount(revenue)})
        budget = media_info.tmdb_info.get("budget")
        if budget:
            result.append({"成本": StringUtils.str_amount(budget)})
        if media_info.original_language:
            result.append({"原始语言": media_info.original_language})
        production_country = self.get_get_production_country_names(tmdbinfo=media_info.tmdb_info)
        if media_info.networks:
            result.append({"电视网": media_info.networks})
        if production_country:
            result.append({"出品国家": production_country}),
        production_company = self.get_tmdb_production_company_names(tmdbinfo=media_info.tmdb_info)
        if production_company:
            result.append({"制作公司": production_company})

        return result
