# -*- coding: utf-8 -*-
from __future__ import annotations

import asyncio
import base64
import json
import random
import re
import textwrap
from typing import Any, List, Optional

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


def parse_vlm_response(result_text: str, total_count: int) -> VLMSelectionResult:
    """Parse structured JSON (or fallback regex) from VLM output into 0-based VLMSelectionResult."""
    json_blocks = _extract_json_objects(result_text)

    for block in reversed(json_blocks):
        try:
            data = json.loads(block)
        except json.JSONDecodeError:
            continue
        if not isinstance(data, dict):
            continue

        ranked_raw = data.get("ranked_indices")
        best_raw = data.get("best_index")

        if ranked_raw is None and best_raw is None:
            continue

        indices: List[int] = []
        if isinstance(ranked_raw, list):
            for val in ranked_raw:
                try:
                    num = int(val)
                except (TypeError, ValueError):
                    continue
                if 1 <= num <= total_count and (num - 1) not in indices:
                    indices.append(num - 1)
        elif best_raw is not None:
            try:
                num = int(best_raw)
                if 1 <= num <= total_count:
                    indices.append(num - 1)
            except (TypeError, ValueError):
                pass

        try:
            confidence = max(0, min(int(data.get("confidence", 4 if indices else 0)), 5))
        except (TypeError, ValueError):
            confidence = 4 if indices else 0

        reason = str(data.get("reason") or "").strip()[:200]
        refined_keyword = str(data.get("refined_keyword") or "").strip()[:80]
        return VLMSelectionResult(
            ranked_indices=indices,
            confidence=confidence,
            reason=reason,
            refined_keyword=refined_keyword,
            errored=False,
        )

    # Regex fallback for malformed JSON
    arr_match = re.search(r'"?ranked_indices"?\s*:\s*\[([^\]]*)\]', result_text, re.IGNORECASE)
    if arr_match:
        nums = [int(x) for x in re.findall(r"\d+", arr_match.group(1))]
        indices = []
        for num in nums:
            if 1 <= num <= total_count and (num - 1) not in indices:
                indices.append(num - 1)
        conf_match = re.search(r'"?confidence"?\s*:\s*(\d+)', result_text, re.IGNORECASE)
        conf = max(0, min(int(conf_match.group(1)), 5)) if conf_match else (3 if indices else 0)
        return VLMSelectionResult(ranked_indices=indices, confidence=conf, errored=False)

    best_matches = list(
        re.finditer(r'(?:"|\')?best_index(?:"|\')?\s*:\s*(\d+)', result_text, re.IGNORECASE)
    )
    if best_matches:
        num = int(best_matches[-1].group(1))
        if num == 0:
            return VLMSelectionResult(ranked_indices=[], confidence=0, errored=False)
        if 1 <= num <= total_count:
            return VLMSelectionResult(ranked_indices=[num - 1], confidence=3, errored=False)

    raise ValueError("VLM 输出未包含有效的 ranked_indices 或 best_index JSON 结构。")


def _build_vlm_prompt(
    description: str,
    total_count: int,
    titles: List[str],
    *,
    is_multi_image: bool,
    requested_count: int,
) -> str:
    safe_desc = description[:300].replace("```", "").replace("\n", " ").strip()
    top_k = max(3, min(requested_count + 2, total_count))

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
        return VLMSelectionResult(ranked_indices=[], confidence=0, errored=True)

    image_refs = _to_base64_refs(image_bytes_list)
    if not image_refs:
        return VLMSelectionResult(ranked_indices=[], confidence=0, errored=True)

    prompt = _build_vlm_prompt(
        description=description,
        total_count=total_count,
        titles=titles,
        is_multi_image=is_multi_image,
        requested_count=requested_count,
    )

    retries = 3
    max_backoff = 10.0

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
                return VLMSelectionResult(ranked_indices=[], confidence=0, errored=True)

            result_text = _extract_response_text(response)
            if not result_text:
                raise ValueError("VLM 返回空文本内容。")

            return parse_vlm_response(result_text, total_count)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            err_lower = str(exc).lower()
            if any(k in err_lower for k in ("api key", "unauthorized", "blocked", "safety", "quota", "401", "403")):
                logger.error(f"VLM 拒绝服务或鉴权失败，停止重试: {exc}")
                break
            logger.warning(f"VLM 评审异常 (第 {attempt + 1}/{retries} 次): {exc}")
            if attempt < retries - 1:
                await asyncio.sleep(min(2**attempt, max_backoff) + random.uniform(0, 0.8))

    return VLMSelectionResult(ranked_indices=[], confidence=0, errored=True)
