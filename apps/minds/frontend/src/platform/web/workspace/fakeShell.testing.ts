// A workspace's shell for the web adapter's own tests: the workspace routes
// a current template serves, with the state each keeps, behind a
// `FakeGateway`. A route answers as the template's does where the front
// end's shared methods read its answer.

import { createHash } from "node:crypto";
import { jsonResponse } from "../../../testing";
import type { JsonObject } from "../../result";
import type {
  BackupLease,
  BackupRuns,
  BackupSnapshotEntry,
  BackupState,
} from "../../workspace/backups";
import type { UpdateActivity } from "../../workspace/updateRecords";
import {
  updateRunDocument,
  updateStateDocument,
} from "../../workspace/updateState.testing";
import type { WorkspaceRequest } from "./fakeGateway.testing";

export const EVERY_WORKSPACE_OPERATION = [
  "sharing.read",
  "sharing.grants.write",
  "profile.write",
  "timezone.write",
  "backups.read",
  "backups.destination.write",
  "backups.credentials.read",
  "backups.verification.write",
  "backups.run.start",
  "backups.settings.write",
  "backups.snapshots.read",
  "backups.export.start",
  "backups.export.read",
  "update.read",
  "update.start",
  "update.settings.write",
  "update.schedule.write",
  "update.schedule.cancel",
  "update.schedule.refresh",
  "update.skip",
  "update.dismiss",
  "suggestions.read",
  "suggestions.write",
  "cloud_connections.read",
  "cloud_connections.write",
  "apps.read",
  "wallpaper.read",
  "chats.message.send",
];

/** The text of the `restic.env` a workspace writes for Imbue Cloud storage
 * it was handed, with the password it made for the repository. */
export function resticEnvOf(repositoryUrl: string, token: string): string {
  return `RESTIC_REPOSITORY=${repositoryUrl}\nRESTIC_PASSWORD=made-in-the-workspace\nRESTIC_REST_PASSWORD=${token}\n`;
}

/** The `restic.env` a workspace installs for storage of the user's own: what
 * they named, and a password it makes itself. */
export function ownStorageEnvOf(
  repository: string,
  backendEnv: Readonly<Record<string, string>>,
): string {
  const backendLines = Object.entries(backendEnv)
    .map(([key, value]) => `${key}=${value}\n`)
    .join("");
  return `RESTIC_REPOSITORY=${repository}\n${backendLines}RESTIC_PASSWORD=made-in-the-workspace\n`;
}

/** The digest a workspace answers of the credentials it uses. */
export function digestOf(envText: string | null): string {
  return envText === null
    ? ""
    : createHash("sha256").update(envText).digest("hex");
}

/** The feed update settings name; null for a workspace that holds none, and
 * for settings that name no feed, as a tier that publishes none has them. */
function feedOf(settings: JsonObject | null): string | null {
  const feed = settings?.["feed_base_url"];
  return typeof feed === "string" && feed !== "" ? feed : null;
}

const EMPTY_GRANTS = {
  workspace: { users: [], emails: [], email_domains: [] },
  services: {},
};

const NOT_CONFIGURED_REFUSAL = jsonResponse(
  {
    detail: "This workspace's backups are not set up.",
    code: "BACKUPS_NOT_CONFIGURED",
  },
  409,
);

