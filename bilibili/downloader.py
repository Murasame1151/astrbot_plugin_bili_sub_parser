from __future__ import annotations

import asyncio
from mimetypes import guess_type
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Dict, Optional
from urllib.parse import urlsplit
from uuid import uuid4
from weakref import WeakValueDictionary

import aiohttp
from astrbot.api import logger

from ..core.constant import COMMON_HEADER
from ..core.models import (
    DownloadError,
    MediaSource,
    SizeLimitError,
    ZeroSizeError,
)
from .media import detect_file_suffix, generate_file_name, merge_av

try:
    import aiofiles  # type: ignore
except ImportError:  # pragma: no cover
    aiofiles = None


class BiliDownloader:
    """基于 aiohttp 的轻量 B站媒体流式下载与 DASH 合并器。"""

    def __init__(
        self,
        temp_dir: Path,
        *,
        max_size_mb: int = 100,
        timeout_secs: int = 60,
        retry_times: int = 2,
        proxy: Optional[str] = None,
        headers: Optional[Dict[str, str]] = None,
    ) -> None:
        self.temp_dir = Path(temp_dir)
        self.temp_dir.mkdir(parents=True, exist_ok=True)
        self.max_size_bytes = max(1, int(max_size_mb)) * 1024 * 1024
        self.timeout_secs = max(5, int(timeout_secs))
        self.retry_times = max(0, int(retry_times))
        self.proxy = (proxy or "").strip() or None
        self.default_headers = dict(COMMON_HEADER if headers is None else headers)
        self._client: Optional[aiohttp.ClientSession] = None
        self._cache_locks: WeakValueDictionary[Path, asyncio.Lock] = (
            WeakValueDictionary()
        )

    @property
    def client(self) -> aiohttp.ClientSession:
        if self._client is None or self._client.closed:
            self._client = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self.timeout_secs),
            )
        return self._client

    async def close(self) -> None:
        if self._client is not None and not self._client.closed:
            await self._client.close()
        self._client = None

    def download(
        self,
        url: str,
        *,
        file_name: Optional[str] = None,
        default_suffix: str = "",
        headers: Optional[Dict[str, str]] = None,
        backup_urls: tuple[str, ...] = (),
        retries: Optional[int] = None,
    ) -> MediaSource:
        """创建按需加载的 MediaSource，并发调用复用同一缓存文件。"""
        request_headers = self.default_headers if headers is None else headers
        retry_count = self.retry_times if retries is None else max(0, int(retries))

        async def _load() -> Path:
            return await self._download_http(
                url,
                file_name=file_name,
                default_suffix=default_suffix,
                headers=request_headers,
                backup_urls=backup_urls,
                retries=retry_count,
            )

        return MediaSource.from_url(url, _load)

    async def _download_http(
        self,
        url: str,
        *,
        file_name: Optional[str],
        default_suffix: str,
        headers: Dict[str, str],
        backup_urls: tuple[str, ...],
        retries: int,
    ) -> Path:
        self.temp_dir.mkdir(parents=True, exist_ok=True)
        path = self.temp_dir / (file_name or generate_file_name(url))
        path.parent.mkdir(parents=True, exist_ok=True)
        mime, encoding = guess_type(path.name)
        infer_suffix = (
            not file_name
            and encoding is None
            and mime in (None, "application/octet-stream", "binary/octet-stream")
        )
        cache_key = path if file_name else path.with_suffix("")
        lock = self._cache_locks.get(cache_key)
        if lock is None:
            lock = self._cache_locks[cache_key] = asyncio.Lock()

        async with lock:
            if path.is_file() and path.stat().st_size > 0:
                self.check_size(path)
                if infer_suffix:
                    resolved = cache_key.with_suffix(
                        detect_file_suffix(path) or default_suffix
                    )
                    if resolved != path:
                        return path.replace(resolved)
                return path
            if infer_suffix:
                for cached in sorted(self.temp_dir.glob(f"{cache_key.name}.*")):
                    if cached.is_file() and cached.stat().st_size > 0:
                        self.check_size(cached)
                        return cached

            last_error: Optional[Exception] = None
            for attempt in range(retries + 1):
                for candidate in (url, *backup_urls):
                    partial_path = path.with_name(f".{uuid4().hex}.part")
                    try:
                        content_type = await self._download_once(
                            candidate, partial_path, headers=headers
                        )
                        if not partial_path.is_file() or partial_path.stat().st_size == 0:
                            raise ZeroSizeError("下载得到空文件")
                        final_path = path
                        if infer_suffix:
                            suffix = detect_file_suffix(
                                partial_path, content_type=content_type
                            )
                            final_path = cache_key.with_suffix(suffix or default_suffix)
                        return partial_path.replace(final_path)
                    except SizeLimitError:
                        raise
                    except ZeroSizeError as exc:
                        if not backup_urls:
                            raise
                        last_error = exc
                    except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
                        last_error = exc
                    finally:
                        if partial_path.exists():
                            try:
                                await asyncio.to_thread(
                                    partial_path.unlink, missing_ok=True
                                )
                            except OSError:
                                pass
                    if backup_urls:
                        logger.warning(
                            f"媒体直链失败，尝试备用源: host={urlsplit(candidate).hostname}, "
                            f"error={type(last_error).__name__}"
                        )
                if attempt < retries:
                    await asyncio.sleep(1 + attempt)
            raise DownloadError(f"媒体下载失败: {last_error}") from last_error

    async def _download_once(
        self, url: str, path: Path, *, headers: Dict[str, str]
    ) -> Optional[str]:
        async with self.client.get(
            url, headers=headers, allow_redirects=True, proxy=self.proxy
        ) as response:
            response.raise_for_status()
            content_length = (
                response.content_length
                if response.headers.get("Content-Encoding", "identity").lower()
                == "identity"
                else None
            )
            if content_length == 0:
                raise ZeroSizeError("服务端返回空内容")
            if content_length and content_length > self.max_size_bytes:
                raise SizeLimitError(
                    f"文件体积 {content_length / 1024 / 1024:.1f}MB 超过限制"
                )

            downloaded = 0
            async def _drain(write_chunk) -> None:
                nonlocal downloaded
                async for chunk in response.content.iter_chunked(512 * 1024):
                    downloaded += len(chunk)
                    if downloaded > self.max_size_bytes:
                        raise SizeLimitError("下载流超过体积限制")
                    await write_chunk(chunk)

            if aiofiles is not None:
                async with aiofiles.open(path, "wb") as f:
                    await _drain(f.write)
            else:
                with open(path, "wb") as f:
                    async def _sync_write(chunk: bytes) -> None:
                        f.write(chunk)
                    await _drain(_sync_write)

            if content_length and downloaded < content_length:
                raise aiohttp.ClientError(
                    f"HTTP 传输不完整 {downloaded}/{content_length}"
                )
            return response.headers.get("Content-Type")

    def check_size(self, *paths: Path) -> None:
        size = sum(path.stat().st_size for path in paths)
        if size > self.max_size_bytes:
            raise SizeLimitError(f"媒体大小 {size / 1024 / 1024:.1f}MB 超过限制")

    async def probe_size(self, url: str, headers: Dict[str, str]) -> int:
        try:
            async with self.client.head(
                url, headers={**headers, "Accept-Encoding": "identity"},
                allow_redirects=True, proxy=self.proxy, timeout=aiohttp.ClientTimeout(total=4),
            ) as resp:
                if (resp.status == 200 and
                        resp.headers.get("Content-Encoding", "identity").lower() == "identity"):
                    return resp.content_length or 0
        except (aiohttp.ClientError, asyncio.TimeoutError):
            pass
        return 0

    async def download_av_and_merge(
        self,
        v_url: str,
        a_url: str,
        *,
        output_path: Path,
        headers: Optional[Dict[str, str]] = None,
        video_backups: tuple[str, ...] = (),
        audio_backups: tuple[str, ...] = (),
        check_total_size: bool = True,
    ) -> Path:
        """并发下载 DASH 视频流与音频流并使用 ffmpeg 合并为 MP4。"""
        request_headers = self.default_headers if headers is None else headers
        if check_total_size:
            sizes = await asyncio.gather(
                self.probe_size(v_url, request_headers),
                self.probe_size(a_url, request_headers),
            )
            if sum(sizes) > self.max_size_bytes:
                raise SizeLimitError(
                    f"音视频总大小 {sum(sizes) / 1024 / 1024:.1f}MB 超过限制"
                )

        self.temp_dir.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=self.temp_dir) as directory:
            staging_dir = Path(Path(directory).name)
            v_name = generate_file_name(v_url, ".m4s")
            a_name = generate_file_name(a_url, ".m4s")
            v_task = asyncio.ensure_future(
                self.download(
                    v_url,
                    file_name=str(staging_dir / f"video-{v_name}"),
                    headers=request_headers,
                    backup_urls=video_backups,
                ).get_path()
            )
            a_task = asyncio.ensure_future(
                self.download(
                    a_url,
                    file_name=str(staging_dir / f"audio-{a_name}"),
                    headers=request_headers,
                    backup_urls=audio_backups,
                ).get_path()
            )
            try:
                v_path, a_path = await asyncio.gather(v_task, a_task)
            finally:
                for task in (v_task, a_task):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(v_task, a_task, return_exceptions=True)

            self.check_size(v_path, a_path)
            merged = Path(directory) / "merged.mp4"
            try:
                await merge_av(v_path=v_path, a_path=a_path, output_path=merged)
            except RuntimeError as exc:
                raise DownloadError(str(exc)) from exc
            self.check_size(merged)
            merged.replace(output_path)
        return output_path
