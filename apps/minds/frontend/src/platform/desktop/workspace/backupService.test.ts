import { describe, expect, it } from "vitest";
import {
  forwardedResponse,
  jsonResponse,
  olderTemplateStatusResponse,
  workspaceOptionsData,
  workspaceStatusResponse,
} from "../../../testing";
import { operationEnd } from "../../lifecycle/operation";
import {
  BACKUP_OPERATIONS,
  awaitingStorageState,
  backupState,
  leaseHeldRefusal,
} from "../../workspace/backups.testing";
import { NEWER_WORKSPACE_SENTENCE } from "../../workspace/routes";
import { createDesktopAdapter } from "../adapter";
import { RecordingBackend, requestLine } from "../recordingBackend.testing";
import { createDesktopBackupService } from "./backupService";
import { createDesktopWorkspaceRoutes } from "./routes";

const AGENT = "agent-0123456789abcdef0123456789abcdef";
const ACCOUNT = "user-1";
const SHELL = `/ui/api/passthrough/workspace/${AGENT}/system_interface`;
const CONNECTOR = `/ui/api/passthrough/connector/${ACCOUNT}`;
const STATUS = `GET ${SHELL}/api/workspace/status`;
const OPTIONS = `GET /ui/api/workspaces/${AGENT}/options`;
const READ_BACKUPS = `GET ${SHELL}/api/workspace/backups`;
const WRITE_DESTINATION = `PUT ${SHELL}/api/workspace/backups/destination`;
const WRITE_VERIFICATION = `PUT ${SHELL}/api/workspace/backups/verification`;
const VERIFICATION_WRITTEN = `POST /ui/api/workspaces/${AGENT}/backup-verification/written`;
const CREATE_REPOSITORY = `POST ${CONNECTOR}/backups/repositories`;
const LIST_REPOSITORIES = `GET ${CONNECTOR}/backups/repositories`;
const LIST_RECORDS = `GET ${CONNECTOR}/sync/records`;
const DELETE_REPOSITORY = `DELETE ${CONNECTOR}/backups/repositories`;
const EXPORTS_IN_FLIGHT = "GET /ui/api/backups/exports-in-flight";
const BACKUP_SERVICE = `/api/v1/workspaces/${AGENT}/backup-service`;
const OPERATION = `GET /api/v1/workspaces/operations/backup/${AGENT}`;
const STORE_URL = `rest:https://backups.example.com/${"f".repeat(32)}/${AGENT}/`;

const INITIALIZING = backupState({
  is_configured: false,
  credentials_digest: "",
  setup: { state: "INITIALIZING", finished_at: null },
});

type Answer = Response | "UNANSWERED";

/** A local backend that answers by "METHOD path": each of a line's answers in
 * turn, and then the last. A line with no answer is answered 404 by the
 * backend itself. */
function backendAnswering(
  answers: Record<string, Answer | Answer[]>,
): RecordingBackend {
  const backend = new RecordingBackend();
  const queues = new Map(
    Object.entries(answers).map(([line, answer]) => [
      line,
      Array.isArray(answer) ? [...answer] : [answer],
    ]),
  );
  backend.answer = (request) => {
    const queue = queues.get(requestLine(request)) ?? [];
    const answer = queue.length > 1 ? queue.shift() : queue[0];
    if (answer === "UNANSWERED") throw new TypeError("Failed to fetch");
    return (answer ?? jsonResponse({ error: "no such route" }, 404)).clone();
  };
  return backend;
}

/** The desktop adapter over such a backend. */
function desktop(answers: Record<string, Answer | Answer[]>) {
  const backend = backendAnswering(answers);
  return {
    backups: createDesktopAdapter(backend.transport).workspace.backupService,
    sent: backend.sent,
    lines: () => backend.lines(),
    schedule: backend.schedule,
    endWaits: () => backend.endWaits(),
  };
}

const OLDER_TEMPLATE = olderTemplateStatusResponse();

/** The backend's answer about a workspace under `ACCOUNT`, or under none. */
function optionsUnder(isUnderAccount: boolean): Response {
  return jsonResponse(
    workspaceOptionsData({
      agent_id: AGENT,
      current_account: isUnderAccount
        ? { user_id: ACCOUNT, email: "owner@example.com", display_name: null }
        : null,
    }),
  );
}

