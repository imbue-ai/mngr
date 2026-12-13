// A connector for the web adapter's own tests, and a clock they move. The
// connector keeps the rules of the real one that the web's code relies on:
//
// - A claim makes a machine and writes the workspace's whole record with it:
//   the display name, the colour, the encrypted part the claim carries, and
//   `web` as its device label. A claim that carries no encrypted part, or no
//   initial data, is refused. The machine reads as one whose claim is running
//   until the claim answers.
// - A stop answers at once and leaves the machine stopping until the test
//   says its disks are uploaded; a start is accepted from stopped alone.
// - A release takes the machine out of the list, deletes a record no client
//   wrote to, and marks any other record destroyed.
// - A machine may be resized to what `sizeOptions` holds, under the account's
//   plan: the real one works that out, and a test says what it came to.
// - A record is written only at its stored revision plus one, and a refusal
//   answers the stored record.
// - An account with no stored bundle has a default key, which the connector
//   hands its owner. A bundle is replaced whole, with the check value its
//   body carries or none: one sent "if absent" is refused when one is stored,
//   and one sent for a wrapped key is refused unless that is the stored one.
// - A write that carries a sealed blob (a record's encrypted part, a
//   document's payload, a claim's record) and names the key it was sealed
//   under is refused when that is not the account's key: the stored bundle's
//   by its check value, or the default key while no bundle is stored. No
//   comparison is made for a write that names no key, nor against a bundle
//   that carries no check value.
// - An account with no bundle holds no protected material: a document's
//   payload, and the encrypted part of a record that is not an Imbue Cloud
//   record, are refused.
// - A rekey replaces the bundle and every sealed blob together or changes
//   nothing. It is refused, in this order, when the stored bundle is not the
//   one it expects, when it names a key other than the one it leaves the
//   account with (the key its bundle wraps, by the check value that bundle
//   carries, or the default key when it leaves no bundle), when it does not
//   list exactly the rows that hold a sealed blob at their stored revisions,
//   and when it would leave an account with no bundle holding protected
//   material. No key is compared for a rekey that names none, nor against a
//   bundle that carries no check value.
// - The secret the default key is derived from can be replaced, which
//   replaces the default key at once. The sweep that follows seals again
//   every record's part that the default key from before opens, and raises
//   that record's revision by one.
// - A document is written only at its stored revision plus one, and a refusal
//   answers the stored document.
// - A backup repository is made for a workspace once and answered again with
//   new credentials; the account has room for `repositoryLimit` of them.
// - A sign-in sandbox is claimed for twenty minutes, and its session, once
//   started, ends ten minutes on and never past the claim. A sandbox that has
//   ended reads as destroyed, and may be destroyed twice.

import {
  createCipheriv,
  createDecipheriv,
  createHmac,
  randomBytes,
} from "node:crypto";
import { jsonResponse } from "../../testing";
import { MAX_DISPLAY_NAME_LENGTH } from "../connector/profile";
import type { Schedule } from "../lifecycle/operation";
import type { Fetcher, JsonObject } from "../result";
import { isImbueCloudProviderKind } from "./account/recordChanges";
import { bytesToBase64 } from "./account/secretbox";
import { FakeSandboxHost } from "./signin/fakeSandbox.testing";
import type { FakeSandbox } from "./signin/fakeSandbox.testing";

export const OWNER_USER_ID = "user-owner-9c21";
export const OWNER_EMAIL = "owner@example.com";
/** The owner's part of the address of a repository Imbue Cloud keeps: the
 * account's id as the connector's storage names it. */
const OWNER_REPOSITORY_SEGMENT = "9c2100000000400080000000000000a1";
export const WORKSPACE_DOMAIN = "k3j9.a1b2.us1.shares.example";
export const SHELL_LABEL = "shell-7f3a9c1e";

/** The default key the connector derives for the owner, in a test. */
export const OWNER_DEFAULT_KEY = Uint8Array.from(
  { length: 32 },
  (_, i) => 0x80 + i,
);

type Stored = Record<string, unknown>;

/** A data key's check value as the connector computes it, which is not the
 * code a tab computes it with. */
export function connectorKeyCheckOf(dek: Uint8Array): string {
  return createHmac("sha256", dek)
    .update("imbue-studio/data-key-check/v1")
    .digest("base64");
}

const SEAL_NONCE_LENGTH_BYTES = 12;
const SEAL_TAG_LENGTH_BYTES = 16;

/** A sealed blob opened as the connector opens one, which is not the code a
 * tab opens it with: AES-256-GCM, as a nonce followed by the ciphertext and
 * its tag. Null when `key` does not open it. */
function connectorOpened(key: Uint8Array, encoded: string): Buffer | null {
  const blob = Buffer.from(encoded, "base64");
  if (blob.length < SEAL_NONCE_LENGTH_BYTES + SEAL_TAG_LENGTH_BYTES)
    return null;
  const tagStart = blob.length - SEAL_TAG_LENGTH_BYTES;
  const decipher = createDecipheriv(
    "aes-256-gcm",
    key,
    blob.subarray(0, SEAL_NONCE_LENGTH_BYTES),
  );
  decipher.setAuthTag(blob.subarray(tagStart));
  try {
    return Buffer.concat([
      decipher.update(blob.subarray(SEAL_NONCE_LENGTH_BYTES, tagStart)),
      decipher.final(),
    ]);
  } catch {
    return null;
  }
}

/** A blob sealed under `key` as the connector seals one. */
function connectorSealed(key: Uint8Array, plaintext: Buffer): string {
  const nonce = randomBytes(SEAL_NONCE_LENGTH_BYTES);
  const cipher = createCipheriv("aes-256-gcm", key, nonce);
  return Buffer.concat([
    nonce,
    cipher.update(plaintext),
    cipher.final(),
    cipher.getAuthTag(),
  ]).toString("base64");
}

/** A bundle as the connector stores one for an account whose data key is
 * `dek`: it carries the key's check value, and wraps nothing a password
 * could unwrap, which a test that enters no password has no need of. */
