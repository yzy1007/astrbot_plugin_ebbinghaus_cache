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
4. v0.3.2：保护 AstrBot 注入在上下文开头的人格预设对话（`_no_save`），避免按天裁剪
   误删后导致下一轮前缀变化；新增可选的“裁剪前归档”（默认关闭），在删除/降级前
   先把原始消息落盘，归档失败则跳过该类裁剪（fail-closed）。
5. v0.3.3：工具回执改为语义压缩（保留 state/effect/status_summary/prompt_text 等
   关键字段并严格不超过字符预算，按工具分档 800/400/600）；修复跨日轮起点谓词与
   min_keep_turns 按真实用户轮计数；所有裁剪跳过 `_no_save` 保护区；
   `enable_think_trim` 与 `trim_only_on_day_change` 解耦；历史缺时间时每会话每日告警一次。
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
import base64
import copy
import hashlib
import json
import math
import os
import re
from pathlib import Path
from typing import Any, Iterable
import uuid
import zoneinfo

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star, register


PLUGIN_NAME = "astrbot_plugin_ebbinghaus_cache"
PLUGIN_VERSION = "0.3.3"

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
DEFAULT_MAX_TOOL_RESULT_CHARS = 600
# 按工具类型的回执字符预算（max_tool_result_chars 仅作为未列名工具的兜底值）。
TOOL_BUDGET_PHONE_STEP = 800
TOOL_BUDGET_IMAGE = 400
TOOL_BUDGET_LONG_TEXT = 800
_PHONE_STEP_TOOL_TOKENS = ("phone_step", "phone.step")
_IMAGE_TOOL_TOKENS = ("image_edit", "image_generate")
_LONG_TEXT_TOOL_TOKENS = ("watch_video", "bili", "video")
# 预算规则版本：写入跨日裁剪 guard 的 signature，规则变更后同一天也能重新裁剪。
_TOOL_BUDGET_RULES_VERSION = 1

DEFAULT_ENABLE_TRIM_ARCHIVE = False
DEFAULT_ARCHIVE_DIR = ""
DEFAULT_ARCHIVE_IMAGES = True
DEFAULT_ARCHIVE_KEEP_DAYS = 0
ARCHIVE_SCHEMA_VERSION = 1

_TOOL_TRIM_MARKER = "[历史工具回执已精简"
_TOOL_TRIM_JSON_TAG = "ebbinghaus_cache"

_DATETIME_RE = re.compile(
    r"Current datetime:\s*(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2})(?::(\d{2}))?"
)
_TOOL_IMAGE_PREFIX = "[Image from tool "
_PATH_RE = re.compile(r"""path\s*=\s*['"]([^'"]+)['"]""")

_ARCHIVE_IMAGE_NOT_ARCHIVED = "[image not archived]"
_IMAGE_MIME_EXT = {
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/png": "png",
    "image/webp": "webp",
    "image/gif": "gif",
}
_ARCHIVE_DATE_FILE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.jsonl$")
# jsonl 路径 -> (文件 (mtime_ns, size) 签名, 已写 sha256 集合)；跨实例共享去重缓存。
_ARCHIVE_SHA_CACHE: dict[str, tuple[tuple[int, int] | None, set[str]]] = {}


def _get_part(part: Any, key: str, default: Any = None) -> Any:
    """从 dict 或对象里取值，兼容两种形态。"""
    if isinstance(part, dict):
        return part.get(key, default)
    return getattr(part, key, default)


def _is_no_save(item: Any) -> bool:
    """消息或 content part 是否标记为受保护区（_no_save=True，兼容 dict 与对象）。"""
    return _get_part(item, "_no_save") is True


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


_NON_DIALOG_TEXT_PREFIXES = ("Stop output.", "[SYSTEM NOTICE")


def _has_non_dialog_text_prefix(msg: Any) -> bool:
    """消息文本是否以工具回注图片或系统提示等非对话前缀开头。"""
    for text in _extract_text_parts(msg):
        if not text:
            continue
        stripped = text.lstrip()
        if stripped.startswith(_TOOL_IMAGE_PREFIX):
            return True
        if stripped.startswith(_NON_DIALOG_TEXT_PREFIXES):
            return True
    return False


def _is_real_user_turn_start(msg: Any) -> bool:
    """真实用户轮起点（用于跨日切点、day_trim 切分与 min_keep_turns 轮计数）。

    要求 role=user、非 _no_save、非 _turn_continuation，文本不以工具回注图片、
    ``Stop output.`` 或 ``[SYSTEM NOTICE`` 开头，且带可解析的 Current datetime。
    """
    if not isinstance(msg, dict) or msg.get("role") != "user":
        return False
    if msg.get("_no_save") is True:
        return False
    if msg.get("_turn_continuation"):
        return False
    if _has_non_dialog_text_prefix(msg):
        return False
    return extract_message_datetime(msg) is not None


def is_clean_user_turn_start(msg: Any) -> bool:
    """保守的用户轮边界（previous_days_contexts 用于停止跨日边界，时间戳可有可无）。

    排除工具回注图片、_no_save 预设、_turn_continuation 续写，以及以
    ``Stop output.`` / ``[SYSTEM NOTICE`` 开头的非对话文本；保留无时间的普通用户
    正文，使“今天无时间戳的用户消息”不会被误判为昨天（不猜测日期）。
    """
    if not isinstance(msg, dict) or msg.get("role") != "user":
        return False
    if msg.get("_no_save") is True:
        return False
    if msg.get("_turn_continuation"):
        return False
    if _has_non_dialog_text_prefix(msg):
        return False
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


def _is_protected_prefix_message(msg: Any) -> bool:
    """开头连续保护消息：system 提示，或 AstrBot 注入的人格预设对话（_no_save）。"""
    if not isinstance(msg, dict):
        return False
    if msg.get("role") == "system":
        return True
    return msg.get("_no_save") is True


class ArchiveError(Exception):
    """裁剪前归档失败；调用方必须跳过本次裁剪（fail-closed）。"""


def resolve_default_archive_dir() -> Path:
    """默认归档目录：优先 AstrBot 插件数据目录，不可用时回退到 data/plugin_data/...。"""
    try:
        from astrbot.api.star import StarTools

        get_data_dir = getattr(StarTools, "get_data_dir", None)
        if callable(get_data_dir):
            base = get_data_dir(PLUGIN_NAME)
            if base:
                return Path(base) / "archive"
    except Exception:
        pass
    return Path(__file__).resolve().parents[2] / "plugin_data" / PLUGIN_NAME / "archive"


def _to_jsonable(value: Any, _depth: int = 0) -> Any:
    """把消息/部件转成纯 JSON 可序列化的新对象，绝不修改原对象。"""
    if _depth > 32:
        return str(value)
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, dict):
        return {str(k): _to_jsonable(v, _depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_to_jsonable(v, _depth + 1) for v in value]
    if isinstance(value, (bytes, bytearray)):
        return base64.b64encode(bytes(value)).decode("ascii")
    for attr in ("model_dump", "to_dict", "dict"):
        method = getattr(value, attr, None)
        if callable(method):
            try:
                dumped = method()
            except Exception:
                continue
            if dumped is not None and dumped is not value:
                return _to_jsonable(dumped, _depth + 1)
    data = getattr(value, "__dict__", None)
    if isinstance(data, dict):
        return {
            str(k): _to_jsonable(v, _depth + 1)
            for k, v in data.items()
            if not str(k).startswith("_")
        }
    return str(value)


def _canonical_json(value: Any) -> str:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
    )


def _split_data_image_url(url: Any) -> tuple[str, bool, str] | None:
    """拆分 data:image/... URL 为 (mime, 是否 base64, 负载)；非图片 data URL 返回 None。"""
    if not isinstance(url, str) or not url.startswith("data:image/"):
        return None
    header, sep, payload = url.partition(",")
    if not sep:
        return None
    segments = [seg.strip() for seg in header[len("data:"):].split(";")]
    mime = segments[0].lower() if segments else ""
    is_base64 = any(seg.lower() == "base64" for seg in segments[1:])
    return mime, is_base64, payload


def _decode_base64_image(payload: str) -> bytes:
    try:
        return base64.b64decode(payload.strip(), validate=False)
    except Exception as exc:
        raise ArchiveError(f"invalid base64 image data: {exc}") from exc


def _image_ext_for_mime(mime: str) -> str:
    mime = (mime or "").lower()
    ext = _IMAGE_MIME_EXT.get(mime)
    if ext:
        return ext
    subtype = mime.split("/", 1)[1] if "/" in mime else mime
    safe = re.sub(r"[^a-z0-9]", "", subtype.lower())
    return safe[:16] or "bin"


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    tmp_path = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with open(tmp_path, "wb") as fh:
            fh.write(data)
            fh.flush()
        os.replace(tmp_path, path)
    finally:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass


