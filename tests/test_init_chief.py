"""Unit tests for `init --role`: replacing the untouched default chief, refusing a second chief, no tracebacks."""

from __future__ import annotations

import atexit
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

# Test this checkout's code, not the copy the venv has installed.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

# The server reads its settings once, at import: give it a private home, then restore the environment.
# Other test modules reuse the imported server, so its home must outlive this module: remove it at exit.
_HOME = tempfile.mkdtemp()
atexit.register(shutil.rmtree, _HOME, ignore_errors=True)
with mock.patch.dict(os.environ, {"CONCLAVE_HOME": _HOME, "CONCLAVE_LOG_LEVEL": "WARNING"}):
    for name in ("CONCLAVE_AGENT_ID", "CONCLAVE_TEAM", "CONCLAVE_WAIT_TOOL", "CONCLAVE_PROGRESS_SECONDS"):
        os.environ.pop(name, None)
    from conclave import server  # noqa: E402


class EnsureMemberTest(unittest.TestCase):
    """Each test gets a fresh Conclave home: the default team.json and an empty database."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        self.team_path = home / "team.json"
        for attr, value in (("TEAM_PATH", self.team_path), ("DB_PATH", home / "conclave.db")):
            patcher = mock.patch.object(server, attr, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        server._init_storage()
        server._load_team()

    def ensure(self, agent: str, role: str | None) -> tuple[str, str]:
        out = io.StringIO()
        with redirect_stdout(out):
            result = server._ensure_member(agent, role)
        return result, out.getvalue()

    def agents(self) -> dict[str, str]:
        data = json.loads(self.team_path.read_text(encoding="utf-8"))
        return {name: spec["role"] for name, spec in data["agents"].items()}

    def assert_refused_as_second_chief(self, chief: str, agent: str) -> None:
        before = self.team_path.read_text(encoding="utf-8")
        with self.assertRaises(server.ConclaveError) as caught:
            self.ensure(agent, "chief")
        self.assertEqual(
            str(caught.exception),
            f"'{chief}' is already the chief in {self.team_path}; a team has exactly one chief. "
            f"Run init with --agent {chief}, or edit {self.team_path}.",
        )
        self.assertEqual(self.team_path.read_text(encoding="utf-8"), before)

    def test_new_chief_replaces_the_untouched_default_chief(self) -> None:
        role, printed = self.ensure("boss", "chief")
        self.assertEqual(role, "chief")
        self.assertEqual(self.agents(), {"dev": "worker", "leadtech": "reviewer", "boss": "chief"})
        self.assertEqual(len(printed.splitlines()), 1)
        self.assertIn("architecte", printed)
        self.assertIn("boss", printed)

    def test_agents_added_before_are_kept(self) -> None:
        self.ensure("qa", "reviewer")
        self.ensure("boss", "chief")
        self.assertEqual(self.agents(), {"dev": "worker", "leadtech": "reviewer", "qa": "reviewer", "boss": "chief"})

    def test_a_default_chief_that_connected_is_kept(self) -> None:
        with server._db() as conn:
            conn.execute("INSERT INTO presence VALUES (?, ?)", ("architecte", server._now()))
        self.assert_refused_as_second_chief("architecte", "boss")

    def test_a_default_chief_that_delegated_a_job_is_kept(self) -> None:
        with server._db() as conn:
            conn.execute(
                "INSERT INTO jobs (id, delegator, assignee, reviewer, description, context, status, created_at, "
                "updated_at) VALUES (?, 'architecte', 'dev', 'leadtech', 'd', 'c', 'pending', ?, ?)",
                ("0" * 32, server._now(), server._now()),
            )
        self.assert_refused_as_second_chief("architecte", "boss")

    def test_a_default_chief_that_sent_a_message_is_kept(self) -> None:
        with server._db() as conn:
            server._post(conn, "architecte", "dev", "question", "Ready?")
        self.assert_refused_as_second_chief("architecte", "boss")

    def test_a_default_chief_with_an_edited_description_is_kept(self) -> None:
        data = json.loads(self.team_path.read_text(encoding="utf-8"))
        data["agents"]["architecte"]["description"] = "Our lead."
        self.team_path.write_text(json.dumps(data), encoding="utf-8")
        self.assert_refused_as_second_chief("architecte", "boss")

    def test_a_second_new_chief_is_refused(self) -> None:
        self.ensure("boss", "chief")
        self.assert_refused_as_second_chief("boss", "other")

    def test_an_invalid_team_is_a_conclave_error(self) -> None:
        for name in ("qa", "ops", "sec", "docs", "perf"):
            self.ensure(name, "worker")
        before = self.team_path.read_text(encoding="utf-8")
        with self.assertRaises(server.ConclaveError) as caught:
            self.ensure("ninth", "worker")
        self.assertIn("a team needs 2 to 8 agents, got 9", str(caught.exception))
        self.assertEqual(self.team_path.read_text(encoding="utf-8"), before)

    def test_an_invalid_team_file_is_a_conclave_error(self) -> None:
        self.team_path.write_text(json.dumps({"agents": {"solo": {"role": "chief"}}}), encoding="utf-8")
        with self.assertRaises(server.ConclaveError) as caught:
            self.ensure("dev", "worker")
        self.assertIn("a team needs 2 to 8 agents, got 1", str(caught.exception))

    def test_a_member_with_the_same_role_keeps_it(self) -> None:
        before = self.team_path.read_text(encoding="utf-8")
        self.assertEqual(self.ensure("dev", "worker"), ("worker", ""))
        self.assertEqual(self.ensure("architecte", None), ("chief", ""))
        self.assertEqual(self.team_path.read_text(encoding="utf-8"), before)

    def test_a_conflicting_role_is_refused(self) -> None:
        with self.assertRaisesRegex(server.ConclaveError, "'dev' is already a worker"):
            self.ensure("dev", "chief")

    def test_a_missing_agent_without_role_is_refused_with_the_hint(self) -> None:
        with self.assertRaisesRegex(server.ConclaveError, "pass --role"):
            self.ensure("qa", None)

    def test_a_new_worker_is_added(self) -> None:
        self.assertEqual(self.ensure("qa", "worker"), ("worker", ""))
        self.assertEqual(self.agents()["qa"], "worker")


if __name__ == "__main__":
    unittest.main()
