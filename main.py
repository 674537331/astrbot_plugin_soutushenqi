# -*- coding: utf-8 -*-
from __future__ import annotations

import asyncio
import re
import time
from typing import Any, Callable, Coroutine, Dict, List, Optional, Tuple, TypeVar

import astrbot.api.message_components as Comp
from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import Provider, ProviderRequest
from astrbot.api.star import Context, Star, register

from .models import SearchConfig, SearchOutcome, SelectedImage
from .pipeline import SearchPipeline

PLUGIN_VERSION = "v3.0.8"
T = TypeVar("T")
FALLBACK_CACHE_TTL = 300.0
SEARCH_TIMEOUT_SECONDS = 90
FallbackKey = Tuple[str, str]


def parse_search_command_args(raw_message: str) -> Tuple[str, str, int]:
    """Parse `/搜图` command text supporting multi-word descriptions, `|` separator, and `-n N` / `xN` count."""
    text = (raw_message or "").strip()
    # Strip leading command prefix such as `/搜图` or `搜图`
    text = re.sub(r"^[/!！.]?搜图\s*", "", text, count=1).strip()
    if not text:
        return "", "", 1

    count = 1
    m_flag = re.search(r"(?:^|\s)(?:-n|--num)\s*([1-4])(?:\s|$)", text, re.IGNORECASE)
    if m_flag:
        count = int(m_flag.group(1))
        text = (text[: m_flag.start()] + " " + text[m_flag.end() :]).strip()
    else:
        m_suffix = re.search(r"(?:^|\s)[x×]([1-4])$", text, re.IGNORECASE)
        if m_suffix:
            count = int(m_suffix.group(1))
            text = text[: m_suffix.start()].strip()

    if not text:
        return "", "", count

    if "|" in text:
        kw, desc = text.split("|", 1)
        return kw.strip(), desc.strip(), count

    if "｜" in text:
        kw, desc = text.split("｜", 1)
        return kw.strip(), desc.strip(), count

    parts = text.split(maxsplit=1)
    if len(parts) == 1:
        return parts[0].strip(), "", count
    return parts[0].strip(), parts[1].strip(), count