class TrimArchive:
    """裁剪前归档：在修改/删除历史消息前把原始消息追加写入本地 JSONL。

    fail-closed 约定：任何创建目录、写图片、写 JSONL 的失败都会转成 ArchiveError
    抛出；调用方捕获后必须跳过对应裁剪，绝不“归档失败还照删”。归档只读原始消息，
    不修改传入对象；被归档消息中的 base64 图片会解码到 images/ 并替换为相对路径。
    """

    def __init__(
        self,
        archive_dir: str | Path,
        images: bool = True,
        keep_days: int = 0,
        scope: dict | None = None,
        logical_day: date | None = None,
    ) -> None:
        self.archive_dir = Path(archive_dir)
        self.images = bool(images)
        try:
            self.keep_days = max(0, int(keep_days or 0))
        except (TypeError, ValueError):
            self.keep_days = 0
        self.scope = _to_jsonable(scope) if isinstance(scope, dict) else {}
        if isinstance(logical_day, datetime):
            logical_day = logical_day.date()
        self.logical_day = logical_day if isinstance(logical_day, date) else date.today()

    @staticmethod
    def _is_no_save(message: Any) -> bool:
        if isinstance(message, dict):
            return message.get("_no_save") is True
        return getattr(message, "_no_save", False) is True

    @property
    def jsonl_path(self) -> Path:
        return self.archive_dir / f"{self.logical_day.isoformat()}.jsonl"

    def capture(self, message: Any, reason: str) -> bool:
        """归档一条原始消息；写入成功返回 True，跳过/去重返回 False。

        抛出 ArchiveError 表示归档失败，调用方不得继续裁剪。
        """
        if self._is_no_save(message):
            return False

        pure = _to_jsonable(message)
        if not isinstance(pure, dict):
            pure = {"value": pure}
        try:
            sha = hashlib.sha256(_canonical_json(pure).encode("utf-8")).hexdigest()
        except Exception as exc:
            raise ArchiveError(f"cannot canonicalize message: {exc}") from exc

        jsonl_path = self.jsonl_path
        key = str(jsonl_path)
        written = self._load_written_shas(jsonl_path, key)
        if sha in written:
            return False

        archives = pure
        images_info = self._archive_images_in_message(archives)
        row = {
            "schema": ARCHIVE_SCHEMA_VERSION,
            "archived_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "logical_date": self.logical_day.isoformat(),
            "reason": str(reason),
            "scope": self.scope,
            "sha256": sha,
            "message": archives,
            "images": images_info,
        }
        try:
            line = json.dumps(row, ensure_ascii=False, separators=(",", ":"))
        except Exception as exc:
            raise ArchiveError(f"cannot serialize archive row: {exc}") from exc
        try:
            self.archive_dir.mkdir(parents=True, exist_ok=True)
            with open(jsonl_path, "a", encoding="utf-8", newline="\n") as fh:
                fh.write(line + "\n")
                fh.flush()
                os.fsync(fh.fileno())
        except Exception as exc:
            raise ArchiveError(
                f"cannot append archive file {jsonl_path.name}: {exc}"
            ) from exc

        written.add(sha)
        try:
            stat = jsonl_path.stat()
            new_sig: tuple[int, int] | None = (stat.st_mtime_ns, stat.st_size)
        except OSError:
            new_sig = None
        _ARCHIVE_SHA_CACHE[key] = (new_sig, written)
        logger.info(
            "[EbbinghausCache] trim_archive wrote reason=%s role=%s sha=%s images=%d",
            reason,
            str(archives.get("role", "") or "-"),
            sha[:12],
            len(images_info),
        )
        if self.keep_days > 0:
            self._cleanup_old_archives()
        return True

    def _load_written_shas(self, jsonl_path: Path, key: str) -> set[str]:
        sig: tuple[int, int] | None = None
        try:
            if jsonl_path.exists():
                stat = jsonl_path.stat()
                sig = (stat.st_mtime_ns, stat.st_size)
        except OSError as exc:
            raise ArchiveError(
                f"cannot stat archive file {jsonl_path.name}: {exc}"
            ) from exc
        cached = _ARCHIVE_SHA_CACHE.get(key)
        if cached is not None and cached[0] == sig:
            return cached[1]
        shas: set[str] = set()
        if sig is not None:
            try:
                with open(jsonl_path, "r", encoding="utf-8") as fh:
                    for line in fh:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            row = json.loads(line)
                        except Exception:
                            continue
                        sha = row.get("sha256") if isinstance(row, dict) else None
                        if isinstance(sha, str) and sha:
                            shas.add(sha)
            except OSError as exc:
                raise ArchiveError(
                    f"cannot read archive file {jsonl_path.name}: {exc}"
                ) from exc
        _ARCHIVE_SHA_CACHE[key] = (sig, shas)
        return shas

    def _archive_images_in_message(self, message: dict) -> list[dict]:
        info: list[dict] = []
        content = message.get("content")
        if not isinstance(content, list):
            return info
        for part_index, part in enumerate(content):
            if not isinstance(part, dict) or part.get("type") != "image_url":
                continue
            url_obj = part.get("image_url")
            if isinstance(url_obj, dict):
                container, field = url_obj, "url"
            elif isinstance(url_obj, str):
                container, field = part, "image_url"
            else:
                continue
            parsed = _split_data_image_url(container.get(field))
            if parsed is None:
                continue
            mime, is_base64, payload = parsed
            if not is_base64:
                continue
            if not self.images:
                container[field] = _ARCHIVE_IMAGE_NOT_ARCHIVED
                continue
            raw = _decode_base64_image(payload)
            ext = _image_ext_for_mime(mime)
            digest = hashlib.sha256(raw).hexdigest()
            rel_path = f"images/{digest}.{ext}"
            image_path = self.archive_dir / "images" / f"{digest}.{ext}"
            self._write_image(image_path, raw)
            container[field] = rel_path
            info.append(
                {
                    "part_index": part_index,
                    "sha256": digest,
                    "mime": mime,
                    "ext": ext,
                    "path": rel_path,
                }
            )
        return info

    def _write_image(self, path: Path, raw: bytes) -> None:
        try:
            if path.exists():
                return
            path.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write_bytes(path, raw)
        except Exception as exc:
            raise ArchiveError(f"cannot write archive image {path.name}: {exc}") from exc

    def _cleanup_old_archives(self) -> None:
        """按 archive_keep_days 清理过期 JSONL 与不再被引用的图片；失败只告警。"""
        try:
            cutoff_day = self.logical_day - timedelta(days=self.keep_days)
            if not self.archive_dir.exists():
                return
            referenced: set[str] = set()
            for entry in list(self.archive_dir.iterdir()):
                if not entry.is_file():
                    continue
                match = _ARCHIVE_DATE_FILE_RE.match(entry.name)
                if not match:
                    continue
                try:
                    file_day = date.fromisoformat(match.group(1))
                except ValueError:
                    continue
                if file_day < cutoff_day:
                    try:
                        entry.unlink()
                        _ARCHIVE_SHA_CACHE.pop(str(entry), None)
                    except OSError as exc:
                        logger.warning(
                            "[EbbinghausCache] trim_archive cleanup remove failed: file=%s error=%s",
                            entry.name,
                            exc,
                        )
                    continue
                refs = self._referenced_images(entry)
                if refs is None:
                    # 读不清已有归档时保守跳过图片清理，避免误删仍被引用的图片。
                    return
                referenced.update(refs)
            images_dir = self.archive_dir / "images"
            if not images_dir.is_dir():
                return
            for image_file in list(images_dir.iterdir()):
                if not image_file.is_file() or image_file.name in referenced:
                    continue
                try:
                    image_file.unlink()
                except OSError as exc:
                    logger.warning(
                        "[EbbinghausCache] trim_archive cleanup remove failed: file=%s error=%s",
                        image_file.name,
                        exc,
                    )
        except Exception as exc:
            logger.warning("[EbbinghausCache] trim_archive cleanup failed: %s", exc)

    @staticmethod
    def _referenced_images(jsonl_path: Path) -> set[str] | None:
        refs: set[str] = set()
        try:
            with open(jsonl_path, "r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        row = json.loads(line)
                    except Exception:
                        continue
                    if not isinstance(row, dict):
                        continue
                    for item in row.get("images") or []:
                        if isinstance(item, dict):
                            rel = item.get("path")
                            if isinstance(rel, str) and rel:
                                refs.add(Path(rel).name)
        except OSError:
            return None
        return refs


def trim_contexts_by_ebbinghaus_days(
    contexts: list,
    keep_days: int = DEFAULT_KEEP_DAYS,
    day_cutoff_hour: int = DEFAULT_DAY_CUTOFF_HOUR,
    min_keep_turns: int = DEFAULT_MIN_KEEP_TURNS,
    now: datetime | None = None,
    archive: Any = None,
) -> tuple[int, int]:
    """按艾宾浩斯自然天窗口批量裁剪过期历史。

    开头连续的保护消息（role=='system'，或 AstrBot 注入的人格预设对话 `_no_save`）
    始终保留；切分点只落在“真实用户轮起点”（带可解析时间、非续写/非注入）上：
    - 保底 `min_keep_turns` 按真实带时间戳的用户轮数计算（不再用消息条数估算）；
    - 若剩余真实轮数不足保底，则把切点回退到最近的第 min_keep_turns 个真实用户轮；
    - 总真实轮数不超过保底、或无法确定任何真实起点时完全不裁剪；
    - 切点前一条若是 role=='tool'（异常的工具组中间）则放弃本次裁剪，保证零孤儿。
    传入 archive 时，删除前先逐条归档将被删除的原始消息；归档失败抛 ArchiveError
    且不修改 contexts。

    Returns:
        (丢弃的消息条数, 剩余消息条数)
    """
    if not isinstance(contexts, list) or not contexts or int(keep_days) < 1:
        return 0, 0

    first_non_system = 0
    for msg in contexts:
        if _is_protected_prefix_message(msg):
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

    real_starts: list[tuple[int, date]] = []
    for idx in range(first_non_system, len(contexts)):
        msg = contexts[idx]
        if not _is_real_user_turn_start(msg):
            continue
        dt = extract_message_datetime(msg)
        if dt is not None:
            real_starts.append((idx, logical_date(dt, cutoff_hour)))

    if not real_starts:
        return 0, 0
    if not any(ldate < cutoff_logical for _, ldate in real_starts):
        return 0, 0

    cut_idx = next(
        (idx for idx, ldate in real_starts if ldate >= cutoff_logical),
        len(contexts),
    )

    keep_turns = max(0, int(min_keep_turns))
    remaining_turns = sum(1 for idx, _ldate in real_starts if idx >= cut_idx)
    if keep_turns > 0 and remaining_turns < keep_turns:
        if len(real_starts) <= keep_turns:
            cut_idx = first_non_system
        else:
            cut_idx = real_starts[len(real_starts) - keep_turns][0]

    if cut_idx <= first_non_system or cut_idx >= len(contexts):
        return 0, 0
    if not _is_real_user_turn_start(contexts[cut_idx]):
        return 0, 0
    if _get_part(contexts[cut_idx - 1], "role") == "tool":
        return 0, 0

    if archive is not None:
        for msg in contexts[first_non_system:cut_idx]:
            archive.capture(msg, "day_trim")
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
        if _is_no_save(part):
            continue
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
    archive: Any = None,
) -> tuple[int, int]:
    """将历史中除最近 keep_recent 张外的 base64 图片降级为文字。

    传入 archive 时先归档所有将被改写的原始消息；归档失败抛 ArchiveError 且
    不修改 contexts。

    Returns:
        (处理的消息条数, 省下的字符数)
    """
    if not isinstance(contexts, list) or not contexts:
        return 0, 0

    occurrences: list[tuple[int, int]] = []
    for msg_index, msg in enumerate(contexts):
        if _is_no_save(msg):
            continue
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for part_index, part in enumerate(content):
            if _is_no_save(part):
                continue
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

    if archive is not None:
        for msg_index in by_message:
            archive.capture(contexts[msg_index], "image_trim")

    mode = "fixed" if placeholder_mode == "fixed" else "path"
    total_saved = 0
    for msg_index, part_indexes in by_message.items():
        total_saved += _strip_base64_from_message(
            contexts[msg_index], placeholder_mode=mode, part_indexes=part_indexes)
    return len(by_message), total_saved