export function storedBundleOf(
  dek: Uint8Array,
  wrappedDek = "d3JhcHBlZCBmb3IgYSB0ZXN0",
): Stored {
  return {
    kdf_salt: "c2FsdCBmb3IgYSB0ZXN0",
    kdf_time_cost: 1,
    kdf_memory_kib: 1024,
    kdf_parallelism: 1,
    wrapped_dek: wrappedDek,
    key_epoch: 1,
    key_check: connectorKeyCheckOf(dek),
  };
}

/** One request as the connector received it. */
export interface SentRequest {
  readonly method: string;
  readonly path: string;
  readonly body: JsonObject | null;
  readonly headers: Headers;
  readonly credentials: RequestCredentials | undefined;
}

export interface FakeMachine {
  host_db_id: string;
  host_id: string;
  agent_id: string;
  host_name: string;
  status: string;
  memory_units: number;
  disk_gb: number;
  target_memory_units: number | null;
  target_disk_gb: number | null;
  transition_error: string | null;
  leased_at: string;
  /** Answered only while a claim is making the machine. */
  is_claim_running?: true;
}

/** The answer key of the doorway of a machine no test stands a machine in
 * for: the Ed25519 public key whose every byte is 7. */
export const CLAIMED_ANSWER_KEY_LINE =
  "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAcHBwcHBwcHBwcHBwcHBwcHBwcHBwcHBwcHBwcHBwcH";

const AUTH_SANDBOX_CLAIM_MS = 20 * 60_000;
const AUTH_SANDBOX_SESSION_MS = 10 * 60_000;
const SHA256_HEX = /^[0-9a-f]{64}$/;
/** The SSH host key every claimed machine serves, which is no doorway's
 * answer key: the Ed25519 public key whose every byte is 9. */
const CLAIMED_HOST_KEY_LINE =
  "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAkJCQkJCQkJCQkJCQkJCQkJCQkJCQkJCQkJCQkJCQkJ";

function hex(index: number): string {
  return index.toString(16).padStart(32, "0");
}

function detail(sentence: string, status: number): Response {
  return jsonResponse({ detail: sentence }, status);
}

/** A refusal the connector words with a code, and whatever it names beside. */
function refusal(
  code: string,
  status: number,
  fields: JsonObject = {},
): Response {
  return jsonResponse(
    { detail: { code, message: `refused: ${code}`, ...fields } },
    status,
  );
}

/** Let everything the last step queued run: each turn comes after the
 * microtask queue is empty, and a second one takes what the first one's work
 * queued behind it. The turns cost no time, so a test can move a clock
 * through many waits. */
async function drained(): Promise<void> {
  for (let turn = 0; turn < 2; turn += 1)
    await new Promise<void>((resolve) => setImmediate(resolve));
}

/** Wait until `isSo` holds, for work whose end no turn of the event loop
 * promises: encryption runs off the thread. */
export async function until(isSo: () => boolean): Promise<void> {
  for (let turn = 0; turn < 2000; turn += 1) {
    if (isSo()) return;
    await new Promise<void>((resolve) => setTimeout(resolve, 1));
  }
  throw new Error("what the test waited for did not come about");
}

/** A clock a test moves, and the scheduler that waits on it. */
export class FakeClock {
  private nowMs: number;
  private waits: { at: number; callback: () => void }[] = [];

  constructor(startMs = Date.parse("2026-11-25T12:00:00Z")) {
    this.nowMs = startMs;
  }

  readonly now = (): number => this.nowMs;

  readonly schedule: Schedule = (callback, delayMs) => {
    this.waits.push({ at: this.nowMs + delayMs, callback });
  };

  get pendingWaitCount(): number {
    return this.waits.length;
  }

  /** Move the clock on, ending each wait as its time comes and letting what
   * it started settle before the next one. */
  async advance(ms: number): Promise<void> {
    const target = this.nowMs + ms;
    for (;;) {
      await drained();
      const due = this.waits
        .filter((wait) => wait.at <= target)
        .sort((left, right) => left.at - right.at)[0];
      if (due === undefined) break;
      this.waits.splice(this.waits.indexOf(due), 1);
      this.nowMs = due.at;
      due.callback();
    }
    this.nowMs = target;
    await drained();
  }
}

