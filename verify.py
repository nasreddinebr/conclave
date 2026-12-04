"""End-to-end check: one stdio server process per agent, all sharing one CONCLAVE_HOME."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import AsyncExitStack, contextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

SERVER = Path(__file__).parent / "src" / "conclave" / "server.py"


async def connect(stack: AsyncExitStack, home: str, agent: str, **extra: str) -> ClientSession:
    params = StdioServerParameters(
        command=sys.executable, args=[str(SERVER)], env={"CONCLAVE_HOME": home, "CONCLAVE_AGENT_ID": agent, **extra}
    )
    read, write = await stack.enter_async_context(stdio_client(params, errlog=open(os.devnull, "w")))
    session = await stack.enter_async_context(ClientSession(read, write))
    await session.initialize()
    return session


async def call(session: ClientSession, name: str, **args: Any) -> tuple[bool, Any]:
    res = await session.call_tool(name, args)
    text = res.content[0].text if res.content else ""
    return (not res.isError, text if res.isError else json.loads(text))


def cli(home: str, *args: str, timeout: float = 20) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SERVER), *args], capture_output=True, text=True, timeout=timeout,
        env={**os.environ, "CONCLAVE_HOME": home},
    )


def check(label: str, cond: bool, detail: Any = "") -> None:
    print(f"{'PASS' if cond else 'FAIL'}  {label}" + (f"  -> {detail}" if not cond else ""))
    if not cond:
        raise SystemExit(1)


def types(result: dict[str, Any]) -> list[str]:
    return [e["type"] for e in result["events"]]


async def three_agent_flow(home: str) -> None:
    async with AsyncExitStack() as stack:
        chief, dev, lead = [await connect(stack, home, a) for a in ("architecte", "dev", "leadtech")]
        team = json.loads((Path(home) / "team.json").read_text())
        check("default team.json written", list(team["agents"]) == ["architecte", "dev", "leadtech"], team)

        tools = {t.name for t in (await chief.list_tools()).tools}
        check("chief sees all nine tools", len(tools) == 9, tools)

        ok, job = await call(chief, "delegate_task", from_agent_id="architecte", target_agent_id="dev",
                             task_description="Write the parser", context="Reviewer: also check the docstring.")
        check("delegate returns at once, reviewer defaults to leadtech",
              ok and job["status"] == "pending" and job["reviewer"] == "leadtech", job)
        jid = job["job_id"]
        check("delegating to agents that never connected warns the chief",
              "dev has never connected" in job.get("warning", "") and "leadtech" in job["warning"], job)

        ok, w = await call(dev, "wait_for_work", agent_id="dev", timeout_seconds=5)
        check("dev is woken with the task", ok and w["status"] == "events" and types(w) == ["task"], w)
        check("task text is inside the event", "Write the parser" in w["events"][0]["content"], w)

        await call(lead, "write_shared_workspace", agent_id="leadtech", file_name="workspace_leadtech.md", content="# lt")
        ok, w = await call(dev, "wait_for_work", agent_id="dev", timeout_seconds=2)
        check("workspace notice does not wake anyone", ok and w["status"] == "idle", w)

        await call(dev, "update_task", agent_id="dev", job_id=jid, action="start")
        ok, err = await call(dev, "update_task", agent_id="dev", job_id=jid, action="submit")
        check("submit needs a result", not ok and "needs a note" in err, err)
        ok, r = await call(dev, "update_task", agent_id="dev", job_id=jid, action="submit", note="parser.py done")
        check("submit moves to in_review", ok and r["status"] == "in_review", r)

        ok, w = await call(lead, "wait_for_work", agent_id="leadtech", timeout_seconds=5)
        check("reviewer woken with review_request", ok and "review_request" in types(w), w)
        check("the reviewer gets the job's context", any("also check the docstring" in e["content"] for e in w["events"]), w)
        ok, err = await call(dev, "update_task", agent_id="dev", job_id=jid, action="approve")
        check("assignee cannot approve own work", not ok and "Only the reviewer" in err, err)

        ok, r = await call(lead, "update_task", agent_id="leadtech", job_id=jid, action="reject", note="add tests")
        check("reject sends job back to in_progress", ok and r["status"] == "in_progress" and r["rejections"] == 1, r)
        ok, w = await call(dev, "wait_for_work", agent_id="dev", timeout_seconds=5)
        check("dev woken with the feedback", "review_result" in types(w) and any("add tests" in e["content"] for e in w["events"]), w)

        await call(dev, "update_task", agent_id="dev", job_id=jid, action="submit", note="tests added")
        await call(lead, "wait_for_work", agent_id="leadtech", timeout_seconds=5)
        ok, err = await call(lead, "update_task", agent_id="leadtech", job_id=jid, action="approve")
        check("approve needs a note saying what was checked", not ok and "what you checked" in err, err)
        ok, r = await call(lead, "update_task", agent_id="leadtech", job_id=jid, action="approve", note="ran tests: OK")
        check("approve", ok and r["status"] == "approved", r)
        ok, s = await call(chief, "check_task_status", job_id=jid)
        rounds = [(h["author"], h["action"], h["note"]) for h in s["history"]]
        check("job keeps every review round, not only the last feedback", rounds == [
            ("dev", "submit", "parser.py done"), ("leadtech", "reject", "add tests"),
            ("dev", "submit", "tests added"), ("leadtech", "approve", "ran tests: OK")], rounds)
        ok, w = await call(chief, "wait_for_work", agent_id="architecte", timeout_seconds=5)
        check("chief woken by approval", ok and "approved" in types(w) and any("approved" in e["content"] for e in w["events"]), w)
        ok, w = await call(dev, "wait_for_work", agent_id="dev", timeout_seconds=2)
        check("approval does not wake the assignee", ok and w["status"] == "idle", w)

        ok, job2 = await call(chief, "delegate_task", from_agent_id="architecte", target_agent_id="dev",
                              task_description="Hard task")
        check("no warning once the assignee and reviewer are running", ok and "warning" not in job2, job2)
        ok, inbox = await call(chief, "read_inbox", my_agent_id="architecte")
        check("read_inbox lists who is online", ok and set(inbox["online"]) == {"architecte", "dev", "leadtech"}, inbox)
        j2 = job2["job_id"]
        for n in range(3):
            ok, r = await call(dev, "update_task", agent_id="dev", job_id=j2, action="submit", note=f"try {n}")
            if n == 0:
                check("submit straight from pending skips start", ok and r["status"] == "in_review", r)
            ok, r = await call(lead, "update_task", agent_id="leadtech", job_id=j2, action="reject", note=f"no {n}")
        check("third rejection escalates", ok and r["status"] == "escalated" and r["rejections"] == 3, r)
        ok, w = await call(chief, "wait_for_work", agent_id="architecte", timeout_seconds=5)
        check("chief woken by escalation", ok and "escalation" in types(w), w)

        ok, r = await call(lead, "read_shared_workspace", file_name="board.md")
        check("board.md lists both jobs", ok and jid[:8] in r["content"] and "escalated" in r["content"], r)
        ok, err = await call(lead, "write_shared_workspace", agent_id="leadtech", file_name="board.md", content="x")
        check("nobody can write board.md", not ok and "may only write" in err, err)
        ok, err = await call(dev, "write_shared_workspace", agent_id="dev", file_name="workspace_leadtech.md", content="x")
        check("agent cannot write another agent's file", not ok, err)
        for bad in ("../conclave.db", "../team.md", "/etc/passwd.md", "a/b.md"):
            ok, err = await call(dev, "read_shared_workspace", file_name=bad)
            check(f"path traversal blocked: {bad}", not ok, err)
        ok, err = await call(dev, "read_inbox", my_agent_id="leadtech")
        check("bound connection cannot impersonate", not ok and "bound to" in err, err)

        await call(lead, "read_inbox", my_agent_id="leadtech")
        busy = cli(home, "wait", "--agent", "leadtech", "--only-if-busy")
        check("cli --only-if-busy returns idle at once when nothing is pending", busy.returncode == 3, busy)
        hook = cli(home, "wait", "--agent", "leadtech", "--only-if-busy", "--format", "claude-hook")
        check("claude hook allows stop when not busy", hook.returncode == 0 and hook.stdout == "", hook)

        await call(dev, "read_inbox", my_agent_id="dev")
        await call(lead, "send_message", from_agent_id="leadtech", target_agent_id="dev", message_type="info", content="fyi")
        ok, w = await call(dev, "wait_for_work", agent_id="dev", timeout_seconds=2)
        check("an info message does not wake anyone", ok and w["status"] == "idle", w)
        proc = subprocess.Popen(
            [sys.executable, str(SERVER), "wait", "--agent", "dev", "--format", "prompt", "--timeout", "20"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, env={**os.environ, "CONCLAVE_HOME": home},
        )
        await asyncio.sleep(1.5)
        await call(lead, "send_message", from_agent_id="leadtech", target_agent_id="dev",
                   message_type="question", content="Which parser library?")
        out, _ = proc.communicate(timeout=20)
        check("cli wait wakes on a message and prints a prompt",
              proc.returncode == 0 and out.startswith("[Conclave] ") and "Which parser" in out, out)

        await call(dev, "read_inbox", my_agent_id="dev")
        shell = subprocess.Popen(
            ["sh", "-c", f'"{sys.executable}" "{SERVER}" wait --agent dev --timeout 30 & echo $!; sleep 2'],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, env={**os.environ, "CONCLAVE_HOME": home},
        )
        orphan = int(shell.stdout.readline())
        shell.wait()
        await asyncio.sleep(2.5)
        await call(lead, "send_message", from_agent_id="leadtech", target_agent_id="dev",
                   message_type="question", content="Still there?")
        await asyncio.sleep(1.5)
        ok, inbox = await call(dev, "read_inbox", my_agent_id="dev")
        gone = subprocess.run(["kill", "-0", str(orphan)], capture_output=True).returncode != 0
        check("an orphaned listener exits and never consumes events",
              gone and any("Still there?" in m["content"] for m in inbox["messages"]), (gone, inbox))
        dead = subprocess.Popen(["true"])
        dead.wait()
        await call(lead, "send_message", from_agent_id="leadtech", target_agent_id="dev",
                   message_type="question", content="Parent already gone?")
        late = cli(home, "wait", "--agent", "dev", "--timeout", "10", "--parent", str(dead.pid))
        ok, inbox = await call(dev, "read_inbox", my_agent_id="dev")
        check("a listener whose parent died before it started exits at once and consumes nothing",
              late.returncode == 3 and any("Parent already gone?" in m["content"] for m in inbox["messages"]), (late, inbox))
        await call(dev, "send_message", from_agent_id="dev", target_agent_id="architecte",
                   message_type="question", content="Done?")
        hook = cli(home, "wait", "--agent", "architecte", "--only-if-busy", "--format", "claude-hook")
        decision = json.loads(hook.stdout or "{}")
        check("claude hook blocks stop with the event and says to end the turn",
              decision.get("decision") == "block" and "Done?" in decision.get("reason", "")
              and "end your turn" in decision["reason"] and "wait_for_work" not in decision["reason"], hook)

        team_file = Path(home) / "team.json"
        ok, err = await call(chief, "delegate_task", from_agent_id="architecte", target_agent_id="qa", task_description="t")
        check("an agent missing from team.json is refused", not ok and "Unknown agent" in err, err)
        team["agents"]["qa"] = {"role": "worker"}
        team_file.write_text(json.dumps(team))
        ok, job = await call(chief, "delegate_task", from_agent_id="architecte", target_agent_id="qa", task_description="t")
        check("a running server sees an agent added to team.json, without restart", ok, job)
        team_file.write_text("{broken")
        ok, job = await call(chief, "delegate_task", from_agent_id="architecte", target_agent_id="qa", task_description="t")
        check("a broken team.json edit keeps the last valid team running", ok, job)
        team_file.write_text(json.dumps(team))

        dev_tools = {t.name for t in (await dev.list_tools()).tools}
        check("close_project is only shown to the chief", "close_project" not in dev_tools and "close_project" in tools, dev_tools)
        ok, r = await call(chief, "close_project", agent_id="architecte", summary="All approved.")
        check("chief closes the project", ok and r["closed"], r)
        ok, w = await call(lead, "wait_for_work", agent_id="leadtech", timeout_seconds=5)
        check("agents receive the closing message with a do-nothing hint",
              ok and "closed" in types(w) and "go to sleep" in w.get("hint", ""), w)
        ok, w = await call(lead, "wait_for_work", agent_id="leadtech", timeout_seconds=2)
        check("after closing, waiting just stays idle", ok and w["status"] == "idle", w)
        await call(dev, "read_inbox", my_agent_id="dev")
        proc = subprocess.Popen(
            [sys.executable, str(SERVER), "wait", "--agent", "dev", "--format", "prompt", "--timeout", "20"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, env={**os.environ, "CONCLAVE_HOME": home},
        )
        await asyncio.sleep(1.5)
        ok, job3 = await call(chief, "delegate_task", from_agent_id="architecte", target_agent_id="dev",
                              task_description="Follow-up after closing")
        out, _ = proc.communicate(timeout=20)
        check("a new task after closing reopens the project and wakes the listener",
              ok and proc.returncode == 0 and "Follow-up after closing" in out, out)
        ok, r = await call(lead, "read_shared_workspace", file_name="board.md")
        check("board shows the project open again", ok and "Project: **open**" in r["content"], r)


async def two_agent_flow(home: str) -> None:
    (Path(home) / "team.json").write_text(json.dumps(
        {"agents": {"boss": {"role": "chief"}, "coder": {"role": "worker"}}, "max_rejections": 2}
    ))
    async with AsyncExitStack() as stack:
        boss = await connect(stack, home, "boss", CONCLAVE_WAIT_TOOL="instant")
        clock = asyncio.get_running_loop().time
        for n in range(3):
            started = clock()
            ok, w = await call(boss, "wait_for_work", agent_id="boss", timeout_seconds=3)
            fast = clock() - started < 2
            check(f"instant wait_for_work answer {n + 1} is immediate with a hint",
                  ok and fast and w["status"] == "idle" and "going to sleep" in w["hint"], w)
        started = clock()
        ok, w = await call(boss, "wait_for_work", agent_id="boss", timeout_seconds=3)
        check("4th idle answer in a row blocks for the timeout (loop brake)", ok and clock() - started >= 2.5, clock() - started)
        started = clock()
        ok, w = await call(boss, "wait_for_work", agent_id="boss", timeout_seconds=3)
        check("5th idle answer blocks twice as long (progressive brake)", ok and clock() - started >= 5.5, clock() - started)
        ran = cli(home, "wait", "--agent", "coder", "--timeout", "1")
        ok, job = await call(boss, "delegate_task", from_agent_id="boss", target_agent_id="coder", task_description="t")
        check("two agents: custom names work, reviewer is the delegator", ok and job["reviewer"] == "boss", job)
        check("an agent whose listener is waiting counts as online", ran.returncode == 3 and "warning" not in job, job)
        db = sqlite3.connect(Path(home) / "conclave.db")
        db.execute("UPDATE presence SET last_seen = '2000-01-01T00:00:00+00:00' WHERE agent = 'coder'")
        db.commit()
        db.close()
        ok, job = await call(boss, "delegate_task", from_agent_id="boss", target_agent_id="coder", task_description="t")
        check("an agent not seen for a while gets a warning", "coder was last seen" in job.get("warning", ""), job)
        started = clock()
        ok, w = await call(boss, "wait_for_work", agent_id="boss", timeout_seconds=3)
        check("real work resets the brake: the next idle answer is immediate", ok and clock() - started < 2, clock() - started)


def bad_team(home: str) -> None:
    for team, needle in (
        ({"agents": {"a": {"role": "chief"}, "b": {"role": "chief"}}}, "exactly one agent"),
        ({"agents": {"Archi Tecte": {"role": "chief"}, "b": {"role": "worker"}}}, "lowercase"),
        ({"agents": {"a": {"role": "chief"}}}, "2 to 8 agents"),
    ):
        (Path(home) / "team.json").write_text(json.dumps(team))
        r = cli(home, "wait", "--agent", "a", "--timeout", "1")
        check(f"invalid team rejected: {needle}", r.returncode == 1 and needle in r.stderr, r.stderr)


def init_flow(root: Path) -> None:
    home, project = root / "data", root / "project"
    project.mkdir()
    (project / "opencode.json").write_text(json.dumps({"mcp": {"other": {"type": "local", "command": ["x"]}}}))
    (project / ".claude").mkdir()
    (project / ".claude" / "settings.local.json").write_text(json.dumps({"permissions": {"allow": ["Bash(ls)"]}}))

    def init(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, str(SERVER), "init", *args], capture_output=True, text=True, timeout=20,
                              cwd=project, env={**os.environ, "CONCLAVE_HOME": str(home)})

    r = init("--client", "opencode", "--agent", "dev")
    oc = json.loads((project / "opencode.json").read_text())
    entry = oc["mcp"]["conclave"]
    check("init opencode writes the conclave entry with absolute paths",
          r.returncode == 0 and entry["command"] == [sys.executable, str(SERVER.resolve())]
          and entry["environment"]["CONCLAVE_HOME"] == str(home), (r.stderr, entry))
    check("init opencode keeps the other MCP servers", "other" in oc["mcp"], oc)
    check("init opencode sets an MCP timeout longer than the longest wait_for_work",
          entry.get("timeout") == 3_660_000, entry)
    team = json.loads((home / "team.json").read_text())
    (home / "team.json").write_text(json.dumps({**team, "idle_timeout_minutes": 120}))
    init("--client", "opencode", "--agent", "dev")
    entry = json.loads((project / "opencode.json").read_text())["mcp"]["conclave"]
    check("init opencode timeout covers a longer idle_timeout_minutes", entry.get("timeout") == 7_260_000, entry)
    (home / "team.json").write_text(json.dumps(team))
    init("--client", "opencode", "--agent", "dev")
    link = project / ".opencode" / "plugin" / "conclave.ts"
    plugin = SERVER.resolve().parent / "adapters" / "opencode" / "conclave.ts"
    check("init opencode links the plugin", link.is_symlink() and link.resolve() == plugin, link)
    link.unlink()
    link.symlink_to(project / "old-checkout" / "adapters" / "opencode" / "conclave.ts")
    r = init("--client", "opencode", "--agent", "dev")
    check("init relinks a plugin left broken by a move", r.returncode == 0 and link.resolve() == plugin, r.stderr)
    check("init prints how to start the agent", "CONCLAVE_AGENT_ID=dev opencode" in r.stdout, r.stdout)
    before = (project / "opencode.json").read_text()
    r = init("--client", "opencode", "--agent", "dev")
    check("init opencode is idempotent", r.returncode == 0 and (project / "opencode.json").read_text() == before, r.stderr)

    r = init("--client", "claude-code", "--agent", "architecte")
    mcp_json = json.loads((project / ".mcp.json").read_text())
    settings = json.loads((project / ".claude" / "settings.local.json").read_text())
    hooks = [h["command"] for g in settings["hooks"]["Stop"] for h in g["hooks"]]
    check("init claude-code binds the agent and keeps other settings",
          r.returncode == 0 and mcp_json["mcpServers"]["conclave"]["env"]["CONCLAVE_AGENT_ID"] == "architecte"
          and settings["permissions"] == {"allow": ["Bash(ls)"]}, (r.stderr, settings))
    check("chief hook only waits when busy", len(hooks) == 1 and "--only-if-busy" in hooks[0], hooks)
    ran = subprocess.run(["sh", "-c", hooks[0]], capture_output=True, text=True, timeout=20)
    check("the generated hook command really runs", ran.returncode == 0 and ran.stdout == "", ran)
    init("--client", "claude-code", "--agent", "leadtech")
    settings = json.loads((project / ".claude" / "settings.local.json").read_text())
    hooks = [h["command"] for g in settings["hooks"]["Stop"] for h in g["hooks"]]
    check("re-init replaces the hook, a reviewer always listens", len(hooks) == 1 and "--only-if-busy" not in hooks[0]
          and "--agent leadtech" in hooks[0], hooks)
    guards = [h["command"] for g in settings["hooks"]["PreToolUse"] for h in g["hooks"]]
    check("init claude-code installs one write guard, also after re-init", len(guards) == 1, guards)
    for target, code in (("workspace_dev.md", 2), (str(home / "workspace" / "x.md"), 2), ("src/app.py", 0)):
        event = json.dumps({"tool_name": "Write", "cwd": str(project), "tool_input": {"file_path": target}})
        ran = subprocess.run(["sh", "-c", guards[0]], input=event, capture_output=True, text=True, timeout=20)
        check(f"claude guard {'blocks' if code else 'allows'} {Path(target).name}", ran.returncode == code, ran)
    check("blocked write tells the model what to use", "write_shared_workspace" in subprocess.run(
        ["sh", "-c", guards[0]], capture_output=True, text=True, timeout=20,
        input=json.dumps({"cwd": str(project), "tool_input": {"file_path": "workspace_dev.md"}})).stderr)

    r = init("--client", "opencode", "--agent", "qa")
    check("unknown agent without --role is refused with a hint", r.returncode == 1 and "--role" in r.stderr, r.stderr)
    r = init("--client", "opencode", "--agent", "qa", "--role", "reviewer")
    team = json.loads((home / "team.json").read_text())
    check("--role adds the agent to team.json", r.returncode == 0 and team["agents"]["qa"]["role"] == "reviewer", r.stderr)
    r = init("--client", "opencode", "--agent", "dev", "--role", "chief")
    check("a conflicting --role is refused", r.returncode == 1 and "already a worker" in r.stderr, r.stderr)

    home = root / "data-chief"  # init() reads home when called: the checks below run on a fresh home
    r = init("--client", "claude-code", "--agent", "boss", "--role", "chief")
    agents = json.loads((home / "team.json").read_text())["agents"] if r.returncode == 0 else {}
    check("init --role chief on a fresh home replaces the untouched default chief",
          r.returncode == 0 and "Replaced the default chief 'architecte'" in r.stdout
          and {n: s["role"] for n, s in agents.items()} == {"dev": "worker", "leadtech": "reviewer", "boss": "chief"},
          (r.stdout, r.stderr, agents))
    r = init("--client", "claude-code", "--agent", "other", "--role", "chief")
    check("a second chief is refused without a traceback",
          r.returncode == 1 and "'boss' is already the chief" in r.stderr and "Traceback" not in r.stderr, r.stderr)


PLUGIN_HARNESS = """
const { Conclave } = await import(process.argv[1])
const noop = async () => ({})
const hooks = await Conclave({ client: { app: { log: noop }, tui: { showToast: noop }, session: {} }, directory: "/p" })
const out = []
for (const [tool, args] of JSON.parse(process.argv[2])) {
  try { await hooks["tool.execute.before"]({ tool, sessionID: "s", callID: "c" }, { args }); out.push("allowed") }
  catch (e) { out.push(e.message) }
}
console.log(JSON.stringify(out))
"""


def plugin_guard() -> None:
    if shutil.which("node") is None:
        print("SKIP  OpenCode plugin guard: node is not installed")
        return
    cases = [
        ("write", {"filePath": "workspace_dev.md"}, "write_shared_workspace"),
        ("edit", {"filePath": "/p/data/workspace/board.md"}, "written only by the server"),
        ("apply_patch", {"patchText": "*** Begin Patch\n*** Add File: notes/workspace_qa.md\n+x\n*** End Patch"},
         "write_shared_workspace"),
        ("write", {"filePath": "src/app.py"}, "allowed"),
        ("read", {"filePath": "workspace_dev.md"}, "allowed"),
        ("write", {"filePath": "/p/data2/a.md"}, "allowed"),
    ]
    env = {**os.environ, "CONCLAVE_AGENT_ID": "dev", "CONCLAVE_PYTHON": "x", "CONCLAVE_SERVER": "y",
           "CONCLAVE_HOME": "/p/data"}
    plugin = str(SERVER.parent / "adapters" / "opencode" / "conclave.ts")
    ran = subprocess.run(["node", "--input-type=module", "-e", PLUGIN_HARNESS, plugin,
                          json.dumps([[t, a] for t, a, _ in cases])], capture_output=True, text=True, timeout=20, env=env)
    results = json.loads(ran.stdout) if ran.returncode == 0 else []
    check("plugin harness runs under node", len(results) == len(cases), ran.stderr)
    for (tool, args, want), got in zip(cases, results, strict=True):
        check(f"opencode guard on {tool} {next(iter(args.values()))[:40]!r}: {want}", want in got, got)


PLUGIN_TIMEOUT_HARNESS = """
const { Conclave } = await import(process.argv[1])
const calls = { abort: 0, listen: 0, prompt: 0 }
// Each listener wakes the agent at once, so a later sleep is not hidden by a listener still running.
const body = (text) => new Response(text).body
const spawn = () => {
  calls.listen++
  return { stdout: body("[Conclave] wake up"), stderr: body(""), exited: Promise.resolve(0) }
}
globalThis.Bun = { spawn }
const noop = async () => ({})
const session = {
  abort: async () => { calls.abort++; return {} },
  promptAsync: async () => { calls.prompt++; return {} },
}
const plugin = () => Conclave({ client: { app: { log: noop }, tui: { showToast: noop }, session }, directory: "/p" })
const settle = () => new Promise((done) => setTimeout(done, 50))
const counts = () => [calls.abort, calls.listen, calls.prompt]
const hooks = await plugin()
const out = []
for (const part of JSON.parse(process.argv[2])) {
  await hooks.event({ event: { type: "message.part.updated", properties: { part } } })
  await settle()
  out.push(counts())
}
const idle = { content: [{ type: "text", text: '{"status": "idle"}' }], isError: false }
await (await plugin())["tool.execute.after"]({ tool: "conclave_wait_for_work", sessionID: "s", callID: "c" }, idle)
await settle()
out.push(counts())
console.log(JSON.stringify(out))
"""


def plugin_timeout() -> None:
    if shutil.which("node") is None:
        print("SKIP  OpenCode plugin timeout: node is not installed")
        return
    timed_out = "MCP error -32001: Request timed out"

    def part(tool: str, status: str, error: str = "", part_id: str = "p0") -> dict[str, Any]:
        state = {"status": status, "input": {}, **({"error": error} if error else {})}
        return {"id": part_id, "type": "tool", "tool": tool, "callID": "c9", "sessionID": "s", "state": state}

    cases = [
        ("a wait_for_work failing for another reason is ignored",
         part("conclave_wait_for_work", "error", "bad args"), [0, 0, 0]),
        ("another tool timing out is ignored", part("conclave_read_inbox", "error", timed_out), [0, 0, 0]),
        ("a running wait_for_work is ignored", part("conclave_wait_for_work", "running"), [0, 0, 0]),
        ("a text part is ignored",
         {"id": "t", "type": "text", "text": "Request timed out", "sessionID": "s"}, [0, 0, 0]),
        ("a timed-out wait_for_work puts the agent to sleep, listens, wakes it",
         part("conclave_wait_for_work", "error", timed_out, "p1"), [1, 1, 1]),
        ("the same timed-out part seen again after the wake-up is ignored",
         part("conclave_wait_for_work", "error", timed_out, "p1"), [1, 1, 1]),
        ("a later timed-out call (new part id, same call id) puts the agent to sleep again",
         part("conclave_wait_for_work", "error", timed_out, "p2"), [2, 2, 2]),
    ]
    idle_case = ("an idle answer still puts a new session to sleep and listens", None, [3, 3, 3])
    env = {**os.environ, "CONCLAVE_AGENT_ID": "dev", "CONCLAVE_PYTHON": "x", "CONCLAVE_SERVER": "y",
           "CONCLAVE_HOME": "/p/data"}
    plugin = str(SERVER.parent / "adapters" / "opencode" / "conclave.ts")
    ran = subprocess.run(["node", "--input-type=module", "-e", PLUGIN_TIMEOUT_HARNESS, plugin,
                          json.dumps([p for _, p, _ in cases])], capture_output=True, text=True, timeout=20, env=env)
    results = json.loads(ran.stdout) if ran.returncode == 0 else []
    check("plugin timeout harness runs under node", len(results) == len(cases) + 1, ran.stderr)
    for (label, _, want), got in zip([*cases, idle_case], results, strict=True):
        check(f"opencode plugin: {label} (aborts, listeners, wake-ups)", got == want, got)


async def progress_flow(home: str) -> None:
    async with AsyncExitStack() as stack:
        dev = await connect(stack, home, "dev", CONCLAVE_PROGRESS_SECONDS="1")
        seen: list[float] = []

        async def on_progress(progress: float, total: float | None, message: str | None) -> None:
            seen.append(progress)

        res = await dev.call_tool("wait_for_work", {"agent_id": "dev", "timeout_seconds": 4},
                                  progress_callback=on_progress)
        answer = json.loads(res.content[0].text) if res.content else {}
        check("a blocked wait_for_work keeps the call alive with progress notifications",
              not res.isError and answer.get("status") == "idle" and len(seen) >= 2 and seen == sorted(seen),
              (seen, answer))
        ok, w = await call(dev, "wait_for_work", agent_id="dev", timeout_seconds=2)
        check("a blocked wait_for_work without a progress token still answers", ok and w["status"] == "idle", w)


FAKE_HERMES = """#!{python}
import json, os, subprocess, sys, time
if os.environ.get("FAKE_HERMES_PIDS"):
    child = subprocess.Popen(["sleep", "300"])
    with open(os.environ["FAKE_HERMES_PIDS"], "w") as f:
        f.write(f"{{os.getpid()}} {{child.pid}}")
