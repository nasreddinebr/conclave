"""Wake a headless client only when Conclave has events for its agent, so waiting costs no model tokens.

For clients with no end-of-turn hook (Hermes Agent): wait for the agent's events without running the model,
run the client once on the agent's own session with the events as the prompt, then wait again.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

log = logging.getLogger("conclave.dispatch")

EXIT_TIMEOUT = 124
EXIT_NOT_RUNNABLE = 127
SESSION_LINE = re.compile(r"^session_id:\s*(\S+)\s*$")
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
        try:
            done = subprocess.run(
                self.argv(session_id),
                input=prompt,
                capture_output=True,
                text=True,
                timeout=self.timeout,
                env=env,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            return RunResult(EXIT_TIMEOUT, session_id, str(exc))
        except OSError as exc:
            return RunResult(EXIT_NOT_RUNNABLE, session_id, str(exc))
        return RunResult(done.returncode, _session_id(done.stderr) or session_id, done.stdout)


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
        session_id = self.store.load(self.agent, self.client)
        rendered = self.render(events)
        prompt = rendered if session_id else f"{self.bootstrap}\n\n{rendered}"
        for attempt in range(self.max_attempts):
            if attempt:
                self.sleep(self.delay(attempt - 1))
            result = self._run(prompt, session_id, len(events), attempt + 1)
            if result.exit_code == 0:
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

    def delay(self, retry: int) -> float:
        return float(min(self.base_delay * 2**retry, self.max_delay))

    def run_forever(self, stop: threading.Event | None = None, once: bool = False) -> None:
        while stop is None or not stop.is_set():
            if self.step() and once:
                return

    def _run(self, prompt: str, session_id: str | None, events: int, attempt: int) -> RunResult:
        started = time.monotonic()
        result = self.runner.run(prompt, session_id)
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
            ctx["ctx"]["error"] = result.output[-ERROR_TAIL:]
            log.warning("client run failed", extra=ctx)
        return result

    def _remember(self, session_id: str | None, resumed: bool) -> None:
        if session_id:
            self.store.save(self.agent, self.client, session_id)
        elif not resumed:
            log.warning("client printed no session id, the next wake starts a new session", extra=_ctx(self.agent))