export class FakeShell {
  /** The operations the workspace's status names. */
  operations: string[] = [...EVERY_WORKSPACE_OPERATION];
  compatibility = 1;
  /** Every request the shell received, as "METHOD path". */
  readonly lines: string[] = [];
  profile: JsonObject | null = null;
  zone: string | null = null;
  updateSettings: JsonObject | null = null;
  /** What the workspace says its update is doing. */
  updateActivity: UpdateActivity = "IDLE";
  /** What the workspace says of the run it shows, over a run that names
   * nothing; null when it shows none. */
  updateRun: JsonObject | null = null;
  /** The version of the workspace's checkout. */
  installedVersion = "minds-v0.4.0";
  private updateStateCount = 0;
  /** How the document the workspace was created with stands; null for a
   * template from before the initial data, whose status has no such member. */
  initialData: JsonObject | null = {
    state: "APPLIED",
    detail: "",
    applied_at: 1_800_000_000,
  };
  /** Where the workspace's backups go. */
  destination: BackupState["destination"] = "NONE";
  /** The text of the `restic.env` the workspace uses; null when it uses none. */
  resticEnv: string | null = null;
  /** The `restic.env` the workspace moved aside when its backups were
   * turned off, which it uses again when they are turned on. */
  keptResticEnv: string | null = null;
  /** How the setup stands, where the destination and the credentials do
   * not say it: an attempt that is running, or one that failed. */
  setupOverride: {
    state: BackupState["setup"]["state"];
    detail: string;
  } | null = null;
  isVerificationEnabled = true;
  /** Who holds the backup lease; null when nobody does. */
  lease: BackupLease | null = null;
  /** How the backup runs stand, for a workspace whose backups are set up. */
  runs: BackupRuns = {
    state: "UP_TO_DATE",
    last_success_at: 1_800_000_000,
    last_failure_at: null,
    failure_detail: "",
  };
  intervalSeconds = 3600;
  /** The backups the repository holds, newest first. */
  snapshots: BackupSnapshotEntry[] = [];
  /** How many backups were asked for. */
  backupRunsAsked = 0;
  /** What the export route refuses a download with; null when it reserves one. */
  exportRefusal: { status: number; code: string } | null = null;
  /** The backups a download was reserved for, in order. */
  readonly exportsReserved: string[] = [];
  /** The workspace's registered apps, as its apps route answers them. */
  apps: JsonObject[] = [];
  /** The workspace's wallpaper; null for a first desktop that wears its
   * theme's default. */
  wallpaper: { bytes: Uint8Array; contentType: string } | null = null;
  suggestions = {
    is_next_step_suggestions_enabled: true,
    is_new_chat_suggestions_enabled: true,
  };
  cloudConnections = { is_enabled: false };
  grants: JsonObject = EMPTY_GRANTS;
  skippedTarget: JsonObject | null = null;
  /** The version the workspace's release channel is on, as it last read it. */
  channelTemplateRef = "minds-v0.4.1";
  /** The channel that version was read for. The workspace's dispatcher
   * reads the version of the channel its settings name, off the feed they
   * name, within a minute of being given them (`readChannelVersion`). */
  channelVersionChannel = "stable";
  /** The feed that version was read off: the one the workspace's first
   * settings name, until it reads another's. Null before it holds any. */
  channelVersionFeedBaseUrl: string | null = null;

  /** The messages passed on to the workspace's chats, oldest first. A
   * template from before the route names no `chats.message.send`, and
   * answers the route a 404. */
  readonly chatMessages: {
    chatId: string;
    message: unknown;
    messageId: unknown;
  }[] = [];

  /** The request the shell never answers, as "METHOD path": where a tab
   * that was closed stopped. Null answers everything. */
  holdAt: string | null = null;

  readonly answer = (
    request: WorkspaceRequest,
  ): Response | Promise<Response> => {
    const url = new URL(request.url);
    const line = `${request.method} ${url.pathname}`;
    this.lines.push(line);
    if (line === this.holdAt) return new Promise(() => undefined);
    const chat = /^POST \/api\/workspace\/chats\/([^/]+)\/message$/.exec(line);
    if (chat !== null && this.operations.includes("chats.message.send")) {
      const body =
        typeof request.init.body === "string"
          ? (JSON.parse(request.init.body) as JsonObject)
          : {};
      this.chatMessages.push({
        chatId: decodeURIComponent(chat[1]),
        message: body["message"],
        messageId: body["message_id"],
      });
      return jsonResponse({ status: "ok" });
    }
    return this.answerOf(line, request);
  };

  /** The workspace's account of its updates, as its update read and each
   * write of its update routes answer it. Each one is worked out later than
   * the one before. */
  private updateState(): JsonObject {
    this.updateStateCount += 1;
    const channelVersion = this.channelVersion();
    // A workspace that holds no version for the channel its settings name
    // knows of no release to skip or to arm for.
    const isSkipped =
      channelVersion !== null &&
      this.skippedTarget?.["target_ref"] === this.channelTemplateRef;
    return updateStateDocument({
      as_of: 1_800_000_000 + this.updateStateCount,
      installed_version: this.installedVersion,
      settings: this.updateSettings,
      channel_version: channelVersion,
      activity: this.updateActivity,
      run: this.updateRun === null ? null : updateRunDocument(this.updateRun),
      is_update_skipped: isSkipped,
      // As the workspace's dispatcher decides it: auto-update is on for
      // the workspace, it is behind its channel, and nothing stands in the way.
      will_self_arm:
        (this.updateSettings?.["is_auto_update_enabled_here"] ??
          this.updateSettings?.["is_auto_update_enabled"]) === true &&
        channelVersion !== null &&
        this.installedVersion !== this.channelTemplateRef &&
        this.updateActivity === "IDLE" &&
        !isSkipped,
      is_backup_configured: this.resticEnv !== null,
      allowed_actions: ["START", "SCHEDULE", ...(isSkipped ? [] : ["SKIP"])],
    });
  }

