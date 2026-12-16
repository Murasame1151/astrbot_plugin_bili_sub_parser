from __future__ import annotations

import asyncio
import hashlib
import mimetypes
import time
from bisect import bisect_right
from contextlib import suppress
from math import ceil
from pathlib import Path
from typing import TYPE_CHECKING, Optional
from urllib.parse import urlsplit
from uuid import uuid4

from astrbot.api import logger
from PIL import Image, ImageOps

from ..core.models import ImageContent, LivePhotoContent, MediaSource

if TYPE_CHECKING:
    from .downloader import BiliDownloader

PAGE_HEIGHT = 16_000
WEBP_LIMIT = 16_383

_CONTENT_TYPE_SUFFIX = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "video/mp4": ".mp4",
    "video/quicktime": ".mov",
    "audio/mp4": ".m4a",
    "audio/mpeg": ".mp3",
}


def generate_file_name(url: str, default_suffix: str = "") -> str:
    """根据 URL 生成稳定、安全的本地缓存文件名。"""
    digest = hashlib.sha256(url.encode("utf-8", errors="ignore")).hexdigest()[:24]
    path_name = Path(urlsplit(url).path).name
    suffix = Path(path_name).suffix.lower() if path_name else ""
    if suffix and len(suffix) <= 8 and suffix[1:].isalnum():
        return f"{digest}{suffix}"
    return f"{digest}{default_suffix}"


def detect_file_suffix(path: Path, content_type: Optional[str] = None) -> str:
    """基于文件魔数与 Content-Type 推断文件扩展名。"""
    try:
        with open(path, "rb") as f:
            head = f.read(32)
    except OSError:
        head = b""

    if head.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return ".webp"
    if len(head) >= 12 and head[4:8] == b"ftyp":
        brand = head[8:12]
        if brand == b"qt  ":
            return ".mov"
        return ".mp4"

    if content_type:
        mime = content_type.split(";", 1)[0].strip().lower()
        if mime in _CONTENT_TYPE_SUFFIX:
            return _CONTENT_TYPE_SUFFIX[mime]
        guessed = mimetypes.guess_extension(mime)
        if guessed:
            return ".jpg" if guessed == ".jpe" else guessed

    return ""


# ==================== FFmpeg Merge & Audio Transcode ====================


