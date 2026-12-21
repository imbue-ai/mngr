// mngr lifecycle extension for the pi coding agent.
//
// pi exposes no shell-hook mechanism (the surface claude/agy use): its only
// lifecycle-event surface is the TypeScript extension API. mngr provisions this
// single extension and loads it with `pi -e <path>` (see plugin.py's
// assemble_command). It is the pi analogue of mngr_antigravity's hook scripts,
// collapsed into one in-process module, and it does these jobs:
//
//   1. Readiness sentinel. On `session_start` (which fires at TUI startup,
//      before any prompt and even with no model configured) it writes
//      `$MNGR_AGENT_STATE_DIR/pi_session_started`. The plugin waits on that file
//      to know the agent can accept its first message -- more robust than
//      scraping a banner string out of the pane.
//
//   2. The RUNNING/WAITING marker. mngr's BaseAgent reports RUNNING iff
//      `$MNGR_AGENT_STATE_DIR/active` exists while the pi process is alive (see
//      determine_lifecycle_state). pi maintains no such file, so this extension
//      touches it on `agent_start` and removes it on `agent_settled`, which pi
//      0.80.4+ fires once a run has settled, after any retry of a failed model
//      call. On older pi, or when the version cannot be read, it removes it on
//      `agent_end`, which pi fires before those retries, so a retrying agent
//      reads WAITING between attempts. No child/root gating is needed: pi has no
//      in-process subagent/Task tool, so only one agent loop ever runs per
//      process, and only the mngr-launched pi runs this extension (loaded via
//      the explicit `-e` flag, not auto-discovery) -- a nested pi the agent
//      spawns with the bash tool (bare `pi`, no `-e`) never executes these
//      handlers and never touches the marker.
//
//   3. Transcript emission. On `message_end` it appends the raw pi message to
//      `$MNGR_AGENT_STATE_DIR/logs/<type>_transcript/events.jsonl` and, when
//      `MNGR_PI_EMIT_COMMON_TRANSCRIPT=1`, an ATIF-shaped record to mngr's
//      agent-agnostic stream at
//      `$MNGR_AGENT_STATE_DIR/events/<type>/common_transcript/events.jsonl`,
//      which `mngr transcript` reads: a `header` line when the file is created,
//      then `step` and `observation` records at full fidelity (complete tool
//      arguments, untruncated outputs, thinking as `reasoning_content`). See
//      specs/atif-transcript-alignment/spec.md. Emitting straight from the
//      structured events avoids re-parsing pi's tree-structured session JSONL.
//
//   4. Model/effort state. pi carries no static per-agent model config file (its
//      model comes from launch args / pi settings, its effort from the thinking
//      level), so the chat model bar cannot read the selection off disk. Instead
//      this extension writes the harness-uniform
//      `$MNGR_AGENT_STATE_DIR/model_state.json`
//      (`{model: "provider/id", effort, fast}` -- the schema every harness's
//      writer emits; see docs/system/blueprint/live-model-state/ in the
//      workspace template) from the pi-resolved values: on `session_start`
//      (which fires at TUI startup, before the first prompt, so the pre-turn-1
//      selection is available immediately) and again on `model_select` /
//      `thinking_level_select` as the user switches. The system interface reads
//      this file for the model bar.
//
//   5. Reply draft. pi records an assistant message only on `message_end`, while
//      its TUI shows the reply as it streams. On `message_update` this extension
//      writes the text of the assistant message being streamed so far to
//      `$MNGR_AGENT_STATE_DIR/pi_reply_draft`, which the Imbue Studio chat shows
//      until the finished message reaches the session file. pi turns every
//      provider's stream into the same `message_update` events, so this works for
//      any model pi runs. The finished text stays there until the next message
//      replaces it or `agent_end` removes it.
//
//   6. Turn end. On `agent_settled` (pi 1.1.0+) it writes
//      `$MNGR_AGENT_STATE_DIR/turn_end` before removing `active`, and
//      `agent_start` removes it.
//
//   7. Session title. It writes the session name pi shows the user (set with `--name`,
//      `/name` or `pi.setSessionName()`) to SESSION_TITLE_DIR_NAME/SESSION_TITLE_NAME
//      under `$MNGR_AGENT_STATE_DIR` on `session_start`, `session_switch` and
//      `session_info_changed` (pi 0.80.3+). A blank or unchanged name writes
//      nothing, and the file is never removed.
//
// Design rules:
//   * Every handler body is wrapped so a bug here can never disrupt pi's loop.
//   * All filesystem work is synchronous (node's *Sync calls), so ordering is
//     deterministic within pi's single-threaded event loop -- no interleaved
//     appends, no async races on the marker.
//   * No static imports from the pi package or any other dependency: the file is
//     provisioned standalone and must load under jiti regardless of where pi
//     itself is installed (npm, brew, bundled binary). pi's VERSION is read with
//     a dynamic import that falls back to "". Event/message shapes are declared
//     locally as the minimal structural types we read.

import { createHash } from "node:crypto";
import { appendFileSync, existsSync, mkdirSync, readFileSync, renameSync, rmSync, writeFileSync } from "node:fs";
import { basename, dirname, join } from "node:path";

// Minimal structural types for the bits of pi we read. These mirror pi's public
// AgentMessage / event shapes (see pi docs/session.md) but are declared locally
// to avoid a build-time dependency on the pi package.

interface TextBlock {
  type: "text";
  text: string;
}
interface ToolCallBlock {
  type: "toolCall";
  id: string;
  name: string;
  arguments: unknown;
}
type ContentBlock = TextBlock | ToolCallBlock | { type: string; [key: string]: unknown };

interface PiUsage {
  input?: number;
  output?: number;
  cacheRead?: number;
  cacheWrite?: number;
  // pi computes per-message cost client-side; `total` is the message's USD cost
  // (verified live -- input/output/cacheRead/cacheWrite + total). Used by the
  // usage writer below; authoritative over any token-derived estimate.
  cost?: { total?: number };
}
interface UserMessage {
  role: "user";
  content: string | ContentBlock[];
  timestamp?: number;
}
interface AssistantMessage {
  role: "assistant";
  content: ContentBlock[];
  model?: string;
  provider?: string;
  usage?: PiUsage;
  stopReason?: string;
  timestamp?: number;
}
interface ToolResultMessage {
  role: "toolResult";
  toolCallId: string;
  toolName: string;
  content: string | ContentBlock[];
  isError?: boolean;
  timestamp?: number;
}
type AgentMessage =
  | UserMessage
  | AssistantMessage
  | ToolResultMessage
  | { role: string; timestamp?: number; [key: string]: unknown };

interface MessageEndEvent {
  message: AgentMessage;
}
// The message as streamed so far (pi also passes the provider event it came from,
// which the draft does not need).
interface MessageUpdateEvent {
  message: AgentMessage;
}