export class FakeConnector {
  readonly sent: SentRequest[] = [];
  readonly machines: FakeMachine[] = [];
  /** The account's records by workspace id, as the connector stores them. */
  readonly records = new Map<string, Stored>();
  /** The share of each machine by its host id; absent for a machine with no
   * web access. */
  readonly shares = new Map<
    string,
    { state: string; workspace_domain: string; entry_label: string | null }
  >();
  planName = "ally";
  /** What the connector says a machine may be resized to: an account with
   * room for 80 units and 1400 GB of disk, and no other machine in it. */
  sizeOptions: JsonObject = {
    memory_units_choices: [8, 16, 24, 32, 40, 48, 56, 64, 72, 80],
    is_memory_units_capped_by_plan: true,
    max_active_machine_units: 80,
    other_machines_active_units: 0,
    max_disk_gb: 1400,
    max_total_machine_disk_gb: 1400,
    other_machines_disk_gb: 0,
  };
  deployId = "deploy-1";
  /** Where the tier's release channels are published. */
  updateFeedBaseUrl = "https://updates.example.com";
  /** Whether the browser's session with the connector stands. */
  isSignedIn = true;
  /** Whether the signed-in account's address was verified. */
  isEmailVerified = true;
  /** Whether the account has yet to be seen from a desktop the web accepts:
   * the gate's read says so, and every other request of the account's is
   * refused for it. */
  isCurrentDesktopRequired = false;
  /** The account the browser's session is for. */
  signedInUserId = OWNER_USER_ID;
  /** The signed-in account's display name and profile picture, as its profile routes hold them. */
  displayName: string | null = null;
  profilePictureUrl: string | null = null;
  /** Each picture the profile's picture route was sent, as it was sent. */
  readonly uploadedPictures: Blob[] = [];
  /** The account's wrapped data key, or null while it has no master password. */
  keyBundle: Stored | null = null;
  /** The key the connector derives for an account with no master password,
   * or null for a tier that holds no secret to derive it from. */
  defaultKey: Uint8Array | null = OWNER_DEFAULT_KEY;
  /** The default key from before the last rotation of the connector's
   * secret, which the sweep still opens parts with; null when none was
   * rotated away from. */
  private previousDefaultKey: Uint8Array | null = null;
  /** The account's documents by "kind/doc_id". */
  readonly documents = new Map<string, Stored>();
  /** The workspaces Imbue Cloud keeps a backup repository for. */
  readonly repositories: string[] = [];
  /** How many repositories the account's plan has room for. */
  repositoryLimit = 10;
  /** What the backup store counts the account's backups as holding, and the
   * limit it holds them to. */
  backupBytes = 0;
  backupQuotaBytes = 25 * 1024 ** 3;
  /** How many repository tokens were issued: each request for a repository
   * is answered a new one, which ends the one before it. */
  private issuedTokenCount = 0;
  /** The grants pushed for each machine's share, by host id. */
  readonly pushedGrants = new Map<string, JsonObject>();
  /** What others have shared with the account, as the listing answers it:
   * the match set, and the share behind each match. */
  sharedWithMe: { matches: JsonObject[]; shares: JsonObject[] } = {
    matches: [],
    shares: [],
  };
  /** Every invitation asked for, with the host id of the share it is to. */
  readonly invitations: { hostId: string; invitation: JsonObject }[] = [];
  /** What the next request to a path is answered with, in place of the
   * connector's own answer. */
  private readonly nextAnswers = new Map<string, Response[]>();
  /** The requests to a path whose answers are held back, each until its
   * release is called. */
  private readonly heldAnswers = new Map<string, Promise<void>[]>();
  /** Called while a claim runs: its machine is leased and its record
   * written, and it has not answered. */
  onClaim: () => void | Promise<void> = () => undefined;
  /** The key a claim answers as the one the doorway of the machine it made
   * signs its answers with: null for a machine with no such doorway, and
   * undefined for a connector that answers no such field. */
  doorwayAnswerKeyLine: string | null | undefined = CLAIMED_ANSWER_KEY_LINE;
  /** The label a claim answers as the one its workspace's shell is entered
   * through: null for a claim whose container named none. */
  claimEntryLabel: string | null = SHELL_LABEL;
  /** The sign-in sandboxes the account claimed, as what runs them serves them. */
  readonly sandboxHost: FakeSandboxHost;
  /** Whether a mint is answered a sandbox that was kept ready. One that was
   * not has its Screen come up only when a test says so. */
  isSandboxPooled = true;
  /** The sandboxes whose session has started. */
  private readonly startedSandboxIds = new Set<string>();
  private clock: FakeClock;
  private machineCount = 0;

  constructor(clock: FakeClock) {
    this.clock = clock;
    this.sandboxHost = new FakeSandboxHost(clock.now);
  }

  /** Every request sent, as "METHOD path". */
  lines(): string[] {
    return this.sent.map((request) => `${request.method} ${request.path}`);
  }

  /** Answer the next request for "METHOD path" with this instead. */
  answerNext(line: string, status: number, body: unknown): void {
    const queued = this.nextAnswers.get(line) ?? [];
    queued.push(jsonResponse(body, status));
    this.nextAnswers.set(line, queued);
  }

  /** Leave the next request for "METHOD path" unanswered, as a connection
   * that dropped. */
  dropNext(line: string): void {
    const queued = this.nextAnswers.get(line) ?? [];
    queued.push(Response.error());
    this.nextAnswers.set(line, queued);
  }

  /** Hold back the answer to the next request for "METHOD path" until the
   * function this answers is called. The answer is the one the connector
   * had when the request arrived, as of a request that is slow to return. */
  holdNext(line: string): () => void {
    let release: () => void = () => undefined;
    const held = this.heldAnswers.get(line) ?? [];
    held.push(
      new Promise<void>((resolve) => {
        release = resolve;
      }),
    );
    this.heldAnswers.set(line, held);
    return () => release();
  }

  /** Replace the secret the default key is derived from, as the deploy of a
   * rotation does: the account's default key is `newKey` from here on, and
   * nothing sealed under the one before is sealed again until
   * `sweepDefaultKeyRotation` runs. */
  rotateDefaultKey(newKey: Uint8Array): void {
    this.previousDefaultKey = this.defaultKey;
    this.defaultKey = newKey;
  }

  /** Seal again, under the current default key, every record's part that
   * the default key from before the rotation opens, as the rotation sweep
   * does: that record's revision goes up by one and nothing else of it
   * moves. A part that key does not open is left as stored. */
  sweepDefaultKeyRotation(): void {
    const previousKey = this.previousDefaultKey;
    const currentKey = this.defaultKey;
    if (previousKey === null || currentKey === null) return;
    for (const record of this.records.values()) {
      const sealed = record["encrypted_secrets"];
      if (typeof sealed !== "string") continue;
      const plaintext = connectorOpened(previousKey, sealed);
      if (plaintext === null) continue;
      record["encrypted_secrets"] = connectorSealed(currentKey, plaintext);
      record["revision"] = (record["revision"] as number) + 1;
    }
  }

  machineOf(workspaceId: string): FakeMachine {
    const machine = this.machines.find((each) => each.agent_id === workspaceId);
    if (machine === undefined) throw new Error(`no machine for ${workspaceId}`);
    return machine;
  }