const IMBUE_CLOUD = { backup_provider: "IMBUE_CLOUD", api_key_env: "" };

describe("the desktop's backup service: turning backups on", () => {
  it("names Imbue Cloud to a workspace that sets up its own backups, and asks the connector nothing when it kept credentials", async () => {
    const { backups, sent, lines } = desktop({
      [STATUS]: workspaceStatusResponse(BACKUP_OPERATIONS),
      [READ_BACKUPS]: forwardedResponse(
        backupState({ destination: "NONE", is_configured: false }),
      ),
      [WRITE_DESTINATION]: forwardedResponse(INITIALIZING, 202),
    });

    const started = await backups.configure(AGENT, IMBUE_CLOUD);
    if (!started.ok) throw new Error("the change was refused");

    expect(await operationEnd(started.body)).toEqual({
      ok: true,
      status: 200,
      body: { outcome: "done" },
    });
    expect(lines()).toEqual([STATUS, READ_BACKUPS, WRITE_DESTINATION]);
    expect(sent[2].body).toEqual({ destination: "IMBUE_CLOUD" });
  });

  it("supplies storage, under the workspace's account, to a workspace that then awaits it", async () => {
    const { backups, sent, lines } = desktop({
      [STATUS]: workspaceStatusResponse(BACKUP_OPERATIONS),
      [WRITE_DESTINATION]: [
        forwardedResponse(awaitingStorageState(), 202),
        forwardedResponse(INITIALIZING, 202),
      ],
      [OPTIONS]: optionsUnder(true),
      [READ_BACKUPS]: forwardedResponse(awaitingStorageState()),
      [CREATE_REPOSITORY]: forwardedResponse({
        workspace_id: AGENT,
        repository_url: STORE_URL,
        rest_username: AGENT,
        rest_password: "token",
      }),
    });

    const started = await backups.configure(AGENT, IMBUE_CLOUD);
    if (!started.ok) throw new Error("the change was refused");

    expect(await operationEnd(started.body)).toMatchObject({
      body: { outcome: "done" },
    });
    expect(lines()).toEqual([
      STATUS,
      READ_BACKUPS,
      WRITE_DESTINATION,
      OPTIONS,
      READ_BACKUPS,
      CREATE_REPOSITORY,
      WRITE_DESTINATION,
    ]);
    expect(sent[5].body).toEqual({ workspace_id: AGENT });
    expect(sent[6].body).toEqual({
      destination: "IMBUE_CLOUD",
      imbue_cloud_storage: {
        repository_url: STORE_URL,
        rest_username: AGENT,
        rest_password: "token",
      },
    });
  });

  /** A full plan with two destroyed workspaces' backups, which has room once
   * one of them is deleted. */
  function fullPlan(): Record<string, Answer | Answer[]> {
    const repository = (workspaceId: string) => ({
      workspace_id: workspaceId,
      repository_url: `rest:https://backups.example.com/u/${workspaceId}/`,
      used_bytes: 10,
      created_at: "2026-01-01T00:00:00Z",
    });
    return {
      [STATUS]: workspaceStatusResponse(BACKUP_OPERATIONS),
      [WRITE_DESTINATION]: [
        forwardedResponse(awaitingStorageState(), 202),
        forwardedResponse(INITIALIZING, 202),
      ],
      [OPTIONS]: optionsUnder(true),
      [READ_BACKUPS]: forwardedResponse(awaitingStorageState()),
      [CREATE_REPOSITORY]: [
        forwardedResponse(
          { detail: { code: "quota_exceeded", message: "no room" } },
          403,
        ),
        forwardedResponse({
          workspace_id: AGENT,
          repository_url: STORE_URL,
          rest_username: AGENT,
          rest_password: "token",
        }),
      ],
      [LIST_REPOSITORIES]: forwardedResponse([
        repository("agent-oldest"),
        repository("agent-newer"),
      ]),
      [LIST_RECORDS]: forwardedResponse({
        records: [
          {
            agent_id: "agent-oldest",
            state: "destroyed",
            destroyed_at: "2026-02-01T00:00:00Z",
          },
          {
            agent_id: "agent-newer",
            state: "destroyed",
            destroyed_at: "2026-03-01T00:00:00Z",
          },
        ],
        shared_agent_ids: [],
        shared_with_me_matches: null,
      }),
      [`${DELETE_REPOSITORY}/agent-oldest`]: forwardedResponse({
        status: "deleted",
      }),
      [`${DELETE_REPOSITORY}/agent-newer`]: forwardedResponse({
        status: "deleted",
      }),
    };
  }

  it("frees room through the connector when the plan is full, and asks again", async () => {
    const { backups, lines } = desktop({
      ...fullPlan(),
      [EXPORTS_IN_FLIGHT]: jsonResponse({ workspace_ids: [] }),
    });

    const started = await backups.configure(AGENT, IMBUE_CLOUD);
    if (!started.ok) throw new Error("the change was refused");

    expect(await operationEnd(started.body)).toMatchObject({
      body: { outcome: "done" },
    });
    expect(lines().slice(5).sort()).toEqual(
      [
        CREATE_REPOSITORY,
        EXPORTS_IN_FLIGHT,
        LIST_REPOSITORIES,
        LIST_RECORDS,
        `${DELETE_REPOSITORY}/agent-oldest`,
        CREATE_REPOSITORY,
        // Room was freed, so the workspace is read again before the write.
        READ_BACKUPS,
        WRITE_DESTINATION,
      ].sort(),
    );
    expect(lines().slice(-2)).toEqual([READ_BACKUPS, WRITE_DESTINATION]);
  });

  it("frees room around a destroyed workspace's backup that this computer is downloading", async () => {
    const { backups, lines } = desktop({
      ...fullPlan(),
      [EXPORTS_IN_FLIGHT]: jsonResponse({ workspace_ids: ["agent-oldest"] }),
    });

    const started = await backups.configure(AGENT, IMBUE_CLOUD);
    if (!started.ok) throw new Error("the change was refused");

    expect(await operationEnd(started.body)).toMatchObject({
      body: { outcome: "done" },
    });
    expect(lines().filter((line) => line.startsWith("DELETE"))).toEqual([
      `${DELETE_REPOSITORY}/agent-newer`,
    ]);
    // The backend is asked before anything is listed or deleted.
    expect(lines().indexOf(EXPORTS_IN_FLIGHT)).toBeLessThan(
      lines().indexOf(LIST_REPOSITORIES),
    );
  });

  it.each([
    {
      name: "does not answer",
      answer: (): Answer => "UNANSWERED",
      refusal: { ok: false, status: 0 },
    },
    {
      name: "answers a failure",
      answer: (): Answer => jsonResponse({ error: "Internal error" }, 500),
      refusal: {
        ok: false,
        status: 502,
        body: { code: "BACKUP_STORAGE_REQUEST_FAILED" },
      },
    },
    {
      name: "answers nothing that names the downloads",
      answer: (): Answer => jsonResponse({}),
      refusal: {
        ok: false,
        status: 502,
        body: { code: "BACKUP_STORAGE_REQUEST_FAILED" },
      },
    },
    {
      name: "refuses the window's lapsed login",
      answer: (): Answer => jsonResponse({ error: "Not authenticated" }, 401),
      refusal: { ok: false, status: 401, answeredBy: "backend" },
    },
  ])(
    "frees no room when the backend $name about what this computer is downloading",
    async ({ answer, refusal }) => {
      const { backups, lines } = desktop({
        ...fullPlan(),
        [EXPORTS_IN_FLIGHT]: answer(),
      });

      expect(await backups.configure(AGENT, IMBUE_CLOUD)).toMatchObject(
        refusal,
      );
      expect(lines().filter((line) => line.startsWith("DELETE"))).toEqual([]);
      expect(lines()).not.toContain(LIST_REPOSITORIES);
      expect(lines().filter((line) => line === CREATE_REPOSITORY)).toHaveLength(
        1,
      );
    },
  );

  it("refuses Imbue Cloud backups for a workspace under no account that then awaits storage, and names the destination it had again", async () => {
    const ownStorage = backupState({ destination: "OWN_STORAGE" });
    const { backups, sent, lines } = desktop({
      [STATUS]: workspaceStatusResponse(BACKUP_OPERATIONS),
      [READ_BACKUPS]: [
        forwardedResponse(ownStorage),
        forwardedResponse(awaitingStorageState()),
      ],
      [WRITE_DESTINATION]: [
        forwardedResponse(awaitingStorageState(), 202),
        forwardedResponse(ownStorage),
      ],
      [OPTIONS]: optionsUnder(false),
    });

    const started = await backups.configure(AGENT, IMBUE_CLOUD);

    expect(started).toMatchObject({
      ok: false,
      status: 409,
      body: { code: "BACKUP_ACCOUNT_MISSING" },
    });
    expect(lines()).toEqual([
      STATUS,
      READ_BACKUPS,
      WRITE_DESTINATION,
      OPTIONS,
      READ_BACKUPS,
      WRITE_DESTINATION,
    ]);
    expect(sent[5].body).toEqual({ destination: "OWN_STORAGE" });
  });

  it("names storage of the user's own with what they typed", async () => {
    const { backups, sent, lines } = desktop({
      [STATUS]: workspaceStatusResponse(BACKUP_OPERATIONS),
      [WRITE_DESTINATION]: forwardedResponse(INITIALIZING, 202),
    });

    const started = await backups.configure(AGENT, {
      backup_provider: "API_KEY",
      api_key_env: "RESTIC_REPOSITORY=s3:example\nAWS_ACCESS_KEY_ID=key\n",
    });

    expect(started.ok).toBe(true);
    expect(lines()).toEqual([STATUS, WRITE_DESTINATION]);
    expect(sent[1].body).toEqual({
      destination: "OWN_STORAGE",
      own_storage: {
        repository: "s3:example",
        backend_env: { AWS_ACCESS_KEY_ID: "key" },
      },
    });
  });

  it("refuses with the backup task that is running while the lease is held", async () => {
    const lease = { holder: "restore", taken_at: 1, expires_at: 2 };
    const { backups } = desktop({
      [STATUS]: workspaceStatusResponse(BACKUP_OPERATIONS),
      [READ_BACKUPS]: forwardedResponse(backupState({ lease })),
      [WRITE_DESTINATION]: leaseHeldRefusal(lease),
    });

    const started = await backups.configure(AGENT, IMBUE_CLOUD);

    expect(started).toMatchObject({
      ok: false,
      status: 409,
      body: {
        code: "BACKUP_OPERATION_RUNNING",
        error:
          "A restore is running in this workspace. Wait for it to finish, then try again.",
      },
    });
  });

  it("refuses a choice that names no destination, and sends the workspace nothing", async () => {
    const { backups, lines } = desktop({
      [STATUS]: workspaceStatusResponse(BACKUP_OPERATIONS),
    });

    const started = await backups.configure(AGENT, {
      backup_provider: "BOGUS",
      api_key_env: "",
    });

    expect(started).toMatchObject({
      ok: false,
      status: 400,
      body: { code: "BACKUP_CHOICE_INVALID" },
    });
    expect(lines()).toEqual([STATUS]);
  });

  it("has the backend run the setup for a workspace on a template from before its own setup, and watches it", async () => {
    const { backups, sent, lines, schedule, endWaits } = desktop({
      [STATUS]: OLDER_TEMPLATE,
      [`POST ${BACKUP_SERVICE}/configure`]: jsonResponse(
        { operation_id: AGENT, kind: "backup_configure" },
        202,
      ),
      [OPERATION]: [
        jsonResponse({ status: "RUNNING" }),
        jsonResponse({
          status: "FAILED",
          is_done: false,
          error: "bucket create: storage quota exceeded",
          failure_reason: "STORAGE_QUOTA_EXCEEDED",
        }),
      ],
    });
    const choice = {
      backup_provider: "API_KEY",
      api_key_env: "RESTIC_REPOSITORY=s3:example\n",
    };

    const started = await backups.configure(AGENT, choice, { schedule });
    if (!started.ok) throw new Error("the setup did not start");
    const end = operationEnd(started.body);
    await endWaits();
    await endWaits();

    expect(await end).toEqual({
      ok: true,
      status: 200,
      body: {
        outcome: "failed",
        error: "bucket create: storage quota exceeded",
        reason: "STORAGE_QUOTA_EXCEEDED",
      },
    });
    expect(lines()).toEqual([
      STATUS,
      `POST ${BACKUP_SERVICE}/configure`,
      OPERATION,
      OPERATION,
    ]);
    expect(sent[1].body).toEqual(choice);
  });

  it("keeps the backend's handler for a workspace that serves the routes of before its own setup", async () => {
    const { backups, lines, schedule } = desktop({
      [STATUS]: workspaceStatusResponse([
        "sharing.read",
        "backups.verification.write",
      ]),
      [`POST ${BACKUP_SERVICE}/configure`]: jsonResponse(
        { operation_id: AGENT, kind: "backup_configure" },
        202,
      ),
    });

    const started = await backups.configure(AGENT, IMBUE_CLOUD, { schedule });

    expect(started.ok).toBe(true);
    expect(lines()).toEqual([STATUS, `POST ${BACKUP_SERVICE}/configure`]);
  });

  it("answers the backend's refusal for a workspace on an older template", async () => {
    const { backups } = desktop({
      [STATUS]: OLDER_TEMPLATE,
      [`POST ${BACKUP_SERVICE}/configure`]: jsonResponse(
        { error: "Invalid backup_provider", code: "BACKUP_CHOICE_INVALID" },
        400,
      ),
    });

    const started = await backups.configure(AGENT, {
      backup_provider: "BOGUS",
      api_key_env: "",
    });

    expect(started).toMatchObject({
      ok: false,
      status: 400,
      body: { code: "BACKUP_CHOICE_INVALID" },
    });
  });

  it("asks the workspace again, and names the destination through its route, when the backend says it has taken up its own setup since", async () => {
    const { backups, lines, sent } = desktop({
      [STATUS]: [OLDER_TEMPLATE, workspaceStatusResponse(BACKUP_OPERATIONS)],
      [`POST ${BACKUP_SERVICE}/configure`]: jsonResponse(
        {
          error: "This workspace sets up its own backups.",
          code: "WORKSPACE_SETS_UP_ITS_OWN_BACKUPS",
        },
        409,
      ),
      [READ_BACKUPS]: forwardedResponse(
        backupState({ destination: "NONE", is_configured: false }),
      ),
      [WRITE_DESTINATION]: forwardedResponse(INITIALIZING, 202),
    });

    const started = await backups.configure(AGENT, IMBUE_CLOUD);
    if (!started.ok) throw new Error("the change did not start");

    expect(await operationEnd(started.body)).toMatchObject({
      ok: true,
      body: { outcome: "done" },
    });
    expect(lines()).toEqual([
      STATUS,
      `POST ${BACKUP_SERVICE}/configure`,
      STATUS,
      READ_BACKUPS,
      WRITE_DESTINATION,
    ]);
    expect(sent[4].body).toEqual({ destination: "IMBUE_CLOUD" });
  });

  it("answers the backend's refusal of a workspace that sets up its own backups when the workspace still names no route for them", async () => {
    const { backups, lines } = desktop({
      [STATUS]: OLDER_TEMPLATE,
      [`POST ${BACKUP_SERVICE}/configure`]: jsonResponse(
        {
          error: "This workspace sets up its own backups.",
          code: "WORKSPACE_SETS_UP_ITS_OWN_BACKUPS",
        },
        409,
      ),
    });

    const started = await backups.configure(AGENT, IMBUE_CLOUD);

    expect(started).toMatchObject({
      ok: false,
      status: 409,
      body: { code: "WORKSPACE_SETS_UP_ITS_OWN_BACKUPS" },
    });
    expect(lines()).toEqual([
      STATUS,
      `POST ${BACKUP_SERVICE}/configure`,
      STATUS,
    ]);
  });

  it("refuses a workspace whose compatibility number it does not know, and takes no older path", async () => {
    const { backups, lines } = desktop({
      [STATUS]: workspaceStatusResponse([], { compatibility: 2 }),
    });

    const started = await backups.configure(AGENT, IMBUE_CLOUD);

    expect(started).toEqual({
      ok: false,
      status: 409,
      body: {
        error: NEWER_WORKSPACE_SENTENCE,
        code: "NEWER_WORKSPACE",
        remedy: "UPDATE_APP",
      },
      answeredBy: "upstream",
    });
    expect(lines()).toEqual([STATUS]);
  });

  it("fails for a workspace that cannot be asked what it serves, and asks the backend for nothing", async () => {
    const { backups, lines } = desktop({ [STATUS]: "UNANSWERED" });

    const started = await backups.configure(AGENT, IMBUE_CLOUD);

    expect(started).toMatchObject({
      ok: false,
      status: 502,
      body: { code: "BACKUP_WORKSPACE_UNREACHED", detail: "Failed to fetch" },
    });
    expect(lines()).toEqual([STATUS]);
  });
});

