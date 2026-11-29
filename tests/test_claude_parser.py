#!/usr/bin/env python3
"""Characterization tests for claude_parser internals: branch folding,
synthetic-user notices, skill injections, and queued prompts with images."""

from __future__ import annotations

import json
import signal
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path

import claude_parser as claude
from tests.fixture_builders import _assistant, _user, _write_jsonl


@contextmanager
def _fails_after(seconds: float):
    """Turn a hang into a failure. A cycle in branch folding doesn't just hang:
    it appends to a list forever, so without this a regression would eat the
    machine's memory instead of failing."""
    if not hasattr(signal, "setitimer"):
        yield
        return

    def expire(signum, frame):
        raise TimeoutError(f"still running after {seconds} s")

    previous = signal.signal(signal.SIGALRM, expire)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


class BranchFoldingTests(unittest.TestCase):
    """parse_cc_session folds rewound/edited branches into `branch` events."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _parse(self, records):
        path = self.dir / "session.jsonl"
        _write_jsonl(path, records)
        return claude.parse_session(path)

    def test_linear_history_stays_flat(self):
        data = self._parse(
            [
                _user("u1", None, "first", "2026-01-01T00:00:00Z"),
                _assistant("a1", "u1", "reply", "2026-01-01T00:00:01Z"),
            ]
        )
        self.assertEqual([e["kind"] for e in data["events"]], ["user", "assistant"])

    def test_edited_message_folds_abandoned_branch(self):
        records = [
            _user("u1", None, "first", "2026-01-01T00:00:00Z"),
            _assistant("a1", "u1", "old reply", "2026-01-01T00:00:01Z"),
            # The user rewound and edited: a second child of u1, appended later.
            _user("u2", "u1", "edited prompt", "2026-01-01T00:00:02Z"),
            _assistant("a2", "u2", "new reply", "2026-01-01T00:00:03Z"),
            {"type": "last-prompt", "leafUuid": "u2"},
        ]
        data = self._parse(records)
        kinds = [e["kind"] for e in data["events"]]
        self.assertEqual(kinds, ["user", "branch", "user", "assistant"])
        branch = data["events"][1]
        self.assertEqual(branch["count"], 1)
        self.assertEqual(branch["groups"][0][0]["blocks"][0]["text"], "old reply")
        # The active path keeps the edited prompt and its reply.
        self.assertEqual(data["events"][2]["blocks"][0]["text"], "edited prompt")
        self.assertEqual(data["events"][3]["blocks"][0]["text"], "new reply")

    def test_leaf_walks_down_to_trailing_reply(self):
        # `last-prompt` points at the prompt; the assistant reply appended after
        # it must stay on the active path, not fold away.
        records = [
            _user("u1", None, "first", "2026-01-01T00:00:00Z"),
            _assistant("a1", "u1", "old reply", "2026-01-01T00:00:01Z"),
            _user("u2", "u1", "edited", "2026-01-01T00:00:02Z"),
            _assistant("a2", "u2", "kept reply", "2026-01-01T00:00:03Z"),
            {"type": "last-prompt", "leafUuid": "u2"},
        ]
        data = self._parse(records)
        texts = [
            b["text"]
            for e in data["events"]
            if e["kind"] == "assistant"
            for b in e["blocks"]
        ]
        self.assertIn("kept reply", texts)

    def test_rewinds_to_first_prompt_fold_sibling_roots(self):
        records = [
            _user("u1", None, "first", "2026-01-01T00:00:00Z"),
            _assistant("a1", "u1", "old reply", "2026-01-01T00:00:01Z"),
            _user("u2", None, "first", "2026-01-01T00:00:02Z"),
            _assistant("a2", "u2", "retry reply", "2026-01-01T00:00:03Z"),
            _user("u3", None, "edited first", "2026-01-01T00:00:04Z"),
            _assistant("a3", "u3", "new reply", "2026-01-01T00:00:05Z"),
        ]
        for leaf in (None, "u3", "a3", "u2"):
            with self.subTest(leaf=leaf):
                data = self._parse(records + (
                    [{"type": "last-prompt", "leafUuid": leaf}] if leaf else []
                ))
                events = data["events"]
                self.assertEqual([e["kind"] for e in events],
                                 ["branch", "user", "assistant"])
                branch = events[0]
                self.assertEqual(branch["count"], 4)
                self.assertEqual(len(branch["groups"]), 2)
                self.assertEqual(events[-1]["blocks"][0]["text"],
                                 "retry reply" if leaf == "u2" else "new reply")
                all_events = [e for group in branch["groups"] for e in group] + events[1:]
                self.assertCountEqual(
                    [e["blocks"][0]["text"] for e in all_events],
                    ["first", "old reply", "first", "retry reply", "edited first", "new reply"],
                )
                self.assertTrue(all("_uuid" not in e and "_idx" not in e for e in all_events))

    def test_disconnected_history_is_not_a_root_rewind(self):
        for disconnected in (
            _user("u2", "missing", "orphan", "2026-01-01T00:00:02Z"),
            {"type": "system", "uuid": "c1", "parentUuid": None,
             "subtype": "compact_boundary", "content": "Compacted"},
        ):
            with self.subTest(record_type=disconnected["type"]):
                data = self._parse([
                    _user("u1", None, "first", "2026-01-01T00:00:00Z"),
                    _assistant("a1", "u1", "reply", "2026-01-01T00:00:01Z"),
                    disconnected,
                    _assistant("a2", disconnected["uuid"], "continued", "2026-01-01T00:00:03Z"),
                ])
                self.assertEqual(len(data["events"]), 4)
                self.assertNotIn("branch", [e["kind"] for e in data["events"]])

    def test_unplaceable_events_fall_back_to_flat_list(self):
        # A fork whose events can't all be placed on the active path must not
        # silently drop content: the parser returns the flat list instead.
        records = [
            _user("u1", None, "first", "2026-01-01T00:00:00Z"),
            _user("u2", "u1", "branch a", "2026-01-01T00:00:01Z"),
            _user("u3", "u1", "branch b", "2026-01-01T00:00:02Z"),
            # Orphan with no uuid linkage — has an event but no tree position.
            {
                "type": "user",
                "timestamp": "2026-01-01T00:00:03Z",
                "message": {"role": "user", "content": "orphan"},
            },
            {"type": "last-prompt", "leafUuid": "u3"},
        ]
        data = self._parse(records)

        def all_texts(events):
            out = []
            for e in events:
                if e.get("kind") == "branch":
                    for g in e.get("groups", []):
                        out.extend(all_texts(g))
                for b in e.get("blocks") or []:
                    if b.get("text"):
                        out.append(b["text"])
            return out

        texts = all_texts(data["events"])
        self.assertIn("orphan", texts)
        self.assertIn("branch a", texts)
        self.assertIn("branch b", texts)


class ParallelToolCallTests(unittest.TestCase):
    """Within-turn forks from parallel tool calls are not rewinds.

    Claude Code links each tool result to the record holding its tool_use (not
    to the end of the assistant message) and chains later tool_use blocks off
    intermediate results, so a flat uuid/parentUuid tree forks inside one turn.
    Hook progress records, attachments and meta user records hang off results
    the same way.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _parse(self, records):
        path = self.dir / "session.jsonl"
        _write_jsonl(path, records)
        return claude.parse_session(path)

    @staticmethod
    def _tool_use(uuid, parent, msg_id, tool_id, name, ts):
        return {
            "type": "assistant",
            "uuid": uuid,
            "parentUuid": parent,
            "timestamp": ts,
            "message": {
                "id": msg_id,
                "role": "assistant",
                "model": "claude-test",
                "content": [{"type": "tool_use", "id": tool_id, "name": name, "input": {}}],
            },
        }

    @staticmethod
    def _result(uuid, parent, tool_id, text, ts, extra_blocks=(), **fields):
        rec = {
            "type": "user",
            "uuid": uuid,
            "parentUuid": parent,
            "timestamp": ts,
            "message": {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": tool_id, "content": text},
                    *extra_blocks,
                ],
            },
        }
        rec.update(fields)
        return rec

    def _parallel_turn(self):
        """One assistant message with three tool calls in the real on-disk
        linkage: results point at their tool_use record, the second tool_use
        chains off the first result, and per-result leaves hang off results."""
        return [
            _user("u0", None, "hello", "2025-12-31T00:00:00Z"),
            _assistant("a0", "u0", "hi", "2025-12-31T00:00:01Z"),
            _user("u1", "a0", "search things", "2026-01-01T00:00:00Z"),
            self._tool_use("a1", "u1", "msg_1", "t1", "WebSearch", "2026-01-01T00:00:01Z"),
            self._tool_use("a2", "a1", "msg_1", "t2", "WebSearch", "2026-01-01T00:00:02Z"),
            self._result("r1", "a1", "t1", "one", "2026-01-01T00:00:03Z"),
            self._tool_use("a3", "r1", "msg_1", "t3", "Bash", "2026-01-01T00:00:04Z"),
            {"type": "progress", "uuid": "p3", "parentUuid": "a3",
             "timestamp": "2026-01-01T00:00:05Z", "parentToolUseID": "t3",
             "data": {"type": "hook_progress", "hookEvent": "PreToolUse"}},
            self._result("r3", "a3", "t3", "three", "2026-01-01T00:00:06Z"),
            {"type": "attachment", "uuid": "att3", "parentUuid": "r3",
             "timestamp": "2026-01-01T00:00:07Z",
             "attachment": {"type": "bash_output_audience_note", "toolUseID": "t3"}},
            # Queued user text merged into a result record.
            self._result("r2", "a2", "t2", "two", "2026-01-01T00:00:08Z",
                         extra_blocks=({"type": "text", "text": "and also push"},)),
            {"type": "user", "uuid": "m2", "parentUuid": "r2", "isMeta": True,
             "timestamp": "2026-01-01T00:00:09Z",
             "message": {"role": "user", "content": "[Image: expanded]"}},
            _assistant("a4", "m2", "all done", "2026-01-01T00:00:10Z"),
        ]

    def _kinds(self, events):
        return [e["kind"] for e in events]

    def test_parallel_tool_calls_do_not_fold(self):
        records = self._parallel_turn() + [{"type": "last-prompt", "leafUuid": "u1"}]
        data = self._parse(records)
        kinds = self._kinds(data["events"])
        self.assertNotIn("branch", kinds)
        # File order is preserved and nothing is lost.
        self.assertEqual(kinds[:3], ["user", "assistant", "user"])
        self.assertEqual(kinds[-1], "assistant")
        self.assertEqual(data["events"][-1]["blocks"][0]["text"], "all done")
        tool_names = [
            b["name"]
            for e in data["events"]
            for b in e.get("blocks") or []
            if b.get("type") == "tool_use"
        ]
        self.assertEqual(tool_names, ["WebSearch", "WebSearch", "Bash"])
        self.assertEqual(
            [b["result"]["text"] for e in data["events"] for b in e.get("blocks") or []
             if b.get("type") == "tool_use"],
            ["one", "two", "three"],
        )

    def test_real_rewind_still_folds_around_parallel_turn(self):
        records = self._parallel_turn() + [
            # Rewound and edited the "search things" prompt after the parallel
            # turn: a second child of a0, appended later.
            _user("u2", "a0", "search other things", "2026-01-01T00:00:11Z"),
            _assistant("a5", "u2", "new reply", "2026-01-01T00:00:12Z"),
            {"type": "last-prompt", "leafUuid": "u2"},
        ]
        data = self._parse(records)
        kinds = self._kinds(data["events"])
        self.assertEqual(kinds, ["user", "assistant", "branch", "user", "assistant"])
        branch = data["events"][2]
        self.assertEqual(len(branch["groups"]), 1)
        folded = branch["groups"][0]
        self.assertEqual(folded[0]["kind"], "user")
        self.assertEqual(folded[0]["blocks"][0]["text"], "search things")
        self.assertEqual(folded[-1]["blocks"][0]["text"], "all done")
        self.assertEqual(branch["count"], len(folded))
        self.assertEqual(data["events"][4]["blocks"][0]["text"], "new reply")

    def _out_of_order_turn(self):
        """The parallel turn with its second tool_use record appended before
        the first, which it chains off. Claude Code 2.1.71 wrote this."""
        records = self._parallel_turn()
        a1, a2 = records[3], records[4]
        self.assertEqual((a1["uuid"], a2["parentUuid"]), ("a1", "a1"))
        records[3], records[4] = a2, a1
        return records

    def test_tool_use_appended_before_its_parent(self):
        with _fails_after(2):
            data = self._parse(self._out_of_order_turn())
        kinds = self._kinds(data["events"])
        self.assertNotIn("branch", kinds)
        self.assertEqual(kinds[:3], ["user", "assistant", "user"])
        self.assertEqual(data["events"][-1]["blocks"][0]["text"], "all done")
        tool_names = sorted(
            b["name"] for e in data["events"] for b in e.get("blocks") or []
            if b.get("type") == "tool_use"
        )
        self.assertEqual(tool_names, ["Bash", "WebSearch", "WebSearch"])

    def test_rewind_folds_around_out_of_order_parallel_turn(self):
        records = self._out_of_order_turn() + [
            _user("u2", "a0", "search other things", "2026-01-01T00:00:11Z"),
            _assistant("a5", "u2", "new reply", "2026-01-01T00:00:12Z"),
            {"type": "last-prompt", "leafUuid": "u2"},
        ]
        with _fails_after(2):
            data = self._parse(records)
        self.assertEqual(self._kinds(data["events"]),
                         ["user", "assistant", "branch", "user", "assistant"])
        folded = data["events"][2]["groups"][0]
        self.assertEqual(folded[0]["blocks"][0]["text"], "search things")
        self.assertEqual(folded[-1]["blocks"][0]["text"], "all done")

    def test_cyclic_parent_links_stay_flat(self):
        """Two turns whose records name each other as parents, plus a fork so
        folding runs: the old tree walk never returned on this."""
        records = [
            _user("u1", None, "start", "2026-01-01T00:00:00Z"),
            self._tool_use("x", "y", "msg_x", "tx", "Read", "2026-01-01T00:00:01Z"),
            self._tool_use("y", "x", "msg_y", "ty", "Read", "2026-01-01T00:00:02Z"),
            _user("u2", "x", "next", "2026-01-01T00:00:03Z"),
        ]
        with _fails_after(2):
            data = self._parse(records)
        self.assertEqual(self._kinds(data["events"]), ["user", "assistant", "assistant", "user"])

    def test_turn_groups_collapse_a_turn_into_one_node(self):
        groups = claude._turn_groups(self._parallel_turn())
        turn = {groups[u] for u in ("a1", "a2", "r1", "a3", "p3", "r3", "att3", "r2", "m2")}
        self.assertEqual(turn, {("m", "msg_1")})
        self.assertEqual(groups["u1"], ("u", "u1"))
        # The next assistant message (no message id in this fixture) starts a
        # new group; the human prompt before the turn is its own group too.
        self.assertNotEqual(groups["a4"], ("m", "msg_1"))
        self.assertEqual(groups["u0"], ("u", "u0"))


