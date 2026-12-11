import base64
import hashlib
import json
import re
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from council.app import DEFAULTS, Council, parse_prompt, window_html
from council.consensus import as_json, discuss
from council.files import apply_change, prepare_changes, safe_relative, snapshot
from council.model_catalog import antigravity_choices, claude_choices, codex_choices
from council.providers import MEMBERS, Cancelled, ProcessGroup, Providers, SessionError
from council.usage import claude_windows, codex_windows, gemini_windows


class Panel:
    def __init__(self, mode="agree"):
        self.group = ProcessGroup()
        self.mode = mode
        self.prompts = []
        self.lock = threading.Lock()

    def ask(self, seat, prompt):
        with self.lock:
            self.prompts.append((seat, prompt))
        if "Independently propose" in prompt:
            return "Independent proposal from " + seat
        if "CANDIDATE (JSON)" not in prompt:
            return "Second candidate" if "PREVIOUS CANDIDATE" in prompt else "First candidate"
        ballot = re.findall(r'"ballot":"(R\d+-[a-f0-9]+)"', prompt)[-1]
        if self.mode == "failure" and seat == "antigravity":
            raise SessionError("Provider failed")
        if self.mode == "invalid" and seat == "claude":
            return "I generally agree."
        if self.mode == "stale" and seat == "claude":
            ballot = "R0-0000000000000000"
        if self.mode == "cancel" and seat == "codex":
            self.group.stop()
            self.group.check()
        reject = seat == "claude" and (
            self.mode == "disagree" or self.mode == "revise" and ballot.startswith("R1-")
        )
        return json.dumps(
            {
                "ballot": ballot,
                "vote": "revise" if reject else "approve",
                "objection": "Correct the first line." if reject else "",
            }
        )


def run(panel, rounds=2):
    return discuss(panel, {"request": "A test"}, False, rounds, lambda *args: None)


class WindowTests(unittest.TestCase):
    def test_window_embeds_local_ui_resources(self):
        root = Path(__file__).resolve().parents[1]
        html = window_html(root)
        for name in ("style.css", "vendor/markdown-it.min.js", "settings.js", "ui.js"):
            content = (root / "council" / "ui" / name).read_text(encoding="utf-8")
            self.assertTrue(content and content in html, f"Missing embedded {name}")
        icon = base64.b64encode((root / "assets" / "council.ico").read_bytes()).decode("ascii")
        self.assertTrue(f'src="data:image/x-icon;base64,{icon}"' in html, "Missing window icon")
        markers = (
            "__APP_ICON__",
            "/*APP_STYLE*/",
            "/*MARKDOWN*/",
            "/*MODEL_SETTINGS*/",
            "/*APP_SCRIPT*/",
        )
        for marker in markers:
            self.assertFalse(marker in html, f"Unresolved template marker {marker}")


