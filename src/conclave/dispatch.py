"""Wake a headless client only when Conclave has events for its agent, so waiting costs no model tokens.

For clients with no end-of-turn hook (Hermes Agent, OpenClaw): wait for the agent's events without running the model,
run the client once on the agent's own session with the events as the prompt, then wait again.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import signal
import subprocess
import tempfile
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

log = logging.getLogger("conclave.dispatch")

EXIT_RUNNER_ERROR = 70
EXIT_TIMEOUT = 124
EXIT_NOT_RUNNABLE = 127
SESSION_LINE = re.compile(r"^session_id:\s*(\S+)\s*$")
SECRET = re.compile(r"sk-[A-Za-z0-9_-]{8,}|Bearer\s+\S+")
ERROR_TAIL = 300

Events = list[dict[str, Any]]


@dataclass(frozen=True)
class RunResult:
    exit_code: int
    session_id: str | None
    output: str


class ClientRunner(Protocol):
    def run(self, prompt: str, session_id: str | None) -> RunResult:
        """Run one headless turn. `session_id=None` starts a new session."""
        ...


@dataclass
class HermesRunner:
    model: str
    provider: str
    hermes_home: Path | None
    executable: str = "hermes"
    timeout: float = 600

    def argv(self, session_id: str | None) -> list[str]:
        # The prompt goes on stdin (`--query-file -`): no argv length limit, nothing shell-interpreted.
        argv = [self.executable, "chat", "--oneshot", "-Q", "--query-file", "-"]
        argv += ["--model", self.model, "--provider", self.provider]
        return [*argv, "--resume", session_id] if session_id else argv

    def run(self, prompt: str, session_id: str | None) -> RunResult:
        env = dict(os.environ)
        if self.hermes_home is not None:
            env["HERMES_HOME"] = str(self.hermes_home)
        code, stdout, stderr = _run_client(self.argv(session_id), env, prompt, self.timeout)
        return RunResult(code, _session_id(stderr) or session_id, stdout)


def _new_openclaw_session_id() -> str:
    return f"conclave-{uuid.uuid4().hex}"


@dataclass
class OpenClawRunner:
    model: str
    openclaw_home: Path | None
    executable: str = "openclaw"
    timeout: float = 600
    new_session_id: Callable[[], str] = _new_openclaw_session_id

    def argv(self, session_id: str) -> list[str]:
        # OpenClaw takes the session id we choose, for a new session as for a resumed one.
        argv = [self.executable, "agent", "--local", "--session-id", session_id, "--message-file", "-", "--json"]
        return [*argv, "--model", self.model, "--timeout", str(int(self.timeout))]

    def env(self) -> dict[str, str]:
        env = dict(os.environ)
        if self.openclaw_home is not None:
            state = self.openclaw_home / "state"
            env["OPENCLAW_HOME"] = str(self.openclaw_home)
            env["OPENCLAW_STATE_DIR"] = str(state)
            env["OPENCLAW_CONFIG_PATH"] = str(state / "openclaw.json")
        return env

    def run(self, prompt: str, session_id: str | None) -> RunResult:
        sid = session_id or self.new_session_id()
        # A margin over OpenClaw's own deadline, so it fires first and reports the failure as JSON.
        code, stdout, _ = _run_client(self.argv(sid), self.env(), prompt, self.timeout + 30)
        return _openclaw_result(code, stdout, sid)


def _openclaw_result(code: int, stdout: str, sid: str) -> RunResult:
    """Read OpenClaw's `--json` document; unparsable output is kept as is, with the exit code."""
    try:
        data = json.loads(stdout)
    except ValueError:
        return RunResult(code, sid, stdout)
    if not isinstance(data, dict):
        return RunResult(code, sid, stdout)
    session_id = _get(data, "meta", "agentMeta", "sessionId")
    sid = session_id if isinstance(session_id, str) and session_id else sid
    if data.get("ok") is False:
        message = _get(data, "error", "message")
        return RunResult(code or 1, sid, message if isinstance(message, str) and message else stdout)
    return RunResult(code, sid, "\n".join(_payload_texts(data.get("payloads"))))


def _payload_texts(payloads: Any) -> list[str]:
    if not isinstance(payloads, list):
        return []
    return [p["text"] for p in payloads if isinstance(p, dict) and isinstance(p.get("text"), str)]


def _get(data: Any, *keys: str) -> Any:
    for key in keys:
        if not isinstance(data, dict):
            return None
        data = data.get(key)
    return data


