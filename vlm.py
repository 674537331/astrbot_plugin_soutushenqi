# -*- coding: utf-8 -*-
from __future__ import annotations

import asyncio
import base64
import json
import random
import re
import textwrap
from typing import Any, List

from .models import VLMSelectionResult

try:
    from astrbot.api import logger
except ImportError:  # pragma: no cover
    import logging
    logger = logging.getLogger(__name__)


def _extract_json_objects(text: str) -> List[str]:
    """Extract top-level balanced JSON object substrings from arbitrary model output."""
    results: List[str] = []
    depth = 0
    start = -1
    in_string = False
    escape_next = False

    for i, char in enumerate(text):
        if not in_string:
            if char == '"':
                in_string = True
            elif char == "{":
                if depth == 0:
                    start = i
                depth += 1
            elif char == "}":
                if depth > 0:
                    depth -= 1
                    if depth == 0 and start != -1:
                        results.append(text[start : i + 1])
                        start = -1
        else:
            if escape_next:
                escape_next = False
            elif char == "\\":
                escape_next = True
            elif char == '"':
                in_string = False

    return results


def _parse_selection(data: dict, total_count: int) -> VLMSelectionResult:
    ranked = data.get("ranked_indices")
    if "ranked_indices" not in data:
        # The old best_index=0 response explicitly meant no match.
        best = data.get("best_index")
        if type(best) is int and best == 0:
            return VLMSelectionResult(reason=str(data.get("reason") or "")[:200])
        ranked = [best]

    confidence = data.get("confidence")
    if type(confidence) is not int or not 1 <= confidence <= 5:
        raise ValueError("VLM 未提供有效的 1~5 整数置信度。")
    if not isinstance(ranked, list):
        raise ValueError("VLM 排名必须是数组。")

    indices = []
    for num in ranked:
        if type(num) is int and 1 <= num <= total_count and num - 1 not in indices:
            indices.append(num - 1)
    if ranked and not indices:
        raise ValueError("VLM 排名中没有有效的图片编号。")
    return VLMSelectionResult(
        ranked_indices=indices,
        confidence=confidence,
        reason=str(data.get("reason") or "").strip()[:200],
        refined_keyword=str(data.get("refined_keyword") or "").strip()[:80],
    )


def parse_vlm_response(result_text: str, total_count: int) -> VLMSelectionResult:
    """Accept JSON or the compact unquoted form without inferring a score."""
    for block in reversed(_extract_json_objects(result_text)):
        try:
            data = json.loads(block)
        except json.JSONDecodeError:
            continue
        if "ranked_indices" in data or "best_index" in data:
            return _parse_selection(data, total_count)

    compact = re.fullmatch(
        r'\s*"?ranked_indices"?\s*:\s*(\[[^\]]*\])\s*,\s*"?confidence"?\s*:\s*([1-5])\s*',
        result_text,
        re.IGNORECASE,
    )
    if compact:
        return _parse_selection(
            {"ranked_indices": json.loads(compact[1]), "confidence": int(compact[2])},
            total_count,
        )
    if re.fullmatch(r"""\s*["']?best_index["']?\s*:\s*0\s*""", result_text):
        return VLMSelectionResult()
    raise ValueError("VLM 输出未包含有效的图片排名和置信度。")