def trim_old_thinking(
    contexts: list, archive: Any = None, reason: str = "think_trim"
) -> tuple[int, int]:
    """清空已结束历史轮次中的思考草稿（think / reasoning_content），保留空字段兼容推理模型。

    说明：
    - on_llm_request 的跨日模式只传入当前逻辑日之前的 assistant 消息；
      on_agent_done 只传入刚完成的最终 assistant 回复，避免改写其他旧前缀。
    - 保留 think="" 而不是删除节点，确保 DeepSeek V4 / MiMo 等要求历史消息保留
      reasoning_content 键的模型仍收到合法的空字段，不会触发 400。
    - 若某条 think 带加密签名（encrypted 非空，如部分 Claude/Gemini 思维签名），
      自动跳过以免破坏签名校验。
    - `_no_save` 消息与 content 中 `_no_save` 为 True 的 part 一律跳过（与归档保护区一致）。
    - 传入 archive 时先归档所有将被清空的消息；归档失败抛 ArchiveError 且不清空任何消息。

    Returns:
        (清理的消息条数, 省下的字符数)
    """
    if not isinstance(contexts, list) or not contexts:
        return 0, 0

    # 第一阶段：只读扫描，确定会被清空的字段，不修改消息。
    targets: list[tuple[Any, list[tuple[Any, str]], int]] = []
    for msg in contexts:
        if _get_part(msg, "role") != "assistant":
            continue
        if _is_no_save(msg):
            continue

        msg_saved = 0
        fields: list[tuple[Any, str]] = []

        # 形态 A：content 列表中的 ThinkPart（AstrBot 标准结构）
        content = _get_part(msg, "content")
        if isinstance(content, list):
            for part in content:
                if _get_part(part, "type") != "think":
                    continue
                if _is_no_save(part):
                    continue
                encrypted = _get_part(part, "encrypted")
                if isinstance(encrypted, str) and encrypted.strip():
                    continue
                think_text = _get_part(part, "think", "")
                if isinstance(think_text, str) and think_text:
                    msg_saved += len(think_text)
                    fields.append((part, "think"))

        # 形态 B：顶层 reasoning_content 字符串（部分 OpenAI 兼容历史结构）
        rc = _get_part(msg, "reasoning_content")
        if isinstance(rc, str) and rc:
            msg_saved += len(rc)
            fields.append((msg, "reasoning_content"))

        if msg_saved > 0:
            targets.append((msg, fields, msg_saved))

    if archive is not None:
        for msg, _fields, _saved in targets:
            archive.capture(msg, reason)

    # 第二阶段：全部归档成功后再清空。
    trimmed_msgs = 0
    saved_chars = 0
    for _msg, fields, msg_saved in targets:
        for container, field in fields:
            if isinstance(container, dict):
                container[field] = ""
            else:
                setattr(container, field, "")
        trimmed_msgs += 1
        saved_chars += msg_saved

    return trimmed_msgs, saved_chars


# ---------------------------------------------------------------------------
# 工具回执语义压缩：字段白名单、字段封顶与字符预算
# ---------------------------------------------------------------------------
# 单字段默认封顶长度（含末尾省略号）。
FIELD_CAPS: dict[str, int] = {
    "prompt_text": 600,
    "audio_transcript": 400,
    "status_summary": 280,
    "next_step": 300,
    "reason": 400,
    "detail": 200,
    "message": 400,
    "text": 600,
    "summary": 400,
    "excerpt": 240,
    "notice": 220,
    "goal": 400,
    "error": 300,
    "content": 400,
    "canonical_summary": 300,
    "evidence_preview": 200,
    "final_response_instruction": 400,
    "source_ref": 120,
    "message_at_local": 40,
    "path": 400,
    "tool": 120,
}
GENERIC_FIELD_CAP = 180

# 极端预算下字段可缩到的下限。
_MIN_FIELD_CAPS: dict[str, int] = {
    "prompt_text": 80,
    "audio_transcript": 80,
    "status_summary": 60,
    "reason": 60,
    "next_step": 50,
    "detail": 30,
    "text": 60,
    "summary": 60,
    "excerpt": 40,
    "notice": 50,
    "goal": 60,
    "error": 60,
    "content": 60,
    "final_response_instruction": 80,
}
GENERIC_MIN_FIELD_CAP = 24

# 明确的超大噪声键：任意层级都剔除。
NOISE_KEYS = frozenset({
    "elements", "nodes", "ui_tree", "tree", "raw", "_images", "screenshot_base64",
    "image_base64", "base64", "b64", "images", "image_urls", "screenshot",
    "screenshot_data", "data_url", "source_version", "source_key", "content_hash",
    "sha256", "binding", "schema", "profile", "progress", "context_cursors",
    "recorded_at", "time_basis", "excerpt_offset", "excerpt_end",
    "next_excerpt_offset", "excerpt_truncated", "capture_truncated", "speaker_id",
    "message_at", "reference_inputs", "reference_assets", "artifacts",
    "memory_ref", "key_facts_with_refs", "routine_check_notes", "owner_bot_id",
    "persona_id", "canonical_key", "session_id", "group_id", "memory_reason",
    "mention_policy", "mentionability_score", "relationship_phase", "decay_mode",
    "active_dimensions", "persona_weights", "mention_feedback", "source_plugin",
    "import_batch_id", "reinforcement_score", "injection_count", "last_injected_at",
    "time_range", "_trimmed", "_orig_chars",
})

TOP_FIELDS = frozenset({
    # 判定 / 状态相关字段
    "state", "effect", "ok", "code", "status", "success", "reason", "error",
    "retry_disposition", "next_step", "status_summary", "action", "detail",
    "finished", "done",
    # 主要内容字段
    "result", "summary", "message", "text", "prompt_text", "audio_state",
    "audio_transcript", "path", "package", "activity", "step", "observation",
    "checkpoint", "budget", "sources", "items", "memories", "goal", "question",
    "memory_id", "review_status", "durability", "validity_status", "delivered",
    "delivered_image_count", "image_count", "delivery_mode", "artifact_ids",
    "excerpt", "speaker_role", "message_at_local", "source_ref", "operation",
    "kind", "revision", "replayed", "scheduling", "delivery", "adopted",
    "limit", "turn_steps", "width", "height", "observed", "screen_changed",
    "screenshot_attached", "stable", "ui_dump_degraded", "max_steps",
    "starts_at", "object_id", "task_id", "operation_id", "invocation_id",
    "receipt_ref", "payload", "error_code", "warning", "hint",
})

# 优先级：0=判定关键，1=主要结果，2=辅助元数据，
# 3=其余字段（预算紧张时最先丢弃）。
P0_FIELDS = frozenset({
    "state", "effect", "ok", "code", "status", "success", "reason", "error",
    "retry_disposition", "next_step", "status_summary", "action", "detail",
    "finished", "done",
})
P1_FIELDS = frozenset({
    "result", "summary", "message", "text", "prompt_text", "audio_state",
    "audio_transcript", "path", "package", "activity", "step", "observation",
    "checkpoint", "budget", "sources", "items", "memories", "goal", "question",
    "excerpt", "speaker_role", "message_at_local", "source_ref",
})
P2_FIELDS = frozenset({
    "memory_id", "review_status", "durability", "validity_status", "delivered",
    "delivered_image_count", "image_count", "delivery_mode", "artifact_ids",
    "width", "height", "observed", "screen_changed", "screenshot_attached",
    "stable", "ui_dump_degraded", "revision", "replayed", "scheduling",
    "delivery", "adopted", "operation", "kind", "limit", "turn_steps",
    "_image_path",
})
MARKER_FIELDS = frozenset({"_trimmed_by", "_orig_chars"})

