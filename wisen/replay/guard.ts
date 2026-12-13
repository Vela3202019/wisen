// The Pi side of the seal (wisen/replay/hook.py is the Claude Code side; this is the kitchen kit's
// `replay-guard.ts`, made generic). Pi loads it with `-e` for a replay run:
//   - the system prompt is the one the session recorded (REPLAY_SYSTEM), whichever arm the run is in;
//   - every bash call runs through `python3 -m wisen.replay.exec` (no network, writes only to the run folder);
//   - write and edit stay inside the run folder, and the project's real path maps to the run's copy;
//   - a tool-call cap ends a runaway loop.
import { isToolCallEventType, type ExtensionAPI } from "@earendil-works/pi-coding-agent";
import * as fs from "node:fs";
import * as path from "node:path";

const env = (k: string) => process.env[k] ?? "";
const CASE = env("REPLAY_CASE");
const RUN = env("REPLAY_RUN");
const ORIG = env("REPLAY_ORIG");
const WORLD = env("REPLAY_WORLD");
const PY = env("REPLAY_PY") || "python3";
const CAP = Number(env("REPLAY_CAP") || "60");
const DENY = env("REPLAY_DENY").split(":").filter(Boolean);
const SYSTEM = fs.readFileSync(env("REPLAY_SYSTEM"), "utf8");
let calls = 0;

const mapPath = (p: string) => (ORIG && p.startsWith(ORIG) ? WORLD + p.slice(ORIG.length) : p);

export default function (pi: ExtensionAPI) {
  pi.on("before_agent_start", async () => ({ systemPrompt: SYSTEM }));
  pi.on("tool_call", async (event) => {
    calls += 1;
    if (calls > CAP) return { block: true, reason: "replay tool-call cap reached", terminate: true };
    if (isToolCallEventType("bash", event)) {
      const b64 = Buffer.from(event.input.command, "utf8").toString("base64");
      event.input.command = `${PY} -m wisen.replay.exec ${CASE} ${RUN} ${b64}`;
      return;
    }
    const input = event.input as any;
    if (typeof input?.path === "string") {
      input.path = mapPath(input.path);
      const resolved = path.resolve(input.path);
      const write = isToolCallEventType("write", event) || isToolCallEventType("edit", event);
      if (write && !resolved.startsWith(path.resolve(RUN) + path.sep)) {
        return { block: true, reason: "a replay may write only inside its run folder" };
      }
      if (DENY.some((d) => resolved === d || resolved.startsWith(d + path.sep))) {
        return { block: true, reason: "not available in replay" };
      }
    }
  });
}
