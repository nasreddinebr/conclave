import type { Plugin } from "@opencode-ai/plugin"
import type { Part } from "@opencode-ai/sdk"
import { relative, resolve, basename, isAbsolute } from "node:path"

// Wakes this OpenCode session whenever Conclave has events for CONCLAVE_AGENT_ID.
// All waiting logic lives in `conclave wait`; this file only glues it to the session.
export const Conclave: Plugin = async ({ client, directory }) => {
  const agent = process.env.CONCLAVE_AGENT_ID
  type Variant = "info" | "success" | "warning" | "error"
  const log = (level: "debug" | "info" | "warn" | "error", message: string) =>
    client.app.log({ body: { service: "conclave", level, message } }).catch(() => {})
  const notify = (variant: Variant, message: string, duration = 8000) => {
    const level = variant === "success" ? "info" : variant === "warning" ? "warn" : variant
    client.app.log({ body: { service: "conclave", level, message } }).catch(() => {})
    client.tui.showToast({ body: { title: "Conclave", message, variant, duration } }).catch(() => {})
  }

  if (!agent) {
    let warned = false
    return {
      event: async () => {
        if (warned) return
        warned = true
        notify(
          "warning",
          "CONCLAVE_AGENT_ID is not set: this session will not be woken up. Quit and restart with CONCLAVE_AGENT_ID=<name> opencode",
          30000,
        )
      },
    }
  }

  // `conclave init` writes these into opencode.json; environment variables override them.
  const configured = await readConclaveConfig(directory)
  const python = process.env.CONCLAVE_PYTHON ?? configured.python
  const server = process.env.CONCLAVE_SERVER ?? configured.server
  const home = process.env.CONCLAVE_HOME ?? configured.home
  if (!python || !server || !home) {
    notify("error", `No "conclave" entry in ${directory}/opencode.json. Run: conclave init --client opencode --agent ${agent}`, 30000)
    return {}
  }
  const env = { ...process.env, CONCLAVE_HOME: home }

  let waiting = false
  let announced = false

  const listen = async (sessionID: string) => {
    waiting = true
    if (!announced) {
      announced = true
      notify("info", `Listening as ${agent}`)
    }
    try {
      const proc = Bun.spawn([python, server, "wait", "--agent", agent, "--format", "prompt", "--parent", String(process.pid)], {
        env,
        stdout: "pipe",
        stderr: "pipe",
      })
      const [text, errors, code] = await Promise.all([
        new Response(proc.stdout).text(),
        new Response(proc.stderr).text(),
        proc.exited,
      ])
      if (code === 0) {
        await client.session.promptAsync({ path: { id: sessionID }, body: { parts: [{ type: "text", text }] } })
      } else if (code === 3) {
        announced = false
        notify("info", `${agent} stopped listening: idle timeout. Send any message to resume.`)
      } else {
        notify("error", `conclave wait exited ${code}: ${errors.trim().split("\n").pop()}`, 30000)
      }
    } catch (err) {
      notify("error", `conclave wait could not start: ${err}`, 30000)
    } finally {
      waiting = false
    }
  }

  // End the agent's turn for real (sleep), then listen for its next events.
  const sleepThenListen = async (sessionID: string) => {
    try {
      const res = await client.session.abort({ path: { id: sessionID } })
      log("info", `put ${agent} to sleep: abort ${res.error ? "failed " + JSON.stringify(res.error) : "ok"}`)
    } catch (err) {
      notify("error", `could not put ${agent} to sleep: ${err}`, 30000)
    }
    if (!waiting) void listen(sessionID)
  }

  // OpenCode cuts an MCP call that runs too long and reports an error instead of the answer: treat it as idle.
  // Each part is handled once, so a repeated update cannot abort a turn that started after the wake-up. The key is
  // OpenCode's own part id: the call id comes from the model provider.
  const timedOutParts = new Set<string>()
  const onPartUpdated = async (part: Part) => {
    if (part.type !== "tool" || !part.tool.endsWith("wait_for_work") || timedOutParts.has(part.id)) return
    if (part.state.status !== "error" || !/timed out/i.test(part.state.error)) return
    timedOutParts.add(part.id)
    log("info", `${part.tool} timed out (${part.state.error}): treating it as idle`)
    await sleepThenListen(part.sessionID)
  }

  return {
    // Reports go through write_shared_workspace, never the client's own file tools (same rule as `conclave guard`).
    "tool.execute.before": async (input, output) => {
      if (!WRITE_TOOLS.has(input.tool)) return
      for (const target of writtenPaths(output.args)) {
        const reason = guardReason(resolve(directory, target), resolve(home))
        if (reason) {
          log("warn", `blocked ${input.tool} on ${target}`)
          throw new Error(reason)
        }
      }
    },
    event: async ({ event }) => {
      if (event.type === "message.part.updated") return onPartUpdated(event.properties.part)
      if (event.type !== "session.idle" || waiting) return
      const sessionID = event.properties.sessionID
      const session = await client.session.get({ path: { id: sessionID } })
      if (session.data?.parentID) return
      void listen(sessionID)
    },
    // wait_for_work answering "idle" means the agent has nothing to do: end its turn for real (sleep), then listen.
    "tool.execute.after": async (input, output) => {
      if (!input.tool.endsWith("wait_for_work")) return
      const idle = isIdle(output)
      log("info", `after ${input.tool}: idle=${idle} output=${describe(output)}`)
      if (!idle) return
      await sleepThenListen(input.sessionID)
    },
  }
}

const WRITE_TOOLS = new Set(["write", "edit", "multiedit", "patch", "apply_patch"])

function writtenPaths(args: any): string[] {
  const paths = typeof args?.filePath === "string" ? [args.filePath] : []
  if (typeof args?.patchText === "string") {
    for (const m of args.patchText.matchAll(/^\*\*\* (?:Add|Update|Delete) File: (.+)$/gm)) paths.push(m[1].trim())
  }
  return paths
}

function guardReason(path: string, home: string): string | null {
  const inside = relative(home, path)
  if (inside === "" || (!inside.startsWith("..") && !isAbsolute(inside))) {
    return `${path} is Conclave's data, written only by the server.`
  }
  if (/^workspace_[a-z][a-z0-9_-]{0,31}\.md$/.test(basename(path))) {
    return `Do not write ${basename(path)} with a file tool. Call the conclave tool write_shared_workspace instead.`
  }
  return null
}

function describe(value: unknown): string {
  const text = typeof value === "string" ? value : JSON.stringify(value)
  return `${typeof value}:${(text ?? "").slice(0, 160).replace(/\s+/g, " ")}`
}

async function readConclaveConfig(directory: string): Promise<{ python?: string; server?: string; home?: string }> {
  try {
    const entry = (await Bun.file(`${directory}/opencode.json`).json())?.mcp?.conclave
    return { python: entry?.command?.[0], server: entry?.command?.[1], home: entry?.environment?.CONCLAVE_HOME }
  } catch {
    return {}
  }
}

// The tool result reaches plugins in different shapes depending on the OpenCode version: accept any of them.
function isIdle(output: unknown): boolean {
  const text = typeof output === "string" ? output : JSON.stringify(output) ?? ""
  return /\\?"status\\?"\s*:\s*\\?"idle/.test(text)
}