interface SessionManager {
  getSessionFile?: () => string | undefined;
  // The session's display name, or undefined when it has none.
  getSessionName?: () => string | undefined;
}
// pi's notice that the session's display name changed; `name` is undefined when cleared.
interface SessionInfoChangedEvent {
  name?: string;
}
interface PiModel {
  provider?: string;
  id?: string;
}
// pi's model registry, the synchronous facade pi exposes to extensions on the ctx.
// ``find`` resolves a provider + model id to pi's own Model object (the object
// ``setModel`` wants); ``hasConfiguredAuth`` reports whether that model's provider is
// authenticated. Optional so a stub/fake ctx (the test harness) still type-checks.
interface ModelRegistry {
  find?: (provider: string, modelId: string) => PiModel | undefined;
  hasConfiguredAuth?: (model: PiModel) => boolean;
}

// Minimal structural view of pi's editor (composer) accessors, exposed on ctx.ui.
// Used by the atomic shoulder-tap: on abort pi drains its parked steers INTO the
// editor, so we read them back and restore any pre-existing draft. Optional so the
// test's fake ctx still type-checks; every use is guarded on presence.
interface ExtensionUi {
  getEditorText?: () => string;
  setEditorText?: (text: string) => void;
}

interface ExtensionContext {
  sessionManager?: SessionManager;
  // Active model and its current effective thinking level (pi's effort axis). pi
  // passes these on the ctx to every handler; read to record the live model/effort
  // for the chat model bar.
  model?: PiModel;
  thinkingLevel?: string;
  // pi's model registry (see above); used to resolve a control-file switch's
  // "provider/model" slug into the Model object ``pi.setModel`` requires.
  modelRegistry?: ModelRegistry;
  // Whether the agent is idle (not streaming). Used to gate the atomic shoulder-tap
  // (only interrupt a running turn) and to know when it is safe to resubmit.
  isIdle?: () => boolean;
  // Abort the current agent operation. In interactive mode (how mngr runs pi) this
  // routes to pi's own handler, which drains the parked steers into the editor and
  // stops the model stream -- both synchronously.
  abort?: () => void;
  // Editor (composer) accessors; see ExtensionUi.
  ui?: ExtensionUi;
  // Compaction entry point exposed by pi's extension context.
  compact?: (options?: {
    customInstructions?: string;
    onComplete?: (result: unknown) => void;
    onError?: (error: Error) => void;
  }) => void;
  // Context token usage accessor exposed by pi's extension context.
  getContextUsage?: () => {
    tokens: number | null;
    contextWindow: number;
    percent: number | null;
  } | undefined;
}

// pi's ExtensionAPI -- `on`, `sendUserMessage` (input injection without tmux
// keystrokes), and the native model/effort setters `setModel` / `setThinkingLevel`.
// All but `on` are optional so a stub/fake `pi` (the test harness) still type-checks;
// each caller guards on presence. `setModel` returns false when the provider is unauthed.
interface PiApi {
  on: (event: string, handler: (event: any, ctx: ExtensionContext) => void | Promise<void>) => void;
  sendUserMessage?: (content: string, options?: { deliverAs?: "steer" | "followUp" }) => void | Promise<void>;
  setModel?: (model: PiModel) => Promise<boolean> | boolean;
  setThinkingLevel?: (level: string) => void;
}

// Constants kept in sync with plugin.py / base_agent.py.

const ACTIVE_MARKER_NAME = "active";
const SESSION_STARTED_SENTINEL_NAME = "pi_session_started";
const SESSION_FILE_NAME = "pi_session_file";
// The live model state in the harness-uniform schema ({model, effort, fast}),
// written for the chat model bar to read before turn 1 and across switches.
// Kept in sync with the shared reader on the system-interface side
// (harnesses/model.py).
const MODEL_STATE_NAME = "model_state.json";
// The text of the assistant message being streamed, for the chat to show before
// message_end records it. Kept in sync with the pi watcher in the workspace
// template (harnesses/pi_coding/watcher.py).
const REPLY_DRAFT_NAME = "pi_reply_draft";
// How the last turn ended; kept in sync with TURN_END_FILE_NAME in imbue/mngr/hosts/background_tasks.py.
const TURN_END_NAME = "turn_end";
// The session name; kept in sync with SESSION_TITLE_RELATIVE_PATH in imbue/mngr/hosts/background_tasks.py.
const SESSION_TITLE_DIR_NAME = "status";
const SESSION_TITLE_NAME = "session_title";
// message_update fires per token; the draft is rewritten at most this often
// while a message streams (message_end always writes the finished text).
const REPLY_DRAFT_MIN_WRITE_INTERVAL_MS = 100;
// mngr appends one JSON-encoded message string per line here; we inject each new
// line into the live session via pi.sendUserMessage (no tmux keystrokes). Kept
// in sync with _INBOX_FILE_NAME in plugin.py.
const INBOX_NAME = "pi_inbox";
// Where prior-generation inbox lines are archived at load (raw history preserved
// verbatim), so `pi_inbox` itself only ever holds current-generation lines. The
// Imbue Studio queue mirror replays `pi_inbox` from zero and relies on this scoping.
const INBOX_HISTORY_NAME = "pi_inbox_history";
const INBOX_POLL_MS = 200;
// How many consecutive drain ticks a flush/retract sentinel may be deferred waiting for
// injected steers to park (pendingInjections to drain) before it is consumed anyway:
// 10 ticks at the 200ms cadence is ~2s -- the same bound as the dwt stop path's message-lock
// wait (STOP_LOCK_WAIT_SECONDS = 2.0) and far above a normal park (sub-second). The bound
// keeps stop-wins (U2): a send whose promise never settles must not defer the abort forever
// (an unstoppable turn). Proceeding past the bound means a still-un-parked steer can escape
// the flush/retract and commit as a visible duplicate -- the class the queue-sweep series
// already accepts -- which is strictly better than a stop that never lands.
const SENTINEL_SETTLE_MAX_TICKS = 10;
// Atomic shoulder-tap control records. Imbue Studio appends one JSON OBJECT line to pi_inbox
// (a normal message is a JSON *string*, so the two never collide). Because it rides the
// same ordered append-only inbox, every message queued before it has already been injected
// by the time we see it. There are two sentinels, one distinct key each -- a separate key,
// not a field on one, so an old extension treats the unknown key as inert rather than
// mistaking a retract for a flush and double-sending. Kept in sync with the Imbue Studio pi
// endpoint (harnesses/pi_coding/inbox.py).
//   * Flush (shoulder tap): interrupt the running turn and RESUBMIT its parked steers as
//     one merged turn.
const INTERRUPT_KEY = "minds_interrupt";
//   * Retract (stop button): interrupt the running turn and DISCARD its parked steers --
//     Imbue Studio hands the queued messages back to the user's composer, so resubmitting them
//     here would double-deliver.
const RETRACT_KEY = "minds_interrupt_retract";
//   * Compaction request sentinel: trigger manual session compaction with optional instructions.
const COMPACTION_REQUEST_KEY = "mngr_compact";
// Single-slot switch mailbox: the chat model bar's resolver atomically
// OVERWRITES this file with one JSON intent ({model_id: "provider/model",
// thinking_level: "high"|null}) -- a newer pick replaces an unconsumed older
// one (buffer of size 1, last wins). We consume it (rename, apply, delete),
// so anything present at startup is by definition pending: a switch parked
// while the agent was stopped applies on the next start. Kept in sync with
// _CONTROL_NAME in the pi harness resolver (harnesses/pi_coding/model.py).
const CONTROL_NAME = "pi_control.json";
const CONTROL_POLL_MS = 200;

