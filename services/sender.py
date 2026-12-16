from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, TypeVar

from astrbot.api import logger
from astrbot.api.event import MessageEventResult
from astrbot.api.message_components import At, AtAll, Image, Node, Nodes, Plain, Video

from ..bilibili.card_renderer import BiliCardRenderer
from ..bilibili.media import (
    cleanup_expired_files,
    prepare_image,
    transcode_video_audio_to_lc,
)
from ..core.constant import PARSE_CACHE_TTL_SECS, TEMP_FILE_TTL_SECS
from ..core.models import (
    DownloadError,
    DownloadLimitError,
    DurationLimitError,
    ImageContent,
    LivePhotoContent,
    ParseResult,
    SizeLimitError,
    SubscriptionRecord,
    VideoContent,
)

T = TypeVar("T")


@dataclass
class _EventArtifactCache:
    """同一事件多群推送时复用的解析与渲染产物缓存。"""

    created_at: float
    parse_result: ParseResult
    preview_card_path: Optional[Path] = None
    article_page_paths: Optional[List[Path]] = None
    media_prepared: bool = False
    media_segments: List[tuple[str, Path]] = field(default_factory=list)


@dataclass(frozen=True)
class ThreeStageOutcome:
    header_sent: bool = False
    preview_sent: bool = False
    media_sent: bool = False
    failed: bool = False

    @property
    def any_sent(self) -> bool:
        return self.header_sent or self.preview_sent or self.media_sent

    @property
    def should_retry(self) -> bool:
        """仅在未发出任何消息且确实发生发送/渲染失败时重试；正常无媒体可发不重试。"""
        return self.failed and not self.any_sent


