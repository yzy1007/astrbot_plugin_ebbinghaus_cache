# -*- coding: utf-8 -*-
"""Unit tests for astrbot_plugin_ebbinghaus_cache."""
from __future__ import annotations
import os

from contextlib import contextmanager
from datetime import date, datetime, timedelta
import asyncio
import base64
import copy
import hashlib
import json
from pathlib import Path
import shutil
import sys
from types import SimpleNamespace
import unittest
from unittest import mock
import uuid

PLUGIN_DIR = Path(__file__).resolve().parents[1]
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

import main as plugin_mod  # noqa: E402


def _user_msg(text: str, dt_str: str | None = None) -> dict:
    parts = [{"type": "text", "text": text}]
    if dt_str:
        parts.append(
            {
                "type": "text",
                "text": f"<system_reminder>Current datetime: {dt_str} (CST), Weekday: Monday</system_reminder>",
            }
        )
    return {"role": "user", "content": parts}


def _asst_msg(text: str) -> dict:
    return {"role": "assistant", "content": [{"type": "text", "text": text}]}


def _tool_turn(user_text: str, dt_str: str, img_path: str, b64: str) -> list[dict]:
    return [
        _user_msg(user_text, dt_str),
        {
            "role": "assistant",
            "content": [{"type": "think", "think": "call tool"}],
            "tool_calls": [{"id": "call_1", "type": "function", "function": {"name": "img_tool", "arguments": "{}"}}],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": "ok"},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": f"[Image from tool 'img_tool', path='{img_path}']"},
                {"type": "image_url", "image_url": {"url": b64}},
            ],
        },
        _asst_msg("done"),
    ]


def _begin_dialog_msgs(pairs: int = 18) -> list[dict]:
    msgs: list[dict] = []
    for i in range(pairs):
        msgs.append({"role": "user", "content": f"预设用户问-{i}", "_no_save": True})
        msgs.append({"role": "assistant", "content": f"预设助手答-{i}", "_no_save": True})
    return msgs


def _png_b64_url(raw: bytes) -> str:
    return "data:image/png;base64," + base64.b64encode(raw).decode("ascii")


@contextmanager
def _temp_dir():
    """测试专用临时目录：不用 tempfile.mkdtemp 的 0o700（受限沙箱下无法写入/清理）。"""
    import tempfile
    base = Path(os.environ.get("EB_TEST_TMP") or tempfile.gettempdir()) / "eb_test_tmp"
    base.mkdir(parents=True, exist_ok=True)
    path = base / ("case_" + uuid.uuid4().hex[:12])
    path.mkdir()
    try:
        yield str(path)
    finally:
        shutil.rmtree(path, ignore_errors=True)


def _phone_receipt(with_tail: bool = True) -> str:
    nodes = chr(10).join(
        f"[{i}] {'可点' if i % 2 == 0 else '只读'} '节点{i}' 中心=({i}, {i * 2}) 包=mobileqq"
        for i in range(1, 31)
    )
    prompt = (
        "屏幕 720x1612，第 2 步，截图摘要 abcdef123456。" + chr(10)
        + "已附上截图：红色网格每 100px 一条；绿框为可点节点，框内 [n] 是节点序号。" + chr(10)
        + nodes
    )
    obj = {
        "action": "tap",
        "detail": "点击 (360,501)",
        "effect": "committed",
        "state": "succeeded",
        "observation": {
            "height": 1612,
            "width": 720,
            "observed": True,
            "prompt_text": prompt,
            "screen_changed": True,
            "screenshot_attached": True,
            "stable": True,
            "step": 2,
            "ui_dump_degraded": False,
            "elements": [{"x": 1}],
        },
        "elements": ["noise"],
        "nodes": ["noise"],
        "ui_tree": {"noise": True},
        "tree": ["noise"],
        "raw": "noise",
        "_images": ["base64..."],
        "screenshot_base64": "AAAA",
    }
    text = json.dumps(obj, ensure_ascii=True, separators=(",", ":"))
    if with_tail:
        path = "/tmp/tool_images/call_1.png"
        text += (
            chr(10) * 2
            + f"Image returned and cached at path='{path}'. Review the image below. "
            + "Use send_message_to_user to send it to the user if satisfied, "
            + f"with type='image' and path='{path}'."
        )
    return text


class DummyPart:
    def __init__(self, part_type: str, text: str = "", url: str = "", url_id: str = "") -> None:
        self.type = part_type
        self.text = text
        if url:
            self.image_url = type("ImgUrl", (), {"url": url, "id": url_id})()


