from __future__ import annotations

from asyncio import Lock
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Union


def _to_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"1", "true", "yes", "on"}:
            return True
        if lowered in {"0", "false", "no", "off", ""}:
            return False
    return bool(value)


def _to_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _to_str_list(value: Any) -> List[str]:
    if not isinstance(value, list):
        return []
    return [str(item) for item in value if str(item)]


# ==================== Exceptions ====================


class BiliParseError(Exception):
    """Bilibili 解析基础异常。"""


class DownloadError(BiliParseError):
    """媒体下载失败异常。"""


class DownloadLimitError(DownloadError):
    """媒体触发体积或时长限制。"""


class SizeLimitError(DownloadLimitError):
    """媒体体积超过配置上限。"""


class DurationLimitError(DownloadLimitError):
    """视频时长超过配置上限。"""


class ZeroSizeError(DownloadError):
    """下载到空文件。"""


# ==================== Deferred Media & Parse Models ====================


class MediaSource:
    """保存媒体直链，并按需懒加载到本地临时文件（并发复用同一次下载）。"""

    __slots__ = ("_load", "_lock", "_path", "_url")

    def __init__(
        self,
        load: Callable[[], Awaitable[Path]] | None = None,
        *,
        url: str = "",
        path: Path | None = None,
    ) -> None:
        if path is None and load is None:
            raise ValueError("MediaSource 需要提供 path 或 load")
        self._url = url
        self._load = load
        self._lock = Lock()
        self._path = path

    @staticmethod
    def from_url(url: str, load: Callable[[], Awaitable[Path]]) -> "MediaSource":
        return MediaSource(load, url=url)

    @property
    def url(self) -> str:
        return self._url

    @url.setter
    def url(self, value: str) -> None:
        self._url = value

    @property
    def path(self) -> Optional[Path]:
        return self._path

    @path.setter
    def path(self, value: Optional[Path]) -> None:
        self._path = value

    async def get_path(self) -> Path:
        async with self._lock:
            if self._path is not None and self._path.exists():
                return self._path
            if self._load is None:
                return self._path  # type: ignore[return-value]
            self._path = await self._load()
            return self._path

    def __repr__(self) -> str:
        if self._path is not None:
            return f"MediaSource(path={self._path.name})"
        return f"MediaSource(url={self._url[:60]})"


@dataclass
class Author:
    name: str
    uid: str = ""
    avatar: Optional[MediaSource] = None
    pendant: Optional[MediaSource] = None


@dataclass
class ImageContent:
    source: MediaSource


@dataclass
class VideoContent:
    source: MediaSource


@dataclass
class LivePhotoContent:
    source: MediaSource
    preview: Optional[ImageContent] = None


@dataclass
class TextContent:
    text: str


@dataclass
class GraphicsContent:
    """专栏/长图文中按段落顺序排列的插图与前置正文。"""

    source: MediaSource
    text: str = ""


MediaItem = Union[ImageContent, VideoContent, LivePhotoContent, GraphicsContent, TextContent]

ContentKind = Literal["video", "draw", "article", "forward", "live_start", "live_end"]


@dataclass
class ParseResult:
    """统一的自包含 B站解析结果，供三段式推送与预览卡片/长图渲染复用。"""

    kind: ContentKind
    url: str = ""
    dyn_id: str = ""
    title: str = ""
    text: str = ""
    summary: str = ""
    timestamp: int = 0
    author: Optional[Author] = None
    badge_text: str = ""
    live_duration_text: str = ""
    area_text: str = ""
    cover: Optional[MediaSource] = None
    # 预览图片（视频封面 / 图文原图 / 专栏封面 / 直播封面）
    preview_images: List[MediaSource] = field(default_factory=list)
    # 深度媒体本体（消息 3）：视频、原图、实况图、直播关键帧
    media_contents: List[MediaItem] = field(default_factory=list)
    # 专栏 / Opus 长文完整段落（消息 3 渲染为长图分页）
    article_blocks: List[Union[TextContent, GraphicsContent]] = field(default_factory=list)
    is_article_long_image: bool = False
    # 转发的原动态解析结果
    repost: Optional["ParseResult"] = None
    # 供 AstrBot LLM 摘要使用的纯文本摘要源与图片 URL 列表
    llm_image_urls: List[str] = field(default_factory=list)
    extra: Dict[str, Any] = field(default_factory=dict)


# ==================== Subscription & Polling Models ====================


@dataclass
class LastMatchedMessage:
    dyn_id: str = ""
    type: str = ""
    title: str = ""
    text: str = ""
    url: str = ""
    pub_ts: int = 0

    @classmethod
    def from_dict(
        cls, raw: Optional[Dict[str, Any]]
    ) -> Optional["LastMatchedMessage"]:
        if not isinstance(raw, dict):
            return None
        dyn_id = str(raw.get("dyn_id", "") or "").strip()
        msg_type = str(raw.get("type", "") or "").strip()
        title = str(raw.get("title", "") or "").strip()
        text = str(raw.get("text", "") or "").strip()
        url = str(raw.get("url", "") or "").strip()
        pub_ts = max(0, _to_int(raw.get("pub_ts", 0)))
        if not any((dyn_id, title, text, url, pub_ts)):
            return None
        return cls(
            dyn_id=dyn_id,
            type=msg_type,
            title=title,
            text=text,
            url=url,
            pub_ts=pub_ts,
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "dyn_id": self.dyn_id,
            "type": self.type,
            "title": self.title,
            "text": self.text,
            "url": self.url,
            "pub_ts": self.pub_ts,
        }