time.sleep(float(os.environ.get("FAKE_HERMES_SLEEP", "0")))
record = {{"argv": sys.argv[1:], "stdin": sys.stdin.read(), "home": os.environ.get("HERMES_HOME")}}
with open({log!r}, "a") as f:
    f.write(json.dumps(record) + "\\n")
print("done")
print("session_id: local-test", file=sys.stderr)
"""


async def dispatch_flow(root: Path) -> None:
    home, bin_dir, calls = root / "data", root / "bin", root / "hermes-calls.jsonl"
    home.mkdir()
    bin_dir.mkdir()
    (home / "team.json").write_text(json.dumps({"agents": {"boss": {"role": "chief"}, "coder": {"role": "worker"}}}))
    fake = bin_dir / "hermes"
    fake.write_text(FAKE_HERMES.format(python=sys.executable, log=str(calls)))
    fake.chmod(0o755)
    env = {**os.environ, "CONCLAVE_HOME": str(home), "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}
    args = [sys.executable, str(SERVER), "dispatch", "--agent", "coder", "--client", "hermes", "--model", "m",
            "--hermes-home", str(root / "hh"), "--once"]
    async with AsyncExitStack() as stack:
        boss = await connect(stack, str(home), "boss")
        ok, job = await call(boss, "delegate_task", from_agent_id="boss", target_agent_id="coder",
                             task_description="write the parser")
        check("dispatch: job delegated to the worker", ok, job)
        ran = subprocess.run(args, capture_output=True, text=True, timeout=60, env=env)
        first = json.loads(calls.read_text().splitlines()[0])
        check("dispatch --once runs the client once and exits 0", ran.returncode == 0, ran.stderr[-2000:])
        check("dispatch sends the events on stdin, with the bootstrap",
              "write the parser" in first["stdin"] and "You are coder" in first["stdin"], first)
        check("dispatch prompt tells the model to end its turn",
              "then end your turn until something new arrives." in first["stdin"], first["stdin"][-200:])
        check("dispatch starts a new Hermes session the first time",
              first["argv"][:6] == ["chat", "--oneshot", "-Q", "--query-file", "-", "--model"]
              and "--resume" not in first["argv"] and first["home"] == str(root / "hh"), first)
        saved = json.loads((home / "dispatch" / "coder.json").read_text())
        check("dispatch saves the session id", saved == {"client": "hermes", "session_id": "local-test"}, saved)
        ok, sent = await call(boss, "send_message", from_agent_id="boss", target_agent_id="coder",
                              message_type="question", content="status of the parser?")
        check("dispatch: a question is sent to the worker", ok, sent)
        ran = subprocess.run(args, capture_output=True, text=True, timeout=60, env=env)
        lines = calls.read_text().splitlines()
        second = json.loads(lines[-1])
        check("dispatch resumes the saved session on the next wake",
              ran.returncode == 0 and len(lines) == 2 and second["argv"][-2:] == ["--resume", "local-test"], lines)
        check("a resumed session gets the events without the bootstrap",
              "status of the parser?" in second["stdin"] and "You are coder" not in second["stdin"], second)
        await call(boss, "send_message", from_agent_id="boss", target_agent_id="coder",
                   message_type="question", content="still there?")
        started = datetime.now(UTC)
        ran = subprocess.run(args, capture_output=True, text=True, timeout=120, env={**env, "FAKE_HERMES_SLEEP": "34"})
        db = sqlite3.connect(home / "conclave.db")
        seen = datetime.fromisoformat(db.execute("SELECT last_seen FROM presence WHERE agent = 'coder'").fetchone()[0])
        db.close()
        check("the agent stays online during a client run longer than a heartbeat",
              ran.returncode == 0 and (seen - started).total_seconds() >= 25, (started, seen, ran.stderr[-500:]))
        for n, sig in enumerate((signal.SIGTERM, signal.SIGHUP), start=1):
            await call(boss, "send_message", from_agent_id="boss", target_agent_id="coder",
                       message_type="question", content=f"stopped by {sig.name}")
            with slow_dispatch(args, env, root / f"pids-{sig.name}") as (proc, client, child):
                proc.send_signal(sig)
                code = proc.wait(timeout=30)
                lost = (home / "conclave.log").read_text().count("coder: 1 event(s) lost, the run was interrupted")
                check(f"{sig.name} stops dispatch, kills the client and its child, logs the lost events",
                      code == 0 and gone(client) and gone(child) and lost == n, (code, gone(client), gone(child), lost))
        await call(boss, "send_message", from_agent_id="boss", target_agent_id="coder",
                   message_type="question", content="keep going after logout")
        with slow_dispatch(args, env, root / "pids-nohup", prefix=["nohup"]) as (proc, client, child):
            proc.send_signal(signal.SIGHUP)
            time.sleep(2)
            survived = proc.poll() is None and alive(client) and alive(child)
            proc.send_signal(signal.SIGTERM)
            code = proc.wait(timeout=30)
            check("dispatch started with nohup keeps running on SIGHUP, then stops on SIGTERM",
                  survived and code == 0 and gone(client) and gone(child), (survived, code))
    probe = (
        "import signal, server\n"
        "try:\n    server._interrupt(signal.SIGTERM, None)\nexcept KeyboardInterrupt:\n    pass\n"
        "print(all(signal.getsignal(s) == signal.SIG_IGN for s in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)))"
    )
    ran = subprocess.run([sys.executable, "-c", probe], cwd=SERVER.parent, env=env, capture_output=True, text=True)
    check("once a stop signal is handled, further signals are ignored so cleanup and its log line finish",
          ran.stdout.strip() == "True", (ran.stdout, ran.stderr[-500:]))


@contextmanager
def slow_dispatch(
    args: list[str], env: dict[str, str], pids: Path, prefix: tuple[str, ...] | list[str] = ()
) -> Iterator[tuple[subprocess.Popen[bytes], int, int]]:
    """Run dispatch on a fake client that sleeps; yield it with the client's and its child's pids.

    Whatever happens in the check, no fake process is left running afterwards.
    """
    proc = subprocess.Popen([*prefix, *args], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            env={**env, "FAKE_HERMES_SLEEP": "300", "FAKE_HERMES_PIDS": str(pids)})
    started: list[int] = []
    try:
        for _ in range(200):
            if pids.exists() and len(pids.read_text().split()) == 2:
                break
            time.sleep(0.1)
        started = [int(pid) for pid in pids.read_text().split()]
        yield proc, started[0], started[1]
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        for pid in started:
            with suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)


def alive(pid: int) -> bool:
    """True while `pid` runs (a zombie waiting to be reaped does not count)."""
    try:
        os.kill(pid, 0)
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except (ProcessLookupError, FileNotFoundError):
        return False


def gone(pid: int, wait: float = 5) -> bool:
    """True once `pid` no longer runs, waiting up to `wait` seconds."""
    deadline = time.monotonic() + wait
    while alive(pid):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)
    return True


FAKE_OPENCLAW = """#!{python}
import json, os, sys
argv = sys.argv[1:]
record = {{"argv": argv, "stdin": sys.stdin.read(), "home": os.environ.get("OPENCLAW_HOME"),
          "state": os.environ.get("OPENCLAW_STATE_DIR"), "config": os.environ.get("OPENCLAW_CONFIG_PATH")}}
