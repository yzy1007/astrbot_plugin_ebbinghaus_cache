# -*- coding: utf-8 -*-
"""艾宾浩斯缓存记忆：按自然天批量淡忘 + 历史 base64 图片瘦身。

设计动机：
1. AstrBot 内置的滑动窗口（max_turns + trim_turns=1）在达到上限后，每多聊 1 轮
   就会从历史开头丢弃 1 轮，导致后续整段对话历史的前缀（KV Prefix Cache）轮轮
   失效，缓存命中率暴跌。
2. 依据艾宾浩斯遗忘曲线，人的短期对话细节通常在 2~3 天左右迎来遗忘拐点，且常在
   睡眠周期（如凌晨 4 点）完成整理。本插件按“逻辑自然天”批量裁剪旧对话：仅在跨过
   切日时刻后的首次请求一次性淡忘最老一天，白天一整天内对话前缀保持完全不变，
   从而兼顾类人记忆体验与高缓存命中率。
3. 同时保留最近 N 张历史图片原图，把更早的 base64 图片替换为简短文字说明，避免
   生图/改图结果长期滞留上下文造成 token 飙升。
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
import re
from typing import Any

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star, register


PLUGIN_NAME = "astrbot_plugin_ebbinghaus_cache"
PLUGIN_VERSION = "0.1.0"

DEFAULT_ENABLE_DAY_TRIM = True
DEFAULT_KEEP_DAYS = 3
DEFAULT_DAY_CUTOFF_HOUR = 4
DEFAULT_MIN_KEEP_TURNS = 40

DEFAULT_ENABLE_IMAGE_TRIM = True
DEFAULT_KEEP_RECENT_IMAGES = 1
DEFAULT_PLACEHOLDER_MODE = "path"
PLACEHOLDER_TEXT = "[图片]"

_DATETIME_RE = re.compile(
    r"Current datetime:\s*(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2})(?::(\d{2}))?"
)
_TOOL_IMAGE_PREFIX = "[Image from tool "
_PATH_RE = re.compile(r"path='([^']+)'")


def _get_part(part: Any, key: str, default: Any = None) -> Any:
    """从 dict 或对象里取值，兼容两种形态。"""
    if isinstance(part, dict):
        return part.get(key, default)
    return getattr(part, key, default)


def _extract_text_parts(msg: Any) -> list[str]:
    """提取消息里所有的文本片段。"""
    if not isinstance(msg, dict):
        return []
    content = msg.get("content")
    if isinstance(content, str):
        return [content] if content else []
    if not isinstance(content, list):
        return []
    texts: list[str] = []
    for part in content:
        if _get_part(part, "type") == "text":
            text = _get_part(part, "text", "")
            if isinstance(text, str) and text:
                texts.append(text)
    return texts


def extract_message_datetime(msg: Any) -> datetime | None:
    """从消息文本（如 system_reminder）里解析 Current datetime。"""
    for text in _extract_text_parts(msg):
        match = _DATETIME_RE.search(text)
        if match:
            date_str, hm_str, sec_str = match.groups()
            dt_str = f"{date_str} {hm_str}:{sec_str or '00'}"
            try:
                return datetime.strptime(dt_str, "%Y-%m-%d %H:%M:%S")
            except ValueError:
                continue
    return None


def is_clean_user_turn_start(msg: Any) -> bool:
    """判断消息是否是一轮干净的用户发言起点。

    排除工具回注的视觉查看消息（role='user' 且文本以 '[Image from tool ' 开头），
    以及 assistant(tool_calls) / tool 消息，确保裁剪后不会产生孤立的 tool 消息或
    不完整轮次。
    """
    if not isinstance(msg, dict) or msg.get("role") != "user":
        return False
    if extract_message_datetime(msg) is not None:
        return True
    texts = _extract_text_parts(msg)
    return not any(t.lstrip().startswith(_TOOL_IMAGE_PREFIX) for t in texts if t)


def logical_date(dt: datetime, cutoff_hour: int) -> date:
    """按切日时刻（如凌晨 4 点）把时间映射到逻辑自然日。"""
    clamped_hour = max(0, min(23, int(cutoff_hour)))
    return (dt - timedelta(hours=clamped_hour)).date()


def trim_contexts_by_ebbinghaus_days(
    contexts: list,
    keep_days: int = DEFAULT_KEEP_DAYS,
    day_cutoff_hour: int = DEFAULT_DAY_CUTOFF_HOUR,
    min_keep_turns: int = DEFAULT_MIN_KEEP_TURNS,
    now: datetime | None = None,
) -> tuple[int, int]:
    """按艾宾浩斯自然天窗口批量裁剪过期历史。

    仅当历史中存在早于保留窗口的最老逻辑日消息时，才在切分点一次性裁剪前面
    所有过期消息；同一逻辑日内的后续请求不会触发任何修改，从而维持前缀缓存。

    Returns:
        (丢弃的消息条数, 剩余消息条数)
    """
    if not isinstance(contexts, list) or not contexts or int(keep_days) < 1:
        return 0, 0

    cutoff_hour = max(0, min(23, int(day_cutoff_hour)))
    now_dt = now if now is not None else datetime.now()
    cutoff_logical = logical_date(now_dt, cutoff_hour) - timedelta(
        days=int(keep_days) - 1
    )

    clean_starts: list[int] = []
    timestamped_clean: list[tuple[int, date]] = []
    for idx, msg in enumerate(contexts):
        if not is_clean_user_turn_start(msg):
            continue
        clean_starts.append(idx)
        dt = extract_message_datetime(msg)
        if dt is not None:
            timestamped_clean.append((idx, logical_date(dt, cutoff_hour)))

    if not timestamped_clean:
        return 0, 0

    if not any(ldate < cutoff_logical for _, ldate in timestamped_clean):
        return 0, 0

    cut_idx = next(
        (idx for idx, ldate in timestamped_clean if ldate >= cutoff_logical),
        len(contexts),
    )

    min_keep_msgs = max(0, int(min_keep_turns)) * 2
    if min_keep_msgs > 0 and len(contexts) - cut_idx < min_keep_msgs:
        if len(contexts) <= min_keep_msgs:
            cut_idx = 0
        else:
            fallback_idx = 0
            for idx in reversed(clean_starts):
                if idx < cut_idx and len(contexts) - idx >= min_keep_msgs:
                    fallback_idx = idx
                    break
            cut_idx = fallback_idx

    if cut_idx <= 0 or cut_idx >= len(contexts):
        return 0, 0

    del contexts[:cut_idx]
    return cut_idx, len(contexts)


def _has_base64_image(part: Any) -> bool:
    """判断 content part 是否为 base64 图片。"""
    if _get_part(part, "type") != "image_url":
        return False
    url_obj = _get_part(part, "image_url")
    url = _get_part(url_obj, "url") if url_obj is not None else None
    return isinstance(url, str) and url.startswith("data:image/")


def _extract_tool_path(msg: dict) -> str:
    """从消息文本里提取图片工具落盘路径。"""
    for text in _extract_text_parts(msg):
        match = _PATH_RE.search(text)
        if match:
            return match.group(1)
    return ""


def _strip_base64_from_message(msg: dict, placeholder_mode: str = "path") -> int:
    """把单条消息里的 base64 图片替换为文字占位，返回省下的字符数。"""
    content = msg.get("content")
    if not isinstance(content, list):
        return 0

    path = _extract_tool_path(msg) if placeholder_mode == "path" else ""
    label = f"[图片已存档: {path}]" if path else PLACEHOLDER_TEXT

    saved_chars = 0
    for part in content:
        if not _has_base64_image(part):
            continue
        url_obj = _get_part(part, "image_url")
        url = _get_part(url_obj, "url", "")
        saved_chars += len(url) if isinstance(url, str) else 0
        if isinstance(part, dict):
            part["type"] = "text"
            part["text"] = label
            part.pop("image_url", None)
        else:
            part.type = "text"
            part.text = label
            if hasattr(part, "image_url"):
                delattr(part, "image_url")
    return saved_chars


def trim_base64_images(
    contexts: list,
    keep_recent: int = DEFAULT_KEEP_RECENT_IMAGES,
    placeholder_mode: str = DEFAULT_PLACEHOLDER_MODE,
) -> tuple[int, int]:
    """将历史中除最近 keep_recent 张外的 base64 图片降级为文字。

    Returns:
        (处理的消息条数, 省下的字符数)
    """
    if not isinstance(contexts, list) or not contexts:
        return 0, 0

    image_indices: list[int] = []
    for idx, msg in enumerate(contexts):
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if isinstance(content, list) and any(_has_base64_image(p) for p in content):
            image_indices.append(idx)

    if not image_indices:
        return 0, 0

    keep_n = max(0, int(keep_recent))
    to_strip = image_indices if keep_n <= 0 else image_indices[:-keep_n]
    if not to_strip:
        return 0, 0

    mode = "fixed" if placeholder_mode == "fixed" else "path"
    total_saved = 0
    for idx in to_strip:
        total_saved += _strip_base64_from_message(contexts[idx], placeholder_mode=mode)
    return len(to_strip), total_saved


def _read_bool(config: dict, key: str, default: bool) -> bool:
    val = config.get(key, default)
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        lowered = val.strip().lower()
        if lowered in ("true", "1", "yes", "on"):
            return True
        if lowered in ("false", "0", "no", "off"):
            return False
    return default


def _read_int(
    config: dict, key: str, default: int, *, minimum: int = 0, maximum: int | None = None
) -> int:
    val = config.get(key, default)
    if isinstance(val, bool):
        return default
    parsed: int | None = None
    if isinstance(val, (int, float)):
        parsed = int(val)
    elif isinstance(val, str):
        stripped = val.strip()
        if stripped.lstrip("+-").isdigit():
            parsed = int(stripped)
    if parsed is None:
        return default
    parsed = max(minimum, parsed)
    if maximum is not None:
        parsed = min(maximum, parsed)
    return parsed


def _read_choice(config: dict, key: str, default: str, choices: tuple[str, ...]) -> str:
    val = config.get(key, default)
    if isinstance(val, str) and val.strip() in choices:
        return val.strip()
    return default


@register(
    PLUGIN_NAME,
    "yzy1007",
    "艾宾浩斯缓存记忆：按自然天（凌晨切日）批量淡忘旧对话并瘦身历史 base64 图片，大幅提升前缀缓存命中率。",
    PLUGIN_VERSION,
)
class EbbinghausCachePlugin(Star):
    def __init__(
        self, context: Context, config: AstrBotConfig | dict | None = None
    ) -> None:
        super().__init__(context)
        self.context = context
        self.config = config if isinstance(config, dict) else {}

        self.enable_day_trim = _read_bool(
            self.config, "enable_day_trim", DEFAULT_ENABLE_DAY_TRIM
        )
        self.keep_days = _read_int(
            self.config, "keep_days", DEFAULT_KEEP_DAYS, minimum=1, maximum=30
        )
        self.day_cutoff_hour = _read_int(
            self.config, "day_cutoff_hour", DEFAULT_DAY_CUTOFF_HOUR, minimum=0, maximum=23
        )
        self.min_keep_turns = _read_int(
            self.config, "min_keep_turns", DEFAULT_MIN_KEEP_TURNS, minimum=0, maximum=500
        )

        self.enable_image_trim = _read_bool(
            self.config, "enable_image_trim", DEFAULT_ENABLE_IMAGE_TRIM
        )
        self.keep_recent_images = _read_int(
            self.config, "keep_recent_images", DEFAULT_KEEP_RECENT_IMAGES, minimum=0, maximum=20
        )
        self.image_placeholder_mode = _read_choice(
            self.config, "image_placeholder_mode", DEFAULT_PLACEHOLDER_MODE, ("path", "fixed")
        )

        logger.info(
            "[EbbinghausCache] loaded: day_trim=%s keep_days=%d cutoff_hour=%d "
            "min_keep_turns=%d image_trim=%s keep_recent_images=%d placeholder_mode=%s",
            self.enable_day_trim,
            self.keep_days,
            self.day_cutoff_hour,
            self.min_keep_turns,
            self.enable_image_trim,
            self.keep_recent_images,
            self.image_placeholder_mode,
        )

    @filter.on_llm_request(priority=100)
    async def on_llm_request(
        self, event: AstrMessageEvent, req: ProviderRequest
    ) -> None:
        """请求发送前按艾宾浩斯天数窗口批量裁剪旧上下文，并降级旧 base64 图片。"""
        try:
            contexts = getattr(req, "contexts", None)
            if not isinstance(contexts, list) or not contexts:
                return

            if self.enable_day_trim:
                dropped, remaining = trim_contexts_by_ebbinghaus_days(
                    contexts,
                    keep_days=self.keep_days,
                    day_cutoff_hour=self.day_cutoff_hour,
                    min_keep_turns=self.min_keep_turns,
                )
                if dropped > 0:
                    logger.info(
                        "[EbbinghausCache] day_trim dropped=%d messages, remaining=%d "
                        "(keep_days=%d, cutoff_hour=%d)",
                        dropped,
                        remaining,
                        self.keep_days,
                        self.day_cutoff_hour,
                    )

            if self.enable_image_trim:
                trimmed, saved_chars = trim_base64_images(
                    contexts,
                    keep_recent=self.keep_recent_images,
                    placeholder_mode=self.image_placeholder_mode,
                )
                if trimmed > 0:
                    est_tokens = saved_chars // 3
                    logger.info(
                        "[EbbinghausCache] image_trim trimmed=%d messages, "
                        "saved_chars=%d, est_tokens=%d",
                        trimmed,
                        saved_chars,
                        est_tokens,
                    )
        except Exception as exc:
            logger.warning("[EbbinghausCache] hook failed: %s", exc)
