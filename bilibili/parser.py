from __future__ import annotations

import json
from contextlib import suppress
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

from astrbot.api import logger

from ..core.constant import LIVE_BASE_URL, VIDEO_BASE_URL
from ..core.models import (
    Author,
    BiliParseError,
    DownloadError,
    DownloadLimitError,
    DurationLimitError,
    GraphicsContent,
    ImageContent,
    MediaItem,
    MediaSource,
    ParseResult,
    TextContent,
    VideoContent,
)
from ..core.utils import format_duration, normalize_http_url
from .client import BiliClient
from .downloader import BiliDownloader
from .media import make_live_photo

BLOCKED_PCDN_DOMAINS = (
    "mcdn.bilivideo.com",
    "mcdn.bilivideo.cn",
    "szbdyd.com",
    "mountaintoys.cn",
    "nexusedgeio.com",
    "ahdohpiechei.com",
)
_LIVE_PHOTO_DOMAINS = ("hdslb.com", "bilibili.com", "bilivideo.com", "bilivideo.cn")


def _is_pcdn_url(url: str) -> bool:
    if not url:
        return False
    try:
        host = (urlparse(url).hostname or "").lower()
        return any(host == d or host.endswith("." + d) for d in BLOCKED_PCDN_DOMAINS)
    except Exception:
        return False


def _is_allowed_media_url(url: Any, allowed_domains: tuple[str, ...]) -> Optional[str]:
    if not isinstance(url, str):
        return None
    normalized = normalize_http_url(url)
    if not normalized:
        return None
    try:
        host = (urlparse(normalized).hostname or "").lower()
        if any(host == d or host.endswith("." + d) for d in allowed_domains):
            return normalized
    except Exception:
        return None
    return None


def _stream_urls(stream: Any, entries: list[dict[str, Any]], filter_pcdn: bool) -> tuple[str, ...]:
    urls = [getattr(stream, "url", ""), *(getattr(stream, "backup_url", None) or [])]
    for entry in entries:
        if getattr(stream, "url", "") in (
            entry.get("base_url"),
            entry.get("baseUrl"),
            entry.get("url"),
        ):
            urls.extend(entry.get("backup_url") or entry.get("backupUrl") or [])

    candidates: list[str] = []
    for url in urls:
        if not url:
            continue
        parts = urlparse(url)
        host = parts.hostname or ""
        if parts.scheme == "http" and (
            host == "bilivideo.com" or host.endswith(".bilivideo.com")
        ):
            url = parts._replace(scheme="https").geturl()
        if url not in candidates:
            candidates.append(url)
    if filter_pcdn:
        return tuple(u for u in candidates if not _is_pcdn_url(u)) or tuple(candidates)
    return tuple(candidates)


def _normalize_quality_name(raw_quality: str) -> str:
    text = str(raw_quality or "720P").strip().upper()
    if not text.startswith("_"):
        text = f"_{text}"
    return text


def _join_area(parent: Any, area: Any) -> str:
    return " · ".join(
        p for p in (str(parent or "").strip(), str(area or "").strip()) if p
    )


