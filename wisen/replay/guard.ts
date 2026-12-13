// The Pi side of the seal (wisen/replay/hook.py is the Claude Code side; this is the kitchen kit's
// `replay-guard.ts`, made generic). Pi loads it with `-e` for a replay run:
//   - the system prompt is the one the session recorded (REPLAY_SYSTEM), whichever arm the run is in;
//   - every bash call runs through `python3 -m wisen.replay.exec` (no network, writes only to the run folder);
//   - write and edit stay inside the run folder, and the project's real path maps to the run's copy;
//   - the places that hold the owner's later sessions, the real project and the run's login are refused;
//   - a tool-call cap ends a runaway loop;
//   - whatever fails in here blocks the call: the guard never falls open.
import { isToolCallEventType, type ExtensionAPI } from "@earendil-works/pi-coding-agent";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";

const env = (k: string) => process.env[k] ?? "";
const CASE = env("REPLAY_CASE");
const RUN = env("REPLAY_RUN");
const ORIG = env("REPLAY_ORIG");
const WORLD = env("REPLAY_WORLD");
const PYPREFIX = env("REPLAY_PYPREFIX");   // `env PYTHONPATH=… python -P -m`: the agent's folder is off the import path
const CAP = Number(env("REPLAY_CAP") || "60");
const SYSTEM = fs.readFileSync(env("REPLAY_SYSTEM"), "utf8");
let calls = 0;

// The real path of a file that may not exist yet: its folder's real path, then its name.
const real = (p: string): string => {
  const abs = path.resolve(p.startsWith("~") ? path.join(os.homedir(), p.slice(1)) : p);
  try {
    return fs.realpathSync(abs);
  } catch {
    return path.join(real(path.dirname(abs)), path.basename(abs));
  }
};
const under = (p: string, folder: string) => p === folder || p.startsWith(folder + path.sep);
const RUN_REAL = real(RUN);
const LOGIN = path.join(RUN_REAL, "config");
const DENY = env("REPLAY_DENY").split(":").filter(Boolean).map(real);
const q = (x: string) => `'${x.replace(/'/g, `'\\''`)}'`;
const HARNESS_FILES = /\/\.claude\/settings[^/]*$|\/\.mcp\.json$|\/\.git\/hooks\//;
const SEARCHES = ["grep", "find", "ls"];   // they read a whole tree: a folder above a denied one would show it
const mapPath = (p: string) => (ORIG && under(p, ORIG) ? WORLD + p.slice(ORIG.length) : p);

export default function (pi: ExtensionAPI) {
  pi.on("before_agent_start", async () => ({ systemPrompt: SYSTEM }));
  pi.on("tool_call", async (event) => {
    try {
      calls += 1;
      if (calls > CAP) return { block: true, reason: "replay tool-call cap reached", terminate: true };
      if (isToolCallEventType("bash", event)) {
        const b64 = Buffer.from(event.input.command, "utf8").toString("base64");
        event.input.command = `${PYPREFIX} wisen.replay.exec ${q(CASE)} ${q(RUN)} ${b64}`;
        return;
      }
      const input = event.input as any;
      if (typeof input?.path === "string") {
        input.path = mapPath(input.path);
        const resolved = real(input.path);
        const write = isToolCallEventType("write", event) || isToolCallEventType("edit", event);
        if (write && (!under(resolved, RUN_REAL) || HARNESS_FILES.test(resolved))) {
          return { block: true, reason: "a replay may write only inside its run folder, and not the harness's own files" };
        }
        if (SEARCHES.includes(event.toolName) && DENY.some((d) => under(d, resolved))) {
          return { block: true, reason: "not available in replay" };
        }
        if (under(resolved, LOGIN) || (!under(resolved, RUN_REAL) && DENY.some((d) => under(resolved, d)))) {
          return { block: true, reason: "not available in replay" };
        }
      }
    } catch {
      return { block: true, reason: "the replay guard failed" };
    }
  });
}