OBS_ORDER = (
    "prompt_text", "audio_state", "audio_transcript", "step", "screen_changed",
    "screenshot_attached", "stable", "observed", "width", "height",
    "ui_dump_degraded", "activity", "package",
)
OBS_FIELDS = frozenset(OBS_ORDER)
BUDGET_ORDER = ("limit", "turn_steps")
CHECKPOINT_ORDER = ("step", "limit", "notice")
PAYLOAD_ORDER = (
    "action", "goal", "state", "task_id", "object_id", "operation_id",
    "delivery", "replayed", "revision", "scheduling", "max_steps", "starts_at",
    "kind", "items", "result", "retrieval", "sources", "status", "error", "ok",
    "hint", "next_step", "reason", "code", "effect", "captured",
    "answer_available", "final_response_instruction", "native",
)
RESULT_ORDER = (
    "ok", "status", "state", "error", "sources", "memories", "usage", "query",
    "hint", "page", "next_cursor", "coverage", "final_response_instruction",
    "captured", "answer_available", "delivery", "replayed", "task_id", "goal",
    "max_steps", "starts_at", "items", "review", "effect", "code", "reason",
)
RETRIEVAL_ORDER = (
    "complete", "eligible", "embedded", "fallback_reason", "mode", "ranking",
)
SOURCE_ORDER = ("excerpt", "speaker_role", "message_at_local", "source_ref", "source_kind")
MEMORY_ORDER = (
    "content", "canonical_summary", "summary", "text", "excerpt", "memory_type",
    "durability", "validity_status", "score", "created_at_local",
    "message_at_local", "speaker_role", "source_ref", "tags", "topics",
)
ITEM_ORDER = ("review", "kind", "revision")
KEEP_EMPTY = frozenset({"sources", "items", "memories"})

_METRIC_KEY_RE = re.compile(
    r"(?:^|_)(?:count|total|size|width|height|limit|step|revision|turn_steps|"
    r"x|y|progress|duration|elapsed|score|confidence|importance|salience|"
    r"adopted|delivered|observed|stable|ms|timestamp)$",
    re.IGNORECASE,
)
_TIME_KEY_RE = re.compile(r"(?:_at|_local|_time|time|timestamp)$", re.IGNORECASE)

_IMAGE_PREFIX_RE = re.compile(
    r"""Image returned and cached at path=['"][^'"]+['"]\.?\s*""", re.IGNORECASE)
_FENCE_RE = re.compile(r"```[ \t]*(?:json)?[ \t]*\r?\n?(.*?)```", re.DOTALL | re.IGNORECASE)
_ESCAPE_END_RE = re.compile(r"\\u[0-9a-fA-F]{0,3}$|\\$")
_ESCAPE_FULL_RE = re.compile(r"\\u[0-9a-fA-F]{4}")
_KEY_LINE_RE = re.compile(
    r"(成功|失败|错误|异常|拒绝|超时|结果|完成|已发|已登|已丢|已换|已打|已挖|"
    r"打死|名字|位置|血量|饥饿|在线|库存|state|status|reason|result|error|fail|"
    r"success|done|finished|timeout|exception|path\s*=)",
    re.IGNORECASE,
)
_NODE_LINE_RE = re.compile(r"^\s*\[\d+\]")


def _set_part(part: Any, key: str, value: Any) -> None:
    if isinstance(part, dict):
        part[key] = value
    else:
        setattr(part, key, value)


def _clean_scalar(value: Any) -> Any:
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def _is_noise_key(key: str) -> bool:
    if key in NOISE_KEYS:
        return True
    lower = key.lower()
    return lower in ("elements", "nodes", "ui_tree", "tree", "raw", "_images",
                     "screenshot_base64", "image_base64", "base64", "b64")


def _field_cap(key: str) -> int:
    return FIELD_CAPS.get(key, GENERIC_FIELD_CAP)


def _min_field_cap(key: str) -> int:
    return _MIN_FIELD_CAPS.get(key, GENERIC_MIN_FIELD_CAP)


def _clip(text: str, cap: int) -> str:
    """头部截断并保留单个省略号，总长不超过 cap。"""
    if cap <= 0:
        return ""
    if len(text) <= cap:
        return text
    if cap == 1:
        return "…"
    return text[: cap - 1] + "…"


def _clip_middle(text: str, cap: int) -> str:
    """保留头尾、中间省略的截断（用于音频转写等长文本）。"""
    if cap <= 0:
        return ""
    if len(text) <= cap:
        return text
    if cap < 8:
        return _clip(text, cap)
    head = (cap - 1) * 7 // 10
    tail = cap - 1 - head
    return text[:head] + "…" + (text[-tail:] if tail else "")