  /** Make a machine as a claim does, with the record the connector writes
   * for it and an active share. */
  addMachine(name: string, overrides: Partial<FakeMachine> = {}): FakeMachine {
    this.machineCount += 1;
    const machine: FakeMachine = {
      host_db_id: `00000000-0000-4000-8000-${this.machineCount.toString().padStart(12, "0")}`,
      host_id: `host-${hex(this.machineCount)}`,
      agent_id: `agent-${hex(this.machineCount)}`,
      host_name: name,
      status: "running",
      memory_units: 8,
      disk_gb: 28,
      target_memory_units: null,
      target_disk_gb: null,
      transition_error: null,
      leased_at: new Date(this.clock.now()).toISOString(),
      ...overrides,
    };
    this.machines.push(machine);
    this.records.set(machine.agent_id, {
      host_id: machine.host_id,
      agent_id: machine.agent_id,
      display_name: name,
      color: null,
      provider_kind: "imbue_cloud_owner-example-com",
      hosting_device_id: null,
      device_label: "",
      state: "active",
      destroyed_at: null,
      restored_from_host_id: null,
      encrypted_secrets: null,
      revision: 1,
    });
    this.shares.set(machine.host_id, {
      state: "active",
      workspace_domain: WORKSPACE_DOMAIN,
      entry_label: SHELL_LABEL,
    });
    return machine;
  }

  /** Have a client write a machine's record, as a desktop that made the
   * machine does. */
  writeRecord(workspaceId: string, fields: Stored): void {
    const stored = this.records.get(workspaceId);
    if (stored === undefined) throw new Error(`no record for ${workspaceId}`);
    this.records.set(workspaceId, {
      ...stored,
      ...fields,
      revision: (stored["revision"] as number) + 1,
    });
  }

  /** The stop's upload is done. */
  finishStop(workspaceId: string): void {
    this.machineOf(workspaceId).status = "stopped";
  }

  finishStart(workspaceId: string): void {
    const machine = this.machineOf(workspaceId);
    machine.status = "running";
    machine.memory_units = machine.target_memory_units ?? machine.memory_units;
    machine.target_memory_units = null;
  }

  failStart(workspaceId: string, error: string): void {
    const machine = this.machineOf(workspaceId);
    machine.status = "stopped";
    machine.transition_error = error;
  }

  readonly fetcher: Fetcher = async (path, init) => {
    const method = init?.method ?? "GET";
    const body =
      typeof init?.body === "string" && init.body !== ""
        ? (JSON.parse(init.body) as JsonObject)
        : null;
    this.sent.push({
      method,
      path,
      body,
      headers: new Headers(init?.headers),
      credentials: init?.credentials,
    });
    if (init?.body instanceof Blob) this.uploadedPictures.push(init.body);
    const line = `${method} ${path}`;
    const queued = this.nextAnswers.get(line)?.shift();
    if (queued?.type === "error") throw new TypeError("Failed to fetch");
    const held = this.heldAnswers.get(line)?.shift();
    const answered = queued ?? (await this.answer(line, body));
    if (held !== undefined) await held;
    return answered;
  };

  private async answer(
    line: string,
    body: JsonObject | null,
  ): Promise<Response> {
    if (line === "GET /version")
      return jsonResponse({
        deploy_id: this.deployId,
        generation_id: "",
        update_feed_base_url: this.updateFeedBaseUrl,
      });
    // The browser session is gone for good whenever a test has the
    // connector refuse a request for want of one.
    if (line === "POST /accounts/auth/session/refresh")
      return jsonResponse({ message: "unauthorised" }, 401);
    if (line === "POST /accounts/api/signout") {
      this.isSignedIn = false;
      return jsonResponse({ signed_out: true });
    }
    if (line === "GET /accounts/api/me")
      return this.isSignedIn
        ? jsonResponse(this.identity())
        : jsonResponse({ signed_in: false }, 401);
    if (!this.isSignedIn) return detail("unauthorised", 401);
    if (line === "GET /account/web-access")
      return jsonResponse({
        is_allowed: !this.isCurrentDesktopRequired,
        minimum_desktop_version: "0.11.0",
        window_days: 14,
        blocking_clients: [],
        is_current_desktop_required: this.isCurrentDesktopRequired,
      });
    if (this.isCurrentDesktopRequired)
      return refusal("desktop_update_required", 409);
    if (line === "GET /account") return jsonResponse(this.account());
    const profile = this.profileAnswer(line, body);
    if (profile !== null) return profile;
    const keyed = this.keyAnswer(line, body);
    if (keyed !== null) return keyed;
    const answered =
      this.accountAnswer(line, body) ?? this.sandboxAnswer(line, body);
    if (answered !== null) return answered;
    if (line === "GET /workspaces") return jsonResponse(this.machines);
    if (line === "GET /sync/records")
      return jsonResponse({
        records: [...this.records.values()],
        shared_agent_ids: [],
        shared_with_me_matches: null,
      });
    if (line === "POST /hosts/claim" && body !== null) {
      const leftOut = ["encrypted_secrets", "initial_data"].filter(
        (member) => (body[member] ?? null) === null,
      );
      if (leftOut.length > 0)
        return jsonResponse(
          {
            detail: leftOut.map((member) => ({
              type: "missing",
              loc: ["body", member],
              msg: "Field required",
            })),
          },
          422,
        );
      // A name another workspace of the account has: a machine's host name,
      // or an active record's display name, in any case of letters. The
      // connector looks before it picks a machine, so a claim it would
      // refuse for its name and for its key is refused for its name.
      const askedHostName = String(body["host_name"]).toLowerCase();
      const askedDisplayName = String(body["display_name"] ?? body["host_name"])
        .trim()
        .toLowerCase();
      const isNameTaken =
        this.machines.some(
          (each) => each.host_name.toLowerCase() === askedHostName,
        ) ||
        [...this.records.values()].some(
          (each) =>
            each["state"] === "active" &&
            String(each["display_name"]).trim().toLowerCase() ===
              askedDisplayName,
        );
      if (isNameTaken) return refusal("name_taken", 409);
      // A lease's record is an Imbue Cloud record, so only its key is judged.
      const refused = this.sealedWriteRefusal(body, false);
      if (refused !== null) return refused;
      const machine = this.addMachine(String(body["host_name"]), {
        is_claim_running: true,
      });
      const record = this.records.get(machine.agent_id);
      if (record !== undefined) {
        record["display_name"] = body["display_name"] ?? machine.host_name;
        record["encrypted_secrets"] = body["encrypted_secrets"];
        record["color"] = body["color"] ?? null;
        record["device_label"] = "web";
      }
      await this.onClaim();
      delete machine.is_claim_running;
      return jsonResponse({
        ...machine,
        display_name: body["display_name"] ?? machine.host_name,
        workspace_domain: WORKSPACE_DOMAIN,
        entry_label: this.claimEntryLabel,
        region: "us1",
        outer_host_public_key: CLAIMED_HOST_KEY_LINE,
        doorway_answer_key: this.doorwayAnswerKeyLine,
      });
    }
    const retired = line.match(
      /^POST \/sync\/records\/by-workspace\/(.+)\/retire$/,
    );
    if (retired !== null)
      return this.retireRecord(decodeURIComponent(retired[1]));
    const share = line.match(/^GET \/shares\/(.+)\/status$/);
    if (share !== null) {
      const status = this.shares.get(decodeURIComponent(share[1]));
      return status === undefined
        ? detail('"No share found for host"', 404)
        : jsonResponse({ host_id: share[1], ...status });
    }
    const machineCall = line.match(
      /^(GET|POST) \/(workspaces|machines|hosts)\/([^/]+)(?:\/(stop|start|resize|release|size-options))?$/,
    );
    if (machineCall !== null)
      return this.machineAnswer(machineCall[3], machineCall[4] ?? "", body);
    throw new Error(`the fake connector has no answer for ${line}`);
  }