class SyntheticUserNoticeTests(unittest.TestCase):
    def test_known_wrappers_become_notices(self):
        n = claude._synthetic_user_notice("<system-reminder>tick</system-reminder>")
        self.assertEqual(n["label"], "System reminder")
        n = claude._synthetic_user_notice("  <command-name>/foo</command-name>")
        self.assertEqual(n["label"], "Slash command")

    def test_real_prompts_and_unknown_tags_pass_through(self):
        self.assertIsNone(claude._synthetic_user_notice("please fix the bug"))
        self.assertIsNone(claude._synthetic_user_notice("<unknown-tag> hello"))
        self.assertIsNone(claude._synthetic_user_notice(None))

    def test_tool_result_pairing(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "s.jsonl"
            _write_jsonl(
                path,
                [
                    {
                        "type": "assistant",
                        "uuid": "a1",
                        "timestamp": "2026-01-01T00:00:00Z",
                        "message": {
                            "role": "assistant",
                            "content": [
                                {
                                    "type": "tool_use",
                                    "id": "t1",
                                    "name": "Bash",
                                    "input": {"command": "ls"},
                                }
                            ],
                        },
                    },
                    {
                        "type": "user",
                        "uuid": "u1",
                        "parentUuid": "a1",
                        "timestamp": "2026-01-01T00:00:01Z",
                        "message": {
                            "role": "user",
                            "content": [
                                {
                                    "type": "tool_result",
                                    "tool_use_id": "t1",
                                    "content": "file.txt",
                                }
                            ],
                        },
                        "toolUseResult": {"stdout": "file.txt", "stderr": ""},
                    },
                ],
            )
            data = claude.parse_session(path)
        tools = [
            b
            for e in data["events"]
            if e.get("blocks")
            for b in e["blocks"]
            if b["type"] == "tool_use"
        ]
        self.assertEqual(len(tools), 1)
        self.assertEqual(tools[0]["result"]["text"], "file.txt")
        self.assertFalse(tools[0]["result"]["is_error"])
        # The raw toolUseResult is never rendered, and for an image Read it
        # repeats the whole image, so it stays out of the payload.
        self.assertEqual(set(tools[0]["result"]), {"is_error", "text", "images"})


class SkillInstructionTests(unittest.TestCase):
    def test_skill_body_is_attached_to_tool_not_added_as_event(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "s.jsonl"
            _write_jsonl(
                path,
                [
                    _user("u1", None, "review this", "2026-01-01T00:00:00Z"),
                    {
                        "type": "assistant",
                        "uuid": "a1",
                        "parentUuid": "u1",
                        "timestamp": "2026-01-01T00:00:01Z",
                        "message": {
                            "role": "assistant",
                            "content": [
                                {
                                    "type": "tool_use",
                                    "id": "skill1",
                                    "name": "Skill",
                                    "input": {"skill": "review"},
                                }
                            ],
                        },
                    },
                    {
                        "type": "user",
                        "uuid": "u2",
                        "parentUuid": "a1",
                        "timestamp": "2026-01-01T00:00:02Z",
                        "isMeta": True,
                        "sourceToolUseID": "skill1",
                        "message": {
                            "role": "user",
                            "content": [{"type": "text", "text": "# Review\nCheck the PR."}],
                        },
                    },
                ],
            )
            data = claude.parse_session(path)
            summary = claude.session_summary(path)

        skill = next(
            b
            for event in data["events"]
            for b in event.get("blocks", [])
            if b.get("type") == "tool_use" and b.get("name") == "Skill"
        )
        self.assertEqual(skill["instructions"], "# Review\nCheck the PR.")
        self.assertNotIn("instructions", [e["kind"] for e in data["events"]])
        self.assertEqual([e["kind"] for e in data["events"]].count("user"), 1)
        self.assertEqual(summary["n_user"], 1)
        self.assertEqual(summary["title"], "review this")


class QueuedPromptTests(unittest.TestCase):
    """queued_command attachments may carry a plain string or a block list."""

    def _parse(self, prompt):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "s.jsonl"
            _write_jsonl(path, [{
                "type": "attachment",
                "uuid": "q1",
                "timestamp": "2026-01-01T00:00:00Z",
                "attachment": {"type": "queued_command", "prompt": prompt},
            }])
            return claude.parse_session(path)

    def test_string_prompt(self):
        data = self._parse("queued question")
        self.assertEqual(data["events"][0]["kind"], "user")
        self.assertTrue(data["events"][0]["queued"])
        self.assertEqual(data["events"][0]["blocks"], [{"type": "text", "text": "queued question"}])

    def test_block_list_prompt_with_image(self):
        # Queuing a message with a pasted image records the prompt as a block
        # list; every emitted text block must still carry a plain string.
        prompt = [
            {"type": "text", "text": "[Image #1] what is this?"},
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "aGk="}},
        ]
        data = self._parse(prompt)
        ev = data["events"][0]
        self.assertEqual(ev["kind"], "user")
        types = [b["type"] for b in ev["blocks"]]
        self.assertEqual(types, ["text", "image"])
        self.assertEqual(ev["blocks"][0]["text"], "[Image #1] what is this?")
        self.assertTrue(ev["blocks"][1]["data_uri"].startswith("data:image/png;base64,"))

    def test_block_list_synthetic_wrapper_becomes_notice(self):
        prompt = [{"type": "text", "text": "<system-reminder>tick</system-reminder>"}]
        data = self._parse(prompt)
        self.assertEqual(data["events"][0]["kind"], "notice")
        self.assertEqual(data["events"][0]["label"], "System reminder")

