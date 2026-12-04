"""Unit tests for the wait loop: progress keepalive with a fake clock, the idle brake, the OpenCode installer."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

# Test this checkout's code, not the copy the venv has installed.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

_HOME = tempfile.TemporaryDirectory()
# The server reads its settings once, at import: give it a private home, then restore the environment.
with mock.patch.dict(os.environ, {"CONCLAVE_HOME": _HOME.name, "CONCLAVE_LOG_LEVEL": "WARNING"}):
    for name in ("CONCLAVE_AGENT_ID", "CONCLAVE_TEAM", "CONCLAVE_WAIT_TOOL", "CONCLAVE_PROGRESS_SECONDS"):
        os.environ.pop(name, None)
    from conclave import server  # noqa: E402


def tearDownModule() -> None:  # noqa: N802 (unittest hook name)
    _HOME.cleanup()


class FakeClock:
    """Monotonic time that only moves when the code under test sleeps."""

    def __init__(self) -> None:
        self.t = 1000.0

    def now(self) -> float:
        return self.t

    async def sleep(self, seconds: float) -> None:
        self.t += seconds


class FakeContext:
    """Stands in for FastMCP's Context: records every progress report."""

    def __init__(self) -> None:
        self.reports: list[float] = []

    async def report_progress(self, progress: float, total: float | None = None, message: str | None = None) -> None:
        self.reports.append(progress)


class BrokenContext:
    """A context whose progress sends fail, like a closed transport. Optionally posts a message on the first one."""

    def __init__(self, message: str | None = None) -> None:
        self.calls = 0
        self.message = message

    async def report_progress(self, progress: float, total: float | None = None, message: str | None = None) -> None:
        self.calls += 1
        if self.message is not None and self.calls == 1:
            with server._db() as conn:
                server._post(conn, "architecte", "dev", "question", self.message)
        raise RuntimeError("write stream closed")


class WaitTestCase(unittest.TestCase):
    def setUp(self) -> None:
        server._init_storage()
        server._idle_streak.clear()
        with server._db() as conn:
            conn.execute("DELETE FROM messages")
        self.clock = FakeClock()
        patcher = mock.patch.object(server, "CLOCK", server.WaitClock(now=self.clock.now, sleep=self.clock.sleep))
        patcher.start()
        self.addCleanup(patcher.stop)


class WaitProgressTest(WaitTestCase):
    def test_on_tick_is_called_every_progress_period_while_blocking(self) -> None:
        ticks: list[float] = []

        async def on_tick(waited: float) -> None:
            ticks.append(waited)

        result = asyncio.run(server._wait("dev", 50, on_tick=on_tick))
        self.assertEqual(result, {"status": "idle", "events": []})
        self.assertEqual(ticks, [20.0, 40.0])

    def test_a_short_period_ticks_more_often(self) -> None:
        ticks: list[float] = []

        async def on_tick(waited: float) -> None:
            ticks.append(waited)

        with mock.patch.object(server, "PROGRESS_SECONDS", 5):
            asyncio.run(server._wait("dev", 12, on_tick=on_tick))
        self.assertEqual(ticks, [5.0, 10.0])

    def test_wait_without_callback_still_works_for_the_cli(self) -> None:
        result = asyncio.run(server._wait("dev", 3))
        self.assertEqual(result["status"], "idle")
        self.assertEqual(self.clock.t, 1003.0)

    def test_blocking_wait_for_work_reports_progress(self) -> None:
        ctx = FakeContext()
        result = asyncio.run(server.wait_for_work("dev", 50, ctx=ctx))  # type: ignore[arg-type]
        self.assertEqual(result["status"], "idle")
        self.assertEqual(ctx.reports, [20.0, 40.0])

    def test_instant_answers_send_no_progress_then_the_brake_does(self) -> None:
        ctx = FakeContext()
        with mock.patch.object(server, "INSTANT_WAIT", True):
            for _ in range(server.IDLE_ANSWERS_BEFORE_BLOCKING):
                asyncio.run(server.wait_for_work("dev", 50, ctx=ctx))  # type: ignore[arg-type]
            self.assertEqual(ctx.reports, [])
            asyncio.run(server.wait_for_work("dev", 50, ctx=ctx))  # type: ignore[arg-type]
        self.assertEqual(ctx.reports, [20.0, 40.0])

    def test_events_end_the_wait_before_any_progress(self) -> None:
        with server._db() as conn:
            server._post(conn, "architecte", "dev", "question", "ready?")
        ctx = FakeContext()
        result = asyncio.run(server.wait_for_work("dev", 50, ctx=ctx))  # type: ignore[arg-type]
        self.assertEqual(result["status"], "events")
        self.assertEqual(ctx.reports, [])