def _clip_prompt_text(text: str, cap: int) -> str:
    """精简手机 UI 节点文本：保留表头，优先保留“可点”节点，再补只读节点。"""
    if cap <= 0:
        return ""
    if len(text) <= cap:
        return text
    if cap < 80:
        return _clip(text, cap)
    lines = text.splitlines()
    first_node = len(lines)
    for i, line in enumerate(lines):
        if _NODE_LINE_RE.match(line):
            first_node = i
            break
    header_lines = [ln for ln in lines[:first_node] if ln.strip()]
    header = "\n".join(header_lines)
    if len(header) > cap // 3:
        header = _clip(header, cap // 3)
    node_lines = [ln for ln in lines[first_node:] if ln.strip()]
    clickable = [ln for ln in node_lines if "可点" in ln]
    readonly = [ln for ln in node_lines if "可点" not in ln]
    chosen: list[str] = []
    used = len(header)
    for group in (clickable, readonly):
        for line in group:
            add = len(line) + (1 if (used > 0 and (chosen or header)) else 0)
            if used + add <= cap - 1:
                chosen.append(line)
                used += add
    if not chosen and not header:
        return _clip(text, cap)
    out = ("\n".join([header] + chosen)) if header else "\n".join(chosen)
    if len(out) > cap - 1:
        out = out[: cap - 1]
    return out + "…"


def _clip_field(key: str, text: str, cap: int | None = None) -> str:
    cap = _field_cap(key) if cap is None else cap
    if key == "prompt_text":
        return _clip_prompt_text(text, cap)
    if key == "audio_transcript":
        return _clip_middle(text, cap)
    return _clip(text, cap)


def _serialize(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def _best_json_in(text: str) -> tuple[int, int, Any] | None:
    """返回文本中最大的合法 JSON 对象/数组区间 (start, end, value)。"""
    best: tuple[int, int, Any] | None = None
    decoder = json.JSONDecoder()
    count = 0
    for match in re.finditer(r"[{\[]", text):
        count += 1
        if count > 600:
            break
        try:
            value, end = decoder.raw_decode(text, match.start())
        except Exception:
            continue
        if not isinstance(value, (dict, list)):
            continue
        if best is None or (end - match.start()) > (best[1] - best[0]):
            best = (match.start(), end, value)
    return best


def _find_json_span(text: str) -> tuple[int, int, Any] | None:
    """查找 JSON 区间，优先使用 json 代码块中的内容。"""
    fenced_best: tuple[int, int, Any] | None = None
    for fm in _FENCE_RE.finditer(text):
        inner = fm.group(1)
        found = _best_json_in(inner)
        if found is None:
            continue
        start = fm.start(1) + found[0]
        end = fm.start(1) + found[1]
        if fenced_best is None or (end - start) > (fenced_best[1] - fenced_best[0]):
            fenced_best = (start, end, found[2])
    if fenced_best is not None:
        return fenced_best
    return _best_json_in(text)


def _clean_wrapper(text: str) -> str:
    text = text.strip()
    if not text:
        return ""
    text = re.sub(r"```[ \t]*(?:json)?", "", text, flags=re.IGNORECASE)
    return text.strip()


def _extract_image_path(text: str) -> str | None:
    m = _PATH_RE.search(text)
    return m.group(1) if m else None


def _project_scalar(key: str, value: Any) -> Any:
    value = _clean_scalar(value)
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        if not value:
            return None
        return _clip_field(key, value)
    return None


def _put(out: dict, key: str, value: Any) -> None:
    if value is None:
        return
    if isinstance(value, str) and not value:
        return
    if isinstance(value, (list, dict)) and not value and key not in KEEP_EMPTY:
        return
    out[key] = value


def _project_observation(value: Any) -> Any:
    if not isinstance(value, dict):
        if isinstance(value, str):
            return _clip_field("observation", value)
        return None
    out: dict[str, Any] = {}
    for key in OBS_ORDER:
        if key in value and key not in NOISE_KEYS:
            _put(out, key, _project_field(key, value[key]))
    return out or None


def _project_sources(value: Any) -> Any:
    if not isinstance(value, list):
        return None
    out = []
    for item in value[:8]:
        if isinstance(item, dict):
            simp: dict[str, Any] = {}
            for key in SOURCE_ORDER:
                if key in item and item[key] not in (None, ""):
                    _put(simp, key, _project_scalar(key, item[key]))
            if simp:
                out.append(simp)
        elif isinstance(item, str):
            out.append(_clip(item, 160))
    return out


def _project_memories(value: Any) -> Any:
    if not isinstance(value, list):
        return None
    out = []
    for item in value[:4]:
        if isinstance(item, dict):
            simp: dict[str, Any] = {}
            for key in MEMORY_ORDER:
                if key in item and item[key] not in (None, "", [], {}):
                    if key in ("tags", "topics") and isinstance(item[key], list):
                        _put(simp, key, [_clip(str(x), 24) for x in item[key][:6]])
                    else:
                        _put(simp, key, _project_scalar(key, item[key]))
            if simp:
                out.append(simp)
        elif isinstance(item, str):
            out.append(_clip(item, 160))
    return out


def _project_review(value: Any) -> Any:
    if not isinstance(value, dict):
        return None
    out: dict[str, Any] = {}
    for key in ("reason", "state"):
        if key in value:
            _put(out, key, _project_scalar(key, value[key]))
    return out or None


def _project_items(value: Any) -> Any:
    if not isinstance(value, list):
        return None
    out = []
    for item in value[:4]:
        if isinstance(item, dict):
            simp: dict[str, Any] = {}
            if "review" in item:
                _put(simp, "review", _project_review(item["review"]))
            for key in ("kind", "revision"):
                if key in item:
                    _put(simp, key, _project_scalar(key, item[key]))
            if simp:
                out.append(simp)
        elif isinstance(item, str):
            out.append(_clip(item, 120))
    return out


def _project_retrieval(value: Any) -> Any:
    if not isinstance(value, dict):
        return None
    out: dict[str, Any] = {}
    for key in RETRIEVAL_ORDER:
        if key in value and key not in NOISE_KEYS:
            val = _clean_scalar(value[key])
            if isinstance(val, str):
                _put(out, key, _clip_field(key, val))
            elif isinstance(val, (int, float, bool)) or val is None:
                if val is not None:
                    out[key] = val
    return out or None


def _project_result(value: Any) -> Any:
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.startswith(("{", "[")):
            try:
                value = json.loads(stripped)
            except Exception:
                return _clip_field("result", stripped)
        else:
            return _clip_field("result", stripped)
    if isinstance(value, list):
        # 数组结果很少见；保留简化后的元素而不是直接丢弃。
        return _project_items(value)
    if not isinstance(value, dict):
        return None
    out: dict[str, Any] = {}
    for key in RESULT_ORDER:
        if key in value and key not in NOISE_KEYS:
            _put(out, key, _project_field(key, value[key]))
    return out or None


def _project_payload(value: Any) -> Any:
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.startswith(("{", "[")):
            try:
                value = json.loads(stripped)
            except Exception:
                return _clip_field("payload", stripped)
        else:
            return _clip_field("payload", stripped)
    if not isinstance(value, dict):
        return None
    out: dict[str, Any] = {}
    for key in PAYLOAD_ORDER:
        if key in value and key not in NOISE_KEYS:
            _put(out, key, _project_field(key, value[key]))
    return out or None


def _project_field(key: str, value: Any) -> Any:
    if value is None or _is_noise_key(key):
        return None
    if key == "observation":
        return _project_observation(value)
    if key == "payload":
        return _project_payload(value)
    if key == "native":
        if isinstance(value, dict):
            out_native: dict[str, Any] = {}
            if "result" in value:
                _put(out_native, "result", _project_result(value["result"]))
            return out_native or None
        return None
    if key == "result":
        return _project_result(value)
    if key == "sources":
        return _project_sources(value)
    if key == "memories":
        return _project_memories(value)
    if key == "items":
        return _project_items(value)
    if key == "review":
        return _project_review(value)
    if key == "retrieval":
        return _project_retrieval(value)
    if key == "checkpoint":
        if not isinstance(value, dict):
            return None
        out: dict[str, Any] = {}
        for k in CHECKPOINT_ORDER:
            if k in value:
                _put(out, k, _project_scalar(k, value[k]))
        return out or None
    if key == "budget":
        if not isinstance(value, dict):
            return None
        out = {}
        for k in BUDGET_ORDER:
            if k in value:
                _put(out, k, _project_scalar(k, value[k]))
        return out or None
    if key == "artifact_ids":
        if isinstance(value, list):
            return [_clip(str(x), 80) for x in value[:4]]
        if isinstance(value, str):
            return _clip(value, 200)
        return None
    if key in ("tags", "topics"):
        if isinstance(value, list):
            return [_clip(str(x), 24) for x in value[:6]]
        if isinstance(value, str):
            return _clip(value, 120)
        return None
    if isinstance(value, (dict, list)):
        # 未知容器直接丢弃：噪声数组/嵌套树/大 payload 是真实回执膨胀的主因。
        return None
    return _project_scalar(key, value)


def _project_top(obj: dict, tool_name: str | None) -> dict:
    kind = _tool_kind(tool_name)
    out: dict[str, Any] = {}
    for key, value in obj.items():
        if key in MARKER_FIELDS or _is_noise_key(key):
            continue
        if key == "payload":
            if kind == "image":
                continue  # top-level state/status_summary/artifact_ids suffice
            _put(out, key, _project_payload(value))
            continue
        if key in ("invocation_id", "receipt_ref") and kind == "image":
            continue  # redundant 64+ char ids on image receipts
        if key in TOP_FIELDS:
            _put(out, key, _project_field(key, value))
            continue
        if isinstance(value, (int, float, bool)) and _METRIC_KEY_RE.search(key):
            _put(out, key, _clean_scalar(value))
            continue
        if isinstance(value, str) and _TIME_KEY_RE.search(key):
            _put(out, key, _clip(value, 40))
            continue
    return out


def _tool_kind(tool_name: str | None) -> str:
    if not tool_name:
        return ""
    tool_name = str(tool_name)
    name = tool_name.lower()
    if "phone" in name or "手机" in tool_name:
        return "phone"
    if "image" in name or "draw" in name or "生图" in tool_name:
        return "image"
    if "memory" in name or "remember" in name or "recall" in name:
        return "memory"
    if "reaction" in name:
        return "reaction"
    if ("agenda" in name or "task" in name or "camera" in name or "watch" in name
            or "video" in name or "qzone" in name or "bili" in name):
        return "task"
    return ""


def _top_priority(key: str) -> int:
    if key in MARKER_FIELDS:
        return -1
    if key in P0_FIELDS:
        return 0
    if key in P1_FIELDS:
        return 1
    if key in P2_FIELDS:
        return 2
    return 3


def _field_priority_for_slot(keyname: str, path: tuple) -> int:
    if path:
        top = path[0]
        if isinstance(top, str):
            return _top_priority(top)
    return _top_priority(keyname)


def _string_slots(obj: Any, path: tuple = ()) -> Iterable[tuple[Any, Any, str, tuple]]:
    """遍历 JSON 树中的每个字符串，产出 (容器, 键, 字段名, 路径)。"""
    if isinstance(obj, dict):
        for key, value in obj.items():
            if key in MARKER_FIELDS:
                continue
            if isinstance(value, str):
                yield obj, key, str(key), path
            elif isinstance(value, (dict, list)):
                yield from _string_slots(value, path + (key,))
    elif isinstance(obj, list):
        for index, value in enumerate(obj):
            if isinstance(value, str):
                name = path[-1] if path and isinstance(path[-1], str) else ""
                yield obj, index, str(name), path
            elif isinstance(value, (dict, list)):
                yield from _string_slots(value, path + (index,))


def _list_slots(obj: Any, path: tuple = ()) -> Iterable[tuple[Any, Any, list, str, tuple]]:
    """遍历 JSON 树中的每个列表，产出 (容器, 键, 列表, 字段名, 路径)。"""
    if isinstance(obj, dict):
        for key, value in obj.items():
            if isinstance(value, list):
                yield obj, key, value, str(key), path
                # 字典列表内部还可能嵌套列表
                for index, item in enumerate(value):
                    if isinstance(item, (dict, list)):
                        yield from _list_slots(item, path + (key, index))
            elif isinstance(value, dict):
                yield from _list_slots(value, path + (key,))
    elif isinstance(obj, list):
        for index, value in enumerate(obj):
            if isinstance(value, list):
                yield obj, index, value, str(path[-1]) if path else "", path
            elif isinstance(value, dict):
                yield from _list_slots(value, path + (index,))


def _trim_lists(out: dict, limit: int) -> bool:
    """从列表尾部截短（sources/memories/items 等），每个列表至少保留一项。"""
    for _ in range(120):
        if len(_serialize(out)) <= limit:
            return True
        candidates = []
        for container, key, values, keyname, path in _list_slots(out):
            if len(values) <= 1:
                continue
            candidates.append((len(_serialize(values)), _field_priority_for_slot(keyname, path),
                               container, key, values))
        if not candidates:
            return False
        candidates.sort(key=lambda c: (-c[0], c[1]))
        _slen, _prio, container, key, values = candidates[0]
        values.pop()
    return len(_serialize(out)) <= limit


def _shrink_strings(out: dict, limit: int) -> bool:
    """截短最长的字符串值，直到 JSON 装入预算或所有字段到达下限。"""
    for _ in range(240):
        total = len(_serialize(out))
        if total <= limit:
            return True
        overflow = total - limit
        candidates = []
        for container, key, keyname, path in _string_slots(out):
            value = container[key]
            if len(value) <= _min_field_cap(keyname):
                continue
            slen = len(_serialize(value)) - 2
            candidates.append((slen, _field_priority_for_slot(keyname, path),
                               container, key, keyname, value))
        if not candidates:
            return False
        candidates.sort(key=lambda c: (-c[0], c[1]))
        _slen, _prio, container, key, keyname, value = candidates[0]
        target = max(_min_field_cap(keyname), len(value) - overflow - 12)
        if target >= len(value):
            target = len(value) - 1
        container[key] = _clip_field(keyname, value, target)
    return len(_serialize(out)) <= limit


def _drop_by_priority(out: dict, priority: int, limit: int) -> None:
    while len(_serialize(out)) > limit:
        candidates = []
        for index, (key, value) in enumerate(out.items()):
            if key in MARKER_FIELDS:
                continue
            if _top_priority(key) == priority:
                candidates.append((len(_serialize(value)), index, key))
        if not candidates:
            return
        candidates.sort(key=lambda c: (-c[0], c[1]))
        out.pop(candidates[0][2])


def _prune_json(out: dict, limit: int) -> bool:
    """先丢低优先级字段，再截短长值，最后才丢非核心字段。"""
    if len(_serialize(out)) <= limit:
        return True
    for priority in (3, 2):
        _drop_by_priority(out, priority, limit)
        if len(_serialize(out)) <= limit:
            return True
    if _trim_lists(out, limit):
        return True
    if _shrink_strings(out, limit):
        return True
    for priority in (1, 0):
        _drop_by_priority(out, priority, limit)
        if len(_serialize(out)) <= limit:
            return True
        if _shrink_strings(out, limit):
            return True
    return len(_serialize(out)) <= limit


def _order_top_fields(out: dict) -> dict:
    ordered: dict[str, Any] = {}
    for priority in (0, 1, 2, 3):
        for key, value in out.items():
            if _top_priority(key) == priority:
                ordered[key] = value
    return ordered


def _fallback_text(original_len: int, limit: int) -> str | None:
    """连最小 JSON 都放不下时使用的纯文本标记；预算过小返回 None。"""
    marker = f"[历史工具回执已精简，原长 {original_len} 字符]"
    if len(marker) <= limit:
        return marker
    if limit >= len(_TOOL_TRIM_MARKER):
        return marker[:limit]
    return None


def _compact_json_receipt(text: str, span: tuple[int, int, Any], limit: int,
                          tool_name: str | None) -> tuple[str, int]:
    start, end, value = span
    prefix_raw = text[:start]
    suffix_raw = text[end:]
    prefix = _clean_wrapper(prefix_raw)
    suffix = _clean_wrapper(suffix_raw)

    if isinstance(value, dict):
        body = _project_top(value, tool_name)
    elif isinstance(value, list):
        items = []
        for item in value[:8]:
            if isinstance(item, dict):
                projected = _project_top(item, tool_name)
                if projected:
                    items.append(projected)
            elif isinstance(item, str):
                items.append(_clip(item, 160))
        body = {"items": items}
    else:
        return text, 0

    # 把 JSON 前后的包装文本折叠成 JSON 元数据，保证整个输出仍是合法 JSON；
    # 同时把图片路径提升为独立字段。
    if prefix:
        cap = max(20, min(80, limit // 8))
        body["_prefix"] = _clip(prefix, cap)
    image_path = None
    if suffix:
        image_path = _extract_image_path(suffix)
        if image_path:
            body["_image_path"] = _clip(image_path, 220)
            rest = _IMAGE_PREFIX_RE.sub("", suffix).strip()
            if rest:
                body["_suffix"] = _clip(rest, max(24, min(140, limit // 6)))
        else:
            body["_suffix"] = _clip(suffix, max(24, min(140, limit // 6)))

    body["_trimmed_by"] = _TOOL_TRIM_JSON_TAG
    body["_orig_chars"] = len(text)
    body = _order_top_fields(body)
    # 标记字段始终排最后，与优先级排序无关。
    trimmed_by = body.pop("_trimmed_by", _TOOL_TRIM_JSON_TAG)
    orig_chars = body.pop("_orig_chars", len(text))
    body["_trimmed_by"] = trimmed_by
    body["_orig_chars"] = orig_chars

    _prune_json(body, limit)
    out_text = _serialize(body)
    if len(out_text) > limit:
        fallback = _fallback_text(len(text), limit)
        if fallback is not None:
            out_text = fallback
        else:
            out_text = _clip(out_text, limit)
    # 进入此处时原文必长于预算且输出更短。
    return out_text, max(0, len(text) - len(out_text))


def _safe_head(text: str, n: int) -> str:
    """切头部：尽量落在行边界，且绝不切在 Unicode 转义或反斜杠转义中间。"""
    if n <= 0:
        return ""
    if len(text) <= n:
        return text
    chunk = text[:n]
    newline = chunk.rfind("\n")
    if newline >= max(0, n - 40):
        chunk = chunk[: newline]
    chunk = _ESCAPE_END_RE.sub("", chunk)
    return chunk


def _safe_tail(text: str, n: int) -> str:
    """切尾部：尽量落在行边界，且绝不切在 Unicode 转义或反斜杠转义中间。"""
    if n <= 0:
        return ""
    if len(text) <= n:
        return text
    start = len(text) - n
    newline = text.find("\n", start, min(len(text), start + 40))
    if newline != -1:
        start = newline + 1
    # 若切点落在 Unicode 转义（或反斜杠之后）中间，则向后移动。
    window_start = max(0, start - 6)
    for m in _ESCAPE_FULL_RE.finditer(text, window_start, min(len(text), start + 8)):
        if m.start() < start < m.end():
            start = m.end()
            break
    if start < len(text) and text[start - 1] == "\\" and start == len(text) - n:
        start += 1
    return text[start:]


def _key_lines(text: str, head: str, tail: str) -> list[str]:
    """挑选高信号关键行（成功/失败/状态/原因/结果等）。"""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if len(lines) <= 1:
        return []
    chosen: list[str] = []
    seen: set[str] = set()
    for line in lines:
        if len(line) > 300 or line in seen:
            continue
        if line in head or line in tail:
            continue
        if not _KEY_LINE_RE.search(line):
            continue
        seen.add(line)
        chosen.append(_clip(line, 140))
        if len(chosen) >= 6:
            break
    # 更像状态/判定的关键行排在前面。
    strong = re.compile(r"(state|status|reason|result|error|fail|success|成功|失败|错误|异常|超时|结果)", re.I)
    chosen.sort(key=lambda s: 0 if strong.search(s) else 1)
    return chosen


def _compact_text(text: str, limit: int) -> tuple[str, int]:
    marker_suffix = f"\n{_TOOL_TRIM_MARKER}，原长 {len(text)} 字符]"
    body_budget = limit - len(marker_suffix)
    if body_budget < 24:
        fallback = _fallback_text(len(text), limit)
        if fallback is not None:
            return fallback, len(text) - len(fallback)
        return text[:limit], len(text) - len(text[:limit])

    head_cap = min(180, max(0, body_budget))
    tail_cap = min(120, max(0, body_budget - head_cap - 3))
    if body_budget >= 315:
        head_cap, tail_cap = 180, 120
    else:
        # 预算紧张时按比例分配头尾长度。
        head_cap = min(180, max(0, int(body_budget * 0.6)))
        tail_cap = min(120, max(0, body_budget - head_cap - 3))

    head = _safe_head(text, head_cap) if head_cap else ""
    tail = _safe_tail(text, tail_cap) if tail_cap else ""
    key_budget = body_budget - len(head) - len(tail) - 40
    keys = _key_lines(text, head, tail) if key_budget > 30 else []

    def build(use_keys: list[str], h: str, t: str) -> str:
        parts = []
        if h:
            parts.append(h)
        if use_keys:
            parts.append("[关键行] " + " | ".join(use_keys))
        if t:
            parts.append("…\n" + t)
        return "\n".join(parts)

    body = build(keys, head, tail)
    while len(body) > body_budget:
        if keys:
            keys.pop()
            body = build(keys, head, tail)
            continue
        overflow = len(body) - body_budget
        if tail:
            tail = _safe_tail(text, max(20, len(tail) - overflow - 4)) if len(tail) > 40 else ""
            body = build(keys, head, tail)
            if len(body) > body_budget and not tail and len(head) > overflow:
                head = _safe_head(text, max(0, len(head) - overflow - 4))
                body = build(keys, head, tail)
            continue
        if head:
            head = _safe_head(text, max(0, len(head) - overflow - 4))
            body = build(keys, head, tail)
            continue
        break
    out_text = body + marker_suffix
    if len(out_text) > limit:
        fallback = _fallback_text(len(text), limit)
        if fallback is not None:
            out_text = fallback
        else:
            out_text = _clip(out_text, limit)
    return out_text, max(0, len(text) - len(out_text))


def is_compacted_tool_text(text: Any) -> bool:
    """文本是否已带压缩标记（幂等保护，二次进入直接跳过）。"""
    if not isinstance(text, str):
        return False
    if _TOOL_TRIM_MARKER in text:
        return True
    if f'"{_TOOL_TRIM_JSON_TAG}"' in text:
        return True
    return False


def smart_compact_tool_text(
    text: str, max_chars: int = DEFAULT_MAX_TOOL_RESULT_CHARS,
    tool_name: str | None = None
) -> tuple[str, int]:
    """将单条历史工具回执压缩为合法、精简且不超过 max_chars 的文本，返回 (新文本, 省下字符数)。"""
    if not isinstance(text, str):
        return text, 0
    try:
        limit = int(max_chars)
    except Exception:
        limit = DEFAULT_MAX_TOOL_RESULT_CHARS
    if limit <= 0:
        return text, 0
    if len(text) <= limit:
        return text, 0
    if is_compacted_tool_text(text):
        return text, 0

    span = _find_json_span(text)
    if span is not None:
        out_text, saved = _compact_json_receipt(text, span, limit, tool_name)
    else:
        out_text, saved = _compact_text(text, limit)
    return out_text, saved


def compact_tool_content(
    content: Any, max_chars: int = DEFAULT_MAX_TOOL_RESULT_CHARS,
    tool_name: str | None = None
) -> tuple[Any, int]:
    """压缩工具消息的 content：只处理 type=='text' 的 part，图片等其它 part 原样保留且不修改输入。"""
    if isinstance(content, str):
        return smart_compact_tool_text(content, max_chars, tool_name)
    if not isinstance(content, list):
        return content, 0
    new_parts = []
    saved_total = 0
    changed = False
    for part in content:
        if _get_part(part, "type") != "text":
            new_parts.append(part)
            continue
        text = _get_part(part, "text", "")
        if not isinstance(text, str):
            new_parts.append(part)
            continue
        new_text, saved = smart_compact_tool_text(text, max_chars, tool_name)
        if saved > 0:
            changed = True
            saved_total += saved
            if isinstance(part, dict):
                copied = dict(part)
                copied["text"] = new_text
                new_parts.append(copied)
            else:
                # 对象 part 尽力而为：浅拷贝后重绑 text。
                try:
                    copied = copy.copy(part)
                    setattr(copied, "text", new_text)
                    new_parts.append(copied)
                except Exception:
                    new_parts.append(part)
        else:
            new_parts.append(part)
    if not changed:
        return content, 0
    return new_parts, saved_total


def tool_result_budget(
    tool_name: str | None, default_chars: int = DEFAULT_MAX_TOOL_RESULT_CHARS
) -> int:
    """按工具名给出历史回执的字符预算；未列名工具回退到配置的 max_tool_result_chars。"""
    base = max(100, int(default_chars))
    if not tool_name:
        return base
    name = str(tool_name).lower()
    if any(token in name for token in _PHONE_STEP_TOOL_TOKENS):
        return TOOL_BUDGET_PHONE_STEP
    if any(token in name for token in _IMAGE_TOOL_TOKENS):
        return TOOL_BUDGET_IMAGE
    if any(token in name for token in _LONG_TEXT_TOOL_TOKENS):
        return TOOL_BUDGET_LONG_TEXT
    return base


def collect_tool_names(contexts: list) -> dict[str, str]:
    """从 assistant 的 tool_calls 反查工具名，返回 tool_call_id -> tool name。

    只把 tool 消息与其前面最近一条 assistant 的 tool_calls 配对（遇到新的 user
    轮次会清空 pending），避免同 id 复用或乱序历史造成误配。
    """
    mapping: dict[str, str] = {}
    pending: dict[str, str] = {}
    for msg in contexts or []:
        role = _get_part(msg, "role")
        if role == "assistant":
            for tool_call in _get_part(msg, "tool_calls") or []:
                function = _get_part(tool_call, "function")
                call_id = _get_part(tool_call, "id") or (
                    _get_part(function, "id") if function is not None else None
                )
                name = (
                    _get_part(function, "name") if function is not None else None
                ) or _get_part(tool_call, "name")
                if call_id and name:
                    pending[str(call_id)] = str(name)
            content = _get_part(msg, "content")
            if isinstance(content, list):
                for part in content:
                    if _get_part(part, "type") not in ("tool-call", "tool_use", "tool_call"):
                        continue
                    call_id = _get_part(part, "id") or _get_part(part, "tool_call_id")
                    name = _get_part(part, "name")
                    if call_id and name:
                        pending[str(call_id)] = str(name)
            continue
        if role == "user":
            pending.clear()
            continue
        if role != "tool":
            continue
        call_id = _get_part(msg, "tool_call_id")
        if call_id is None:
            continue
        explicit = _get_part(msg, "name") or _get_part(msg, "tool_name")
        name = explicit or pending.get(str(call_id))
        if name:
            mapping[str(call_id)] = str(name)
    return mapping


def trim_old_tool_results(
    contexts: list,
    max_chars: int = DEFAULT_MAX_TOOL_RESULT_CHARS,
    archive: Any = None,
    tool_name_by_call: dict[str, str] | None = None,
) -> tuple[int, int]:
    """语义精简已结束历史轮次中的超长工具回执（role='tool'），保留状态/结果/下一步字段。

    - 通过 tool_call_id 反查前面最近 assistant 的 tool_calls 得到工具名；phone_step
      预算 800、image_edit/image_generate 预算 400、watch_video/bili 等长文本预算 800，
      其余工具使用 max_chars（默认 600）。
    - 支持 content 为 str 或 content list：只压 type=='text' 的 part，图片 part 原样保留。
    - `_no_save` 消息与 part 一律跳过（与 TrimArchive 的保护区一致）。
    - 传入 archive 时先归档所有将被精简的消息；归档失败抛 ArchiveError 且不修改 contexts。

    Returns:
        (精简的消息条数, 省下的字符数)
    """
    if not isinstance(contexts, list) or not contexts:
        return 0, 0

    default_budget = max(100, int(max_chars))
    name_map = dict(tool_name_by_call or {})
    name_map.update(collect_tool_names(contexts))

    # 第一阶段：只读扫描并计算精简结果，不修改消息。
    plans: list[tuple[Any, list[tuple[Any, str, str]], int]] = []
    for msg in contexts:
        if _get_part(msg, "role") != "tool" or _is_no_save(msg):
            continue
        tool_name = _get_part(msg, "name") or _get_part(msg, "tool_name")
        if not tool_name:
            call_id = _get_part(msg, "tool_call_id")
            if call_id is not None:
                tool_name = name_map.get(str(call_id))
        if tool_name:
            tool_name = str(tool_name)
        budget = tool_result_budget(tool_name, default_budget)
        content = _get_part(msg, "content")
        if isinstance(content, str):
            new_text, saved = smart_compact_tool_text(content, budget, tool_name)
            if saved > 0:
                plans.append((msg, [(msg, "content", new_text)], saved))
        elif isinstance(content, list):
            msg_saved = 0
            edits: list[tuple[Any, str, str]] = []
            for part in content:
                if _get_part(part, "type") != "text" or _is_no_save(part):
                    continue
                text = _get_part(part, "text", "")
                if not isinstance(text, str):
                    continue
                new_text, saved = smart_compact_tool_text(text, budget, tool_name)
                if saved > 0:
                    msg_saved += saved
                    edits.append((part, "text", new_text))
            if msg_saved > 0:
                plans.append((msg, edits, msg_saved))

    if archive is not None:
        for msg, _edits, _saved in plans:
            archive.capture(msg, "tool_trim")

    # 第二阶段：全部归档成功后再应用修改。
    trimmed_msgs = 0
    saved_chars = 0
    for _msg, edits, msg_saved in plans:
        for container, field, new_text in edits:
            _set_part(container, field, new_text)
        trimmed_msgs += 1
        saved_chars += msg_saved

    return trimmed_msgs, saved_chars


def previous_days_contexts(
    contexts: list,
    day_cutoff_hour: int = DEFAULT_DAY_CUTOFF_HOUR,
    now: datetime | None = None,
) -> list | None:
    """返回当前逻辑日之前的历史，日期完全无法确定时返回 None。

    首次请求（当前 prompt 尚未进入 contexts）时整个旧列表都算旧历史，而不是空切片；
    若没有任何可解析日期的真实用户轮则返回 None，调用方据此既不裁剪也不置跨日 guard。

    边界取“最后一个旧逻辑日的真实用户轮之后，第一条保守用户轮起点
    （is_clean_user_turn_start）”之前：续写、_no_save、Stop output. / [SYSTEM NOTICE
    等不算边界，因此昨天尾部的 tool 回执和续写会一并纳入、今天一次压干净；
    若找不到这样的边界则返回全部历史。边界若落在 role=='tool' 上则顺延到该
    tool 组结束，避免切开未闭合的工具配对。
    """
    if not isinstance(contexts, list) or not contexts:
        return []
    now_dt = now if now is not None else resolve_now()
    current_day = logical_date(now_dt, day_cutoff_hour)
    real_starts: list[tuple[int, date]] = []
    for index, msg in enumerate(contexts):
        if not _is_real_user_turn_start(msg):
            continue
        dt = extract_message_datetime(msg)
        if dt is not None:
            real_starts.append((index, logical_date(dt, day_cutoff_hour)))
    if not real_starts:
        return None

    last_old = next((index for index, day in reversed(real_starts) if day < current_day), None)
    if last_old is None:
        # 有带时间的当天/未来轮次，但没有可证明的旧逻辑日轮次：它之前的无时间
        # 消息可能也属于当天，保守地全部不动。
        return []

    boundary = next(
        (
            index
            for index in range(last_old + 1, len(contexts))
            if is_clean_user_turn_start(contexts[index])
        ),
        len(contexts),
    )
    while boundary < len(contexts) and _get_part(contexts[boundary], "role") == "tool":
        boundary += 1
    return contexts[:boundary]


def trim_latest_assistant_thinking(
    contexts: list, archive: Any = None
) -> tuple[int, int]:
    """Clear only the just-finished assistant reply before AstrBot saves history.

    That reply has not appeared in any later provider request yet. Older messages
    are deliberately out of scope, so this cannot rewrite an established prefix.
    """
    if not isinstance(contexts, list):
        return 0, 0
    for msg in reversed(contexts):
        if _get_part(msg, "role") == "assistant":
            return trim_old_thinking([msg], archive=archive, reason="final_think")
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


def _read_str(config: dict, key: str, default: str) -> str:
    val = config.get(key, default)
    if isinstance(val, str):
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
    "艾宾浩斯缓存记忆：按自然天（凌晨切日）批量淡忘旧对话，并自动精简历史图片、思考草稿与超长工具回执（语义保留关键状态），兼顾类人记忆与高缓存命中率。",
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
        # 缺时间告警限频：(umo|cid) -> 告警过的逻辑日 ISO 字符串；容量上限 256。
        self._missing_dt_warned: dict[str, str] = {}

        settings = self._read_settings()
        logger.info(
            "[EbbinghausCache] loaded v%s: day_trim=%s keep_days=%d cutoff_hour=%d "
            "min_keep_turns=%d image_trim=%s keep_recent_images=%d placeholder_mode=%s "
            "think_trim=%s tool_trim=%s day_scoped_trim=%s max_tool_chars=%d "
            "trim_archive=%s archive_dir=%s archive_images=%s archive_keep_days=%d",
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
            settings["enable_trim_archive"],
            settings["archive_dir"] or "<auto>",
            settings["archive_images"],
            settings["archive_keep_days"],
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
            "enable_trim_archive": _read_bool(
                cfg, "enable_trim_archive", DEFAULT_ENABLE_TRIM_ARCHIVE
            ),
            "archive_dir": _read_str(cfg, "archive_dir", DEFAULT_ARCHIVE_DIR),
            "archive_images": _read_bool(
                cfg, "archive_images", DEFAULT_ARCHIVE_IMAGES
            ),
            "archive_keep_days": _read_int(
                cfg,
                "archive_keep_days",
                DEFAULT_ARCHIVE_KEEP_DAYS,
                minimum=0,
                maximum=3650,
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


    def _maybe_warn_missing_datetime(
        self,
        contexts: list,
        event: AstrMessageEvent,
        req: ProviderRequest,
        current_day: date,
        *,
        scope_unknown: bool = False,
    ) -> None:
        """历史里存在（非保护）用户消息却解析不到 Current datetime 时节流告警。

        每个会话（umo + conversation id）每个逻辑日最多一次；不修改任何消息、不置
        guard（fail-safe）：day_trim 与按日 think/tool 裁剪继续安全跳过。
        """
        if not isinstance(contexts, list) or not contexts:
            return
        has_user = any(
            _get_part(msg, "role") == "user" and not _is_no_save(msg)
            for msg in contexts
        )
        if not has_user:
            return
        has_datetime = any(
            extract_message_datetime(msg) is not None for msg in contexts
        )
        if has_datetime and not scope_unknown:
            return
        key = "|".join(self._trim_guard_key(event, req))
        day_str = current_day.isoformat()
        if self._missing_dt_warned.get(key) == day_str:
            return
        self._missing_dt_warned[key] = day_str
        while len(self._missing_dt_warned) > 256:
            self._missing_dt_warned.pop(next(iter(self._missing_dt_warned)))
        logger.warning(
            "[EbbinghausCache] no parseable Current datetime in history for session=%s "
            "day=%s; day_trim/tool_trim/think_trim by date paused "
            "(check datetime_system_prompt)",
            key,
            day_str,
        )

    def _build_trim_archive(
        self,
        settings: dict[str, Any],
        event: AstrMessageEvent | None,
        day: date,
        *,
        req: ProviderRequest | None = None,
        run_context: Any = None,
    ) -> TrimArchive:
        """按配置构造本次裁剪使用的归档器；未显式配置目录时用插件数据目录。"""
        raw_dir = str(settings.get("archive_dir") or "").strip()
        archive_dir = (
            Path(raw_dir).expanduser() if raw_dir else resolve_default_archive_dir()
        )
        return TrimArchive(
            archive_dir=archive_dir,
            images=settings["archive_images"],
            keep_days=settings["archive_keep_days"],
            scope=self._archive_scope(event, req=req, run_context=run_context),
            logical_day=day,
        )

    @staticmethod
    def _archive_scope(event, *, req=None, run_context=None) -> dict[str, str]:
        umo = str(getattr(event, "unified_msg_origin", None) or "")
        cid = ""
        if req is not None:
            guard_umo, guard_cid = EbbinghausCachePlugin._trim_guard_key(event, req)
            if not umo:
                umo = str(guard_umo or "")
            cid = str(guard_cid or "")
        else:
            source = run_context if run_context is not None else event
            if source is not None:
                conversation = getattr(source, "conversation", None)
                if conversation is not None:
                    cid = str(
                        getattr(conversation, "cid", None)
                        or getattr(conversation, "conversation_id", None)
                        or ""
                    )
                if not cid:
                    cid = str(
                        getattr(source, "conversation_id", None)
                        or getattr(source, "cid", None)
                        or ""
                    )
        return {"umo": umo, "conversation_id": cid}

    @_agent_done_when_available
    async def on_agent_done(self, event: AstrMessageEvent, run_context, response) -> None:
        """Trim only the final reply's unencrypted draft before it enters history."""
        try:
            settings = self._read_settings()
            if not settings["enable_think_trim"]:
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
            archive = None
            if settings["enable_trim_archive"]:
                tz_name = self._resolve_astrbot_timezone(event)
                now = resolve_now(tz_name)
                current_day = logical_date(now, settings["day_cutoff_hour"])
                archive = self._build_trim_archive(
                    settings, event, current_day, run_context=run_context
                )
            try:
                trimmed, saved_chars = trim_latest_assistant_thinking(
                    messages, archive=archive
                )
            except ArchiveError as exc:
                logger.warning(
                    "[EbbinghausCache] final_think_trim skipped: trim archive failed: %s",
                    exc,
                )
                return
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
            tz_name = self._resolve_astrbot_timezone(event)
            now = resolve_now(tz_name)
            current_day = logical_date(now, settings["day_cutoff_hour"])
            archive = None
            if settings["enable_trim_archive"]:
                archive = self._build_trim_archive(settings, event, current_day, req=req)

            if (
                settings["enable_day_trim"]
                or settings["enable_think_trim"]
                or settings["enable_tool_trim"]
            ):
                self._maybe_warn_missing_datetime(
                    contexts, event, req, current_day
                )

            if settings["enable_day_trim"]:
                try:
                    dropped, remaining = trim_contexts_by_ebbinghaus_days(
                        contexts,
                        keep_days=settings["keep_days"],
                        day_cutoff_hour=settings["day_cutoff_hour"],
                        min_keep_turns=settings["min_keep_turns"],
                        now=now,
                        archive=archive,
                    )
                except ArchiveError as exc:
                    dropped, remaining = 0, 0
                    logger.warning(
                        "[EbbinghausCache] day_trim skipped: trim archive failed: %s",
                        exc,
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
                try:
                    trimmed, saved_chars = trim_base64_images(
                        contexts,
                        keep_recent=settings["keep_recent_images"],
                        placeholder_mode=settings["image_placeholder_mode"],
                        archive=archive,
                    )
                except ArchiveError as exc:
                    trimmed, saved_chars = 0, 0
                    logger.warning(
                        "[EbbinghausCache] image_trim skipped: trim archive failed: %s",
                        exc,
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
            archive_blocked = False
            if settings["trim_only_on_day_change"] and (
                settings["enable_think_trim"] or settings["enable_tool_trim"]
            ):
                scope_contexts = previous_days_contexts(
                    contexts,
                    day_cutoff_hour=settings["day_cutoff_hour"],
                    now=now,
                )
                if scope_contexts is not None:
                    key = self._trim_guard_key(event, req)
                    signature = (
                        settings["enable_think_trim"],
                        settings["enable_tool_trim"],
                        settings["max_tool_result_chars"],
                        _TOOL_BUDGET_RULES_VERSION,
                    )
                    guard_value = (current_day, signature)
                    if self._day_scoped_trim_done.get(key) != guard_value:
                        history_scope = scope_contexts
                        trim_guard = (key, guard_value)
                else:
                    self._maybe_warn_missing_datetime(
                        contexts, event, req, current_day, scope_unknown=True
                    )
            elif not settings["trim_only_on_day_change"]:
                # Compatibility switch: reproduce the 0.3.0 whole-history scan.
                history_scope = contexts

            if settings["enable_think_trim"]:
                try:
                    think_trimmed, think_saved = trim_old_thinking(
                        history_scope, archive=archive
                    )
                except ArchiveError as exc:
                    think_trimmed, think_saved = 0, 0
                    archive_blocked = True
                    logger.warning(
                        "[EbbinghausCache] think_trim skipped: trim archive failed: %s",
                        exc,
                    )
                if think_trimmed > 0:
                    logger.info(
                        "[EbbinghausCache] think_trim trimmed=%d messages, "
                        "saved_chars=%d",
                        think_trimmed,
                        think_saved,
                    )

            if settings["enable_tool_trim"]:
                try:
                    tool_trimmed, tool_saved = trim_old_tool_results(
                        history_scope,
                        max_chars=settings["max_tool_result_chars"],
                        archive=archive,
                    )
                except ArchiveError as exc:
                    tool_trimmed, tool_saved = 0, 0
                    archive_blocked = True
                    logger.warning(
                        "[EbbinghausCache] tool_trim skipped: trim archive failed: %s",
                        exc,
                    )
                if tool_trimmed > 0:
                    logger.info(
                        "[EbbinghausCache] tool_trim trimmed=%d messages, "
                        "saved_chars=%d (max_chars=%d)",
                        tool_trimmed,
                        tool_saved,
                        settings["max_tool_result_chars"],
                    )
            if trim_guard is not None and not archive_blocked:
                key, guard_value = trim_guard
                self._day_scoped_trim_done[key] = guard_value
                # Keys are conversations (the day is the value), but cap one-off
                # sessions too so a long-lived process cannot grow this forever.
                while len(self._day_scoped_trim_done) > 256:
                    self._day_scoped_trim_done.pop(next(iter(self._day_scoped_trim_done)))
        except Exception as exc:
            logger.warning("[EbbinghausCache] hook failed: %s", exc)