@dataclass
class DynamicCandidate:
    """轮询阶段通过过滤规则的一条动态候选。"""

    dyn_id: Optional[str] = None
    raw_item: Optional[Dict[str, Any]] = None
    dyn_type: str = ""
    title: str = ""
    text: str = ""
    url: str = ""
    author_name: str = ""
    skipped: bool = False
    reason: str = ""
    pub_ts: int = 0

    @classmethod
    def skip(
        cls, dyn_id: Optional[str], reason: str, pub_ts: int = 0
    ) -> "DynamicCandidate":
        return cls(
            dyn_id=dyn_id,
            raw_item=None,
            skipped=True,
            reason=reason,
            pub_ts=max(0, _to_int(pub_ts, 0)),
        )

    def has_item(self) -> bool:
        return self.raw_item is not None and not self.skipped


@dataclass
class SubscriptionRecord:
    uid: int
    last: str = ""
    is_live: bool = False
    filter_types: List[str] = field(default_factory=list)
    filter_regex: List[str] = field(default_factory=list)
    include_regex: List[str] = field(default_factory=list)
    recent_ids: List[str] = field(default_factory=list)
    live_atall: bool = False
    last_live_start_ts: int = 0
    at_all: bool = False
    at_sub_users: List[str] = field(default_factory=list)
    last_matched: Optional[LastMatchedMessage] = None

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "SubscriptionRecord":
        uid = _to_int(raw.get("uid"), default=-1)
        if uid < 0:
            raise ValueError(f"invalid uid: {raw.get('uid')}")
        return cls(
            uid=uid,
            last=str(raw.get("last", "") or ""),
            is_live=_to_bool(raw.get("is_live", False)),
            filter_types=_to_str_list(raw.get("filter_types")),
            filter_regex=_to_str_list(raw.get("filter_regex")),
            include_regex=_to_str_list(raw.get("include_regex")),
            recent_ids=_to_str_list(raw.get("recent_ids")),
            live_atall=_to_bool(raw.get("live_atall", False)),
            last_live_start_ts=max(0, _to_int(raw.get("last_live_start_ts", 0))),
            at_all=_to_bool(raw.get("at_all", False)),
            at_sub_users=_to_str_list(raw.get("at_sub_users")),
            last_matched=LastMatchedMessage.from_dict(raw.get("last_matched")),
        )

    def to_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "uid": self.uid,
            "last": self.last,
            "is_live": self.is_live,
            "filter_types": list(self.filter_types),
            "filter_regex": list(self.filter_regex),
            "include_regex": list(self.include_regex),
            "recent_ids": list(self.recent_ids),
            "live_atall": self.live_atall,
            "last_live_start_ts": self.last_live_start_ts,
            "at_all": self.at_all,
            "at_sub_users": list(self.at_sub_users),
        }
        if self.last_matched is not None:
            payload["last_matched"] = self.last_matched.to_dict()
        return payload

    def update_filters(
        self,
        filter_types: List[str],
        filter_regex: List[str],
        live_atall: bool,
        at_all: Optional[bool] = None,
        add_sub_users: Optional[List[str]] = None,
        rm_sub_users: Optional[List[str]] = None,
        inherit_filters: bool = False,
        include_regex: Optional[List[str]] = None,
    ) -> None:
        if not inherit_filters:
            self.filter_types = list(filter_types)
            self.filter_regex = list(filter_regex)
            if include_regex is not None:
                self.include_regex = list(include_regex)
        self.live_atall = bool(live_atall)
        if at_all is not None:
            self.at_all = bool(at_all)

        current_users = set(self.at_sub_users)
        if add_sub_users:
            for u in add_sub_users:
                current_users.add(str(u))
        if rm_sub_users:
            for u in rm_sub_users:
                current_users.discard(str(u))
        self.at_sub_users = list(current_users)

    def copy_filter_only(self) -> "SubscriptionRecord":
        """返回仅保留过滤与提醒规则的副本（不含水位线与运行状态），用于匹配预览和测试推送。"""
        return SubscriptionRecord(
            uid=self.uid,
            filter_types=list(self.filter_types),
            filter_regex=list(self.filter_regex),
            include_regex=list(self.include_regex),
            live_atall=self.live_atall,
            at_all=self.at_all,
            at_sub_users=list(self.at_sub_users),
        )

    def record_dynamic(self, dyn_id: str, history_limit: int) -> None:
        self.last = dyn_id
        if not dyn_id:
            return
        if dyn_id in self.recent_ids:
            self.recent_ids.remove(dyn_id)
        self.recent_ids.insert(0, dyn_id)
        if len(self.recent_ids) > history_limit:
            del self.recent_ids[history_limit:]