class FailingProgressTest(WaitTestCase):
    def test_a_failing_progress_send_does_not_fail_the_call(self) -> None:
        ctx = BrokenContext()
        with self.assertLogs(server.log, "WARNING") as logs:
            result = asyncio.run(server.wait_for_work("dev", 50, ctx=ctx))  # type: ignore[arg-type]
        self.assertEqual(result["status"], "idle")
        self.assertEqual(ctx.calls, 2)
        self.assertEqual(len(logs.records), 1, "one warning per call, not per tick")
        self.assertEqual(logs.records[0].ctx["error"], "RuntimeError")  # type: ignore[attr-defined]

    def test_a_message_posted_during_the_wait_is_still_returned(self) -> None:
        ctx = BrokenContext(message="still there?")
        with self.assertLogs(server.log, "WARNING"):
            result = asyncio.run(server.wait_for_work("dev", 50, ctx=ctx))  # type: ignore[arg-type]
        self.assertEqual(result["status"], "events")
        self.assertEqual([e["content"] for e in result["events"]], ["still there?"])


class ProgressSecondsTest(unittest.TestCase):
    def test_valid_values(self) -> None:
        self.assertEqual(server._progress_seconds("20"), 20.0)
        self.assertEqual(server._progress_seconds("1"), 1.0)
        self.assertEqual(server._progress_seconds("2.5"), 2.5)

    def test_invalid_values_refuse_to_start_and_name_the_variable(self) -> None:
        for raw in ("nan", "inf", "-inf", "0", "-1", "0.5", "abc", ""):
            with self.subTest(raw=raw):
                with self.assertRaises(SystemExit) as caught:
                    server._progress_seconds(raw)
                self.assertIn("CONCLAVE_PROGRESS_SECONDS", str(caught.exception.code))

    def test_the_server_refuses_to_start(self) -> None:
        env = {**os.environ, "CONCLAVE_HOME": _HOME.name, "CONCLAVE_PROGRESS_SECONDS": "abc"}
        ran = subprocess.run(
            [sys.executable, str(Path(server.__file__))], env=env, capture_output=True, text=True, timeout=30
        )
        self.assertEqual(ran.returncode, 1)
        self.assertIn("CONCLAVE_PROGRESS_SECONDS", ran.stderr)
        self.assertNotIn("Traceback", ran.stderr)


class WaitSecondsTest(unittest.TestCase):
    def test_block_mode_waits_the_requested_time(self) -> None:
        with mock.patch.object(server, "INSTANT_WAIT", False):
            self.assertEqual(server._wait_seconds(10, 50), 50)

    def test_instant_mode_brake_is_unchanged(self) -> None:
        with mock.patch.object(server, "INSTANT_WAIT", True):
            got = [server._wait_seconds(streak, 50) for streak in range(7)]
        self.assertEqual(got, [0, 0, 0, 50.0, 100.0, 200.0, 400.0])

    def test_instant_mode_brake_is_capped_by_the_idle_timeout(self) -> None:
        with mock.patch.object(server, "INSTANT_WAIT", True):
            self.assertEqual(server._wait_seconds(20, 50), server.team().idle_timeout_minutes * 60)


class WaitToolSchemaTest(unittest.TestCase):
    def schema(self) -> dict[str, Any]:
        tools = asyncio.run(server.mcp.list_tools())
        return next(t.inputSchema for t in tools if t.name == "wait_for_work")

    def test_context_stays_out_of_the_tool_schema(self) -> None:
        self.assertEqual(set(self.schema()["properties"]), {"agent_id", "timeout_seconds"})

    def test_timeout_bound_is_the_named_maximum(self) -> None:
        self.assertEqual(server.WAIT_TOOL_MAX_SECONDS, 3600)
        self.assertEqual(self.schema()["properties"]["timeout_seconds"]["maximum"], server.WAIT_TOOL_MAX_SECONDS)


class InstallOpenCodeTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.project = Path(tmp.name)

    def entry(self) -> dict[str, Any]:
        entry: dict[str, Any] = json.loads((self.project / "opencode.json").read_text())["mcp"]["conclave"]
        return entry

    def test_init_writes_an_mcp_timeout_longer_than_the_longest_wait(self) -> None:
        server._install_opencode(self.project, "dev", "worker")
        self.assertEqual(self.entry()["timeout"], (server.WAIT_TOOL_MAX_SECONDS + 60) * 1000)

    def test_init_timeout_covers_a_longer_idle_timeout(self) -> None:
        long_team = server.Team.model_validate({**server.DEFAULT_TEAM.model_dump(), "idle_timeout_minutes": 120})
        with mock.patch.object(server, "team", return_value=long_team):
            server._install_opencode(self.project, "dev", "worker")
        self.assertEqual(self.entry()["timeout"], (120 * 60 + 60) * 1000)

    def test_init_again_updates_an_old_timeout(self) -> None:
        (self.project / "opencode.json").write_text(json.dumps({"mcp": {"conclave": {"timeout": 60000}}}))
        server._install_opencode(self.project, "dev", "worker")
        self.assertEqual(self.entry()["timeout"], 3_660_000)


if __name__ == "__main__":
    unittest.main()
