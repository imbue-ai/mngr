import { describe, expect, it, vi } from "vitest";
import {
  forwardedResponse,
  isMachineStatusRequest,
  jsonResponse,
  noDoorwayResponse,
  settle,
} from "../../../testing";
import type { PlatformAdapter } from "../../adapter";
import type {
  UiWorkspaceAutoUpdateOverride,
  UiWorkspaceUpdateFactsMessage,
} from "../../feed/messages";
import { operationEnd } from "../../lifecycle/operation";
import type { Schedule } from "../../lifecycle/operation";
import type { JsonObject } from "../../result";
import {
  NEWER_WORKSPACE_SENTENCE,
  SUPPORTED_WORKSPACE_COMPATIBILITY,
} from "../../workspace/routes";
import {
  handedOverRowState,
  updateRunDocument,
  updateStateDocument,
} from "../../workspace/updateState.testing";
import { createDesktopAdapter } from "../adapter";
import { RecordingBackend } from "../recordingBackend.testing";
import type { SentRequest } from "../recordingBackend.testing";

const HOLDING = "agent-" + "a".repeat(8);
const OLDER = "agent-" + "b".repeat(8);
const SHELL = `/ui/api/passthrough/workspace/${HOLDING}/system_interface`;

const SETTINGS = {
  channel: "stable",
  feed_base_url: "https://updates.example.com",
  is_auto_update_enabled: true,
  is_auto_update_enabled_here: null,
  window_start_hour: 2,
  window_end_hour: 5,
};
const RUN = { chat_agent_name: "update", started_at: 1_700_000_000 };
/** A workspace whose last update got stuck. */
const STUCK: JsonObject = {
  run: updateRunDocument({ ...RUN, verdict: "STUCK" }),
  allowed_actions: ["START", "SCHEDULE", "SKIP", "DISMISS_OUTCOME"],
};
/** A workspace whose last update landed. */
const LANDED: JsonObject = {
  run: updateRunDocument({
    ...RUN,
    verdict: "UPDATED",
    updated_to: "minds-v0.4.1",
  }),
  allowed_actions: [
    "START",
    "SCHEDULE",
    "SKIP",
    "DISMISS_OUTCOME",
    "DISMISS_NOTE",
  ],
};
/** A workspace whose update is under way in a chat that began it earlier. */
const RUNNING: JsonObject = {
  activity: "RUNNING",
  run: updateRunDocument({
    chat_agent_name: "earlier-update",
    chat_id: "chat-0",
    started_at: 1_700_000_000,
  }),
  allowed_actions: [],
};

/** The local backend of a desktop with two workspaces: one that holds its
 * own update settings and serves every route, and one on an older template.
 * `shown.state` is what the first one says of its updates, over an idle
 * workspace, in its update read and with every write. Neither's machine
 * runs a doorway, so nothing is read of a machine's own software. */
function backend(
  shown: { state: JsonObject } = { state: STUCK },
): RecordingBackend {
  const recording = new RecordingBackend();
  let asOf = 1_800_000_000;
  const state = (): JsonObject => {
    asOf += 1;
    return updateStateDocument({
      as_of: asOf,
      settings: SETTINGS,
      ...shown.state,
    });
  };
  recording.answer = (request: SentRequest) => {
    if (request.path === `/ui/api/workspaces/${HOLDING}/held-settings`)
      return jsonResponse({
        profile_snapshot: { snapshot_format: 1 },
        channel: "stable",
        feed_base_url: SETTINGS.feed_base_url,
        is_auto_update_enabled: true,
        window_start_hour: 2,
        window_end_hour: 5,
        own_auto_update: null,
        own_window_start_hour: null,
        own_window_end_hour: null,
      });
    if (isMachineStatusRequest(request.path)) return noDoorwayResponse();
    if (!request.path.startsWith(SHELL)) return jsonResponse({ ok: true });
    switch (`${request.method} ${request.path.slice(SHELL.length)}`) {
      case "GET /api/workspace/status":
        return forwardedResponse({
          schema: 1,
          template_ref: "minds-v0.3.12",
          operations: [
            "update.read",
            "update.start",
            "update.settings.write",
            "update.schedule.write",
            "update.schedule.cancel",
            "update.skip",
            "update.dismiss",
          ],
        });
      case "GET /api/workspace/update":
        return forwardedResponse(state());
      case "POST /api/workspace/update/start":
        return forwardedResponse({
          outcome: "NEEDS_SIGN_IN",
          detail: "",
          attempt_id: "",
          state: state(),
        });
      case "PUT /api/workspace/update/schedule":
        return forwardedResponse({
          outcome: "NO_CRON",
          detail: "",
          attempt_id: "",
          state: state(),
        });
      case "DELETE /api/workspace/update/schedule":
        return forwardedResponse({ is_cancelled: true, state: state() });
      case "POST /api/workspace/update/skip":
        return forwardedResponse({ is_cancelled: false, state: state() });
      case "POST /api/workspace/update/dismissals":
        return forwardedResponse({ state: state() });
      case "PUT /api/workspace/update/settings":
        return forwardedResponse({ state: state() });
      default:
        return jsonResponse({ error: "Not found" }, 404);
    }
  };
  return recording;
}

