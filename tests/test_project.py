import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from council.app import Council
from council.project import Project, project_from_message
from council.providers import MEMBERS, SessionError, cli_environment
from tests.test_council import Panel


class ProjectTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.repo = self.base / "dev" / "sample project"
        self.repo.mkdir(parents=True)
        (self.repo / "src").mkdir()
        self.file = self.repo / "src" / "rules.py"
        self.file.write_text("MAX_ROLLS = 7\n", encoding="utf-8")

    def test_folder_binding_from_user_paths(self):
        path = str(self.repo)
        for prompt in (
            path,
            f'"{path}"',
            f'Open "{path}" and review the code',
            "Review this folder\n" + path,
        ):
            self.assertEqual(project_from_message(prompt), path)
        with patch("council.project.documents_path", return_value=self.base):
            (self.base / "dev" / "contender").mkdir()
            self.assertEqual(
                project_from_message(
                    "Find the biggest issues in Documents/dev somewhere there is a folder contender"
                ),
                str(self.base / "dev" / "contender"),
            )
        self.assertEqual(project_from_message("It used to be at " + path, standalone=True), "")
        with self.assertRaisesRegex(SessionError, "open that folder"):
            project_from_message(str(self.base / "missing"))

    def test_search_boundaries_and_paging(self):
        work = Project(self.repo, lambda: None)
        (self.repo / ".env").write_text("MAX_ROLLS=999", encoding="utf-8")
        (self.repo / "node_modules").mkdir()
        (self.repo / "node_modules" / "skip.js").write_text("MAX_ROLLS=777", encoding="utf-8")
        search = work.inspect([{"search": "MAX_ROLLS"}])[0]
        self.assertEqual(
            search["matches"], [{"path": "src/rules.py", "line": 1, "text": "MAX_ROLLS = 7"}]
        )
        for path in (".env", "../outside.py", "node_modules/skip.js"):
            self.assertIn("error", work.inspect([{"read": path}])[0])
        data = "A" * 17 + "\n" + "✦" * 23 + "\n"
        self.file.write_bytes(data.encode())
        page = {"line": 1, "column": 1}
        text = ""
        while page:
            part = work.read("src/rules.py", page["line"], 6, page["column"])
            text += part["text"]
            page = part["next"]
        self.assertEqual(text, data)
        self.assertEqual(work.originals["src/rules.py"]["content"], data)
        self.file.write_text("changed", encoding="utf-8")
        self.assertIn("changed", work.inspect([{"read": "src/rules.py"}])[0]["error"])

    def test_legacy_chat_shares_local_evidence_with_each_voter(self):
        api = Council(self.base / "profile")
        self.addCleanup(api._db.close)
        chat = "old"
        with api._db:
            api._db.execute("INSERT INTO chats VALUES(?,?,?,?)", (chat, "Review rules", "", 1))
            api._db.execute(
                "INSERT INTO turns(id,chat,created,prompt,attached,phase,seats,files,route,answer) VALUES(?,?,1,?,'[]','Agreed','{}','[]','direct',?)",
                ("old-turn", chat, str(self.repo), "Please upload a ZIP."),
            )
        api.select_chat(chat)
        self.assertEqual(api.state(chat)["project"], str(self.repo))
        api._status = dict.fromkeys(MEMBERS, "Ready")

        class Reviewer(Panel):
            def ask(self, member, prompt):
                if "Independently propose" in prompt and "END INSPECTION" not in prompt:
                    return json.dumps({"inspect": [{"read": "src/rules.py"}]})
                if "CANDIDATE (JSON)" in prompt:
                    assert "MAX_ROLLS = 7" in prompt
                if "Write a single final answer" in prompt and "CANDIDATE (JSON)" not in prompt:
                    return json.dumps(
                        {
                            "answer": "The old limit is seven.",
                            "files": [{"path": "src/rules.py", "content": "MAX_ROLLS = 9\n"}],
                        }
                    )
                return super().ask(member, prompt)

        panel = Reviewer()
        with patch("council.app.Providers", return_value=panel):
            api.submit(chat, "/goal Raise the limit to nine now.")
            with api._changes:
                self.assertTrue(api._changes.wait_for(lambda: api._active is None, 5))
        turn = api.state(chat)["turns"][-1]
        self.assertEqual(turn["phase"], "Agreed")
        self.assertEqual(
            {member for member, prompt in panel.prompts if "CANDIDATE (JSON)" in prompt},
            set(MEMBERS),
        )
        self.assertEqual(self.file.read_text(), "MAX_ROLLS = 7\n")
        api.apply_file(turn["id"], 0)
        self.assertEqual(self.file.read_text(), "MAX_ROLLS = 9\n")
        api.select_chat("")
        api.select_chat(chat)
        self.assertEqual(api.state(chat)["project"], str(self.repo))

    def test_existing_file_must_be_read_before_replacement(self):
        work = Project(self.repo, lambda: None)
        proposed = [{"path": "src/rules.py", "content": "changed"}]
        with self.assertRaisesRegex(ValueError, "not fully read"):
            work.check_edits(proposed, [])
        work.inspect([{"read": "src/rules.py"}])
        work.check_edits(proposed, [])

    def test_antigravity_only_disables_updater_in_child_environment(self):
        with patch.dict(os.environ, {"AGY_CLI_DISABLE_AUTO_UPDATE": "false"}):
            self.assertEqual(
                cli_environment(r"C:\tools\agy.exe")["AGY_CLI_DISABLE_AUTO_UPDATE"], "true"
            )
            self.assertEqual(os.environ["AGY_CLI_DISABLE_AUTO_UPDATE"], "false")
            self.assertIsNone(cli_environment(r"C:\tools\claude.exe"))
