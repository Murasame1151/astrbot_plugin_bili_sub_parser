from __future__ import annotations

from collections.abc import Generator
from dataclasses import dataclass
from typing import Any

from msgspec import Struct, field


# ==================== Video Schemas ====================


class Upper(Struct):
    mid: int = 0
    name: str = ""
    face: str = ""


class Page(Struct):
    part: str = ""
    ctime: int = 0
    duration: int = 0
    first_frame: str | None = None


@dataclass(frozen=True, slots=True)
class PageInfo:
    index: int
    title: str
    duration: int
    timestamp: int
    cover: str | None = None


class VideoInfo(Struct):
    bvid: str
    title: str
    desc: str | None = ""
    duration: int = 0
    owner: Upper | None = field(default_factory=Upper)
    pubdate: int = 0
    ctime: int = 0
    pic: str | None = None
    pages: list[Page] | None = None

    def extract_info_with_page(self, page_num: int = 1) -> PageInfo:
        page_idx = max(0, page_num - 1)
        title = self.title
        duration = self.duration
        cover = self.pic
        timestamp = self.pubdate or self.ctime
        if self.pages and len(self.pages) > 1:
            page_idx = page_idx % len(self.pages)
            page = self.pages[page_idx]
            title += f" | 分集 - {page.part}"
            duration = page.duration or duration
            cover = page.first_frame or cover
            timestamp = page.ctime or timestamp

        return PageInfo(
            index=page_idx,
            title=title,
            duration=duration,
            timestamp=timestamp,
            cover=cover,
        )


# ==================== Dynamic Schemas ====================


class AuthorInfo(Struct):
    name: str | None = ""
    face: str | None = ""
    mid: int | None = 0
    pub_ts: str | int | float | None = 0
    pendant: dict[str, Any] | None = None

    @property
    def pendant_url(self) -> str:
        if isinstance(self.pendant, dict):
            return str(self.pendant.get("image") or "").strip()
        return ""


class VideoArchive(Struct):
    bvid: str | None = ""
    title: str | None = ""
    desc: str | None = ""
    cover: str | None = ""


class OpusImage(Struct):
    url: str
    live_url: str | None = None


class OpusSummary(Struct):
    text: str | None = ""


class OpusContent(Struct):
    jump_url: str | None = ""
    pics: list[OpusImage] | None = field(default_factory=list)
    summary: OpusSummary | None = None
    title: str | None = None
    fold_action: list[str] | None = None


class DrawItem(Struct):
    src: str | None = ""
    live_url: str | None = None


class DrawContent(Struct):
    items: list[DrawItem] | None = field(default_factory=list)


class ArticleMajor(Struct):
    id: int | str | None = 0
    title: str | None = ""
    desc: str | None = ""
    covers: list[str] | None = field(default_factory=list)
    jump_url: str | None = ""


class LiveRcmdMajor(Struct):
    content: str | None = ""


class DynamicMajor(Struct):
    type: str | None = ""
    archive: VideoArchive | None = None
    opus: OpusContent | None = None
    draw: DrawContent | None = None
    article: ArticleMajor | None = None
    live_rcmd: LiveRcmdMajor | None = None

    @property
    def title(self) -> str | None:
        if self.type == "MAJOR_TYPE_ARCHIVE" and self.archive:
            return self.archive.title
        if self.type == "MAJOR_TYPE_OPUS" and self.opus:
            return self.opus.title
        if self.type == "MAJOR_TYPE_ARTICLE" and self.article:
            return self.article.title
        return None

    @property
    def text(self) -> str | None:
        if self.type == "MAJOR_TYPE_ARCHIVE" and self.archive:
            return self.archive.desc
        if self.type == "MAJOR_TYPE_OPUS" and self.opus and self.opus.summary:
            return self.opus.summary.text
        if self.type == "MAJOR_TYPE_ARTICLE" and self.article:
            return self.article.desc
        return None

    @property
    def images(self) -> list[OpusImage]:
        if self.type == "MAJOR_TYPE_OPUS" and self.opus:
            return list(self.opus.pics or [])
        if self.type == "MAJOR_TYPE_DRAW" and self.draw:
            return [
                OpusImage(
                    url=item.src,
                    live_url=item.live_url,
                )
                for item in (self.draw.items or [])
                if item.src
            ]
        if self.type == "MAJOR_TYPE_ARTICLE" and self.article:
            return [OpusImage(url=c) for c in (self.article.covers or []) if c]
        if self.type == "MAJOR_TYPE_ARCHIVE" and self.archive and self.archive.cover:
            return [OpusImage(url=self.archive.cover)]
        return []


