"""Fanqie (番茄) short-drama provider bridged to the fqapi sidecar.

番茄短剧走 fqapi 侧车（默认 http://127.0.0.1:18921），与 S1 books 后端共用一个
侧车。侧车已实现设备签名、播放解析与解密落盘，本 adapter 只做字段归一化：

- feed          → `recommend/homepage?tab_type=8|16`（看剧/视频）抽 `video_data`
- detail        → `series/{series_id}` 的 `video_data`
- episodes      → 同上 `video_data.video_list`
- resolvePlayback → `videos/{vid}` 返回侧车本地解密后的 mp4（/src/{vid}.mp4）
"""
from __future__ import annotations

import re
import time
from urllib.parse import urljoin, urlsplit

from overseas.common import AdapterError, OfficialWebBase

# 番茄短剧 feed 用「看剧」频道（tab_type=8，完整短剧 series，可选集播放）。
# 「视频」频道（tab_type=16）是单条短视频切片，title/cover 缺失、vid 落在
# highlight 里，结构不稳定，本期不纳入。
_FEED_TAB_TYPES = ("8",)


class FanqieAdapter(OfficialWebBase):
    PLATFORM = "fanqie"

    def __init__(self, base_url="", token="", **kwargs):
        super().__init__(**kwargs)
        self.BASE_URL = (base_url or "http://127.0.0.1:18921").rstrip("/")
        self.token = token or ""
        self._details = {}

    def _api(self, path, params=None):
        headers = {"Authorization": "Bearer " + self.token} if self.token else {}
        response = self.request_http("GET", self.BASE_URL + path, params=params, headers=headers)
        try:
            value = response.json()
        except ValueError as exc:
            raise AdapterError("番茄侧车返回格式不正确") from exc
        if not isinstance(value, dict):
            raise AdapterError("番茄侧车返回格式不正确")
        return value

    @staticmethod
    def _id(value):
        if not re.fullmatch(r"\d{1,24}", str(value)):
            raise ValueError("番茄剧目 ID 必须为数字")
        return str(value)

    def _card(self, row):
        drama_id = self._id(row.get("series_id") or row.get("drama_id"))
        tags = [t.get("content") for t in (row.get("rec_tags") or [])
                if isinstance(t, dict) and t.get("content")]
        return {
            "platform": self.PLATFORM,
            "id": drama_id,
            "drama_id": drama_id,
            "title": row.get("title") or row.get("series_title") or drama_id,
            "cover": row.get("cover") or row.get("series_cover") or "",
            "description": row.get("intro") or row.get("series_intro") or "",
            "episode_count": row.get("episode_cnt"),
            "language": "zh-CN",
            "tags": [t for t in tags if t],
            "rec_text": row.get("rec_text") or row.get("series_play_cnt") or "",
            "copyright": row.get("copyright") or "",
            "play_cnt": row.get("play_cnt"),
        }

    def _feed_from_homepage(self, tab_type):
        data = self._api("/api/v1/recommend/homepage", {"tab_type": tab_type})
        items = []
        for tab in (data.get("data") or {}).get("tab_item") or []:
            if not isinstance(tab, dict) or str(tab.get("tab_type")) != str(tab_type):
                continue
            for cell in (tab.get("cell_data") or []):
                if not isinstance(cell, dict):
                    continue
                for sub in (cell.get("cell_data") or []):
                    if not isinstance(sub, dict):
                        continue
                    for vd in (sub.get("video_data") or []):
                        if isinstance(vd, dict):
                            items.append(self._card(vd))
        return items

    def _dedupe(self, items):
        seen, out = set(), []
        for row in items:
            key = str(row["drama_id"])
            if key not in seen:
                seen.add(key)
                out.append(row)
        return out

    def feed(self, cursor=None, language="zh-CN"):
        if language not in {"zh-CN", "zh"}:
            raise ValueError("番茄短剧内容语言为简体中文")
        items = []
        for tab_type in _FEED_TAB_TYPES:
            try:
                items.extend(self._feed_from_homepage(tab_type))
            except AdapterError:
                continue
        if not items:
            raise AdapterError("番茄短剧频道暂无可展示内容")
        items = self._dedupe(items)
        result = self.snapshot_page(items, cursor=cursor, language=language, kind="feed")
        result.update(source="fanqie_shortdrama_feed", feed_label="番茄短剧",
                      notice="番茄看剧/视频频道 · 点开选集即可播放")
        return result

    def search(self, keyword, language="zh-CN", cursor=None):
        # 番茄侧车无短剧搜索路由，入口 feed 已覆盖推荐流，暂不支持站内搜索。
        raise AdapterError("番茄短剧暂不支持站内搜索", code="not_supported")

    def rank(self, category="all", board="hot", cursor=None, language="zh-CN"):
        if language not in {"zh-CN", "zh"}:
            raise ValueError("番茄短剧内容语言为简体中文")
        items = []
        for tab_type in _FEED_TAB_TYPES:
            try:
                items.extend(self._feed_from_homepage(tab_type))
            except AdapterError:
                continue
        if not items:
            raise AdapterError("番茄短剧频道暂无可展示内容")
        items = self._dedupe(items)
        # 按热度文案里的数字粗略排序（如「3927万热度」），缺失的沉底。
        def hot_key(row):
            text = str(row.get("rec_text") or "")
            match = re.search(r"\d+(?:\.\d+)?", text)
            return float(match.group()) if match else 0.0
        items = sorted(items, key=hot_key, reverse=True)
        result = self.snapshot_page(items, cursor=cursor, language=language, kind="rank")
        result.update(category=category, board=board, platform=self.PLATFORM,
                      source="fanqie_shortdrama_hot", notice="番茄短剧热度排序")
        return result

    def _raw_detail(self, drama_id):
        drama_id = self._id(drama_id)
        cached = self._details.get(drama_id)
        if not cached or time.monotonic() - cached[0] >= 60:
            data = self._api("/api/v1/series/" + drama_id)
            video_data = (data.get("data") or {}).get("video_data")
            if not isinstance(video_data, dict):
                raise AdapterError("番茄侧车缺少剧目详情")
            self._details[drama_id] = (time.monotonic(), video_data)
        return self._details[drama_id][1]

    def detail(self, drama_id, language="zh-CN"):
        row = self._raw_detail(drama_id)
        result = self._card(row)
        result["source"] = "fanqie_series_detail"
        result["status"] = row.get("series_status")
        result["celebrities"] = row.get("celebrities") or []
        return result

    def episodes(self, drama_id, language="zh-CN"):
        drama_id = self._id(drama_id)
        row = self._raw_detail(drama_id)
        video_list = row.get("video_list") or []
        if not isinstance(video_list, list):
            raise AdapterError("番茄侧车缺少剧集列表")
        output = []
        for chapter in video_list:
            if not isinstance(chapter, dict):
                continue
            vid = str(chapter.get("vid") or "")
            if not re.fullmatch(r"\d{1,24}", vid):
                continue
            index = int(chapter.get("vid_index") or 0)
            output.append({
                "platform": self.PLATFORM,
                "drama_id": drama_id,
                "episode_id": "fanqie:%s:%s" % (drama_id, vid),
                "chapter_id": vid,
                "index": index,
                "title": chapter.get("title") or ("第 %d 集" % index if index else "预告"),
                "duration": chapter.get("duration"),
                "cover": chapter.get("cover") or "",
                "locked": False,
                "access": "unlocked",
            })
        if not output:
            raise AdapterError("番茄剧集列表为空")
        output.sort(key=lambda r: r["index"])
        return output

    def resolvePlayback(self, episode_id, language="zh-CN"):
        match = re.fullmatch(r"fanqie:(\d{1,24}):(\d{1,24})", str(episode_id))
        if not match:
            raise ValueError("请使用集数接口返回的番茄 episode_id")
        drama_id, vid = match.groups()
        base = {"platform": self.PLATFORM, "episode_id": episode_id, "drama_id": drama_id,
                "url": None, "format": "mp4", "headers": {}, "status": "not_found"}
        try:
            data = self._api("/api/v1/videos/" + vid)
        except AdapterError as exc:
            return {**base, "status": "not_found", "reason": str(exc)}
        url = data.get("video_url")
        if not isinstance(url, str) or not url:
            return {**base, "status": "not_found", "reason": "sidecar_no_playable_url"}
        # 侧车返回的是其本地相对路径（/src/{vid}.mp4），拼到侧车基址。
        resolved = urljoin(self.BASE_URL + "/", url)
        if urlsplit(resolved)[:2] != urlsplit(self.BASE_URL)[:2]:
            raise AdapterError("番茄播放地址必须属于已配置的侧车")
        return {**base, "status": "playable", "url": resolved, "format": "mp4",
                "headers": {"Authorization": "Bearer " + self.token} if self.token else {},
                "source": "fanqie_sidecar_stream"}
