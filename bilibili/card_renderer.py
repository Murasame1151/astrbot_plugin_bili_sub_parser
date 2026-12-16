from __future__ import annotations

import asyncio
from datetime import datetime
from io import BytesIO
from pathlib import Path
from typing import Any, List, Optional, Tuple
from uuid import uuid4

from astrbot.api import logger
from PIL import Image, ImageDraw, ImageFont, ImageOps

from ..core.constant import FONT_PATH, MEDIA_BUTTON_PATH
from ..core.models import (
    Author,
    GraphicsContent,
    MediaSource,
    ParseResult,
    TextContent,
)
from ..core.utils import format_video_duration, is_valid_url
from .media import save_pages

try:
    import qrcode
    import qrcode.constants
except ImportError:  # pragma: no cover
    qrcode = None

try:
    from apilmoji import Apilmoji, EmojiCDNSource
except ImportError:  # pragma: no cover
    Apilmoji = None
    EmojiCDNSource = None


# ==================== B站粉视觉色板（复刻 template_2） ====================
ColorRGB = Tuple[int, int, int]

BILI_PINK: ColorRGB = (251, 114, 153)  # #fb7299
BILI_PINK_LIGHT: ColorRGB = (255, 224, 230)  # #ffe0e6
BILI_PINK_SOFT_BG: ColorRGB = (255, 240, 245)  # #fff0f5
BILI_PINK_DARK: ColorRGB = (184, 92, 118)  # #b85c76
BILI_BLUE_PILL_BG: ColorRGB = (230, 247, 255)  # #e6f7ff
BILI_BLUE_PILL_TEXT: ColorRGB = (0, 138, 197)  # #008ac5
TEXT_MAIN: ColorRGB = (24, 25, 28)  # #18191c
TEXT_SUB: ColorRGB = (97, 102, 109)  # #61666d
TEXT_MUTED: ColorRGB = (138, 145, 155)
CARD_BG: ColorRGB = (255, 255, 255)
REPOST_BG: ColorRGB = (247, 248, 250)  # #f7f8fa
FOOTER_TOP: ColorRGB = (243, 246, 248)
FOOTER_BOTTOM: ColorRGB = (235, 237, 240)
HEADER_TOP: ColorRGB = (254, 237, 246)  # #feedf6
HEADER_BOTTOM: ColorRGB = (255, 220, 232)  # #ffdce8
OUTER_BG_TOP: ColorRGB = (255, 222, 233)  # #ffdee9
OUTER_BG_BOTTOM: ColorRGB = (200, 227, 255)  # #c8e3ff
LIVE_START_BG: ColorRGB = (255, 232, 238)
LIVE_START_FG: ColorRGB = (230, 57, 102)
LIVE_END_BG: ColorRGB = (236, 240, 244)
LIVE_END_FG: ColorRGB = (97, 102, 109)