class BiliParser:
    """
    自包含轻量 B站解析器：
    - 优先直接复用轮询到的动态 JSON，减少重复请求；
    - 深度解析视频（DASH+ffmpeg 合并、HTML5 MP4 降级、屏蔽 PCDN）、
      专栏/Opus 长文（段落顺序正文+插图）、图文与 LivePhoto 实况图、转发动态与直播间。
    """

    def __init__(
        self,
        bili_client: BiliClient,
        downloader: BiliDownloader,
        *,
        video_quality: str = "720P",
        video_codec_list: Optional[List[str]] = None,
        block_pcdn: bool = False,
        source_max_minute: int = 10,
    ) -> None:
        self.bili_client = bili_client
        self.downloader = downloader
        self.video_quality_name = _normalize_quality_name(video_quality)
        self.video_codec_names = [
            str(c).strip().upper()
            for c in (video_codec_list or ["AVC", "HEV", "AV1"])
            if str(c).strip()
        ] or ["AVC", "HEV", "AV1"]
        self.block_pcdn = bool(block_pcdn)
        self.max_duration_secs = max(0, int(source_max_minute)) * 60

    def _download_img(self, url: str, default_suffix: str = ".jpg") -> Optional[MediaSource]:
        normalized = normalize_http_url(url)
        if not normalized:
            return None
        return self.downloader.download(normalized, default_suffix=default_suffix)

    def _build_author(
        self,
        name: str,
        *,
        uid: str = "",
        avatar_url: str = "",
        pendant_url: str = "",
    ) -> Author:
        norm_avatar = normalize_http_url(avatar_url)
        norm_pendant = normalize_http_url(pendant_url)
        return Author(
            name=name or "UP主",
            uid=str(uid or ""),
            avatar=self._download_img(norm_avatar, ".jpg") if norm_avatar else None,
            pendant=self._download_img(norm_pendant, ".png") if norm_pendant else None,
        )

    # ==================== Dynamic Entry ====================

    async def parse_dynamic_item(
        self,
        raw_item: Dict[str, Any],
        *,
        _depth: int = 0,
    ) -> ParseResult:
        """
        将轮询得到的单条动态 JSON 深度解析为统一的 ParseResult。
        尽量复用 raw_item 已有字段，仅在需要视频流/AI总结或专栏全文时发起增量请求。
        """
        from msgspec import convert

        from .schemas import DynamicInfo

        dyn_info = convert(raw_item, DynamicInfo)
        dyn_id = dyn_info.id_str
        dyn_type = dyn_info.type
        author = self._build_author(
            dyn_info.name,
            uid=str(dyn_info.mid or ""),
            avatar_url=dyn_info.avatar,
            pendant_url=dyn_info.pendant,
        )
        major = dyn_info.modules.major
        post_text = (dyn_info.text or "").strip()

        # 1) 投稿视频动态
        if (
            dyn_type == "DYNAMIC_TYPE_AV"
            or (major is not None and major.type == "MAJOR_TYPE_ARCHIVE" and major.archive)
        ):
            archive = major.archive if major else None
            bvid = archive.bvid if archive else ""
            if bvid:
                try:
                    return await self.parse_video(
                        bvid=bvid,
                        dyn_id=dyn_id,
                        fallback_author=author,
                    )
                except Exception as exc:
                    logger.warning(f"解析投稿视频 {bvid} 失败，回退基础动态信息: {exc}")
            # 回退：仍构建视频预览卡片
            cover_url = normalize_http_url(archive.cover if archive else "")
            cover_src = self._download_img(cover_url) if cover_url else None
            url = f"{VIDEO_BASE_URL}/{bvid}" if bvid else f"https://t.bilibili.com/{dyn_id}"
            archive_desc = (archive.desc or "").strip() if archive else ""
            if archive_desc == "-":
                archive_desc = ""
            return ParseResult(
                kind="video",
                url=url,
                dyn_id=dyn_id,
                title=(archive.title if archive else "") or dyn_info.title or "",
                text=archive_desc,
                timestamp=dyn_info.timestamp,
                author=author,
                badge_text="投稿视频",
                cover=cover_src,
                preview_images=[cover_src] if cover_src else [],
                llm_image_urls=[cover_url] if cover_url else [],
            )

        # 2) 专栏 / Opus 长文动态
        if self._is_article_dynamic(dyn_info):
            return await self._parse_article_dynamic(dyn_info, author)

        # 3) 转发动态
        if dyn_type == "DYNAMIC_TYPE_FORWARD":
            repost: Optional[ParseResult] = None
            orig = dyn_info.orig
            if (
                _depth < 2
                and isinstance(orig, dict)
                and orig.get("visible", True)
                and orig.get("type") != "DYNAMIC_TYPE_NONE"
            ):
                try:
                    repost = await self.parse_dynamic_item(orig, _depth=_depth + 1)
                except Exception as exc:
                    logger.warning(f"解析转发原动态失败 dyn_id={dyn_id}: {exc}")

            url = f"https://t.bilibili.com/{dyn_id}"
            media_contents: List[MediaItem] = []
            article_blocks: List[TextContent | GraphicsContent] = []
            is_article_long = False
            llm_imgs: List[str] = []
            if repost is not None:
                media_contents.extend(repost.media_contents)
                if repost.is_article_long_image and repost.article_blocks:
                    article_blocks = list(repost.article_blocks)
                    is_article_long = True
                llm_imgs.extend(repost.llm_image_urls)

            return ParseResult(
                kind="forward",
                url=url,
                dyn_id=dyn_id,
                title="",
                text=post_text or "转发动态",
                timestamp=dyn_info.timestamp,
                author=author,
                badge_text="转发动态",
                media_contents=media_contents,
                article_blocks=article_blocks,
                is_article_long_image=is_article_long,
                repost=repost,
                llm_image_urls=llm_imgs,
            )

        # 4) 转发/动态里的直播推荐卡（常见于转发直播间）
        if (
            dyn_type == "DYNAMIC_TYPE_LIVE_RCMD"
            or (major is not None and major.type == "MAJOR_TYPE_LIVE_RCMD" and major.live_rcmd)
        ):
            return self._parse_live_rcmd_dynamic(dyn_info, author)

        # 5) 普通图文 / 纯文字动态（直接复用 raw_item，零额外 API 请求！）
        return self._parse_draw_or_word_dynamic(dyn_info, author)

    @staticmethod
    def _is_article_dynamic(dyn_info: Any) -> bool:
        if dyn_info.type == "DYNAMIC_TYPE_ARTICLE":
            return True
        major = dyn_info.modules.major
        if major is None:
            return False
        if major.type == "MAJOR_TYPE_ARTICLE":
            return True
        if major.type == "MAJOR_TYPE_OPUS" and major.opus is not None:
            # B站新版专栏在动态流里以 MAJOR_TYPE_OPUS + title + /opus/ 链接出现，
            # 或带 fold_action（正文被折叠的图文长文）
            has_title = bool((major.opus.title or "").strip())
            has_fold = bool(major.opus.fold_action)
            if has_title or has_fold:
                return True
        return False

    async def _parse_article_dynamic(
        self, dyn_info: Any, author: Author
    ) -> ParseResult:
        dyn_id = dyn_info.id_str
        major = dyn_info.modules.major
        fallback_title = (dyn_info.title or "").strip()
        fallback_summary = (dyn_info.text or "").strip()
        fallback_url = ""
        if major and major.type == "MAJOR_TYPE_OPUS" and major.opus and major.opus.jump_url:
            fallback_url = normalize_http_url(major.opus.jump_url)
        elif major and major.type == "MAJOR_TYPE_ARTICLE" and major.article and major.article.jump_url:
            fallback_url = normalize_http_url(major.article.jump_url)
        if not fallback_url:
            fallback_url = f"https://www.bilibili.com/opus/{dyn_id}"

        cover_urls = [normalize_http_url(img.url) for img in dyn_info.images if img.url]
        cover_src = self._download_img(cover_urls[0]) if cover_urls else None

        article_cv_id = 0
        if major and major.type == "MAJOR_TYPE_ARTICLE" and major.article:
            with suppress(ValueError, TypeError):
                article_cv_id = int(major.article.id or 0)

        # 尝试拉取完整 Opus 段落，用于消息 3 专栏长图渲染
        opus_result: Optional[ParseResult] = None
        try:
            opus_result = await self._fetch_opus_article(
                dyn_id=dyn_id,
                article_cv_id=article_cv_id,
                fallback_author=author,
                fallback_url=fallback_url,
                fallback_title=fallback_title,
                fallback_summary=fallback_summary,
                fallback_cover=cover_src,
                fallback_cover_urls=cover_urls,
                timestamp=dyn_info.timestamp,
            )
        except Exception as exc:
            logger.warning(f"获取专栏/Opus 全文失败 dyn_id={dyn_id}，回退摘要预览: {exc}")

        if opus_result is not None:
            return opus_result

        preview_images = [self._download_img(u) for u in cover_urls]
        preview_list = [s for s in preview_images if s is not None]
        return ParseResult(
            kind="article",
            url=fallback_url,
            dyn_id=dyn_id,
            title=fallback_title or "专栏动态",
            text=fallback_summary,
            summary=fallback_summary,
            timestamp=dyn_info.timestamp,
            author=author,
            badge_text="专栏",
            cover=cover_src,
            preview_images=preview_list,
            media_contents=[ImageContent(s) for s in preview_list],
            is_article_long_image=False,
            llm_image_urls=cover_urls,
        )

    async def _fetch_opus_article(
        self,
        *,
        dyn_id: str,
        article_cv_id: int,
        fallback_author: Author,
        fallback_url: str,
        fallback_title: str,
        fallback_summary: str,
        fallback_cover: Optional[MediaSource],
        fallback_cover_urls: List[str],
        timestamp: int,
    ) -> ParseResult:
        from bilibili_api.article import Article
        from bilibili_api.opus import Opus
        from msgspec import convert

        from .schemas import ImageNode, OpusItem, TextNode

        self.bili_client._apply_proxy()
        bili_opus = None
        if article_cv_id > 0:
            with suppress(Exception):
                bili_opus = await Article(article_cv_id).turn_to_opus()
        if bili_opus is None and dyn_id.isdigit():
            bili_opus = Opus(int(dyn_id), credential=self.bili_client.credential)
        if bili_opus is None:
            raise BiliParseError("无法构造 Opus 对象")

        opus_info = await bili_opus.get_info()
        if not isinstance(opus_info, dict):
            raise BiliParseError("Opus 接口未返回有效数据")

        opus_data = convert(opus_info, OpusItem)
        author = fallback_author
        if opus_data.author and not author.name:
            author = self._build_author(
                opus_data.author.name or "",
                uid=str(opus_data.author.mid or ""),
                avatar_url=opus_data.author.face or "",
            )

        blocks: List[TextContent | GraphicsContent] = []
        live_photos: List[MediaItem] = []
        all_img_urls: List[str] = list(fallback_cover_urls)
        preview_imgs: List[MediaSource] = []
        current_text = ""
        plain_text_parts: List[str] = []

        for node in opus_data.gen_text_img():
            if isinstance(node, TextNode):
                plain_text_parts.append(node.text)
                current_text = (
                    f"{current_text}\n\n{node.text}" if current_text else node.text
                )
            elif isinstance(node, ImageNode):
                norm_url = normalize_http_url(node.url)
                if not norm_url:
                    continue
                if norm_url not in all_img_urls:
                    all_img_urls.append(norm_url)
                src = self.downloader.download(norm_url, default_suffix=".jpg")
                preview_imgs.append(src)
                clip = _is_allowed_media_url(node.live_url, _LIVE_PHOTO_DOMAINS)
                if clip is not None:
                    if current_text.strip():
                        blocks.append(TextContent(current_text.strip()))
                        current_text = ""
                    live_photos.append(
                        make_live_photo(
                            self.downloader,
                            clip,
                            ImageContent(src),
                        )
                    )
                    blocks.append(GraphicsContent(source=src, text=""))
                else:
                    blocks.append(GraphicsContent(source=src, text=current_text.strip()))
                    current_text = ""

        if current_text.strip():
            blocks.append(TextContent(current_text.strip()))

        full_text = "\n\n".join(plain_text_parts).strip()
        summary = fallback_summary or (
            full_text[:220] + ("…" if len(full_text) > 220 else "")
        )
        title = (opus_data.title or "").strip() or fallback_title or "专栏"
        cover = fallback_cover or (preview_imgs[0] if preview_imgs else None)

        return ParseResult(
            kind="article",
            url=fallback_url,
            dyn_id=dyn_id,
            title=title,
            text=full_text or summary,
            summary=summary,
            timestamp=opus_data.timestamp or timestamp,
            author=author,
            badge_text="专栏",
            cover=cover,
            preview_images=[cover] if cover else preview_imgs[:3],
            media_contents=live_photos,
            article_blocks=blocks,
            is_article_long_image=bool(blocks),
            llm_image_urls=all_img_urls[:9],
        )

    def _parse_draw_or_word_dynamic(
        self, dyn_info: Any, author: Author
    ) -> ParseResult:
        dyn_id = dyn_info.id_str
        text = (dyn_info.text or "").strip()
        title = (dyn_info.title or "").strip()
        preview_sources: List[MediaSource] = []
        media_contents: List[MediaItem] = []
        llm_img_urls: List[str] = []

        for img in dyn_info.images:
            norm_url = normalize_http_url(img.url)
            if not norm_url:
                continue
            llm_img_urls.append(norm_url)
            src = self.downloader.download(norm_url, default_suffix=".jpg")
            preview_sources.append(src)
            preview_content = ImageContent(source=src)
            clip = _is_allowed_media_url(img.live_url, _LIVE_PHOTO_DOMAINS)
            if clip is not None:
                media_contents.append(
                    make_live_photo(self.downloader, clip, preview_content)
                )
            else:
                media_contents.append(preview_content)

        url = f"https://t.bilibili.com/{dyn_id}"
        return ParseResult(
            kind="draw",
            url=url,
            dyn_id=dyn_id,
            title=title,
            text=text,
            timestamp=dyn_info.timestamp,
            author=author,
            badge_text="图文动态" if preview_sources else "文字动态",
            preview_images=preview_sources,
            media_contents=media_contents,
            llm_image_urls=llm_img_urls,
        )

    def _parse_live_rcmd_dynamic(
        self, dyn_info: Any, author: Author
    ) -> ParseResult:
        dyn_id = dyn_info.id_str
        title = "正在直播"
        cover_url = ""
        room_url = f"https://t.bilibili.com/{dyn_id}"
        area_text = ""

        major = dyn_info.modules.major
        if major and major.live_rcmd and major.live_rcmd.content:
            with suppress(Exception):
                payload = json.loads(major.live_rcmd.content)
                live_info = payload.get("live_play_info") or {}
                title = str(live_info.get("title") or title)
                cover_url = normalize_http_url(live_info.get("cover") or "")
                room_id = live_info.get("room_id")
                if room_id:
                    room_url = f"{LIVE_BASE_URL}/{room_id}"
                area_text = _join_area(
                    live_info.get("parent_area_name"), live_info.get("area_name")
                )

        cover_src = self._download_img(cover_url) if cover_url else None
        return ParseResult(
            kind="live_start",
            url=room_url,
            dyn_id=dyn_id,
            title=title,
            text=dyn_info.text or title,
            timestamp=dyn_info.timestamp,
            author=author,
            badge_text="直播动态",
            area_text=area_text,
            cover=cover_src,
            preview_images=[cover_src] if cover_src else [],
            llm_image_urls=[cover_url] if cover_url else [],
        )

    # ==================== Video Parsing & Download ====================

    async def parse_video(
        self,
        *,
        bvid: str,
        page_num: int = 1,
        dyn_id: str = "",
        fallback_author: Optional[Author] = None,
    ) -> ParseResult:
        """解析 B站投稿视频详情与按需视频流下载。"""
        from bilibili_api.video import MP4StreamDownloadURL, Video
        from msgspec import convert

        from .schemas import VideoInfo

        self.bili_client._apply_proxy()
        video = Video(bvid=bvid, credential=self.bili_client.credential)

        raw_info = await video.get_info()
        video_info = convert(raw_info, VideoInfo)
        page_info = video_info.extract_info_with_page(page_num)

        owner = video_info.owner
        author = fallback_author or self._build_author(
            (owner.name if owner else "") or "",
            uid=str((owner.mid if owner else 0) or ""),
            avatar_url=(owner.face if owner else "") or "",
        )
        if owner and not author.uid and owner.mid:
            author.uid = str(owner.mid)
        if owner and not author.avatar and owner.face:
            author.avatar = self._download_img(normalize_http_url(owner.face))

        url = f"{VIDEO_BASE_URL}/{video_info.bvid}"
        if page_info.index > 0:
            url += f"?p={page_info.index + 1}"

        cover_url = normalize_http_url(page_info.cover or video_info.pic or "")
        cover_src = self._download_img(cover_url) if cover_url else None

        async def _download_video() -> Path:
            output_path = (
                self.downloader.temp_dir / f"{video_info.bvid}-p{page_info.index + 1}.mp4"
            )
            if (
                self.max_duration_secs > 0
                and page_info.duration > self.max_duration_secs
            ):
                raise DurationLimitError(
                    f"视频时长 {page_info.duration}s 超过上限 {self.max_duration_secs}s"
                )

            if output_path.is_file() and output_path.stat().st_size > 0:
                self.downloader.check_size(output_path)
                return output_path

            video_urls, audio_urls = await self._extract_video_streams(
                video, page_index=page_info.index
            )
            if not video_urls:
                raise DownloadError("未找到可用的视频流地址")

            if not audio_urls:
                video_source.url = video_urls[0]
                return await self.downloader.download(
                    video_urls[0],
                    file_name=output_path.name,
                    backup_urls=video_urls[1:],
                ).get_path()

            try:
                return await self.downloader.download_av_and_merge(
                    video_urls[0],
                    audio_urls[0],
                    output_path=output_path,
                    video_backups=video_urls[1:],
                    audio_backups=audio_urls[1:],
                    check_total_size=True,
                )
            except DownloadLimitError:
                raise
            except DownloadError as dash_exc:
                logger.warning(
                    f"视频 {video_info.bvid} DASH 下载/合并失败 ({dash_exc})，降级尝试 HTML5 MP4"
                )
                playurl = await video.get_download_url(
                    page_index=page_info.index, html5=True
                )
                playurl = playurl.get("video_info") or playurl
                entries = playurl.get("durl") or []
                if len(entries) != 1 or not str(playurl.get("format", "")).startswith(
                    "mp4"
                ):
                    raise DownloadError("B站 HTML5 接口未返回完整 MP4 地址") from dash_exc
                mp4_stream = MP4StreamDownloadURL(url=entries[0].get("url") or "")
                candidates = _stream_urls(mp4_stream, entries, self.block_pcdn)
                if not candidates:
                    raise DownloadError("B站 HTML5 接口未返回可用 MP4 地址") from dash_exc
                video_source.url = candidates[0]
                return await self.downloader.download(
                    candidates[0],
                    file_name=output_path.name,
                    backup_urls=candidates[1:],
                ).get_path()

        video_source = MediaSource(_download_video)
        video_content = VideoContent(source=video_source)

        return ParseResult(
            kind="video",
            url=url,
            dyn_id=dyn_id or video_info.bvid,
            title=page_info.title,
            text=(video_info.desc or "").strip(),
            timestamp=page_info.timestamp,
            author=author,
            badge_text="投稿视频",
            cover=cover_src,
            preview_images=[cover_src] if cover_src else [],
            media_contents=[video_content],
            llm_image_urls=[cover_url] if cover_url else [],
            extra={"duration": page_info.duration, "bvid": video_info.bvid},
        )

    async def _extract_video_streams(
        self, video: Any, *, page_index: int = 0
    ) -> tuple[tuple[str, ...], tuple[str, ...]]:
        from bilibili_api.video import (
            AudioStreamDownloadURL,
            MP4StreamDownloadURL,
            VideoCodecs,
            VideoDownloadURLDataDetecter,
            VideoQuality,
            VideoStreamDownloadURL,
        )

        download_url_data = await video.get_download_url(page_index=page_index)
        source = download_url_data.get("video_info") or download_url_data
        dash = source.get("dash") or {}
        for video_data in dash.get("video") or []:
            codecs = video_data.get("codecs", "")
            if isinstance(codecs, str) and codecs.startswith("hvc1"):
                video_data["codecs"] = f"hev,{codecs}"

        quality_enum = getattr(
            VideoQuality, self.video_quality_name, VideoQuality._720P
        )
        codec_enums = [
            getattr(VideoCodecs, name, VideoCodecs.AVC)
            for name in self.video_codec_names
        ]
        detecter = VideoDownloadURLDataDetecter(download_url_data)
        streams = detecter.detect_best_streams(
            video_max_quality=quality_enum,
            codecs=codec_enums,
            no_dolby_video=True,
            no_hdr=True,
        )
        if not streams:
            raise DownloadError("未找到匹配画质/编码的视频流")

        video_stream = streams[0]
        if isinstance(video_stream, MP4StreamDownloadURL):
            return _stream_urls(video_stream, source.get("durl") or [], self.block_pcdn), ()
        if not isinstance(video_stream, VideoStreamDownloadURL):
            raise DownloadError("未找到可下载的视频流")

        video_urls = _stream_urls(video_stream, dash.get("video") or [], self.block_pcdn)
        audio_stream = streams[1] if len(streams) > 1 else None
        if not isinstance(audio_stream, AudioStreamDownloadURL):
            return video_urls, ()

        audio_entries = list(dash.get("audio") or [])
        flac_audio = (dash.get("flac") or {}).get("audio")
        if flac_audio:
            audio_entries.append(flac_audio)
        audio_entries.extend((dash.get("dolby") or {}).get("audio") or [])
        audio_urls = _stream_urls(audio_stream, audio_entries, self.block_pcdn)
        return video_urls, audio_urls

    # ==================== Live Start / Live End ====================

    @staticmethod
    def _extract_live_base(
        live_info: Dict[str, Any], uid: int, default_title: str
    ) -> tuple[int, str, str, str, str, str]:
        room_id = int(live_info.get("room_id") or 0)
        uname = str(live_info.get("uname") or f"UID {uid}")
        title = str(live_info.get("title") or default_title)
        avatar_url = normalize_http_url(live_info.get("face") or "")
        cover_url = normalize_http_url(
            live_info.get("cover_from_user") or live_info.get("keyframe") or ""
        )
        area_text = _join_area(
            live_info.get("area_v2_parent_name"), live_info.get("area_v2_name")
        )
        return room_id, uname, title, avatar_url, cover_url, area_text

    async def parse_live_start(
        self, live_info: Dict[str, Any], uid: int
    ) -> ParseResult:
        """解析直播开播信息：补全直播间分区/标签与实时关键帧。"""
        room_id, uname, title, avatar_url, cover_url, area_text = (
            self._extract_live_base(live_info, uid, "直播间开播")
        )
        keyframe_url = normalize_http_url(live_info.get("keyframe") or "")
        tags_text = str(live_info.get("tag_name") or "").strip()
        live_ts = int(live_info.get("live_time") or 0)

        # 若 room_id 有效，尝试拉取完整直播间详情（补全 keyframe / tags / avatar）
        if room_id > 0:
            try:
                from bilibili_api.live import LiveRoom
                from msgspec import convert

                from .schemas import RoomData

                self.bili_client._apply_proxy()
                room = LiveRoom(
                    room_display_id=room_id, credential=self.bili_client.credential
                )
                room_data = convert(await room.get_room_info(), RoomData)
                title = room_data.title or title
                uname = room_data.name or uname
                avatar_url = normalize_http_url(room_data.avatar) or avatar_url
                cover_url = normalize_http_url(room_data.cover) or cover_url
                keyframe_url = normalize_http_url(room_data.keyframe) or keyframe_url
                area_text = room_data.area_text or area_text
                tags_text = room_data.tags or tags_text
            except Exception as exc:
                logger.debug(f"拉取直播间详情失败 room_id={room_id}，使用轮询字段: {exc}")

        author = self._build_author(uname, uid=str(uid), avatar_url=avatar_url)
        cover_src = self._download_img(cover_url) if cover_url else None
        media_contents: List[MediaItem] = []
        if keyframe_url and keyframe_url != cover_url:
            kf_src = self._download_img(keyframe_url)
            if kf_src is not None:
                media_contents.append(ImageContent(source=kf_src))

        url = f"{LIVE_BASE_URL}/{room_id}" if room_id > 0 else f"https://space.bilibili.com/{uid}"
        detail_lines = []
        if area_text:
            detail_lines.append(f"分区：{area_text}")
        if tags_text:
            detail_lines.append(f"标签：{tags_text}")

        return ParseResult(
            kind="live_start",
            url=url,
            dyn_id=f"live_start:{room_id or uid}:{live_ts}",
            title=title,
            text="\n".join(detail_lines) if detail_lines else "正在直播中",
            timestamp=live_ts,
            author=author,
            badge_text="直播开播",
            area_text=area_text,
            cover=cover_src,
            preview_images=[cover_src] if cover_src else [],
            media_contents=media_contents,
            llm_image_urls=[u for u in (cover_url, keyframe_url) if u],
        )

    def parse_live_end(
        self, live_info: Dict[str, Any], uid: int, duration_secs: int = 0
    ) -> ParseResult:
        """构建直播下播通知结果（无消息 3 媒体本体）。"""
        room_id, uname, title, avatar_url, cover_url, area_text = (
            self._extract_live_base(live_info, uid, "直播间已下播")
        )
        duration_text = format_duration(duration_secs) if duration_secs > 0 else "未知"

        author = self._build_author(uname, uid=str(uid), avatar_url=avatar_url)
        cover_src = self._download_img(cover_url) if cover_url else None
        url = f"{LIVE_BASE_URL}/{room_id}" if room_id > 0 else f"https://space.bilibili.com/{uid}"

        return ParseResult(
            kind="live_end",
            url=url,
            dyn_id=f"live_end:{room_id or uid}",
            title=title,
            text=f"直播已结束\n本场直播时长：{duration_text}",
            timestamp=0,
            author=author,
            badge_text="直播下播",
            live_duration_text=duration_text,
            area_text=area_text,
            cover=cover_src,
            preview_images=[cover_src] if cover_src else [],
            media_contents=[],
        )
