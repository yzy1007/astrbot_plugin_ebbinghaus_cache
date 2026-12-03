# -*- coding: utf-8 -*-
"""Unit tests for astrbot_plugin_ebbinghaus_cache."""
from __future__ import annotations

from datetime import datetime, timedelta
import asyncio
from types import SimpleNamespace
from pathlib import Path
import sys
import unittest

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

        # JSON tool result stays valid compact JSON
        parsed = _json.loads(ctx[0]["content"])
        self.assertEqual(parsed["_trimmed_by"], "ebbinghaus_cache")
        self.assertEqual(parsed["orig_chars"], len(big_json))
        self.assertIn("committed", parsed["preview"])

        # Plain text tool result truncated with marker
        self.assertIn("[历史工具回执已精简", ctx[1]["content"])
        self.assertLess(len(ctx[1]["content"]), len(big_plain))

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

    def test_19_legacy_switch_restores_whole_history_request_trim(self) -> None:
        ctx = [
            {"role": "assistant", "content": [{"type": "think", "think": "old"}]},
            {"role": "assistant", "content": [{"type": "think", "think": "latest"}]},
            {"role": "tool", "content": "X" * 400},
        ]
        plugin = plugin_mod.EbbinghausCachePlugin(context=None, config={
            "enable_day_trim": False, "enable_image_trim": False,
            "enable_think_trim": True, "enable_tool_trim": True,
            "trim_only_on_day_change": False, "max_tool_result_chars": 100,
        })
        run_context = SimpleNamespace(messages=ctx)
        asyncio.run(plugin.on_agent_done(None, run_context, SimpleNamespace(role="assistant")))
        self.assertEqual(ctx[1]["content"][0]["think"], "latest")
        asyncio.run(plugin.on_llm_request(
            SimpleNamespace(unified_msg_origin=None), SimpleNamespace(contexts=ctx)))
        self.assertEqual([m["content"][0]["think"] for m in ctx[:2]], ["", ""])
        self.assertIn("历史工具回执已精简", ctx[2]["content"])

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


if __name__ == "__main__":
    unittest.main()