class _FontPack:
    """统一管理渲染字体与行高测量。"""

    def __init__(self, font_path: str) -> None:
        self._font_bytes: Optional[bytes] = None
        path = Path(font_path)
        if path.is_file():
            self._font_bytes = path.read_bytes()
        self.name = self._load(26)
        self.title = self._load(25)
        self.article_title = self._load(30)
        self.body = self._load(22)
        self.sub = self._load(19)
        self.badge = self._load(17)
        self.pill = self._load(16)
        self.more_count = self._load(44)

    def _load(self, size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
        if self._font_bytes:
            return ImageFont.truetype(BytesIO(self._font_bytes), size)
        return ImageFont.load_default()

    @staticmethod
    def line_height(font: ImageFont.FreeTypeFont | ImageFont.ImageFont, scale: float = 1.48) -> int:
        try:
            ascent, descent = font.getmetrics()
            return max(int((ascent + descent) * scale), 20)
        except Exception:
            return 28

    @staticmethod
    def text_width(font: ImageFont.FreeTypeFont | ImageFont.ImageFont, text: str) -> int:
        if not text:
            return 0
        try:
            return int(font.getlength(text))
        except Exception:
            bbox = font.getbbox(text)
            return max(0, bbox[2] - bbox[0])


def _wrap_text(
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    max_width: int,
    *,
    max_lines: Optional[int] = None,
) -> List[str]:
    """按像素宽度自动换行（兼容中英文混排），可选截断行数并补省略号。"""
    if not text:
        return []
    lines: List[str] = []
    paragraphs = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    for p_idx, para in enumerate(paragraphs):
        if not para:
            if lines and lines[-1] != "":
                lines.append("")
            continue
        current = ""
        for ch in para:
            candidate = current + ch
            if _FontPack.text_width(font, candidate) <= max_width or not current:
                current = candidate
            else:
                lines.append(current)
                current = ch
                if max_lines and len(lines) >= max_lines:
                    break
        if current and (not max_lines or len(lines) < max_lines):
            lines.append(current)
        if max_lines and len(lines) >= max_lines:
            # 若仍有剩余内容，在末行尾加省略号
            if p_idx < len(paragraphs) - 1 or (
                current and len(lines) == max_lines and current != lines[-1]
            ):
                last = lines[-1]
                while last and _FontPack.text_width(font, last + "…") > max_width:
                    last = last[:-1]
                lines[-1] = (last + "…") if last else "…"
            break

    while lines and lines[-1] == "":
        lines.pop()
    return lines


def _format_pub_time(ts: int) -> str:
    if not ts or ts <= 0:
        return ""
    try:
        return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
    except Exception:
        return ""


def _create_gradient(
    width: int,
    height: int,
    start_color: ColorRGB,
    end_color: ColorRGB,
    *,
    horizontal: bool = False,
) -> Image.Image:
    """快速构造平滑水平/垂直渐变图（1px 宽/高拉伸，极低内存占用）。"""
    width, height = max(1, width), max(1, height)
    length = width if horizontal else height
    strip = Image.new("RGB", (width, 1) if horizontal else (1, height))
    pixels = strip.load()
    denom = max(1, length - 1)
    for i in range(length):
        t = i / denom
        rgb = tuple(
            int(start_color[c] + (end_color[c] - start_color[c]) * t) for c in range(3)
        )
        pixels[(i, 0) if horizontal else (0, i)] = rgb
    return strip.resize((width, height), Image.Resampling.BILINEAR)


def _rounded_mask(size: Tuple[int, int], radius: int) -> Image.Image:
    """2x 超采样抗锯齿圆角遮罩。"""
    w, h = size
    scale = 2
    mask = Image.new("L", (w * scale, h * scale), 0)
    draw = ImageDraw.Draw(mask)
    draw.rounded_rectangle(
        (0, 0, w * scale - 1, h * scale - 1),
        radius=radius * scale,
        fill=255,
    )
    return mask.resize((w, h), Image.Resampling.LANCZOS)


def _circle_mask(size: int) -> Image.Image:
    scale = 2
    mask = Image.new("L", (size * scale, size * scale), 0)
    draw = ImageDraw.Draw(mask)
    draw.ellipse((0, 0, size * scale - 1, size * scale - 1), fill=255)
    return mask.resize((size, size), Image.Resampling.LANCZOS)


def _round_image(img: Image.Image, radius: int) -> Image.Image:
    rgba = img.convert("RGBA")
    mask = _rounded_mask(rgba.size, radius)
    out = Image.new("RGBA", rgba.size, (0, 0, 0, 0))
    out.paste(rgba, (0, 0), mask)
    return out


def _open_local_image(path: Optional[Path]) -> Optional[Image.Image]:
    if path is None or not path.is_file():
        return None
    try:
        with Image.open(path) as img:
            if getattr(img, "is_animated", False):
                img.seek(0)
            oriented = ImageOps.exif_transpose(img)
            return oriented.convert("RGBA")
    except Exception as exc:
        logger.debug(f"打开图片失败 {path}: {exc}")
        return None


def _fit_width(img: Image.Image, target_w: int, max_h: Optional[int] = None) -> Image.Image:
    w, h = img.size
    if w <= 0 or h <= 0:
        return img
    new_h = max(1, int(h * (target_w / w)))
    resized = img.resize((target_w, new_h), Image.Resampling.LANCZOS)
    if max_h and new_h > max_h:
        # 居中/偏上裁剪，保证封面与预览视觉焦点
        top = min(int((new_h - max_h) * 0.25), new_h - max_h)
        return resized.crop((0, top, target_w, top + max_h))
    return resized


def _fit_cover(img: Image.Image, target_w: int, target_h: int) -> Image.Image:
    return ImageOps.fit(img, (target_w, target_h), method=Image.Resampling.LANCZOS)


def _make_pink_qrcode(url: str, size: int = 88) -> Optional[Image.Image]:
    if qrcode is None or not is_valid_url(url):
        return None
    try:
        qr = qrcode.QRCode(
            version=1,
            error_correction=qrcode.constants.ERROR_CORRECT_L,
            box_size=8,
            border=1,
        )
        qr.add_data(url)
        qr.make(fit=True)
        img = qr.make_image(fill_color="#fb7299", back_color="white").convert("RGBA")
        return img.resize((size, size), Image.Resampling.NEAREST)
    except Exception:
        return None


class BiliCardRenderer:
    """
    纯 Python PIL 渲染器：
    - render_preview_card: 复刻 template_2 的 B站粉风格预览卡片（消息 2）
    - render_article_long_image: 专栏 / Opus 全文长图渲染 + 智能分页（消息 3）
    """

    OUTER_PADDING = 22
    CARD_WIDTH = 816
    CANVAS_WIDTH = CARD_WIDTH + OUTER_PADDING * 2  # 860px
    CARD_RADIUS = 26
    BODY_PAD_X = 28
    NEXT_MEDIA_HINT_TEXT = "完整媒体内容将在下一条消息中发送"

    def __init__(self, temp_dir: Path) -> None:
        self.temp_dir = Path(temp_dir)
        self.temp_dir.mkdir(parents=True, exist_ok=True)
        self.fonts = _FontPack(FONT_PATH)
        self._play_icon: Optional[Image.Image] = None
        if Path(MEDIA_BUTTON_PATH).is_file():
            self._play_icon = _open_local_image(Path(MEDIA_BUTTON_PATH))
        self._emoji_source = (
            EmojiCDNSource(base_url="https://cdn.jsdelivr.net/npm/emoji-datasource-apple/img/apple/64/", style="apple")
            if EmojiCDNSource is not None
            else None
        )

    async def _load_source_image(
        self, source: Optional[MediaSource]
    ) -> Optional[Image.Image]:
        if source is None:
            return None
        try:
            path = await source.get_path()
            return await asyncio.to_thread(_open_local_image, path)
        except Exception as exc:
            logger.debug(f"加载渲染图片资源失败: {exc}")
            return None

    async def _draw_lines(
        self,
        canvas: Image.Image,
        xy: Tuple[int, int],
        lines: List[str],
        font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
        fill: ColorRGB,
        line_height: int,
        breaks: Optional[dict[int, int]] = None,
    ) -> int:
        if not lines:
            return 0
        if breaks is not None:
            for idx in range(1, len(lines)):
                y_pos = xy[1] + idx * line_height
                breaks[y_pos] = 1 if not lines[idx - 1].strip() else 2

        if Apilmoji is not None and self._emoji_source is not None:
            try:
                await Apilmoji.text(
                    canvas,
                    xy,
                    lines,
                    font,
                    fill=fill,
                    line_height=line_height,
                    source=self._emoji_source,
                )
                return line_height * len(lines)
            except Exception as exc:
                logger.debug(f"Apilmoji 文本绘制回退 PIL: {exc}")

        draw = ImageDraw.Draw(canvas)
        x, y = xy
        for line in lines:
            if line:
                draw.text((x, y), line, font=font, fill=fill)
            y += line_height
        return line_height * len(lines)

    # ==================== Message 2: B站粉预览卡片 ====================

    @staticmethod
    def _select_preview_sources(result: ParseResult) -> Tuple[List[MediaSource], int]:
        sources = list(result.preview_images[:9])
        if not sources and result.cover is not None:
            sources = [result.cover]
        return sources, max(len(result.preview_images), len(sources))

    async def render_preview_card(
        self,
        result: ParseResult,
        *,
        show_next_media_hint: bool = False,
    ) -> Path:
        """渲染消息 2：B站粉风格预览卡片，返回本地 PNG/WEBP 路径。"""
        # 并发加载作者头像、挂件、封面/预览图、转发原动态图片
        author = result.author or Author(name="UP主")
        avatar_img, pendant_img = await asyncio.gather(
            self._load_source_image(author.avatar),
            self._load_source_image(author.pendant),
        )

        # 加载主预览图（最多 9 张）
        preview_sources, total_preview_count = self._select_preview_sources(result)
        preview_imgs_raw = await asyncio.gather(
            *(self._load_source_image(s) for s in preview_sources)
        )
        preview_imgs = [img for img in preview_imgs_raw if img is not None]

        # 转发原动态资源
        repost_avatar: Optional[Image.Image] = None
        repost_imgs: List[Image.Image] = []
        repost_total_imgs = 0
        if result.repost is not None:
            rp = result.repost
            rp_sources, repost_total_imgs = self._select_preview_sources(rp)
            rp_loaded = await asyncio.gather(
                self._load_source_image(rp.author.avatar if rp.author else None),
                *(self._load_source_image(s) for s in rp_sources),
            )
            repost_avatar = rp_loaded[0]
            repost_imgs = [img for img in rp_loaded[1:] if img is not None]

        qr_img = _make_pink_qrcode(result.url, size=86) if result.url else None

        card = await self._compose_preview_card(
            result=result,
            author=author,
            avatar_img=avatar_img,
            pendant_img=pendant_img,
            preview_imgs=preview_imgs,
            total_preview_count=total_preview_count,
            repost_avatar=repost_avatar,
            repost_imgs=repost_imgs,
            repost_total_imgs=repost_total_imgs,
            qr_img=qr_img,
            show_next_media_hint=bool(show_next_media_hint),
        )

        # 外框粉蓝渐变背景（复刻 template_2 body background）
        outer_w = self.CARD_WIDTH + self.OUTER_PADDING * 2
        outer_h = card.height + self.OUTER_PADDING * 2
        outer = _create_gradient(outer_w, outer_h, OUTER_BG_TOP, OUTER_BG_BOTTOM).convert("RGBA")

        # 轻微柔和阴影
        shadow = Image.new("RGBA", (self.CARD_WIDTH + 16, card.height + 16), (0, 0, 0, 0))
        s_draw = ImageDraw.Draw(shadow)
        s_draw.rounded_rectangle(
            (4, 6, self.CARD_WIDTH + 12, card.height + 12),
            radius=self.CARD_RADIUS + 2,
            fill=(251, 114, 153, 36),
        )
        outer.alpha_composite(shadow, (self.OUTER_PADDING - 8, self.OUTER_PADDING - 4))

        rounded_card = _round_image(card, self.CARD_RADIUS)
        outer.alpha_composite(rounded_card, (self.OUTER_PADDING, self.OUTER_PADDING))

        out_path = self.temp_dir / f"preview_{uuid4().hex}.png"
        await asyncio.to_thread(outer.convert("RGB").save, out_path, format="PNG")
        return out_path

    async def _compose_preview_card(
        self,
        *,
        result: ParseResult,
        author: Author,
        avatar_img: Optional[Image.Image],
        pendant_img: Optional[Image.Image],
        preview_imgs: List[Image.Image],
        total_preview_count: int,
        repost_avatar: Optional[Image.Image],
        repost_imgs: List[Image.Image],
        repost_total_imgs: int,
        qr_img: Optional[Image.Image],
        show_next_media_hint: bool = False,
    ) -> Image.Image:
        content_w = self.CARD_WIDTH - self.BODY_PAD_X * 2
        body_lh = _FontPack.line_height(self.fonts.body, 1.52)
        title_lh = _FontPack.line_height(self.fonts.title, 1.42)
        sub_lh = _FontPack.line_height(self.fonts.sub, 1.48)

        # ---- 1. 预计算各区块布局 ----
        header_h = 132

        # 标题条（视频/专栏/直播/带标题图文）
        title_lines: List[str] = []
        title_box_h = 0
        if result.title:
            title_lines = _wrap_text(
                result.title, self.fonts.title, content_w - 34, max_lines=3
            )
            title_box_h = len(title_lines) * title_lh + 22

        # 正文/摘要：
        # - 视频：不显示动态话题标签，仅取视频简介并放到封面预览图下方（超长截断省略）
        # - 专栏：仅放简洁摘要，不与消息 3 全文长图重复
        # - 其他动态：正文放预览图上方
        text_lines: List[str] = []
        text_h = 0
        video_desc_lines: List[str] = []
        video_desc_h = 0
        if result.kind == "video":
            raw_desc = (result.text or "").strip()
            if raw_desc and raw_desc != "-":
                video_desc_lines = _wrap_text(
                    raw_desc, self.fonts.sub, content_w, max_lines=4
                )
                video_desc_h = len(video_desc_lines) * sub_lh if video_desc_lines else 0
        else:
            display_text = (
                result.summary
                if result.kind == "article" and result.summary
                else result.text
            )
            text_lines = _wrap_text(
                display_text or "",
                self.fonts.body,
                content_w,
                max_lines=6 if result.kind == "article" else 10,
            )
            text_h = len(text_lines) * body_lh if text_lines else 0

        # 封面 / 宫格预览
        visual_block: Optional[Image.Image] = None
        if preview_imgs and result.repost is None:
            if result.kind == "video":
                visual_block = self._build_video_cover_block(
                    preview_imgs[0],
                    content_w,
                    duration_secs=int(result.extra.get("duration") or 0),
                )
            elif result.kind in ("live_start", "live_end"):
                visual_block = self._build_live_cover_block(
                    preview_imgs[0],
                    content_w,
                    is_offline=(result.kind == "live_end"),
                    duration_text=result.live_duration_text,
                )
            elif result.kind == "article":
                visual_block = _round_image(_fit_width(preview_imgs[0], content_w, max_h=460), 14)
            else:
                visual_block = self._build_gallery_block(
                    preview_imgs, content_w, total_preview_count
                )

        # 下一条消息媒体提示条（开启 push_parsed_media 时固定展示）
        next_media_hint_h = 40 if show_next_media_hint else 0

        # 转发嵌套框
        repost_block: Optional[Image.Image] = None
        if result.repost is not None:
            repost_block = await self._build_repost_block(
                result.repost,
                content_w,
                repost_avatar=repost_avatar,
                repost_imgs=repost_imgs,
                repost_total_imgs=repost_total_imgs,
            )

        footer_h = 72

        # 汇总总高度
        body_sections_h = 22
        if title_box_h:
            body_sections_h += title_box_h + 14
        if text_h:
            body_sections_h += text_h + 16
        if visual_block is not None:
            body_sections_h += visual_block.height + 16
        if video_desc_h:
            body_sections_h += video_desc_h + 16
        if repost_block is not None:
            body_sections_h += repost_block.height + 16
        if next_media_hint_h:
            body_sections_h += next_media_hint_h + 12
        body_sections_h = max(body_sections_h + 10, 64)

        total_h = header_h + body_sections_h + footer_h
        card = Image.new("RGBA", (self.CARD_WIDTH, total_h), (*CARD_BG, 255))

        # ---- 2. 绘制顶部粉渐变 Header + 顶边粉色装饰条 ----
        header_bg = _create_gradient(
            self.CARD_WIDTH, header_h, HEADER_TOP, HEADER_BOTTOM
        ).convert("RGBA")
        card.paste(header_bg, (0, 0))
        top_bar = _create_gradient(
            self.CARD_WIDTH, 6, BILI_PINK, (255, 177, 204), horizontal=True
        ).convert("RGBA")
        card.paste(top_bar, (0, 0))

        draw = ImageDraw.Draw(card)
        # 头像 + 白色描边 + 可选挂件
        avatar_x, avatar_y, avatar_size = 28, 30, 74
        self._draw_avatar(
            card,
            avatar_x,
            avatar_y,
            avatar_size,
            avatar_img,
            pendant_img=pendant_img,
            fallback_char=(author.name[:1] if author.name else "B"),
        )

        # 右侧粉色二维码盒
        right_limit = self.CARD_WIDTH - 28
        if qr_img is not None:
            qr_box_size = 98
            qr_x = self.CARD_WIDTH - 26 - qr_box_size
            qr_y = 19
            draw.rounded_rectangle(
                (qr_x, qr_y, qr_x + qr_box_size, qr_y + qr_box_size),
                radius=12,
                fill=(255, 255, 255, 255),
                outline=(251, 114, 153, 45),
                width=1,
            )
            card.alpha_composite(qr_img, (qr_x + 6, qr_y + 6))
            right_limit = qr_x - 16

        # 昵称 + UID 胶囊
        info_x = avatar_x + avatar_size + 22
        name_y = 32
        max_name_w = max(140, right_limit - info_x - 140)
        display_name = author.name or "UP主"
        while (
            len(display_name) > 1
            and _FontPack.text_width(self.fonts.name, display_name) > max_name_w
        ):
            display_name = display_name[:-1]
        if display_name != (author.name or "UP主"):
            display_name = display_name[:-1] + "…"

        await self._draw_lines(
            card,
            (info_x, name_y),
            [display_name],
            self.fonts.name,
            BILI_PINK,
            _FontPack.line_height(self.fonts.name, 1.2),
        )
        name_w = _FontPack.text_width(self.fonts.name, display_name)
        if author.uid:
            uid_text = f"UID {author.uid}"
            uid_w = _FontPack.text_width(self.fonts.pill, uid_text) + 18
            uid_x = info_x + name_w + 10
            if uid_x + uid_w <= right_limit:
                draw.rounded_rectangle(
                    (uid_x, name_y + 5, uid_x + uid_w, name_y + 31),
                    radius=13,
                    fill=(255, 232, 239, 255),
                    outline=(251, 114, 153, 90),
                    width=1,
                )
                draw.text((uid_x + 9, name_y + 9), uid_text, font=self.fonts.pill, fill=BILI_PINK)

        # 类型徽章 + 发布时间 / 直播分区
        badge_y = name_y + 44
        badge_label = result.badge_text or "订阅更新"
        if result.kind == "live_start":
            b_bg, b_fg = LIVE_START_BG, LIVE_START_FG
        elif result.kind == "live_end":
            b_bg, b_fg = LIVE_END_BG, LIVE_END_FG
        else:
            b_bg, b_fg = BILI_PINK_LIGHT, BILI_PINK
        b_w = _FontPack.text_width(self.fonts.badge, badge_label) + 20
        draw.rounded_rectangle(
            (info_x, badge_y, info_x + b_w, badge_y + 30),
            radius=8,
            fill=(*b_bg, 255),
        )
        draw.text((info_x + 10, badge_y + 5), badge_label, font=self.fonts.badge, fill=b_fg)

        meta_parts = []
        pub_str = _format_pub_time(result.timestamp)
        if pub_str:
            meta_parts.append(pub_str)
        if result.area_text:
            meta_parts.append(result.area_text)
        if result.kind == "live_end" and result.live_duration_text:
            meta_parts.append(f"时长 {result.live_duration_text}")
        if meta_parts:
            meta_text = " · ".join(meta_parts)
            meta_x = info_x + b_w + 12
            if meta_x < right_limit - 40:
                draw.text((meta_x, badge_y + 6), meta_text, font=self.fonts.pill, fill=TEXT_SUB)

        # ---- 3. 绘制正文内容区 ----
        cursor_y = header_h + 22
        if title_lines:
            draw.rounded_rectangle(
                (self.BODY_PAD_X, cursor_y, self.CARD_WIDTH - self.BODY_PAD_X, cursor_y + title_box_h),
                radius=10,
                fill=(*BILI_PINK_SOFT_BG, 255),
            )
            draw.rounded_rectangle(
                (self.BODY_PAD_X, cursor_y, self.BODY_PAD_X + 6, cursor_y + title_box_h),
                radius=3,
                fill=(*BILI_PINK, 255),
            )
            await self._draw_lines(
                card,
                (self.BODY_PAD_X + 18, cursor_y + 11),
                title_lines,
                self.fonts.title,
                BILI_PINK_DARK,
                title_lh,
            )
            cursor_y += title_box_h + 14

        if text_lines:
            used_h = await self._draw_lines(
                card,
                (self.BODY_PAD_X, cursor_y),
                text_lines,
                self.fonts.body,
                TEXT_MAIN,
                body_lh,
            )
            cursor_y += used_h + 16

        if visual_block is not None:
            card.alpha_composite(visual_block, (self.BODY_PAD_X, cursor_y))
            cursor_y += visual_block.height + 16

        if video_desc_lines:
            used_h = await self._draw_lines(
                card,
                (self.BODY_PAD_X, cursor_y),
                video_desc_lines,
                self.fonts.sub,
                TEXT_SUB,
                sub_lh,
            )
            cursor_y += used_h + 16

        if repost_block is not None:
            card.alpha_composite(repost_block, (self.BODY_PAD_X, cursor_y))
            cursor_y += repost_block.height + 16

        if next_media_hint_h:
            draw.rounded_rectangle(
                (self.BODY_PAD_X, cursor_y, self.CARD_WIDTH - self.BODY_PAD_X, cursor_y + next_media_hint_h),
                radius=10,
                fill=(*BILI_BLUE_PILL_BG, 255),
            )
            draw.text(
                (self.BODY_PAD_X + 16, cursor_y + 10),
                self.NEXT_MEDIA_HINT_TEXT,
                font=self.fonts.badge,
                fill=BILI_BLUE_PILL_TEXT,
            )
            cursor_y += next_media_hint_h + 12

        # ---- 4. 绘制底部渐变页脚 + 天蓝色胶囊 ----
        footer_y = total_h - footer_h
        footer_bg = _create_gradient(
            self.CARD_WIDTH, footer_h, FOOTER_TOP, FOOTER_BOTTOM
        ).convert("RGBA")
        card.paste(footer_bg, (0, footer_y))
        draw.line((0, footer_y, self.CARD_WIDTH, footer_y), fill=(234, 235, 236, 255), width=1)

        pill_text = "AstrBot · Bili Sub Parser"
        pill_w = _FontPack.text_width(self.fonts.badge, pill_text) + 34
        pill_h = 36
        pill_x = self.CARD_WIDTH - self.BODY_PAD_X - pill_w
        pill_y = footer_y + (footer_h - pill_h) // 2
        draw.rounded_rectangle(
            (pill_x, pill_y, pill_x + pill_w, pill_y + pill_h),
            radius=18,
            fill=(*BILI_BLUE_PILL_BG, 255),
            outline=(0, 138, 197, 35),
            width=1,
        )
        draw.text(
            (pill_x + 17, pill_y + 8),
            pill_text,
            font=self.fonts.badge,
            fill=BILI_BLUE_PILL_TEXT,
        )

        return card

    def _draw_avatar(
        self,
        canvas: Image.Image,
        x: int,
        y: int,
        size: int,
        avatar_img: Optional[Image.Image],
        *,
        pendant_img: Optional[Image.Image] = None,
        fallback_char: str = "B",
    ) -> None:
        draw = ImageDraw.Draw(canvas)
        # 白色外圈
        draw.ellipse(
            (x - 3, y - 3, x + size + 3, y + size + 3),
            fill=(255, 255, 255, 255),
        )
        if avatar_img is not None:
            fitted = _fit_cover(avatar_img, size, size).convert("RGBA")
            mask = _circle_mask(size)
            canvas.paste(fitted, (x, y), mask)
        else:
            draw.ellipse((x, y, x + size, y + size), fill=(*BILI_PINK_LIGHT, 255))
            ch_w = _FontPack.text_width(self.fonts.name, fallback_char)
            draw.text(
                (x + (size - ch_w) // 2, y + size // 4),
                fallback_char,
                font=self.fonts.name,
                fill=BILI_PINK,
            )

        if pendant_img is not None:
            p_size = int(size * 1.42)
            offset = (p_size - size) // 2
            p_resized = pendant_img.resize((p_size, p_size), Image.Resampling.LANCZOS)
            canvas.alpha_composite(p_resized, (x - offset, y - offset))

    def _build_video_cover_block(
        self, cover: Image.Image, width: int, *, duration_secs: int = 0
    ) -> Image.Image:
        fitted = _fit_width(cover, width, max_h=520).convert("RGBA")
        # 叠加居中播放图标
        if self._play_icon is not None:
            icon_size = max(72, min(112, fitted.height // 3))
            icon = self._play_icon.resize((icon_size, icon_size), Image.Resampling.LANCZOS)
            ix = (fitted.width - icon_size) // 2
            iy = (fitted.height - icon_size) // 2
            fitted.alpha_composite(icon, (ix, iy))
        if duration_secs > 0:
            dur_str = format_video_duration(duration_secs)
            dw = _FontPack.text_width(self.fonts.pill, dur_str) + 18
            dh = 28
            overlay = Image.new("RGBA", fitted.size, (0, 0, 0, 0))
            od = ImageDraw.Draw(overlay)
            bx = fitted.width - dw - 14
            by = fitted.height - dh - 14
            od.rounded_rectangle((bx, by, bx + dw, by + dh), radius=8, fill=(0, 0, 0, 170))
            od.text((bx + 9, by + 4), dur_str, font=self.fonts.pill, fill=(255, 255, 255, 255))
            fitted.alpha_composite(overlay)
        return _round_image(fitted, 16)

    def _build_live_cover_block(
        self,
        cover: Image.Image,
        width: int,
        *,
        is_offline: bool,
        duration_text: str = "",
    ) -> Image.Image:
        fitted = _fit_width(cover, width, max_h=480).convert("RGBA")
        overlay = Image.new("RGBA", fitted.size, (0, 0, 0, 0))
        od = ImageDraw.Draw(overlay)
        if is_offline:
            # 下播轻微压暗并叠加状态胶囊
            od.rectangle((0, 0, fitted.width, fitted.height), fill=(0, 0, 0, 80))
            tag = f"已下播 · 时长 {duration_text}" if duration_text else "直播已结束"
            fill_bg = (30, 34, 40, 210)
        else:
            tag = "LIVE · 直播中"
            fill_bg = (251, 114, 153, 225)
        tw = _FontPack.text_width(self.fonts.badge, tag) + 24
        th = 32
        od.rounded_rectangle((16, 16, 16 + tw, 16 + th), radius=10, fill=fill_bg)
        od.text((28, 22), tag, font=self.fonts.badge, fill=(255, 255, 255, 255))
        fitted.alpha_composite(overlay)
        return _round_image(fitted, 16)

    def _build_gallery_block(
        self, imgs: List[Image.Image], width: int, total_count: int
    ) -> Image.Image:
        count = len(imgs)
        if count == 1:
            return _round_image(_fit_width(imgs[0], width, max_h=680), 14)

        gap = 10
        cols = 2 if count in (2, 4) else 3
        cell_w = (width - gap * (cols - 1)) // cols
        cell_h = int(cell_w * 0.85) if cols == 2 else cell_w
        rows = (count + cols - 1) // cols
        total_h = rows * cell_h + gap * (rows - 1)

        grid = Image.new("RGBA", (width, total_h), (255, 255, 255, 0))
        for idx, img in enumerate(imgs[:9]):
            r = idx // cols
            c = idx % cols
            x = c * (cell_w + gap)
            y = r * (cell_h + gap)
            tile = _round_image(_fit_cover(img, cell_w, cell_h), 12)
            if idx == 8 and total_count > 9:
                extra = f"+{total_count - 9}"
                ov = Image.new("RGBA", (cell_w, cell_h), (0, 0, 0, 125))
                od = ImageDraw.Draw(ov)
                ew = _FontPack.text_width(self.fonts.more_count, extra)
                od.text(
                    ((cell_w - ew) // 2, (cell_h - 48) // 2),
                    extra,
                    font=self.fonts.more_count,
                    fill=(255, 255, 255, 255),
                )
                tile.alpha_composite(_round_image(ov, 12))
            grid.alpha_composite(tile, (x, y))
        return grid

    async def _build_repost_block(
        self,
        repost: ParseResult,
        width: int,
        *,
        repost_avatar: Optional[Image.Image],
        repost_imgs: List[Image.Image],
        repost_total_imgs: int,
    ) -> Image.Image:
        pad_x, pad_y = 20, 18
        inner_w = width - pad_x * 2 - 6
        sub_lh = _FontPack.line_height(self.fonts.sub, 1.48)
        title_lh = _FontPack.line_height(self.fonts.body, 1.42)

        rp_title_lines = (
            _wrap_text(repost.title, self.fonts.body, inner_w, max_lines=2)
            if repost.title
            else []
        )
        rp_text = (
            repost.summary if repost.kind == "article" and repost.summary else repost.text
        )
        rp_text = (rp_text or "").strip()
        if repost.kind == "video" and rp_text == "-":
            rp_text = ""
        rp_text_lines = _wrap_text(
            rp_text,
            self.fonts.sub,
            inner_w,
            max_lines=3 if repost.kind == "video" else 6,
        )

        rp_visual: Optional[Image.Image] = None
        if repost_imgs:
            if repost.kind == "video":
                rp_visual = self._build_video_cover_block(
                    repost_imgs[0],
                    inner_w,
                    duration_secs=int(repost.extra.get("duration") or 0),
                )
            else:
                rp_visual = self._build_gallery_block(
                    repost_imgs, inner_w, repost_total_imgs
                )

        h = pad_y + 36 + 10
        if rp_title_lines:
            h += len(rp_title_lines) * title_lh + 8
        if rp_text_lines:
            h += len(rp_text_lines) * sub_lh + 10
        if rp_visual is not None:
            h += rp_visual.height + 10
        h += pad_y - 4

        box = Image.new("RGBA", (width, h), (0, 0, 0, 0))
        draw = ImageDraw.Draw(box)
        draw.rounded_rectangle((0, 0, width, h), radius=14, fill=(*REPOST_BG, 255))
        draw.rounded_rectangle((0, 0, 6, h), radius=3, fill=(251, 114, 153, 145))

        cx = pad_x + 6
        cy = pad_y
        # 原作者小头像 + @名称 + 类型标签
        rp_name = repost.author.name if repost.author else "原动态作者"
        if repost_avatar is not None:
            fitted_av = _fit_cover(repost_avatar, 32, 32).convert("RGBA")
            box.paste(fitted_av, (cx, cy), _circle_mask(32))
            name_x = cx + 42
        else:
            name_x = cx

        await self._draw_lines(
            box,
            (name_x, cy + 4),
            [f"@{rp_name}"],
            self.fonts.sub,
            BILI_PINK_DARK,
            sub_lh,
        )
        if repost.badge_text:
            nw = _FontPack.text_width(self.fonts.sub, f"@{rp_name}")
            bx = name_x + nw + 10
            bw = _FontPack.text_width(self.fonts.pill, repost.badge_text) + 16
            if bx + bw < width - pad_x:
                draw.rounded_rectangle(
                    (bx, cy + 4, bx + bw, cy + 28),
                    radius=6,
                    fill=(*BILI_PINK_LIGHT, 255),
                )
                draw.text(
                    (bx + 8, cy + 7),
                    repost.badge_text,
                    font=self.fonts.pill,
                    fill=BILI_PINK,
                )

        cy += 42
        if rp_title_lines:
            used = await self._draw_lines(
                box, (cx, cy), rp_title_lines, self.fonts.body, TEXT_MAIN, title_lh
            )
            cy += used + 8

        if repost.kind == "video":
            if rp_visual is not None:
                box.alpha_composite(rp_visual, (cx, cy))
                cy += rp_visual.height + 10
            if rp_text_lines:
                await self._draw_lines(
                    box, (cx, cy), rp_text_lines, self.fonts.sub, TEXT_SUB, sub_lh
                )
        else:
            if rp_text_lines:
                used = await self._draw_lines(
                    box, (cx, cy), rp_text_lines, self.fonts.sub, TEXT_SUB, sub_lh
                )
                cy += used + 10

            if rp_visual is not None:
                box.alpha_composite(rp_visual, (cx, cy))

        return box

    # ==================== Message 3: 专栏 / Opus 全文长图 + 智能分页 ====================

    async def render_article_long_image(
        self,
        result: ParseResult,
        *,
        split_long_images: bool = True,
    ) -> List[Path]:
        """将专栏 / Opus 全文段落与插图按阅读顺序渲染为长图，超过 16000px 自动分页。"""
        blocks = list(result.article_blocks)
        if not blocks:
            return []

        author = result.author or Author(name="UP主")
        avatar_img = await self._load_source_image(author.avatar)

        # 并发加载所有插图
        img_blocks = [b for b in blocks if isinstance(b, GraphicsContent)]
        loaded_imgs = await asyncio.gather(
            *(self._load_source_image(b.source) for b in img_blocks)
        )
        img_map = {id(b): img for b, img in zip(img_blocks, loaded_imgs)}

        width = self.CANVAS_WIDTH
        pad_x = 40
        inner_w = width - pad_x * 2
        title_lh = _FontPack.line_height(self.fonts.article_title, 1.4)
        body_lh = _FontPack.line_height(self.fonts.body, 1.62)

        title_lines = (
            _wrap_text(result.title, self.fonts.article_title, inner_w)
            if result.title
            else []
        )

        # 预排每个段落与图片，计算总高度
        prepared_blocks: List[Tuple[str, Any]] = []
        total_h = 6 + 34  # 顶粉条 + 顶部留白
        total_h += 56 + 18  # 作者小栏
        if title_lines:
            total_h += len(title_lines) * title_lh + 22

        for block in blocks:
            if isinstance(block, TextContent):
                lines = _wrap_text(block.text, self.fonts.body, inner_w)
                if lines:
                    prepared_blocks.append(("text", lines))
                    total_h += len(lines) * body_lh + 18
            elif isinstance(block, GraphicsContent):
                if block.text:
                    lines = _wrap_text(block.text, self.fonts.body, inner_w)
                    if lines:
                        prepared_blocks.append(("text", lines))
                        total_h += len(lines) * body_lh + 18
                pil_img = img_map.get(id(block))
                if pil_img is not None:
                    fitted = _fit_width(pil_img, inner_w)
                    rounded = _round_image(fitted, 12)
                    prepared_blocks.append(("image", rounded))
                    total_h += rounded.height + 18

        total_h += 64  # 页脚

        canvas = Image.new("RGBA", (width, total_h), (*CARD_BG, 255))
        breaks: dict[int, int] = {}

        # 顶部粉色渐变条 + 淡粉头部背景
        top_bar = _create_gradient(
            width, 6, BILI_PINK, (255, 177, 204), horizontal=True
        ).convert("RGBA")
        canvas.paste(top_bar, (0, 0))

        draw = ImageDraw.Draw(canvas)
        y = 34
        # 作者信息栏
        self._draw_avatar(
            canvas,
            pad_x,
            y,
            48,
            avatar_img,
            fallback_char=(author.name[:1] if author.name else "B"),
        )
        draw.text(
            (pad_x + 62, y + 4),
            author.name or "UP主",
            font=self.fonts.body,
            fill=BILI_PINK,
        )
        meta = _format_pub_time(result.timestamp)
        sub_meta = f"专栏正文 · {meta}" if meta else "专栏正文"
        draw.text((pad_x + 62, y + 31), sub_meta, font=self.fonts.pill, fill=TEXT_MUTED)
        y += 66
        draw.line((pad_x, y, width - pad_x, y), fill=(242, 230, 235, 255), width=2)
        y += 18

        if title_lines:
            used = await self._draw_lines(
                canvas,
                (pad_x, y),
                title_lines,
                self.fonts.article_title,
                TEXT_MAIN,
                title_lh,
                breaks=breaks,
            )
            y += used + 22
            breaks[y - 10] = 0

        for kind, payload in prepared_blocks:
            if kind == "text":
                used = await self._draw_lines(
                    canvas,
                    (pad_x, y),
                    payload,
                    self.fonts.body,
                    TEXT_MAIN,
                    body_lh,
                    breaks=breaks,
                )
                y += used + 18
                breaks[y - 9] = 0
            elif kind == "image":
                breaks[max(1, y - 6)] = 0
                canvas.alpha_composite(payload, (pad_x, y))
                y += payload.height + 18
                breaks[y - 6] = 0

        # 页脚
        footer_text = "AstrBot · Bili Sub Parser 专栏长图"
        fw = _FontPack.text_width(self.fonts.pill, footer_text)
        draw.text(
            (width - pad_x - fw, total_h - 40),
            footer_text,
            font=self.fonts.pill,
            fill=TEXT_MUTED,
        )

        rgb_canvas = canvas.convert("RGB")
        return await asyncio.to_thread(
            save_pages,
            rgb_canvas,
            self.temp_dir,
            split_long_images,
            breaks=breaks,
            prefix="article",
        )