class ThreeStageSender:
    """
    三段式订阅推送发送器：
    - 消息 1 (push_header): 纯文字提示头 + 原链接 + @提醒
    - 消息 2 (push_preview_card): B站粉风格 PIL 预览卡片图
    - 消息 3 (push_parsed_media): 深度解析媒体本体（视频 MP4 / 专栏长图分页 / 图文原图与实况图 / 直播关键帧）
    三段彼此独立开关、互不阻塞；同一事件多会话推送自动复用解析/渲染/下载产物。
    """

    def __init__(
        self,
        context: Any,
        renderer: BiliCardRenderer,
        temp_dir: Path,
        *,
        push_header: bool = True,
        push_preview_card: bool = True,
        push_parsed_media: bool = True,
        split_long_images: bool = True,
        forward_threshold: int = 3,
        cache_limit: int = 32,
        cache_ttl_secs: int = PARSE_CACHE_TTL_SECS,
        temp_file_ttl_secs: int = TEMP_FILE_TTL_SECS,
    ) -> None:
        self.context = context
        self.renderer = renderer
        self.temp_dir = Path(temp_dir)
        self.temp_dir.mkdir(parents=True, exist_ok=True)
        self.push_header = bool(push_header)
        self.push_preview_card = bool(push_preview_card)
        self.push_parsed_media = bool(push_parsed_media)
        self.split_long_images = bool(split_long_images)
        self.forward_threshold = max(0, int(forward_threshold))
        self.cache_limit = max(1, int(cache_limit or 32))
        self.cache_ttl_secs = max(30, int(cache_ttl_secs or PARSE_CACHE_TTL_SECS))
        self.temp_file_ttl_secs = max(60, int(temp_file_ttl_secs or TEMP_FILE_TTL_SECS))

        self._cache: OrderedDict[str, _EventArtifactCache] = OrderedDict()
        self._locks: Dict[str, asyncio.Lock] = {}
        self._self_id_cache: Dict[str, str] = {}
        self._last_cleanup_at: float = 0.0

    @property
    def enabled(self) -> bool:
        return self.push_header or self.push_preview_card or self.push_parsed_media

    def _maybe_cleanup_temp_files(self) -> None:
        now = time.monotonic()
        if (now - self._last_cleanup_at) < 300.0:
            return
        self._last_cleanup_at = now
        try:
            removed = cleanup_expired_files(self.temp_dir, self.temp_file_ttl_secs)
            if removed:
                logger.debug(f"已清理 {removed} 个过期临时媒体/渲染文件")
        except Exception as exc:
            logger.debug(f"清理临时文件失败: {exc}")

    # ==================== Header & @ Helpers ====================

    @staticmethod
    def build_header_text(result: ParseResult) -> str:
        name = (result.author.name if result.author else "") or "未知UP主"
        url = (result.url or "").strip()

        if result.kind == "live_start":
            line = f"📣 你订阅的UP 「{name}」 开播了！"
            return f"{line}\n{url}" if url else line

        if result.kind == "live_end":
            line = f"📣 你订阅的UP 「{name}」 下播了！"
            if result.live_duration_text:
                return f"{line}\n本场直播时长：{result.live_duration_text}"
            return line

        action_map = {
            "video": "投稿了新视频",
            "article": "发布了新专栏动态",
            "forward": "转发了新动态",
            "draw": (
                "发布了新图文动态"
                if (result.preview_images or result.media_contents)
                else "发布了新动态"
            ),
        }
        action = action_map.get(result.kind, "发布了新动态")
        line = f"📣 UP 主 「{name}」 {action}:"
        return f"{line}\n{url}" if url else line

    @staticmethod
    def build_at_components(
        sub_data: Optional[SubscriptionRecord],
        *,
        is_live_start: bool = False,
        permit_atall: bool = False,
    ) -> List[Any]:
        if sub_data is None:
            return []
        parts: List[Any] = []
        should_at_all = (
            sub_data.at_all or (is_live_start and sub_data.live_atall)
        ) and permit_atall
        if should_at_all:
            parts.extend([AtAll(), Plain(" ")])
        elif sub_data.at_sub_users:
            for uid in sub_data.at_sub_users:
                parts.extend([At(qq=uid), Plain(" ")])
        return parts

    # ==================== Platform Detection & Send ====================

    def _is_aiocqhttp_session(self, sub_user: str) -> bool:
        platform_id = sub_user.split(":", 1)[0] if ":" in sub_user else ""
        if not platform_id:
            return False
        if platform_id.lower() == "aiocqhttp":
            return True
        try:
            platform_inst = self.context.get_platform_inst(platform_id)
            if platform_inst is None:
                return False
            meta_fn = getattr(platform_inst, "meta", None)
            if callable(meta_fn):
                meta = meta_fn()
                if str(getattr(meta, "name", "") or "").lower() == "aiocqhttp":
                    return True
            if "aiocqhttp" in type(platform_inst).__name__.lower():
                return True
        except Exception:
            pass
        return False

    async def _resolve_self_id(self, sub_user: str) -> str:
        platform_id = sub_user.split(":", 1)[0] if ":" in sub_user else ""
        if not platform_id:
            return "0"
        if platform_id in self._self_id_cache:
            return self._self_id_cache[platform_id]
        resolved = "0"
        try:
            platform_inst = self.context.get_platform_inst(platform_id)
            if platform_inst is not None:
                get_client = getattr(platform_inst, "get_client", None)
                client = get_client() if callable(get_client) else None
                if client is not None and hasattr(client, "call_action"):
                    raw = await client.call_action("get_login_info")
                    data = (
                        raw.get("data")
                        if isinstance(raw, dict) and isinstance(raw.get("data"), dict)
                        else raw
                    )
                    if isinstance(data, dict) and data.get("user_id"):
                        resolved = str(data["user_id"])
        except Exception:
            pass
        self._self_id_cache[platform_id] = resolved
        return resolved

    async def _send_chain(self, sub_user: str, chain: List[Any]) -> bool:
        if not chain:
            return False
        try:
            result = await self.context.send_message(
                sub_user, MessageEventResult(chain=chain).use_t2i(False)
            )
            return result is not False
        except Exception as exc:
            logger.error(f"发送订阅消息失败 sub_user={sub_user}: {exc}")
            return False

    # ==================== Artifact Cache Management ====================

    async def _run_with_entry(
        self,
        lock: Optional[asyncio.Lock],
        cache_key: Optional[str],
        parse_result: ParseResult,
        loader: Callable[[_EventArtifactCache], Awaitable[T]],
    ) -> T:
        if lock is not None:
            async with lock:
                entry = self._get_or_create_entry(cache_key, parse_result)
                return await loader(entry)
        entry = self._get_or_create_entry(None, parse_result)
        return await loader(entry)

    def _get_or_create_entry(
        self, cache_key: Optional[str], parse_result: ParseResult
    ) -> _EventArtifactCache:
        if not cache_key:
            return _EventArtifactCache(
                created_at=time.monotonic(), parse_result=parse_result
            )
        entry = self._cache.get(cache_key)
        now = time.monotonic()
        if entry is not None and (now - entry.created_at) <= self.cache_ttl_secs:
            self._cache.move_to_end(cache_key)
            return entry
        entry = _EventArtifactCache(created_at=now, parse_result=parse_result)
        self._cache[cache_key] = entry
        self._cache.move_to_end(cache_key)
        while len(self._cache) > self.cache_limit:
            self._cache.popitem(last=False)
        return entry

    async def _get_preview_card(self, entry: _EventArtifactCache) -> Optional[Path]:
        if entry.preview_card_path is not None and entry.preview_card_path.is_file():
            return entry.preview_card_path
        try:
            path = await self.renderer.render_preview_card(
                entry.parse_result,
                show_next_media_hint=self.push_parsed_media,
            )
            entry.preview_card_path = path
            return path
        except Exception as exc:
            logger.error(f"渲染 B站粉预览卡片失败: {exc}")
            return None

    async def _prepare_image_segments(
        self, source: Any, prepared: List[tuple[str, Path]]
    ) -> None:
        img_path = await source.get_path()
        if img_path.is_file():
            pages = await asyncio.to_thread(
                prepare_image, img_path, self.temp_dir, self.split_long_images
            )
            prepared.extend(("image", p) for p in pages)

    @staticmethod
    def _prefix_pending(
        pending_at: List[Any], pending_url: str
    ) -> List[Any]:
        chain: List[Any] = [*pending_at]
        if pending_url:
            chain.append(Plain(f"{pending_url}\n"))
        return chain

    async def _prepare_media_artifacts(
        self, entry: _EventArtifactCache
    ) -> List[tuple[str, Path]]:
        """
        准备消息 3 的全部媒体文件，返回 [("image"|"video", Path), ...] 列表。
        同一事件多群发送时复用已落盘的媒体产物，避免重复下载和转码。
        """
        if entry.media_prepared and all(p.is_file() for _, p in entry.media_segments):
            return list(entry.media_segments)

        result = entry.parse_result
        prepared: List[tuple[str, Path]] = []

        # 1) 专栏 / Opus 全文长图（智能分页）
        if result.is_article_long_image and result.article_blocks:
            try:
                if entry.article_page_paths and all(
                    p.is_file() for p in entry.article_page_paths
                ):
                    pages = entry.article_page_paths
                else:
                    pages = await self.renderer.render_article_long_image(
                        result, split_long_images=self.split_long_images
                    )
                    entry.article_page_paths = pages
                for page_path in pages:
                    if page_path.is_file():
                        prepared.append(("image", page_path))
            except Exception as exc:
                logger.error(f"渲染专栏长图失败 dyn_id={result.dyn_id}: {exc}")

        # 2) 视频 / 实况图 / 原图 / 直播关键帧
        for item in result.media_contents:
            if isinstance(item, VideoContent):
                try:
                    v_path = await item.source.get_path()
                    if v_path.is_file():
                        v_path = await transcode_video_audio_to_lc(v_path)
                        item.source.path = v_path
                        prepared.append(("video", v_path))
                except DurationLimitError as exc:
                    logger.info(f"跳过视频发送（超过时长限制）: {exc}")
                except SizeLimitError as exc:
                    logger.info(f"跳过视频发送（超过体积限制）: {exc}")
                except (DownloadLimitError, DownloadError) as exc:
                    logger.warning(f"下载视频失败，仅跳过视频文件: {exc}")
                except Exception as exc:
                    logger.warning(f"处理视频文件异常，仅跳过视频文件: {exc}")

            elif isinstance(item, LivePhotoContent):
                clip_ok = False
                try:
                    clip_path = await item.source.get_path()
                    if clip_path.is_file():
                        clip_path = await transcode_video_audio_to_lc(clip_path)
                        item.source.path = clip_path
                        prepared.append(("video", clip_path))
                        clip_ok = True
                except Exception as exc:
                    logger.warning(f"实况图视频处理失败，回退静态图: {exc}")
                if not clip_ok and item.preview is not None:
                    try:
                        await self._prepare_image_segments(item.preview.source, prepared)
                    except Exception as exc:
                        logger.warning(f"实况图静态回退失败: {exc}")

            elif isinstance(item, ImageContent):
                try:
                    await self._prepare_image_segments(item.source, prepared)
                except Exception as exc:
                    logger.warning(f"下载/处理动态图片失败，已跳过: {exc}")

        entry.media_segments = list(prepared)
        entry.media_prepared = True
        return prepared

    # ==================== Three-Stage Delivery ====================

    async def deliver(
        self,
        *,
        sub_user: str,
        parse_result: ParseResult,
        sub_data: Optional[SubscriptionRecord] = None,
        permit_atall: bool = False,
        cache_key: Optional[str] = None,
    ) -> ThreeStageOutcome:
        """
        按已开启的配置项依次发送 3 段消息（互不阻塞）：
        1. push_header: 纯文字提示头 + 链接 + @
        2. push_preview_card: B站粉 PIL 预览卡片
        3. push_parsed_media: 深度解析媒体本体（视频 / 专栏长图 / 原图 / 实况图 / 关键帧）
        """
        self._maybe_cleanup_temp_files()

        if not self.enabled:
            return ThreeStageOutcome()

        is_live_start = parse_result.kind == "live_start"
        is_live_end = parse_result.kind == "live_end"
        pending_at = (
            []
            if is_live_end
            else self.build_at_components(
                sub_data, is_live_start=is_live_start, permit_atall=permit_atall
            )
        )
        pending_url = "" if is_live_end else (parse_result.url or "").strip()

        # 对同一事件加锁生成产物缓存，避免多群并发重复渲染/下载；
        # 预览卡片与媒体下载分阶段准备，避免大视频下载阻塞消息 1/2 发送。
        lock = self._locks.setdefault(cache_key, asyncio.Lock()) if cache_key else None
        header_sent = False
        preview_sent = False
        media_sent = False
        failed = False
        try:
            # -------- 消息 1：纯文字提示头 + 原链接 + @提醒 --------
            if self.push_header:
                header_text = self.build_header_text(parse_result)
                chain = [*pending_at, Plain(header_text)]
                if await self._send_chain(sub_user, chain):
                    header_sent = True
                    pending_at = []
                    pending_url = ""
                else:
                    failed = True

            # -------- 消息 2：B站粉 PIL 预览卡片 --------
            if self.push_preview_card:
                preview_path = await self._run_with_entry(
                    lock, cache_key, parse_result, self._get_preview_card
                )
                if preview_path is not None and preview_path.is_file():
                    chain = [
                        *self._prefix_pending(pending_at, pending_url),
                        Image.fromFileSystem(str(preview_path)),
                    ]
                    if await self._send_chain(sub_user, chain):
                        preview_sent = True
                        pending_at = []
                        pending_url = ""
                    else:
                        failed = True
                else:
                    failed = True

            # -------- 消息 3：解析出的媒体本体 --------
            if self.push_parsed_media:
                media_artifacts = await self._run_with_entry(
                    lock, cache_key, parse_result, self._prepare_media_artifacts
                )
                if media_artifacts:
                    media_sent, media_failed, pending_at, pending_url = (
                        await self._deliver_media_artifacts(
                            sub_user=sub_user,
                            parse_result=parse_result,
                            artifacts=media_artifacts,
                            pending_at=pending_at,
                            pending_url=pending_url,
                        )
                    )
                    if media_failed:
                        failed = True
        finally:
            if (
                cache_key
                and lock is not None
                and not lock.locked()
                and self._locks.get(cache_key) is lock
            ):
                self._locks.pop(cache_key, None)

        return ThreeStageOutcome(
            header_sent=header_sent,
            preview_sent=preview_sent,
            media_sent=media_sent,
            failed=failed,
        )

    async def _deliver_media_artifacts(
        self,
        *,
        sub_user: str,
        parse_result: ParseResult,
        artifacts: List[tuple[str, Path]],
        pending_at: List[Any],
        pending_url: str = "",
    ) -> tuple[bool, bool, List[Any], str]:
        is_qq = self._is_aiocqhttp_session(sub_user)
        use_forward = (
            is_qq
            and self.forward_threshold > 0
            and len(artifacts) >= self.forward_threshold
        )

        # 若前面两条未发出且存在 @ 提醒或原链接：
        # - 合并转发或首条是视频时，补发一条极简顺位消息确保 @ 与原链接生效；
        # - 首条是普通图片且不合并转发时，可直接附着到首张图片上。
        first_is_video = artifacts[0][0] == "video"
        lead_failed = False
        if (pending_at or pending_url) and (use_forward or first_is_video):
            name = (parse_result.author.name if parse_result.author else "") or "UP主"
            minimal_lead: List[Any] = [*pending_at]
            if pending_url:
                minimal_lead.append(Plain(pending_url))
            else:
                minimal_lead.append(Plain(f"📣 {name} 有新更新"))
            if await self._send_chain(sub_user, minimal_lead):
                pending_at = []
                pending_url = ""
            else:
                lead_failed = True

        if use_forward:
            self_id = await self._resolve_self_id(sub_user)
            node_items: List[Node] = []
            for kind, path in artifacts:
                if not path.is_file():
                    continue
                seg = (
                    Video.fromFileSystem(str(path))
                    if kind == "video"
                    else Image.fromFileSystem(str(path))
                )
                node_items.append(
                    Node(uin=self_id, name="B站订阅解析", content=[seg])
                )
            if node_items:
                if await self._send_chain(sub_user, [Nodes(nodes=node_items)]):
                    return True, lead_failed, pending_at, pending_url
                # 若合并转发失败，降级逐条发送
                logger.warning(f"QQ 合并转发发送失败 sub_user={sub_user}，降级逐条发送")

        any_sent = False
        any_failed = lead_failed
        for kind, path in artifacts:
            if not path.is_file():
                continue
            if kind == "video":
                if await self._send_chain(sub_user, [Video.fromFileSystem(str(path))]):
                    any_sent = True
                else:
                    any_failed = True
            else:
                chain = [
                    *self._prefix_pending(pending_at, pending_url),
                    Image.fromFileSystem(str(path)),
                ]
                if await self._send_chain(sub_user, chain):
                    any_sent = True
                    pending_at = []
                    pending_url = ""
                else:
                    any_failed = True
        return any_sent, any_failed, pending_at, pending_url
