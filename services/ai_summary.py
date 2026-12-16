from __future__ import annotations

import traceback
from collections import OrderedDict
from typing import Any, List, Optional

from astrbot.api import logger
from astrbot.api.event import MessageEventResult
from astrbot.api.message_components import Plain
from astrbot.core.agent.message import (
    AssistantMessageSegment,
    ImageURLPart,
    TextPart,
    UserMessageSegment,
)

from ..core.models import ParseResult

_KIND_LABELS = {
    "video": "投稿视频",
    "article": "专栏文章",
    "draw": "图文动态",
    "forward": "转发动态",
    "live_start": "直播开播",
    "live_end": "直播下播",
}


class AiSummaryService:
    """基于 AstrBot LLM 的动态 AI 摘要生成、缓存、历史写入与推送服务。"""

    def __init__(
        self,
        context: Any,
        *,
        enabled: bool = False,
        provider_id: str = "",
        prompt_template: str = "",
        cache_limit: int = 32,
    ) -> None:
        self.context = context
        self.enabled = bool(enabled)
        self.provider_id = str(provider_id or "").strip()
        self.prompt_template = str(prompt_template or "").strip()
        self.cache_limit = max(1, int(cache_limit or 32))
        self._cache: OrderedDict[str, str] = OrderedDict()

    @staticmethod
    def _collect_llm_image_urls(result: ParseResult) -> List[str]:
        return [
            url.strip().replace("http://", "https://")
            for url in (result.llm_image_urls or [])
            if isinstance(url, str) and url.strip() and not url.startswith("data:")
        ][:8]

    def _build_analysis_lines(
        self, result: ParseResult, *, nested: bool = False
    ) -> List[str]:
        author_name = result.author.name if result.author else "未知"
        kind_label = _KIND_LABELS.get(result.kind, result.kind)
        body = (result.text or result.summary or "").strip()
        lines = [
            f"作者: {author_name}",
            f"类型: {kind_label}",
        ]
        if result.title:
            lines.append(f"标题: {result.title}")
        if body:
            lines.append(body[:3000])
        if result.url and not nested:
            lines.append(f"链接: {result.url}")
        if result.repost is not None:
            lines.append("转发原文:")
            lines.extend(self._build_analysis_lines(result.repost, nested=True))
        return [line for line in lines if line]

    @staticmethod
    def _build_user_parts(prompt_text: str, image_urls: List[str]) -> List[Any]:
        parts: List[Any] = [TextPart(text=prompt_text)]
        for idx, img_url in enumerate(image_urls, start=1):
            parts.append(
                ImageURLPart(
                    image_url=ImageURLPart.ImageURL(url=img_url, id=f"dynamic-{idx}")
                )
            )
        return parts
    def _build_prompt(self, result: ParseResult) -> str:
        content = "\n".join(self._build_analysis_lines(result))
        if self.prompt_template:
            return self.prompt_template.replace("{content}", content)
        return (
            "请根据下面这条 Bilibili 动态生成简洁中文总结。\n"
            "要求：\n"
            "1. 先用 1 句话概括动态在说什么。\n"
            "2. 再列 2 到 4 条要点。\n"
            "3. 如果能明显看出作者语气或目的，用 1 句话补充。\n"
            "4. 不要编造未提供的信息，不要使用 Markdown 标题。\n\n"
            f"{content}"
        )

    async def _resolve_provider_id(self, sub_user: str) -> str:
        if self.provider_id:
            return self.provider_id
        resolved = await self.context.get_current_chat_provider_id(umo=sub_user)
        return str(resolved or "").strip()

    async def _get_image_captions(
        self, image_urls: List[str], sub_user: str
    ) -> Optional[List[str]]:
        astrbot_cfg = self.context.get_config(umo=sub_user)
        provider_settings = (
            astrbot_cfg.get("provider_settings", {})
            if isinstance(astrbot_cfg, dict)
            else {}
        )
        caption_provider_id = str(
            provider_settings.get("default_image_caption_provider_id", "") or ""
        ).strip()
        if not caption_provider_id or not image_urls:
            return None

        caption_prompt = provider_settings.get(
            "image_caption_prompt", "Please describe the image using Chinese."
        )
        provider_mgr = self.context.provider_manager
        caption_provider = await provider_mgr.get_provider_by_id(caption_provider_id)
        if not caption_provider:
            logger.warning(f"图片转述模型 {caption_provider_id} 未找到，跳过转述。")
            return None

        captions: List[str] = []
        for img_url in image_urls:
            try:
                resp = await caption_provider.text_chat(
                    prompt=caption_prompt,
                    image_urls=[img_url],
                )
                cap = (getattr(resp, "completion_text", "") or "").strip()
                captions.append(cap)
            except Exception as exc:
                logger.warning(f"图片转述失败 {img_url[:60]}: {exc}")
                captions.append("")
        return captions

    async def generate_summary(
        self, sub_user: str, result: ParseResult, dyn_id: Optional[str] = None
    ) -> str:
        if not self.enabled:
            return ""
        try:
            provider_id = await self._resolve_provider_id(sub_user)
            if not provider_id:
                logger.info(f"会话 {sub_user} 未配置聊天模型，已跳过动态 AI 摘要。")
                return ""

            cache_key = f"{provider_id}:{dyn_id}" if dyn_id else None
            if cache_key and cache_key in self._cache:
                self._cache.move_to_end(cache_key)
                return self._cache[cache_key]

            image_urls = self._collect_llm_image_urls(result)

            prompt_text = self._build_prompt(result)
            captions = await self._get_image_captions(image_urls, sub_user)

            if captions:
                caption_lines = "\n".join(
                    f"[图片 {idx + 1}]: {cap}"
                    for idx, cap in enumerate(captions)
                    if cap
                )
                if caption_lines:
                    prompt_text = (
                        f"{prompt_text}\n\n该动态包含以下图片：\n{caption_lines}"
                    )
                llm_resp = await self.context.llm_generate(
                    chat_provider_id=provider_id,
                    contexts=[UserMessageSegment(content=[TextPart(text=prompt_text)])],
                )
            else:
                user_parts = self._build_user_parts(prompt_text, image_urls)
                llm_resp = await self.context.llm_generate(
                    chat_provider_id=provider_id,
                    contexts=[UserMessageSegment(content=user_parts)],
                )

            summary_text = (getattr(llm_resp, "completion_text", "") or "").strip()
            if cache_key and summary_text:
                self._cache[cache_key] = summary_text
                self._cache.move_to_end(cache_key)
                while len(self._cache) > self.cache_limit:
                    self._cache.popitem(last=False)
            return summary_text
        except Exception as exc:
            logger.error(f"生成动态 AI 摘要失败: {exc}\n{traceback.format_exc()}")
            return ""

    async def _persist_summary(
        self, sub_user: str, result: ParseResult, summary_text: str
    ) -> None:
        conv_mgr = getattr(self.context, "conversation_manager", None)
        if conv_mgr is None:
            return
        try:
            cid = await conv_mgr.get_curr_conversation_id(sub_user)
            if not cid:
                return
            user_parts = self._build_user_parts(
                self._build_prompt(result), self._collect_llm_image_urls(result)
            )
            await conv_mgr.add_message_pair(
                cid=cid,
                user_message=UserMessageSegment(content=user_parts),
                assistant_message=AssistantMessageSegment(content=summary_text),
            )
        except Exception as exc:
            logger.error(f"写入动态摘要到会话历史失败: {exc}")

    async def send_summary_if_enabled(
        self, sub_user: str, result: ParseResult, dyn_id: Optional[str] = None
    ) -> bool:
        if not self.enabled:
            return False
        summary_text = await self.generate_summary(sub_user, result, dyn_id=dyn_id)
        if not summary_text:
            return False
        await self._persist_summary(sub_user, result, summary_text)
        msg = MessageEventResult(
            chain=[Plain(f"AI 总结:\n{summary_text}")]
        ).use_t2i(False)
        await self.context.send_message(sub_user, msg)
        return True
