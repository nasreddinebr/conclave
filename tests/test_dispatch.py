"""Unit tests for the dispatcher: fake runner, fake waits and sleeps, a temp session store."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from unittest import mock

# Test this checkout's code, not the copy the venv has installed.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from conclave.dispatch import (  # noqa: E402
    Dispatcher,
    HermesRunner,
    OpenClawRunner,
    RunResult,
    SessionStore,
    redact,
)

EVENT = {"type": "task", "sender": "boss", "created_at": "now", "content": "do it"}


@dataclass
class FakeRunner:
    results: list[RunResult | BaseException]
    calls: list[tuple[str, str | None]] = field(default_factory=list)

    def run(self, prompt: str, session_id: str | None) -> RunResult:
        self.calls.append((prompt, session_id))
        result = self.results.pop(0)
        if isinstance(result, BaseException):
            raise result
        return result


def ok(session_id: str = "s1") -> RunResult:
    return RunResult(exit_code=0, session_id=session_id, output="done")


def failed(session_id: str | None = None, output: str = "provider error") -> RunResult:
    return RunResult(exit_code=1, session_id=session_id, output=output)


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
        fields = [str(vars(record)) for record in logs.records]
        self.assertFalse(any("BOOT" in f or "EVENTS" in f for f in fields), fields)

    def test_runner_exception_counts_as_a_failed_attempt(self) -> None:
        runner = FakeRunner([UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad"), ok("s1")])
        self.waits = [[EVENT]]
        with self.assertLogs("conclave.dispatch", "WARNING"):
            self.assertTrue(self.dispatcher(runner).step())
        self.assertEqual(len(runner.calls), 2)
        self.assertEqual(self.delays, [5])
        self.assertEqual(self.store.load("dev", "hermes"), "s1")

    def test_interrupted_run_logs_the_lost_events_and_reraises(self) -> None:
        self.store.save("dev", "hermes", "s1")
        runner = FakeRunner([KeyboardInterrupt()])
        self.waits = [[EVENT, EVENT]]
        with self.assertLogs("conclave.dispatch", "ERROR") as logs, self.assertRaises(KeyboardInterrupt):
            self.dispatcher(runner).step()
        self.assertTrue(any("dev" in line and "2 event(s) lost" in line for line in logs.output), logs.output)
        self.assertEqual(self.store.load("dev", "hermes"), "s1")

    def test_interrupt_while_building_the_prompt_logs_the_lost_events(self) -> None:
        dispatcher = self.dispatcher(FakeRunner([]))
        dispatcher.render = mock.Mock(side_effect=KeyboardInterrupt)
        self.waits = [[EVENT]]
        with self.assertLogs("conclave.dispatch", "ERROR") as logs, self.assertRaises(KeyboardInterrupt):
            dispatcher.step()
        self.assertTrue(any("1 event(s) lost" in line for line in logs.output), logs.output)

    def test_runner_exception_is_logged_without_an_unredacted_trace(self) -> None:
        runner = FakeRunner([RuntimeError("auth failed for sk-or-v1-abcdef123456"), ok()])
        self.waits = [[EVENT]]
        with self.assertLogs("conclave.dispatch", "WARNING") as logs:
            self.dispatcher(runner).step()
        fields = str([vars(record) for record in logs.records])
        self.assertNotIn("abcdef123456", fields)
        self.assertIn("RuntimeError", fields)
        self.assertTrue(all(record.exc_info is None for record in logs.records))

    def test_secret_cut_by_the_tail_boundary_is_still_redacted(self) -> None:
        runner = FakeRunner([failed(output="sk-" + "a" * 20 + " " + "b" * 289), ok()])
        self.waits = [[EVENT]]
        with self.assertLogs("conclave.dispatch", "WARNING") as logs:
            self.dispatcher(runner).step()
        fields = str([vars(record) for record in logs.records])
        self.assertNotIn("aaaa", fields)
        self.assertIn("[redacted] " + "b" * 289, fields)

    def test_failure_log_redacts_secrets_in_the_output_tail(self) -> None:
        runner = FakeRunner([failed(output="x" * 400 + " key sk-or-v1-abcdef123456 rejected"), ok()])
        self.waits = [[EVENT]]
        with self.assertLogs("conclave.dispatch", "WARNING") as logs:
            self.dispatcher(runner).step()
        fields = str([vars(record) for record in logs.records])
        self.assertNotIn("abcdef123456", fields)
        self.assertIn("[redacted] rejected", fields)
        self.assertNotIn("x" * 301, fields)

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


class RedactTest(unittest.TestCase):
    def test_redacts_api_keys_and_bearer_tokens(self) -> None:
        text = "HTTP 401: key sk-or-v1-0123abcd_EF rejected; Authorization: Bearer abc.def-123 sent"
        self.assertEqual(redact(text), "HTTP 401: key [redacted] rejected; Authorization: [redacted] sent")

    def test_leaves_short_or_unrelated_text_alone(self) -> None:
        self.assertEqual(redact("task-runner sk-abc risk-free"), "task-runner sk-abc risk-free")


def fake_popen(stdout: str = "answer", stderr: str = "", code: int = 0) -> Any:
    proc = mock.MagicMock(pid=4242, returncode=code)
    proc.communicate.return_value = (stdout, stderr)
    return mock.patch("subprocess.Popen", return_value=proc)


class HermesRunnerTest(unittest.TestCase):
    runner = HermesRunner(model="m:free", provider="openrouter", hermes_home=Path("/tmp/hh"), timeout=60)
    base = ["hermes", "chat", "--oneshot", "-Q", "--query-file", "-", "--model", "m:free", "--provider", "openrouter"]

    def test_new_session_argv_stdin_env_and_session_id(self) -> None:
        stderr = "warming up\nsession_id: local-1\nsession_id: local-2  \n"
        with fake_popen(stderr=stderr) as popen:
            result = self.runner.run("hello $(rm -rf /)", None)
        args, kwargs = popen.call_args
        self.assertEqual(args[0], self.base)
        self.assertEqual(popen.return_value.communicate.call_args, mock.call("hello $(rm -rf /)", timeout=60))
        self.assertTrue(kwargs["text"] and kwargs["start_new_session"])
        self.assertEqual((kwargs["encoding"], kwargs["errors"]), ("utf-8", "replace"))
        self.assertEqual([kwargs[k] for k in ("stdin", "stdout", "stderr")], [subprocess.PIPE] * 3)
        self.assertFalse(kwargs.get("shell", False))
        self.assertEqual(kwargs["env"]["HERMES_HOME"], "/tmp/hh")
        self.assertEqual(result, RunResult(0, "local-2", "answer"))

    def test_resume_adds_the_flag_and_keeps_the_id_when_none_printed(self) -> None:
        with fake_popen(stderr="Resumed session\n") as popen:
            result = self.runner.run("p", "local-9")
        self.assertEqual(popen.call_args.args[0], [*self.base, "--resume", "local-9"])
        self.assertEqual(result.session_id, "local-9")

    def test_no_hermes_home_leaves_the_env_alone(self) -> None:
        runner = HermesRunner(model="m", provider="p", hermes_home=None)
        with mock.patch.dict("os.environ", {"HERMES_HOME": "/outer"}), fake_popen() as popen:
            runner.run("p", None)
        self.assertEqual(popen.call_args.kwargs["env"]["HERMES_HOME"], "/outer")
        self.assertEqual(popen.return_value.communicate.call_args.kwargs["timeout"], 600)

    def test_failure_exit_code_is_passed_through(self) -> None:
        with fake_popen("bad model", "session_id: local-3\n", 1):
            self.assertEqual(self.runner.run("p", None), RunResult(1, "local-3", "bad model"))

    def test_missing_executable_maps_to_127(self) -> None:
        with mock.patch("subprocess.Popen", side_effect=FileNotFoundError("no hermes")):
            result = self.runner.run("p", None)
        self.assertEqual((result.exit_code, result.session_id), (127, None))
        self.assertIn("no hermes", result.output)

    def test_interrupt_kills_the_process_group_and_reraises(self) -> None:
        with fake_popen() as popen, mock.patch("os.killpg") as killpg:
            popen.return_value.communicate.side_effect = KeyboardInterrupt
            with self.assertRaises(KeyboardInterrupt):
                self.runner.run("p", None)
        killpg.assert_called_once_with(4242, signal.SIGKILL)


def openclaw_json(text: str = "PONG", session_id: str | None = "conclave-abc") -> str:
    meta = {"agentMeta": {"sessionId": session_id}} if session_id else {}
    return json.dumps({"payloads": [{"text": text, "mediaUrl": None}], "meta": meta})


class OpenClawRunnerTest(unittest.TestCase):
    runner = OpenClawRunner(
        model="openrouter/m:free", openclaw_home=Path("/tmp/oc"), timeout=60, new_session_id=lambda: "conclave-new"
    )
    base = ["openclaw", "agent", "--local", "--session-id"]
    tail = ["--message-file", "-", "--json", "--model", "openrouter/m:free", "--timeout", "60"]

    def test_new_session_argv_stdin_and_process_options(self) -> None:
        with fake_popen(openclaw_json(session_id="conclave-new")) as popen:
            result = self.runner.run("hello $(rm -rf /)", None)
        args, kwargs = popen.call_args
        self.assertEqual(args[0], [*self.base, "conclave-new", *self.tail])
        self.assertEqual(popen.return_value.communicate.call_args, mock.call("hello $(rm -rf /)", timeout=90))
        self.assertTrue(kwargs["text"] and kwargs["start_new_session"])
        self.assertEqual((kwargs["encoding"], kwargs["errors"]), ("utf-8", "replace"))
        self.assertEqual([kwargs[k] for k in ("stdin", "stdout", "stderr")], [subprocess.PIPE] * 3)
        self.assertFalse(kwargs.get("shell", False))
        self.assertEqual(result, RunResult(0, "conclave-new", "PONG"))

    def test_resume_passes_the_given_session_id(self) -> None:
        with fake_popen(openclaw_json(session_id="conclave-old")) as popen:
            result = self.runner.run("p", "conclave-old")
        self.assertEqual(popen.call_args.args[0], [*self.base, "conclave-old", *self.tail])
        self.assertEqual(result.session_id, "conclave-old")

    def test_default_session_id_is_fresh_and_prefixed(self) -> None:
        runner = OpenClawRunner(model="m", openclaw_home=None)
        ids = set()
        for _ in range(2):
            with fake_popen("not json") as popen:
                runner.run("p", None)
            ids.add(popen.call_args.args[0][4])
        self.assertEqual(len(ids), 2)
        self.assertTrue(all(sid.startswith("conclave-") for sid in ids), ids)

    def test_home_sets_the_three_openclaw_variables(self) -> None:
        with mock.patch.dict("os.environ", {"OPENROUTER_API_KEY": "k"}), fake_popen(openclaw_json()) as popen:
            self.runner.run("p", None)
        env = popen.call_args.kwargs["env"]
        self.assertEqual(env["OPENCLAW_HOME"], "/tmp/oc")
        self.assertEqual(env["OPENCLAW_STATE_DIR"], "/tmp/oc/state")
        self.assertEqual(env["OPENCLAW_CONFIG_PATH"], "/tmp/oc/state/openclaw.json")
        self.assertEqual(env["OPENROUTER_API_KEY"], "k")

    def test_no_home_leaves_the_env_alone(self) -> None:
        runner = OpenClawRunner(model="m", openclaw_home=None)
        with mock.patch.dict("os.environ", {"OPENCLAW_HOME": "/outer"}), fake_popen(openclaw_json()) as popen:
            runner.run("p", None)
        env = popen.call_args.kwargs["env"]
        self.assertEqual(env["OPENCLAW_HOME"], "/outer")
        self.assertNotIn("OPENCLAW_STATE_DIR", env)
        self.assertEqual(popen.call_args.args[0][-2:], ["--timeout", "600"])
        self.assertEqual(popen.return_value.communicate.call_args.kwargs["timeout"], 630)

    def test_payload_texts_are_joined(self) -> None:
        stdout = json.dumps({"payloads": [{"text": "one"}, {"mediaUrl": "x"}, {"text": "two"}], "meta": {}})
        with fake_popen(stdout):
            self.assertEqual(self.runner.run("p", None).output, "one\ntwo")

    def test_missing_agent_meta_keeps_the_session_id_we_chose(self) -> None:
        with fake_popen(openclaw_json(session_id=None)):
            self.assertEqual(self.runner.run("p", "conclave-old"), RunResult(0, "conclave-old", "PONG"))

    def test_ok_false_is_a_failure_even_with_exit_0(self) -> None:
        stdout = json.dumps({"ok": False, "error": {"type": "cli_error", "message": "Command reached its deadline"}})
        with fake_popen(stdout, code=0):
            self.assertEqual(self.runner.run("p", None), RunResult(1, "conclave-new", "Command reached its deadline"))

    def test_ok_false_keeps_a_nonzero_exit_code(self) -> None:
        stdout = json.dumps({"ok": False, "error": {"type": "cli_error", "message": "model not found"}})
        with fake_popen(stdout, code=3):
            self.assertEqual(self.runner.run("p", None).exit_code, 3)

    def test_ok_false_without_a_message_returns_the_raw_output(self) -> None:
        stdout = json.dumps({"ok": False, "error": {"type": "cli_error"}})
        with fake_popen(stdout, code=1):
            self.assertEqual(self.runner.run("p", None), RunResult(1, "conclave-new", stdout))

    def test_unparsable_output_keeps_the_exit_code_and_raw_text(self) -> None:
        for stdout, code in (("Gateway exploded", 1), ("plain answer", 0), ("[1, 2]", 0)):
            with fake_popen(stdout, code=code):
                self.assertEqual(self.runner.run("p", "conclave-old"), RunResult(code, "conclave-old", stdout))

    def test_missing_executable_maps_to_127(self) -> None:
        with mock.patch("subprocess.Popen", side_effect=FileNotFoundError("no openclaw")):
            result = self.runner.run("p", None)
        self.assertEqual((result.exit_code, result.session_id), (127, "conclave-new"))
        self.assertIn("no openclaw", result.output)

    def test_timeout_maps_to_124_and_kills_the_process_group(self) -> None:
        with fake_popen() as popen, mock.patch("os.killpg") as killpg:
            popen.return_value.communicate.side_effect = subprocess.TimeoutExpired("openclaw", 90)
            result = self.runner.run("p", "conclave-old")
        self.assertEqual((result.exit_code, result.session_id), (124, "conclave-old"))
        self.assertIn("timed out", result.output)
        killpg.assert_called_once_with(4242, signal.SIGKILL)

    def test_interrupt_kills_the_process_group_and_reraises(self) -> None:
        with fake_popen() as popen, mock.patch("os.killpg") as killpg:
            popen.return_value.communicate.side_effect = KeyboardInterrupt
            with self.assertRaises(KeyboardInterrupt):
                self.runner.run("p", None)
        killpg.assert_called_once_with(4242, signal.SIGKILL)


FAKE_CLIENT = """#!{python}
import subprocess, sys, time
{body}
"""


class HermesRunnerProcessTest(unittest.TestCase):
    """Runs a real fake client: decoding and process cleanup cannot be checked with a mock."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def runner(self, body: str, timeout: float = 10) -> HermesRunner:
        exe = self.dir / "hermes"
        exe.write_text(FAKE_CLIENT.format(python=sys.executable, body=textwrap.dedent(body)))
        exe.chmod(0o755)
        return HermesRunner(model="m", provider="p", hermes_home=None, executable=str(exe), timeout=timeout)

    def test_non_utf8_output_is_replaced_not_fatal(self) -> None:
        runner = self.runner("""
            sys.stdout.buffer.write(b"ok \\xff\\xfe done")
            sys.stderr.write("session_id: local-5\\n")
        """)
        result = runner.run("Écris le parseur ✓", None)
        self.assertEqual(result, RunResult(0, "local-5", "ok \ufffd\ufffd done"))

    def test_timeout_maps_to_124_and_kills_the_children(self) -> None:
        pid_file = self.dir / "child.pid"
        runner = self.runner(
            f"""
            child = subprocess.Popen(["sleep", "60"])
            open({str(pid_file)!r}, "w").write(str(child.pid))
            time.sleep(60)
            """,
            timeout=1,
        )
        started = time.monotonic()
        result = runner.run("p", "local-1")
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual((result.exit_code, result.session_id), (124, "local-1"))
        self.assertIn("timed out", result.output)
        self.assertTrue(gone(int(pid_file.read_text())), "the client's child survived the timeout")


def gone(pid: int, wait: float = 3) -> bool:
    """True once `pid` no longer runs (exited, or a zombie waiting for init to reap it)."""
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
            state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
        except (ProcessLookupError, FileNotFoundError):
            return True
        if state == "Z":
            return True
        time.sleep(0.05)
    return False


if __name__ == "__main__":
    unittest.main()