class TestEbbinghausCache(unittest.TestCase):
    def test_1_same_day_repeated_calls_are_noop(self) -> None:
        ctx = [
            _user_msg("day1-a", "2026-11-28 10:00"),
            _asst_msg("r1"),
            _user_msg("day2-a", "2026-11-29 12:00"),
            _asst_msg("r2"),
            _user_msg("day3-a", "2026-11-30 15:00"),
            _asst_msg("r3"),
        ]
        snapshot = [m.copy() for m in ctx]
        now = datetime(2026, 11, 30, 22, 0)
        dropped, rem = plugin_mod.trim_contexts_by_ebbinghaus_days(
            ctx, keep_days=3, day_cutoff_hour=4, min_keep_turns=0, now=now
        )
        self.assertEqual((dropped, rem), (0, 0))
        self.assertEqual(ctx, snapshot)

        # Second call later same day
        dropped2, rem2 = plugin_mod.trim_contexts_by_ebbinghaus_days(
            ctx, keep_days=3, day_cutoff_hour=4, min_keep_turns=0, now=datetime(2026, 11, 30, 23, 55)
        )
        self.assertEqual((dropped2, rem2), (0, 0))

    def test_2_late_night_before_cutoff_keeps_previous_logical_day(self) -> None:
        ctx = [
            _user_msg("nov28", "2026-11-28 11:00"),
            _asst_msg("r1"),
            _user_msg("nov29", "2026-11-29 12:00"),
            _asst_msg("r2"),
            _user_msg("nov30", "2026-11-30 23:30"),
            _asst_msg("r3"),
            _user_msg("dec01-late", "2026-12-01 02:30"),
            _asst_msg("r4"),
        ]
        # At 2026-12-01 02:30 with cutoff=4, logical date is still 2026-11-30 -> Nov 28 is still kept!
        dropped, rem = plugin_mod.trim_contexts_by_ebbinghaus_days(
            ctx, keep_days=3, day_cutoff_hour=4, min_keep_turns=0, now=datetime(2026, 12, 1, 2, 30)
        )
        self.assertEqual((dropped, rem), (0, 0))
        self.assertEqual(len(ctx), 8)

    def test_3_and_4_morning_after_cutoff_drops_cleanly_and_stays_stable(self) -> None:
        # Start with a tool turn on Nov 28 so we also verify tool-image user msgs & tool calls aren't split badly
        ctx = []
        ctx.extend(_tool_turn("nov28-tool", "2026-11-28 09:00", "/tmp/a.png", "data:image/png;base64,AAA"))
        ctx.extend([_user_msg("nov28-b", "2026-11-28 20:00"), _asst_msg("r2")])
        # Also test a leading tool-image right before Nov 29 clean user turn
        ctx.extend(_tool_turn("nov28-late-tool", "2026-11-29 01:30", "/tmp/b.png", "data:image/png;base64,BBB"))
        ctx.extend([
            _user_msg("nov29-day", "2026-11-29 10:00"),
            _asst_msg("r3"),
            _user_msg("nov30-day", "2026-11-30 14:00"),
            _asst_msg("r4"),
            _user_msg("dec01-morning", "2026-12-01 08:00"),
            _asst_msg("r5"),
        ])

        dropped, rem = plugin_mod.trim_contexts_by_ebbinghaus_days(
            ctx, keep_days=3, day_cutoff_hour=4, min_keep_turns=0, now=datetime(2026, 12, 1, 8, 5)
        )
        # Note: 2026-11-29 01:30 has logical date 2026-11-28 (< 2026-11-29), so all 3 Nov28 logical turns drop!
        self.assertGreater(dropped, 0)
        self.assertEqual(rem, 6)
        self.assertTrue(plugin_mod.is_clean_user_turn_start(ctx[0]))
        self.assertEqual(ctx[0]["content"][0]["text"], "nov29-day")

        # Subsequent call on Dec 1 at 21:00 must be a no-op
        dropped2, rem2 = plugin_mod.trim_contexts_by_ebbinghaus_days(
            ctx, keep_days=3, day_cutoff_hour=4, min_keep_turns=0, now=datetime(2026, 12, 1, 21, 0)
        )
        self.assertEqual((dropped2, rem2), (0, 0))

    def test_5_long_absence_respects_min_keep_turns(self) -> None:
        ctx = []
        for i in range(10):
            ctx.append(_user_msg(f"old-{i}", f"2026-11-10 10:0{i}"))
            ctx.append(_asst_msg(f"ans-{i}"))

        # 10 days later with min_keep_turns=4 (8 msgs)
        dropped, rem = plugin_mod.trim_contexts_by_ebbinghaus_days(
            ctx, keep_days=3, day_cutoff_hour=4, min_keep_turns=4, now=datetime(2026, 11, 20, 12, 0)
        )
        self.assertEqual(dropped, 12)
        self.assertEqual(rem, 8)
        self.assertEqual(ctx[0]["content"][0]["text"], "old-6")

        # If total <= min_keep_turns, keep all
        ctx_small = [_user_msg("only-1", "2026-11-10 10:00"), _asst_msg("a1")]
        d_small, r_small = plugin_mod.trim_contexts_by_ebbinghaus_days(
            ctx_small, keep_days=3, day_cutoff_hour=4, min_keep_turns=40, now=datetime(2026, 11, 20, 12, 0)
        )
        self.assertEqual((d_small, r_small), (0, 0))

    def test_6_no_timestamps_is_safe_noop(self) -> None:
        ctx = [_user_msg("hello"), _asst_msg("hi"), _user_msg("how are you"), _asst_msg("good")]
        dropped, rem = plugin_mod.trim_contexts_by_ebbinghaus_days(
            ctx, keep_days=3, day_cutoff_hour=4, min_keep_turns=1, now=datetime(2026, 12, 1, 12, 0)
        )
        self.assertEqual((dropped, rem), (0, 0))
        self.assertEqual(len(ctx), 4)

    def test_7_base64_image_trimming_variants(self) -> None:
        def make_ctx():
            return [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "[Image from tool 'draw', path='/img/1.png']"},
                        {"type": "image_url", "image_url": {"url": "data:image/png;base64," + "A" * 500}},
                    ],
                },
                {
                    "role": "user",
                    "content": [
                        DummyPart("text", "[Image from tool 'draw', path='/img/2.png']"),
                        DummyPart("image_url", url="data:image/jpeg;base64," + "B" * 300),
                    ],
                },
            ]

        # keep_recent=1, path mode
        c1 = make_ctx()
        trimmed1, saved1 = plugin_mod.trim_base64_images(c1, keep_recent=1, placeholder_mode="path")
        self.assertEqual(trimmed1, 1)
        self.assertGreater(saved1, 500)
        self.assertEqual(c1[0]["content"][1]["type"], "text")
        self.assertEqual(c1[0]["content"][1]["text"], "[图片已存档: /img/1.png]")
        self.assertNotIn("image_url", c1[0]["content"][1])
        self.assertEqual(c1[1]["content"][1].type, "image_url")

        # keep_recent=0, fixed mode (handles object part too)
        c2 = make_ctx()
        trimmed2, saved2 = plugin_mod.trim_base64_images(c2, keep_recent=0, placeholder_mode="fixed")
        self.assertEqual(trimmed2, 2)
        self.assertGreater(saved2, 800)
        self.assertEqual(c2[0]["content"][1]["text"], "[图片]")
        self.assertEqual(c2[1]["content"][1].type, "text")
        self.assertEqual(c2[1]["content"][1].text, "[图片]")
        self.assertFalse(hasattr(c2[1]["content"][1], "image_url"))

    def test_8_config_parsing_fallbacks(self) -> None:
        cfg = {
            "enable_day_trim": "false",
            "keep_days": True,       # bool rejected for int
            "day_cutoff_hour": 99,   # clamped to 23
            "min_keep_turns": -5,    # clamped to 0
            "keep_recent_images": "2",
            "image_placeholder_mode": "invalid",
        }
        self.assertFalse(plugin_mod._read_bool(cfg, "enable_day_trim", True))
        self.assertEqual(plugin_mod._read_int(cfg, "keep_days", 3, minimum=1, maximum=30), 3)
        self.assertEqual(plugin_mod._read_int(cfg, "day_cutoff_hour", 4, minimum=0, maximum=23), 23)
        self.assertEqual(plugin_mod._read_int(cfg, "min_keep_turns", 40, minimum=0, maximum=500), 0)
        self.assertEqual(plugin_mod._read_int(cfg, "keep_recent_images", 1, minimum=0, maximum=20), 2)
        self.assertEqual(plugin_mod._read_choice(cfg, "image_placeholder_mode", "path", ("path", "fixed")), "path")

    def test_9_leading_system_messages_are_preserved(self) -> None:
        ctx = [
            {"role": "system", "content": "shared-system-prefix"},
            _user_msg("nov28", "2026-11-28 10:00"),
            _asst_msg("r1"),
            _user_msg("nov29", "2026-11-29 10:00"),
            _asst_msg("r2"),
            _user_msg("nov30", "2026-11-30 10:00"),
            _asst_msg("r3"),
            _user_msg("dec01", "2026-12-01 09:00"),
            _asst_msg("r4"),
        ]
        dropped, rem = plugin_mod.trim_contexts_by_ebbinghaus_days(
            ctx, keep_days=3, day_cutoff_hour=4, min_keep_turns=0, now=datetime(2026, 12, 1, 9, 5)
        )
        self.assertEqual(dropped, 2)
        self.assertEqual(rem, 7)
        self.assertEqual(ctx[0], {"role": "system", "content": "shared-system-prefix"})
        self.assertEqual(ctx[1]["content"][0]["text"], "nov29")

    def test_10_multi_image_message_pairs_distinct_paths(self) -> None:
        ctx = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "[Image from tool 'draw', path='/img/a.png']"},
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64," + "A" * 200}},
                    {"type": "text", "text": "[Image from tool 'draw', path='/img/b.png']"},
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64," + "B" * 200}},
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64," + "C" * 200, "id": "/img/c.png"}},
                ],
            },
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "[Image from tool 'draw', path='/img/latest.png']"},
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64," + "D" * 200}},
                ],
            },
        ]
        trimmed, saved = plugin_mod.trim_base64_images(ctx, keep_recent=1, placeholder_mode="path")
        self.assertEqual(trimmed, 1)
        self.assertGreater(saved, 500)
        self.assertEqual(ctx[0]["content"][1]["text"], "[图片已存档: /img/a.png]")
        self.assertEqual(ctx[0]["content"][3]["text"], "[图片已存档: /img/b.png]")
        self.assertEqual(ctx[0]["content"][4]["text"], "[图片已存档: /img/c.png]")
        self.assertEqual(ctx[1]["content"][1]["type"], "image_url")

    def test_11_resolve_now_handles_valid_and_invalid_timezones(self) -> None:
        dt_sh = plugin_mod.resolve_now("Asia/Shanghai")
        dt_utc = plugin_mod.resolve_now("UTC")
        dt_bad = plugin_mod.resolve_now("Invalid/Zone")
        self.assertIsNone(dt_sh.tzinfo)
        self.assertIsNone(dt_utc.tzinfo)
        self.assertIsNone(dt_bad.tzinfo)
        diff_hours = round((dt_sh - dt_utc).total_seconds() / 3600)
        self.assertEqual(diff_hours, 8)

    def test_12_live_config_update_without_restart(self) -> None:
        cfg = {"keep_days": 3, "day_cutoff_hour": 4}
        plugin = plugin_mod.EbbinghausCachePlugin(context=None, config=cfg)
        self.assertEqual(plugin._read_settings()["keep_days"], 3)
        cfg["keep_days"] = 5
        cfg["day_cutoff_hour"] = 6
        updated = plugin._read_settings()
        self.assertEqual(updated["keep_days"], 5)
        self.assertEqual(updated["day_cutoff_hour"], 6)

    def test_13_startup_host_config_audit_warnings(self) -> None:
        bad_cfg = {
            "provider_settings": {"datetime_system_prompt": False},
            "agent_runner": {
                "config": {
                    "compression": {"max_turns": 200, "trim_turns": 1},
                    "misc": {"tool_schema_mode": "skills_like"},
                }
            },
        }
        warnings = plugin_mod.audit_host_config(bad_cfg, enable_day_trim=True)
        self.assertEqual(
            warnings,
            ["missing_datetime_prompt", "sliding_window_trim_turns", "skills_like_tool_mode"],
        )

        clean_cfg = {
            "provider_settings": {"datetime_system_prompt": True},
            "agent_runner": {
                "config": {
                    "compression": {"max_turns": 300, "trim_turns": 80},
                    "misc": {"tool_schema_mode": "full"},
                }
            },
        }
        self.assertEqual(plugin_mod.audit_host_config(clean_cfg, enable_day_trim=True), [])

    def test_14_trim_old_thinking_clears_plain_and_preserves_encrypted(self) -> None:
        class DummyThinkPart:
            def __init__(self, think: str, encrypted: str | None = None) -> None:
                self.type = "think"
                self.think = think
                self.encrypted = encrypted

        ctx = [
            _user_msg("hi", "2026-12-01 10:00"),
            {
                "role": "assistant",
                "content": [
                    {"type": "think", "think": "长长的内部思考草稿" * 10, "encrypted": None},
                    {"type": "text", "text": "真正说出口的话"},
                ],
            },
            {
                "role": "assistant",
                "content": [
                    {"type": "think", "think": "encrypted-summary", "encrypted": "sig_abc123"},
                    {"type": "text", "text": "带签名回复"},
                ],
            },
            {
                "role": "assistant",
                "content": [DummyThinkPart("obj-think-draft")],
                "reasoning_content": "legacy-reasoning",
            },
        ]
        trimmed, saved = plugin_mod.trim_old_thinking(ctx)
        self.assertEqual(trimmed, 2)
        self.assertGreater(saved, 80)
        # Plain think cleared to "" (field retained for DeepSeek/MiMo compatibility)
        self.assertEqual(ctx[1]["content"][0]["think"], "")
        self.assertEqual(ctx[1]["content"][1]["text"], "真正说出口的话")
        # Encrypted think untouched
        self.assertEqual(ctx[2]["content"][0]["think"], "encrypted-summary")
        # Object think & top-level reasoning_content cleared to ""
        self.assertEqual(ctx[3]["content"][0].think, "")
        self.assertEqual(ctx[3]["reasoning_content"], "")
        # Idempotent on second call
        self.assertEqual(plugin_mod.trim_old_thinking(ctx), (0, 0))

    def test_15_trim_old_tool_results_json_and_plain_text(self) -> None:
        import json as _json

        big_json = _json.dumps({"effect": "committed", "payload": "X" * 2000}, ensure_ascii=False)
        big_plain = "RESULT_LINE " * 100
        short_json = '{"ok": true}'
        ctx = [
            {"role": "tool", "tool_call_id": "c1", "content": big_json},
            {"role": "tool", "tool_call_id": "c2", "content": big_plain},
            {"role": "tool", "tool_call_id": "c3", "content": short_json},
            {"role": "user", "content": [{"type": "text", "text": "A" * 2000}]},
        ]
        trimmed, saved = plugin_mod.trim_old_tool_results(ctx, max_chars=200)
        self.assertEqual(trimmed, 2)
        self.assertGreater(saved, 2000)

        # JSON tool result stays valid compact JSON with semantic fields
        parsed = _json.loads(ctx[0]["content"])
        self.assertEqual(parsed["_trimmed_by"], "ebbinghaus_cache")
        self.assertEqual(parsed["_orig_chars"], len(big_json))
        self.assertEqual(parsed["effect"], "committed")
        self.assertNotIn("preview", parsed)
        self.assertLessEqual(len(ctx[0]["content"]), 200)

        # Plain text tool result truncated with marker, strictly bounded
        self.assertIn("[历史工具回执已精简", ctx[1]["content"])
        self.assertLessEqual(len(ctx[1]["content"]), 200)
        self.assertLess(len(ctx[1]["content"]), len(big_plain))
        self.assertTrue(ctx[1]["content"].startswith("RESULT_LINE"))

        # Short tool result & user message untouched
        self.assertEqual(ctx[2]["content"], short_json)
        self.assertEqual(len(ctx[3]["content"][0]["text"]), 2000)

        # Idempotent on second call
        self.assertEqual(plugin_mod.trim_old_tool_results(ctx, max_chars=200), (0, 0))


    def test_16_previous_days_scope_never_includes_today(self) -> None:
        now = plugin_mod.resolve_now()
        old_dt = (now - timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S")
        today_dt = now.strftime("%Y-%m-%d %H:%M:%S")
        ctx = [
            _user_msg("old", old_dt),
            {"role": "assistant", "content": [{"type": "think", "think": "old-think"}]},
            {"role": "tool", "content": "X" * 400},
            _user_msg("today", today_dt),
            {"role": "assistant", "content": [{"type": "think", "think": "today-think"}]},
            {"role": "tool", "content": "Y" * 400},
        ]
        scope = plugin_mod.previous_days_contexts(ctx, now=now)
        self.assertEqual(scope, ctx[:3])
        plugin_mod.trim_old_thinking(scope)
        plugin_mod.trim_old_tool_results(scope, max_chars=100)
        self.assertEqual(ctx[1]["content"][0]["think"], "")
        self.assertIn("历史工具回执已精简", ctx[2]["content"])
        self.assertEqual(ctx[4]["content"][0]["think"], "today-think")
        self.assertEqual(ctx[5]["content"], "Y" * 400)
        # Completely undated history is unknown, not permission to rewrite it.
        self.assertIsNone(plugin_mod.previous_days_contexts([_user_msg("unknown")], now=now))
        # First request of a new day has no current-day user in contexts yet:
        # the entire provably old list is eligible.
        self.assertEqual(plugin_mod.previous_days_contexts(ctx[:3], now=now), ctx[:3])

    def test_17_request_hook_leaves_current_day_untouched(self) -> None:
        now = plugin_mod.resolve_now()
        old_dt = (now - timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S")
        today_dt = now.strftime("%Y-%m-%d %H:%M:%S")
        ctx = [
            _user_msg("old", old_dt),
            {"role": "assistant", "content": [{"type": "think", "think": "old-think"}]},
            {"role": "tool", "content": "X" * 400},
            _user_msg("today", today_dt),
            {"role": "assistant", "content": [{"type": "think", "think": "today-think"}]},
            {"role": "tool", "content": "Y" * 400},
        ]
        plugin = plugin_mod.EbbinghausCachePlugin(context=None, config={
            "enable_day_trim": False, "enable_image_trim": False,
            "enable_think_trim": True, "enable_tool_trim": True,
            "trim_only_on_day_change": True, "max_tool_result_chars": 100,
        })
        req = SimpleNamespace(contexts=ctx)
        event = SimpleNamespace(unified_msg_origin=None)
        asyncio.run(plugin.on_llm_request(event, req))
        self.assertEqual(ctx[1]["content"][0]["think"], "")
        self.assertIn("历史工具回执已精简", ctx[2]["content"])
        self.assertEqual(ctx[4]["content"][0]["think"], "today-think")
        self.assertEqual(ctx[5]["content"], "Y" * 400)
        # A second request in the same logical day must be a true no-op even if
        # new old-looking content appeared after the first request.
        late_old = {"role": "assistant", "content": [{"type": "think", "think": "late-old-think"}]}
        ctx.insert(3, late_old)
        asyncio.run(plugin.on_llm_request(event, req))
        self.assertEqual(late_old["content"][0]["think"], "late-old-think")

    def test_18_agent_done_trims_only_latest_unencrypted_assistant(self) -> None:
        old = {"role": "assistant", "content": [{"type": "think", "think": "old-think"}]}
        latest = {"role": "assistant", "content": [{"type": "think", "think": "new-think"}]}
        encrypted = {"role": "assistant", "content": [{"type": "think", "think": "signed", "encrypted": "sig"}]}
        run_context = SimpleNamespace(messages=[old, latest, encrypted])
        plugin = plugin_mod.EbbinghausCachePlugin(context=None, config={
            "enable_think_trim": True, "trim_only_on_day_change": True,
        })
        asyncio.run(plugin.on_agent_done(None, run_context, SimpleNamespace(role="assistant")))
        # The actual final assistant is the encrypted one and must be preserved;
        # older messages, including the preceding assistant, are out of scope.
        self.assertEqual(old["content"][0]["think"], "old-think")
        self.assertEqual(latest["content"][0]["think"], "new-think")
        self.assertEqual(encrypted["content"][0]["think"], "signed")
        run_context.messages.pop()  # an ordinary final assistant
        asyncio.run(plugin.on_agent_done(None, run_context, SimpleNamespace(role="assistant")))
        self.assertEqual(latest["content"][0]["think"], "")
        self.assertEqual(old["content"][0]["think"], "old-think")

    def test_19_agent_done_is_decoupled_and_legacy_switch_trims_whole_history(self) -> None:
        ctx = [
            {"role": "assistant", "content": [{"type": "think", "think": "old"}]},
            {"role": "tool", "content": "X" * 400},
            {"role": "assistant", "content": [{"type": "think", "think": "latest"}]},
        ]
        plugin = plugin_mod.EbbinghausCachePlugin(context=None, config={
            "enable_day_trim": False, "enable_image_trim": False,
            "enable_think_trim": True, "enable_tool_trim": True,
            "trim_only_on_day_change": False, "max_tool_result_chars": 100,
        })
        run_context = SimpleNamespace(messages=ctx)
        asyncio.run(plugin.on_agent_done(None, run_context, SimpleNamespace(role="assistant")))
        # enable_think_trim 与 trim_only_on_day_change 解耦：关闭跨日清理时，
        # on_agent_done 仍然只清刚结束的最终 assistant（不碰更早的 old）。
        self.assertEqual(ctx[2]["content"][0]["think"], "")
        self.assertEqual(ctx[0]["content"][0]["think"], "old")
        self.assertEqual(ctx[1]["content"], "X" * 400)
        asyncio.run(plugin.on_llm_request(
            SimpleNamespace(unified_msg_origin=None), SimpleNamespace(contexts=ctx)))
        self.assertEqual(ctx[0]["content"][0]["think"], "")
        self.assertEqual(ctx[2]["content"][0]["think"], "")
        self.assertIn("历史工具回执已精简", ctx[1]["content"])

    def test_20_day_scoped_trim_defaults_on_and_legacy_mode_is_available(self) -> None:
        plugin = plugin_mod.EbbinghausCachePlugin(context=None, config={})
        self.assertTrue(plugin._read_settings()["trim_only_on_day_change"])
        plugin.config["trim_only_on_day_change"] = False
        self.assertFalse(plugin._read_settings()["trim_only_on_day_change"])
    def test_21_agent_done_supports_real_astrbot_message_objects(self) -> None:
        from astrbot.core.agent.message import Message, ThinkPart

        old = Message(role="assistant", content=[ThinkPart(think="old-object-think")])
        latest = Message(role="assistant", content=[ThinkPart(think="latest-object-think")])
        run_context = SimpleNamespace(messages=[old, latest])
        plugin = plugin_mod.EbbinghausCachePlugin(context=None, config={
            "enable_think_trim": True, "trim_only_on_day_change": True,
        })
        asyncio.run(plugin.on_agent_done(None, run_context, SimpleNamespace(role="assistant")))
        self.assertEqual(latest.content[0].think, "")
        self.assertEqual(old.content[0].think, "old-object-think")
    def test_22_register_decorator_stays_attached_to_plugin_class(self) -> None:
        import ast
        import inspect
        from astrbot.core.star.star import star_map, star_registry

        tree = ast.parse(inspect.getsource(plugin_mod))
        plugin_class = next(node for node in tree.body
                            if isinstance(node, ast.ClassDef)
                            and node.name == "EbbinghausCachePlugin")
        self.assertTrue(any(isinstance(decorator, ast.Call)
                            and isinstance(decorator.func, ast.Name)
                            and decorator.func.id == "register"
                            for decorator in plugin_class.decorator_list))
        metadata = star_map.get(plugin_mod.__name__)
        self.assertIsNotNone(metadata)
        self.assertIs(metadata.star_cls_type, plugin_mod.EbbinghausCachePlugin)
        self.assertIn(metadata, star_registry)

    def test_23_missing_datetime_warns_for_day_scoped_cleanup_even_without_day_trim(self) -> None:
        bad_cfg = {"provider_settings": {"datetime_system_prompt": False}}
        self.assertEqual(
            plugin_mod.audit_host_config(
                bad_cfg, enable_day_trim=False, trim_only_on_day_change=True),
            ["missing_datetime_prompt"],
        )
        self.assertEqual(
            plugin_mod.audit_host_config(
                bad_cfg, enable_day_trim=False, trim_only_on_day_change=False),
            [],
        )
    def test_24_undated_today_messages_are_not_guessed_to_be_old(self) -> None:
        now = plugin_mod.resolve_now()
        old_dt = (now - timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S")
        today_dt = now.strftime("%Y-%m-%d %H:%M:%S")
        ctx = [
            _user_msg("provably-old", old_dt),
            {"role": "assistant", "content": [{"type": "think", "think": "old-think"}]},
            _user_msg("today-without-timestamp"),
            {"role": "assistant", "content": [{"type": "think", "think": "today-think"}]},
            _user_msg("today-with-timestamp", today_dt),
        ]
        scope = plugin_mod.previous_days_contexts(ctx, now=now)
        self.assertEqual(scope, ctx[:2])
        plugin_mod.trim_old_thinking(scope)
        self.assertEqual(ctx[1]["content"][0]["think"], "")
        self.assertEqual(ctx[3]["content"][0]["think"], "today-think")
    def test_25_agent_done_error_path_preserves_history_and_visible_reasoning(self) -> None:
        old = {"role": "assistant", "content": [{"type": "think", "think": "old-think"}]}
        run_context = SimpleNamespace(messages=[old])
        plugin = plugin_mod.EbbinghausCachePlugin(context=None, config={
            "enable_think_trim": True, "trim_only_on_day_change": True,
        })
        asyncio.run(plugin.on_agent_done(None, run_context, SimpleNamespace(role="err")))
        self.assertEqual(old["content"][0]["think"], "old-think")
        final = {"role": "assistant", "content": [{"type": "think", "think": "new-final-think"}]}
        run_context.messages.append(final)
        response = SimpleNamespace(role="assistant", reasoning_content="visible-reasoning")
        asyncio.run(plugin.on_agent_done(None, run_context, response))
        self.assertEqual(old["content"][0]["think"], "old-think")
        self.assertEqual(final["content"][0]["think"], "")
        self.assertEqual(response.reasoning_content, "visible-reasoning")
    def test_26_keep_recent_images_counts_images_not_messages(self) -> None:
        ctx = [
            {"role": "user", "content": [
                {"type": "text", "text": "[Image from tool 'draw', path='/img/first.png']"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64," + "A" * 500}},
            ]},
            {"role": "user", "content": [
                {"type": "text", "text": "[Image from tool 'draw', path='/img/b.png']"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64," + "B" * 300}},
                {"type": "text", "text": "[Image from tool 'draw', path='/img/c.png']"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64," + "C" * 300}},
                {"type": "text", "text": "[Image from tool 'draw', path='/img/latest.png']"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64," + "D" * 300}},
            ]},
        ]
        trimmed, saved = plugin_mod.trim_base64_images(ctx, keep_recent=1, placeholder_mode="path")
        self.assertEqual(trimmed, 2)
        self.assertGreaterEqual(saved, 1100)
        self.assertEqual(ctx[0]["content"][1]["type"], "text")
        self.assertEqual(ctx[1]["content"][1]["type"], "text")
        self.assertEqual(ctx[1]["content"][3]["type"], "text")
        self.assertEqual(ctx[1]["content"][5]["type"], "image_url")

    def test_27_timestamped_tool_image_is_not_a_clean_turn_boundary(self) -> None:
        msg = {"role": "user", "content": [
            {"type": "text", "text": "[Image from tool 'draw', path='/img/a.png']"},
            {"type": "text", "text": "<system_reminder>Current datetime: 2026-12-03 08:00:00</system_reminder>"},
        ]}
        self.assertFalse(plugin_mod.is_clean_user_turn_start(msg))
    def test_28_config_change_allows_one_more_trim_and_cids_are_isolated(self) -> None:
        now = plugin_mod.resolve_now()
        old_dt = (now - timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S")
        plugin = plugin_mod.EbbinghausCachePlugin(context=None, config={
            "enable_day_trim": False, "enable_image_trim": False,
            "enable_think_trim": False, "enable_tool_trim": True,
            "trim_only_on_day_change": True, "max_tool_result_chars": 100,
        })
        ctx = [_user_msg("old", old_dt), {"role": "tool", "content": "X" * 400}]
        req = SimpleNamespace(contexts=ctx, conversation=SimpleNamespace(cid="a"))
        event = SimpleNamespace(unified_msg_origin="private:test")
        asyncio.run(plugin.on_llm_request(event, req))
        self.assertIn("历史工具回执已精简", ctx[1]["content"])
        ctx.append({"role": "assistant", "content": [{"type": "think", "think": "new-old-think"}]})
        plugin.config["enable_think_trim"] = True
        asyncio.run(plugin.on_llm_request(event, req))
        self.assertEqual(ctx[2]["content"][0]["think"], "")
        other = [_user_msg("old", old_dt), {"role": "tool", "content": "Y" * 400}]
        asyncio.run(plugin.on_llm_request(event, SimpleNamespace(
            contexts=other, conversation=SimpleNamespace(cid="b"))))
        self.assertIn("历史工具回执已精简", other[1]["content"])

    def test_29_unknown_date_does_not_mark_day_done_and_can_retry(self) -> None:
        plugin = plugin_mod.EbbinghausCachePlugin(context=None, config={
            "enable_day_trim": False, "enable_image_trim": False,
            "enable_think_trim": True, "enable_tool_trim": False,
            "trim_only_on_day_change": True,
        })
        msg = _user_msg("undated")
        ctx = [msg, {"role": "assistant", "content": [{"type": "think", "think": "old"}]}]
        req = SimpleNamespace(contexts=ctx)
        event = SimpleNamespace(unified_msg_origin="private:undated")
        asyncio.run(plugin.on_llm_request(event, req))
        self.assertEqual(ctx[1]["content"][0]["think"], "old")
        self.assertEqual(plugin._day_scoped_trim_done, {})
        old_dt = (plugin_mod.resolve_now() - timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S")
        msg["content"].append({"type": "text", "text": f"<system_reminder>Current datetime: {old_dt}</system_reminder>"})
        asyncio.run(plugin.on_llm_request(event, req))
        self.assertEqual(ctx[1]["content"][0]["think"], "")

    def test_30_begin_dialogs_no_save_preset_messages_are_protected(self) -> None:
        begin = _begin_dialog_msgs(18)
        self.assertEqual(len(begin), 36)
        ctx = list(begin) + [
            _user_msg("nov28-old", "2026-11-28 10:00"),
            _asst_msg("r1"),
            _user_msg("nov29", "2026-11-29 10:00"),
            _asst_msg("r2"),
            _user_msg("nov30", "2026-11-30 10:00"),
            _asst_msg("r3"),
            _user_msg("dec01", "2026-12-01 09:00"),
            _asst_msg("r4"),
        ]
        dropped, rem = plugin_mod.trim_contexts_by_ebbinghaus_days(
            ctx, keep_days=3, day_cutoff_hour=4, min_keep_turns=0,
            now=datetime(2026, 12, 1, 9, 5),
        )
        self.assertEqual(dropped, 2)
        self.assertEqual(rem, 42)
        self.assertEqual(ctx[:36], begin)
        self.assertTrue(all(m.get("_no_save") is True for m in ctx[:36]))
        self.assertEqual(ctx[36]["content"][0]["text"], "nov29")

        # 同一逻辑日再次调用不应再改动前缀
        snapshot = copy.deepcopy(ctx)
        self.assertEqual(
            plugin_mod.trim_contexts_by_ebbinghaus_days(
                ctx, keep_days=3, day_cutoff_hour=4, min_keep_turns=0,
                now=datetime(2026, 12, 1, 21, 0),
            ),
            (0, 0),
        )
        self.assertEqual(ctx, snapshot)

    def test_31_begin_dialogs_min_keep_and_system_mix_protected(self) -> None:
        begin = _begin_dialog_msgs(18)
        # 短历史 + 保底轮数不会切进 _no_save 区
        ctx_short = list(begin) + [
            _user_msg("old-a", "2026-11-10 10:00"),
            _asst_msg("oa"),
            _user_msg("old-b", "2026-11-10 11:00"),
            _asst_msg("ob"),
        ]
        snapshot = copy.deepcopy(ctx_short)
        dropped, rem = plugin_mod.trim_contexts_by_ebbinghaus_days(
            ctx_short, keep_days=3, day_cutoff_hour=4, min_keep_turns=40,
            now=datetime(2026, 11, 20, 12, 0),
        )
        self.assertEqual((dropped, rem), (0, 0))
        self.assertEqual(ctx_short, snapshot)
        self.assertEqual(ctx_short[:36], begin)

        # 长历史 + 保底轮数：回退只删保护区之后的旧消息
        ctx_long = list(begin)
        for i in range(10):
            ctx_long.append(_user_msg(f"old-{i}", f"2026-11-10 10:0{i}"))
            ctx_long.append(_asst_msg(f"ans-{i}"))
        dropped, rem = plugin_mod.trim_contexts_by_ebbinghaus_days(
            ctx_long, keep_days=3, day_cutoff_hour=4, min_keep_turns=4,
            now=datetime(2026, 11, 20, 12, 0),
        )
        self.assertEqual(dropped, 12)
        self.assertEqual(rem, 44)
        self.assertEqual(ctx_long[:36], begin)
        self.assertEqual(ctx_long[36]["content"][0]["text"], "old-6")

        # _no_save 与开头 system 混排都在保护区
        mixed_prefix = [
            {"role": "system", "content": "sys-1"},
            {"role": "user", "content": "preset-q", "_no_save": True},
            {"role": "assistant", "content": "preset-a", "_no_save": True},
            {"role": "system", "content": "sys-2"},
            {"role": "user", "content": "preset-q2", "_no_save": True},
            {"role": "assistant", "content": "preset-a2", "_no_save": True},
        ]
        ctx_mixed = list(mixed_prefix) + [
            _user_msg("nov28", "2026-11-28 10:00"),
            _asst_msg("r1"),
            _user_msg("dec01", "2026-12-01 09:00"),
            _asst_msg("r2"),
        ]
        dropped, rem = plugin_mod.trim_contexts_by_ebbinghaus_days(
            ctx_mixed, keep_days=3, day_cutoff_hour=4, min_keep_turns=0,
            now=datetime(2026, 12, 1, 9, 5),
        )
        self.assertEqual(dropped, 2)
        self.assertEqual(rem, 8)
        self.assertEqual(ctx_mixed[:6], mixed_prefix)
        self.assertEqual(ctx_mixed[6]["content"][0]["text"], "dec01")

    def test_32_trim_archive_capture_writes_jsonl_images_and_dedupes(self) -> None:
        with _temp_dir() as tmp:
            archive = plugin_mod.TrimArchive(
                archive_dir=tmp,
                images=True,
                keep_days=0,
                scope={"umo": "private:1", "conversation_id": "cid-1"},
                logical_day=date(2026, 12, 1),
            )
            raw_img = b"\x89PNG\r\n\x1a\nfake-png-bytes"
            img_url = _png_b64_url(raw_img)
            msg = {
                "role": "user",
                "content": [
                    {"type": "text", "text": "[Image from tool 'draw', path='/img/a.png']"},
                    {"type": "image_url", "image_url": {"url": img_url, "id": "/img/a.png"}},
                ],
            }
            original_snapshot = copy.deepcopy(msg)
            expected_canonical = json.dumps(
                msg, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            )
            expected_sha = hashlib.sha256(expected_canonical.encode("utf-8")).hexdigest()
            expected_img_sha = hashlib.sha256(raw_img).hexdigest()

            self.assertTrue(archive.capture(msg, "image_trim"))
            # 归档不得修改原消息对象
            self.assertEqual(msg, original_snapshot)

            jsonl_path = Path(tmp) / "2026-12-01.jsonl"
            self.assertTrue(jsonl_path.is_file())
            lines = jsonl_path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 1)
            row = json.loads(lines[0])
            self.assertEqual(row["schema"], 1)
            self.assertEqual(row["logical_date"], "2026-12-01")
            self.assertEqual(row["reason"], "image_trim")
            self.assertEqual(row["scope"], {"umo": "private:1", "conversation_id": "cid-1"})
            self.assertEqual(row["sha256"], expected_sha)
            self.assertIn("T", row["archived_at"])
            rel_path = f"images/{expected_img_sha}.png"
            self.assertEqual(row["message"]["content"][1]["image_url"]["url"], rel_path)
            self.assertEqual(
                row["images"],
                [{
                    "part_index": 1,
                    "sha256": expected_img_sha,
                    "mime": "image/png",
                    "ext": "png",
                    "path": rel_path,
                }],
            )
            image_path = Path(tmp) / "images" / f"{expected_img_sha}.png"
            self.assertEqual(image_path.read_bytes(), raw_img)

            # 同一 logical_date 相同 sha 只写一次；新实例读已有 JSONL 去重
            self.assertFalse(archive.capture(msg, "image_trim"))
            self.assertEqual(len(jsonl_path.read_text(encoding="utf-8").splitlines()), 1)
            archive2 = plugin_mod.TrimArchive(
                archive_dir=tmp, logical_day=date(2026, 12, 1)
            )
            self.assertFalse(archive2.capture(msg, "day_trim"))

            # 跳过 _no_save
            no_save_msg = {"role": "user", "content": "预设", "_no_save": True}
            self.assertFalse(archive.capture(no_save_msg, "day_trim"))
            self.assertEqual(len(jsonl_path.read_text(encoding="utf-8").splitlines()), 1)

            # 不同消息可继续写入
            msg2 = {"role": "assistant", "content": [{"type": "text", "text": "hello"}]}
            self.assertTrue(archive.capture(msg2, "think_trim"))
            lines = jsonl_path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 2)
            row2 = json.loads(lines[1])
            self.assertEqual(row2["reason"], "think_trim")
            self.assertEqual(row2["sha256"], hashlib.sha256(
                json.dumps(msg2, ensure_ascii=False, sort_keys=True,
                           separators=(",", ":")).encode("utf-8")
            ).hexdigest())

    def test_33_trim_archive_images_disabled_keep_days_and_message_objects(self) -> None:
        with _temp_dir() as tmp:
            raw_img = b"\xff\xd8fake-jpeg"
            img_url = "data:image/jpeg;base64," + base64.b64encode(raw_img).decode("ascii")
            msg = {
                "role": "user",
                "content": [{"type": "image_url", "image_url": {"url": img_url}}],
            }
            archive = plugin_mod.TrimArchive(
                archive_dir=tmp, images=False, keep_days=0,
                scope={"umo": "u"}, logical_day=date(2026, 12, 1),
            )
            self.assertTrue(archive.capture(msg, "image_trim"))
            row = json.loads(
                (Path(tmp) / "2026-12-01.jsonl")
                .read_text(encoding="utf-8")
                .splitlines()[0]
            )
            self.assertEqual(
                row["message"]["content"][0]["image_url"]["url"],
                "[image not archived]",
            )
            self.assertEqual(row["images"], [])
            self.assertFalse((Path(tmp) / "images").exists())

            # 对象形态（Message-like）也能归档成纯 dict
            class ObjPart:
                def __init__(self) -> None:
                    self.type = "text"
                    self.text = "obj-text"

            class ObjMsg:
                def __init__(self) -> None:
                    self.role = "assistant"
                    self.content = [ObjPart()]

            archive_obj = plugin_mod.TrimArchive(
                archive_dir=tmp, logical_day=date(2026, 12, 2),
            )
            self.assertTrue(archive_obj.capture(ObjMsg(), "think_trim"))
            row_obj = json.loads(
                (Path(tmp) / "2026-12-02.jsonl")
                .read_text(encoding="utf-8")
                .splitlines()[0]
            )
            self.assertEqual(
                row_obj["message"],
                {"role": "assistant", "content": [{"type": "text", "text": "obj-text"}]},
            )

            # keep_days 清理：删过期 JSONL 与孤儿图片，保留仍被引用的图片
            kd_dir = Path(tmp) / "keep"
            (kd_dir / "images").mkdir(parents=True)
            old_raw = b"old-image"
            old_img_name = f"{hashlib.sha256(old_raw).hexdigest()}.png"
            (kd_dir / "images" / old_img_name).write_bytes(old_raw)
            keep_raw = b"keep-image"
            keep_img_name = f"{hashlib.sha256(keep_raw).hexdigest()}.png"
            (kd_dir / "images" / keep_img_name).write_bytes(keep_raw)
            orphan_name = "orphan.png"
            (kd_dir / "images" / orphan_name).write_bytes(b"orphan")
            (kd_dir / "2026-11-20.jsonl").write_text(
                json.dumps({"sha256": "x", "images": [{"path": f"images/{old_img_name}"}]}) + "\n",
                encoding="utf-8",
            )
            (kd_dir / "2026-12-01.jsonl").write_text(
                json.dumps({"sha256": "y", "images": [{"path": f"images/{keep_img_name}"}]}) + "\n",
                encoding="utf-8",
            )
            kd_archive = plugin_mod.TrimArchive(
                archive_dir=kd_dir, keep_days=5, logical_day=date(2026, 12, 3),
            )
            self.assertTrue(kd_archive.capture({"role": "user", "content": "new"}, "day_trim"))
            self.assertFalse((kd_dir / "2026-11-20.jsonl").exists())
            self.assertTrue((kd_dir / "2026-12-01.jsonl").exists())
            self.assertTrue((kd_dir / "2026-12-03.jsonl").exists())
            self.assertFalse((kd_dir / "images" / old_img_name).exists())
            self.assertFalse((kd_dir / "images" / orphan_name).exists())
            self.assertTrue((kd_dir / "images" / keep_img_name).exists())

    def test_34_archive_failure_is_fail_closed_in_trim_functions(self) -> None:
        with _temp_dir() as tmp:
            blocked = Path(tmp) / "blocked"
            blocked.write_text("not a directory", encoding="utf-8")

            def make_archive() -> object:
                return plugin_mod.TrimArchive(
                    archive_dir=blocked, scope={"umo": "u"},
                    logical_day=date(2026, 12, 1),
                )

            # day_trim
            ctx = [
                _user_msg("old", "2026-11-28 10:00"),
                _asst_msg("r1"),
                _user_msg("new", "2026-12-01 09:00"),
                _asst_msg("r2"),
            ]
            snapshot = copy.deepcopy(ctx)
            with self.assertRaises(plugin_mod.ArchiveError):
                plugin_mod.trim_contexts_by_ebbinghaus_days(
                    ctx, keep_days=3, day_cutoff_hour=4, min_keep_turns=0,
                    now=datetime(2026, 12, 1, 9, 5), archive=make_archive(),
                )
            self.assertEqual(ctx, snapshot)

            # image_trim
            ctx_img = [
                {"role": "user", "content": [
                    {"type": "text", "text": "[Image from tool 'draw', path='/img/a.png']"},
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64," + "A" * 64}},
                ]},
            ]
            snapshot_img = copy.deepcopy(ctx_img)
            with self.assertRaises(plugin_mod.ArchiveError):
                plugin_mod.trim_base64_images(
                    ctx_img, keep_recent=0, placeholder_mode="path",
                    archive=make_archive(),
                )
            self.assertEqual(ctx_img, snapshot_img)

            # think_trim / latest assistant think
            ctx_think = [
                {"role": "assistant", "content": [{"type": "think", "think": "old-think"}]},
            ]
            snapshot_think = copy.deepcopy(ctx_think)
            with self.assertRaises(plugin_mod.ArchiveError):
                plugin_mod.trim_old_thinking(ctx_think, archive=make_archive())
            self.assertEqual(ctx_think, snapshot_think)
            with self.assertRaises(plugin_mod.ArchiveError):
                plugin_mod.trim_latest_assistant_thinking(ctx_think, archive=make_archive())
            self.assertEqual(ctx_think, snapshot_think)

            # tool_trim
            ctx_tool = [{"role": "tool", "content": "X" * 400}]
            snapshot_tool = copy.deepcopy(ctx_tool)
            with self.assertRaises(plugin_mod.ArchiveError):
                plugin_mod.trim_old_tool_results(
                    ctx_tool, max_chars=100, archive=make_archive()
                )
            self.assertEqual(ctx_tool, snapshot_tool)

    def test_35_archive_failure_hook_skips_trims_without_raising(self) -> None:
        with _temp_dir() as tmp:
            blocked = Path(tmp) / "blocked"
            blocked.write_text("file-not-dir", encoding="utf-8")
            now = plugin_mod.resolve_now()
            old_dt = (now - timedelta(days=4)).strftime("%Y-%m-%d %H:%M:%S")
            yest_dt = (now - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
            today_dt = now.strftime("%Y-%m-%d %H:%M:%S")
            ctx = [
                _user_msg("ancient", old_dt),
                _asst_msg("old-r"),
                _user_msg("yesterday", yest_dt),
                {"role": "assistant", "content": [{"type": "think", "think": "old-think"}]},
                {"role": "tool", "content": "X" * 400},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "[Image from tool 'draw', path='/img/x.png']"},
                        {"type": "image_url", "image_url": {"url": "data:image/png;base64," + "A" * 200}},
                    ],
                },
                _asst_msg("done"),
                _user_msg("today", today_dt),
                {"role": "assistant", "content": [{"type": "think", "think": "today-think"}]},
            ]
            snapshot = copy.deepcopy(ctx)
            plugin = plugin_mod.EbbinghausCachePlugin(context=None, config={
                "enable_trim_archive": True,
                "archive_dir": str(blocked),
                "enable_day_trim": True, "keep_days": 3, "day_cutoff_hour": 4,
                "min_keep_turns": 0, "enable_image_trim": True,
                "keep_recent_images": 0, "enable_think_trim": True,
                "enable_tool_trim": True, "trim_only_on_day_change": True,
                "max_tool_result_chars": 100,
            })
            req = SimpleNamespace(contexts=ctx, conversation=SimpleNamespace(cid="cid"))
            event = SimpleNamespace(unified_msg_origin="private:archive-fail")
            asyncio.run(plugin.on_llm_request(event, req))
            # 任一归档失败都不得裁剪，也不得抛到外层
            self.assertEqual(ctx, snapshot)
            # 归档失败不标记跨日门控，后续请求仍可重试
            self.assertEqual(plugin._day_scoped_trim_done, {})

    def test_36_hook_archive_records_day_image_think_and_tool_trims(self) -> None:
        with _temp_dir() as tmp:
            now = plugin_mod.resolve_now()
            old_dt = (now - timedelta(days=4)).strftime("%Y-%m-%d %H:%M:%S")
            yest_dt = (now - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
            today_dt = now.strftime("%Y-%m-%d %H:%M:%S")
            raw_img = b"\x89PNG\r\nfake-image-for-hook"
            img_url = _png_b64_url(raw_img)
            ctx = [
                _user_msg("ancient", old_dt),
                _asst_msg("old-r"),
                _user_msg("yesterday", yest_dt),
                {"role": "assistant", "content": [{"type": "think", "think": "old-think-draft"}]},
                {"role": "tool", "tool_call_id": "c1", "content": "T" * 400},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "[Image from tool 'draw', path='/img/y.png']"},
                        {"type": "image_url", "image_url": {"url": img_url}},
                    ],
                },
                _asst_msg("done"),
                _user_msg("today", today_dt),
                {"role": "assistant", "content": [{"type": "think", "think": "today-think"}]},
            ]
            plugin = plugin_mod.EbbinghausCachePlugin(context=None, config={
                "enable_trim_archive": True,
                "archive_dir": tmp,
                "enable_day_trim": True, "keep_days": 3, "day_cutoff_hour": 4,
                "min_keep_turns": 0, "enable_image_trim": True,
                "keep_recent_images": 0, "image_placeholder_mode": "path",
                "enable_think_trim": True, "enable_tool_trim": True,
                "trim_only_on_day_change": True, "max_tool_result_chars": 100,
            })
            req = SimpleNamespace(contexts=ctx, conversation=SimpleNamespace(cid="cid-hook"))
            event = SimpleNamespace(unified_msg_origin="private:hook")
            asyncio.run(plugin.on_llm_request(event, req))

            # 裁剪本身照常生效（跨日删 2 条后，剩余 7 条）
            self.assertEqual(len(ctx), 7)
            self.assertEqual(ctx[0]["content"][0]["text"], "yesterday")
            self.assertEqual(ctx[1]["content"][0]["think"], "")
            self.assertIn("历史工具回执已精简", ctx[2]["content"])
            self.assertEqual(ctx[3]["content"][1]["type"], "text")
            self.assertEqual(ctx[3]["content"][1]["text"], "[图片已存档: /img/y.png]")
            self.assertEqual(ctx[6]["content"][0]["think"], "today-think")

            logical_day = plugin_mod.logical_date(now, 4).isoformat()
            jsonl_path = Path(tmp) / f"{logical_day}.jsonl"
            rows = [
                json.loads(line)
                for line in jsonl_path.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            by_reason: dict[str, list[dict]] = {}
            for row in rows:
                by_reason.setdefault(row["reason"], []).append(row)
            self.assertEqual(len(by_reason.get("day_trim", [])), 2)
            self.assertEqual(len(by_reason.get("image_trim", [])), 1)
            self.assertEqual(len(by_reason.get("think_trim", [])), 1)
            self.assertEqual(len(by_reason.get("tool_trim", [])), 1)
            for row in rows:
                self.assertEqual(row["logical_date"], logical_day)
                self.assertEqual(
                    row["scope"],
                    {"umo": "private:hook", "conversation_id": "cid-hook"},
                )

            # 归档记录的是裁剪前原文（图片已解码入 images/ 并替换为相对路径）
            img_row = by_reason["image_trim"][0]
            img_sha = hashlib.sha256(raw_img).hexdigest()
            rel_path = f"images/{img_sha}.png"
            self.assertEqual(img_row["message"]["content"][1]["image_url"]["url"], rel_path)
            self.assertEqual(len(img_row["images"]), 1)
            self.assertEqual(img_row["images"][0]["sha256"], img_sha)
            self.assertEqual(img_row["images"][0]["path"], rel_path)
            self.assertEqual((Path(tmp) / "images" / f"{img_sha}.png").read_bytes(), raw_img)
            think_row = by_reason["think_trim"][0]
            self.assertEqual(think_row["message"]["content"][0]["think"], "old-think-draft")
            tool_row = by_reason["tool_trim"][0]
            self.assertEqual(tool_row["message"]["content"], "T" * 400)
            day_rows = by_reason["day_trim"]
            self.assertEqual({r["message"]["role"] for r in day_rows}, {"user", "assistant"})

    def test_37_trim_archive_config_defaults_and_schema(self) -> None:
        plugin = plugin_mod.EbbinghausCachePlugin(context=None, config={})
        settings = plugin._read_settings()
        self.assertFalse(settings["enable_trim_archive"])
        self.assertEqual(settings["archive_dir"], "")
        self.assertTrue(settings["archive_images"])
        self.assertEqual(settings["archive_keep_days"], 0)
        # 既有默认值未被 0.3.2 改动
        self.assertEqual(settings["keep_days"], 3)
        self.assertEqual(settings["day_cutoff_hour"], 4)
        self.assertEqual(settings["min_keep_turns"], 40)
        self.assertTrue(settings["enable_tool_trim"])
        self.assertTrue(settings["enable_image_trim"])
        self.assertEqual(settings["max_tool_result_chars"], 600)

        plugin.config.update({
            "enable_trim_archive": "true",
            "archive_dir": "  /tmp/arch  ",
            "archive_images": "false",
            "archive_keep_days": 99999,
        })
        updated = plugin._read_settings()
        self.assertTrue(updated["enable_trim_archive"])
        self.assertEqual(updated["archive_dir"], "/tmp/arch")
        self.assertFalse(updated["archive_images"])
        self.assertEqual(updated["archive_keep_days"], 3650)

        schema_path = Path(__file__).resolve().parents[1] / "_conf_schema.json"
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
        for key in ("enable_trim_archive", "archive_dir", "archive_images", "archive_keep_days"):
            self.assertIn(key, schema)
        self.assertIs(schema["enable_trim_archive"]["default"], False)
        self.assertEqual(schema["archive_dir"]["default"], "")
        self.assertIs(schema["archive_images"]["default"], True)
        self.assertEqual(schema["archive_keep_days"]["default"], 0)

    def test_38_archive_enabled_with_think_trim_off_still_trims_day_image_tool(self) -> None:
        with _temp_dir() as tmp:
            now = plugin_mod.resolve_now()
            old_dt = (now - timedelta(days=4)).strftime("%Y-%m-%d %H:%M:%S")
            yest_dt = (now - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
            today_dt = now.strftime("%Y-%m-%d %H:%M:%S")
            ctx = [
                _user_msg("ancient", old_dt),
                _asst_msg("old-r"),
                _user_msg("yesterday", yest_dt),
                {"role": "assistant", "content": [{"type": "think", "think": "old-think-keep"}]},
                {"role": "tool", "content": "T" * 400},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "[Image from tool 'draw', path='/img/z.png']"},
                        {"type": "image_url", "image_url": {"url": _png_b64_url(b"z-img")}},
                    ],
                },
                _asst_msg("done"),
                _user_msg("today", today_dt),
            ]
            plugin = plugin_mod.EbbinghausCachePlugin(context=None, config={
                "enable_trim_archive": True, "archive_dir": tmp,
                "enable_day_trim": True, "keep_days": 3, "day_cutoff_hour": 4,
                "min_keep_turns": 0, "enable_image_trim": True,
                "keep_recent_images": 0, "enable_think_trim": False,
                "enable_tool_trim": True, "trim_only_on_day_change": True,
                "max_tool_result_chars": 100,
            })
            req = SimpleNamespace(contexts=ctx, conversation=SimpleNamespace(cid="cid-off"))
            event = SimpleNamespace(unified_msg_origin="private:off")
            asyncio.run(plugin.on_llm_request(event, req))
            self.assertEqual(ctx[0]["content"][0]["text"], "yesterday")
            self.assertEqual(ctx[1]["content"][0]["think"], "old-think-keep")
            self.assertIn("历史工具回执已精简", ctx[2]["content"])
            self.assertEqual(ctx[3]["content"][1]["type"], "text")
            logical_day = plugin_mod.logical_date(now, 4).isoformat()
            rows = [
                json.loads(line)
                for line in (Path(tmp) / f"{logical_day}.jsonl")
                .read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            reasons = {row["reason"] for row in rows}
            self.assertEqual(reasons, {"day_trim", "image_trim", "tool_trim"})
            # 关闭思考裁剪时最终 think 也不清理
            run_context = SimpleNamespace(messages=[
                {"role": "assistant", "content": [{"type": "think", "think": "final-keep"}]}
            ])
            asyncio.run(plugin.on_agent_done(None, run_context, SimpleNamespace(role="assistant")))
            self.assertEqual(run_context.messages[0]["content"][0]["think"], "final-keep")

    def test_39_agent_done_archives_final_think_and_fails_closed(self) -> None:
        with _temp_dir() as tmp:
            plugin = plugin_mod.EbbinghausCachePlugin(context=None, config={
                "enable_think_trim": True, "trim_only_on_day_change": True,
                "enable_trim_archive": True, "archive_dir": tmp,
            })
            final = {"role": "assistant", "content": [{"type": "think", "think": "final-draft"}]}
            run_context = SimpleNamespace(messages=[final])
            asyncio.run(plugin.on_agent_done(
                SimpleNamespace(unified_msg_origin="private:done"),
                run_context, SimpleNamespace(role="assistant"),
            ))
            self.assertEqual(final["content"][0]["think"], "")
            logical_day = plugin_mod.logical_date(plugin_mod.resolve_now(), 4).isoformat()
            rows = [
                json.loads(line)
                for line in (Path(tmp) / f"{logical_day}.jsonl")
                .read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["reason"], "final_think")
            self.assertEqual(rows[0]["scope"]["umo"], "private:done")
            self.assertEqual(rows[0]["message"]["content"][0]["think"], "final-draft")

            # 归档失败：跳过清空、不抛异常
            blocked = Path(tmp) / "blocked"
            blocked.write_text("x", encoding="utf-8")
            plugin.config["archive_dir"] = str(blocked)
            final2 = {"role": "assistant", "content": [{"type": "think", "think": "keep-draft"}]}
            run2 = SimpleNamespace(messages=[final2])
            asyncio.run(plugin.on_agent_done(
                SimpleNamespace(unified_msg_origin="private:done"),
                run2, SimpleNamespace(role="assistant"),
            ))
            self.assertEqual(final2["content"][0]["think"], "keep-draft")


    def test_40_semantic_json_compaction_keeps_state_effect_and_is_valid_json(self) -> None:
        raw = _phone_receipt(with_tail=False)
        out, saved = plugin_mod.smart_compact_tool_text(raw, 800, "demo_phone_step")
        self.assertGreater(saved, 0)
        self.assertLessEqual(len(out), 800)
        self.assertEqual(
            json.dumps(json.loads(out), ensure_ascii=False, separators=(",", ":")), out
        )
        obj = json.loads(out)
        self.assertEqual(obj["state"], "succeeded")
        self.assertEqual(obj["effect"], "committed")
        self.assertEqual(obj["action"], "tap")
        self.assertIn("点击 (360,501)", obj["detail"])
        self.assertEqual(obj["_trimmed_by"], "ebbinghaus_cache")
        self.assertEqual(obj["_orig_chars"], len(raw))
        self.assertIn("prompt_text", obj["observation"])
        for noise in ("elements", "nodes", "ui_tree", "tree", "raw", "_images",
                      "screenshot_base64"):
            self.assertNotIn(noise, obj)
            self.assertNotIn('"' + noise + '"', out)
        self.assertNotIn("elements", obj["observation"])
        # 幂等：二次进入直接返回原文并 saved=0；同输入输出确定
        self.assertEqual(
            plugin_mod.smart_compact_tool_text(out, 800, "demo_phone_step"), (out, 0)
        )
        out_again, _ = plugin_mod.smart_compact_tool_text(raw, 800, "demo_phone_step")
        self.assertEqual(out, out_again)
        # 低于预算的原文不动
        self.assertEqual(plugin_mod.smart_compact_tool_text('{"ok":true}', 100), ('{"ok":true}', 0))

    def test_41_semantic_wrappers_fenced_embedded_and_tiny_fallback(self) -> None:
        nl = chr(10)
        fenced = (
            "结果如下：" + nl + "```json" + nl
            + json.dumps({"state": "failed", "reason": "连接超时", "error": "timeout",
                          "payload": {"raw": "X" * 1000}}, ensure_ascii=False)
            + nl + "```" + nl + "请稍后再试。"
        )
        out, saved = plugin_mod.smart_compact_tool_text(fenced, 400)
        self.assertGreater(saved, 0)
        self.assertLessEqual(len(out), 400)
        obj = json.loads(out)
        self.assertEqual(obj["state"], "failed")
        self.assertEqual(obj["reason"], "连接超时")
        self.assertEqual(obj["error"], "timeout")
        self.assertNotIn("payload", obj)
        self.assertIn("_prefix", obj)
        self.assertIn("_suffix", obj)
        self.assertFalse(out.lstrip().startswith("```"))

        embedded = (
            "MineAstr AI 陪伴会话：" + nl
            + '{"ok": false, "error": "当前没有已连接的 Minecraft 服务器", "debug": "' + "x" * 600 + '"}'
            + nl + "（系统提示：请检查连接）"
        )
        out2, saved2 = plugin_mod.smart_compact_tool_text(embedded, 200)
        self.assertGreater(saved2, 0)
        self.assertLessEqual(len(out2), 200)
        obj2 = json.loads(out2)
        self.assertFalse(obj2["ok"])
        self.assertEqual(obj2["error"], "当前没有已连接的 Minecraft 服务器")
        self.assertEqual(obj2["_orig_chars"], len(embedded))
        self.assertNotIn("debug", obj2)

        # 极小预算降级为纯文本标记（合法缩减，不切断结构）
        tiny, _ = plugin_mod.smart_compact_tool_text(_phone_receipt(with_tail=False), 40)
        self.assertLessEqual(len(tiny), 40)
        self.assertIn(plugin_mod._TOOL_TRIM_MARKER, tiny)
        self.assertFalse(tiny.startswith("{"))
        self.assertEqual(plugin_mod.smart_compact_tool_text(tiny, 40), (tiny, 0))

    def test_42_tool_budget_tiers_and_tool_call_id_lookup(self) -> None:
        self.assertEqual(plugin_mod.tool_result_budget("demo_phone_step", 600), 800)
        self.assertEqual(plugin_mod.tool_result_budget("phone.step", 600), 800)
        self.assertEqual(plugin_mod.tool_result_budget("demo_image_edit", 600), 400)
        self.assertEqual(plugin_mod.tool_result_budget("demo_image_generate", 600), 400)
        self.assertEqual(plugin_mod.tool_result_budget("watch_video", 600), 800)
        self.assertEqual(plugin_mod.tool_result_budget("bili_parse_video", 600), 800)
        self.assertEqual(plugin_mod.tool_result_budget("some_other_tool", 600), 600)
        self.assertEqual(plugin_mod.tool_result_budget("some_other_tool", 300), 300)
        self.assertEqual(plugin_mod.tool_result_budget("some_other_tool", 50), 100)
        self.assertEqual(plugin_mod.tool_result_budget(None, 600), 600)

        phone_raw = _phone_receipt(with_tail=False)
        image_raw = json.dumps({
            "state": "succeeded", "effect": "committed", "ok": True,
            "status_summary": "图片已投递，不要重复调用。",
            "artifact_ids": ["imgart_x"],
            "invocation_id": "native-tool-" + "a" * 60,
            "receipt_ref": "imgreceipt_" + "b" * 30,
            "payload": {"native": {"artifacts": [{"artifact_id": "imgart_x"}],
                                   "result": {"delivered": True}}, "raw": "Z" * 1500},
        }, ensure_ascii=False)
        long_lines = ["watch_video 普通行 " + str(i) + "：" + "内容" * 30 for i in range(60)]
        for i in (5, 15, 25, 35, 45, 55):
            long_lines[i] = f"关键结果行 {i}：状态 state=failed，原因=第{i}段失败，请重试"
        long_text = chr(10).join(long_lines)
        other_raw = json.dumps({
            "state": "succeeded",
            "status_summary": "S" * 200,
            "reason": "R" * 200,
            "result": {"summary": "U" * 200, "detail": "D" * 200},
        }, ensure_ascii=False)
        contexts = [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": [{"type": "text", "text": "ok"}],
             "tool_calls": [
                 {"id": "c_phone", "function": {"name": "demo_phone_step", "arguments": "{}"}},
                 {"id": "c_img", "function": {"name": "demo_image_edit", "arguments": "{}"}},
             ]},
            {"role": "tool", "tool_call_id": "c_phone", "content": phone_raw},
            {"role": "tool", "tool_call_id": "c_img", "content": image_raw},
            {"role": "assistant", "content": [{"type": "text", "text": "ok"}],
             "tool_calls": [
                 {"id": "c_watch", "function": {"name": "watch_video", "arguments": "{}"}},
                 {"id": "c_other", "function": {"name": "some_other_tool", "arguments": "{}"}},
             ]},
            {"role": "tool", "tool_call_id": "c_watch", "content": long_text},
            {"role": "tool", "tool_call_id": "c_other", "content": other_raw},
        ]
        trimmed, saved = plugin_mod.trim_old_tool_results(contexts, max_chars=600)
        self.assertEqual(trimmed, 4)
        self.assertGreater(saved, 0)
        self.assertLessEqual(len(contexts[2]["content"]), 800)
        self.assertGreater(len(contexts[2]["content"]), 400)  # phone 档 800 而非 400/600
        self.assertLessEqual(len(contexts[3]["content"]), 400)
        self.assertLessEqual(len(contexts[5]["content"]), 800)
        self.assertGreater(len(contexts[5]["content"]), 400)  # 长文本 800 档
        self.assertIn("关键结果行 55", contexts[5]["content"])
        self.assertLessEqual(len(contexts[6]["content"]), 600)
        self.assertGreater(len(contexts[6]["content"]), 400)  # 其余回退配置 600
        img_obj = json.loads(contexts[3]["content"])
        self.assertEqual(img_obj["state"], "succeeded")
        self.assertEqual(img_obj["_orig_chars"], len(image_raw))
        self.assertNotIn("payload", img_obj)
        self.assertNotIn("invocation_id", img_obj)
        self.assertIn("status_summary", img_obj)
        self.assertEqual(plugin_mod.trim_old_tool_results(contexts, max_chars=600), (0, 0))

    def test_43_non_json_head_tail_key_lines_and_unicode_escape_safety(self) -> None:
        nl = chr(10)
        lines = ["普通日志行 " + str(i) + ": " + "内容" * 20 for i in range(1, 120)]
        lines[60] = "结果：失败，错误原因=连接超时，state=failed"
        raw = nl.join(lines)
        out, saved = plugin_mod.smart_compact_tool_text(raw, 400)
        self.assertGreater(saved, 0)
        self.assertLessEqual(len(out), 400)
        self.assertIn(plugin_mod._TOOL_TRIM_MARKER, out)
        self.assertIn("结果：失败，错误原因=连接超时", out)
        self.assertIn("普通日志行 1", out)
        self.assertIn("普通日志行 119", out)
        self.assertIn(nl, out)  # 真实换行，而非字面量反斜杠 n
        self.assertNotIn(chr(92), out)
        self.assertEqual(plugin_mod.smart_compact_tool_text(out, 400), (out, 0))

        esc = chr(92) + "u4f60"
        escaped = "A" * 50 + esc * 100 + "B" * 50
        head = plugin_mod._safe_head(escaped, 56)
        tail = plugin_mod._safe_tail(escaped, 56)
        self.assertFalse(head.endswith(chr(92)))
        self.assertFalse(tail.startswith("u4f60"))
        for limit in (120, 180, 240):
            bounded, _ = plugin_mod.smart_compact_tool_text(escaped, limit)
            self.assertLessEqual(len(bounded), limit)
            self.assertEqual(plugin_mod.smart_compact_tool_text(bounded, limit), (bounded, 0))

    def test_44_content_list_tool_trim_keeps_image_parts(self) -> None:
        raw = _phone_receipt(with_tail=False)
        image_part = {"type": "image_url",
                      "image_url": {"url": "data:image/png;base64," + "A" * 200}}
        content = [
            {"type": "text", "text": raw},
            image_part,
            {"type": "text", "text": "short text"},
        ]
        snapshot = copy.deepcopy(content)
        new_content, saved = plugin_mod.compact_tool_content(content, 300, "demo_phone_step")
        self.assertGreater(saved, 0)
        self.assertIsInstance(new_content, list)
        self.assertEqual(len(new_content), 3)
        self.assertEqual(new_content[1], image_part)
        self.assertEqual(new_content[2], snapshot[2])
        self.assertLessEqual(len(new_content[0]["text"]), 300)
        self.assertEqual(
            json.dumps(json.loads(new_content[0]["text"]), ensure_ascii=False, separators=(",", ":")),
            new_content[0]["text"],
        )
        self.assertEqual(content, snapshot)  # 不修改输入

        contexts = [
            {"role": "assistant", "content": [{"type": "text", "text": "ok"}],
             "tool_calls": [{"id": "c_1", "function": {
                 "name": "demo_phone_step", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c_1", "content": content},
            {"role": "user", "content": [{"type": "text", "text": "A" * 2000}]},
        ]
        trimmed, saved2 = plugin_mod.trim_old_tool_results(contexts, max_chars=300)
        self.assertEqual(trimmed, 1)
        self.assertGreater(saved2, 0)
        self.assertEqual(contexts[1]["content"][1]["type"], "image_url")
        self.assertEqual(
            contexts[1]["content"][1]["image_url"]["url"], "data:image/png;base64," + "A" * 200
        )
        self.assertLessEqual(len(contexts[1]["content"][0]["text"]), 800)
        self.assertEqual(contexts[2]["content"][0]["text"], "A" * 2000)

    def test_45_tool_name_lookup_uses_nearest_preceding_assistant(self) -> None:
        contexts = [
            {"role": "assistant", "content": [], "tool_calls": [
                {"id": "dup", "function": {"name": "old_tool", "arguments": "{}"}},
            ]},
            {"role": "tool", "tool_call_id": "dup", "content": "old result"},
            {"role": "user", "content": "next"},
            {"role": "assistant", "content": [], "tool_calls": [
                {"id": "dup", "function": {"name": "demo_phone_step", "arguments": "{}"}},
                {"id": "img1", "function": {"name": "demo_image_generate", "arguments": "{}"}},
            ]},
            {"role": "tool", "tool_call_id": "dup", "content": _phone_receipt(with_tail=False)},
            {"role": "tool", "tool_call_id": "img1", "content": json.dumps(
                {"state": "succeeded", "detail": "D" * 1500})},
            {"role": "tool", "name": "explicit_name", "content": "E" * 900},
        ]
        names = plugin_mod.collect_tool_names(contexts)
        self.assertEqual(names.get("dup"), "demo_phone_step")
        self.assertEqual(names.get("img1"), "demo_image_generate")
        trimmed, _saved = plugin_mod.trim_old_tool_results(contexts, max_chars=300)
        self.assertEqual(trimmed, 3)
        self.assertLessEqual(len(contexts[4]["content"]), 800)
        self.assertGreater(len(contexts[4]["content"]), 400)
        self.assertLessEqual(len(contexts[5]["content"]), 400)
        self.assertLessEqual(len(contexts[6]["content"]), 300)

    def test_46_thinking_trim_skips_no_save_messages_and_parts(self) -> None:
        class ObjThinkPart:
            def __init__(self, think: str) -> None:
                self.type = "think"
                self.think = think
                self.encrypted = None

        class ObjMsg:
            def __init__(self, think: str) -> None:
                self.role = "assistant"
                self.content = [ObjThinkPart(think)]
                self._no_save = True

        protected_msg = {
            "role": "assistant",
            "_no_save": True,
            "content": [{"type": "think", "think": "preset-think"}],
            "reasoning_content": "preset-rc",
        }
        normal = {
            "role": "assistant",
            "content": [
                {"type": "think", "think": "protected-part-think", "_no_save": True},
                {"type": "think", "think": "plain-think"},
            ],
            "reasoning_content": "plain-rc",
        }
        obj_protected = ObjMsg("obj-preset-think")
        ctx = [protected_msg, normal, obj_protected]
        trimmed, saved = plugin_mod.trim_old_thinking(ctx)
        self.assertEqual(trimmed, 1)
        self.assertGreater(saved, 0)
        self.assertEqual(protected_msg["content"][0]["think"], "preset-think")
        self.assertEqual(protected_msg["reasoning_content"], "preset-rc")
        self.assertEqual(normal["content"][0]["think"], "protected-part-think")
        self.assertEqual(normal["content"][1]["think"], "")
        self.assertEqual(normal["reasoning_content"], "")
        self.assertEqual(obj_protected.content[0].think, "obj-preset-think")

    def test_47_tool_trim_skips_no_save_messages_and_parts(self) -> None:
        big = _phone_receipt(with_tail=False)
        protected_msg = {"role": "tool", "_no_save": True, "content": big}
        normal = {
            "role": "tool",
            "content": [
                {"type": "text", "text": big, "_no_save": True},
                {"type": "text", "text": "Z" * 2000},
            ],
        }

        class ObjTool:
            role = "tool"
            content = big
            _no_save = True

        obj_protected = ObjTool()
        ctx = [protected_msg, normal, obj_protected]
        trimmed, saved = plugin_mod.trim_old_tool_results(ctx, max_chars=100)
        self.assertEqual(trimmed, 1)
        self.assertGreater(saved, 0)
        self.assertEqual(protected_msg["content"], big)
        self.assertEqual(normal["content"][0]["text"], big)
        self.assertLessEqual(len(normal["content"][1]["text"]), 100)
        self.assertEqual(obj_protected.content, big)

    def test_48_image_trim_skips_no_save_messages_and_parts(self) -> None:
        img_data = "data:image/png;base64," + "A" * 300
        protected_msg = {
            "role": "user", "_no_save": True,
            "content": [
                {"type": "text", "text": "[Image from tool 'draw', path='/img/p.png']"},
                {"type": "image_url", "image_url": {"url": img_data}},
            ],
        }
        normal = {
            "role": "user",
            "content": [
                {"type": "text", "text": "[Image from tool 'draw', path='/img/n.png']"},
                {"type": "image_url", "image_url": {"url": img_data}, "_no_save": True},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64," + "B" * 300}},
            ],
        }

        class ObjMsg:
            role = "user"
            _no_save = True

            def __init__(self) -> None:
                self.content = [
                    {"type": "text", "text": "[Image from tool 'draw', path='/img/o.png']"},
                    {"type": "image_url",
                     "image_url": {"url": "data:image/png;base64," + "C" * 300}},
                ]

        obj_msg = ObjMsg()
        ctx = [protected_msg, normal, obj_msg]
        trimmed, saved = plugin_mod.trim_base64_images(ctx, keep_recent=0, placeholder_mode="path")
        self.assertEqual(trimmed, 1)
        self.assertGreater(saved, 0)
        self.assertEqual(protected_msg["content"][1]["type"], "image_url")
        self.assertEqual(protected_msg["content"][1]["image_url"]["url"], img_data)
        self.assertEqual(normal["content"][1]["type"], "image_url")
        self.assertEqual(normal["content"][2]["type"], "text")
        self.assertEqual(normal["content"][2]["text"], "[图片已存档: /img/n.png]")
        self.assertEqual(obj_msg.content[1]["type"], "image_url")

    def test_49_turn_start_predicates_exclude_non_dialog_users(self) -> None:
        dt = "2026-12-01 08:00"
        clean_dated = _user_msg("hello", dt)
        self.assertTrue(plugin_mod._is_real_user_turn_start(clean_dated))
        self.assertTrue(plugin_mod.is_clean_user_turn_start(clean_dated))
        clean_undated = _user_msg("hello")
        self.assertFalse(plugin_mod._is_real_user_turn_start(clean_undated))
        self.assertTrue(plugin_mod.is_clean_user_turn_start(clean_undated))
        variants = [
            {"role": "user", "_turn_continuation": True,
             "content": [{"type": "text", "text": "step budget exhausted"}]},
            _user_msg("Stop output.", dt),
            _user_msg("[SYSTEM NOTICE: Agent step budget exhausted] 继续", dt),
            {"role": "user", "_no_save": True, "content": [
                {"type": "text", "text": "preset"},
                {"type": "text",
                 "text": "<system_reminder>Current datetime: " + dt + "</system_reminder>"},
            ]},
            {"role": "user", "content": [
                {"type": "text", "text": "[Image from tool 'draw', path='/img/a.png']"},
                {"type": "text",
                 "text": "<system_reminder>Current datetime: " + dt + "</system_reminder>"},
            ]},
        ]
        for msg in variants:
            self.assertFalse(plugin_mod._is_real_user_turn_start(msg))
            self.assertFalse(plugin_mod.is_clean_user_turn_start(msg))
        cont_dated = {"role": "user", "_turn_continuation": True, "content": [
            {"type": "text",
             "text": "<system_reminder>Current datetime: " + dt + "</system_reminder>"}]}
        self.assertFalse(plugin_mod._is_real_user_turn_start(cont_dated))
        self.assertFalse(plugin_mod.is_clean_user_turn_start(cont_dated))

    def test_50_previous_days_includes_yesterday_tail_tools_and_skips_fake_boundaries(self) -> None:
        now = datetime(2026, 12, 1, 9, 0)
        ctx = [
            _user_msg("yesterday", "2026-11-30 20:00"),
            {"role": "assistant", "content": [{"type": "text", "text": "call"}],
             "tool_calls": [{"id": "c1", "function": {
                 "name": "demo_phone_step", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "result-1 " + "X" * 1200},
            {"role": "user", "_turn_continuation": True,
             "content": [{"type": "text", "text": "继续"}]},
            {"role": "assistant", "content": [{"type": "text", "text": "call2"}],
             "tool_calls": [{"id": "c2", "function": {
                 "name": "demo_phone_step", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c2", "content": "result-2 " + "Y" * 1200},
            {"role": "user", "content": [{"type": "text", "text": "Stop output."}]},
            {"role": "user",
             "content": [{"type": "text", "text": "[SYSTEM NOTICE: Agent step budget exhausted] ..."}]},
            _user_msg("today", "2026-12-01 08:30"),
            _asst_msg("today-reply"),
        ]
        scope = plugin_mod.previous_days_contexts(ctx, day_cutoff_hour=4, now=now)
        self.assertEqual(scope, ctx[:8])
        # 昨天尾部的 tool 回执/续写/系统提示全部纳入，今天第一条干净用户轮才是边界
        self.assertTrue(any(m.get("tool_call_id") == "c2" for m in scope))
        # 边界范围内的昨日尾部 tool 回执今天一次压干净（含续写之后的那条）
        trimmed, saved = plugin_mod.trim_old_tool_results(scope, max_chars=100)
        self.assertEqual(trimmed, 2)
        self.assertGreater(saved, 0)
        self.assertIn("历史工具回执已精简", scope[2]["content"])
        self.assertIn("历史工具回执已精简", scope[5]["content"])
        self.assertEqual(len(ctx[8]["content"][0]["text"]), 5)  # 今天消息未被改动
        self.assertFalse(any(m.get("content") == [{"type": "text", "text": "call"}] for m in scope[8:]))
        # 今天没有干净用户轮时边界取列表末尾（首次请求场景）
        only_old = ctx[:8]
        self.assertEqual(
            plugin_mod.previous_days_contexts(only_old, day_cutoff_hour=4, now=now),
            only_old,
        )
        # 完全没有可解析时间：None（调用方不得置 guard）
        self.assertIsNone(
            plugin_mod.previous_days_contexts([_user_msg("undated"), _asst_msg("r")], now=now)
        )

    def test_51_min_keep_turns_counts_real_user_turns_not_messages(self) -> None:
        now = datetime(2026, 12, 1, 12, 0)
        fake = [
            {"role": "user", "_turn_continuation": True, "content": [
                {"type": "text", "text": "续写"},
                {"type": "text",
                 "text": "<system_reminder>Current datetime: 2026-11-10 09:00</system_reminder>"},
            ]}
            for _ in range(5)
        ]
        ctx: list[dict] = list(fake)
        for i in range(60):
            ctx.append(_user_msg(f"turn-{i}", "2026-11-10 10:00"))
            ctx.append({"role": "assistant", "content": [{"type": "text", "text": "call"}],
                        "tool_calls": [{"id": f"c{i}", "function": {
                            "name": "demo_phone_step", "arguments": "{}"}}]})
            for _ in range(5):  # 每轮带 5 条工具消息（消息数远多于轮数）
                ctx.append({"role": "tool", "tool_call_id": f"c{i}", "content": "ok"})
            ctx.append(_asst_msg(f"ans-{i}"))
        self.assertEqual(len(ctx), 5 + 60 * 8)
        expected_first = copy.deepcopy(ctx[5 + 20 * 8])
        dropped, rem = plugin_mod.trim_contexts_by_ebbinghaus_days(
            ctx, keep_days=3, day_cutoff_hour=4, min_keep_turns=40, now=now
        )
        # 5 个带时间的 continuation 不算真实轮；60 轮保底 40 → 删除 5+20*8=165 条
        self.assertEqual(dropped, 5 + 20 * 8)
        self.assertEqual(rem, 320)
        self.assertEqual(ctx[0], expected_first)
        self.assertEqual(ctx[0]["content"][0]["text"], "turn-20")
        real_starts = [m for m in ctx if plugin_mod._is_real_user_turn_start(m)]
        self.assertEqual(len(real_starts), 40)
        self.assertEqual(len(ctx), 40 * 8)
        # 每轮仍是完整的 user + assistant + 5 tool + assistant，没有被切半轮
        self.assertEqual(ctx[0]["role"], "user")
        self.assertEqual([m["role"] for m in ctx[:8]],
                         ["user", "assistant", "tool", "tool", "tool", "tool", "tool", "assistant"])
        # 总真实轮数 <= min_keep_turns 时完全不切
        small = [
            _user_msg("only-1", "2026-11-10 10:00"),
            {"role": "assistant", "content": [{"type": "text", "text": "call"}],
             "tool_calls": [{"id": "x", "function": {"name": "t", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "x", "content": "ok"},
        ]
        snapshot = copy.deepcopy(small)
        self.assertEqual(
            plugin_mod.trim_contexts_by_ebbinghaus_days(
                small, keep_days=3, day_cutoff_hour=4, min_keep_turns=1, now=now),
            (0, 0),
        )
        self.assertEqual(small, snapshot)

    def test_52_cut_point_never_splits_unclosed_tool_group(self) -> None:
        now = datetime(2026, 12, 1, 12, 0)
        abnormal = [
            _user_msg("old", "2026-11-28 10:00"),
            {"role": "assistant", "content": [{"type": "text", "text": "call"}],
             "tool_calls": [{"id": "c", "function": {"name": "t", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c", "content": "result"},
            _user_msg("new", "2026-12-01 10:00"),
        ]
        snapshot = copy.deepcopy(abnormal)
        dropped, rem = plugin_mod.trim_contexts_by_ebbinghaus_days(
            abnormal, keep_days=3, day_cutoff_hour=4, min_keep_turns=0, now=now
        )
        self.assertEqual((dropped, rem), (0, 0))
        self.assertEqual(abnormal, snapshot)

        normal = [
            _user_msg("old", "2026-11-28 10:00"),
            {"role": "assistant", "content": [{"type": "text", "text": "call"}],
             "tool_calls": [{"id": "c", "function": {"name": "t", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c", "content": "result"},
            _asst_msg("old reply"),
            _user_msg("new", "2026-12-01 10:00"),
            _asst_msg("new reply"),
        ]
        dropped2, rem2 = plugin_mod.trim_contexts_by_ebbinghaus_days(
            normal, keep_days=3, day_cutoff_hour=4, min_keep_turns=0, now=now
        )
        self.assertEqual(dropped2, 4)
        self.assertEqual(rem2, 2)
        self.assertEqual(normal[0]["content"][0]["text"], "new")
        self.assertTrue(all(m.get("role") != "tool" for m in normal))

    def test_53_missing_datetime_warns_once_per_session_day_and_is_fail_safe(self) -> None:
        plugin = plugin_mod.EbbinghausCachePlugin(context=None, config={
            "enable_day_trim": True, "enable_image_trim": False,
            "enable_think_trim": True, "enable_tool_trim": True,
            "trim_only_on_day_change": True,
        })
        ctx = [
            _user_msg("undated"),
            {"role": "assistant", "content": [{"type": "think", "think": "old-think"}]},
            {"role": "tool", "content": "X" * 400},
        ]
        req = SimpleNamespace(contexts=ctx)
        event = SimpleNamespace(unified_msg_origin="private:no-dt")
        with mock.patch.object(plugin_mod, "logger") as fake_logger:
            asyncio.run(plugin.on_llm_request(event, req))
            self.assertEqual(fake_logger.warning.call_count, 1)
            warning_args = fake_logger.warning.call_args.args
            self.assertIn("no parseable Current datetime", warning_args[0])
            self.assertIn("private:no-dt", warning_args[1])
            # 第二次同日请求不再重复告警
            asyncio.run(plugin.on_llm_request(event, req))
            self.assertEqual(fake_logger.warning.call_count, 1)
        # 无时间：不裁剪、不置 guard
        self.assertEqual(ctx[1]["content"][0]["think"], "old-think")
        self.assertEqual(ctx[2]["content"], "X" * 400)
        self.assertEqual(plugin._day_scoped_trim_done, {})
        self.assertEqual(len(plugin._missing_dt_warned), 1)
        # 另一个会话单独告警
        other_ctx = [_user_msg("undated"),
                     {"role": "assistant", "content": [{"type": "think", "think": "x"}]}]
        with mock.patch.object(plugin_mod, "logger") as fake_logger:
            asyncio.run(plugin.on_llm_request(
                SimpleNamespace(unified_msg_origin="private:other"),
                SimpleNamespace(contexts=other_ctx),
            ))
            self.assertEqual(fake_logger.warning.call_count, 1)
        # 同一会话到下一个逻辑日会再次告警
        next_day = datetime(2027, 1, 2, 12, 0)
        with mock.patch.object(plugin_mod, "resolve_now", return_value=next_day), \
                mock.patch.object(plugin_mod, "logger") as fake_logger:
            asyncio.run(plugin.on_llm_request(event, req))
            self.assertEqual(fake_logger.warning.call_count, 1)

    def test_54_missing_datetime_warn_skipped_when_dated_or_trims_disabled(self) -> None:
        now = plugin_mod.resolve_now()
        old_dt = (now - timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S")
        plugin = plugin_mod.EbbinghausCachePlugin(context=None, config={
            "enable_day_trim": False, "enable_image_trim": False,
            "enable_think_trim": True, "enable_tool_trim": True,
            "trim_only_on_day_change": True,
        })
        dated_ctx = [_user_msg("old", old_dt),
                     {"role": "assistant", "content": [{"type": "think", "think": "t"}]}]
        with mock.patch.object(plugin_mod, "logger") as fake_logger:
            asyncio.run(plugin.on_llm_request(
                SimpleNamespace(unified_msg_origin="private:dated"),
                SimpleNamespace(contexts=dated_ctx),
            ))
            self.assertEqual(fake_logger.warning.call_count, 0)

        plugin_off = plugin_mod.EbbinghausCachePlugin(context=None, config={
            "enable_day_trim": False, "enable_image_trim": False,
            "enable_think_trim": False, "enable_tool_trim": False,
        })
        with mock.patch.object(plugin_mod, "logger") as fake_logger:
            asyncio.run(plugin_off.on_llm_request(
                SimpleNamespace(unified_msg_origin="private:off"),
                SimpleNamespace(contexts=[_user_msg("undated")]),
            ))
            self.assertEqual(fake_logger.warning.call_count, 0)

        # 只有 _no_save 人格预设（没有真实用户消息）：不告警
        with mock.patch.object(plugin_mod, "logger") as fake_logger:
            asyncio.run(plugin.on_llm_request(
                SimpleNamespace(unified_msg_origin="private:preset"),
                SimpleNamespace(contexts=_begin_dialog_msgs(2)),
            ))
            self.assertEqual(fake_logger.warning.call_count, 0)

    def test_55_agent_done_decoupled_archive_fail_closed_and_trailing_continuation(self) -> None:
        with _temp_dir() as tmp:
            plugin = plugin_mod.EbbinghausCachePlugin(context=None, config={
                "enable_think_trim": True, "trim_only_on_day_change": False,
                "enable_trim_archive": True, "archive_dir": tmp,
            })
            old = {"role": "assistant", "content": [{"type": "think", "think": "old"}]}
            final = {"role": "assistant", "content": [{"type": "think", "think": "final"}]}
            run_context = SimpleNamespace(messages=[old, final])
            asyncio.run(plugin.on_agent_done(
                SimpleNamespace(unified_msg_origin="private:done-flag"), run_context,
                SimpleNamespace(role="assistant"),
            ))
            self.assertEqual(final["content"][0]["think"], "")
            self.assertEqual(old["content"][0]["think"], "old")
            logical_day = plugin_mod.logical_date(plugin_mod.resolve_now(), 4).isoformat()
            rows = [
                json.loads(line)
                for line in (Path(tmp) / (logical_day + ".jsonl"))
                .read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["reason"], "final_think")
            self.assertEqual(rows[0]["message"]["content"][0]["think"], "final")

            # 归档失败：fail-closed（不清最终 think、不抛异常）
            blocked = Path(tmp) / "blocked"
            blocked.write_text("x", encoding="utf-8")
            plugin.config["archive_dir"] = str(blocked)
            final2 = {"role": "assistant", "content": [{"type": "think", "think": "keep"}]}
            with mock.patch.object(plugin_mod, "logger") as fake_logger:
                asyncio.run(plugin.on_agent_done(
                    SimpleNamespace(unified_msg_origin="private:done-flag"),
                    SimpleNamespace(messages=[final2]), SimpleNamespace(role="assistant"),
                ))
                self.assertGreaterEqual(fake_logger.warning.call_count, 1)
            self.assertEqual(final2["content"][0]["think"], "keep")

            # 末尾是续写 user 时 on_agent_done 不误清更早的已发送 assistant；
            # trim_latest_assistant_thinking 本身从 reversed 找第一个 assistant，安全。
            plugin.config["enable_trim_archive"] = False
            earlier = {"role": "assistant", "content": [{"type": "think", "think": "earlier"}]}
            trailing = {"role": "user", "_turn_continuation": True,
                        "content": [{"type": "text", "text": "继续"}]}
            asyncio.run(plugin.on_agent_done(
                SimpleNamespace(unified_msg_origin="private:cont"),
                SimpleNamespace(messages=[earlier, trailing]),
                SimpleNamespace(role="assistant"),
            ))
            self.assertEqual(earlier["content"][0]["think"], "earlier")
            trimmed, _ = plugin_mod.trim_latest_assistant_thinking([earlier, trailing])
            self.assertEqual(trimmed, 1)
            self.assertEqual(earlier["content"][0]["think"], "")

    def test_56_day_trim_succeeds_while_tool_archive_fails_then_retries(self) -> None:
        with _temp_dir() as tmp:
            class FlakyArchive:
                def __init__(self, wrapped) -> None:
                    self.wrapped = wrapped
                    self.fail_tool = True
                    self.reasons: list[str] = []

                def capture(self, message, reason):
                    if reason == "tool_trim" and self.fail_tool:
                        raise plugin_mod.ArchiveError("tool archive boom")
                    self.reasons.append(reason)
                    return self.wrapped.capture(message, reason)

            now = plugin_mod.resolve_now()
            old_dt = (now - timedelta(days=5)).strftime("%Y-%m-%d %H:%M:%S")
            yest_dt = (now - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
            today_dt = now.strftime("%Y-%m-%d %H:%M:%S")
            ctx = [
                _user_msg("ancient", old_dt),
                _asst_msg("ancient-reply"),
                _user_msg("yesterday", yest_dt),
                {"role": "assistant", "content": [{"type": "think", "think": "old-think"}]},
                {"role": "tool", "tool_call_id": "c1", "content": "T" * 400},
                _asst_msg("done"),
                _user_msg("today", today_dt),
                {"role": "assistant", "content": [{"type": "think", "think": "today-think"}]},
            ]
            plugin = plugin_mod.EbbinghausCachePlugin(context=None, config={
                "enable_trim_archive": True, "archive_dir": tmp,
                "enable_day_trim": True, "keep_days": 3, "day_cutoff_hour": 4,
                "min_keep_turns": 0, "enable_image_trim": False,
                "enable_think_trim": True, "enable_tool_trim": True,
                "trim_only_on_day_change": True, "max_tool_result_chars": 100,
            })
            flaky = FlakyArchive(plugin._build_trim_archive(
                plugin._read_settings(),
                SimpleNamespace(unified_msg_origin="private:partial"),
                plugin_mod.logical_date(now, 4),
            ))
            plugin._build_trim_archive = lambda *args, **kwargs: flaky  # type: ignore[assignment]
            req = SimpleNamespace(contexts=ctx, conversation=SimpleNamespace(cid="cid-partial"))
            event = SimpleNamespace(unified_msg_origin="private:partial")
            asyncio.run(plugin.on_llm_request(event, req))
            # day_trim 成功（ancient 两条已删）；旧 think 清空；tool 归档失败保持原样
            self.assertEqual(len(ctx), 6)
            self.assertEqual(ctx[0]["content"][0]["text"], "yesterday")
            self.assertEqual(ctx[1]["content"][0]["think"], "")
            self.assertEqual(ctx[2]["content"], "T" * 400)
            self.assertEqual(ctx[5]["content"][0]["think"], "today-think")
            self.assertEqual(plugin._day_scoped_trim_done, {})
            self.assertIn("day_trim", flaky.reasons)
            self.assertIn("think_trim", flaky.reasons)
            self.assertNotIn("tool_trim", flaky.reasons)
            logical_day = plugin_mod.logical_date(now, 4).isoformat()
            rows = [
                json.loads(line)
                for line in (Path(tmp) / (logical_day + ".jsonl"))
                .read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertEqual({row["reason"] for row in rows}, {"day_trim", "think_trim"})
            # 归档恢复后同一逻辑日重试：tool 被压、guard 置位
            flaky.fail_tool = False
            asyncio.run(plugin.on_llm_request(event, req))
            self.assertIn("历史工具回执已精简", ctx[2]["content"])
            self.assertNotEqual(plugin._day_scoped_trim_done, {})
            self.assertIn("tool_trim", flaky.reasons)

    def test_57_schema_keys_and_defaults_match_read_settings(self) -> None:
        plugin = plugin_mod.EbbinghausCachePlugin(context=None, config={})
        settings = plugin._read_settings()
        schema_path = Path(__file__).resolve().parents[1] / "_conf_schema.json"
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
        self.assertEqual(set(schema), set(settings))
        self.assertEqual(len(schema), 15)
        for key, meta in schema.items():
            self.assertEqual(meta["default"], settings[key], key)
        self.assertEqual(settings["max_tool_result_chars"], 600)
        self.assertEqual(schema["max_tool_result_chars"]["default"], 600)
        self.assertEqual((schema["max_tool_result_chars"]["min"],
                          schema["max_tool_result_chars"]["max"]), (100, 4000))
        self.assertEqual(schema["keep_days"]["default"], 3)
        self.assertEqual(schema["min_keep_turns"]["default"], 40)
        self.assertIs(schema["enable_think_trim"]["default"], True)
        self.assertIs(schema["enable_tool_trim"]["default"], True)
        self.assertIs(schema["trim_only_on_day_change"]["default"], True)
        self.assertEqual(plugin_mod.PLUGIN_VERSION, "0.3.3")
        root = Path(__file__).resolve().parents[1]
        self.assertIn("version: 0.3.3", (root / "metadata.yaml").read_text(encoding="utf-8"))
        self.assertIn("v0.3.3", (root / "CHANGELOG.md").read_text(encoding="utf-8"))

    def test_58_staged_history_after_hook_matches_trimmed_contexts_and_is_stable(self) -> None:
        with _temp_dir() as tmp:
            now = plugin_mod.resolve_now()
            old_dt = (now - timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S")
            today_dt = now.strftime("%Y-%m-%d %H:%M:%S")
            config = {
                "enable_trim_archive": True, "archive_dir": tmp,
                "enable_day_trim": False, "enable_image_trim": False,
                "enable_think_trim": True, "enable_tool_trim": True,
                "trim_only_on_day_change": True, "max_tool_result_chars": 600,
            }
            plugin = plugin_mod.EbbinghausCachePlugin(context=None, config=config)
            ctx = [
                _user_msg("old", old_dt),
                {"role": "assistant", "content": [{"type": "think", "think": "old-think"}]},
                {"role": "tool", "tool_call_id": "c1",
                 "content": _phone_receipt(with_tail=False)},
                _asst_msg("old-reply"),
                _user_msg("today", today_dt),
                {"role": "assistant", "content": [{"type": "think", "think": "today-think"}]},
            ]
            req = SimpleNamespace(contexts=ctx, conversation=SimpleNamespace(cid="cid-stage"))
            event = SimpleNamespace(unified_msg_origin="private:stage")
            asyncio.run(plugin.on_llm_request(event, req))
            # 模拟 AstrBot 4.30.5 context.rebased：插件对 req.contexts 的修改被 stage 持久化
            staged = copy.deepcopy(req.contexts)
            self.assertEqual(staged[0]["content"][0]["text"], "old")
            self.assertEqual(staged[1]["content"][0]["think"], "")
            self.assertIn("_trimmed_by", staged[2]["content"])
            self.assertEqual(staged[2]["content"], ctx[2]["content"])
            self.assertEqual(staged[5]["content"][0]["think"], "today-think")
            # 同一逻辑日第二次请求（使用持久化后的历史）：guard 命中，不再改写
            snapshot = copy.deepcopy(staged)
            asyncio.run(plugin.on_llm_request(
                event, SimpleNamespace(contexts=staged,
                                       conversation=SimpleNamespace(cid="cid-stage"))))
            self.assertEqual(staged, snapshot)
            # 重启（新实例）后的第一轮：已持久化的裁剪是幂等的，无新增改写
            plugin2 = plugin_mod.EbbinghausCachePlugin(context=None, config=config)
            asyncio.run(plugin2.on_llm_request(
                event, SimpleNamespace(contexts=staged,
                                       conversation=SimpleNamespace(cid="cid-stage"))))
            self.assertEqual(staged, snapshot)
            logical_day = plugin_mod.logical_date(now, 4).isoformat()
            rows = [
                json.loads(line)
                for line in (Path(tmp) / (logical_day + ".jsonl"))
                .read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertEqual({row["reason"] for row in rows}, {"think_trim", "tool_trim"})
            self.assertEqual({row["scope"]["conversation_id"] for row in rows}, {"cid-stage"})

    def test_59_guard_signature_tracks_budget_rules_version(self) -> None:
        now = plugin_mod.resolve_now()
        old_dt = (now - timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S")
        plugin = plugin_mod.EbbinghausCachePlugin(context=None, config={
            "enable_day_trim": False, "enable_image_trim": False,
            "enable_think_trim": True, "enable_tool_trim": True,
            "trim_only_on_day_change": True, "max_tool_result_chars": 600,
        })
        ctx = [
            _user_msg("old", old_dt),
            {"role": "assistant", "content": [{"type": "think", "think": "old-think"}]},
            {"role": "tool", "content": "X" * 400},
        ]
        req = SimpleNamespace(contexts=ctx, conversation=SimpleNamespace(cid="cid-guard"))
        event = SimpleNamespace(unified_msg_origin="private:guard")
        asyncio.run(plugin.on_llm_request(event, req))
        key = ("private:guard", "cid-guard")
        self.assertIn(key, plugin._day_scoped_trim_done)
        guard_day, signature = plugin._day_scoped_trim_done[key]
        self.assertEqual(guard_day, plugin_mod.logical_date(now, 4))
        self.assertEqual(
            signature,
            (True, True, 600, plugin_mod._TOOL_BUDGET_RULES_VERSION),
        )
        # 模拟旧预算规则留下的 guard：规则版本不同 → 同一逻辑日仍允许再裁一次
        ctx2 = [
            _user_msg("old", old_dt),
            {"role": "assistant", "content": [{"type": "think", "think": "late-think"}]},
        ]
        plugin._day_scoped_trim_done[key] = (
            guard_day,
            (True, True, 600, plugin_mod._TOOL_BUDGET_RULES_VERSION - 1),
        )
        asyncio.run(plugin.on_llm_request(
            event, SimpleNamespace(contexts=ctx2,
                                   conversation=SimpleNamespace(cid="cid-guard"))))
        self.assertEqual(ctx2[1]["content"][0]["think"], "")
        self.assertEqual(
            plugin._day_scoped_trim_done[key][1][3], plugin_mod._TOOL_BUDGET_RULES_VERSION
        )


if __name__ == "__main__":
    unittest.main()
