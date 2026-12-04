"""Conclave: a multi-agent collaboration hub served over MCP."""

from __future__ import annotations

import argparse
import asyncio
import functools
import json
import logging
import math
import os
import re
import shlex
import signal
import sqlite3
import sys
import threading
import time
import traceback
import uuid
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Literal, ParamSpec, TypeVar

from mcp.server.fastmcp import Context, FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator

if __package__:
    from . import dispatch
else:  # run as a file (python server.py): this folder is on sys.path, so load the sibling module
    import dispatch  # type: ignore[import-not-found, no-redef]

HOME = Path(os.environ.get("CONCLAVE_HOME", Path.cwd() / "conclave_data")).resolve()
WORKSPACE = HOME / "workspace"
DB_PATH = HOME / "conclave.db"
TEAM_PATH = Path(os.environ.get("CONCLAVE_TEAM", HOME / "team.json")).resolve()
BOUND_AGENT = os.environ.get("CONCLAVE_AGENT_ID") or None
INSTANT_WAIT = os.environ.get("CONCLAVE_WAIT_TOOL", "block").lower() == "instant"
IDLE_ANSWERS_BEFORE_BLOCKING = 3
WAIT_TOOL_MAX_SECONDS = 3600


def _progress_seconds(raw: str) -> float:
    """Parse CONCLAVE_PROGRESS_SECONDS. nan or inf would silently turn the keepalive off, so they are refused."""
    try:
        seconds = float(raw)
    except ValueError:
        seconds = math.nan
    if not math.isfinite(seconds) or seconds < 1:
        raise SystemExit(f"CONCLAVE_PROGRESS_SECONDS must be a number of seconds, at least 1. Got {raw!r}.")
    return seconds


# A blocked wait_for_work sends an MCP progress notification this often, so a client's tool-call timeout
# (60 s in OpenCode) restarts instead of cutting the call.
PROGRESS_SECONDS = _progress_seconds(os.environ.get("CONCLAVE_PROGRESS_SECONDS", "20"))
CLOSED_HINT = "The project is closed. Call wait_for_work to go to sleep."
MAX_TEXT = 200_000
NAME_PATTERN = r"^[a-z][a-z0-9_-]{0,31}$"

AgentId = Annotated[str, Field(pattern=NAME_PATTERN, description="Agent name from team.json")]
JobId = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
Text = Annotated[str, Field(min_length=1, max_length=MAX_TEXT)]
FileName = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,64}\.md$", description="Bare Markdown file name")]
MessageType = Literal["question", "review_request", "contradiction", "info"]
Role = Literal["chief", "worker", "reviewer"]
Action = Literal["start", "submit", "fail", "approve", "reject"]


class AgentSpec(BaseModel):
    role: Role
    description: str = ""


class Team(BaseModel):
    agents: dict[str, AgentSpec]
    max_rejections: int = Field(default=3, ge=1, le=20)
    idle_timeout_minutes: int = Field(default=30, ge=1, le=24 * 60)

    @field_validator("agents")
    @classmethod
    def _check_agents(cls, agents: dict[str, AgentSpec]) -> dict[str, AgentSpec]:
        bad = [name for name in agents if not re.fullmatch(NAME_PATTERN, name)]
        if bad:
            raise ValueError(f"agent names must be lowercase letters, digits, - or _ (max 32): {bad}")
        if not 2 <= len(agents) <= 8:
            raise ValueError(f"a team needs 2 to 8 agents, got {len(agents)}")
        return agents

    @model_validator(mode="after")
    def _one_chief(self) -> Team:
        chiefs = [name for name, spec in self.agents.items() if spec.role == "chief"]
        if len(chiefs) != 1:
            raise ValueError(f"exactly one agent must have role 'chief', got {chiefs}")
        return self

    @property
    def chief(self) -> str:
        return next(name for name, spec in self.agents.items() if spec.role == "chief")

    def default_reviewer(self, delegator: str, assignee: str) -> str:
        if len(self.agents) > 2:
            for name, spec in self.agents.items():
                if spec.role == "reviewer" and name != assignee:
                    return name
        return delegator


DEFAULT_TEAM = Team(
    agents={
        "architecte": AgentSpec(role="chief", description="Plans, delegates, gives final approval."),
        "dev": AgentSpec(role="worker", description="Implements tasks."),
        "leadtech": AgentSpec(role="reviewer", description="Reviews submitted work."),
    }
)


@dataclass(frozen=True)
class Rule:
    actor: Literal["assignee", "reviewer"]
    sources: frozenset[str]
    target: str
    needs_note: bool