  /** The check value of the account's key, as the connector can judge a
   * write by it: the stored bundle's, or the default key's while no bundle
   * is stored. Null where it has nothing to judge by. */
  private accountKeyCheck(): string | null {
    if (this.keyBundle !== null) {
      const stored = this.keyBundle["key_check"];
      return typeof stored === "string" ? stored : null;
    }
    return this.defaultKey === null
      ? null
      : connectorKeyCheckOf(this.defaultKey);
  }

  /** Why a write that carries a sealed blob is refused, or null when it is
   * accepted. The key it names is judged first. */
  private sealedWriteRefusal(
    body: JsonObject,
    isProtectedMaterial: boolean,
  ): Response | null {
    const named = body["sealing_key_check"];
    const accountKeyCheck = this.accountKeyCheck();
    if (
      typeof named === "string" &&
      accountKeyCheck !== null &&
      named !== accountKeyCheck
    )
      return refusal("key_not_current", 409);
    if (this.keyBundle === null && isProtectedMaterial)
      return refusal("master_password_required", 409);
    return null;
  }

  /** The check value of the key a rekey leaves the account with: the one
   * its bundle carries, or the current default key's when it leaves no
   * bundle. Null where there is nothing to judge by. */
  private keyCheckARekeyLeaves(bundle: unknown): string | null {
    if (bundle === null || typeof bundle !== "object")
      return this.defaultKey === null
        ? null
        : connectorKeyCheckOf(this.defaultKey);
    const keyCheck = (bundle as JsonObject)["key_check"];
    return typeof keyCheck === "string" ? keyCheck : null;
  }

  private storeBundle(body: JsonObject): void {
    const { key_check: keyCheck, ...bundle } = body;
    this.keyBundle =
      typeof keyCheck === "string"
        ? { ...bundle, key_check: keyCheck }
        : bundle;
  }

  /** The records and the documents that hold a sealed blob. */
  private sealedBlobs(): {
    records: Stored[];
    documents: { key: string; kind: string; docId: string; stored: Stored }[];
  } {
    return {
      records: [...this.records.values()].filter(
        (record) => typeof record["encrypted_secrets"] === "string",
      ),
      documents: [...this.documents.entries()]
        .filter(([, stored]) => typeof stored["encrypted_payload"] === "string")
        .map(([key, stored]) => {
          const [kind, ...rest] = key.split("/");
          return { key, kind, docId: rest.join("/"), stored };
        }),
    };
  }

  private rekey(body: JsonObject): Response {
    const listedRecords = (body["records"] ?? []) as JsonObject[];
    const listedDocuments = (body["documents"] ?? []) as JsonObject[];
    const recordIds = listedRecords.map((entry) => entry["workspace_id"]);
    const documentKeys = listedDocuments.map(
      (entry) => `${String(entry["kind"])}/${String(entry["doc_id"])}`,
    );
    if (
      new Set(recordIds).size !== recordIds.length ||
      new Set(documentKeys).size !== documentKeys.length
    )
      return detail("a row is listed more than once", 400);
    if (
      (this.keyBundle?.["wrapped_dek"] ?? null) !== body["expected_wrapped_dek"]
    )
      return refusal("bundle_changed", 409);

    const namedKeyCheck = body["sealing_key_check"];
    const keyCheckAfterwards = this.keyCheckARekeyLeaves(body["bundle"]);
    if (
      typeof namedKeyCheck === "string" &&
      keyCheckAfterwards !== null &&
      namedKeyCheck !== keyCheckAfterwards
    )
      return refusal("key_not_current", 409);

    const sealed = this.sealedBlobs();
    const storedRecordRevisions = new Map(
      sealed.records.map((record) => [record["agent_id"], record["revision"]]),
    );
    const listedRecordRevisions = new Map(
      listedRecords.map((entry) => [entry["workspace_id"], entry["revision"]]),
    );
    const changedRecords = [
      ...new Set([
        ...storedRecordRevisions.keys(),
        ...listedRecordRevisions.keys(),
      ]),
    ]
      .filter(
        (id) => storedRecordRevisions.get(id) !== listedRecordRevisions.get(id),
      )
      .sort();
    const storedDocumentRevisions = new Map(
      sealed.documents.map(({ key, stored }) => [key, stored["revision"]]),
    );
    const listedDocumentRevisions = new Map(
      listedDocuments.map((entry, index) => [
        documentKeys[index],
        entry["revision"],
      ]),
    );
    const changedDocuments = [
      ...new Set([
        ...storedDocumentRevisions.keys(),
        ...listedDocumentRevisions.keys(),
      ]),
    ]
      .filter(
        (key) =>
          storedDocumentRevisions.get(key) !== listedDocumentRevisions.get(key),
      )
      .sort();
    const namedDocument = (key: string): JsonObject => {
      const [kind, ...rest] = key.split("/");
      return { kind, doc_id: rest.join("/") };
    };
    if (changedRecords.length > 0 || changedDocuments.length > 0)
      return refusal("blobs_changed", 409, {
        records: changedRecords.map((id) => ({ workspace_id: id })),
        documents: changedDocuments.map(namedDocument),
      });

    if (body["bundle"] === null) {
      const protectedRecords = sealed.records
        .filter(
          (record) =>
            !isImbueCloudProviderKind(String(record["provider_kind"])),
        )
        .map((record) => String(record["agent_id"]))
        .sort();
      const protectedDocuments = sealed.documents.map(({ key }) => key).sort();
      if (protectedRecords.length > 0 || protectedDocuments.length > 0)
        return refusal("master_password_required", 409, {
          records: protectedRecords.map((id) => ({ workspace_id: id })),
          documents: protectedDocuments.map(namedDocument),
        });
    }

    const replacedRecords: JsonObject[] = [];
    for (const entry of listedRecords) {
      if (entry["encrypted_secrets"] === null) continue;
      const id = String(entry["workspace_id"]);
      const stored = this.records.get(id);
      if (stored === undefined) continue;
      stored["encrypted_secrets"] = entry["encrypted_secrets"];
      stored["revision"] = (stored["revision"] as number) + 1;
      replacedRecords.push({ workspace_id: id, revision: stored["revision"] });
    }
    const replacedDocuments: JsonObject[] = [];
    listedDocuments.forEach((entry, index) => {
      if (entry["encrypted_payload"] === null) return;
      const stored = this.documents.get(documentKeys[index]);
      if (stored === undefined) return;
      stored["encrypted_payload"] = entry["encrypted_payload"];
      stored["revision"] = (stored["revision"] as number) + 1;
      replacedDocuments.push({
        ...namedDocument(documentKeys[index]),
        revision: stored["revision"],
      });
    });
    if (body["bundle"] === null) this.keyBundle = null;
    else this.storeBundle(body["bundle"] as JsonObject);
    return jsonResponse({
      records: replacedRecords,
      documents: replacedDocuments,
    });
  }

