# -*- coding: utf-8 -*-
"""艾宾浩斯缓存记忆：按自然天批量淡忘 + 历史图片/思考草稿/工具回执瘦身。

设计动机：
1. AstrBot 内置的滑动窗口（max_turns + trim_turns=1）在达到上限后，每多聊 1 轮
   就会从历史开头丢弃 1 轮，导致后续整段对话历史的前缀（KV Prefix Cache）轮轮
   失效，缓存命中率暴跌。
2. 依据艾宾浩斯遗忘曲线，人的短期对话细节通常在 2~3 天左右迎来遗忘拐点，且常在
   睡眠周期（如凌晨 4 点）完成整理。本插件按“逻辑自然天”批量裁剪旧对话：仅在跨过
   切日时刻后的首次请求一次性淡忘最老一天；按天删除本身不会在同一天反复改写前缀。
   图片按保留窗口降级仍可能在当天改变前缀，不能笼统承诺“全天前缀不变”。
3. v0.3.1 按内容进入后续请求的时机选择清理点，避免无意义地改写旧前缀：
   - 最终回复的未加密思考草稿在 on_agent_done 中、写回历史前清空；
   - 其余旧思考与超长工具回执默认只在跨逻辑日时集中清理；
   - 历史图片 base64 按保留窗口降级为简短文字占位。
   删除旧内容必然使对应缓存前缀失效；目标是减少白天不必要的改写，而不是承诺零重算。
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
import json
import re
from typing import Any
import zoneinfo

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star, register


PLUGIN_NAME = "astrbot_plugin_ebbinghaus_cache"
PLUGIN_VERSION = "0.3.1"

DEFAULT_ENABLE_DAY_TRIM = True
DEFAULT_KEEP_DAYS = 3
DEFAULT_DAY_CUTOFF_HOUR = 4
DEFAULT_MIN_KEEP_TURNS = 40

DEFAULT_ENABLE_IMAGE_TRIM = True
DEFAULT_KEEP_RECENT_IMAGES = 1
DEFAULT_PLACEHOLDER_MODE = "path"
PLACEHOLDER_TEXT = "[图片]"

DEFAULT_ENABLE_THINK_TRIM = True
DEFAULT_ENABLE_TOOL_TRIM = True
DEFAULT_TRIM_ONLY_ON_DAY_CHANGE = True
DEFAULT_MAX_TOOL_RESULT_CHARS = 300

_TOOL_TRIM_MARKER = "[历史工具回执已精简"
_TOOL_TRIM_JSON_TAG = "ebbinghaus_cache"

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
    texts = _extract_text_parts(msg)
    # Tool-injected image reviews are not clean conversation turns even if a
    # host/plugin later adds a timestamp to their text.
    if any(t.lstrip().startswith(_TOOL_IMAGE_PREFIX) for t in texts if t):
        return False
    if extract_message_datetime(msg) is not None:
        return True
    return True


def resolve_now(timezone_name: str | None = None) -> datetime:
    """按 AstrBot 配置的时区返回本地 naive datetime，避免 Docker UTC 时区错位。"""
    if isinstance(timezone_name, str) and timezone_name.strip():
        try:
            return datetime.now(zoneinfo.ZoneInfo(timezone_name.strip())).replace(
                tzinfo=None
            )
        except Exception:
            pass
    return datetime.now().astimezone().replace(tzinfo=None)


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
    """按艾宾浩斯自然天窗口批量裁剪过期历史（自动保留开头 system 消息）。

    仅当历史中存在早于保留窗口的最老逻辑日消息时，才在切分点一次性裁剪前面
    所有过期对话消息；同一逻辑日内的后续请求不会触发任何修改，从而维持前缀缓存。

    Returns:
        (丢弃的消息条数, 剩余消息条数)
    """
    if not isinstance(contexts, list) or not contexts or int(keep_days) < 1:
        return 0, 0

    first_non_system = 0
    for msg in contexts:
        if isinstance(msg, dict) and msg.get("role") == "system":
            first_non_system += 1
        else:
            break
    if first_non_system >= len(contexts):
        return 0, 0

    cutoff_hour = max(0, min(23, int(day_cutoff_hour)))
    now_dt = now if now is not None else resolve_now()
    cutoff_logical = logical_date(now_dt, cutoff_hour) - timedelta(
        days=int(keep_days) - 1
    )

    clean_starts: list[int] = []
    timestamped_clean: list[tuple[int, date]] = []
    for idx in range(first_non_system, len(contexts)):
        msg = contexts[idx]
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
    non_system_len = len(contexts) - first_non_system
    if min_keep_msgs > 0 and len(contexts) - cut_idx < min_keep_msgs:
        if non_system_len <= min_keep_msgs:
            cut_idx = first_non_system
        else:
            fallback_idx = first_non_system
            for idx in reversed(clean_starts):
                if idx < cut_idx and len(contexts) - idx >= min_keep_msgs:
                    fallback_idx = idx
                    break
            cut_idx = fallback_idx

    if cut_idx <= first_non_system or cut_idx >= len(contexts):
        return 0, 0

    del contexts[first_non_system:cut_idx]
    return cut_idx - first_non_system, len(contexts)


def _has_base64_image(part: Any) -> bool:
    """判断 content part 是否为 base64 图片。"""
    if _get_part(part, "type") != "image_url":
        return False
    url_obj = _get_part(part, "image_url")
    url = _get_part(url_obj, "url") if url_obj is not None else None
    return isinstance(url, str) and url.startswith("data:image/")


def _strip_base64_from_message(msg: dict, placeholder_mode: str = "path",
                               part_indexes: set[int] | None = None) -> int:
    """把消息里选中的 base64 图片替换为文字占位，按顺序配对各自路径。"""
    content = msg.get("content")
    if not isinstance(content, list):
        return 0

    last_path = ""
    saved_chars = 0
    for part_index, part in enumerate(content):
        part_type = _get_part(part, "type")
        if part_type == "text":
            text = _get_part(part, "text", "")
            if isinstance(text, str) and text:
                match = _PATH_RE.search(text)
                if match:
                    last_path = match.group(1)
            continue

        if not _has_base64_image(part):
            continue
        if part_indexes is not None and part_index not in part_indexes:
            continue

        url_obj = _get_part(part, "image_url")
        url = _get_part(url_obj, "url", "")
        saved_chars += len(url) if isinstance(url, str) else 0

        if placeholder_mode == "path":
            url_id = _get_part(url_obj, "id")
            img_path = (
                url_id.strip()
                if isinstance(url_id, str) and url_id.strip()
                else last_path
            )
            label = f"[图片已存档: {img_path}]" if img_path else PLACEHOLDER_TEXT
        else:
            label = PLACEHOLDER_TEXT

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

    occurrences: list[tuple[int, int]] = []
    for msg_index, msg in enumerate(contexts):
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for part_index, part in enumerate(content):
            if _has_base64_image(part):
                occurrences.append((msg_index, part_index))

    if not occurrences:
        return 0, 0

    keep_n = max(0, int(keep_recent))
    to_strip = occurrences if keep_n <= 0 else occurrences[:-keep_n]
    if not to_strip:
        return 0, 0

    by_message: dict[int, set[int]] = {}
    for msg_index, part_index in to_strip:
        by_message.setdefault(msg_index, set()).add(part_index)

    mode = "fixed" if placeholder_mode == "fixed" else "path"
    total_saved = 0
    for msg_index, part_indexes in by_message.items():
        total_saved += _strip_base64_from_message(
            contexts[msg_index], placeholder_mode=mode, part_indexes=part_indexes)
    return len(by_message), total_saved


def trim_old_thinking(contexts: list) -> tuple[int, int]:
    """清空已结束历史轮次中的思考草稿（think / reasoning_content），保留空字段兼容推理模型。

    说明：
    - on_llm_request 的跨日模式只传入当前逻辑日之前的 assistant 消息；
      on_agent_done 只传入刚完成的最终 assistant 回复，避免改写其他旧前缀。
    - 保留 think="" 而不是删除节点，确保 DeepSeek V4 / MiMo 等要求历史消息保留
      reasoning_content 键的模型仍收到合法的空字段，不会触发 400。
    - 若某条 think 带加密签名（encrypted 非空，如部分 Claude/Gemini 思维签名），
      自动跳过以免破坏签名校验。

    Returns:
        (清理的消息条数, 省下的字符数)
    """
    if not isinstance(contexts, list) or not contexts:
        return 0, 0

    trimmed_msgs = 0
    saved_chars = 0

    for msg in contexts:
        if _get_part(msg, "role") != "assistant":
            continue

        msg_saved = 0

        # 形态 A：content 列表中的 ThinkPart（AstrBot 标准结构）
        content = _get_part(msg, "content")
        if isinstance(content, list):
            for part in content:
                if _get_part(part, "type") != "think":
                    continue
                encrypted = _get_part(part, "encrypted")
                if isinstance(encrypted, str) and encrypted.strip():
                    continue
                think_text = _get_part(part, "think", "")
                if isinstance(think_text, str) and think_text:
                    msg_saved += len(think_text)
                    if isinstance(part, dict):
                        part["think"] = ""
                    else:
                        part.think = ""

        # 形态 B：顶层 reasoning_content 字符串（部分 OpenAI 兼容历史结构）
        rc = _get_part(msg, "reasoning_content")
        if isinstance(rc, str) and rc:
            msg_saved += len(rc)
            if isinstance(msg, dict):
                msg["reasoning_content"] = ""
            else:
                msg.reasoning_content = ""

        if msg_saved > 0:
            trimmed_msgs += 1
            saved_chars += msg_saved

    return trimmed_msgs, saved_chars


def _compact_tool_text(text: str, max_chars: int) -> tuple[str, int]:
    """精简单段超长工具回执；若原文是合法 JSON，保持输出仍为合法紧凑 JSON。"""
    if not isinstance(text, str) or len(text) <= max_chars:
        return text, 0
    if _TOOL_TRIM_MARKER in text or f'"{_TOOL_TRIM_JSON_TAG}"' in text:
        return text, 0

    preview = text[:max_chars].rstrip()
    stripped = text.lstrip()
    if stripped.startswith(("{", "[")):
        try:
            json.loads(text)
        except Exception:
            compacted = f"{preview}\n...{_TOOL_TRIM_MARKER}，原长 {len(text)} 字符]"
        else:
            compacted = json.dumps(
                {
                    "_trimmed_by": _TOOL_TRIM_JSON_TAG,
                    "orig_chars": len(text),
                    "preview": preview,
                },
                ensure_ascii=False,
            )
    else:
        compacted = f"{preview}\n...{_TOOL_TRIM_MARKER}，原长 {len(text)} 字符]"

    if len(compacted) >= len(text):
        return text, 0
    return compacted, len(text) - len(compacted)


def trim_old_tool_results(
    contexts: list, max_chars: int = DEFAULT_MAX_TOOL_RESULT_CHARS
) -> tuple[int, int]:
    """精简已结束历史轮次中的超长工具回执（role='tool'），保留关键前缀与工具配对结构。

    Returns:
        (精简的消息条数, 省下的字符数)
    """
    if not isinstance(contexts, list) or not contexts:
        return 0, 0

    limit = max(100, int(max_chars))
    trimmed_msgs = 0
    saved_chars = 0

    for msg in contexts:
        if not isinstance(msg, dict) or msg.get("role") != "tool":
            continue

        content = msg.get("content")
        if isinstance(content, str):
            new_text, saved = _compact_tool_text(content, limit)
            if saved > 0:
                msg["content"] = new_text
                trimmed_msgs += 1
                saved_chars += saved
        elif isinstance(content, list):
            msg_saved = 0
            for part in content:
                if _get_part(part, "type") != "text":
                    continue
                text = _get_part(part, "text", "")
                if not isinstance(text, str):
                    continue
                new_text, saved = _compact_tool_text(text, limit)
                if saved > 0:
                    msg_saved += saved
                    if isinstance(part, dict):
                        part["text"] = new_text
                    else:
                        part.text = new_text
            if msg_saved > 0:
                trimmed_msgs += 1
                saved_chars += msg_saved

    return trimmed_msgs, saved_chars


def previous_days_contexts(
    contexts: list,
    day_cutoff_hour: int = DEFAULT_DAY_CUTOFF_HOUR,
    now: datetime | None = None,
) -> list | None:
    """Return history before the current logical day, or None when dates are unknown.

    At the first request of a new logical day, ``req.contexts`` contains only old
    history: the current user prompt is appended later by the runner. In that case
    the whole list is eligible, not an empty slice. A lack of any usable timestamp
    returns None so the caller can avoid both trimming and marking the day as done.
    """
    if not isinstance(contexts, list) or not contexts:
        return []
    now_dt = now if now is not None else resolve_now()
    current_day = logical_date(now_dt, day_cutoff_hour)
    clean_starts = []
    for index, msg in enumerate(contexts):
        if not is_clean_user_turn_start(msg):
            continue
        dt = extract_message_datetime(msg)
        if dt is not None:
            clean_starts.append((index, logical_date(dt, day_cutoff_hour)))
    if not clean_starts:
        return None

    last_old = next((index for index, day in reversed(clean_starts) if day < current_day), None)
    if last_old is None:
        # A timestamped current/future turn exists, but no provable previous-day
        # turn. Unknown messages before it may also belong to today: leave them.
        return []

    # Stop at the next clean user turn even when it has no timestamp. Everything
    # after that boundary is left alone rather than guessed to be yesterday.
    boundary = next((index for index, msg in enumerate(contexts)
                     if index > last_old and is_clean_user_turn_start(msg)), len(contexts))
    return contexts[:boundary]


def trim_latest_assistant_thinking(contexts: list) -> tuple[int, int]:
    """Clear only the just-finished assistant reply before AstrBot saves history.

    That reply has not appeared in any later provider request yet. Older messages
    are deliberately out of scope, so this cannot rewrite an established prefix.
    """
    if not isinstance(contexts, list):
        return 0, 0
    for msg in reversed(contexts):
        if _get_part(msg, "role") == "assistant":
            return trim_old_thinking([msg])
    return 0, 0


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


def audit_host_config(host_cfg: Any, *, enable_day_trim: bool = True,
                      trim_only_on_day_change: bool = False) -> list[str]:
    """只读检查 AstrBot 主配置，找出可能削弱前缀缓存命中率的常见设置。"""
    if not isinstance(host_cfg, dict):
        return []

    warnings: list[str] = []
    provider_settings = host_cfg.get("provider_settings")
    if (enable_day_trim or trim_only_on_day_change) and isinstance(provider_settings, dict):
        if not bool(provider_settings.get("datetime_system_prompt", False)):
            warnings.append("missing_datetime_prompt")

    agent_runner = host_cfg.get("agent_runner")
    runner_cfg = agent_runner.get("config") if isinstance(agent_runner, dict) else None
    if isinstance(runner_cfg, dict):
        compression = runner_cfg.get("compression")
        if enable_day_trim and isinstance(compression, dict):
            max_turns = compression.get("max_turns", -1)
            trim_turns = compression.get("trim_turns", 1)
            if (
                isinstance(max_turns, int)
                and not isinstance(max_turns, bool)
                and max_turns > 0
                and isinstance(trim_turns, int)
                and not isinstance(trim_turns, bool)
                and trim_turns <= 1
            ):
                warnings.append("sliding_window_trim_turns")

        misc = runner_cfg.get("misc")
        if isinstance(misc, dict) and misc.get("tool_schema_mode") == "skills_like":
            warnings.append("skills_like_tool_mode")

    return warnings


_HOST_AUDIT_MESSAGES = {
    "missing_datetime_prompt": (
        "[EbbinghausCache] 提示：检测到未开启「注入当前时间 (datetime_system_prompt)」，"
        "按天淡忘将自动跳过以免误删；如需启用请在 AstrBot 配置中打开它。"
    ),
    "sliding_window_trim_turns": (
        "[EbbinghausCache] 提示：检测到内置 max_turns>0 且 trim_turns=1，"
        "达到上限后每轮都会从历史开头删 1 轮导致前缀缓存失效。"
        "建议适当放宽 max_turns（如 300）并将 trim_turns 设为批量值（如 80）。"
    ),
    "skills_like_tool_mode": (
        "[EbbinghausCache] 提示：检测到工具调用模式为 skills_like（两阶段），"
        "每次调用工具会改写前缀并触发整段历史缓存失效；在长对话下建议切为 full 模式以获得更高命中率。"
    ),
}


def _agent_done_when_available(function):
    """Use the public agent-done hook where AstrBot provides it.

    Older hosts still get the request-time, previous-days cleanup. They simply
    cannot clear the final response's draft before persistence.
    """
    decorator = getattr(filter, "on_agent_done", None)
    if decorator is None:
        return function
    return decorator(priority=100)(function)


@register(
    PLUGIN_NAME,
    "yzy1007",
    "艾宾浩斯缓存记忆：按自然天（凌晨切日）批量淡忘旧对话，并自动瘦身历史图片、思考草稿与超长工具回执，兼顾类人记忆与高缓存命中率。",
    PLUGIN_VERSION,
)
class EbbinghausCachePlugin(Star):
    def __init__(
        self, context: Context, config: AstrBotConfig | dict | None = None
    ) -> None:
        super().__init__(context)
        self.context = context
        self.config = config if isinstance(config, dict) else {}
        # (session, logical day) guard: one previous-days rewrite per conversation
        # per day in this process. A restart may inspect once more, never loop.
        self._day_scoped_trim_done = {}

        settings = self._read_settings()
        logger.info(
            "[EbbinghausCache] loaded v%s: day_trim=%s keep_days=%d cutoff_hour=%d "
            "min_keep_turns=%d image_trim=%s keep_recent_images=%d placeholder_mode=%s "
            "think_trim=%s tool_trim=%s day_scoped_trim=%s max_tool_chars=%d",
            PLUGIN_VERSION,
            settings["enable_day_trim"],
            settings["keep_days"],
            settings["day_cutoff_hour"],
            settings["min_keep_turns"],
            settings["enable_image_trim"],
            settings["keep_recent_images"],
            settings["image_placeholder_mode"],
            settings["enable_think_trim"],
            settings["enable_tool_trim"],
            settings["trim_only_on_day_change"],
            settings["max_tool_result_chars"],
        )
        self._log_host_config_audit(enable_day_trim=settings["enable_day_trim"],
                                    trim_only_on_day_change=settings["trim_only_on_day_change"])

    def _log_host_config_audit(self, *, enable_day_trim: bool,
                               trim_only_on_day_change: bool) -> None:
        """启动时只读体检主配置，仅打日志提示，绝不修改用户配置。"""
        get_config = getattr(self.context, "get_config", None)
        if not callable(get_config):
            return
        try:
            host_cfg = get_config()
        except Exception:
            return
        for code in audit_host_config(host_cfg, enable_day_trim=enable_day_trim,
                                      trim_only_on_day_change=trim_only_on_day_change):
            msg = _HOST_AUDIT_MESSAGES.get(code)
            if msg:
                logger.warning(msg)

    def _read_settings(self) -> dict[str, Any]:
        """实时读取并校验插件配置，支持 WebUI 修改后立即生效。"""
        cfg = self.config if isinstance(self.config, dict) else {}
        return {
            "enable_day_trim": _read_bool(cfg, "enable_day_trim", DEFAULT_ENABLE_DAY_TRIM),
            "keep_days": _read_int(cfg, "keep_days", DEFAULT_KEEP_DAYS, minimum=1, maximum=30),
            "day_cutoff_hour": _read_int(
                cfg, "day_cutoff_hour", DEFAULT_DAY_CUTOFF_HOUR, minimum=0, maximum=23
            ),
            "min_keep_turns": _read_int(
                cfg, "min_keep_turns", DEFAULT_MIN_KEEP_TURNS, minimum=0, maximum=500
            ),
            "enable_image_trim": _read_bool(
                cfg, "enable_image_trim", DEFAULT_ENABLE_IMAGE_TRIM
            ),
            "keep_recent_images": _read_int(
                cfg, "keep_recent_images", DEFAULT_KEEP_RECENT_IMAGES, minimum=0, maximum=20
            ),
            "image_placeholder_mode": _read_choice(
                cfg, "image_placeholder_mode", DEFAULT_PLACEHOLDER_MODE, ("path", "fixed")
            ),
            "enable_think_trim": _read_bool(
                cfg, "enable_think_trim", DEFAULT_ENABLE_THINK_TRIM
            ),
            "enable_tool_trim": _read_bool(
                cfg, "enable_tool_trim", DEFAULT_ENABLE_TOOL_TRIM
            ),
            "trim_only_on_day_change": _read_bool(
                cfg, "trim_only_on_day_change", DEFAULT_TRIM_ONLY_ON_DAY_CHANGE
            ),
            "max_tool_result_chars": _read_int(
                cfg,
                "max_tool_result_chars",
                DEFAULT_MAX_TOOL_RESULT_CHARS,
                minimum=100,
                maximum=4000,
            ),
        }

    def _resolve_astrbot_timezone(self, event: AstrMessageEvent) -> str | None:
        """从 AstrBot 主配置读取时区设置（兼容全局配置与按会话配置）。"""
        get_config = getattr(self.context, "get_config", None)
        if not callable(get_config):
            return None
        umo = getattr(event, "unified_msg_origin", None)
        for arg in ((umo,) if umo else ()) + ((),):
            try:
                cfg = get_config(*arg) if arg else get_config()
            except Exception:
                continue
            if isinstance(cfg, dict):
                tz = cfg.get("timezone")
                if isinstance(tz, str) and tz.strip():
                    return tz.strip()
        return None

    @staticmethod
    def _trim_guard_key(event: AstrMessageEvent, req: ProviderRequest):
        conversation = getattr(req, "conversation", None)
        cid = (getattr(conversation, "cid", None)
               or getattr(conversation, "conversation_id", None) or "")
        return (str(getattr(event, "unified_msg_origin", "") or ""), str(cid or ""))

    @_agent_done_when_available
    async def on_agent_done(self, event: AstrMessageEvent, run_context, response) -> None:
        """Trim only the final reply's unencrypted draft before it enters history."""
        try:
            settings = self._read_settings()
            if not settings["enable_think_trim"] or not settings["trim_only_on_day_change"]:
                return
            # Error/abort paths can also reach agent-done. Only a normal final
            # assistant response is a new reply; never trim an older assistant.
            if getattr(response, "role", None) != "assistant":
                return
            messages = getattr(run_context, "messages", None)
            if not isinstance(messages, list) or not messages:
                return
            if _get_part(messages[-1], "role") != "assistant":
                return
            trimmed, saved_chars = trim_latest_assistant_thinking(messages)
            if trimmed > 0:
                logger.info(
                    "[EbbinghausCache] final_think_trim trimmed=%d messages, saved_chars=%d",
                    trimmed,
                    saved_chars,
                )
        except Exception as exc:
            logger.warning("[EbbinghausCache] agent-done trim failed: %s", exc)

    @filter.on_llm_request(priority=100)
    async def on_llm_request(
        self, event: AstrMessageEvent, req: ProviderRequest
    ) -> None:
        """请求发送前按艾宾浩斯策略裁剪过期历史，并瘦身图片、思考草稿与超长工具回执。"""
        try:
            contexts = getattr(req, "contexts", None)
            if not isinstance(contexts, list) or not contexts:
                return

            settings = self._read_settings()

            if settings["enable_day_trim"]:
                tz_name = self._resolve_astrbot_timezone(event)
                dropped, remaining = trim_contexts_by_ebbinghaus_days(
                    contexts,
                    keep_days=settings["keep_days"],
                    day_cutoff_hour=settings["day_cutoff_hour"],
                    min_keep_turns=settings["min_keep_turns"],
                    now=resolve_now(tz_name),
                )
                if dropped > 0:
                    logger.info(
                        "[EbbinghausCache] day_trim dropped=%d messages, remaining=%d "
                        "(keep_days=%d, cutoff_hour=%d)",
                        dropped,
                        remaining,
                        settings["keep_days"],
                        settings["day_cutoff_hour"],
                    )

            if settings["enable_image_trim"]:
                trimmed, saved_chars = trim_base64_images(
                    contexts,
                    keep_recent=settings["keep_recent_images"],
                    placeholder_mode=settings["image_placeholder_mode"],
                )
                if trimmed > 0:
                    logger.info(
                        "[EbbinghausCache] image_trim trimmed=%d messages, "
                        "saved_chars=%d",
                        trimmed,
                        saved_chars,
                    )

            history_scope = []
            trim_guard = None
            if settings["trim_only_on_day_change"] and (
                settings["enable_think_trim"] or settings["enable_tool_trim"]
            ):
                tz_name = self._resolve_astrbot_timezone(event)
                now = resolve_now(tz_name)
                scope = previous_days_contexts(
                    contexts,
                    day_cutoff_hour=settings["day_cutoff_hour"],
                    now=now,
                )
                if scope is not None:
                    key = self._trim_guard_key(event, req)
                    current_day = logical_date(now, settings["day_cutoff_hour"])
                    signature = (settings["enable_think_trim"], settings["enable_tool_trim"],
                                 settings["max_tool_result_chars"])
                    guard_value = (current_day, signature)
                    if self._day_scoped_trim_done.get(key) != guard_value:
                        history_scope = scope
                        trim_guard = (key, guard_value)
            elif not settings["trim_only_on_day_change"]:
                # Compatibility switch: reproduce the 0.3.0 whole-history scan.
                history_scope = contexts

            if settings["enable_think_trim"]:
                think_trimmed, think_saved = trim_old_thinking(history_scope)
                if think_trimmed > 0:
                    logger.info(
                        "[EbbinghausCache] think_trim trimmed=%d messages, "
                        "saved_chars=%d",
                        think_trimmed,
                        think_saved,
                    )

            if settings["enable_tool_trim"]:
                tool_trimmed, tool_saved = trim_old_tool_results(
                    history_scope, max_chars=settings["max_tool_result_chars"]
                )
                if tool_trimmed > 0:
                    logger.info(
                        "[EbbinghausCache] tool_trim trimmed=%d messages, "
                        "saved_chars=%d (max_chars=%d)",
                        tool_trimmed,
                        tool_saved,
                        settings["max_tool_result_chars"],
                    )
            if trim_guard is not None:
                key, guard_value = trim_guard
                self._day_scoped_trim_done[key] = guard_value
                # Keys are conversations (the day is the value), but cap one-off
                # sessions too so a long-lived process cannot grow this forever.
                while len(self._day_scoped_trim_done) > 256:
                    self._day_scoped_trim_done.pop(next(iter(self._day_scoped_trim_done)))
        except Exception as exc:
            logger.warning("[EbbinghausCache] hook failed: %s", exc)