  private answerOf(line: string, request: WorkspaceRequest): Response {
    const body =
      typeof request.init.body === "string"
        ? (JSON.parse(request.init.body) as JsonObject)
        : {};
    switch (line) {
      case "GET /api/health":
        return jsonResponse({ status: "ok" });
      case "GET /api/workspace/status":
        return jsonResponse({
          schema: 1,
          template_ref: this.installedVersion,
          operations: this.operations,
          compatibility: this.compatibility,
          ...(this.initialData === null
            ? {}
            : { initial_data: this.initialData }),
        });
      case "PUT /api/workspace/profile":
        this.profile = body;
        return jsonResponse({ is_written: true });
      case "PUT /api/workspace/timezone": {
        const isWritten = this.zone === null;
        if (isWritten) this.zone = String(body["zone"]);
        return jsonResponse({ zone: this.zone, is_written: isWritten });
      }
      case "GET /api/workspace/update":
        return jsonResponse(this.updateState());
      case "PUT /api/workspace/update/settings":
        // As the route does: a setting of the workspace's own that a
        // request leaves out keeps its stored value.
        this.updateSettings = {
          ...Object.fromEntries(
            Object.entries(this.updateSettings ?? {}).filter(([name]) =>
              name.endsWith("_here"),
            ),
          ),
          ...body,
        };
        this.channelVersionFeedBaseUrl ??= feedOf(this.updateSettings);
        return jsonResponse({ state: this.updateState() });
      case "POST /api/workspace/update/skip":
        this.skippedTarget = {
          target_ref: body["target_ref"],
          skipped_at: body["skipped_at"],
        };
        return jsonResponse({ is_cancelled: false, state: this.updateState() });
      case "GET /api/workspace/backups":
        return jsonResponse(this.backupState());
      case "PUT /api/workspace/backups/destination":
        return this.writeDestination(body);
      case "GET /api/workspace/backups/credentials":
        return jsonResponse({
          env_text: this.resticEnv ?? "",
          digest: digestOf(this.resticEnv),
        });
      case "PUT /api/workspace/backups/verification":
        this.isVerificationEnabled = body["is_enabled"] === true;
        return jsonResponse({ is_enabled: this.isVerificationEnabled });
      case "POST /api/workspace/backups/runs":
        if (this.resticEnv === null) return NOT_CONFIGURED_REFUSAL.clone();
        this.backupRunsAsked += 1;
        this.runs = { ...this.runs, state: "RUNNING" };
        return jsonResponse(this.backupState(), 202);
      case "PUT /api/workspace/backups/settings":
        this.intervalSeconds = Number(body["interval_seconds"]);
        return jsonResponse(this.backupState());
      case "GET /api/workspace/backups/snapshots":
        return this.resticEnv === null
          ? NOT_CONFIGURED_REFUSAL.clone()
          : jsonResponse({ snapshots: this.snapshots });
      case "POST /api/workspace/backups/export": {
        if (this.exportRefusal !== null)
          return jsonResponse(
            {
              detail: "The download was not reserved.",
              code: this.exportRefusal.code,
            },
            this.exportRefusal.status,
          );
        const snapshotId = String(body["snapshot_id"]);
        this.exportsReserved.push(snapshotId);
        const exportId = `export-${this.exportsReserved.length}`;
        return jsonResponse(
          {
            export_id: exportId,
            path: `/api/workspace/backups/export?export=${exportId}`,
            total_size_bytes: null,
          },
          201,
        );
      }
      case "GET /api/workspace/apps":
        return jsonResponse({ apps: this.apps });
      case "GET /api/workspace/wallpaper":
        return this.wallpaper === null
          ? new Response(null, { status: 204 })
          : new Response(this.wallpaper.bytes as unknown as BodyInit, {
              status: 200,
              headers: { "Content-Type": this.wallpaper.contentType },
            });
      case "GET /api/workspace/suggestions":
        return jsonResponse(this.suggestions);
      case "PUT /api/workspace/suggestions":
        this.suggestions = { ...this.suggestions, ...body };
        return jsonResponse(this.suggestions);
      case "GET /api/workspace/cloud-connections":
        return jsonResponse(this.cloudConnections);
      case "PUT /api/workspace/cloud-connections":
        this.cloudConnections = { is_enabled: body["is_enabled"] === true };
        return jsonResponse(this.cloudConnections);
      case "GET /api/workspace/sharing":
        return this.sharing();
      case "PUT /api/workspace/sharing/grants":
        this.grants = (body["grants"] as JsonObject | undefined) ?? body;
        return this.sharing();
      default:
        return jsonResponse({ detail: `no route for ${line}` }, 404);
    }
  }