  /** The answers about the account's data key and what is sealed under it;
   * null for a request that is none of these. */
  private keyAnswer(line: string, body: JsonObject | null): Response | null {
    if (line === "GET /sync/bundle")
      return this.keyBundle === null
        ? detail("No key bundle", 404)
        : jsonResponse(this.keyBundle);
    if (line === "GET /sync/default-key")
      return this.defaultKey === null
        ? refusal("default_key_unavailable", 503)
        : jsonResponse({ default_key: bytesToBase64(this.defaultKey) });
    if (line.startsWith("PUT /sync/bundle") && body !== null) {
      const query = new URLSearchParams(line.split("?")[1] ?? "");
      const isOnlyIfAbsent = query.get("if_absent") === "true";
      const ifWrappedDek = query.get("if_wrapped_dek");
      if (isOnlyIfAbsent && ifWrappedDek !== null)
        return detail("if_absent and if_wrapped_dek cannot both be given", 400);
      if (isOnlyIfAbsent && this.keyBundle !== null)
        return refusal("bundle_exists", 409);
      if (
        ifWrappedDek !== null &&
        this.keyBundle?.["wrapped_dek"] !== ifWrappedDek
      )
        return refusal("bundle_changed", 409);
      this.storeBundle(body);
      return jsonResponse({ status: "ok" });
    }
    if (line === "GET /sync/sealed-blobs") {
      const sealed = this.sealedBlobs();
      return jsonResponse({
        records: sealed.records.map((record) => ({
          workspace_id: record["agent_id"],
          revision: record["revision"],
          provider_kind: record["provider_kind"],
          encrypted_secrets: record["encrypted_secrets"],
        })),
        documents: sealed.documents.map(({ kind, docId, stored }) => ({
          kind,
          doc_id: docId,
          revision: stored["revision"],
          encrypted_payload: stored["encrypted_payload"],
        })),
      });
    }
    if (line === "POST /sync/rekey" && body !== null) return this.rekey(body);
    const record = line.match(/^PUT \/sync\/records\/by-workspace\/(.+)$/);
    if (record !== null && body !== null)
      return this.putRecord(decodeURIComponent(record[1]), body);
    const written = line.match(/^PUT \/sync\/documents\/([^/]+)\/([^/]+)$/);
    if (written !== null && body !== null)
      return this.putDocument(`${written[1]}/${written[2]}`, body);
    return null;
  }

  private putDocument(key: string, body: JsonObject): Response {
    const stored = this.documents.get(key) ?? null;
    const storedRevision = (stored?.["revision"] as number | undefined) ?? 0;
    if (body["revision"] !== storedRevision + 1)
      return jsonResponse(
        {
          detail: {
            code: "revision_conflict",
            message: "revision conflict",
            stored,
          },
        },
        409,
      );
    if (typeof body["encrypted_payload"] === "string") {
      const refused = this.sealedWriteRefusal(body, true);
      if (refused !== null) return refused;
    }
    const { sealing_key_check: _named, ...written } = body;
    const document = { ...stored, ...written };
    this.documents.set(key, document);
    return jsonResponse(document);
  }