@register(
    "astrbot_plugin_soutushenqi",
    "RyanVaderAN",
    "轻量多图源 + VLM 视觉优选智能搜图插件 (v3.0)",
    PLUGIN_VERSION,
)
class SouTuShenQiPlugin(Star):
    def __init__(self, context: Context, config: Optional[dict] = None):
        super().__init__(context)
        self.config = config or {}
        self.pipeline = SearchPipeline()
        self._fallback_cache: Dict[FallbackKey, Tuple[float, str, SelectedImage]] = {}
        self._pending_searches: Dict[FallbackKey, object] = {}
        self._stopping = False
        self._active_tasks: set[asyncio.Task] = set()

    async def _run_owned(self, operation: Callable[[], Coroutine[Any, Any, T]]) -> T:
        """Track only plugin work so shutdown never cancels an AstrBot worker directly."""
        if self._stopping:
            raise asyncio.CancelledError
        task = asyncio.create_task(operation())
        self._active_tasks.add(task)
        try:
            result = await task
            if self._stopping:
                raise asyncio.CancelledError
            return result
        finally:
            self._active_tasks.discard(task)

    async def terminate(self):
        self._stopping = True
        tasks = self._active_tasks - {asyncio.current_task()}
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._pending_searches.clear()
        await self.pipeline.close()
        self._fallback_cache.clear()
        logger.info("SouTuShenQi v3 插件资源回收完成。")

    def _get_search_config(self) -> SearchConfig:
        return SearchConfig.from_dict(self.config)

    def _session_key(self, event: AstrMessageEvent) -> Optional[FallbackKey]:
        origin = getattr(event, "unified_msg_origin", None)
        getter = getattr(event, "get_sender_id", None)
        try:
            sender = getter() if callable(getter) else None
        except Exception:
            sender = None
        if not origin or not sender:
            return None
        return str(origin), str(sender)

    def _stash_fallback(self, key: FallbackKey, keyword: str, img: SelectedImage) -> None:
        now = time.monotonic()
        # Evict expired entries lazily
        expired = [k for k, (ts, _, _) in self._fallback_cache.items() if now - ts > FALLBACK_CACHE_TTL]
        for k in expired:
            self._fallback_cache.pop(k, None)
        self._fallback_cache[key] = (now, keyword, img)

    def _get_fallback(self, event: AstrMessageEvent) -> Optional[Tuple[str, SelectedImage]]:
        key = self._session_key(event)
        if key is None:
            return None
        entry = self._fallback_cache.get(key)
        if not entry:
            return None
        ts, keyword, img = entry
        if time.monotonic() - ts > FALLBACK_CACHE_TTL:
            self._fallback_cache.pop(key, None)
            return None
        return keyword, img

    async def _resolve_vlm(self, event: AstrMessageEvent) -> Tuple[str, Optional[Provider]]:
        provider_id = str(self.config.get("vlm_provider_id") or "").strip()
        if provider_id:
            provider = self.context.get_provider_by_id(provider_id)
            if provider:
                return provider_id, provider

        umo = getattr(event, "unified_msg_origin", None)
        if umo:
            try:
                curr_id = await self.context.get_current_chat_provider_id(umo)
            except Exception as exc:
                logger.warning(f"无法获取当前会话的视觉模型: {exc}")
                return "", None
            if curr_id:
                provider = self.context.get_provider_by_id(curr_id)
                if provider:
                    return curr_id, provider

        return "", None

    async def _run_pipeline(
        self,
        *,
        event: AstrMessageEvent,
        keyword: str,
        description: str,
        count: int,
        category: str,
        use_vlm: bool,
        miss_strategy: str,
        is_explanation: bool = False,
    ) -> SearchOutcome:
        if self._stopping:
            raise asyncio.CancelledError
        cfg = self._get_search_config()
        key = None if is_explanation else self._session_key(event)
        token = object()
        if key is not None:
            self._fallback_cache.pop(key, None)
            self._pending_searches[key] = token

        deadline = time.monotonic() + SEARCH_TIMEOUT_SECONDS

        async def _execute_search() -> SearchOutcome:
            provider_id, provider = ("", None)
            if use_vlm:
                provider_id, provider = await self._resolve_vlm(event)
            remaining = max(0.001, deadline - time.monotonic())
            # Reserve a tiny sliver for outer cleanup so partial top-up results return cleanly before hard timeout.
            inner_budget = max(0.001, remaining - 0.05) if remaining > 0.2 else remaining * 0.85
            return await self.pipeline.search(
                keyword=keyword,
                description=description,
                category=category,
                count=count,
                use_vlm=use_vlm,
                miss_strategy=miss_strategy,
                config=cfg,
                vlm_context=self.context,
                vlm_provider_id=provider_id,
                vlm_provider=provider,
                keep_fallback=key is not None,
                total_timeout=inner_budget,
            )

        try:
            outcome = await self._run_owned(
                lambda: asyncio.wait_for(_execute_search(), timeout=SEARCH_TIMEOUT_SECONDS)
            )
            if outcome.discarded_no_match and outcome.fallback_candidate is not None:
                # Only the newest explicit search by this sender can publish a fallback.
                if key is not None and self._pending_searches.get(key) is token:
                    self._stash_fallback(key, outcome.used_keyword or keyword, outcome.fallback_candidate)
                else:
                    outcome.fallback_candidate = None
            return outcome
        except asyncio.TimeoutError:
            return SearchOutcome(error="检索超时，请稍后重试。", used_keyword=keyword)
        finally:
            if key is not None and self._pending_searches.get(key) is token:
                self._pending_searches.pop(key)

    @filter.command("搜图")
    async def cmd_search_image(self, event: AstrMessageEvent):
        """主动搜图指令：/搜图 关键词 [描述] 或 /搜图 关键词 | 描述 [-n 1~4]"""
        if self._stopping:
            return
        try:
            raw_msg = getattr(event, "message_str", "") or ""
            keyword, description, count = parse_search_command_args(raw_msg)
            if not keyword:
                yield event.plain_result(
                    "用法：/搜图 <关键词> [视觉描述]\n"
                    "进阶：/搜图 关键词 | 详细描述  或  /搜图 -n 3 初音未来壁纸"
                )
                return

            cfg = self._get_search_config()
            use_vlm = bool(self.config.get("enable_cmd_vlm_selection", True))
            mode_tip = "AI 视觉优选" if use_vlm else "极速直出"
            yield event.plain_result(f"🔍 正在检索【{keyword}】（{mode_tip}，目标 {count} 张）...")

            outcome = await self._run_pipeline(
                event=event,
                keyword=keyword,
                description=description,
                count=count,
                category="general",
                use_vlm=use_vlm,
                miss_strategy=cfg.search_miss_strategy,
            )

            if outcome.images:
                chain = [Comp.Image.fromBytes(img.data) for img in outcome.images]
                yield event.chain_result(chain)
                if not self._stopping and outcome.is_fallback and use_vlm:
                    yield event.plain_result(
                        "（注：本次未找到完全贴合细节的图片，已兜底下发最接近的候选图。可换更具体的关键词重试~）"
                    )
            elif outcome.discarded_no_match:
                extra = (
                    "如需查看搜索引擎默认备选图，请发送 `/搜图备选`。"
                    if outcome.fallback_candidate is not None
                    else ""
                )
                reason = f"（原因：{outcome.reason}）" if outcome.reason else ""
                yield event.plain_result(f"未找到足够匹配【{keyword}】的图片，已放弃发送以免配错图。{reason}{extra}")
            else:
                yield event.plain_result(f"搜图失败：{outcome.error}")
        except Exception as exc:
            logger.error(f"指令层搜图异常: {exc}", exc_info=True)
            yield event.plain_result(f"搜图处理异常：{exc}")

    @filter.command("搜图备选")
    async def cmd_send_fallback(self, event: AstrMessageEvent):
        """发送上一次因匹配度不足而未下发的备选首图。"""
        if self._stopping:
            return
        cached = self._get_fallback(event)
        if not cached:
            yield event.plain_result("当前会话暂无可用的搜图备选缓存（可能已过期或尚未触发过未匹配搜图）。")
            return
        keyword, img = cached
        yield event.chain_result([Comp.Image.fromBytes(img.data)])
        if not self._stopping and img.title:
            yield event.plain_result(f"以上为【{keyword}】的备选首图（来源：{img.source} | {img.title}）")

    @filter.llm_tool(name="search_image_tool")
    async def tool_search_image(
        self,
        event: AstrMessageEvent,
        keyword: str,
        description: str = "",
        count: int = 1,
        category: str = "",
        is_explanation: bool = False,
    ) -> str:
        """搜索网络上的高清图片并发送给用户。适用于用户主动要求搜图/找图/看图，或在科普明确实体需要配图时调用。

        Args:
            keyword(string): 精准简洁的搜索关键词（例如“歼35A 战斗机”“初音未来 蓝发壁纸”）。
            description(string): 期望画面的核心视觉描述，仅描述核心主体与基础画风，禁止凭空捏造罕见动作或细枝末节。
            count(number): 期望发送的图片数量（1~4，默认 1）。
            category(string): 图片类型，可选 general(通用)、wiki(百科科普)、anime(二次元/插画)、wallpaper(高清壁纸)。
            is_explanation(boolean): 解答实体科普时主动配图设为 true；用户明确要求搜图设为 false。
        """
        clean_keyword = str(keyword or "").strip()
        if not clean_keyword:
            return "工具调用失败：缺少必需参数 keyword。"

        clean_desc = str(description or clean_keyword).strip()
        is_exp = str(is_explanation).lower() in ("true", "1")
        clean_cat = str(category or ("wiki" if is_exp else "general")).strip().lower()
        if clean_cat not in ("general", "wiki", "anime", "wallpaper"):
            clean_cat = "wiki" if is_exp else "general"
        try:
            safe_count = max(1, min(int(count), 4))
        except (TypeError, ValueError):
            safe_count = 1

        return await self._execute_search_tool(
            event=event,
            keyword=clean_keyword,
            description=clean_desc,
            count=safe_count,
            category=clean_cat,
            is_explanation=is_exp,
        )

    @filter.llm_tool(name="send_last_fallback_image")
    async def tool_send_fallback(self, event: AstrMessageEvent) -> str:
        """当上一次搜图因匹配度不足未发送图片，而用户后续表示想看备选首图时，发送最近一次缓存的备选首图。"""
        return await self._execute_fallback_tool(event)

    async def _execute_search_tool(
        self,
        *,
        event: AstrMessageEvent,
        keyword: str,
        description: str,
        count: int = 1,
        category: str = "general",
        is_explanation: bool = False,
    ) -> str:
        try:
            cfg = self._get_search_config()
            if is_explanation:
                if not self.config.get("enable_explanation_image", True):
                    return "已关闭百科自动配图，请直接使用文字回答。"
                use_vlm = bool(self.config.get("enable_explanation_vlm_selection", True))
                miss_strategy = cfg.explanation_miss_strategy
                should_notify = cfg.notify_on_explanation
            else:
                use_vlm = bool(self.config.get("enable_nl_search_vlm_selection", True))
                miss_strategy = cfg.search_miss_strategy
                should_notify = True

            if should_notify:
                try:
                    tip = (
                        f"✨ 正在检索【{keyword}】的相关配图..."
                        if is_explanation
                        else f"🔍 正在搜寻【{keyword}】的高清图片，请稍候..."
                    )
                    await self._run_owned(lambda: event.send(event.make_result().message(tip)))
                except Exception as exc:
                    logger.debug(f"发送状态提示异常: {exc}")

            outcome = await self._run_pipeline(
                event=event,
                keyword=keyword,
                description=description,
                count=count,
                category=category,
                use_vlm=use_vlm,
                miss_strategy=miss_strategy,
                is_explanation=is_explanation,
            )

            if outcome.images:
                res = event.make_result()
                res.chain = [Comp.Image.fromBytes(img.data) for img in outcome.images]
                await self._run_owned(lambda: event.send(res))

                if outcome.is_fallback and use_vlm:
                    return (
                        f"已发送 {len(outcome.images)} 张备选首图，但 VLM 认为未完美匹配全部细节。"
                        "请告知用户这是兜底首图，如不满意可补充更具体的特征重试。"
                    )
                return f"已成功检索并发送 {len(outcome.images)} 张高清图片（关键词：{outcome.used_keyword}）。"

            if outcome.discarded_no_match:
                if is_explanation:
                    return (
                        "未找到与该实体高置信度匹配的配图，已按严格模式放弃发图。"
                        "请直接用文字为用户专业作答，不要编造图片链接，也无需向用户道歉或提及配图失败。"
                    )
                if outcome.fallback_candidate is not None:
                    return (
                        f"视觉比对未找到足够匹配【{keyword}】的图片（{outcome.reason}），已放弃发图以免发错。"
                        "请如实告知用户未找到准确匹配的图片；同时说明已暂存搜索引擎默认首图，"
                        "如果用户想看，可以回复让你调用 `send_last_fallback_image` 发送备选首图，或换更具体的描述重搜。"
                    )
                return f"视觉比对未找到匹配【{keyword}】的图片（{outcome.reason}），请告知用户换关键词重试。"

            return f"图像检索失败：{outcome.error}"
        except Exception as exc:
            logger.error(f"工具层搜图异常: {exc}", exc_info=True)
            return f"搜图执行异常：{exc}"

    async def _execute_fallback_tool(self, event: AstrMessageEvent) -> str:
        cached = self._get_fallback(event)
        if not cached:
            return "当前会话没有缓存的备选首图（可能已超过 5 分钟有效期），请重新调用 search_image_tool 搜索。"
        keyword, img = cached
        res = event.make_result()
        res.chain = [Comp.Image.fromBytes(img.data)]
        await self._run_owned(lambda: event.send(res))
        return f"已发送【{keyword}】的备选首图（来源：{img.source}）。"

    @filter.on_llm_request()
    async def inject_explanation_instruction(self, event: AstrMessageEvent, req: ProviderRequest):
        req.system_prompt = req.system_prompt or ""
        if "【搜图规范】" in req.system_prompt:
            return

        rules: List[str] = [
            "\n【搜图规范】",
            "1. 用户要求找图/搜图/看图时，调用 `search_image_tool`，禁止虚构 Markdown 图片链接。",
            "2. `description` 仅写核心主体与画风，不杜撰罕见细节；按场景正确选择 `category`。",
        ]
        if self.config.get("enable_explanation_image", True):
            rules.append(
                "3. 科普明确实体（人物、武器装备、景点、动植物等）且附图有帮助时，可调用 `search_image_tool`（`is_explanation=true`, `category='wiki'`）。"
            )
        else:
            rules.append(
                "3. 百科自动配图已关闭：除非用户明确要求找图/看图，否则不要主动调用 `search_image_tool`。"
            )
        req.system_prompt += "\n".join(rules)
