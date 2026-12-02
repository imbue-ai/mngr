// Stand-ins for what a shared backup method talks to: a workspace that serves
// the backup routes, and the repositories the connector keeps.

import { forwardedResponse } from "../../testing";
import type {
  BackupRepositoryCredentials,
  BackupRoomFreed,
  ConnectorBackupRepositories,
} from "../connector/backupRepositories";
import type { ClientResult } from "../result";
import type { BackupLease, BackupState } from "./backups";
import { createWorkspaceRoutes } from "./routes";

export const BACKUP_OPERATIONS = [
  "backups.read",
  "backups.destination.write",
  "backups.credentials.read",
  "backups.verification.write",
  "backups.run.start",
  "backups.settings.write",
  "backups.snapshots.read",
  "backups.export.start",
  "backups.export.read",
];

export const GET_BACKUPS = "GET /api/workspace/backups";
export const PUT_DESTINATION = "PUT /api/workspace/backups/destination";
export const GET_CREDENTIALS = "GET /api/workspace/backups/credentials";
export const PUT_VERIFICATION = "PUT /api/workspace/backups/verification";
export const POST_RUNS = "POST /api/workspace/backups/runs";
export const PUT_SETTINGS = "PUT /api/workspace/backups/settings";
export const GET_SNAPSHOTS = "GET /api/workspace/backups/snapshots";
export const POST_EXPORT = "POST /api/workspace/backups/export";

/** A workspace whose backups go to Imbue Cloud and are set up, unless
 * `overrides` say otherwise. */
export function backupState(
  overrides: Partial<Omit<BackupState, "setup">> & {
    setup?: Partial<BackupState["setup"]>;
  } = {},
): BackupState {
  return {
    destination: "IMBUE_CLOUD",
    is_configured: true,
    is_verification_enabled: true,
    repository: "rest:https://backups.example.com/user/workspace/",
    credentials_digest: "a".repeat(64),
    lease: null,
    runs: null,
    settings: null,
    ...overrides,
    setup: {
      state: "READY",
      detail: "",
      started_at: 1_800_000_000,
      finished_at: 1_800_000_060,
      retry_at: null,
      ...overrides.setup,
    },
  };
}

/** A workspace that chose Imbue Cloud and holds no storage for it. */
export function awaitingStorageState(): BackupState {
  return backupState({
    is_configured: false,
    repository: "",
    credentials_digest: "",
    setup: {
      state: "AWAITING_STORAGE",
      detail:
        "This workspace holds no storage credentials for the destination.",
      started_at: null,
      finished_at: null,
    },
  });
}

/** The backup lease as `holder` holds it, with a long time left to run. */
export function heldLease(holder: string): BackupLease {
  return {
    holder,
    taken_at: 1_800_000_000,
    expires_at: Number.MAX_SAFE_INTEGER,
  };
}

/** The destination route's refusal while `lease` is held. */
export function leaseHeldRefusal(lease: BackupLease): Response {
  return forwardedResponse(
    {
      detail: `The backup lease is held by ${lease.holder}.`,
      code: "BACKUP_OPERATION_RUNNING",
      lease,
    },
    409,
  );
}

export type RouteAnswer = Response | "UNANSWERED";

/** A workspace behind a fetcher that records each request. A route answers
 * its answers in turn, and then the last. */
export class FakeBackupWorkspace {
  readonly sent: Array<{ line: string; body: unknown }> = [];
  /** What the workspace answers its status with: the backup routes, by default. */
  status: (() => Response) | "UNANSWERED" = () =>
    forwardedResponse({
      schema: 1,
      template_ref: "minds-v1.2.3",
      operations: BACKUP_OPERATIONS,
      compatibility: 1,
    });
  private readonly answers = new Map<string, RouteAnswer[]>();

  readonly routes = createWorkspaceRoutes(
    () => async (path, init) => {
      const method = init?.method ?? "GET";
      if (path === "/api/workspace/status") {
        if (this.status === "UNANSWERED")
          throw new TypeError("Failed to fetch");
        return this.status();
      }
      const line = `${method} ${path}`;
      this.sent.push({
        line,
        body:
          typeof init?.body === "string"
            ? (JSON.parse(init.body) as unknown)
            : undefined,
      });
      const queue = this.answers.get(line) ?? [];
      const answer = queue.length > 1 ? queue.shift() : queue[0];
      if (answer === undefined || answer === "UNANSWERED")
        throw new TypeError("Failed to fetch");
      return answer.clone();
    },
    () => null,
    "UPDATE_APP",
  );

  answer(line: string, ...answers: RouteAnswer[]): void {
    this.answers.set(line, answers);
  }

  /** Answer a route with each of `states` in turn, as backup states. */
  answerStates(line: string, ...states: BackupState[]): void {
    this.answer(line, ...states.map((state) => forwardedResponse(state)));
  }

  get lines(): string[] {
    return this.sent.map((request) => request.line);
  }

  /** The body of each request of `line`, in order. */
  bodiesOf(line: string): unknown[] {
    return this.sent
      .filter((request) => request.line === line)
      .map((request) => request.body);
  }
}

export const NO_ROOM_REFUSAL: ClientResult<never> = {
  ok: false,
  status: 403,
  body: {
    detail: { code: "quota_exceeded", message: "storage quota exceeded" },
  },
  answeredBy: "upstream",
};

/** The connector's repositories of one account, recording what is asked. */
export class FakeRepositories implements ConnectorBackupRepositories {
  readonly createdFor: string[] = [];
  /** What each create answers, in turn, and then the last; a repository's
   * credentials when empty. */
  creates: Array<ClientResult<BackupRepositoryCredentials>> = [];
  /** What each request to free room answers, in turn; nothing left to free
   * when empty. */
  roomFreed: Array<ClientResult<BackupRoomFreed>> = [];
  freeRoomCount = 0;
  /** The workspaces each request to free room was told to leave alone. */
  readonly leftAlone: string[][] = [];

  create(
    workspaceId: string,
  ): Promise<ClientResult<BackupRepositoryCredentials>> {
    this.createdFor.push(workspaceId);
    const answer =
      this.creates.length > 1 ? this.creates.shift() : this.creates[0];
    return Promise.resolve(
      answer ?? {
        ok: true,
        status: 200,
        body: {
          workspace_id: workspaceId,
          repository_url: `rest:https://backups.example.com/user/${workspaceId}/`,
          rest_username: workspaceId,
          rest_password: `token-${this.createdFor.length}`,
        },
      },
    );
  }

  freeRoom(
    leftAlone: ReadonlySet<string>,
  ): Promise<ClientResult<BackupRoomFreed>> {
    this.freeRoomCount += 1;
    this.leftAlone.push([...leftAlone]);
    return Promise.resolve(
      this.roomFreed.shift() ?? {
        ok: true,
        status: 200,
        body: { is_freed: false },
      },
    );
  }
}
