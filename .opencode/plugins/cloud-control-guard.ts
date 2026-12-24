import { Plugin } from "@opencode/plugin"
import { appendFileSync, existsSync, mkdirSync, readFileSync } from "node:fs"
import { join } from "node:path"

// Cloud Control guard plugin (pilot-owned).
// Blocks outgoing model requests when a run is STOPped/PAUSEd or when the
// cloud attempt cap is reached. Counts cloud provider requests in a local
// JSONL file without recording prompts or content. Never throws outside hooks.
function readCap(path: string): number {
  try {
    const n = Number(readFileSync(path, "utf8").trim())
    return Number.isFinite(n) ? Math.max(0, Math.floor(n)) : 0
  } catch {
    return 0
  }
}

function lineCount(path: string): number {
  try {
    return readFileSync(path, "utf8").split("\n").filter((x) => x.length > 0).length
  } catch {
    return 0
  }
}

export default Plugin.define({
  id: "cloud-control-guard",
  async setup(ctx: any) {
    const runDir = process.env.CLOUD_CONTROL_RUN_DIR
    if (!runDir) return () => {}
    const role = process.env.CLOUD_CONTROL_SESSION_ROLE || "unknown"
    const budgetDir = join(runDir, "budget")
    try {
      mkdirSync(budgetDir, { recursive: true, mode: 0o700 })
    } catch {}

    const guard = (hookName: string, event: any) => {
      const stop = existsSync(join(runDir, "STOP"))
      const pause = existsSync(join(runDir, "PAUSE"))
      if (stop || pause) {
        throw new Error(
          `cloud-control-guard: run ${stop ? "stopped" : "paused"}; no further model requests allowed`,
        )
      }
      if (role === "cloud") {
        const capPath = join(budgetDir, "cloud_attempt_cap")
        const counter = join(budgetDir, "cloud_attempts.jsonl")
        const count = lineCount(counter)
        if (existsSync(capPath) && count >= readCap(capPath)) {
          throw new Error("cloud-control-guard: cloud attempt cap reached; run paused for approval")
        }
        try {
          appendFileSync(
            counter,
            JSON.stringify({
              ts: new Date().toISOString(),
              hook: hookName,
              kind: event?.kind || "unknown",
              session_id: event?.sessionID || null,
              agent: event?.agent || null,
              provider: event?.model?.providerID || null,
              model: event?.model?.id || null,
            }) + "\n",
            { mode: 0o600 },
          )
        } catch {}
      }
    }

    try {
      if (ctx?.session?.hook) {
        try {
          await ctx.session.hook("http.request", (event: any) =>
            guard("http.request", event),
          )
        } catch {}
        try {
          await ctx.session.hook("experimental.ws.handshake", (event: any) =>
            guard("experimental.ws.handshake", event),
          )
        } catch {}
      }
    } catch {}
    return () => {}
  },
})