// The ATIF revision the emitted common-transcript records follow. Kept in sync with
// PINNED_ATIF_SCHEMA_VERSION in imbue/mngr/agents/common_transcript_records.py.
const ATIF_SCHEMA_VERSION = "ATIF-v1.7";

const IMAGE_PLACEHOLDER = "[image omitted]";

// Best-effort log to stderr only; pi treats extension stderr as diagnostic, not
// as agent input. Wrapped so logging itself can never throw.
function logDiagnostic(label: string, error: unknown): void {
  try {
    process.stderr.write(`[mngr_pi_lifecycle] ${label} failed: ${String(error)}\n`);
  } catch {
    // Give up silently -- nothing we can safely do here.
  }
}

function safe(label: string, fn: () => void): void {
  try {
    fn();
  } catch (error) {
    // Never let a lifecycle/transcript failure disrupt pi.
    logDiagnostic(label, error);
  }
}

// The running pi's version, e.g. `1.5.2`, or "" when it cannot be read.
async function readPiVersion(): Promise<string> {
  try {
    const piPackage = await import("@earendil-works/pi-coding-agent");
    return typeof piPackage.VERSION === "string" ? piPackage.VERSION : "";
  } catch {
    return "";
  }
}

// Whether a version such as `1.5.2` is at least `major.minor.patch`.
function isVersionAtLeast(version: string, major: number, minor: number, patch = 0): boolean {
  const match = /^(\d+)\.(\d+)\.(\d+)/.exec(version);
  if (match === null) {
    return false;
  }
  const parts = [Number(match[1]), Number(match[2]), Number(match[3])];
  const wanted = [major, minor, patch];
  const firstDifference = parts.findIndex((part, index) => part !== wanted[index]);
  return firstDifference === -1 || parts[firstDifference] > wanted[firstDifference];
}