class ConsensusTests(unittest.TestCase):
    def test_goal_is_a_per_prompt_command(self):
        self.assertEqual(parse_prompt("  /GOAL\n  Compare them "), (True, "Compare them"))
        for literal in ("How does /goal work?", "/goals for next year", "/goalkeeper"):
            self.assertEqual(parse_prompt(literal), (False, literal))
        with tempfile.TemporaryDirectory() as folder:
            api = Council(folder)
            try:
                with self.assertRaisesRegex(SessionError, "after /goal"):
                    api.submit("", "/goal")
                self.assertFalse(api.state()["chats"])
            finally:
                api._db.close()

    def test_synthesis_and_goal_share_history_and_only_publish_final_answers(self):
        class Writers(Panel):
            def summarize(self, seat, prompt):
                self.prompts.append((seat, prompt))
                return "Combined answer."

        with tempfile.TemporaryDirectory() as folder:
            api = Council(folder)
            api._status = dict.fromkeys(MEMBERS, "Ready")
            api.configure(
                {
                    **DEFAULTS,
                    "summary_provider": "claude",
                    "summary_model": "sonnet",
                    "summary_effort": "high",
                }
            )
            try:
                chat = ""
                for index, prompt in enumerate(
                    ("One sentence please.", "/goal Double-check it.", "What changed?")
                ):
                    writers = Writers()
                    with patch("council.app.Providers", return_value=writers):
                        chat = api.submit(chat, prompt)
                        with api._changes:
                            self.assertTrue(api._changes.wait_for(lambda: api._active is None, 5))
                    turn = api.state(chat)["turns"][-1]
                    self.assertEqual(turn["prompt"], prompt)
                    self.assertEqual({seat for seat, _ in writers.prompts[:3]}, set(MEMBERS))
                    for _, proposal in writers.prompts[:3]:
                        self.assertIn('"request":"' + parse_prompt(prompt)[1] + '"', proposal)
                        self.assertNotIn("Independent proposal from", proposal)
                    if index == 1:
                        self.assertEqual(turn["phase"], "Agreed")
                        self.assertEqual(len(writers.prompts), 7)
                        self.assertIn("Combined answer.", writers.prompts[0][1])
                        continue
                    self.assertEqual(len(writers.prompts), 4)
                    seat, synthesis = writers.prompts[-1]
                    self.assertEqual(seat, "claude")
                    for member in MEMBERS:
                        self.assertIn("Independent proposal from " + member, synthesis)
                    self.assertIn('"request":"' + prompt + '"', synthesis)
                    self.assertEqual(turn["seats"]["claude"], "Summarized")
                    self.assertEqual(
                        (turn["phase"], turn["round"], turn["answer"]),
                        ("Synthesized", 0, "Combined answer."),
                    )
                    if index == 2:
                        self.assertIn("First candidate", synthesis)
                        self.assertIn('"prompt":"Double-check it."', synthesis)
            finally:
                api._db.close()
            api = Council(folder)
            try:
                self.assertEqual(api.state()["settings"]["summary_effort"], "high")
                self.assertEqual(api.state(chat)["turns"][0]["answer"], "Combined answer.")
            finally:
                api._db.close()

    def test_synthesis_waits_for_every_member_and_honors_stop(self):
        class Broken(Panel):
            def ask(self, member, prompt):
                if member == "claude" and self.mode == "missing":
                    raise SessionError("Missing proposal")
                return super().ask(member, prompt)

            def summarize(self, seat, prompt):
                if self.mode == "stop":
                    self.group.stop()
                    return "Late answer"
                raise AssertionError("Summarizer called with a missing proposal")

        for mode, error in [("missing", SessionError), ("stop", Cancelled)]:
            with self.subTest(mode=mode), self.assertRaises(error):
                discuss(
                    Broken(mode),
                    {"request": "Question"},
                    False,
                    3,
                    lambda *_: None,
                    summarizer="codex",
                )

    def test_idle_window_wakes_on_changes_and_exits_on_close(self):
        with tempfile.TemporaryDirectory() as folder:
            api = Council(folder)
            starting = api.state()["rev"]
            results = []

            def observe():
                results.append(api.wait_for_change(starting))

            observer = threading.Thread(target=observe, daemon=True)
            observer.start()
            api.configure({**DEFAULTS, "rounds": 4})
            observer.join(2)
            self.assertEqual(results, [starting + 1])
            self.assertEqual(api.wait_for_change(starting), starting + 1)
            closing = threading.Thread(
                target=lambda: results.append(api.wait_for_change(starting + 1)), daemon=True
            )
            closing.start()
            api._shutdown()
            closing.join(2)
            self.assertEqual(results, [starting + 1, None])
            api._db.close()

    def test_all_three_vote_on_identical_answer(self):
        panel = Panel()
        result = run(panel)
        self.assertEqual(result["answer"], "First candidate")
        ballots = [(m, p) for m, p in panel.prompts if "CANDIDATE (JSON)" in p]
        self.assertEqual(set(m for m, _ in ballots), set(MEMBERS))
        self.assertEqual(len(set(p for _, p in ballots)), 1)
        digest = hashlib.sha256(as_json(result).encode()).hexdigest()
        self.assertIn(f'"ballot":"R1-{digest[:16]}"', ballots[0][1])
        self.assertEqual(len(panel.prompts), 7)

    def test_revision_redistributes_objections_and_resets_votes(self):
        panel = Panel("revise")
        self.assertEqual(run(panel)["answer"], "Second candidate")
        votes = [(m, p) for m, p in panel.prompts if "CANDIDATE (JSON)" in p]
        self.assertEqual(len(votes), 6)
        for _, prompt in votes[3:]:
            self.assertIn("Correct the first line.", prompt)
            self.assertIn("Second candidate", prompt)

    def test_single_holdout_withholds_even_at_limit(self):
        self.assertIsNone(run(Panel("disagree")))

    def test_malformed_stale_and_failed_votes_withhold(self):
        for mode in ("invalid", "stale", "failure"):
            with self.subTest(mode=mode), self.assertRaises(SessionError):
                run(Panel(mode))

    def test_stop_withholds(self):
        with self.assertRaises(Cancelled):
            run(Panel("cancel"))

    def test_runtime_persists_only_final_text_and_restores_history(self):
        with tempfile.TemporaryDirectory() as folder:
            api = Council(folder)
            api._status = dict.fromkeys(MEMBERS, "Ready")
            panel = Panel()
            with patch("council.app.Providers", return_value=panel):
                chat = api.submit("", "/goal First prompt")
                for _ in range(200):
                    if not api.state(chat)["active"]:
                        break
                    time.sleep(0.02)
            turn = api.state(chat)["turns"][0]
            self.assertEqual(turn["phase"], "Agreed")
            self.assertEqual(turn["answer"], "First candidate")
            self.assertTrue(all(v == "Approved" for v in turn["seats"].values()))
            with patch("council.app.Providers", return_value=Panel("invalid")):
                api.submit(chat, "/goal Follow-up")
                for _ in range(200):
                    if not api.state(chat)["active"]:
                        break
                    time.sleep(0.02)
            turn = api.state(chat)["turns"][1]
            self.assertEqual(
                (turn["phase"], turn["answer"], turn["files"]), ("Interrupted", "", [])
            )
            api._db.close()
            api = Council(folder)
            self.assertEqual(len(api.state(chat)["turns"]), 2)
            self.assertEqual(api.state()["settings"], DEFAULTS)
            api._db.close()

    def test_file_application_and_stale_source(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "one.txt"
            path.write_bytes(b"one\r\n")
            items = snapshot([path], folder)
            changes = prepare_changes(
                items,
                [
                    {"path": "one.txt", "content": "two\r\n"},
                    {"path": "new/f.txt", "content": "new"},
                ],
            )
            path.write_bytes(b"other")
            with self.assertRaises(SessionError):
                apply_change(folder, changes[0])
            path.write_bytes(b"one\r\n")
            for change in changes:
                apply_change(folder, change)
                apply_change(folder, change)
            self.assertEqual(path.read_bytes(), b"two\r\n")
            self.assertEqual((Path(folder) / "new/f.txt").read_text(), "new")
            existing = {**changes[1], "content": "collision"}
            with self.assertRaises(SessionError):
                apply_change(folder, existing)

    def test_project_boundaries(self):
        for path in (
            "../a",
            "/file",
            "C:/file",
            "a:b",
            "con.txt",
            "a//b",
            "a/../x",
            "a/aux",
            "a. /x",
        ):
            self.assertFalse(safe_relative(path), path)


class ModelTests(unittest.TestCase):
    def test_catalogs_use_provider_capabilities(self):
        codex = codex_choices(
            json.dumps(
                {
                    "models": [
                        {
                            "slug": "alpha",
                            "display_name": "Alpha",
                            "visibility": "list",
                            "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}],
                        },
                        {"slug": "hidden", "visibility": "hide"},
                    ]
                }
            )
        )["codex"]
        self.assertEqual([model["id"] for model in codex], ["", "alpha"])
        self.assertEqual(codex[1]["levels"], {"": "alpha", "low": "alpha", "high": "alpha"})
        claude = claude_choices(
            json.dumps(
                {
                    "type": "control_response",
                    "response": {
                        "request_id": "catalog",
                        "response": {
                            "models": [
                                {
                                    "value": "default",
                                    "displayName": "Default",
                                    "supportsEffort": True,
                                    "supportedEffortLevels": ["high"],
                                },
                                {"value": "fixed", "displayName": "Fixed", "supportsEffort": False},
                            ]
                        },
                    },
                }
            )
        )
        self.assertEqual(claude["claude"][0]["levels"], {"": "", "high": ""})
        self.assertEqual(claude["claude"][1]["levels"], {"": "fixed"})
        agy = antigravity_choices(
            "gemini-core-high\tCore (High)\ngemini-core-low\tCore (Low)\n"
            "gemini-fixed\tFixed\nclaude-fast-low\tFast (Low)\n"
        )
        self.assertEqual(
            agy["antigravity"][0]["levels"], {"high": "gemini-core-high", "low": "gemini-core-low"}
        )
        self.assertEqual(agy["antigravity"][1]["levels"], {"": "gemini-fixed"})
        self.assertEqual(set(agy), {"antigravity"})
        self.assertEqual(len(agy["antigravity"]), 2)

    def test_preferences_survive_restart_and_failed_catalog_refresh(self):
        with tempfile.TemporaryDirectory() as folder:
            api = Council(folder)
            direct = {
                "codex_model": "alpha",
                "codex_effort": "high",
                "direct_model": "fixed",
                "direct_effort": "",
            }
            models = {
                "codex": [
                    {"id": "alpha", "label": "Alpha", "levels": {"": "alpha", "high": "alpha"}}
                ]
            }
            with patch("council.app.discover", return_value=models):
                api.model_options()
            api.configure({**DEFAULTS, **direct, "rounds": 2, "gemini_model": "gemini-core-high"})
            with self.assertRaises(SessionError):
                api.configure({**DEFAULTS, **direct, "codex_effort": "max"})
            api._db.close()
            api = Council(folder)
            try:
                with patch("council.app.discover", return_value={}):
                    result = api.model_options(True)
                self.assertEqual(result["models"], models)
                self.assertIn("codex", result["unavailable"])
                saved = api.state()["settings"]
                self.assertEqual({key: saved[key] for key in direct}, direct)
                self.assertEqual(saved["gemini_model"], "gemini-core-high")
            finally:
                api._db.close()

    def test_selected_model_and_effort_reach_each_cli(self):
        group = ProcessGroup()
        settings = {
            **DEFAULTS,
            "codex_model": "alpha",
            "codex_effort": "high",
            "direct_model": "sonnet",
            "direct_effort": "medium",
            "gemini_model": "gemini-core-low",
        }

        def respond(args, prompt, cwd):
            if args[0] == "codex":
                Path(args[args.index("-o") + 1]).write_text("ok", encoding="utf-8")
                return 0, "", ""
            if args[0] == "claude":
                return 0, '{"subtype":"success","result":"ok"}', ""
            return 0, '{"event":"result","result":{"status":"SUCCESS","response":"ok"}}', ""

        with (
            patch("council.providers.executable", side_effect=lambda key: key),
            patch.object(group, "run", side_effect=respond) as execute,
        ):
            panel = Providers(group, settings)
            for seat in MEMBERS:
                self.assertEqual(panel.ask(seat, "example"), "ok")
                args = execute.call_args.args[0]
                expected = {"codex": "alpha", "claude": "sonnet", "antigravity": "gemini-core-low"}
                self.assertEqual(args[args.index("--model") + 1], expected[seat])
                if seat == "codex":
                    self.assertIn('model_reasoning_effort="high"', args)
                elif seat == "claude":
                    self.assertEqual(args[args.index("--effort") + 1], "medium")
            panel = Providers(group, {**DEFAULTS, "codex_effort": ""})
            for seat in ("codex", "claude"):
                panel.ask(seat, "example")
                args = execute.call_args.args[0]
                self.assertNotIn("--model", args)
                self.assertNotIn("--effort", args)
                self.assertFalse(any("model_reasoning_effort" in arg for arg in args))
            for seat, model, effort in [
                ("codex", "summary-gpt", "xhigh"),
                ("claude", "opus", "high"),
                ("antigravity", "gemini-core-high", ""),
            ]:
                panel = Providers(
                    group, {**settings, "summary_model": model, "summary_effort": effort}
                )
                self.assertEqual(panel.summarize(seat, "combine"), "ok")
                args = execute.call_args.args[0]
                self.assertEqual(args[args.index("--model") + 1], model)
                if seat == "codex":
                    self.assertIn('model_reasoning_effort="xhigh"', args)
                elif seat == "claude":
                    self.assertEqual(args[args.index("--effort") + 1], effort)

    def test_retired_route_cannot_substitute_for_claude_login(self):
        with tempfile.TemporaryDirectory() as folder:
            api = Council(folder)
            with api._db:
                api._db.execute(
                    "INSERT INTO prefs VALUES('claude_route', ?)", (json.dumps("antigravity"),)
                )
                api._db.execute("INSERT INTO prefs VALUES('rounds','4')")
            api._db.close()
            api = Council(folder)
            try:
                self.assertEqual(api.state()["settings"], {**DEFAULTS, "rounds": 4})
                api._status = {**dict.fromkeys(MEMBERS, "Ready"), "claude": "Sign in"}
                with self.assertRaisesRegex(SessionError, "Claude Code"):
                    api.submit("", "example")
                with self.assertRaises(SessionError):
                    api.configure({**DEFAULTS, "gemini_model": "claude-test"})
            finally:
                api._db.close()

    def test_round_limits_and_last_ballot(self):
        with tempfile.TemporaryDirectory() as folder:
            api = Council(folder)
            for value in (1, 8, 9, 99):
                api.configure({**DEFAULTS, "rounds": value})
            for value in (0, 100, 3.5, True):
                with self.assertRaises(SessionError):
                    api.configure({**DEFAULTS, "rounds": value})
            self.assertEqual(api.state()["settings"]["rounds"], 99)
            api._db.close()
        panel = Panel("disagree")
        self.assertIsNone(run(panel, 99))
        self.assertTrue(any('"ballot":"R99-' in p for _, p in panel.prompts))

    def test_remaining_quota_uses_correct_units_and_members(self):
        result = {
            "rateLimits": {
                "primary": {"windowDurationMins": 300, "usedPercent": 100},
                "secondary": {"windowDurationMins": 10080, "usedPercent": 12},
            }
        }
        self.assertEqual([w["remaining"] for w in codex_windows(result, "")], [0, 88])
        report = {
            "rate_limits_available": True,
            "rate_limits": {
                "limits": [
                    {"group": "weekly", "percent": 0, "is_active": True},
                    {"group": "session", "percent": 72.5},
                    {"group": "weekly", "percent": 99, "is_active": False},
                ]
            },
        }
        self.assertEqual([w["remaining"] for w in claude_windows(report)], [100, 27.5])
        groups = [
            {
                "name": "Gemini Models",
                "buckets": [{"window": "weekly", "remaining_fraction": 0.25}],
            },
            {"name": "Claude models", "buckets": [{"remaining_fraction": 0}]},
        ]
        self.assertEqual(
            gemini_windows(groups, "gemini-core"),
            [{"label": "Weekly", "remaining": 25, "reset": None}],
        )
        self.assertEqual(codex_windows({}, ""), [])
        self.assertEqual(claude_windows({"rate_limits_available": False}), [])


if __name__ == "__main__":
    unittest.main()