  /** As the route does: the version the workspace kept is answered for the
   * channel and the feed its settings name, and not at all for a workspace
   * that holds no update settings, or whose settings name another channel,
   * another feed, or no feed. */
  private channelVersion(): JsonObject | null {
    const feed = feedOf(this.updateSettings);
    if (
      feed === null ||
      feed !== this.channelVersionFeedBaseUrl ||
      this.updateSettings?.["channel"] !== this.channelVersionChannel
    )
      return null;
    return {
      channel: this.channelVersionChannel,
      template_ref: this.channelTemplateRef,
      read_at: 1_700_000_000,
      checked_at: 1_700_000_000,
      error: "",
    };
  }

  /** The dispatcher's next minute: the workspace reads the version of the
   * channel its settings name, off the feed they name, which has it on
   * `templateRef`. A workspace that holds no update settings, or whose
   * settings name no feed, reads none. */
  readChannelVersion(templateRef: string): void {
    const channel = this.updateSettings?.["channel"];
    const feed = feedOf(this.updateSettings);
    if (typeof channel !== "string" || feed === null) return;
    this.channelVersionChannel = channel;
    this.channelVersionFeedBaseUrl = feed;
    this.channelTemplateRef = templateRef;
  }

  /** What the workspace says of its backups. */
  backupState(): BackupState {
    const isConfigured = this.resticEnv !== null;
    const setup =
      this.setupOverride ??
      (this.destination === "NONE"
        ? { state: "NONE" as const, detail: "" }
        : isConfigured
          ? { state: "READY" as const, detail: "" }
          : {
              state: "AWAITING_STORAGE" as const,
              detail:
                "This workspace holds no storage credentials for the destination.",
            });
    return {
      destination: this.destination,
      setup: {
        ...setup,
        started_at: null,
        finished_at: null,
        retry_at: null,
      },
      is_configured: isConfigured,
      is_verification_enabled: this.isVerificationEnabled,
      repository: this.resticEnv?.match(/^RESTIC_REPOSITORY=(.*)$/m)?.[1] ?? "",
      credentials_digest: digestOf(this.resticEnv),
      lease: this.lease,
      runs: isConfigured ? this.runs : null,
      settings: { interval_seconds: this.intervalSeconds },
    };
  }

  /** The destination's route, as far as the web's code relies on it: a
   * change is refused while the lease is held, backups turned off keep
   * their credentials aside, and a destination named with no storage is
   * installed from what was kept. */
  private writeDestination(body: JsonObject): Response {
    if (this.lease !== null)
      return jsonResponse(
        {
          detail: `The backup lease is held by ${this.lease.holder}.`,
          code: "BACKUP_OPERATION_RUNNING",
          lease: this.lease,
        },
        409,
      );
    const destination = String(body["destination"]);
    if (destination === "NONE") {
      this.keptResticEnv = this.resticEnv ?? this.keptResticEnv;
      this.resticEnv = null;
      this.destination = "NONE";
      return jsonResponse(this.backupState());
    }
    if (destination === "OWN_STORAGE") {
      const storage = body["own_storage"] as
        | { repository: string; backend_env: Record<string, string> }
        | undefined;
      if (storage === undefined)
        return jsonResponse(
          { detail: "no storage was named", code: "INVALID_DESTINATION" },
          400,
        );
      this.destination = "OWN_STORAGE";
      this.resticEnv = ownStorageEnvOf(storage.repository, storage.backend_env);
      return jsonResponse(this.backupState(), 202);
    }
    if (destination !== "IMBUE_CLOUD")
      return jsonResponse(
        { detail: "no such destination", code: "INVALID_DESTINATION" },
        400,
      );
    this.destination = "IMBUE_CLOUD";
    const storage = body["imbue_cloud_storage"] as
      { repository_url: string; rest_password: string } | undefined;
    if (storage !== undefined)
      this.resticEnv = resticEnvOf(
        storage.repository_url,
        storage.rest_password,
      );
    else if (this.resticEnv === null && this.keptResticEnv !== null)
      this.resticEnv = this.keptResticEnv;
    return jsonResponse(this.backupState(), 202);
  }

  private sharing(): Response {
    return jsonResponse({
      is_shared: true,
      grants: this.grants,
      grants_error: "",
      shareable_apps: [
        {
          name: "web",
          label: "web-r4nd",
          display_name: "Web",
          is_system: false,
        },
      ],
    });
  }
}