with open({log!r}, "a") as f:
    f.write(json.dumps(record) + "\\n")
sid = argv[argv.index("--session-id") + 1]
print(json.dumps({{"payloads": [{{"text": "done", "mediaUrl": None}}], "meta": {{"agentMeta": {{"sessionId": sid}}}}}}))
"""


async def openclaw_dispatch_flow(root: Path) -> None:
    home, bin_dir, calls, oc_home = root / "data", root / "bin", root / "openclaw-calls.jsonl", root / "oc"
    home.mkdir()
    bin_dir.mkdir()
    (home / "team.json").write_text(json.dumps({"agents": {"boss": {"role": "chief"}, "coder": {"role": "worker"}}}))
    fake = bin_dir / "openclaw"
    fake.write_text(FAKE_OPENCLAW.format(python=sys.executable, log=str(calls)))
    fake.chmod(0o755)
    env = {**os.environ, "CONCLAVE_HOME": str(home), "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}
    base = [sys.executable, str(SERVER), "dispatch", "--agent", "coder", "--client", "openclaw",
            "--model", "openrouter/m:free"]
    args = [*base, "--client-home", str(oc_home), "--once"]
    for extra, label, reason in (
        (["--client-home", "a", "--hermes-home", "b"], "both homes", "not allowed with argument --client-home"),
        (["--hermes-home", "b"], "--hermes-home with openclaw", "--hermes-home is for --client hermes only"),
    ):
        ran = subprocess.run([*base, *extra, "--once"], capture_output=True, text=True, timeout=20, env=env)
        check(f"dispatch refuses {label}", ran.returncode != 0 and reason in ran.stderr, ran.stderr[-500:])
    async with AsyncExitStack() as stack:
        boss = await connect(stack, str(home), "boss")
        ok, job = await call(boss, "delegate_task", from_agent_id="boss", target_agent_id="coder",
                             task_description="write the parser")
        check("openclaw dispatch: job delegated to the worker", ok, job)
        ran = subprocess.run(args, capture_output=True, text=True, timeout=60, env=env)
        check("openclaw dispatch --once runs the client once and exits 0", ran.returncode == 0, ran.stderr[-2000:])
        first = json.loads(calls.read_text().splitlines()[0])
        sid = first["argv"][first["argv"].index("--session-id") + 1]
        check("openclaw dispatch starts a session with an id it chose, events and bootstrap on stdin",
              first["argv"][:3] == ["agent", "--local", "--session-id"] and sid.startswith("conclave-")
              and "write the parser" in first["stdin"] and "You are coder" in first["stdin"], first)
        check("openclaw dispatch isolates the client in its home",
              (first["home"], first["state"], first["config"])
              == (str(oc_home), str(oc_home / "state"), str(oc_home / "state" / "openclaw.json")), first)
        saved = json.loads((home / "dispatch" / "coder.json").read_text())
        check("openclaw dispatch saves the session id", saved == {"client": "openclaw", "session_id": sid}, saved)
        await call(boss, "send_message", from_agent_id="boss", target_agent_id="coder",
                   message_type="question", content="status of the parser?")
        ran = subprocess.run(args, capture_output=True, text=True, timeout=60, env=env)
        lines = calls.read_text().splitlines()
        second = json.loads(lines[-1])
        check("openclaw dispatch resumes the saved session without the bootstrap",
              ran.returncode == 0 and len(lines) == 2 and second["argv"][2:4] == ["--session-id", sid]
              and "status of the parser?" in second["stdin"] and "You are coder" not in second["stdin"], lines)


async def main() -> None:
    root = Path(tempfile.mkdtemp(prefix="conclave-verify-"))
    homes = [str(root / n) for n in ("three", "two", "bad")]
    (root / "init").mkdir()
    init_flow(root / "init")
    plugin_guard()
    plugin_timeout()
    for h in homes:
        Path(h).mkdir()
    (root / "progress").mkdir()
    await progress_flow(str(root / "progress"))
    await three_agent_flow(homes[0])
    await two_agent_flow(homes[1])
    bad_team(homes[2])
    (root / "dispatch").mkdir()
    await dispatch_flow(root / "dispatch")
    (root / "openclaw").mkdir()
    await openclaw_dispatch_flow(root / "openclaw")
    log = (Path(homes[0]) / "conclave.log").read_text().splitlines()
    check("structured JSON log written", len(log) > 40 and all(json.loads(line)["level"] for line in log), len(log))
    print(f"\nAll checks passed. Data folders in {root}")


asyncio.run(main())