/** What the workspace's start route answers once it has accepted a start:
 * the run's chat is still being created. */
const ACCEPTED = {
  outcome: "STARTING",
  detail: "",
  attempt_id: "attempt-1",
  state: updateStateDocument({
    as_of: 1_900_000_000,
    activity: "STARTING",
    run: updateRunDocument(),
    allowed_actions: [],
  }),
};

/** What the workspace's start route answers when an update is under way already. */
const REFUSED_FOR_A_RUN = {
  outcome: "ALREADY_RUNNING",
  detail: "",
  attempt_id: "",
  state: updateStateDocument({ as_of: 1_900_000_000, ...RUNNING }),
};

/** `backend()`, with the workspace's start route answering `answer`. */
function backendAnsweringStart(answer: () => Response): RecordingBackend {
  const recording = backend();
  const answerAnyOther = recording.answer;
  recording.answer = (request) =>
    request.path.endsWith("/api/workspace/update/start")
      ? answer()
      : answerAnyOther(request);
  return recording;
}

/** The adapter once the backend's `facts` have said which workspace is
 * which, and the one that holds its own settings has been read. */
async function adapterOnceRead(
  recording: RecordingBackend,
  facts: UiWorkspaceUpdateFactsMessage["facts"],
): Promise<PlatformAdapter> {
  const platform = createDesktopAdapter(recording.transport);
  const rows = platform.workspace.updates.rows;
  // Someone listens, as the page's store does, so the workspace is read.
  const stopListening = rows.subscribe(() => undefined);
  rows.setFacts({ facts, update_window: "2:00 AM-5:00 AM" });
  await settle();
  stopListening();
  // A workspace has a row only once a read of it has ended.
  expect(rows.current().updates[HOLDING]).toBeDefined();
  recording.sent.length = 0;
  return platform;
}

/** The adapter once it has read the workspace that holds its own settings,
 * beside one whose row the backend hands over. */
function adapterWithBothWorkspaces(
  recording: RecordingBackend,
): Promise<PlatformAdapter> {
  return adapterOnceRead(recording, {
    [HOLDING]: { row_state: null },
    [OLDER]: { row_state: handedOverRowState() },
  });
}

function linesOf(recording: RecordingBackend): string[] {
  return recording
    .lines()
    .filter((line) => !line.endsWith("/api/workspace/status"));
}