// Encode text as a record value, e.g. `cloud session` as `cloud%20session`.
function encodeRecordValue(text: string): string {
  return encodeURIComponent(text).replace(/[!'()*]/g, (char) => `%${char.charCodeAt(0).toString(16).toUpperCase()}`);
}

function appendLine(filePath: string, line: string): void {
  mkdirSync(dirname(filePath), { recursive: true });
  appendFileSync(filePath, line + "\n");
}

function countLines(filePath: string): number {
  if (!existsSync(filePath)) {
    return 0;
  }
  const content = readFileSync(filePath, "utf-8");
  if (content.length === 0) {
    return 0;
  }
  // Trailing newline terminates the last record; splitting a non-empty,
  // newline-terminated file on "\n" yields one empty trailing element.
  const parts = content.split("\n");
  if (parts[parts.length - 1] === "") {
    parts.pop();
  }
  return parts.length;
}

function isoTimestamp(message: AgentMessage | { timestamp?: number }): string {
  const ms = typeof message?.timestamp === "number" ? message.timestamp : Date.now();
  return new Date(ms).toISOString();
}

// Text extraction. Images carry no text, so they become the placeholder the spec's
// fidelity rules prescribe rather than vanishing.
function textFromContent(content: string | ContentBlock[] | undefined): string {
  if (typeof content === "string") {
    return content;
  }
  if (!Array.isArray(content)) {
    return "";
  }
  return content
    .map((block) => {
      if (block == null) {
        return "";
      }
      const blockType = (block as ContentBlock).type;
      if (blockType === "text") {
        return (block as TextBlock).text;
      }
      return blockType === "image" ? IMAGE_PLACEHOLDER : "";
    })
    .join("");
}

// The agent's thinking, as ATIF `reasoning_content`: several blocks in one
// inference are joined with blank lines.
function reasoningFromContent(content: ContentBlock[] | undefined): string {
  if (!Array.isArray(content)) {
    return "";
  }
  const blocks: string[] = [];
  for (const block of content) {
    if (block != null && (block as ContentBlock).type === "thinking") {
      const thinking = (block as { thinking?: unknown }).thinking;
      if (typeof thinking === "string" && thinking) {
        blocks.push(thinking);
      }
    }
  }
  return blocks.join("\n\n");
}

// ATIF requires `arguments` to be a JSON object. A native value that is not one is
// preserved verbatim under `_raw` rather than dropped.
function argumentsObject(value: unknown): Record<string, unknown> {
  if (value === null || value === undefined) {
    return {};
  }
  if (typeof value === "object" && !Array.isArray(value)) {
    return value as Record<string, unknown>;
  }
  if (typeof value === "string") {
    // An absent or empty native payload means "no arguments", not a raw empty string.
    if (!value.trim()) {
      return {};
    }
    try {
      const parsed: unknown = JSON.parse(value);
      if (parsed !== null && typeof parsed === "object" && !Array.isArray(parsed)) {
        return parsed as Record<string, unknown>;
      }
    } catch {
      // not JSON; fall through to the _raw wrapper
    }
    return { _raw: value };
  }
  return { _raw: JSON.stringify(value) ?? String(value) };
}

// The ATIF tool calls of an assistant turn, each with its complete arguments object.
function toolCallsFromContent(content: ContentBlock[] | undefined): Array<Record<string, unknown>> {
  if (!Array.isArray(content)) {
    return [];
  }
  const calls: Array<Record<string, unknown>> = [];
  for (const block of content) {
    if (block != null && (block as ContentBlock).type === "toolCall") {
      const call = block as ToolCallBlock;
      calls.push({
        tool_call_id: call.id,
        function_name: call.name,
        arguments: argumentsObject(call.arguments),
      });
    }
  }
  return calls;
}

// pi's per-message usage in ATIF `MetricsSchema` names, or null when the message
// reports none. ATIF's prompt_tokens is ALL input including cache hits and cache
// writes; cached_tokens is the cache-read subset. The cache-write count has no ATIF
// field, so it rides under metrics.extra.
function metricsFromUsage(usage: PiUsage | undefined): Record<string, unknown> | null {
  if (!usage) {
    return null;
  }
  const hasTokens =
    usage.input != null || usage.output != null || usage.cacheRead != null || usage.cacheWrite != null;
  const cost = usage.cost?.total;
  if (!hasTokens && typeof cost !== "number") {
    return null;
  }
  const cacheRead = usage.cacheRead ?? 0;
  const metrics: Record<string, unknown> = {};
  if (hasTokens) {
    metrics.prompt_tokens = (usage.input ?? 0) + cacheRead + (usage.cacheWrite ?? 0);
    metrics.completion_tokens = usage.output ?? 0;
    metrics.cached_tokens = cacheRead;
  }
  if (typeof cost === "number") {
    metrics.cost_usd = cost;
  }
  if (usage.cacheWrite != null) {
    metrics.extra = { cache_creation_input_tokens: usage.cacheWrite };
  }
  return metrics;
}

export default async function mngrPiLifecycle(pi: PiApi): Promise<void> {
  const stateDir = process.env.MNGR_AGENT_STATE_DIR;
  if (!stateDir) {
    // Not running under mngr; do nothing rather than scatter files.
    return;
  }

  const agentType = process.env.MNGR_PI_AGENT_TYPE || "pi-coding";
  const emitCommon = process.env.MNGR_PI_EMIT_COMMON_TRANSCRIPT === "1";
  const emitRaw = process.env.MNGR_PI_EMIT_RAW_TRANSCRIPT !== "0";

  const markerPath = join(stateDir, ACTIVE_MARKER_NAME);
  const sentinelPath = join(stateDir, SESSION_STARTED_SENTINEL_NAME);
  const sessionFilePath = join(stateDir, SESSION_FILE_NAME);
  const modelStatePath = join(stateDir, MODEL_STATE_NAME);
  const replyDraftPath = join(stateDir, REPLY_DRAFT_NAME);
  const turnEndPath = join(stateDir, TURN_END_NAME);
  const sessionTitleDir = join(stateDir, SESSION_TITLE_DIR_NAME);
  const sessionTitlePath = join(sessionTitleDir, SESSION_TITLE_NAME);
  const rawPath = join(stateDir, "logs", `${agentType}_transcript`, "events.jsonl");
  const commonPath = join(stateDir, "events", agentType, "common_transcript", "events.jsonl");
  const commonEmitter = `${agentType}/common_transcript`;

  // Usage events (per-message cost/tokens for `mngr usage`). Written only when
  // mngr_pi_coding_usage provisioned its gate marker -- that package ships the
  // reader claiming the "pi-coding" source, so emitting without it would let
  // `mngr usage` mis-aggregate pi's per-message events. The source is the fixed
  // harness id "pi-coding" (not agentType), so usage from any pi subtype lumps
  // together. Kept in sync with mngr_pi_coding_usage's USAGE_GATE_FILENAME /
  // USAGE_SOURCE_NAME.
  const emitUsage = existsSync(join(stateDir, "pi_emit_usage"));
  const usagePath = join(stateDir, "events", "pi-coding", "usage", "events.jsonl");

  // Event ids hash the message's own timestamp and content: unique per event
  // globally (analytics dedupes transcripts fleet-wide by event id), and stable
  // for the single moment each message is appended -- so a `--continue` restart,
  // which reuses the session id but only fires message_end for *new* messages,
  // cannot collide with the ids written before it.
  const makeEventId = (prefix: string, item: AgentMessage | { timestamp?: number; content?: unknown; summary?: string }): string => {
    const rawContent = (item as { content?: unknown; summary?: string }).content ?? (item as { summary?: string }).summary ?? "";
    const contentText = typeof rawContent === "string" ? rawContent : JSON.stringify(rawContent);
    const digest = createHash("sha256")
      .update(`${isoTimestamp(item as AgentMessage)}:${contentText.slice(0, 1024)}`)
      .digest("hex")
      .slice(0, 32);
    return `${prefix}-${digest}`;
  };

  // The stream's first line is the header, so a non-empty file already has one.
  let commonLineCount = emitCommon ? countLines(commonPath) : 0;

  // Write the header on file creation. pi appends incrementally (unlike opencode,
  // which rewrites the whole stream), so this fires once in the life of the file:
  // a restart finds a non-empty file and leaves the existing header alone.
  const ensureCommonHeader = (): void => {
    if (commonLineCount > 0) {
      return;
    }
    appendLine(commonPath, JSON.stringify(commonHeaderRecord(commonEmitter, basename(stateDir))));
    commonLineCount = 1;
  };

  // Record this (main) agent's session file so the plugin can resume it
  // explicitly with `pi --session <file>` -- more robust than `--continue`,
  // whose "most recent session for this cwd" can be a session a nested pi (run
  // by the bash tool) created in the same per-agent dir. Only the mngr-launched
  // pi loads this extension (via `-e`), so a nested pi never overwrites this.
  // Updated on /new and /resume (session_switch) so it always names the live
  // session. In-memory sessions (`--no-session`) have no file; leave it as is.
  const recordSessionFile = (ctx: ExtensionContext): void => {
    const file = (() => {
      try {
        return ctx.sessionManager?.getSessionFile?.() ?? "";
      } catch {
        return "";
      }
    })();
    if (file) {
      writeFileSync(sessionFilePath, file);
    }
  };

  // Record the live model + thinking level (pi's effort axis) for the chat model
  // bar, in the harness-uniform schema: {model: "provider/id", effort, fast}.
  // Called on session_start -- which fires at TUI startup, before the first
  // prompt -- so the pre-turn-1 selection is available immediately, and on
  // model_select / thinking_level_select as the user switches. The changed axis is
  // taken from the event (ctx.model / ctx.thinkingLevel may not have updated yet at
  // the instant the event fires); the untouched axis comes from ctx. Nothing is
  // written until the model resolves, so a prior good state is never blanked by a
  // thinking-only event. Atomic (fixed tmp name + rename) so the reader never
  // sees a torn write.
  const recordModelState = (ctx: ExtensionContext, override?: { model?: PiModel; thinkingLevel?: string }): void => {
    const model = override?.model ?? ctx.model;
    const thinkingLevel = override?.thinkingLevel ?? ctx.thinkingLevel;
    const provider = typeof model?.provider === "string" ? model.provider : "";
    const modelId = typeof model?.id === "string" ? model.id : "";
    const thinking = typeof thinkingLevel === "string" ? thinkingLevel : "";
    if (!provider || !modelId) {
      return;
    }
    const tmpPath = modelStatePath + ".tmp";
    writeFileSync(tmpPath, JSON.stringify({ model: `${provider}/${modelId}`, effort: thinking || null, fast: false }));
    renameSync(tmpPath, modelStatePath);
  };

  // Record the text of the assistant message pi is streaming (see job 5 above).
  // Atomic (fixed tmp name + rename) so the chat never reads a torn write.
  // Thinking and tool calls are not part of the draft: the chat shows those from
  // the finished message.
  let replyDraftWrittenAt = 0;
  const recordReplyDraft = (message: AgentMessage | undefined, isFinished: boolean): void => {
    if (message?.role !== "assistant") {
      return;
    }
    const now = Date.now();
    if (!isFinished && now - replyDraftWrittenAt < REPLY_DRAFT_MIN_WRITE_INTERVAL_MS) {
      return;
    }
    const text = textFromContent((message as AssistantMessage).content);
    if (!text) {
      return;
    }
    const tmpPath = replyDraftPath + ".tmp";
    writeFileSync(tmpPath, text);
    renameSync(tmpPath, replyDraftPath);
    replyDraftWrittenAt = now;
  };

  // The stop reason of the turn's last assistant reply, e.g. `stop`, `error` or `aborted`.
  let lastStopReason: string | undefined;
  // Whether pi is 0.80.4+, which fires agent_settled once a run has settled; there agent_settled, not agent_end, ends a turn.
  let isTurnClosedAtSettled = false;
  // Whether pi is 1.1.0+, whose agent_settled reports `aborted`, so the turn's outcome can be recorded.
  let isTurnEndRecordedAtSettled = false;

  // Record how the turn ended as pi's own outcome counts it: aborted, error, else completed.
  const recordTurnEnd = (stopReason: string | undefined): void => {
    if (!stopReason) {
      return;
    }
    const kind = stopReason === "aborted" ? "INTERRUPTED" : stopReason === "error" ? "FAILED" : "COMPLETED";
    const ended = Math.floor(Date.now() / 1000);
    const stagingPath = join(stateDir, `.${TURN_END_NAME}.${process.pid}.tmp`);
    try {
      writeFileSync(stagingPath, `ended:${ended} kind:${kind} native_type:${encodeRecordValue(stopReason)}\n`);
      renameSync(stagingPath, turnEndPath);
    } finally {
      rmSync(stagingPath, { force: true });
    }
  };

  // Publish the session name `readName` returns as the session_title; never throws or prints.
  const recordSessionTitle = (readName: () => unknown): void => {
    try {
      const name = readName();
      if (typeof name !== "string" || name.trim() === "") {
        return;
      }
      const isUnchanged = (() => {
        try {
          return readFileSync(sessionTitlePath, "utf-8") === name;
        } catch {
          return false;
        }
      })();
      if (isUnchanged) {
        return;
      }
      mkdirSync(sessionTitleDir, { recursive: true });
      const stagingPath = join(sessionTitleDir, `.${SESSION_TITLE_NAME}.${process.pid}.tmp`);
      try {
        writeFileSync(stagingPath, name);
        renameSync(stagingPath, sessionTitlePath);
      } finally {
        rmSync(stagingPath, { force: true });
      }
    } catch {
      // The last published session_title stays in place.
    }
  };

  // Input injection. mngr delivers messages by appending one JSON-encoded string
  // per line to <state>/pi_inbox; we inject each new line via pi.sendUserMessage
  // so the agent receives input without tmux keystroke simulation, while the TUI
  // stays viewable. At load (before session_start writes the readiness sentinel
  // mngr waits on) the prior generation's lines are archived to pi_inbox_history
  // and the inbox is truncated, so a resumed restart never re-injects the prior
  // session's already-delivered messages, and -- because mngr only writes after
  // seeing the sentinel -- no message sent right after readiness is skipped.
  //
  // Delivered as `steer`, not `followUp`: pi's agent loop re-polls its steering queue
  // after every tool-call round and injects steered messages before the next model
  // response, so a message sent to a busy agent reaches it greedily at the next tool
  // boundary rather than waiting for the whole turn to end (followUp). Sent to an idle
  // agent, steer starts a turn the same as followUp would.
  // The latest ExtensionContext, captured in the handlers below. Held here so the
  // inbox/control drain timers can reach ctx.abort()/isIdle()/ui and modelRegistry.
  // pi's ctx getters read live runner state, so a held ctx stays valid.
  let latestCtx: ExtensionContext | undefined;

  const inboxPath = join(stateDir, INBOX_NAME);
  // Generation-scope the durable inbox: any lines present at load were written for a
  // prior process generation (mngr only appends after the readiness sentinel, which
  // `session_start` writes AFTER this load, so nothing can land concurrently here).
  // Archive them to the sibling history file (raw history preserved verbatim) and
  // truncate the inbox in place, so the inbox holds current-generation lines only BY
  // CONSTRUCTION -- the offset seed below then reads 0, and the Imbue Studio queue mirror's
  // replay-from-zero of `pi_inbox` is generation-scoped with no extra bookkeeping.
  safe("inbox generation reset", () => {
    if (existsSync(inboxPath)) {
      const prior = readFileSync(inboxPath, "utf-8");
      if (prior.length > 0) {
        appendFileSync(join(stateDir, INBOX_HISTORY_NAME), prior);
        writeFileSync(inboxPath, "");
      }
    }
  });
  let processedInbox = countLines(inboxPath);
  // Holds the parked-steer text between an atomic shoulder-tap's abort and its
  // resubmit. While non-null the inbox drain is PAUSED (no new steer is injected), so
  // nothing can open a competing turn between the interrupt and the resubmit.
  let pendingResubmit: string | null = null;

  // Count of steer injections whose async send has been initiated but not yet settled (parked).
  // A sentinel (flush/retract) must not abort until this is 0: pi.sendUserMessage resolves when
  // the message LANDS in the steering queue, so an abort while injections are still outstanding
  // could fire before a just-injected steer has parked, letting it escape the flush/retract and
  // commit as a stray turn. Gating the sentinel on this counter makes "the steer has parked"
  // provable rather than assumed-within-one-poll (the prior single-tick deferral). The gate is
  // BOUNDED by SENTINEL_SETTLE_MAX_TICKS so a send that never settles cannot defer a stop forever.
  let pendingInjections = 0;
  // Consecutive drain ticks the current head-of-inbox sentinel has been deferred by the settle
  // gate; reset whenever a sentinel is consumed.
  let sentinelDeferredTicks = 0;

  const injectSteer = (content: string): void => {
    // Delivery is best-effort. pi.sendUserMessage is async (returns a Promise), so the
    // offset advances right after the call is initiated, not after the message lands --
    // an async rejection is logged and not retried. We must attach a rejection handler:
    // a bare `void promise` would surface as an unhandled rejection, which on modern
    // Node terminates the process and would take pi down with it (the one thing this
    // extension must never do). We also track the in-flight count (settled in `finally`)
    // so a sentinel can wait for the steer to actually park -- see `pendingInjections`.
    const sent = pi.sendUserMessage?.(content, { deliverAs: "steer" });
    if (sent != null && typeof (sent as Promise<void>).then === "function") {
      pendingInjections++;
      // Assimilate through Promise.resolve: the guard above proves only `.then`, so a
      // then-only thenable would lack `.catch`/`.finally` and the chain would throw
      // synchronously, leaking the pendingInjections entry and deadlocking the settle gate.
      Promise.resolve(sent as Promise<void>)
        .catch((error) => logDiagnostic("inbox inject", error))
        .finally(() => {
          pendingInjections--;
        });
    }
  };

  // The shared abort-and-capture core of both sentinels. If a turn is running, interrupt it
  // and return its parked steers; returns null when idle (nothing to interrupt). Runs in ONE
  // synchronous tick -- no await between the isIdle check and the abort -- so nothing
  // (agent_end, the agent loop) can interleave; this is the anti-race guarantee.
  //
  // pi's abort (in interactive mode) drains the parked steers INTO the composer and stops the
  // stream, both synchronously. Since it APPENDS onto whatever is typed, we clear any draft
  // first and restore it after -- so the captured steers are sourced purely from pi's own
  // queue (authoritative; no lag in Imbue Studio's view) and no draft leaks in. The two sentinel
  // branches differ ONLY in the returned steers' fate: flush resubmits them, retract discards them.
  const abortAndCaptureSteers = (): string | null => {
    const ctx = latestCtx;
    if (!ctx || typeof ctx.isIdle !== "function" || ctx.isIdle() || typeof ctx.abort !== "function") {
      return null; // idle / no live turn -> nothing to interrupt
    }
    const draft = ctx.ui?.getEditorText?.() ?? "";
    ctx.ui?.setEditorText?.("");
    ctx.abort();
    const steers = ctx.ui?.getEditorText?.() ?? "";
    ctx.ui?.setEditorText?.(draft);
    return steers;
  };

  const drainInbox = (): void => {
    safe("inbox", () => {
      // Waiting to resubmit after an interrupt: hold ALL injection until the aborted
      // turn settles (isIdle), then send the captured steers as one merged fresh turn.
      if (pendingResubmit !== null) {
        const ctx = latestCtx;
        if (ctx && typeof ctx.isIdle === "function" && ctx.isIdle()) {
          const text = pendingResubmit;
          pendingResubmit = null;
          if (text.trim() !== "") {
            injectSteer(text);
          }
        }
        return;
      }
      if (typeof pi.sendUserMessage !== "function" || !existsSync(inboxPath)) {
        return;
      }
      const lines = readFileSync(inboxPath, "utf-8").split("\n");
      const total = lines[lines.length - 1] === "" ? lines.length - 1 : lines.length;
      // Whether this tick has already injected a string line. injectSteer initiates an ASYNC
      // send, so a sentinel encountered after one must be DEFERRED (below) until every injected
      // steer has parked -- otherwise the abort could fire before a just-injected steer has
      // landed in the steering queue, and the steer would escape the flush/retract.
      let injectedStringThisTick = false;
      while (processedInbox < total) {
        const raw = lines[processedInbox];
        if (raw === "") {
          processedInbox++;
          continue;
        }
        let content: unknown;
        try {
          content = JSON.parse(raw);
        } catch {
          // Skip a malformed line rather than inject garbage or stall.
          processedInbox++;
          continue;
        }
        if (typeof content === "string") {
          processedInbox++;
          injectSteer(content);
          injectedStringThisTick = true;
          continue;
        }
        const isFlush = content !== null && typeof content === "object" && (content as Record<string, unknown>)[INTERRUPT_KEY] === true;
        const isRetract = content !== null && typeof content === "object" && (content as Record<string, unknown>)[RETRACT_KEY] === true;
        if (isFlush || isRetract) {
          // Deferral: never consume a sentinel while any injected steer is still un-parked --
          // either one was injected in THIS tick, or an injection from a prior tick has not yet
          // settled (pendingInjections > 0). Return WITHOUT advancing processedInbox so this
          // sentinel is re-read on a later tick, once every prior steer has landed in the
          // steering queue and is thus flushable/retractable. Waiting on the actual settle
          // (not a single poll) is what makes the abort provably not race a slow-parking steer.
          // The deferral is BOUNDED (SENTINEL_SETTLE_MAX_TICKS): past the bound the sentinel
          // proceeds even with injections outstanding, so a send whose promise never settles
          // cannot make the turn unstoppable -- the un-parked steer may then escape as a
          // visible duplicate, the accepted trade for a stop that always lands.
          if ((injectedStringThisTick || pendingInjections > 0) && sentinelDeferredTicks < SENTINEL_SETTLE_MAX_TICKS) {
            sentinelDeferredTicks++;
            return;
          }
          sentinelDeferredTicks = 0;
          processedInbox++;
          // Every prior message rode the same ordered inbox, so it is already injected.
          const steers = abortAndCaptureSteers();
          if (steers === null) {
            // Agent was idle, nothing to interrupt -> keep draining.
            continue;
          }
          if (isFlush) {
            // Flush: resubmit the parked steers as one merged turn (pause the drain until idle).
            pendingResubmit = steers;
          }
          // Retract: discard the steers -- Imbue Studio hands them back to the user's composer, so
          // resubmitting them here would double-deliver. pendingResubmit stays null, so the
          // drain simply resumes on the next tick.
          return; // interrupted -> end this tick
        }
        const isCompaction =
          content !== null &&
          typeof content === "object" &&
          (content as Record<string, unknown>)[COMPACTION_REQUEST_KEY] === true;
        if (isCompaction) {
          if ((injectedStringThisTick || pendingInjections > 0) && sentinelDeferredTicks < SENTINEL_SETTLE_MAX_TICKS) {
            sentinelDeferredTicks++;
            return;
          }
          sentinelDeferredTicks = 0;
          processedInbox++;
          const rawInstructions = (content as Record<string, unknown>).instructions;
          const customInstructions =
            typeof rawInstructions === "string" && rawInstructions.trim().length > 0
              ? rawInstructions.trim()
              : undefined;
          if (latestCtx && typeof latestCtx.compact === "function") {
            try {
              latestCtx.compact({
                customInstructions,
                onError: (err: Error) => {
                  logDiagnostic("compaction", err);
                },
              });
            } catch (err: unknown) {
              logDiagnostic("compact call", err);
            }
          }
          continue;
        }
        // An unknown object line (a foreign/future sentinel) is inert under skew: skip it.
        processedInbox++;
      }
    });
  };
  const inboxTimer = setInterval(drainInbox, INBOX_POLL_MS);
  if (typeof inboxTimer.unref === "function") {
    inboxTimer.unref();
  }

  // Model/effort switching from the chat model bar: a single-slot mailbox (see
  // CONTROL_NAME). We apply the intent natively via pi.setModel /
  // pi.setThinkingLevel; applying fires model_select / thinking_level_select,
  // whose handlers below write model_state.json, so the bar reconciles
  // from the live state file with no extra wiring.
  //
  // Model resolution needs ctx.modelRegistry, which pi hands to event handlers, not to this
  // timer -- so we hold the latest ctx (captured in the handlers). The registry's getters read
  // live runner state, so a held ctx stays valid. Nothing is consumed until a
  // ctx exists, so a switch parked before session_start (including while the
  // agent was stopped) is applied exactly once, never dropped.
  const controlPath = join(stateDir, CONTROL_NAME);
  const controlConsumePath = controlPath + ".consuming";

  const applySwitch = (intent: unknown, ctx: ExtensionContext): void => {
    if (intent == null || typeof intent !== "object") {
      return;
    }
    const record = intent as { model_id?: unknown; thinking_level?: unknown };
    const modelId = typeof record.model_id === "string" ? record.model_id : "";
    const thinkingLevel = typeof record.thinking_level === "string" ? record.thinking_level : "";
    // Effort: pi's ThinkingLevel strings are exactly our effort strings, so pass through.
    // Skip when unchanged to avoid a redundant thinking_level_select.
    if (thinkingLevel && ctx.thinkingLevel !== thinkingLevel && typeof pi.setThinkingLevel === "function") {
      try {
        pi.setThinkingLevel(thinkingLevel);
      } catch (error) {
        logDiagnostic("switch: setThinkingLevel", error);
      }
    }
    // Model: resolve the "provider/model" slug to pi's Model via the registry, then apply if
    // authed and not already current. Model ids can contain "/", so split on the first only.
    if (modelId) {
      const slash = modelId.indexOf("/");
      const provider = slash > 0 ? modelId.slice(0, slash) : "";
      const id = slash > 0 ? modelId.slice(slash + 1) : "";
      const registry = ctx.modelRegistry;
      if (!provider || !id || typeof registry?.find !== "function") {
        logDiagnostic("switch: unresolved model id", modelId);
      } else {
        const model = registry.find(provider, id);
        if (model == null) {
          logDiagnostic("switch: unknown model", modelId);
        } else if (typeof registry.hasConfiguredAuth === "function" && !registry.hasConfiguredAuth(model)) {
          logDiagnostic("switch: provider not authenticated", provider);
        } else {
          const alreadyCurrent = ctx.model?.provider === provider && ctx.model?.id === id;
          if (!alreadyCurrent && typeof pi.setModel === "function") {
            const applied = pi.setModel(model);
            if (applied != null && typeof (applied as Promise<boolean>).catch === "function") {
              (applied as Promise<boolean>).catch((error) => logDiagnostic("switch: setModel", error));
            }
          }
        }
      }
    }
  };

  const drainControl = (): void => {
    safe("control", () => {
      const ctx = latestCtx;
      if (ctx === undefined || !existsSync(controlPath)) {
        // No ctx yet (before session_start): leave the mailbox so the intent
        // applies once ctx exists.
        return;
      }
      // Consume by rename: the resolver's atomic overwrite either lands before
      // the rename (we apply it) or after (it creates a fresh mailbox for the
      // next drain). Reading the renamed copy means a concurrent overwrite can
      // never be half-read or silently deleted unapplied.
      renameSync(controlPath, controlConsumePath);
      const raw = readFileSync(controlConsumePath, "utf-8");
      rmSync(controlConsumePath, { force: true });
      let intent: unknown = null;
      try {
        intent = JSON.parse(raw);
      } catch {
        // Malformed mailbox: drop it rather than stall (the next pick rewrites it).
      }
      if (intent !== null) {
        applySwitch(intent, ctx);
      }
    });
  };
  const controlTimer = setInterval(drainControl, CONTROL_POLL_MS);
  if (typeof controlTimer.unref === "function") {
    controlTimer.unref();
  }

  pi.on("session_start", (_event, ctx) => {
    safe("session_start", () => {
      // Hold the ctx so the control-file drain can reach ctx.modelRegistry (see drainControl).
      latestCtx = ctx;
      // Session file and model state land BEFORE the readiness sentinel: the
      // sentinel is the signal mngr's create wait reports readiness on, and
      // everything the chat surface needs at first paint (the model bar reads
      // model_state.json) must already be on disk when that signal fires.
      recordSessionFile(ctx);
      recordModelState(ctx);
      recordSessionTitle(() => ctx.sessionManager?.getSessionName?.());
      // A draft left by a process that died mid-reply belongs to no turn.
      rmSync(replyDraftPath, { force: true });
      mkdirSync(dirname(sentinelPath), { recursive: true });
      writeFileSync(sentinelPath, "1");
    });
  });

  pi.on("session_switch", (_event, ctx) => {
    safe("session_switch", () => {
      recordSessionFile(ctx);
    });
    recordSessionTitle(() => ctx.sessionManager?.getSessionName?.());
  });

  pi.on("session_info_changed", (event: SessionInfoChangedEvent, _ctx) => {
    recordSessionTitle(() => event?.name);
  });

  // pi's model + thinking-level (effort) selectors. model_select fires on the
  // /model command, Ctrl+P cycling, or session restore; thinking_level_select on any
  // thinking change. Recording both keeps model_state.json live so the chat model
  // bar reconciles to a terminal-side switch.
  pi.on("model_select", (event, ctx) => {
    safe("model_select", () => {
      latestCtx = ctx;
      recordModelState(ctx, { model: event?.model });
    });
  });

  pi.on("thinking_level_select", (event, ctx) => {
    safe("thinking_level_select", () => {
      latestCtx = ctx;
      recordModelState(ctx, { thinkingLevel: event?.level });
    });
  });

  pi.on("agent_start", (_event, _ctx) => {
    lastStopReason = undefined;
    safe("agent_start", () => {
      writeFileSync(markerPath, "1");
      rmSync(turnEndPath, { force: true });
    });
  });

  pi.on("agent_end", (_event, _ctx) => {
    safe("agent_end", () => {
      if (!isTurnClosedAtSettled) {
        rmSync(markerPath, { force: true });
      }
      rmSync(replyDraftPath, { force: true });
    });
  });

  pi.on("agent_settled", (event: { aborted?: boolean }, _ctx) => {
    if (!isTurnClosedAtSettled) {
      return;
    }
    const stopReason = event?.aborted ? "aborted" : lastStopReason;
    lastStopReason = undefined;
    if (isTurnEndRecordedAtSettled) {
      safe("turn_end", () => {
        recordTurnEnd(stopReason);
      });
    }
    safe("agent_settled", () => {
      rmSync(markerPath, { force: true });
    });
  });

  pi.on("session_shutdown", (_event, _ctx) => {
    safe("session_shutdown", () => {
      clearInterval(inboxTimer);
      // The process is exiting; mngr will report STOPPED regardless, but clear
      // the marker so a quick relaunch never sees a stale RUNNING.
      rmSync(markerPath, { force: true });
    });
  });

  pi.on("message_update", (event: MessageUpdateEvent, _ctx) => {
    safe("message_update", () => {
      recordReplyDraft(event?.message, false);
    });
  });

  pi.on("message_end", (event: MessageEndEvent, _ctx) => {
    safe("message_end", () => {
      recordReplyDraft(event?.message, true);
    });
    safe("message_end", () => {
      const message = event?.message;
      if (message == null || typeof message.role !== "string") {
        return;
      }
      if (message.role === "assistant") {
        lastStopReason = (message as AssistantMessage).stopReason;
      }
      if (emitRaw) {
        appendLine(rawPath, JSON.stringify({ type: "message", timestamp: isoTimestamp(message), message }));
      }
      if (emitUsage) {
        // Session id comes from the session file recorded on session_start (which
        // always fires before message_end); reading it is robust to whether this
        // handler's ctx exposes the session manager.
        const sessionFile = (() => {
          try {
            return readFileSync(sessionFilePath, "utf8").trim();
          } catch {
            return "";
          }
        })();
        const usageRecord = toUsageRecord(message, sessionFile, () => makeEventId("evt-pi-usage", message));
        if (usageRecord !== null) {
          appendLine(usagePath, JSON.stringify(usageRecord));
        }
      }
      if (!emitCommon) {
        return;
      }
      const record = toCommonRecord(message, commonEmitter, () => makeEventId("pi", message));
      if (record !== null) {
        ensureCommonHeader();
        appendLine(commonPath, JSON.stringify(record));
        commonLineCount += 1;
      }
    });
  });

  pi.on("session_compact", (event: any, _ctx) => {
    safe("session_compact", () => {
      const entry = event?.compactionEntry;
      if (!entry) {
        return;
      }
      const timestampMs = typeof entry.timestamp === "number" ? entry.timestamp : Date.now();
      const isoTs = new Date(timestampMs).toISOString();

      if (emitRaw) {
        appendLine(rawPath, JSON.stringify({ type: "compaction", timestamp: isoTs, entry }));
      }

      if (emitUsage && entry.usage) {
        const sessionFile = (() => {
          try {
            return readFileSync(sessionFilePath, "utf8").trim();
          } catch {
            return "";
          }
        })();
        const sessionId = sessionFile ? basename(sessionFile, ".jsonl") : "";
        if (sessionId) {
          const usage = entry.usage;
          const cost = usage.cost?.total;
          const hasCost = typeof cost === "number";
          const hasTokens =
            usage.input != null || usage.output != null || usage.cacheRead != null || usage.cacheWrite != null;
          if (hasCost || hasTokens) {
            const usageRecord = {
              source: "pi-coding/usage",
              type: "cost_snapshot",
              event_id: makeEventId("evt-pi-usage-compaction", entry),
              timestamp: isoTs,
              session_id: sessionId,
              cost: hasCost ? { total_cost_usd: cost } : null,
              tokens: hasTokens
                ? {
                    input: usage.input ?? null,
                    output: usage.output ?? null,
                    cache_read: usage.cacheRead ?? null,
                    cache_creation: usage.cacheWrite ?? null,
                  }
                : null,
              model: null,
              cost_mode: "API_KEY",
            };
            appendLine(usagePath, JSON.stringify(usageRecord));
          }
        }
      }

      if (!emitCommon) {
        return;
      }
      const record = {
        type: "step",
        event_id: makeEventId("pi-cmp", entry),
        emitter: commonEmitter,
        timestamp: isoTs,
        source: "system",
        message: "",
        observation: { results: [{ content: entry.summary ?? "" }] },
        extra: { context_management: { type: "compaction", boundary: "replace" } },
      };
      ensureCommonHeader();
      appendLine(commonPath, JSON.stringify(record));
      commonLineCount += 1;
    });
  });

  const piVersion = await readPiVersion();
  isTurnClosedAtSettled = isVersionAtLeast(piVersion, 0, 80, 4);
  isTurnEndRecordedAtSettled = isVersionAtLeast(piVersion, 1, 1);
}

// Convert a pi AgentMessage into an mngr usage cost_snapshot record, or null when
// there is nothing to report (non-assistant message, no usage, or no session id).
// pi reports per-message cost (`usage.cost.total`), so this is REPORTED cost; the
// reader sums these per session (session-incremental). `sessionFile` is the live
// pi session file path -- its basename (a timestamp + uuid) is the session id.
export function toUsageRecord(
  message: AgentMessage,
  sessionFile: string,
  nextId: () => string,
): Record<string, unknown> | null {
  if (message.role !== "assistant") {
    return null;
  }
  const assistant = message as AssistantMessage;
  const usage = assistant.usage;
  if (!usage) {
    return null;
  }
  const sessionId = sessionFile ? basename(sessionFile, ".jsonl") : "";
  if (!sessionId) {
    return null;
  }
  const cost = usage.cost?.total;
  const hasCost = typeof cost === "number";
  const hasTokens =
    usage.input != null || usage.output != null || usage.cacheRead != null || usage.cacheWrite != null;
  if (!hasCost && !hasTokens) {
    return null;
  }
  const model =
    assistant.provider && assistant.model ? `${assistant.provider}/${assistant.model}` : (assistant.model ?? null);
  return {
    source: "pi-coding/usage",
    type: "cost_snapshot",
    event_id: nextId(),
    timestamp: isoTimestamp(message),
    session_id: sessionId,
    cost: hasCost ? { total_cost_usd: cost } : null,
    tokens: hasTokens
      ? {
          input: usage.input ?? null,
          output: usage.output ?? null,
          cache_read: usage.cacheRead ?? null,
          cache_creation: usage.cacheWrite ?? null,
        }
      : null,
    model,
    cost_mode: "API_KEY",
  };
}

// The `header` line every stream opens with, pinning the ATIF revision its records
// follow. pi appends incrementally, so the emitter writes this once, when the
// common-transcript file is created (see ensureCommonHeader). Its event_id hashes
// the agent id and emitter: a fixed "header" id repeats identically across the
// fleet, so analytics' event-id dedupe would collapse every agent's header to one.
export function commonHeaderRecord(emitter: string, agentId: string): Record<string, unknown> {
  const digest = createHash("sha256").update(`${agentId}:${emitter}`).digest("hex").slice(0, 32);
  return { type: "header", event_id: `header-${digest}`, emitter, schema_version: ATIF_SCHEMA_VERSION };
}

// Convert a pi AgentMessage into an ATIF-shaped common-transcript record (see
// specs/atif-transcript-alignment/spec.md), or null for message roles the stream
// does not represent (bashExecution, custom, branchSummary). `nextId` is called at
// most once, and only for emitted records.
//
// One assistant message becomes ONE agent step: ATIF models no interleaving, so its
// text blocks concatenate into `message`, its thinking into `reasoning_content`, and
// its toolCall blocks into `tool_calls` with complete arguments. Tool results are
// separate `observation` records, matched back to their call by `source_call_id`.
export function toCommonRecord(
  message: AgentMessage,
  emitter: string,
  nextId: () => string,
): Record<string, unknown> | null {
  const timestamp = isoTimestamp(message);
  if (message.role === "user") {
    const user = message as UserMessage;
    return {
      type: "step",
      event_id: nextId(),
      emitter,
      timestamp,
      source: "user",
      message: textFromContent(user.content),
    };
  }
  if (message.role === "assistant") {
    const assistant = message as AssistantMessage;
    const reasoning = reasoningFromContent(assistant.content);
    const toolCalls = toolCallsFromContent(assistant.content);
    const metrics = metricsFromUsage(assistant.usage);
    const step: Record<string, unknown> = {
      type: "step",
      event_id: nextId(),
      emitter,
      timestamp,
      source: "agent",
      message: textFromContent(assistant.content),
    };
    if (assistant.model) {
      step.model_name = assistant.model;
    }
    if (reasoning) {
      step.reasoning_content = reasoning;
    }
    if (toolCalls.length > 0) {
      step.tool_calls = toolCalls;
    }
    if (metrics !== null) {
      step.metrics = metrics;
    }
    if (assistant.stopReason) {
      // ATIF has no stop-reason field, so it rides as a step-level extra.
      step.extra = { finish_reason: assistant.stopReason };
    }
    return step;
  }
  if (message.role === "toolResult") {
    const result = message as ToolResultMessage;
    return {
      type: "observation",
      event_id: nextId(),
      emitter,
      timestamp,
      results: [
        {
          // The schema requires a call id and a tool name on every streamed result, so a
          // message missing either (pi's types say they are always present) degrades to
          // the empty string rather than emitting a line that fails validation.
          source_call_id: result.toolCallId ?? "",
          content: textFromContent(result.content),
          // is_error / tool_name have no ATIF field of their own.
          extra: { is_error: result.isError === true, tool_name: result.toolName ?? "" },
        },
      ],
    };
  }
  if (message.role === "compactionSummary") {
    // Compaction is a system-initiated operation whose result (the summary) already
    // exists at emission time, so it rides inline on the step -- ATIF v1.7's
    // context_management convention marks what happened to the context.
    // The compactionSummary message shape read here, and the assumption that pi always
    // replaces (rather than truncates) the compacted context, are asserted by synthetic
    // fixtures rather than confirmed against captured native output.
    const summary = compactionSummaryText(message);
    return {
      type: "step",
      event_id: nextId(),
      emitter,
      timestamp,
      source: "system",
      message: "",
      observation: { results: [{ content: summary }] },
      extra: { context_management: { type: "compaction", boundary: "replace" } },
    };
  }
  return null;
}

// The summary text of a compactionSummary message. pi carries it either as a
// `summary` string or as ordinary content blocks depending on how the compaction ran.
function compactionSummaryText(message: AgentMessage): string {
  const summary = (message as { summary?: unknown }).summary;
  if (typeof summary === "string" && summary) {
    return summary;
  }
  return textFromContent((message as { content?: string | ContentBlock[] }).content);
}