class RawFallbackTests(unittest.TestCase):
    """Unknown record types must surface as raw cards, never vanish; known
    bookkeeping types stay silent."""

    def _parse(self, records):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "session.jsonl"
            _write_jsonl(path, records)
            return claude.parse_session(path)

    def test_unknown_record_type_surfaces_as_a_raw_card(self):
        data = self._parse([
            _user("u1", None, "hi", "2026-01-01T00:00:00Z"),
            _assistant("a1", "u1", "hello", "2026-01-01T00:00:01Z"),
            {"type": "brand-new-thing", "uuid": "x1", "parentUuid": "a1",
             "timestamp": "2026-01-01T00:00:02Z", "detail": 42},
        ])
        raws = [e for e in data["events"] if e["kind"] == "raw"]
        self.assertEqual([e["record_type"] for e in raws], ["brand-new-thing"])
        self.assertEqual(raws[0]["payload"]["detail"], 42)

    def test_known_bookkeeping_types_stay_silent(self):
        data = self._parse([
            _user("u1", None, "hi", "2026-01-01T00:00:00Z"),
            {"type": "mode", "mode": "normal"},
            {"type": "cost-state", "totalCostUSD": 1.0},
            {"type": "queue-operation", "operation": "enqueue", "content": "x"},
            {"type": "atis-latch", "atis": "v1.opaque"},
        ])
        self.assertNotIn("raw", [e["kind"] for e in data["events"]])

    _API_REQUEST_RECORDS = [
        {"type": "api-request-shape", "shapeHash": "s1", "timestamp": "2026-01-01T00:00:00Z",
         "shape": {"system": [{"type": "text", "text": "You are Claude Code."}],
                   "tools": [{"name": "Read", "input_schema": {}}]}},
        # Field order as Claude Code writes it: sessionId comes before hash.
        {"type": "api-request-blob", "sessionId": "s-1", "hash": "b0",
         "message": {"role": "system", "content": "# Environment\n - Platform: darwin"}},
        {"type": "api-request-blob", "sessionId": "s-1", "hash": "b1",
         "message": {"role": "user", "content": [{"type": "text", "text": "hi"}]}},
        {"type": "api-request", "id": "r1", "shapeHash": "s1", "tail": ["b0", "b1"],
         "params": {"model": "claude-opus-5-5"}},
        # An unchanged shape is not repeated; a changed one is.
        {"type": "api-request-shape", "shapeHash": "s1", "timestamp": "2026-01-01T00:00:05Z",
         "shape": {"system": [{"type": "text", "text": "You are Claude Code."}],
                   "tools": [{"name": "Read", "input_schema": {}}]}},
        {"type": "api-request-shape", "shapeHash": "s2", "timestamp": "2026-01-01T00:00:09Z",
         "shape": {"system": [{"type": "text", "text": "You are Claude Code, v2."}], "tools": []}},
    ]

    def test_system_prompt_is_pinned_to_the_top_and_the_log_stays_silent(self):
        data = self._parse([_user("u1", None, "hi", "2026-01-01T00:00:01Z"),
                            *self._API_REQUEST_RECORDS])
        events = data["events"]
        self.assertEqual([e["kind"] for e in events], ["instructions"] * 3 + ["user"])
        self.assertEqual([e["label"] for e in events[:3]],
                         ["System prompt", "Environment", "System prompt (updated)"])
        self.assertEqual(events[0]["text"], "You are Claude Code.\n\n— Tools (1): Read")
        self.assertEqual(events[1]["text"], "# Environment\n - Platform: darwin")
        self.assertEqual(events[2]["text"], "You are Claude Code, v2.")

    def test_bulky_api_request_lines_are_skipped_before_parsing(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "session.jsonl"
            lines = [json.dumps(_user("u1", None, "hi", "2026-01-01T00:00:00Z"))]
            lines += [json.dumps(r, separators=(",", ":")) for r in self._API_REQUEST_RECORDS]
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            kept = [(r["type"], r.get("hash")) for r in claude._iter_records(path)]
        # Params and non-system blobs are dropped; the system blob and the
        # shapes (which carry the system prompt) are kept.
        self.assertEqual(kept, [
            ("user", None), ("api-request-shape", None), ("api-request-blob", "b0"),
            ("api-request-shape", None), ("api-request-shape", None),
        ])

    def test_environment_survives_unfamiliar_blob_layouts(self):
        text = "# Environment\n" + "workspace details " * 40
        records = [
            {"type": "api-request-blob", "hash": "b0",
             "message": {"content": text, "role": "system"}},
            {"type": "api-request-blob", "hash": "b0", "padding": "x" * 500,
             "message": {"role": "system", "content": text}},
            {"type": "api-request-blob", "hash": "b0",
             "metadata": {"message": {"role": "user"}},
             "message": {"content": text, "role": "system"}},
        ]
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "session.jsonl"
            for record in records:
                for separators in ((",", ":"), (", ", ": ")):
                    line = json.dumps(record, separators=separators)
                    # Mixed spacing still matches the compact type prefix.
                    line = line.replace('"type": "api-request-blob"',
                                        '"type":"api-request-blob"', 1)
                    with self.subTest(record=record, separators=separators):
                        path.write_text(line + "\n", encoding="utf-8")
                        self.assertEqual(list(claude._iter_records(path)), [record])
                        events = claude.parse_session(path)["events"]
                        self.assertEqual([(e["label"], e["text"]) for e in events],
                                         [("Environment", text)])

if __name__ == "__main__":
    unittest.main()