def _build_vlm_prompt(
    description: str,
    total_count: int,
    titles: List[str],
    *,
    is_multi_image: bool,
    requested_count: int,
) -> str:
    safe_desc = description[:300].replace("```", "").replace("\n", " ").strip()
    top_k = min(requested_count + 2, total_count)

    title_lines = []
    for idx, title in enumerate(titles[:total_count], start=1):
        clean_title = title.replace("\n", " ").strip()[:80]
        if clean_title:
            title_lines.append(f"  #{idx}: {clean_title}")
    title_block = ""
    if title_lines:
        title_block = "\n候选图片来源标题参考（可能不完全准确，请以图片画面为主）：\n" + "\n".join(title_lines)

    layout_desc = (
        f"你收到了按顺序排列的 {total_count} 张候选图片（编号从 1 到 {total_count}）。"
        if is_multi_image
        else f"这是一张包含 {total_count} 张候选图的网格拼图，每张图上方黑条标有编号 #1 到 #{total_count}。"
    )

    return textwrap.dedent(
        f"""
        {layout_desc}
        请结合画面内容与下方目标需求，选出最符合、清晰且无明显无关水印/广告的候选图片。

        【目标需求】：{safe_desc}
        {title_block}

        【评审规则】
        1. 严格核对主体是否一致（如具体型号、人物角色、物种、地点等）；若全部图片都明显跑偏或主体错误，`ranked_indices` 必须返回空数组 `[]`，且 `confidence` 设为 1 或 2。
        2. 若存在符合需求的图片，请按匹配度与画质从高到低返回最多 {top_k} 个 1-based 编号到 `ranked_indices`。
        3. `confidence` 为 1~5 的整数（5=完美准确高清，4=准确清晰，3=基本符合，2=勉强擦边，1=不符）。
        4. 当所有图片都不理想（`ranked_indices` 为空或 `confidence <= 2`）时，在 `refined_keyword` 中给出一个更精准、更适合搜索引擎检索的中文或英文关键词，否则留空字符串 `""`。

        仅输出一个合法 JSON 对象，不要包含额外解释：
        {{
          "reason": "一句话说明筛选依据",
          "ranked_indices": [3, 1],
          "confidence": 4,
          "refined_keyword": ""
        }}
        """
    ).strip()


def _to_base64_refs(image_bytes_list: List[bytes]) -> List[str]:
    """Encode JPEG bytes as AstrBot-native `base64://` refs (works in-memory across v4.10~v4.30+)."""
    return [
        "base64://" + base64.b64encode(img_bytes).decode("ascii")
        for img_bytes in image_bytes_list
        if img_bytes
    ]


def _extract_response_text(response: Any) -> str:
    text = getattr(response, "completion_text", None)
    if isinstance(text, str) and text.strip():
        return text.strip()
    chain = getattr(response, "result_chain", None)
    if chain is not None and hasattr(chain, "get_plain_text"):
        return str(chain.get_plain_text() or "").strip()
    return ""


async def judge_candidates_with_vlm(
    *,
    context: Any,
    provider_id: str,
    provider: Any,
    image_bytes_list: List[bytes],
    description: str,
    total_count: int,
    titles: List[str],
    is_multi_image: bool = False,
    requested_count: int = 1,
) -> VLMSelectionResult:
    """Invoke the configured VLM via AstrBot's modern llm_generate (or Provider.text_chat fallback)."""
    if total_count <= 0 or not image_bytes_list:
        return VLMSelectionResult(errored=True, reason="没有可用的评审图片。")

    image_refs = _to_base64_refs(image_bytes_list)
    if not image_refs:
        return VLMSelectionResult(errored=True, reason="候选图片编码失败。")

    prompt = _build_vlm_prompt(
        description=description,
        total_count=total_count,
        titles=titles,
        is_multi_image=is_multi_image,
        requested_count=requested_count,
    )

    retries = 3
    max_backoff = 10.0
    failure = "视觉模型调用失败，请检查模型配置或稍后重试。"

    for attempt in range(retries):
        try:
            if context is not None and provider_id and hasattr(context, "llm_generate"):
                response = await context.llm_generate(
                    chat_provider_id=provider_id,
                    prompt=prompt,
                    image_urls=image_refs,
                )
            elif provider is not None:
                response = await provider.text_chat(prompt=prompt, image_urls=image_refs)
            else:
                return VLMSelectionResult(errored=True, reason="视觉模型不可用，请检查模型配置。")

            result_text = _extract_response_text(response)
            try:
                return parse_vlm_response(result_text, total_count)
            except ValueError as exc:
                failure = "视觉模型返回的排名或置信度无效，请稍后重试。"
                logger.warning(f"VLM 评审格式异常 (第 {attempt + 1}/{retries} 次): {exc}")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            failure = "视觉模型调用失败，请检查模型配置或稍后重试。"
            err_lower = str(exc).lower()
            if any(k in err_lower for k in ("api key", "unauthorized", "blocked", "safety", "quota", "401", "403")):
                logger.error(f"VLM 拒绝服务或鉴权失败，停止重试: {exc}")
                failure = "视觉模型拒绝了请求，请检查访问权限、密钥或额度。"
                break
            logger.warning(f"VLM 评审异常 (第 {attempt + 1}/{retries} 次): {exc}")
        if attempt < retries - 1:
            await asyncio.sleep(min(2**attempt, max_backoff) + random.uniform(0, 0.8))

    return VLMSelectionResult(errored=True, reason=failure)