describe("the desktop's backup service: turning backups off", () => {
  it("names no destination to a workspace that sets up its own backups", async () => {
    const { backups, sent, lines } = desktop({
      [STATUS]: workspaceStatusResponse(BACKUP_OPERATIONS),
      [WRITE_DESTINATION]: forwardedResponse(
        backupState({ destination: "NONE", is_configured: false }),
      ),
    });

    const started = await backups.disable(AGENT);
    if (!started.ok) throw new Error("expected an operation");

    expect(await operationEnd(started.body)).toEqual({
      ok: true,
      status: 200,
      body: { outcome: "done" },
    });
    expect(lines()).toEqual([STATUS, WRITE_DESTINATION]);
    expect(sent[1].body).toEqual({ destination: "NONE" });
  });

  it("has the backend turn them off for a workspace on an older template", async () => {
    const { backups, lines, schedule } = desktop({
      [STATUS]: OLDER_TEMPLATE,
      [`POST ${BACKUP_SERVICE}/disable`]: jsonResponse(
        { operation_id: AGENT, kind: "backup_configure" },
        202,
      ),
    });

    const started = await backups.disable(AGENT, { schedule });

    expect(started.ok).toBe(true);
    expect(lines()).toEqual([STATUS, `POST ${BACKUP_SERVICE}/disable`]);
  });

  it("refuses a workspace whose compatibility number it does not know, and takes no older path", async () => {
    const { backups, lines } = desktop({
      [STATUS]: workspaceStatusResponse([], { compatibility: 2 }),
    });

    const started = await backups.disable(AGENT);

    expect(started).toMatchObject({
      ok: false,
      status: 409,
      body: { error: NEWER_WORKSPACE_SENTENCE, code: "NEWER_WORKSPACE" },
    });
    expect(lines()).toEqual([STATUS]);
  });

  it("fails for a workspace that cannot be reached, and asks the backend for nothing", async () => {
    const { backups, lines } = desktop({ [STATUS]: "UNANSWERED" });

    const started = await backups.disable(AGENT);

    expect(started).toMatchObject({
      ok: false,
      status: 502,
      body: { code: "BACKUP_WORKSPACE_UNREACHED", detail: "Failed to fetch" },
    });
    expect(lines()).toEqual([STATUS]);
  });
});