  /** The answers about what the account keeps beside its machines, their
   * records and its key; null for a request that is none of these. */
  private accountAnswer(
    line: string,
    body: JsonObject | null,
  ): Response | null {
    const listedKind = line.match(/^GET \/sync\/documents\/([^/]+)$/);
    if (listedKind !== null)
      return jsonResponse({
        documents: [...this.documents.entries()]
          .filter(([key]) => key.startsWith(`${listedKind[1]}/`))
          .map(([, document]) => document),
      });
    if (line === "GET /backups/repositories")
      return jsonResponse(
        this.repositories.map((workspaceId) => ({
          workspace_id: workspaceId,
          repository_url: this.repositoryUrlOf(workspaceId),
          used_bytes: 0,
          created_at: new Date(this.clock.now()).toISOString(),
        })),
      );
    if (line === "GET /backups/usage")
      return jsonResponse({
        used_bytes: this.backupBytes,
        quota_bytes: this.backupQuotaBytes,
        hard_limit_bytes: this.backupQuotaBytes,
        mode: "active",
      });
    if (line === "POST /backups/repositories" && body !== null) {
      const workspaceId = String(body["workspace_id"]);
      if (!this.repositories.includes(workspaceId)) {
        if (this.repositories.length >= this.repositoryLimit)
          return jsonResponse(
            {
              detail: {
                code: "quota_exceeded",
                message: "The account has no room for another backup.",
                entitlement: "max_buckets",
                limit: this.repositoryLimit,
              },
            },
            403,
          );
        this.repositories.push(workspaceId);
      }
      this.issuedTokenCount += 1;
      return jsonResponse({
        workspace_id: workspaceId,
        repository_url: this.repositoryUrlOf(workspaceId),
        rest_username: workspaceId,
        rest_password: `token-${this.issuedTokenCount}`,
      });
    }
    const deleted = line.match(/^DELETE \/backups\/repositories\/(.+)$/);
    if (deleted !== null) {
      const index = this.repositories.indexOf(decodeURIComponent(deleted[1]));
      if (index !== -1) this.repositories.splice(index, 1);
      return jsonResponse({ status: "deleted" });
    }
    if (line === "GET /shares") return jsonResponse({ shares: [] });
    if (line === "POST /share/confirm")
      return new Response(null, { status: 204 });
    if (line === "GET /shares/shared-with-me")
      return jsonResponse(this.sharedWithMe);
    if (line === "GET /shares/shared-with-me/matches")
      return jsonResponse({ matches: this.sharedWithMe.matches });
    const pushed = line.match(/^PUT \/shares\/([^/]+)\/grants$/);
    if (pushed !== null && body !== null) {
      const hostId = decodeURIComponent(pushed[1]);
      this.pushedGrants.set(hostId, body);
      return jsonResponse({
        host_id: hostId,
        appended: 0,
        share: { host_id: hostId, ...this.shares.get(hostId) },
        outcomes: [],
        identities: [],
      });
    }
    const invited = line.match(/^POST \/shares\/([^/]+)\/invitations$/);
    if (invited !== null && body !== null) {
      this.invitations.push({
        hostId: decodeURIComponent(invited[1]),
        invitation: body,
      });
      return jsonResponse({
        outcome: "invited",
        invited_at: new Date(this.clock.now()).toISOString(),
      });
    }
    const outcomes = line.match(/^GET \/shares\/([^/]+)\/invitation-outcomes$/);
    if (outcomes !== null)
      return jsonResponse({
        host_id: decodeURIComponent(outcomes[1]),
        outcomes: [],
      });
    if (line.startsWith("GET /users/resolve"))
      return jsonResponse({ detail: "no such user" }, 404);
    return null;
  }

  /** The answers about the account's sign-in sandboxes; null for a request
   * that is none of these. */
  private sandboxAnswer(
    line: string,
    body: JsonObject | null,
  ): Response | null {
    const ends = (sandbox: FakeSandbox): string =>
      new Date(sandbox.endsAt).toISOString();
    if (line === "POST /auth-sandboxes" && body !== null) {
      const controlTokenSha256 = String(body["control_token_sha256"]);
      const screenTokenSha256 = String(body["screen_token_sha256"]);
      if (
        !SHA256_HEX.test(controlTokenSha256) ||
        !SHA256_HEX.test(screenTokenSha256)
      )
        return jsonResponse(
          { detail: [{ type: "string_pattern_mismatch", loc: ["body"] }] },
          422,
        );
      const sandbox = this.sandboxHost.create(
        { controlTokenSha256, screenTokenSha256 },
        this.clock.now() + AUTH_SANDBOX_CLAIM_MS,
      );
      sandbox.isScreenUp = this.isSandboxPooled;
      return jsonResponse({
        auth_sandbox_id: sandbox.id,
        screen_url: sandbox.screenUrl,
        control_url: sandbox.controlUrl,
        expires_at: ends(sandbox),
        is_pooled: this.isSandboxPooled,
      });
    }
    const named = line.match(
      /^(GET|POST|DELETE) \/auth-sandboxes\/([^/]+)(\/start)?$/,
    );
    if (named === null) return null;
    const sandbox = this.sandboxHost.sandboxes.find(
      (each) => each.id === decodeURIComponent(named[2]),
    );
    if (sandbox === undefined) return detail("Sign-in sandbox not found", 404);
    if (named[1] === "DELETE") {
      sandbox.isDestroyed = true;
      return jsonResponse({ auth_sandbox_id: sandbox.id, state: "destroyed" });
    }
    if (named[1] === "GET")
      return jsonResponse({
        state: sandbox.isLive ? "ready" : "destroyed",
        expires_at: ends(sandbox),
      });
    // A sandbox that has ended is left as it stands and answers its end, as
    // the connector answers one of the caller's own whatever its state.
    if (sandbox.isLive && !this.startedSandboxIds.has(sandbox.id)) {
      this.startedSandboxIds.add(sandbox.id);
      sandbox.endsAt = Math.min(
        sandbox.endsAt,
        this.clock.now() + AUTH_SANDBOX_SESSION_MS,
      );
    }
    return jsonResponse({ expires_at: ends(sandbox) });
  }

  private repositoryUrlOf(workspaceId: string): string {
    return `rest:https://backups.example.com/${OWNER_REPOSITORY_SEGMENT}/${workspaceId}/`;
  }