class DynamicBody(Struct):
    desc: OpusSummary | None = None
    major: DynamicMajor | None = None
    topic: dict[str, Any] | None = None


class DynamicModule(Struct):
    module_author: AuthorInfo
    module_dynamic: DynamicBody | None = None

    @property
    def pub_ts(self) -> int:
        try:
            return int(float(self.module_author.pub_ts))
        except (ValueError, TypeError):
            return 0

    @property
    def major(self) -> DynamicMajor | None:
        return self.module_dynamic.major if self.module_dynamic else None


class DynamicInfo(Struct):
    id_str: str
    type: str
    modules: DynamicModule
    basic: dict[str, Any] | None = None
    orig: dict[str, Any] | None = None

    @property
    def name(self) -> str:
        return self.modules.module_author.name or ""

    @property
    def avatar(self) -> str:
        return self.modules.module_author.face or ""

    @property
    def pendant(self) -> str:
        return self.modules.module_author.pendant_url

    @property
    def mid(self) -> int:
        return int(self.modules.module_author.mid or 0)

    @property
    def timestamp(self) -> int:
        return self.modules.pub_ts

    @property
    def title(self) -> str | None:
        major = self.modules.major
        return major.title if major else None

    @property
    def text(self) -> str | None:
        body = self.modules.module_dynamic
        topic_prefix = ""
        if body and isinstance(body.topic, dict) and body.topic.get("name"):
            topic_prefix = f"#{body.topic['name']}#\n"
        if body and body.desc and body.desc.text:
            return f"{topic_prefix}{body.desc.text}".strip()
        major = self.modules.major
        if major and major.text:
            return f"{topic_prefix}{major.text}".strip()
        return topic_prefix.strip() or None

    @property
    def images(self) -> list[OpusImage]:
        major = self.modules.major
        return major.images if major else []


# ==================== Opus / Article Schemas ====================


class TextNode(Struct):
    text: str


class ImageNode(Struct):
    url: str
    live_url: str | None = None


class OpusAuthor(Struct):
    name: str | None = ""
    face: str | None = ""
    mid: int | None = 0
    pub_ts: str | int | float | None = 0


class OpusPicGroup(Struct):
    pics: list[OpusImage] | None = field(default_factory=list)


class OpusText(Struct):
    nodes: list[dict[str, Any]] | None = field(default_factory=list)


class OpusParagraph(Struct):
    text: OpusText | None = None
    pic: OpusPicGroup | None = None


class OpusModuleContent(Struct):
    paragraphs: list[OpusParagraph] | None = field(default_factory=list)


class OpusTopDisplay(Struct):
    album: OpusPicGroup | None = None


class OpusTop(Struct):
    display: OpusTopDisplay | None = None


class OpusModule(Struct):
    module_type: str | None = ""
    module_author: OpusAuthor | None = None
    module_title: OpusSummary | None = None
    module_content: OpusModuleContent | None = None
    module_top: OpusTop | None = None


class OpusBasic(Struct):
    title: str | None = ""


class OpusDetailInfo(Struct):
    id_str: str | None = ""
    type: int | None = 0
    modules: list[OpusModule] | None = field(default_factory=list)
    basic: OpusBasic | None = None