describe("the desktop's backup service: verification", () => {
  it("writes the flag through the workspace's route, then tells the backend the value the workspace holds", async () => {
    const { backups, sent, lines } = desktop({
      [STATUS]: workspaceStatusResponse(BACKUP_OPERATIONS),
      [WRITE_VERIFICATION]: forwardedResponse({ is_enabled: false }),
      [VERIFICATION_WRITTEN]: jsonResponse({ ok: true }),
    });

    const result = await backups.setVerification(AGENT, { enabled: false });

    expect(result).toEqual({
      ok: true,
      status: 200,
      body: { is_enabled: false },
    });
    expect(lines()).toEqual([STATUS, WRITE_VERIFICATION, VERIFICATION_WRITTEN]);
    expect(sent[1].body).toEqual({ is_enabled: false });
    expect(sent[2].body).toEqual({ is_enabled: false });
  });

  it.each([
    {
      name: "refuses to record it",
      answer: (): Answer => jsonResponse({ error: "Internal error" }, 500),
    },
    { name: "does not answer", answer: (): Answer => "UNANSWERED" },
  ])(
    "answers the flag the workspace took when the backend $name",
    async ({ answer }) => {
      const { backups, lines } = desktop({
        [STATUS]: workspaceStatusResponse(BACKUP_OPERATIONS),
        [WRITE_VERIFICATION]: forwardedResponse({ is_enabled: true }),
        [VERIFICATION_WRITTEN]: answer(),
      });

      const result = await backups.setVerification(AGENT, { enabled: true });

      expect(result).toEqual({
        ok: true,
        status: 200,
        body: { is_enabled: true },
      });
      expect(lines()).toEqual([
        STATUS,
        WRITE_VERIFICATION,
        VERIFICATION_WRITTEN,
      ]);
    },
  );

  it("answers the failure of a workspace that could not take the flag, and tells the backend of no flag", async () => {
    const { backups, lines } = desktop({
      [STATUS]: workspaceStatusResponse(BACKUP_OPERATIONS),
      [WRITE_VERIFICATION]: forwardedResponse(
        { detail: "The flag could not be written", code: "WRITE_FAILED" },
        500,
      ),
    });

    const result = await backups.setVerification(AGENT, { enabled: false });

    expect(result).toMatchObject({ ok: false, status: 500 });
    expect(lines()).toEqual([STATUS, WRITE_VERIFICATION]);
  });

  it("leaves the flag to the backend when the workspace named the route and then did not answer the write", async () => {
    const { backups, sent, lines } = desktop({
      [STATUS]: workspaceStatusResponse(BACKUP_OPERATIONS),
      [WRITE_VERIFICATION]: "UNANSWERED",
      [`POST ${BACKUP_SERVICE}/verification`]: jsonResponse({}),
    });

    const result = await backups.setVerification(AGENT, { enabled: true });

    expect(result.ok).toBe(true);
    expect(lines()).toEqual([
      STATUS,
      WRITE_VERIFICATION,
      `POST ${BACKUP_SERVICE}/verification`,
    ]);
    expect(sent[2].body).toEqual({ enabled: true });
  });

  it.each([
    {
      name: "a workspace on an older template",
      status: (): Answer => OLDER_TEMPLATE,
    },
    {
      name: "a workspace that cannot be reached, whose flag the backend writes once it runs",
      status: (): Answer => "UNANSWERED",
    },
  ])("leaves the flag to the backend for $name", async ({ status }) => {
    const { backups, sent, lines } = desktop({
      [STATUS]: status(),
      [`POST ${BACKUP_SERVICE}/verification`]: jsonResponse({}),
    });

    const result = await backups.setVerification(AGENT, { enabled: true });

    expect(result.ok).toBe(true);
    expect(lines()).toEqual([STATUS, `POST ${BACKUP_SERVICE}/verification`]);
    expect(sent[1].body).toEqual({ enabled: true });
  });

  it.each([
    {
      name: "could not be asked what it serves",
      answers: (): Record<string, Answer> => ({ [STATUS]: "UNANSWERED" }),
    },
    {
      name: "named the route and then did not answer the write",
      answers: (): Record<string, Answer> => ({
        [STATUS]: workspaceStatusResponse(BACKUP_OPERATIONS),
        [WRITE_VERIFICATION]: "UNANSWERED",
      }),
    },
  ])(
    "asks for a read of a workspace that $name, whose flag the backend keeps",
    async ({ answers }) => {
      const backend = backendAnswering({
        ...answers(),
        [`POST ${BACKUP_SERVICE}/verification`]: jsonResponse({}),
      });
      const readAskedOf: string[] = [];
      const backups = createDesktopBackupService(backend.transport, {
        routes: createDesktopWorkspaceRoutes(backend.transport),
        supplyStorage: () => Promise.reject(new Error("no storage is asked for")),
        onChanged: (workspaceId) => readAskedOf.push(workspaceId),
      });

      const result = await backups.setVerification(AGENT, { enabled: false });

      // The read is what marks the workspace's last reading as not current,
      // so that a page stops showing the flag it gave.
      expect(result.ok).toBe(true);
      expect(readAskedOf).toEqual([AGENT]);
      expect(backend.lines().at(-1)).toBe(
        `POST ${BACKUP_SERVICE}/verification`,
      );
    },
  );

  it("refuses a workspace whose compatibility number it does not know", async () => {
    const { backups, lines } = desktop({
      [STATUS]: workspaceStatusResponse([], { compatibility: 2 }),
    });

    const result = await backups.setVerification(AGENT, { enabled: true });

    expect(result).toMatchObject({
      ok: false,
      status: 409,
      body: { code: "NEWER_WORKSPACE" },
    });
    expect(lines()).toEqual([STATUS]);
  });
});