describe("the desktop's update actions", () => {
  it.each([
    ["now", "POST", "/api/workspace/update/start", "now"],
    ["schedule", "PUT", "/api/workspace/update/schedule", "schedule"],
  ] as const)(
    "sends %s to the workspace's own route where it holds its settings, and to the backend's handler otherwise",
    async (action, method, route, handler) => {
      const recording = backend();
      const platform = await adapterWithBothWorkspaces(recording);

      await platform.workspace.updates[action](HOLDING, "minds-v0.4.1");
      await platform.workspace.updates[action](OLDER, "minds-v0.4.1");

      expect(linesOf(recording)).toEqual([
        `${method} ${SHELL}${route}`,
        `POST /ui/api/updates/${OLDER}/${handler}`,
      ]);
      expect(recording.sent.at(-1)?.body).toEqual({
        target_ref: "minds-v0.4.1",
      });
    },
  );

  it.each([
    [
      "cancelSchedule",
      "DELETE",
      "/api/workspace/update/schedule",
      "schedule/cancel",
    ],
    ["skip", "POST", "/api/workspace/update/skip", "skip"],
    ["dismissOutcome", "POST", "/api/workspace/update/dismissals", "dismiss"],
    // A note is earned by a run that landed, and an outcome by one that did not.
    [
      "dismissNote",
      "POST",
      "/api/workspace/update/dismissals",
      "note/dismiss",
      LANDED,
    ],
  ] as const)(
    "sends %s the same two ways",
    async (action, method, route, handler, state = STUCK) => {
      const recording = backend({ state });
      const platform = await adapterWithBothWorkspaces(recording);

      expect((await platform.workspace.updates[action](HOLDING)).ok).toBe(true);
      await platform.workspace.updates[action](OLDER);

      const lines = linesOf(recording);
      expect(lines).toContain(`${method} ${SHELL}${route}`);
      expect(lines.at(-1)).toBe(`POST /ui/api/updates/${OLDER}/${handler}`);
      expect(lines).not.toContain(`POST /ui/api/updates/${HOLDING}/${handler}`);
    },
  );

  it("tells the backend to watch a run it started once the workspace says the run's chat exists", async () => {
    const shown = { state: STUCK };
    const recording = backend(shown);
    const answerAnyOther = recording.answer;
    recording.answer = (request) =>
      request.path.endsWith("/api/workspace/update/start")
        ? forwardedResponse(ACCEPTED)
        : answerAnyOther(request);
    const platform = await adapterWithBothWorkspaces(recording);

    expect(
      (await platform.workspace.updates.now(HOLDING, "minds-v0.4.1")).ok,
    ).toBe(true);
    // The chat is still being created: there is no run to name yet.
    expect(linesOf(recording)).toEqual([
      `POST ${SHELL}/api/workspace/update/start`,
    ]);

    shown.state = {
      ...RUNNING,
      as_of: 1_900_000_001,
      run: updateRunDocument({
        chat_agent_name: "update",
        chat_id: "chat-1",
        started_at: 1_700_000_500,
      }),
    };
    platform.workspace.readings.refresh(HOLDING);
    await settle();

    // The run's own record may not be written yet: the backend is told
    // which chat the run is, and when the workspace says it began.
    expect(recording.sent.at(-1)).toMatchObject({
      path: `/ui/api/updates/${HOLDING}/watch`,
      body: {
        chat_agent_name: "update",
        chat_agent_id: "chat-1",
        run_started_at: "2023-11-14T22:21:40.000Z",
      },
    });
  });

  it("says in the console when the backend would not take the run to watch", async () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    const recording = backendAnsweringStart(() =>
      forwardedResponse(REFUSED_FOR_A_RUN),
    );
    const answer = recording.answer;
    recording.answer = (request) =>
      request.path === `/ui/api/updates/${HOLDING}/watch`
        ? jsonResponse({ error: "Updates are not available" }, 503)
        : answer(request);
    const platform = await adapterWithBothWorkspaces(recording);

    // The start was answered: the watch is the backend's to hear of, not the user's.
    expect(
      await platform.workspace.updates.now(HOLDING, "minds-v0.4.1"),
    ).toMatchObject({ ok: false, body: { code: "ALREADY_RUNNING" } });
    await settle();

    expect(warn.mock.calls.map((call) => String(call[0]))).toEqual([
      `The backend could not be told of the update running in ${HOLDING} (HTTP 503), so it does not hold recovery back for it yet`,
    ]);
    warn.mockRestore();
  });

  it("tells the backend of a run already under way that a start was refused for", async () => {
    const recording = backendAnsweringStart(() =>
      forwardedResponse(REFUSED_FOR_A_RUN),
    );
    const platform = await adapterWithBothWorkspaces(recording);

    expect(
      (await platform.workspace.updates.now(HOLDING, "minds-v0.4.1")).ok,
    ).toBe(false);

    // The start is the one the workspace named for the run under way, which
    // began long before the press.
    expect(recording.sent.at(-1)).toMatchObject({
      path: `/ui/api/updates/${HOLDING}/watch`,
      body: {
        chat_agent_name: "earlier-update",
        chat_agent_id: "chat-0",
        run_started_at: "2023-11-14T22:13:20.000Z",
      },
    });
  });

  it("tells the backend that a run already under way has no known start when the workspace named none", async () => {
    const recording = backendAnsweringStart(() =>
      forwardedResponse({
        ...REFUSED_FOR_A_RUN,
        state: updateStateDocument({
          as_of: 1_900_000_000,
          ...RUNNING,
          run: updateRunDocument({
            chat_agent_name: "earlier-update",
            chat_id: "chat-0",
          }),
        }),
      }),
    );
    const platform = await adapterWithBothWorkspaces(recording);

    await platform.workspace.updates.now(HOLDING, "minds-v0.4.1");

    expect(recording.sent.at(-1)).toMatchObject({
      path: `/ui/api/updates/${HOLDING}/watch`,
      body: { chat_agent_name: "earlier-update", run_started_at: null },
    });
  });

  it("the watch sends the run's recurrence id", async () => {
    const recording = backendAnsweringStart(() =>
      forwardedResponse({
        ...REFUSED_FOR_A_RUN,
        state: updateStateDocument({
          as_of: 1_900_000_000,
          ...RUNNING,
          run: updateRunDocument({
            chat_agent_name: "Updates",
            chat_id: "chat-0",
            recurrence_id: "recurrence-chat-0",
          }),
        }),
      }),
    );
    const platform = await adapterWithBothWorkspaces(recording);

    await platform.workspace.updates.now(HOLDING, "minds-v0.4.1");

    // Every update in the Updates chat shows under that one name.
    expect(recording.sent.at(-1)).toMatchObject({
      path: `/ui/api/updates/${HOLDING}/watch`,
      body: { chat_agent_name: "Updates", recurrence_id: "recurrence-chat-0" },
    });
  });

  it("tells the backend nothing of a start that left no run on the row", async () => {
    // The start route answers that the workspace needs a sign-in.
    const recording = backend();
    const platform = await adapterWithBothWorkspaces(recording);

    await platform.workspace.updates.now(HOLDING, "minds-v0.4.1");

    expect(linesOf(recording)).toEqual([
      `POST ${SHELL}/api/workspace/update/start`,
    ]);
  });

  it("answers a start the backend refused because this window's login lapsed as that refusal, and starts no machine", async () => {
    const recording = backendAnsweringStart(() =>
      jsonResponse(
        { error: "Not authenticated", code: "NOT_AUTHENTICATED" },
        401,
      ),
    );
    const platform = await adapterWithBothWorkspaces(recording);

    // With no code, which is how a page knows to offer the restart that reconnects the window.
    expect(
      await platform.workspace.updates.now(HOLDING, "minds-v0.4.1"),
    ).toEqual({
      ok: false,
      status: 401,
      body: { error: "Not authenticated" },
      answeredBy: "backend",
    });

    expect(linesOf(recording)).toEqual([
      `POST ${SHELL}/api/workspace/update/start`,
    ]);
  });

  it("sends a bulk action to the backend for the older workspaces alone, and through its own routes for one that holds its settings", async () => {
    const recording = backendAnsweringStart(() => forwardedResponse(ACCEPTED));
    const platform = await adapterWithBothWorkspaces(recording);

    // Nobody waits on the workspaces' own routes: each row reports its own.
    await platform.workspace.updates.bulkSchedule([HOLDING, OLDER]);
    await settle();
    await platform.workspace.updates.bulkNow([HOLDING]);
    await settle();

    const bulk = recording.sent.filter((request) =>
      request.path.startsWith("/ui/api/updates/bulk/"),
    );
    expect(bulk.map((request) => [request.path, request.body])).toEqual([
      ["/ui/api/updates/bulk/schedule", { agent_ids: [OLDER] }],
    ]);
    expect(
      linesOf(recording).filter((line) => !line.includes("/bulk/")),
    ).toEqual([
      `PUT ${SHELL}/api/workspace/update/schedule`,
      `POST ${SHELL}/api/workspace/update/start`,
    ]);
  });

  it.each(["bulkNow", "bulkSchedule"] as const)(
    "answers %s by a window whose login lapsed as that refusal, and starts or arms nothing",
    async (action) => {
      const recording = backend();
      const platform = await adapterWithBothWorkspaces(recording);
      recording.answer = () =>
        jsonResponse(
          { error: "Not authenticated", code: "NOT_AUTHENTICATED" },
          401,
        );

      // With no code, as a start of one workspace answers it: the page offers the restart that reconnects the window.
      expect(await platform.workspace.updates[action]([HOLDING, OLDER])).toEqual(
        {
          ok: false,
          status: 401,
          body: { error: "Not authenticated" },
          answeredBy: "backend",
        },
      );
      await settle();

      expect(recording.lines()).toEqual([`GET ${SHELL}/api/workspace/status`]);
    },
  );

  /** What each choice of the Updates tab writes into a workspace that holds
   * its own update settings. */
  async function ownSettingsWritten(
    override: UiWorkspaceAutoUpdateOverride | null,
  ): Promise<unknown> {
    const recording = backend();
    const platform = await adapterWithBothWorkspaces(recording);

    const written = await platform.workspace.updates.setAutoUpdate(
      HOLDING,
      override,
    );

    expect(written.ok).toBe(true);
    return recording.sent.find(
      (request) => request.path === `${SHELL}/api/workspace/update/settings`,
    )?.body;
  }

  it("writes a workspace updated automatically as its own answer of on, leaving its quiet hours out", async () => {
    expect(
      await ownSettingsWritten({
        mode: "custom_window",
        window_start_hour: 21,
        window_end_hour: 23,
      }),
    ).toEqual({ ...SETTINGS, is_auto_update_enabled_here: true });
  });

  it("writes a workspace updated by hand as its own answer of off, leaving its quiet hours out", async () => {
    expect(await ownSettingsWritten({ mode: "manual" })).toEqual({
      ...SETTINGS,
      is_auto_update_enabled_here: false,
    });
  });

  /** The workspace that holds its settings, holding an answer and quiet
   * hours of its own. */
  async function adapterWithOwnSettings(
    recording: ReturnType<typeof backend>,
  ): Promise<Awaited<ReturnType<typeof adapterWithBothWorkspaces>>> {
    const answer = recording.answer;
    recording.answer = (request) =>
      request.path === `${SHELL}/api/workspace/update` &&
      request.method === "GET"
        ? forwardedResponse(
            updateStateDocument({
              ...STUCK,
              settings: {
                ...SETTINGS,
                is_auto_update_enabled_here: true,
                window_start_hour_here: 21,
                window_end_hour_here: 23,
              },
            }),
          )
        : answer(request);
    return adapterWithBothWorkspaces(recording);
  }

  function settingsSent(recording: ReturnType<typeof backend>): unknown {
    return recording.sent.find(
      (request) => request.path === `${SHELL}/api/workspace/update/settings`,
    )?.body;
  }

  it("clears only the workspace's own auto-update answer for one put back on Studio's settings", async () => {
    const recording = backend();
    const platform = await adapterWithOwnSettings(recording);

    const written = await platform.workspace.updates.setAutoUpdate(
      HOLDING,
      null,
    );

    expect(written.ok).toBe(true);
    expect(settingsSent(recording)).toEqual({
      ...SETTINGS,
      is_auto_update_enabled_here: null,
    });
  });

  it.each([
    [
      "gives the workspace quiet hours of its own",
      [9, 11] as const,
      { window_start_hour_here: 9, window_end_hour_here: 11 },
    ],
    [
      "puts the workspace back on Studio's quiet hours",
      null,
      { window_start_hour_here: null, window_end_hour_here: null },
    ],
  ])(
    "%s, leaving its own auto-update answer out",
    async (_name, hours, sent) => {
      const recording = backend();
      const platform = await adapterWithOwnSettings(recording);

      const written = await platform.workspace.updates.setQuietHours(
        HOLDING,
        hours,
      );

      const { is_auto_update_enabled_here: _answer, ...account } = SETTINGS;
      expect(written.ok).toBe(true);
      expect(settingsSent(recording)).toEqual({ ...account, ...sent });
    },
  );

  it("refuses quiet hours of the workspace's own whose two hours are equal, in the backend's words, and sends nothing", async () => {
    const recording = backend();
    const platform = await adapterWithBothWorkspaces(recording);
    const sentBefore = recording.sent.length;

    const result = await platform.workspace.updates.setQuietHours(
      HOLDING,
      [5, 5],
    );

    expect(result).toMatchObject({
      ok: false,
      status: 409,
      body: {
        error: "Quiet hours need a start and end that differ.",
        code: "EMPTY_WINDOW",
      },
    });
    expect(recording.sent).toHaveLength(sentBefore);
  });

  it("gives a workspace on an older template no quiet hours of its own, and sends nothing for them", async () => {
    const recording = backend();
    const platform = await adapterWithBothWorkspaces(recording);
    const sentBefore = recording.sent.length;

    const result = await platform.workspace.updates.setQuietHours(
      OLDER,
      [9, 11],
    );

    expect(result).toMatchObject({
      ok: false,
      body: { code: "OWN_QUIET_HOURS_UNWRITTEN" },
    });
    expect(recording.sent).toHaveLength(sentBefore);
  });

  it("keeps the backend's own handler for the setting of a workspace on an older template", async () => {
    const recording = backend();
    const platform = await adapterWithBothWorkspaces(recording);

    await platform.workspace.updates.setAutoUpdate(OLDER, {
      mode: "custom_window",
      window_start_hour: 21,
      window_end_hour: 23,
    });

    expect(recording.sent.at(-1)).toMatchObject({
      path: `/ui/api/updates/${OLDER}/auto-update`,
      body: {
        mode: "custom_window",
        window_start_hour: 21,
        window_end_hour: 23,
      },
    });
  });

  it("says a workspace refused its own auto-update answer in the workspace's words, and not that it could not be reached", async () => {
    const recording = backend();
    const answer = recording.answer;
    recording.answer = (request) =>
      request.path === `${SHELL}/api/workspace/update/settings`
        ? forwardedResponse(
            {
              detail: "window_start_hour_here must be an hour of the day",
              code: "INVALID_UPDATE_SETTINGS",
            },
            400,
          )
        : answer(request);
    const platform = await adapterWithBothWorkspaces(recording);

    const result = await platform.workspace.updates.setAutoUpdate(HOLDING, {
      mode: "custom_window",
      window_start_hour: 21,
      window_end_hour: 23,
    });

    expect(result).toMatchObject({
      ok: false,
      status: 409,
      body: {
        error: "This workspace didn't take that auto-update setting.",
        detail: "window_start_hour_here must be an hour of the day",
        code: "OWN_AUTO_UPDATE_REFUSED",
      },
    });
  });

  it("says a workspace that holds its settings could not be reached for its own auto-update answer, and keeps nothing with the backend", async () => {
    // Stopped since the app started: the backend still says it is one the tracker reads.
    const recording = backend();
    const answer = recording.answer;
    recording.answer = (request) =>
      request.path.startsWith(SHELL)
        ? jsonResponse({ error: "The workspace is not running" }, 502)
        : answer(request);
    const platform = createDesktopAdapter(recording.transport);
    platform.workspace.updates.rows.setFacts({
      facts: { [HOLDING]: { row_state: null } },
      update_window: "2:00 AM-5:00 AM",
    });

    const result = await platform.workspace.updates.setAutoUpdate(HOLDING, {
      mode: "manual",
    });

    expect(result).toMatchObject({
      ok: false,
      body: {
        error:
          "Couldn't reach this workspace to change its auto-update setting. Make sure it's running, then try again.",
        code: "OWN_AUTO_UPDATE_UNWRITTEN",
      },
    });
    expect(linesOf(recording)).toEqual([]);
  });

  it.each([
    {
      name: "before the workspace said what it serves",
      isRefused: (request: SentRequest) => request.path.startsWith(SHELL),
      sent: [],
    },
    {
      name: "after the workspace said what it serves",
      isRefused: (request: SentRequest) =>
        request.path === `/ui/api/workspaces/${HOLDING}/held-settings`,
      sent: [`GET /ui/api/workspaces/${HOLDING}/held-settings`],
    },
  ])(
    "answers a workspace's own auto-update answer that this window's lapsed login refused $name as that refusal, and not as a workspace that could not be reached",
    async ({ isRefused, sent }) => {
      const recording = backend();
      const platform = await adapterWithBothWorkspaces(recording);
      const answer = recording.answer;
      recording.answer = (request) =>
        isRefused(request)
          ? jsonResponse(
              { error: "Not authenticated", code: "NOT_AUTHENTICATED" },
              401,
            )
          : answer(request);
      if (sent.length === 0) platform.workspace.routes.forgetStatus(HOLDING);

      const result = await platform.workspace.updates.setAutoUpdate(HOLDING, {
        mode: "manual",
      });

      // With no code, which is how a page knows to offer the restart that reconnects the window.
      expect(result).toEqual({
        ok: false,
        status: 401,
        body: { error: "Not authenticated" },
        answeredBy: "backend",
      });
      expect(linesOf(recording)).toEqual(sent);
    },
  );

  it("refuses a workspace's own auto-update answer where the workspace is too new for this build, and sends nothing to it or to the backend's handler", async () => {
    const recording = backend();
    const answer = recording.answer;
    recording.answer = (request) =>
      request.path === `${SHELL}/api/workspace/status`
        ? forwardedResponse({
            schema: 1,
            template_ref: "minds-v9.0.0",
            operations: [],
            compatibility: SUPPORTED_WORKSPACE_COMPATIBILITY + 1,
          })
        : answer(request);
    // The backend hands over no row state for it, so it is one the tracker reads.
    const platform = await adapterOnceRead(recording, {
      [HOLDING]: { row_state: null },
    });
    expect(
      platform.workspace.updates.rows.current().updates[HOLDING].unknown_reason,
    ).toBe("NEWER_WORKSPACE");

    const result = await platform.workspace.updates.setAutoUpdate(HOLDING, {
      mode: "manual",
    });

    expect(result).toMatchObject({
      ok: false,
      status: 409,
      body: {
        error: NEWER_WORKSPACE_SENTENCE,
        code: "NEWER_WORKSPACE",
        remedy: "UPDATE_APP",
      },
    });
    expect(linesOf(recording)).toEqual([]);
  });

  const SETTINGS_WRITE = `PUT ${SHELL}/api/workspace/update/settings`;

  it("moves a workspace that holds its settings to another release channel through its own route, with nothing of the workspace's own named", async () => {
    const recording = backend();
    const platform = await adapterWithBothWorkspaces(recording);

    const written = await platform.workspace.updates.setReleaseChannel(
      HOLDING,
      "beta",
    );

    expect(written.ok).toBe(true);
    expect(
      recording.sent.find(
        (request) => request.path === `${SHELL}/api/workspace/update/settings`,
      )?.body,
    ).toEqual({
      channel: "beta",
      feed_base_url: SETTINGS.feed_base_url,
      is_auto_update_enabled: true,
      window_start_hour: 2,
      window_end_hour: 5,
    });
  });

  it("refuses to move a workspace on an older template to another release channel, and sends nothing to it or to the backend", async () => {
    const recording = backend();
    const platform = await adapterWithBothWorkspaces(recording);

    const result = await platform.workspace.updates.setReleaseChannel(
      OLDER,
      "beta",
    );

    expect(result).toMatchObject({
      ok: false,
      body: { code: "RELEASE_CHANNEL_UNWRITTEN" },
    });
    expect(recording.sent).toEqual([]);
  });

  it.each([
    {
      name: "says a workspace refused the release channel in the workspace's words, and not that it could not be reached",
      answerOf: (request: SentRequest) =>
        request.path === `${SHELL}/api/workspace/update/settings`
          ? forwardedResponse(
              {
                detail: "channel is a release channel's name",
                code: "INVALID_UPDATE_SETTINGS",
              },
              400,
            )
          : null,
      refusal: {
        error: "This workspace didn't take that release channel.",
        detail: "channel is a release channel's name",
        code: "RELEASE_CHANNEL_REFUSED",
      },
      isWriteSent: true,
    },
    {
      name: "says the release channel of a workspace whose template serves no route for its update settings was not changed, and sends it no write",
      answerOf: (request: SentRequest) =>
        request.path === `${SHELL}/api/workspace/status`
          ? forwardedResponse({
              schema: 1,
              template_ref: "minds-v0.3.12",
              operations: ["update.read"],
            })
          : null,
      refusal: {
        error:
          "Couldn't reach this workspace to change its release channel. Make sure it's running, then try again.",
        code: "RELEASE_CHANNEL_UNWRITTEN",
      },
      isWriteSent: false,
    },
    {
      name: "refuses a change of release channel where the workspace is too new for this build, and sends it no write",
      answerOf: (request: SentRequest) =>
        request.path === `${SHELL}/api/workspace/status`
          ? forwardedResponse({
              schema: 1,
              template_ref: "minds-v9.0.0",
              operations: [],
              compatibility: SUPPORTED_WORKSPACE_COMPATIBILITY + 1,
            })
          : null,
      refusal: {
        error: NEWER_WORKSPACE_SENTENCE,
        code: "NEWER_WORKSPACE",
        remedy: "UPDATE_APP",
      },
      isWriteSent: false,
    },
  ])("$name", async ({ answerOf, refusal, isWriteSent }) => {
    const recording = backend();
    const answer = recording.answer;
    recording.answer = (request) => answerOf(request) ?? answer(request);
    // The backend hands over no row state for it, so it is one the tracker reads.
    const platform = await adapterOnceRead(recording, {
      [HOLDING]: { row_state: null },
    });

    const result = await platform.workspace.updates.setReleaseChannel(
      HOLDING,
      "beta",
    );

    expect(result).toMatchObject({ ok: false, body: refusal });
    expect(recording.lines().includes(SETTINGS_WRITE)).toBe(isWriteSent);
  });

  it("opens the sign-in chat through the backend for either workspace", async () => {
    const recording = backend();
    const platform = await adapterWithBothWorkspaces(recording);

    await platform.workspace.updates.signIn(HOLDING);
    await platform.workspace.updates.signIn(OLDER);

    expect(linesOf(recording)).toEqual([
      `POST /ui/api/updates/${HOLDING}/sign-in`,
      `POST /ui/api/updates/${OLDER}/sign-in`,
    ]);
  });
});