class OpusItem(Struct):
    item: OpusDetailInfo

    @property
    def author(self) -> OpusAuthor | None:
        for module in self.item.modules or []:
            if module.module_author is not None:
                return module.module_author
        return None

    @property
    def title(self) -> str | None:
        title = self.item.basic.title if self.item.basic else None
        author = self.author
        if title and author and title == f"{author.name or ''}的动态 - 哔哩哔哩":
            title = None
        if title:
            return title
        for module in self.item.modules or []:
            if (
                module.module_type == "MODULE_TYPE_TITLE"
                and module.module_title
                and module.module_title.text
            ):
                return module.module_title.text
        return None

    @property
    def timestamp(self) -> int:
        author = self.author
        if author is None:
            return 0
        try:
            return int(float(author.pub_ts or 0))
        except (ValueError, TypeError):
            return 0

    def gen_text_img(self) -> Generator[TextNode | ImageNode, None, None]:
        """按阅读顺序产出专栏/图文段落文本和插图。"""
        has_image = False
        modules = self.item.modules or []
        for module in modules:
            if module.module_type == "MODULE_TYPE_CONTENT" and module.module_content:
                for paragraph in module.module_content.paragraphs or []:
                    if paragraph.text and paragraph.text.nodes:
                        text_content = self._extract_text_from_nodes(
                            paragraph.text.nodes
                        ).strip()
                        if text_content:
                            yield TextNode(text=text_content)
                    if paragraph.pic and paragraph.pic.pics:
                        for pic in paragraph.pic.pics:
                            has_image = True
                            yield ImageNode(
                                url=pic.url,
                                live_url=pic.live_url,
                            )

        if not has_image:
            for module in modules:
                album = (
                    module.module_top.display.album
                    if module.module_type == "MODULE_TYPE_TOP"
                    and module.module_top
                    and module.module_top.display
                    else None
                )
                if album and album.pics:
                    for pic in album.pics:
                        yield ImageNode(
                            url=pic.url,
                            live_url=pic.live_url,
                        )

    @staticmethod
    def _extract_text_from_nodes(nodes: list[dict[str, Any]]) -> str:
        parts: list[str] = []
        for node in nodes:
            node_type = node.get("type")
            if node_type == "TEXT_NODE_TYPE_WORD" and isinstance(node.get("word"), dict):
                parts.append(str(node["word"].get("words") or ""))
            elif node_type == "TEXT_NODE_TYPE_RICH" and isinstance(
                node.get("rich"), dict
            ):
                rich = node["rich"]
                parts.append(str(rich.get("text") or rich.get("orig_text") or ""))
        return "".join(parts)


# ==================== Live Room Schemas ====================


class RoomInfo(Struct):
    title: str | None = ""
    cover: str | None = ""
    keyframe: str | None = ""
    tags: str | None = ""
    area_name: str | None = ""
    parent_area_name: str | None = ""


class AnchorBaseInfo(Struct):
    uname: str | None = ""
    face: str | None = ""


class AnchorInfo(Struct):
    base_info: AnchorBaseInfo | None = field(default_factory=AnchorBaseInfo)


class RoomData(Struct):
    room_info: RoomInfo | None = field(default_factory=RoomInfo)
    anchor_info: AnchorInfo | None = field(default_factory=AnchorInfo)

    @property
    def title(self) -> str:
        return (self.room_info.title if self.room_info else "") or ""

    @property
    def cover(self) -> str:
        return (self.room_info.cover if self.room_info else "") or ""

    @property
    def keyframe(self) -> str:
        return (self.room_info.keyframe if self.room_info else "") or ""

    @property
    def area_text(self) -> str:
        if not self.room_info:
            return ""
        parts = [
            p
            for p in (self.room_info.parent_area_name, self.room_info.area_name)
            if p
        ]
        return " · ".join(parts)

    @property
    def tags(self) -> str:
        return (self.room_info.tags if self.room_info else "") or ""

    @property
    def _base_info(self) -> AnchorBaseInfo | None:
        return self.anchor_info.base_info if self.anchor_info else None

    @property
    def name(self) -> str:
        return (self._base_info.uname if self._base_info else "") or ""

    @property
    def avatar(self) -> str:
        return (self._base_info.face if self._base_info else "") or ""