  private machineAnswer(
    machineId: string,
    action: string,
    body: JsonObject | null,
  ): Response {
    const machine = this.machines.find((each) => each.host_db_id === machineId);
    if (action === "release") {
      if (machine === undefined)
        return jsonResponse({ status: "already_released" });
      this.machines.splice(this.machines.indexOf(machine), 1);
      const stored = this.records.get(machine.agent_id);
      if (stored !== undefined && stored["state"] === "active") {
        if (stored["revision"] === 1 && stored["encrypted_secrets"] === null)
          this.records.delete(machine.agent_id);
        else this.writeRecord(machine.agent_id, { state: "destroyed" });
      }
      const shared = this.shares.get(machine.host_id);
      if (shared !== undefined) shared.state = "inactive";
      return jsonResponse({ status: "released" });
    }
    if (machine === undefined) return detail("No such workspace", 404);
    if (action === "") return jsonResponse(machine);
    if (action === "size-options")
      return jsonResponse({
        host_db_id: machine.host_db_id,
        plan_name: this.planName,
        ...this.sizeOptions,
      });
    if (action === "stop") {
      if (machine.status === "running") machine.status = "stopping";
      else if (machine.status !== "stopping" && machine.status !== "stopped")
        return detail(
          `Workspace is ${machine.status} and cannot be stopped right now`,
          409,
        );
      return jsonResponse({ ...machine, stop_kind: "owner" }, 202);
    }
    if (action === "start") {
      if (machine.status === "stopping")
        return detail(
          "Workspace is stopping and cannot be started right now; wait for it to reach stopped and retry",
          409,
        );
      if (machine.status === "stopped") {
        machine.status = "starting";
        machine.transition_error = null;
      }
      return jsonResponse({ ...machine, stop_kind: null }, 202);
    }
    if (machine.status === "starting")
      return detail(
        "Machine is starting; wait for the start to finish and retry the resize",
        409,
      );
    const units = body?.["target_memory_units"];
    if (typeof units === "number")
      machine.target_memory_units =
        units === machine.memory_units ? null : units;
    const disk = body?.["target_disk_gb"];
    if (typeof disk === "number") machine.target_disk_gb = disk;
    return jsonResponse(machine);
  }

  /** Retire a record as the connector does: refused while the workspace's
   * machine is leased, a bare record deleted, any other kept as destroyed. */
  private retireRecord(workspaceId: string): Response {
    if (this.machines.some((each) => each.agent_id === workspaceId))
      return jsonResponse(
        {
          detail: {
            code: "lease_active",
            message: `Workspace ${workspaceId} still holds a pool lease`,
          },
        },
        409,
      );
    const stored = this.records.get(workspaceId);
    if (stored === undefined || stored["state"] !== "active")
      return jsonResponse({
        status: stored === undefined ? "deleted" : "retired",
      });
    if (stored["revision"] === 1 && stored["encrypted_secrets"] === null) {
      this.records.delete(workspaceId);
      return jsonResponse({ status: "deleted" });
    }
    this.writeRecord(workspaceId, {
      state: "destroyed",
      destroyed_at: new Date(this.clock.now()).toISOString(),
    });
    return jsonResponse({ status: "retired" });
  }

  private putRecord(workspaceId: string, body: JsonObject): Response {
    const stored = this.records.get(workspaceId);
    const storedRevision = (stored?.["revision"] as number | undefined) ?? 0;
    if (body["revision"] !== storedRevision + 1)
      return jsonResponse(
        {
          detail: {
            code: "revision_conflict",
            message: "revision conflict",
            stored: stored ?? null,
          },
        },
        409,
      );
    if (typeof body["encrypted_secrets"] === "string") {
      const providerKind =
        stored === undefined || Object.hasOwn(body, "provider_kind")
          ? body["provider_kind"]
          : stored["provider_kind"];
      const refused = this.sealedWriteRefusal(
        body,
        !isImbueCloudProviderKind(String(providerKind)),
      );
      if (refused !== null) return refused;
    }
    const { sealing_key_check: _named, ...fields } = body;
    const written = {
      agent_id: workspaceId,
      color: null,
      hosting_device_id: null,
      device_label: "",
      restored_from_host_id: null,
      encrypted_secrets: null,
      destroyed_at: null,
      ...stored,
      ...fields,
    };
    this.records.set(workspaceId, written);
    return jsonResponse(written);
  }

  /** Who the browser's session is signed in as, as the accounts pages read it. */
  private identity(): JsonObject {
    return {
      signed_in: true,
      user_id: this.signedInUserId,
      email: OWNER_EMAIL,
      email_verified: this.isEmailVerified,
      display_name: this.displayName,
      profile_picture_url: this.profilePictureUrl,
    };
  }

  /** The account's own profile routes, each answering its identity record as it then stands. */
  private profileAnswer(
    line: string,
    body: JsonObject | null,
  ): Response | null {
    if (line === "PUT /accounts/api/profile" && body !== null) {
      const name = body["display_name"];
      if (typeof name === "string" && name.length > MAX_DISPLAY_NAME_LENGTH)
        return detail(
          `Display name must be at most ${MAX_DISPLAY_NAME_LENGTH} characters`,
          400,
        );
      this.displayName = typeof name === "string" ? name : null;
    } else if (line === "PUT /accounts/api/profile/picture") {
      this.profilePictureUrl = `https://pictures.example/${this.signedInUserId}-${this.uploadedPictures.length}.jpg`;
    } else if (line === "DELETE /accounts/api/profile/picture") {
      this.profilePictureUrl = null;
    } else {
      return null;
    }
    return jsonResponse({
      user_id: this.signedInUserId,
      email: OWNER_EMAIL,
      display_name: this.displayName,
      profile_picture_url: this.profilePictureUrl,
    });
  }

  private account(): JsonObject {
    return {
      user_id: this.signedInUserId,
      email: OWNER_EMAIL,
      display_name: this.displayName,
      profile_picture_url: this.profilePictureUrl,
      plan_name: this.planName,
      available_plans: ["explorer", "ally"],
      entitlements: {
        max_active_machine_units: 80,
        max_total_machine_disk_gb: 1400,
      },
      usage: {
        active_machine_units: this.machines
          .filter((machine) => machine.status !== "stopped")
          .reduce((total, machine) => total + machine.memory_units, 0),
        total_machine_disk_gb: this.machines.reduce(
          (total, machine) => total + machine.disk_gb,
          0,
        ),
      },
    };
  }
}
