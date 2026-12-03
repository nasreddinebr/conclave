"""Unit tests for the dispatcher: fake runner, fake waits and sleeps, a temp session store."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import threading
import unittest
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from unittest import mock

# Test this checkout's code, not the copy the venv has installed.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from conclave.dispatch import Dispatcher, HermesRunner, RunResult, SessionStore  # noqa: E402

EVENT = {"type": "task", "sender": "boss", "created_at": "now", "content": "do it"}


@dataclass
class FakeRunner:
    results: list[RunResult]
    calls: list[tuple[str, str | None]] = field(default_factory=list)

    def run(self, prompt: str, session_id: str | None) -> RunResult:
        self.calls.append((prompt, session_id))
        return self.results.pop(0)


def ok(session_id: str = "s1") -> RunResult:
    return RunResult(exit_code=0, session_id=session_id, output="done")


def failed(session_id: str | None = None) -> RunResult:
    return RunResult(exit_code=1, session_id=session_id, output="provider error")


class DispatcherTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.store = SessionStore(Path(self.tmp.name))
        self.waits: list[list[dict[str, Any]] | None] = []
        self.delays: list[float] = []

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def dispatcher(self, runner: FakeRunner, **extra: Any) -> Dispatcher:
        return Dispatcher(
            agent="dev",
            client="hermes",
            runner=runner,
            store=self.store,
            wait_events=lambda: self.waits.pop(0),
            render=lambda events: f"EVENTS:{len(events)}",
            bootstrap="BOOT",
            sleep=self.delays.append,
            **extra,
        )

    def test_idle_does_not_call_the_runner(self) -> None:
        runner = FakeRunner([])
        self.waits = [None]
        self.assertFalse(self.dispatcher(runner).step())
        self.assertEqual(runner.calls, [])

    def test_first_wake_uses_bootstrap_and_saves_the_session(self) -> None:
        runner = FakeRunner([ok("s1")])
        self.waits = [[EVENT]]
        self.assertTrue(self.dispatcher(runner).step())
        self.assertEqual(runner.calls, [("BOOT\n\nEVENTS:1", None)])
        self.assertEqual(self.store.load("dev", "hermes"), "s1")

    def test_later_wakes_resume_without_bootstrap(self) -> None:
        self.store.save("dev", "hermes", "s1")
        runner = FakeRunner([ok("s1")])
        self.waits = [[EVENT, EVENT]]
        self.dispatcher(runner).step()
        self.assertEqual(runner.calls, [("EVENTS:2", "s1")])

    def test_failure_retries_the_same_prompt_with_backoff(self) -> None:
        runner = FakeRunner([failed(), failed(), failed(), ok("s2")])
        self.waits = [[EVENT]]
        dispatcher = self.dispatcher(runner, base_delay=5, max_delay=12)
        with self.assertLogs("conclave.dispatch", "WARNING"):
            self.assertTrue(dispatcher.step())
        self.assertEqual(runner.calls, [("BOOT\n\nEVENTS:1", None)] * 4)
        self.assertEqual(self.delays, [5, 10, 12])
        self.assertEqual(self.store.load("dev", "hermes"), "s2")

    def test_exhausted_retries_drop_the_stored_session(self) -> None:
        self.store.save("dev", "hermes", "s1")
        runner = FakeRunner([failed("s1")] * 3)
        self.waits = [[EVENT]]
        with self.assertLogs("conclave.dispatch", "ERROR") as logs:
            self.assertTrue(self.dispatcher(runner, max_attempts=3).step())
        self.assertEqual(runner.calls, [("EVENTS:1", "s1")] * 3)
        self.assertEqual(self.delays, [5, 10])
        self.assertIsNone(self.store.load("dev", "hermes"))
        self.assertTrue(any("dev" in line and "1 event(s) lost" in line for line in logs.output), logs.output)
        self.assertTrue(any("dropped" in line for line in logs.output), logs.output)

    def test_exhausted_retries_without_a_session_still_return(self) -> None:
        runner = FakeRunner([failed()] * 2)
        self.waits = [[EVENT]]
        with self.assertLogs("conclave.dispatch", "ERROR"):
            self.assertTrue(self.dispatcher(runner, max_attempts=2).step())
        self.assertIsNone(self.store.load("dev", "hermes"))

    def test_prompt_never_logged_at_info(self) -> None:
        runner = FakeRunner([ok("s1")])
        self.waits = [[EVENT]]
        with self.assertLogs("conclave.dispatch", "INFO") as logs:
            self.dispatcher(runner).step()
        self.assertFalse(any("BOOT" in line or "EVENTS" in line for line in logs.output), logs.output)

    def test_run_forever_once_stops_after_handled_events(self) -> None:
        runner = FakeRunner([ok("s1")])
        self.waits = [None, None, [EVENT], [EVENT]]
        self.dispatcher(runner).run_forever(once=True)
        self.assertEqual(len(runner.calls), 1)
        self.assertEqual(len(self.waits), 1)

    def test_run_forever_stops_when_the_event_is_set(self) -> None:
        stop = threading.Event()

        def wait() -> None:
            stop.set()

        dispatcher = self.dispatcher(FakeRunner([]))
        dispatcher.wait_events = wait
        dispatcher.run_forever(stop=stop)
        self.assertTrue(stop.is_set())


class SessionStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.store = SessionStore(self.home)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_save_then_load(self) -> None:
        self.store.save("dev", "hermes", "abc")
        self.assertEqual(self.store.load("dev", "hermes"), "abc")
        self.assertTrue((self.home / "dispatch" / "dev.json").is_file())
        self.assertEqual(list((self.home / "dispatch").iterdir()), [self.home / "dispatch" / "dev.json"])

    def test_missing_file_loads_none(self) -> None:
        self.assertIsNone(self.store.load("dev", "hermes"))

    def test_session_of_another_client_is_ignored(self) -> None:
        self.store.save("dev", "openclaw", "abc")
        self.assertIsNone(self.store.load("dev", "hermes"))

    def test_corrupt_file_loads_none(self) -> None:
        path = self.home / "dispatch" / "dev.json"
        path.parent.mkdir(parents=True)
        with self.assertLogs("conclave.dispatch", "WARNING"):
            for content in ("{not json", "[1, 2]", '{"client": "hermes", "session_id": 3}'):
                path.write_text(content)
                self.assertIsNone(self.store.load("dev", "hermes"), content)

    def test_forget_removes_the_session(self) -> None:
        self.store.save("dev", "hermes", "abc")
        self.store.forget("dev")
        self.store.forget("dev")
        self.assertIsNone(self.store.load("dev", "hermes"))


def completed(stdout: str = "answer", stderr: str = "", code: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=code, stdout=stdout, stderr=stderr)


class HermesRunnerTest(unittest.TestCase):
    runner = HermesRunner(model="m:free", provider="openrouter", hermes_home=Path("/tmp/hh"), timeout=60)
    base = ["hermes", "chat", "--oneshot", "-Q", "--query-file", "-", "--model", "m:free", "--provider", "openrouter"]

    def test_new_session_argv_stdin_env_and_session_id(self) -> None:
        stderr = "warming up\nsession_id: local-1\nsession_id: local-2  \n"
        with mock.patch("subprocess.run", return_value=completed(stderr=stderr)) as run:
            result = self.runner.run("hello $(rm -rf /)", None)
        args, kwargs = run.call_args
        self.assertEqual(args[0], self.base)
        self.assertEqual(kwargs["input"], "hello $(rm -rf /)")
        self.assertEqual(kwargs["timeout"], 60)
        self.assertTrue(kwargs["capture_output"] and kwargs["text"])
        self.assertFalse(kwargs.get("shell", False))
        self.assertEqual(kwargs["env"]["HERMES_HOME"], "/tmp/hh")
        self.assertEqual(result, RunResult(0, "local-2", "answer"))

    def test_resume_adds_the_flag_and_keeps_the_id_when_none_printed(self) -> None:
        with mock.patch("subprocess.run", return_value=completed(stderr="Resumed session\n")) as run:
            result = self.runner.run("p", "local-9")
        self.assertEqual(run.call_args.args[0], [*self.base, "--resume", "local-9"])
        self.assertEqual(result.session_id, "local-9")

    def test_no_hermes_home_leaves_the_env_alone(self) -> None:
        runner = HermesRunner(model="m", provider="p", hermes_home=None)
        with (
            mock.patch.dict("os.environ", {"HERMES_HOME": "/outer"}),
            mock.patch("subprocess.run", return_value=completed()) as run,
        ):
            runner.run("p", None)
        self.assertEqual(run.call_args.kwargs["env"]["HERMES_HOME"], "/outer")
        self.assertEqual(run.call_args.kwargs["timeout"], 600)

    def test_failure_exit_code_is_passed_through(self) -> None:
        with mock.patch("subprocess.run", return_value=completed("bad model", "session_id: local-3\n", 1)):
            self.assertEqual(self.runner.run("p", None), RunResult(1, "local-3", "bad model"))

    def test_timeout_maps_to_124(self) -> None:
        with mock.patch("subprocess.run", side_effect=subprocess.TimeoutExpired(["hermes"], 60)):
            result = self.runner.run("p", "local-1")
        self.assertEqual((result.exit_code, result.session_id), (124, "local-1"))
        self.assertIn("timed out", result.output)

    def test_missing_executable_maps_to_127(self) -> None:
        with mock.patch("subprocess.run", side_effect=FileNotFoundError("no hermes")):
            result = self.runner.run("p", None)
        self.assertEqual((result.exit_code, result.session_id), (127, None))
        self.assertIn("no hermes", result.output)


if __name__ == "__main__":
    unittest.main()