def _run_client(argv: list[str], env: dict[str, str], prompt: str, timeout: float) -> tuple[int, str, str]:
    """Run one client process with the prompt on stdin: (exit code, stdout, stderr).

    A client that cannot start or times out gets EXIT_NOT_RUNNABLE or EXIT_TIMEOUT, with the reason as stdout.
    """
    try:
        # Own process group, so a timeout can also stop the client's children (MCP servers, tool shells).
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            start_new_session=True,
        )
    except OSError as exc:
        return EXIT_NOT_RUNNABLE, str(exc), ""
    try:
        stdout, stderr = proc.communicate(prompt, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        _kill_group(proc)
        return EXIT_TIMEOUT, str(exc), ""
    except BaseException:
        _kill_group(proc)  # Ctrl+C no longer reaches a client in its own session
        raise
    return proc.returncode, stdout, stderr


def _kill_group(proc: subprocess.Popen[str]) -> None:
    with contextlib.suppress(ProcessLookupError):
        os.killpg(proc.pid, signal.SIGKILL)
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        if stream is not None:
            stream.close()
    proc.wait()


def redact(text: str) -> str:
    """Hide API keys and bearer tokens a client may echo in an error, before it reaches the log."""
    return SECRET.sub("[redacted]", text)


def _session_id(stderr: str) -> str | None:
    found = [m.group(1) for m in map(SESSION_LINE.match, stderr.splitlines()) if m]
    return found[-1] if found else None


@dataclass(frozen=True)
class SessionStore:
    """One JSON file per agent under `<conclave_home>/dispatch/`, holding the client's session id."""

    home: Path

    def path(self, agent: str) -> Path:
        return self.home / "dispatch" / f"{agent}.json"

    def load(self, agent: str, client: str) -> str | None:
        path = self.path(agent)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            log.warning("session file unreadable, starting a new session", extra={"ctx": _ctx(agent, error=str(exc))})
            return None
        if not isinstance(data, dict) or data.get("client") != client:
            return None
        session_id = data.get("session_id")
        return session_id if isinstance(session_id, str) and session_id else None

    def save(self, agent: str, client: str, session_id: str) -> None:
        path = self.path(agent)
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{agent}.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({"client": client, "session_id": session_id}, f)
            os.replace(tmp, path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def forget(self, agent: str) -> None:
        self.path(agent).unlink(missing_ok=True)


def _ctx(agent: str, **fields: Any) -> dict[str, Any]:
    return {"ctx": {"agent": agent, **fields}}


@dataclass
class Dispatcher:
    """The wait-run-wait loop. Every side effect is injected, so it runs in tests without processes or clocks."""

    agent: str
    client: str
    runner: ClientRunner
    store: SessionStore
    wait_events: Callable[[], Events | None]
    render: Callable[[Events], str]
    bootstrap: str
    sleep: Callable[[float], None] = time.sleep
    max_attempts: int = 5
    base_delay: float = 5
    max_delay: float = 300

    def step(self) -> bool:
        """One cycle. False on idle (no model call), True once events were handled or given up on."""
        events = self.wait_events()
        if not events:
            log.debug("idle", extra=_ctx(self.agent))
            return False
        try:
            session_id = self.store.load(self.agent, self.client)
            rendered = self.render(events)
            prompt = rendered if session_id else f"{self.bootstrap}\n\n{rendered}"
            result = self._attempts(prompt, session_id, len(events))
        except BaseException:
            # The events were taken from the inbox already: say so before Ctrl+C or a crash ends the process.
            log.error(
                f"{self.agent}: {len(events)} event(s) lost, the run was interrupted",
                extra=_ctx(self.agent, events=len(events)),
            )
            raise
        if result is not None:
            self._remember(result.session_id, resumed=session_id is not None)
            return True
        log.error(
            f"{self.agent}: {len(events)} event(s) lost after {self.max_attempts} failed attempts",
            extra=_ctx(self.agent, events=len(events), attempts=self.max_attempts),
        )
        if session_id:
            self.store.forget(self.agent)
            log.error(
                f"{self.agent}: dropped session {session_id}, the next wake starts a new one",
                extra=_ctx(self.agent, session_id=session_id),
            )
        return True

    def _attempts(self, prompt: str, session_id: str | None, events: int) -> RunResult | None:
        """Run the same prompt until it succeeds, with backoff. None when every attempt failed."""
        for attempt in range(self.max_attempts):
            if attempt:
                self.sleep(self.delay(attempt - 1))
            result = self._run(prompt, session_id, events, attempt + 1)
            if result.exit_code == 0:
                return result
        return None

    def delay(self, retry: int) -> float:
        return float(min(self.base_delay * 2**retry, self.max_delay))

    def run_forever(self, stop: threading.Event | None = None, once: bool = False) -> None:
        while stop is None or not stop.is_set():
            if self.step() and once:
                return

    def _run(self, prompt: str, session_id: str | None, events: int, attempt: int) -> RunResult:
        started = time.monotonic()
        try:
            result = self.runner.run(prompt, session_id)
        except Exception as exc:
            # No traceback: it is not redacted. The redacted message is logged as the failed run's error.
            log.warning("client runner raised", extra=_ctx(self.agent, attempt=attempt, error_type=type(exc).__name__))
            result = RunResult(EXIT_RUNNER_ERROR, session_id, f"{type(exc).__name__}: {exc}")
        ctx = _ctx(
            self.agent,
            client=self.client,
            events=events,
            attempt=attempt,
            resumed=session_id is not None,
            exit_code=result.exit_code,
            seconds=round(time.monotonic() - started, 1),
        )
        if result.exit_code == 0:
            log.info("client run ok", extra=ctx)
        else:
            ctx["ctx"]["error"] = redact(result.output)[-ERROR_TAIL:]
            log.warning("client run failed", extra=ctx)
        return result

    def _remember(self, session_id: str | None, resumed: bool) -> None:
        if session_id:
            self.store.save(self.agent, self.client, session_id)
        elif not resumed:
            log.warning("client printed no session id, the next wake starts a new session", extra=_ctx(self.agent))