RULES: dict[str, Rule] = {
    "start": Rule("assignee", frozenset({"pending"}), "in_progress", needs_note=False),
    "submit": Rule("assignee", frozenset({"pending", "in_progress"}), "in_review", needs_note=True),
    "fail": Rule("assignee", frozenset({"pending", "in_progress"}), "failed", needs_note=True),
    "approve": Rule("reviewer", frozenset({"in_review"}), "approved", needs_note=True),
    "reject": Rule("reviewer", frozenset({"in_review"}), "in_progress", needs_note=True),
}
NOTE_HINTS = {
    "submit": "the result: what you did, how to check it, test output",
    "fail": "why it failed",
    "approve": "what you checked: criteria, tests run and their output",
    "reject": "exactly what to fix",
}
OPEN_STATES = ("pending", "in_progress", "in_review")

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY, delegator TEXT NOT NULL, assignee TEXT NOT NULL, reviewer TEXT NOT NULL,
    description TEXT NOT NULL, context TEXT NOT NULL, status TEXT NOT NULL, result TEXT, feedback TEXT,
    rejections INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT, sender TEXT NOT NULL, recipient TEXT NOT NULL, type TEXT NOT NULL,
    content TEXT NOT NULL, wakes INTEGER NOT NULL, created_at TEXT NOT NULL, read INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL, author TEXT NOT NULL, action TEXT NOT NULL,
    note TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS presence (agent TEXT PRIMARY KEY, last_seen TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS notes_job ON notes (job_id, id);
CREATE INDEX IF NOT EXISTS messages_inbox ON messages (recipient, read);
CREATE INDEX IF NOT EXISTS jobs_assignee ON jobs (assignee, status);
"""


class ConclaveError(Exception):
    """A rejected request whose message is safe and useful to show the calling agent."""


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "msg": record.getMessage(),
            "origin": f"{record.module}:{record.funcName}:{record.lineno}",
            "pid": record.process,
            "agent": BOUND_AGENT,
        }
        entry.update(getattr(record, "ctx", {}))
        if record.exc_info:
            entry["trace"] = self.formatException(record.exc_info)
        return json.dumps(entry, ensure_ascii=False)


def _build_logger() -> logging.Logger:
    HOME.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("conclave")
    logger.setLevel(os.environ.get("CONCLAVE_LOG_LEVEL", "INFO").upper())
    for handler in (logging.StreamHandler(sys.stderr), logging.FileHandler(HOME / "conclave.log", encoding="utf-8")):
        handler.setFormatter(JsonFormatter())
        logger.addHandler(handler)
    logger.propagate = False
    return logger


def _load_team() -> Team:
    if not TEAM_PATH.exists():
        TEAM_PATH.parent.mkdir(parents=True, exist_ok=True)
        TEAM_PATH.write_text(DEFAULT_TEAM.model_dump_json(indent=2) + "\n", encoding="utf-8")
    try:
        team = Team.model_validate_json(TEAM_PATH.read_text(encoding="utf-8"))
    except ValidationError as exc:
        raise SystemExit(f"Invalid team file {TEAM_PATH}:\n{exc}") from exc
    if BOUND_AGENT is not None and BOUND_AGENT not in team.agents:
        raise SystemExit(f"CONCLAVE_AGENT_ID={BOUND_AGENT!r} is not in {TEAM_PATH} ({list(team.agents)})")
    return team


_team_cache: tuple[int, Team] = (-1, DEFAULT_TEAM)


def team() -> Team:
    """The current team.json, re-read when it changes, so agents added by `init --role` work without restarts.

    An edit that breaks the file keeps the last valid team running and logs why.
    """
    global _team_cache
    try:
        mtime = TEAM_PATH.stat().st_mtime_ns
        if mtime != _team_cache[0]:
            _team_cache = (mtime, Team.model_validate_json(TEAM_PATH.read_text(encoding="utf-8")))
    except (OSError, ValidationError) as exc:
        log.warning("team.json unreadable, keeping the last valid team", extra={"ctx": {"error": str(exc)}})
    return _team_cache[1]


log = _build_logger()
_team_cache = (TEAM_PATH.stat().st_mtime_ns if TEAM_PATH.exists() else -1, _load_team())
mcp = FastMCP(
    "conclave",
    instructions=(
        f"Conclave team: {', '.join(f'{n} ({s.role})' for n, s in team().agents.items())}. "
        + (
            f"You are {BOUND_AGENT}. "
            if BOUND_AGENT
            else "WARNING: CONCLAVE_AGENT_ID is not set, so this connection is not bound to an agent and will not "
            "be woken up automatically. Tell the user to restart the client as CONCLAVE_AGENT_ID=<name> <client>. "
        )
        + "Jobs go pending -> in_progress -> in_review -> approved. Use update_task to start, submit, fail, "
        "approve or reject. Whenever you have nothing (left) to do, call wait_for_work to go to sleep: you are woken "
        "up when new work arrives. Never invent job ids or send status-only messages."
    ),
)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


HEARTBEAT_SECONDS = 30
PRESENCE_WINDOW_SECONDS = 120


def _mark_seen(agent: str) -> None:
    """Record that `agent` is running: it made a call, or its listener is waiting for it."""
    with _db() as conn:
        conn.execute(
            "INSERT INTO presence VALUES (?, ?) ON CONFLICT(agent) DO UPDATE SET last_seen = excluded.last_seen",
            (agent, _now()),
        )


def _last_seen(conn: sqlite3.Connection) -> dict[str, float]:
    """Seconds since each agent was last seen. Agents never seen are missing."""
    now = datetime.now(UTC)
    return {
        r["agent"]: (now - datetime.fromisoformat(r["last_seen"])).total_seconds()
        for r in conn.execute("SELECT agent, last_seen FROM presence")
    }


def _absence(agent: str, seen: dict[str, float]) -> str | None:
    """Why `agent` will probably not be woken up, or None when it is running."""
    if agent not in seen:
        return f"{agent} has never connected."
    if seen[agent] > PRESENCE_WINDOW_SECONDS:
        return f"{agent} was last seen {int(seen[agent] // 60)} min ago."
    return None


@contextmanager
def _db() -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(DB_PATH, timeout=10, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def _init_storage() -> None:
    WORKSPACE.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=10)
    try:
        conn.executescript(SCHEMA)
    finally:
        conn.close()


def _caller(agent_id: str) -> str:
    _member(agent_id)
    if BOUND_AGENT is not None and agent_id != BOUND_AGENT:
        raise ConclaveError(f"This connection is bound to {BOUND_AGENT!r} and cannot act as {agent_id!r}.")
    return agent_id


def _member(agent_id: str) -> str:
    if agent_id not in team().agents:
        raise ConclaveError(f"Unknown agent {agent_id!r}. Team is {list(team().agents)}.")
    return agent_id


def _workspace_path(file_name: str) -> Path:
    path = (WORKSPACE / file_name).resolve()
    if path.parent != WORKSPACE:
        raise ConclaveError(f"{file_name!r} resolves outside the shared workspace.")
    return path


def _atomic_write(path: Path, content: str) -> None:
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    tmp.write_text(content, encoding="utf-8")
    tmp.replace(path)


def _post(conn: sqlite3.Connection, sender: str, recipient: str, kind: str, content: str, wakes: bool = True) -> int:
    cur = conn.execute(
        "INSERT INTO messages (sender, recipient, type, content, wakes, created_at) VALUES (?, ?, ?, ?, ?, ?)",
        (sender, recipient, kind, content, int(wakes), _now()),
    )
    return int(cur.lastrowid or 0)


def _render_board(conn: sqlite3.Connection) -> None:
    rows = conn.execute("SELECT * FROM jobs ORDER BY created_at").fetchall()
    closed = conn.execute("SELECT value FROM meta WHERE key = 'closed'").fetchone()
    lines = [
        "# Conclave board",
        "",
        "Generated by the server on every job change. Read only.",
        "",
        f"Project: **{'closed: ' + closed['value'] if closed else 'open'}**",
        "",
        "## Team",
        "",
        *(f"- [[workspace_{n}]] `{n}` ({s.role}) {s.description}".rstrip() for n, s in team().agents.items()),
        "",
        "## Jobs",
        "",
        "| Job | From | To | Reviewer | Status | Rejections | Updated | Task |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for r in rows:
        task = r["description"].splitlines()[0][:80].replace("|", "\\|")
        lines.append(
            f"| `{r['id'][:8]}` | {r['delegator']} | {r['assignee']} | {r['reviewer']} | {r['status']} "
            f"| {r['rejections']} | {r['updated_at']} | {task} |"
        )
    _atomic_write(WORKSPACE / "board.md", "\n".join(lines) + "\n")


P = ParamSpec("P")
R = TypeVar("R")


def _ctx(name: str, kwargs: dict[str, Any]) -> dict[str, Any]:
    return {
        "tool": name,
        "args": {k: (v if len(str(v)) <= 200 else f"<{len(str(v))} chars>") for k, v in kwargs.items()},
    }


def _fail(name: str, ctx: dict[str, Any], exc: Exception) -> ToolError:
    if isinstance(exc, ConclaveError):
        log.warning("rejected: %s", exc, extra={"ctx": ctx})
        return ToolError(f"{name} rejected: {exc}")
    incident = uuid.uuid4().hex[:12]
    log.exception("unexpected failure", extra={"ctx": {**ctx, "incident": incident}})
    origin = traceback.extract_tb(exc.__traceback__)[-1]
    return ToolError(
        f"{name} failed ({type(exc).__name__}: {exc}) at {Path(origin.filename).name}:{origin.lineno}. "
        f"Incident {incident}, full trace in {HOME / 'conclave.log'}."
    )


def logged(fn: Callable[P, R]) -> Callable[P, R]:
    """Wrap a tool so every call is logged and no failure is silent."""

    @functools.wraps(fn)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        ctx = _ctx(fn.__name__, kwargs)
        try:
            if BOUND_AGENT is not None:
                _mark_seen(BOUND_AGENT)
            result = fn(*args, **kwargs)
        except Exception as exc:
            raise _fail(fn.__name__, ctx, exc) from exc
        log.info("ok", extra={"ctx": ctx})
        if fn.__name__ in WORK_TOOLS:
            _idle_streak.pop(BOUND_AGENT or "", None)
        return result

    return wrapper


def tool(fn: Callable[P, R]) -> Callable[P, R]:
    """Register a logged MCP tool."""
    return mcp.tool()(logged(fn))


@tool
def delegate_task(
    from_agent_id: AgentId,
    target_agent_id: AgentId,
    task_description: Text,
    context: str = "",
    reviewer_agent_id: AgentId | None = None,
) -> dict[str, str]:
    """Queue a task for another agent and return its job_id immediately. The target is woken up.

    The reviewer defaults to the delegator in a two-agent team, otherwise to the team's reviewer.
    A "warning" in the answer means the assignee or reviewer is not running, so nobody will pick the job up yet.
    """
    sender, target = _caller(from_agent_id), _member(target_agent_id)
    if sender == target:
        raise ConclaveError("An agent cannot delegate a task to itself.")
    reviewer = _member(reviewer_agent_id) if reviewer_agent_id else team().default_reviewer(sender, target)
    if reviewer == target:
        raise ConclaveError("The reviewer cannot be the agent doing the task.")
    if len(context) > MAX_TEXT:
        raise ConclaveError(f"context exceeds {MAX_TEXT} characters.")
    job_id, now = uuid.uuid4().hex, _now()
    with _db() as conn:
        conn.execute("DELETE FROM meta WHERE key = 'closed'")
        conn.execute(
            "INSERT INTO jobs VALUES (?, ?, ?, ?, ?, ?, 'pending', NULL, NULL, 0, ?, ?)",
            (job_id, sender, target, reviewer, task_description, context, now, now),
        )
        _post(
            conn,
            sender,
            target,
            "task",
            f"New job {job_id} from {sender}. Reviewer: {reviewer}.\n\n{task_description}"
            + (f"\n\nContext:\n{context}" if context else ""),
        )
        _render_board(conn)
        seen = _last_seen(conn)
    absent = [why for who in dict.fromkeys((target, reviewer)) if who != sender and (why := _absence(who, seen))]
    result = {"job_id": job_id, "status": "pending", "reviewer": reviewer}
    if absent:
        result["warning"] = (
            " ".join(absent) + " Its session is probably closed, so the job waits until it starts. "
            "Ask the human to start it, or delegate to an agent listed as online by read_inbox."
        )
    return result


@tool
def check_task_status(job_id: JobId) -> dict[str, Any]:
    """Return a job: status, assignee, reviewer, latest result and feedback, rejection count, and its history.

    history lists every submit, fail, approve and reject note in order, so earlier review rounds are kept.
    """
    with _db() as conn:
        row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        history = conn.execute(
            "SELECT author, action, note, created_at FROM notes WHERE job_id = ? ORDER BY id", (job_id,)
        ).fetchall()
    if row is None:
        raise ConclaveError(f"No job {job_id}.")
    return {**dict(row), "history": [dict(h) for h in history]}


@tool
def update_task(agent_id: AgentId, job_id: JobId, action: Action, note: str = "") -> dict[str, Any]:
    """Move a job through its lifecycle.

    Assignee: start (pending -> in_progress), submit (pending or in_progress -> in_review, note = result),
    fail (note = why).
    Reviewer: approve (in_review -> approved, note = what you checked), reject (-> in_progress, note = what to fix).
    Too many rejections escalate the job to the chief.
    """
    me, rule = _caller(agent_id), RULES[action]
    if len(note) > MAX_TEXT:
        raise ConclaveError(f"note exceeds {MAX_TEXT} characters.")
    with _db() as conn:
        job = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if job is None:
            raise ConclaveError(f"No job {job_id}.")
        if job[rule.actor] != me:
            raise ConclaveError(f"Only the {rule.actor} ({job[rule.actor]}) can {action} job {job_id}.")
        if job["status"] not in rule.sources:
            raise ConclaveError(f"Cannot {action} a job that is {job['status']}.")
        if rule.needs_note and not note.strip():
            raise ConclaveError(f"{action} needs a note ({NOTE_HINTS[action]}).")
        status, rejections = rule.target, job["rejections"]
        if action == "reject":
            rejections += 1
            if rejections >= team().max_rejections:
                status = "escalated"
        fields = {"status": status, "rejections": rejections, "updated_at": _now()}
        if action in ("submit", "fail"):
            fields["result"] = note
        if action in ("approve", "reject"):
            fields["feedback"] = note or None
        conn.execute(
            f"UPDATE jobs SET {', '.join(f'{k} = ?' for k in fields)} WHERE id = ?",
            (*fields.values(), job_id),
        )
        if rule.needs_note:
            conn.execute(
                "INSERT INTO notes (job_id, author, action, note, created_at) VALUES (?, ?, ?, ?, ?)",
                (job_id, me, action, note, fields["updated_at"]),
            )
        _notify(conn, me, dict(job), action, status, note)
        _render_board(conn)
    return {"job_id": job_id, "status": status, "rejections": rejections}


def _notify(conn: sqlite3.Connection, me: str, job: dict[str, Any], action: str, status: str, note: str) -> None:
    jid, assignee, reviewer, delegator = job["id"], job["assignee"], job["reviewer"], job["delegator"]
    if action == "start":
        _post(conn, me, delegator, "info", f"{me} started job {jid}.", wakes=False)
    elif action == "submit":
        _post(
            conn,
            me,
            reviewer,
            "review_request",
            f"Job {jid} from {assignee} is ready for your review.\n\nTask:\n{job['description']}\n\n"
            + (f"Context:\n{job['context']}\n\n" if job["context"] else "")
            + f"Result:\n{note}\n\n"
            "Check it, then call update_task with action approve, or reject with a note saying what to fix.",
        )
    elif action == "fail":
        _post(conn, me, delegator, "failed", f"Job {jid} failed: {note}")
    elif action == "approve":
        for who in dict.fromkeys((assignee, delegator, team().chief)):
            if who != me:
                _post(
                    conn,
                    me,
                    who,
                    "approved",
                    f"Job {jid} approved by {me}." + (f" {note}" if note else ""),
                    wakes=who != assignee,
                )
    elif status == "escalated":
        for who in dict.fromkeys((team().chief, assignee, delegator)):
            if who != me:
                _post(
                    conn,
                    me,
                    who,
                    "escalation",
                    f"Job {jid} was rejected {job['rejections'] + 1} times and is escalated to {team().chief}. "
                    f"Last feedback from {me}: {note}",
                    wakes=who == team().chief,
                )
    else:
        _post(
            conn,
            me,
            assignee,
            "review_result",
            f"Job {jid} was rejected by {me} (rejection {job['rejections'] + 1}/{team().max_rejections}). "
            f"Fix this, then submit again:\n\n{note}",
        )


@tool
def send_message(
    from_agent_id: AgentId, target_agent_id: AgentId, message_type: MessageType, content: Text
) -> dict[str, int]:
    """Send a question, review_request or contradiction (wakes the recipient) or an info note (does not wake)."""
    sender, target = _caller(from_agent_id), _member(target_agent_id)
    with _db() as conn:
        return {"message_id": _post(conn, sender, target, message_type, content, wakes=message_type != "info")}


def _take_unread(conn: sqlite3.Connection, me: str) -> list[dict[str, Any]]:
    rows = [
        dict(r)
        for r in conn.execute(
            "SELECT id, sender, type, content, created_at FROM messages WHERE recipient = ? AND read = 0 ORDER BY id",
            (me,),
        )
    ]
    conn.execute("UPDATE messages SET read = 1 WHERE recipient = ? AND read = 0", (me,))
    return rows


def _open_work(conn: sqlite3.Connection, me: str) -> dict[str, list[dict[str, Any]]]:
    def q(sql: str) -> list[dict[str, Any]]:
        return [dict(r) for r in conn.execute(sql, (me,))]

    return {
        "jobs_to_do": q(
            "SELECT id, delegator, reviewer, status, rejections, feedback, description, context FROM jobs "
            "WHERE assignee = ? AND status IN ('pending', 'in_progress') ORDER BY created_at"
        ),
        "jobs_to_review": q(
            "SELECT id, assignee, result, description, context FROM jobs "
            "WHERE reviewer = ? AND status = 'in_review' ORDER BY created_at"
        ),
        "jobs_delegated_open": q(
            "SELECT id, assignee, reviewer, status FROM jobs "
            "WHERE delegator = ? AND status IN ('pending', 'in_progress', 'in_review')"
        ),
    }


@tool
def read_inbox(my_agent_id: AgentId) -> dict[str, Any]:
    """Return your unread messages (then mark them read), your open work, and the team roster."""
    me = _caller(my_agent_id)
    with _db() as conn:
        messages = _take_unread(conn, me)
        work = _open_work(conn, me)
        seen = _last_seen(conn)
    return {
        "agent_id": me,
        "role": team().agents[me].role,
        "team": {n: s.role for n, s in team().agents.items()},
        "online": [n for n in team().agents if _absence(n, seen) is None],
        "messages": messages,
        **work,
    }


WaitStatus = Literal["events", "idle"]


def _poll(me: str) -> tuple[WaitStatus, list[dict[str, Any]]] | None:
    with _db() as conn:
        if conn.execute(
            "SELECT 1 FROM messages WHERE recipient = ? AND read = 0 AND wakes = 1 AND type != 'info' LIMIT 1", (me,)
        ).fetchone():
            return "events", _take_unread(conn, me)
    return None


def _busy(me: str) -> bool:
    """True when the agent is waiting on someone: open jobs it delegated, or wake-up messages already queued."""
    with _db() as conn:
        work = _open_work(conn, me)
        unread = conn.execute(
            "SELECT 1 FROM messages WHERE recipient = ? AND read = 0 AND wakes = 1 AND type != 'info'", (me,)
        ).fetchone()
    return bool(unread or any(work.values()))


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


@dataclass(frozen=True)
class WaitClock:
    """Time source of `_wait`, swapped for a fake one in tests."""

    now: Callable[[], float] = time.monotonic
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep


CLOCK = WaitClock()
Tick = Callable[[float], Awaitable[None]]


async def _wait(me: str, timeout: float, parent: int | None = None, on_tick: Tick | None = None) -> dict[str, Any]:
    """Poll until events or timeout. With `parent`, stop without consuming anything once that process is gone.

    `on_tick` gets the seconds waited so far, every PROGRESS_SECONDS while the wait goes on.
    """
    started = CLOCK.now()
    deadline, heartbeat, ticked = started + timeout, 0.0, started
    while True:
        if parent is not None and not _alive(parent):
            log.warning("parent process exited, listener stops", extra={"ctx": {"agent": me, "parent": parent}})
            return {"status": "idle", "events": []}
        if CLOCK.now() - heartbeat >= HEARTBEAT_SECONDS:
            heartbeat = CLOCK.now()
            await asyncio.to_thread(_mark_seen, me)
        found = await asyncio.to_thread(_poll, me)
        if found is not None:
            return {"status": found[0], "events": found[1]}
        if CLOCK.now() >= deadline:
            return {"status": "idle", "events": []}
        if on_tick is not None and CLOCK.now() - ticked >= PROGRESS_SECONDS:
            ticked = CLOCK.now()
            await on_tick(ticked - started)
        await CLOCK.sleep(1)


_idle_streak: dict[str, int] = {}
# Calls that change state end a "nothing to do" streak: after real work, the next idle answer is instant again.
# Events usually reach an agent through its adapter, not through wait_for_work, so they cannot reset it.
WORK_TOOLS = frozenset({"delegate_task", "update_task", "send_message", "write_shared_workspace", "close_project"})


def _wait_seconds(streak: int, timeout_seconds: int) -> float:
    """Instant mode answers at once, then brakes a looping model: each further idle call blocks twice as long."""
    if not INSTANT_WAIT:
        return timeout_seconds
    if streak < IDLE_ANSWERS_BEFORE_BLOCKING:
        return 0
    doubled: int = timeout_seconds * 2 ** (streak - IDLE_ANSWERS_BEFORE_BLOCKING)
    return float(min(doubled, team().idle_timeout_minutes * 60))


async def wait_for_work(
    agent_id: AgentId,
    timeout_seconds: Annotated[int, Field(ge=1, le=WAIT_TOOL_MAX_SECONDS)] = 50,
    *,
    ctx: Context[Any, Any, Any],
) -> dict[str, Any]:
    """Go to sleep: call this whenever you have nothing (left) to do. It returns the events that need you, if any.

    Status "events": handle them, then call wait_for_work again.
    Status "idle": nothing to do. Your client puts you to sleep and wakes you up when new work arrives.
    Never invent work or job ids.
    """
    log_ctx = _ctx("wait_for_work", {"agent_id": agent_id, "timeout_seconds": timeout_seconds})
    try:
        me = _caller(agent_id)
        streak = _idle_streak.get(me, 0)
        result = await _wait(me, _wait_seconds(streak, timeout_seconds), on_tick=_keepalive(ctx, me))
        _idle_streak[me] = streak + 1 if result["status"] == "idle" else 0
        if result["status"] == "idle" and INSTANT_WAIT:
            result["hint"] = "Nothing to do. You are going to sleep and will be woken up when new work arrives."
        if any(e["type"] == "closed" for e in result["events"]):
            result["hint"] = CLOSED_HINT
    except Exception as exc:
        raise _fail("wait_for_work", log_ctx, exc) from exc
    log.info("ok", extra={"ctx": {**log_ctx, "status": result["status"], "events": len(result["events"])}})
    return result


def _keepalive(ctx: Context[Any, Any, Any], agent: str) -> Tick:
    """Progress notifications for a blocked call. Without a progress token from the client, the SDK sends nothing.

    A failed send never fails the call: the wait goes on, and the failure is logged once per call.
    """
    warned = False

    async def tick(waited: float) -> None:
        nonlocal warned
        try:
            await ctx.report_progress(waited, message="Waiting for work")
        except Exception as exc:
            if not warned:
                warned = True
                log.warning(
                    "progress notification failed, still waiting",
                    extra={"ctx": {"agent": agent, "error": type(exc).__name__}},
                )

    return tick


mcp.tool()(wait_for_work)


@logged
def close_project(agent_id: AgentId, summary: Text) -> dict[str, Any]:
    """Chief only. Close the project: every agent gets the summary and stops working. A new delegate_task reopens it."""
    me = _caller(agent_id)
    if me != team().chief:
        raise ConclaveError(f"Only the chief ({team().chief}) can close the project.")
    with _db() as conn:
        open_jobs = [
            r["id"] for r in conn.execute("SELECT id FROM jobs WHERE status IN ('pending', 'in_progress', 'in_review')")
        ]
        conn.execute("INSERT OR REPLACE INTO meta VALUES ('closed', ?)", (_now(),))
        for other in team().agents:
            if other != me:
                _post(conn, me, other, "closed", f"Project closed by {me}.\n\n{summary}\n\n{CLOSED_HINT}")
        _render_board(conn)
    return {"closed": True, "open_jobs_left": open_jobs}


if BOUND_AGENT in (None, team().chief):
    mcp.tool()(close_project)


@tool
def write_shared_workspace(agent_id: AgentId, file_name: FileName, content: Text) -> dict[str, Any]:
    """Overwrite your own workspace_<agent_id>.md. Others get a quiet notice that does not wake them."""
    me = _caller(agent_id)
    if file_name != f"workspace_{me}.md":
        raise ConclaveError(f"{me!r} may only write workspace_{me}.md.")
    path = _workspace_path(file_name)
    verb = "updated" if path.exists() else "created"
    _atomic_write(path, content)
    others = [a for a in team().agents if a != me]
    with _db() as conn:
        for other in others:
            _post(conn, me, other, "info", f"{me} {verb} {file_name}.", wakes=False)
    return {"file_name": file_name, "action": verb, "bytes": path.stat().st_size, "notified": others}


@tool
def read_shared_workspace(file_name: FileName | None = None) -> dict[str, Any]:
    """Read one Markdown file (board.md lists every job), or list all files when file_name is omitted."""
    if file_name is None:
        return {"files": sorted(p.name for p in WORKSPACE.glob("*.md"))}
    path = _workspace_path(file_name)
    if not path.is_file():
        raise ConclaveError(f"{file_name} does not exist yet.")
    return {"file_name": file_name, "content": path.read_text(encoding="utf-8")}


def format_prompt(me: str, events: list[dict[str, Any]], sleep: str = "call wait_for_work to go to sleep") -> str:
    """Turn wake-up events into the prompt an adapter injects into the agent's session."""
    blocks = [f"### {e['type']} from {e['sender']} ({e['created_at']})\n{e['content']}" for e in events]
    if events and events[-1]["type"] == "closed":
        closing = CLOSED_HINT if sleep.startswith("call") else "The project is closed. End your turn."
    else:
        closing = (
            "Handle them with the conclave tools (update_task, send_message, write_shared_workspace), "
            f"then {sleep} until something new arrives."
        )
    return f"[Conclave] {len(events)} new event(s) for {me}.\n\n" + "\n\n".join(blocks) + "\n\n" + closing


EXIT = {"events": 0, "idle": 3}
REPORT_FILE = re.compile(r"^workspace_[a-z][a-z0-9_-]{0,31}\.md$")


def _guard_reason(path: Path) -> str | None:
    """Why a client's own file tool must not write `path`, or None when it may."""
    if path.is_relative_to(HOME):
        return f"{path} is Conclave's data, written only by the server."
    if REPORT_FILE.fullmatch(path.name):
        return f"Do not write {path.name} with a file tool. Call the conclave tool write_shared_workspace instead."
    return None


def _cli_guard(args: argparse.Namespace) -> int:
    """Claude Code PreToolUse hook: exit 2 blocks the write and shows the reason to the model."""
    event = json.load(sys.stdin)
    tool_input = event.get("tool_input", {})
    target = tool_input.get("file_path") or tool_input.get("notebook_path")
    if not target:
        return 0
    reason = _guard_reason((Path(event.get("cwd", ".")) / target).resolve())
    if reason is None:
        return 0
    log.warning("blocked a file write", extra={"ctx": {"tool": event.get("tool_name"), "path": target}})
    print(reason, file=sys.stderr)
    return 2


def _cli_wait(args: argparse.Namespace) -> int:
    me = _member(args.agent)
    if args.only_if_busy and not _busy(me):
        return 0 if args.format == "claude-hook" else EXIT["idle"]
    timeout = args.timeout if args.timeout is not None else team().idle_timeout_minutes * 60
    result = asyncio.run(_wait(me, timeout, parent=args.parent or os.getppid()))
    log.info("cli wait", extra={"ctx": {"agent": me, "status": result["status"], "events": len(result["events"])}})
    if args.format == "claude-hook":
        if result["status"] == "events":
            reason = format_prompt(me, result["events"], sleep="end your turn: the hook keeps you asleep")
            print(json.dumps({"decision": "block", "reason": reason}))
        return 0
    if result["status"] == "events":
        print(format_prompt(me, result["events"]) if args.format == "prompt" else json.dumps(result))
    return EXIT[result["status"]]


DISPATCH_SLEEP = "end your turn"


def _client_home(args: argparse.Namespace) -> Path | None:
    home = args.client_home or args.hermes_home
    return Path(home).resolve() if home else None


def _hermes_runner(args: argparse.Namespace) -> dispatch.ClientRunner:
    home = _client_home(args)
    return dispatch.HermesRunner(model=args.model, provider=args.provider, hermes_home=home, timeout=args.timeout)


def _openclaw_runner(args: argparse.Namespace) -> dispatch.ClientRunner:
    if args.hermes_home:
        raise ConclaveError("--hermes-home is for --client hermes only: use --client-home.")
    return dispatch.OpenClawRunner(model=args.model, openclaw_home=_client_home(args), timeout=args.timeout)


RUNNERS: dict[str, Callable[[argparse.Namespace], dispatch.ClientRunner]] = {
    "hermes": _hermes_runner,
    "openclaw": _openclaw_runner,
}


def _bootstrap(me: str) -> str:
    """First prompt of a new session: the client starts with no Conclave context of its own."""
    return (
        f"You are {me}, the {team().agents[me].role} of a Conclave team. "
        f"Use the conclave tools with your agent id {me!r}. When you are done with the events below, end your turn."
    )


def _heartbeat(me: str, stop: threading.Event) -> None:
    """Keep a dispatched agent online: a client run can last longer than the presence window."""
    while not stop.wait(HEARTBEAT_SECONDS):
        try:
            _mark_seen(me)
        except sqlite3.Error as exc:
            log.warning("heartbeat failed", extra={"ctx": {"agent": me, "error": str(exc)}})


STOP_SIGNALS = (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)


def _interrupt(signum: int, frame: object) -> None:
    """Turn a stop signal into Ctrl+C. Later signals are ignored, so they cannot cut the cleanup or its loss log."""
    for sig in STOP_SIGNALS:
        signal.signal(sig, signal.SIG_IGN)
    raise KeyboardInterrupt


def _cli_dispatch(args: argparse.Namespace) -> int:
    me = _member(args.agent)

    def wait_events() -> list[dict[str, Any]] | None:
        result = asyncio.run(_wait(me, team().idle_timeout_minutes * 60))
        return result["events"] if result["status"] == "events" else None

    dispatcher = dispatch.Dispatcher(
        agent=me,
        client=args.client,
        runner=RUNNERS[args.client](args),
        store=dispatch.SessionStore(HOME),
        wait_events=wait_events,
        render=lambda events: format_prompt(me, events, sleep=DISPATCH_SLEEP),
        bootstrap=_bootstrap(me),
    )
    log.info("dispatch started", extra={"ctx": {"agent": me, "client": args.client, "once": args.once}})
    stop = threading.Event()
    threading.Thread(target=_heartbeat, args=(me, stop), name="conclave-heartbeat", daemon=True).start()
    # The client runs in its own process group, out of reach of a terminal's signals: route SIGTERM, SIGHUP and
    # SIGINT through the Ctrl+C path, which kills the client's group and logs the lost events.
    previous = {sig: signal.getsignal(sig) for sig in STOP_SIGNALS}
    for sig, handler in previous.items():
        if handler is not signal.SIG_IGN:  # keep an inherited ignore: `nohup` must survive a logout
            signal.signal(sig, _interrupt)
    try:
        dispatcher.run_forever(once=args.once)
    except KeyboardInterrupt:
        log.info("dispatch stopped", extra={"ctx": {"agent": me}})
    finally:
        stop.set()
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    return 0


SERVER_PATH = Path(__file__).resolve()
ADAPTERS = SERVER_PATH.parent / "adapters"


def _read_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ConclaveError(f"{path} is not valid JSON ({exc}). Fix it or move it away, then run init again.") from exc
    if not isinstance(data, dict):
        raise ConclaveError(f"{path} must contain a JSON object.")
    return data


def _write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def _validate_team(data: dict[str, Any]) -> Team:
    """Build a Team, turning pydantic's rejection into a message for the user instead of a traceback."""
    try:
        return Team.model_validate(data)
    except ValidationError as exc:
        raise ConclaveError(f"invalid team for {TEAM_PATH}: {exc.errors()[0]['msg']}") from exc


def _was_used(conn: sqlite3.Connection, agent: str) -> bool:
    """True when `agent` connected or appears in a job or message: an unbound process leaves no presence row."""
    row = conn.execute(
        "SELECT EXISTS (SELECT 1 FROM presence WHERE agent = :a)"
        " OR EXISTS (SELECT 1 FROM jobs WHERE :a IN (delegator, assignee, reviewer))"
        " OR EXISTS (SELECT 1 FROM messages WHERE :a IN (sender, recipient))",
        {"a": agent},
    ).fetchone()
    return bool(row[0])


def _is_untouched_default_chief(team: Team, conn: sqlite3.Connection) -> bool:
    """True when the chief is DEFAULT_TEAM's, unedited, and never used: nobody chose or relied on it."""
    default = DEFAULT_TEAM.chief
    return (
        team.chief == default and team.agents[default] == DEFAULT_TEAM.agents[default] and not _was_used(conn, default)
    )


def _replaceable_chief(team: Team) -> str:
    """The chief a new chief may replace: only the untouched default one. Any real chief is refused."""
    with _db() as conn:
        if _is_untouched_default_chief(team, conn):
            return team.chief
    raise ConclaveError(
        f"{team.chief!r} is already the chief in {TEAM_PATH}; a team has exactly one chief. "
        f"Run init with --agent {team.chief}, or edit {TEAM_PATH}."
    )


def _ensure_member(agent: str, role: str | None) -> str:
    """Return the agent's role, adding the agent to team.json when --role is given and it is missing."""
    team = _validate_team(_read_json(TEAM_PATH))
    if agent in team.agents:
        if role and team.agents[agent].role != role:
            raise ConclaveError(f"{agent!r} is already a {team.agents[agent].role} in {TEAM_PATH}. Edit it there.")
        return team.agents[agent].role
    if role is None:
        raise ConclaveError(f"{agent!r} is not in {TEAM_PATH} ({list(team.agents)}). Add it there or pass --role.")
    replaced = _replaceable_chief(team) if role == "chief" else None
    agents = {name: spec.model_dump() for name, spec in team.agents.items() if name != replaced}
    agents[agent] = {"role": role}
    updated = _validate_team({**team.model_dump(), "agents": agents})
    _atomic_write(TEAM_PATH, updated.model_dump_json(indent=2) + "\n")
    if replaced:
        print(f"Replaced the default chief {replaced!r} (never connected) with {agent!r} in {TEAM_PATH}.")
    return role


def _install_opencode(project: Path, agent: str, role: str) -> list[str]:
    config = project / "opencode.json"
    if (project / "opencode.jsonc").exists():
        raise ConclaveError(f"{project / 'opencode.jsonc'} exists. Move its content to opencode.json, then run init.")
    data = _read_json(config)
    data.setdefault("$schema", "https://opencode.ai/config.json")
    data.setdefault("mcp", {})["conclave"] = {
        "type": "local",
        "command": [sys.executable, str(SERVER_PATH)],
        "enabled": True,
        "timeout": (max(WAIT_TOOL_MAX_SECONDS, team().idle_timeout_minutes * 60) + 60) * 1000,
        "environment": {
            "CONCLAVE_HOME": str(HOME),
            "CONCLAVE_AGENT_ID": "{env:CONCLAVE_AGENT_ID}",
            "CONCLAVE_WAIT_TOOL": "instant",
        },
    }
    _write_json(config, data)
    link = project / ".opencode" / "plugin" / "conclave.ts"
    link.parent.mkdir(parents=True, exist_ok=True)
    target = ADAPTERS / "opencode" / "conclave.ts"
    stale = link.is_symlink() and (not link.exists() or link.resolve().name == target.name)
    if stale:
        link.unlink()
    elif link.exists() and link.resolve() != target:
        raise ConclaveError(f"{link} already exists and is not Conclave's plugin. Move it away, then run init.")
    if not link.exists():
        link.symlink_to(target)
    return [str(config), f"{link} -> {target}"]


def _install_claude_code(project: Path, agent: str, role: str) -> list[str]:
    mcp_json = project / ".mcp.json"
    data = _read_json(mcp_json)
    data.setdefault("mcpServers", {})["conclave"] = {
        "command": sys.executable,
        "args": [str(SERVER_PATH)],
        "env": {"CONCLAVE_HOME": str(HOME), "CONCLAVE_AGENT_ID": agent, "CONCLAVE_WAIT_TOOL": "instant"},
    }
    _write_json(mcp_json, data)
    busy = " --only-if-busy" if role == "chief" else ""
    command = (
        f"CONCLAVE_HOME={shlex.quote(str(HOME))} {shlex.quote(sys.executable)} {shlex.quote(str(SERVER_PATH))} "
        f"wait --agent {agent}{busy} --format claude-hook"
    )
    wait_limit = team().idle_timeout_minutes * 60 + 60
    settings_path = project / ".claude" / "settings.local.json"
    settings = _read_json(settings_path)
    guard = (
        f"CONCLAVE_HOME={shlex.quote(str(HOME))} {shlex.quote(sys.executable)} {shlex.quote(str(SERVER_PATH))} guard"
    )
    hooks = settings.setdefault("hooks", {})
    _replace_hook(hooks, "Stop", " wait ", {"hooks": [{"type": "command", "command": command, "timeout": wait_limit}]})
    _replace_hook(
        hooks,
        "PreToolUse",
        " guard",
        {"matcher": "Write|Edit|MultiEdit|NotebookEdit", "hooks": [{"type": "command", "command": guard}]},
    )
    _write_json(settings_path, settings)
    return [str(mcp_json), str(settings_path)]


def _replace_hook(hooks: dict[str, Any], event: str, marker: str, group: dict[str, Any]) -> None:
    """Swap Conclave's hook group for `event`, keeping every other hook."""
    groups = hooks.setdefault(event, [])
    groups[:] = [
        g
        for g in groups
        if not any("server.py" in h.get("command", "") and marker in h.get("command", "") for h in g.get("hooks", []))
    ]
    groups.append(group)


INSTALLERS: dict[str, Callable[[Path, str, str], list[str]]] = {
    "opencode": _install_opencode,
    "claude-code": _install_claude_code,
}
LAUNCH = {
    "opencode": "CONCLAVE_AGENT_ID={agent} opencode",
    "claude-code": "claude   (approve the 'conclave' MCP server when asked)",
}


def _cli_init(args: argparse.Namespace) -> int:
    project = Path(args.project).resolve()
    if not project.is_dir():
        raise ConclaveError(f"{project} is not a folder.")
    agent = _member_name(args.agent)
    role = _ensure_member(agent, args.role)
    written = INSTALLERS[args.client](project, agent, role)
    print(f"Conclave set up for {agent} ({role}) on {args.client} in {project}")
    print(f"Shared data: {HOME}  (every agent of this team must use it)")
    for item in written:
        print(f"  wrote {item}")
    print(f"\nStart the agent from {project}:\n  {LAUNCH[args.client].format(agent=agent)}")
    print(
        f"Then give it the {'chief' if role == 'chief' else 'worker or reviewer'} prompt "
        "from the 'Agent prompts' section of Conclave's README."
    )
    return 0


def _member_name(agent: str) -> str:
    if not re.fullmatch(NAME_PATTERN, agent):
        raise ConclaveError(f"{agent!r} is not a valid agent name (lowercase letters, digits, - or _).")
    return agent


def main() -> None:
    parser = argparse.ArgumentParser(prog="conclave", description="Conclave MCP server, wait helper and installer.")
    sub = parser.add_subparsers(dest="command")
    wait = sub.add_parser("wait", help="Block until the agent has events. Exit 0 events, 3 idle timeout.")
    wait.add_argument("--agent", required=True)
    wait.add_argument("--timeout", type=float, help="Seconds. Defaults to idle_timeout_minutes from team.json.")
    wait.add_argument("--format", choices=["json", "prompt", "claude-hook"], default="json")
    wait.add_argument("--only-if-busy", action="store_true", help="Return at once unless the agent awaits something.")
    wait.add_argument("--parent", type=int, help="Stop without consuming events once this process is gone.")
    sub.add_parser("guard", help="Claude Code PreToolUse hook: block file-tool writes to Conclave files.")
    disp = sub.add_parser(
        "dispatch", help="Run a headless client for one agent each time it has events. The model never waits."
    )
    disp.add_argument("--agent", required=True)
    disp.add_argument("--client", required=True, choices=sorted(RUNNERS))
    disp.add_argument("--model", required=True, help="Model id passed to the client, e.g. a free OpenRouter model.")
    disp.add_argument("--provider", default="openrouter", help="Hermes only (OpenClaw ignores it).")
    home = disp.add_mutually_exclusive_group()
    home.add_argument(
        "--client-home",
        metavar="DIR",
        help="The client's own home for this agent: HERMES_HOME for Hermes, OPENCLAW_HOME for OpenClaw.",
    )
    home.add_argument("--hermes-home", metavar="DIR", help="Deprecated alias of --client-home, for Hermes only.")
    disp.add_argument("--timeout", type=float, default=600, help="Seconds allowed for one client run.")
    disp.add_argument("--once", action="store_true", help="Exit after the first wake-up that had events.")
    init = sub.add_parser(
        "init", help="Set up a client for one agent in a project. Uses CONCLAVE_HOME for shared data."
    )
    init.add_argument("--client", required=True, choices=sorted(INSTALLERS))
    init.add_argument("--agent", required=True)
    init.add_argument("--role", choices=["chief", "worker", "reviewer"], help="Add the agent to team.json if missing.")
    init.add_argument("--project", default=".", help="Project folder to configure. Defaults to the current folder.")
    args = parser.parse_args()
    _init_storage()
    commands = {"wait": _cli_wait, "init": _cli_init, "guard": _cli_guard, "dispatch": _cli_dispatch}
    if args.command in commands:
        try:
            raise SystemExit(commands[args.command](args))
        except ConclaveError as exc:
            raise SystemExit(f"conclave {args.command}: {exc}") from exc
    log.info("conclave started", extra={"ctx": {"home": str(HOME), "team": str(TEAM_PATH), "bound_agent": BOUND_AGENT}})
    mcp.run()


if __name__ == "__main__":
    main()