describe("the desktop's backup service: a window whose login with the backend has lapsed", () => {
  const NOT_AUTHENTICATED = jsonResponse(
    { error: "Not authenticated", code: "NOT_AUTHENTICATED" },
    401,
  );
  // With no code, which is how a page knows to offer the restart that
  // reconnects the window.
  const LOGIN_LAPSED = {
    ok: false,
    status: 401,
    body: { error: "Not authenticated" },
    answeredBy: "backend",
  };
  const OWN_STORAGE = {
    backup_provider: "API_KEY",
    api_key_env: "RESTIC_REPOSITORY=s3:example\n",
  };
  type Backups = ReturnType<typeof desktop>["backups"];
  const CHANGES: ReadonlyArray<{
    name: string;
    change: (backups: Backups) => Promise<unknown>;
    refused: string;
  }> = [
    {
      name: "turning backups on",
      change: (backups) => backups.configure(AGENT, IMBUE_CLOUD),
      refused: READ_BACKUPS,
    },
    {
      name: "storage of the user's own",
      change: (backups) => backups.configure(AGENT, OWN_STORAGE),
      refused: WRITE_DESTINATION,
    },
    {
      name: "turning backups off",
      change: (backups) => backups.disable(AGENT),
      refused: WRITE_DESTINATION,
    },
    {
      name: "the verification flag",
      change: (backups) => backups.setVerification(AGENT, { enabled: false }),
      refused: WRITE_VERIFICATION,
    },
  ];

  it.each(CHANGES)(
    "answers $name as that refusal, and neither says the workspace is down nor asks the backend for anything more",
    async ({ change }) => {
      const { backups, lines } = desktop({ [STATUS]: NOT_AUTHENTICATED });

      expect(await change(backups)).toEqual(LOGIN_LAPSED);
      expect(lines()).toEqual([STATUS]);
    },
  );

  it.each(CHANGES)(
    "answers $name as that refusal when the login lapsed after the workspace said what it serves",
    async ({ change, refused }) => {
      const { backups, lines } = desktop({
        [STATUS]: workspaceStatusResponse(BACKUP_OPERATIONS),
        [READ_BACKUPS]: NOT_AUTHENTICATED,
        [WRITE_DESTINATION]: NOT_AUTHENTICATED,
        [WRITE_VERIFICATION]: NOT_AUTHENTICATED,
      });

      expect(await change(backups)).toEqual(LOGIN_LAPSED);
      expect(lines()).toEqual([STATUS, refused]);
    },
  );
});

describe("the desktop's backup service: the backup software", () => {
  it("leaves updating it, and cancelling that, to the backend whatever the workspace serves", async () => {
    const { backups, sent, lines } = desktop({
      [`POST ${BACKUP_SERVICE}/update`]: jsonResponse({}, 202),
      [`POST ${BACKUP_SERVICE}/update/cancel`]: jsonResponse({}),
    });

    await backups.update(AGENT, { stop_chats: true });
    await backups.cancelUpdate(AGENT);

    expect(lines()).toEqual([
      `POST ${BACKUP_SERVICE}/update`,
      `POST ${BACKUP_SERVICE}/update/cancel`,
    ]);
    expect(sent[0].body).toEqual({ stop_chats: true });
  });
});