async def _run_ffmpeg(
    args: tuple[str, ...],
    output: Path,
    *,
    err_prefix: str,
) -> None:
    """运行 ffmpeg 子进程，统一处理取消清理与错误捕获。"""
    try:
        process = await asyncio.create_subprocess_exec(
            "ffmpeg",
            "-nostdin",
            "-y",
            "-v",
            "error",
            *args,
            str(output),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError as exc:
        raise RuntimeError("ffmpeg 未安装或无法找到可执行文件") from exc

    try:
        _, stderr = await process.communicate()
    except asyncio.CancelledError:
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
            await process.communicate()
        raise

    if process.returncode != 0 or not output.is_file():
        details = (stderr or b"")[:400].decode(errors="replace").strip()
        raise RuntimeError(f"{err_prefix}: {details}")


async def merge_av(*, v_path: Path, a_path: Path, output_path: Path) -> None:
    """使用 ffmpeg 无损封装音视频流为 MP4。"""
    partial_path = output_path.with_name(f".{uuid4().hex}.part{output_path.suffix}")
    logger.info(f"合并音视频: {v_path.name} + {a_path.name} -> {output_path.name}")
    try:
        await _run_ffmpeg(
            (
                "-i",
                str(v_path),
                "-i",
                str(a_path),
                "-c",
                "copy",
                "-map",
                "0:v:0",
                "-map",
                "1:a:0",
                "-movflags",
                "+faststart",
            ),
            partial_path,
            err_prefix="ffmpeg 合并失败",
        )
        partial_path.replace(output_path)
    finally:
        partial_path.unlink(missing_ok=True)


async def write_mp4_with_aac_lc(
    source: Path,
    output: Path,
    *,
    stream_maps: tuple[str, ...] = (),
    encode_h264: bool = False,
) -> None:
    """将本地视频写出为 AAC-LC 音频的 MP4，提升 QQ 端兼容性。"""
    map_args = tuple(arg for stream in stream_maps for arg in ("-map", stream))
    video_args = (
        ("-c:v", "libx264", "-pix_fmt", "yuv420p") if encode_h264 else ("-c:v", "copy")
    )
    await _run_ffmpeg(
        (
            "-i",
            str(source),
            *map_args,
            *video_args,
            "-c:a",
            "aac",
            "-profile:a",
            "aac_low",
            "-movflags",
            "+faststart",
        ),
        output,
        err_prefix="ffmpeg 转码失败",
    )


async def transcode_video_audio_to_lc(path: Path) -> Path:
    """检测视频音频编码配置，若非 AAC-LC 则转码为 AAC-LC（无 ffprobe/ffmpeg 时跳过）。"""
    try:
        probe = await asyncio.create_subprocess_exec(
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "a:0",
            "-show_entries",
            "stream=profile",
            "-of",
            "default=nw=1:nk=1",
            str(path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await probe.communicate()
        profile = (out or b"").decode(errors="ignore").strip()
    except Exception:
        return path

    if not profile or profile.lower() in ("lc", "aac_lc", "aac lc"):
        return path

    out_path = path.with_name(f"{path.stem}_lc.mp4")
    if out_path.is_file():
        return out_path

    partial = out_path.with_name(f".{uuid4().hex}.part.mp4")
    try:
        await write_mp4_with_aac_lc(path, partial)
        partial.replace(out_path)
    except Exception as exc:
        logger.warning(f"音频转码 AAC-LC 失败({profile})，继续使用原文件: {exc}")
        partial.unlink(missing_ok=True)
        return path

    try:
        await asyncio.to_thread(path.unlink, missing_ok=True)
    except OSError:
        pass
    return out_path


def make_live_photo(
    downloader: "BiliDownloader",
    clip_url: str,
    preview: Optional[ImageContent],
    *,
    headers: Optional[dict[str, str]] = None,
) -> LivePhotoContent:
    """构建实况图内容，QuickTime (.mov) 按需转为 MP4。"""
    source = downloader.download(clip_url, default_suffix=".mp4", headers=headers)

    async def load_clip() -> Path:
        path = await source.get_path()
        if path.suffix.lower() != ".mov":
            return path
        output = path.with_name(f"{path.stem}-live.mp4")
        if output.is_file():
            return output
        partial = output.with_name(f".{uuid4().hex}.part.mp4")
        try:
            streams = ("0:v:0", "0:a:0?")
            try:
                await write_mp4_with_aac_lc(
                    path, partial, stream_maps=streams, encode_h264=True
                )
            except RuntimeError:
                await write_mp4_with_aac_lc(path, partial, stream_maps=streams)
            if not output.is_file():
                partial.replace(output)
            return output
        finally:
            partial.unlink(missing_ok=True)

    return LivePhotoContent(
        source=MediaSource.from_url(clip_url, load_clip),
        preview=preview,
    )


# ==================== Smart Long-Image Pagination ====================


def _photo_ends(image: Image.Image) -> list[int]:
    ends: list[int] = []
    top = 0
    for count in range(ceil(image.height / PAGE_HEIGHT), 1, -1):
        target = top + (image.height - top) // count
        low = max(target - 512, image.height - (count - 1) * PAGE_HEIGHT)
        high = min(target + 512, top + PAGE_HEIGHT)
        for y in sorted(range(low, high + 1), key=lambda pos: abs(pos - target)):
            with image.crop((0, max(0, y - 1), image.width, min(image.height, y + 1))) as strip:
                if strip.getcolors(1):
                    target = y
                    break
        ends.append(target)
        top = target
    return [*ends, image.height]


def _card_ends(height: int, breaks: dict[int, int]) -> list[int]:
    points = [0]
    for end in sorted({y for y in breaks if 0 < y < height}) + [height]:
        start = points[-1]
        count = ceil((end - start) / PAGE_HEIGHT)
        points.extend(start + (end - start) * i // count for i in range(1, count))
        points.append(end)

    remaining = [0] * len(points)
    for i in range(len(points) - 2, -1, -1):
        last = bisect_right(points, points[i] + PAGE_HEIGHT) - 1
        remaining[i] = 1 + remaining[last]

    ends: list[int] = []
    top = 0
    for count in range(remaining[0], 1, -1):
        target = top + (height - top) // count
        first = bisect_right(points, top)
        stop = bisect_right(points, top + PAGE_HEIGHT)
        candidates = (
            points[i] for i in range(first, stop) if remaining[i] == count - 1
        )
        top = min(candidates, key=lambda y: abs(y - target) + 128 * breaks.get(y, 3))
        ends.append(top)
    return [*ends, height]


def save_pages(
    image: Image.Image,
    directory: Path,
    split: bool,
    original: Optional[Path] = None,
    *,
    breaks: Optional[dict[int, int]] = None,
    prefix: str = "bili",
) -> list[Path]:
    """按阅读顺序保存单图或智能分页长图（超过 16000px 自动在段落/空白边界切分）。"""
    directory.mkdir(parents=True, exist_ok=True)
    paginate = split and image.height > PAGE_HEIGHT
    oversized = image.width > WEBP_LIMIT or (not paginate and image.height > WEBP_LIMIT)
    if oversized and original is not None and not paginate:
        return [original]

    extension = ".png" if oversized else ".webp"
    pages: list[Path] = []
    top = 0
    try:
        ends = [image.height]
        if paginate:
            ends = (
                _photo_ends(image)
                if breaks is None
                else _card_ends(image.height, breaks)
            )
        for end in ends:
            path = directory / f"{prefix}_{uuid4().hex}{extension}"
            pages.append(path)
            page = image.crop((0, top, image.width, end)) if paginate else image
            try:
                if oversized:
                    page.save(path, format="PNG")
                else:
                    page.save(path, format="WEBP", quality=85, method=4)
            finally:
                if paginate:
                    page.close()
            top = end

        if original is not None and not paginate and pages:
            if pages[0].stat().st_size >= original.stat().st_size:
                pages[0].unlink(missing_ok=True)
                return [original]
        return pages
    except Exception:
        for path in pages:
            path.unlink(missing_ok=True)
        raise


def prepare_image(path: Path, directory: Path, split: bool) -> list[Path]:
    """保留动图原样，静态超长图按配置分页切图。"""
    with Image.open(path) as image:
        if getattr(image, "is_animated", False) or getattr(image, "n_frames", 1) > 1:
            return [path]
        ImageOps.exif_transpose(image, in_place=True)
        return save_pages(image, directory, split, original=path)


def cleanup_expired_files(temp_dir: Path, ttl_secs: int) -> int:
    """清理临时目录中超过 TTL 的媒体与渲染缓存文件。"""
    if not temp_dir.is_dir():
        return 0
    cutoff = time.time() - max(60, int(ttl_secs))
    removed = 0
    for entry in temp_dir.iterdir():
        try:
            if not entry.is_file():
                continue
            if entry.stat().st_mtime < cutoff:
                entry.unlink(missing_ok=True)
                removed += 1
        except OSError:
            continue
    return removed
