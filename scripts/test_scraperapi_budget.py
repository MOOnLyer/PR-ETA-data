"""Exercise credit reservations with a local bare origin, never the real repository."""
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import scraperapi_budget as budget


class ReservationTests(unittest.TestCase):
    def test_expiration_and_corrupt_ledger(self):
        now = 1800000000
        expired = now - budget.WINDOW_SECONDS
        text = json.dumps([[expired, 20], [expired + 1, 10], [now, 20]])
        self.assertEqual(budget.active_reservations(text, now),
                         [[expired + 1, 10], [now, 20]])
        for bad in ("", "{}", "[[123,-10]]", "[[123,true]]", "[[123]]",
                    json.dumps([[now + 1, 20]])):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                budget.active_reservations(bad, now)

    def test_only_main_can_publish_and_missing_ledger_fails_closed(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(
                os.environ, GITHUB_ACTIONS="true", GITHUB_REF="refs/heads/feature"):
            path = Path(root) / "missing.json"
            with self.assertRaises(ValueError):
                budget.reserve(10, publish=True, path=path)
            os.environ["GITHUB_REF"] = "refs/heads/main"
            with self.assertRaises(FileNotFoundError):
                budget.reserve(10, publish=True, path=path)

    def test_persist_before_request_across_clean_checkouts_and_reject_stale_writer(self):
        def git(*args):
            return subprocess.run(["git", *args], check=True, capture_output=True,
                                  text=True).stdout

        # Strip any git worktree, token, hook or config overrides from the runner.
        env = dict(PATH=os.environ["PATH"], GIT_CONFIG_NOSYSTEM="1",
                   GIT_CONFIG_GLOBAL=os.devnull, GITHUB_ACTIONS="true",
                   GITHUB_REF="refs/heads/main", GIT_AUTHOR_NAME="Test",
                   GIT_AUTHOR_EMAIL="test@example.com", GIT_COMMITTER_NAME="Test",
                   GIT_COMMITTER_EMAIL="test@example.com")
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, env, clear=True):
            original = Path.cwd()
            try:
                os.chdir(temp)
                git("init", "--bare", "--initial-branch=main", "remote")
                git("clone", "remote", "run")
                os.chdir("run")
                budget.LEDGER.parent.mkdir()
                now = int(budget.time.time())
                budget.LEDGER.write_text(json.dumps([[now, 20]] * 44))
                git("add", str(budget.LEDGER))
                git("commit", "-m", "fixture: 880 reserved")
                git("push", "origin", "main")
                git("clone", "../remote", "../stale")
                self.assertTrue(budget.reserve(10, publish=True))
                os.chdir("../stale")
                with self.assertRaises(subprocess.CalledProcessError):
                    budget.reserve(20, publish=True)
                git("clone", "../remote", "../next")
                os.chdir("../next")
                self.assertFalse(budget.reserve(20, publish=True))
                self.assertTrue(budget.reserve(10, publish=True))
                self.assertFalse(budget.reserve(10, publish=True))
                records = json.loads(git("--git-dir=../remote", "show", f"main:{budget.LEDGER}"))
                self.assertEqual(sum(cost for _, cost in records), 900)
            finally:
                os.chdir(original)