describe("a workspace whose machine this window itself ran", () => {
  it.each([
    {
      action: "start",
      run: (platform: PlatformAdapter) =>
        platform.lifecycle.workspaces.start(HOLDING),
      followed: [],
    },
    {
      action: "restart",
      run: (platform: PlatformAdapter, schedule: Schedule) =>
        platform.lifecycle.workspaces.restart(HOLDING, { schedule }),
      followed: [`GET /api/v1/workspaces/operations/restart/${HOLDING}`],
    },
  ])(
    "is read again once the $action has ended, and not left to the next sweep",
    async ({ action, run, followed }) => {
      const recording = backend();
      const answer = recording.answer;
      recording.answer = (request) =>
        request.path === `/api/v1/workspaces/operations/restart/${HOLDING}`
          ? jsonResponse({ status: "DONE", is_done: true })
          : answer(request);
      const platform = await adapterWithBothWorkspaces(recording);

      const started = await run(platform, recording.schedule);
      if (!started.ok) throw new Error(`the ${action} was refused`);
      const end = operationEnd<string, unknown>(started.body);
      await recording.endWaits();
      await end;
      await settle();

      expect(linesOf(recording)).toEqual([
        `POST /api/v1/workspaces/${HOLDING}/${action}`,
        ...followed,
        `GET ${SHELL}/api/workspace/update`,
      ]);
    },
  );
});
