import { afterEach, describe, expect, it, vi } from "vitest";
import type { BugReport } from "../platform/bugReports/platform";
import {
  jsonResponse,
  memoryStorage,
  platformOverFetch,
  withBugReports,
  withoutComputer,
} from "../testing";
import {
  HelpModel,
  forgetHelpDrafts,
  forgetHelpDraftsOf,
  setPendingHelpLaunch,
  stageHelpLaunchFromRoute,
  takePendingHelpLaunch,
} from "./help";

/** A fetcher that answers every request with `responseBody` and records each
 * request's url and parsed JSON body in `calls`. */
function recordingFetcher(responseBody: unknown): {
  calls: Array<{ url: string; body: unknown }>;
  fetcher: (url: string, init?: RequestInit) => Promise<Response>;
} {
  const calls: Array<{ url: string; body: unknown }> = [];
  return {
    calls,
    fetcher: (url, init) => {
      calls.push({ url, body: JSON.parse(String(init?.body)) });
      return Promise.resolve(jsonResponse(responseBody));
    },
  };
}

describe("HelpModel", () => {
  it("consumes the staged launch exactly once and defaults the mode from it", () => {
    setPendingHelpLaunch({
      workspaceAgentId: "agent-1",
      isAssistAvailable: true,
    });
    const first = new HelpModel({ storage: memoryStorage() });
    expect(first.mode).toBe("agent");
    expect(first.launch.workspaceAgentId).toBe("agent-1");
    // The stage is consumed: a fresh model starts unscoped in report mode.
    const second = new HelpModel({ storage: memoryStorage() });
    expect(second.mode).toBe("report");
    expect(takePendingHelpLaunch()).toBeNull();
  });

  it("defaults to report mode when a description was escalated by an agent", () => {
    setPendingHelpLaunch({
      workspaceAgentId: "agent-1",
      isAssistAvailable: true,
      description: "diagnosis",
    });
    const model = new HelpModel({ storage: memoryStorage() });
    expect(model.mode).toBe("report");
    expect(model.description).toBe("diagnosis");
  });

  it("lands a Report a bug on the report form and sends what the error held with the report", async () => {
    setPendingHelpLaunch({
      workspaceAgentId: "agent-1",
      isAssistAvailable: true,
      errorDetails:
        "Couldn't rename this workspace.\n\nHTTP 500\nrename failed",
    });
    const { calls, fetcher } = recordingFetcher({
      ok: true,
      event_id: "abc123",
    });
    const model = new HelpModel({
      storage: memoryStorage(),
      platform: platformOverFetch(fetcher),
    });
    // The user asked to report, so the agent mode is not the default even
    // where it is offered.
    expect(model.mode).toBe("report");
    model.description = "I tried to rename it";

    await model.submit();

    expect(calls[0].url).toBe("/help/report");
    expect(calls[0].body).toMatchObject({
      description: "I tried to rename it",
      error_details:
        "Couldn't rename this workspace.\n\nHTTP 500\nrename failed",
    });
  });

  it("collects from the workspace an error was about even when the form is not over it", async () => {
    setPendingHelpLaunch({
      workspaceAgentId: "",
      errorDetails: "HTTP 502",
      errorWorkspaceAgentId: "agent-1",
    });
    const { calls, fetcher } = recordingFetcher({
      ok: true,
      event_id: "abc123",
    });
    const model = new HelpModel({
      storage: memoryStorage(),
      platform: platformOverFetch(fetcher),
    });
    model.description = "it broke";

    await model.submit();

    expect(calls[0].body).toMatchObject({ workspace_agent_id: "agent-1" });
  });

  it("hands the attached details to the agent too when the user switches to agent help", async () => {
    setPendingHelpLaunch({
      workspaceAgentId: "agent-1",
      isAssistAvailable: true,
      errorDetails: "HTTP 500\nrename failed",
    });
    const { calls, fetcher } = recordingFetcher({ ok: true });
    const model = new HelpModel({
      storage: memoryStorage(),
      platform: platformOverFetch(fetcher),
    });
    model.mode = "agent";
    model.description = "fix the rename";

    await model.submit();

    expect(calls[0].url).toBe("/help/assist");
    expect(calls[0].body).toEqual({
      description: "fix the rename\n\nHTTP 500\nrename failed",
      workspace_agent_id: "agent-1",
    });
  });

  it("sends a report opened from an error on the error's details alone", async () => {
    setPendingHelpLaunch({
      workspaceAgentId: "agent-1",
      errorDetails: "Could not sign in to mcp.example.com.\n\nHTTP 502",
    });
    const { calls, fetcher } = recordingFetcher({
      ok: true,
      event_id: "abc123",
    });
    const model = new HelpModel({
      storage: memoryStorage(),
      platform: platformOverFetch(fetcher),
    });

    await model.submit();

    expect(calls[0].url).toBe("/help/report");
    expect(calls[0].body).toMatchObject({
      description: "",
      error_details: "Could not sign in to mcp.example.com.\n\nHTTP 502",
    });
    expect(model.phase).toBe("sent");
  });

  it("starts agent help on an error's details alone", async () => {
    setPendingHelpLaunch({
      workspaceAgentId: "agent-1",
      isAssistAvailable: true,
      errorDetails: "HTTP 500\nrename failed",
    });
    const { calls, fetcher } = recordingFetcher({ ok: true });
    const model = new HelpModel({
      storage: memoryStorage(),
      platform: platformOverFetch(fetcher),
    });
    model.mode = "agent";

    await model.submit();

    expect(calls[0].body).toEqual({
      description: "HTTP 500\nrename failed",
      workspace_agent_id: "agent-1",
    });
  });

  it("collects from the workspace the error named rather than the one the form floats over", async () => {
    setPendingHelpLaunch({
      workspaceAgentId: "agent-on-screen",
      errorDetails: "HTTP 502",
      errorWorkspaceAgentId: "agent-1",
    });
    const { calls, fetcher } = recordingFetcher({
      ok: true,
      event_id: "abc123",
    });
    const model = new HelpModel({
      storage: memoryStorage(),
      platform: platformOverFetch(fetcher),
    });

    await model.submit();

    expect(calls[0].body).toMatchObject({ workspace_agent_id: "agent-1" });
  });

  it("requires a description before submitting", async () => {
    const model = new HelpModel({ storage: memoryStorage() });
    await model.submit();
    expect(model.statusMessage).toBe("Please describe the problem first.");
    expect(model.isStatusError).toBe(true);
  });

  it("stays open to an arriving report after an empty Send, but not after a failed one", async () => {
    const model = new HelpModel({
      storage: memoryStorage(),
      platform: platformOverFetch(() =>
        Promise.resolve(jsonResponse({ error: "upstream down" }, 502)),
      ),
    });

    await model.submit();
    expect(model.isStatusError).toBe(true);
    expect(model.isAwaitingInput).toBe(true);

    model.description = "it broke";
    await model.submit();
    model.description = "";
    await model.submit();
    expect(model.statusMessage).toBe("Please describe the problem first.");
    expect(model.isAwaitingInput).toBe(false);
  });

  it("submits a report and surfaces the Sentry event id", async () => {
    const { calls, fetcher } = recordingFetcher({
      ok: true,
      event_id: "abc123",
    });
    const model = new HelpModel({
      storage: memoryStorage(),
      platform: platformOverFetch(fetcher),
    });
    model.description = "it broke";
    model.setRemoteAccessAllowed(true);

    await model.submit();

    expect(calls[0].url).toBe("/help/report");
    expect(calls[0].body).toMatchObject({
      description: "it broke",
      remote_access: true,
    });
    expect(model.phase).toBe("sent");
    expect(model.sentEventId).toBe("abc123");
  });

  it("files a report where there is no computer, through what the platform files one with", async () => {
    setPendingHelpLaunch({ workspaceAgentId: "agent-1" });
    const filed: BugReport[] = [];
    const platform = withBugReports(
      withoutComputer(
        platformOverFetch(() =>
          Promise.reject(new Error("no computer is there to be asked")),
        ),
      ),
      {
        file: (report) => {
          filed.push(report);
          return Promise.resolve({
            ok: true,
            status: 200,
            body: { ok: true, event_id: "abc123" },
          });
        },
      },
    );
    const model = new HelpModel({ storage: memoryStorage(), platform });
    model.description = "it broke";
    model.setRemoteAccessAllowed(true);

    await model.submit();

    // A workspace's logs and chats are collected by the user's computer, so
    // a report filed without one asks for neither.
    expect(filed).toEqual([
      {
        description: "it broke",
        remote_access: true,
        workspace_agent_id: "agent-1",
        include_logs: false,
        include_transcript: false,
        error_details: "",
      },
    ]);
    expect(model.phase).toBe("sent");
    expect(model.sentEventId).toBe("abc123");
  });

  it("never starts on agent help where no computer can start an agent, whatever the launch says", async () => {
    setPendingHelpLaunch({
      workspaceAgentId: "agent-1",
      isAssistAvailable: true,
    });
    const filed: BugReport[] = [];
    const model = new HelpModel({
      storage: memoryStorage(),
      platform: withBugReports(
        withoutComputer(
          platformOverFetch(() =>
            Promise.reject(new Error("no computer is there to be asked")),
          ),
        ),
        {
          file: (report) => {
            filed.push(report);
            return Promise.resolve({ ok: true, status: 200, body: {} });
          },
        },
      ),
    });

    expect(model.isAgentHelpOffered).toBe(false);
    expect(model.launch.isAssistAvailable).toBe(false);
    expect(model.mode).toBe("report");

    model.description = "it broke";
    await model.submit();
    expect(filed).toHaveLength(1);
    expect(model.phase).toBe("sent");
  });

  it("says why a report got no answer where the platform knows, and that the network failed where it does not", async () => {
    const unanswered = (body: unknown) =>
      new HelpModel({
        storage: memoryStorage(),
        platform: withBugReports(
          platformOverFetch(() => Promise.reject(new Error("unused"))),
          {
            file: () =>
              Promise.resolve({
                ok: false,
                status: 0,
                body,
                answeredBy: "nobody",
              } as never),
          },
        ),
      });

    const explained = unanswered({
      error: "A content blocker stopped the report.",
    });
    explained.description = "it broke";
    await explained.submit();
    expect(explained.statusMessage).toBe(
      "A content blocker stopped the report.",
    );
    expect(explained.isStatusError).toBe(true);
    expect(explained.phase).toBe("form");

    const unexplained = unanswered(null);
    unexplained.description = "it broke";
    await unexplained.submit();
    expect(unexplained.statusMessage).toBe("Network error sending the report.");
  });

  it("ignores a second submit while one is already in flight", async () => {
    let resolveResponse: (response: Response) => void = () => undefined;
    let fetchCount = 0;
    const model = new HelpModel({
      storage: memoryStorage(),
      platform: platformOverFetch(() => {
        fetchCount += 1;
        return new Promise<Response>((resolve) => {
          resolveResponse = resolve;
        });
      }),
    });
    model.description = "it broke";

    const inFlight = model.submit();
    expect(model.isSubmitBusy).toBe(true);
    await model.submit();
    expect(fetchCount).toBe(1);

    resolveResponse(jsonResponse({ ok: true, event_id: "abc123" }));
    await inFlight;
    expect(model.phase).toBe("sent");
  });

  it("swaps to the agent-error phase with our sentence and carries the failure into the report", async () => {
    setPendingHelpLaunch({
      workspaceAgentId: "agent-1",
      isAssistAvailable: true,
    });
    const calls: Array<{ url: string; body: unknown }> = [];
    const model = new HelpModel({
      storage: memoryStorage(),
      platform: platformOverFetch((url, init) => {
        calls.push({ url, body: JSON.parse(String(init?.body)) });
        if (url === "/help/assist")
          return Promise.resolve(
            jsonResponse(
              {
                error: "Couldn't start an agent in this workspace.",
                reason: "SPAWN_FAILED",
                detail: "Error: Unknown fields in agent_types.opencode",
              },
              502,
            ),
          );
        return Promise.resolve(jsonResponse({ ok: true, event_id: "abc" }));
      }),
    });
    model.description = "help me";

    await model.submit();

    expect(model.phase).toBe("agent_error");
    expect(model.agentError?.message).toBe(
      "Couldn't start an agent in this workspace. Try again. If this persists, report a bug.",
    );
    // The workspace's verdict is kept, behind See details.
    expect(model.agentError?.details).toContain(
      "Error: Unknown fields in agent_types.opencode",
    );

    model.backToReportFromError();
    expect(model.phase).toBe("form");
    expect(model.mode).toBe("report");
    await model.submit();
    const report = calls[1].body as { error_details: string };
    expect(calls[1].url).toBe("/help/report");
    expect(report.error_details).toContain("Unknown fields in agent_types");
  });

  it("names a workspace too old for a helper and a request that got no answer apart from the fallback", async () => {
    const answers: Array<() => Promise<Response>> = [
      () =>
        Promise.resolve(
          jsonResponse({ error: "too old", reason: "TOO_OLD" }, 409),
        ),
      () => Promise.reject(new TypeError("Failed to fetch")),
    ];
    setPendingHelpLaunch({
      workspaceAgentId: "agent-1",
      isAssistAvailable: true,
    });
    const model = new HelpModel({
      storage: memoryStorage(),
      platform: platformOverFetch(() =>
        (answers.shift() as () => Promise<Response>)(),
      ),
    });
    model.description = "help me";

    await model.submit();
    expect(model.agentErrorReason).toBe("TOO_OLD");
    expect(model.agentError?.message).toBe(
      "This workspace can't start a helper agent yet. *Update it, then try again.*",
    );

    await model.retryAgentHelp();
    expect(model.agentErrorReason).toBeNull();
    expect(model.agentError?.message).toBe(
      "Imbue Studio didn't respond. Try again in a moment.",
    );
  });

  it("shows only a refusal's own sentence, keeping any other text it answered behind See details", async () => {
    const answers: Array<() => Response> = [
      () =>
        new Response("<title>405 Method Not Allowed</title>", {
          status: 405,
          headers: { "Content-Type": "text/html" },
        }),
      () => jsonResponse({ detail: "workspace_agent_id is malformed" }, 400),
      () =>
        jsonResponse(
          {
            error: "Describe what the agent should help with, then try again.",
          },
          400,
        ),
    ];
    setPendingHelpLaunch({
      workspaceAgentId: "agent-1",
      isAssistAvailable: true,
    });
    const model = new HelpModel({
      storage: memoryStorage(),
      platform: platformOverFetch(() =>
        Promise.resolve((answers.shift() as () => Response)()),
      ),
    });
    model.description = "help me";
    const fallback =
      "Couldn't start an agent in this workspace. Try again. If this persists, report a bug.";

    await model.submit();
    expect(model.agentError?.message).toBe(fallback);
    expect(model.agentError?.details).toContain("405 Method Not Allowed");

    await model.retryAgentHelp();
    expect(model.agentError?.message).toBe(fallback);
    expect(model.agentError?.details).toContain(
      "workspace_agent_id is malformed",
    );

    await model.retryAgentHelp();
    expect(model.agentError?.message).toBe(
      "Describe what the agent should help with, then try again.",
    );
  });

  it("starts the agent on Try again after a failed start", async () => {
    setPendingHelpLaunch({
      workspaceAgentId: "agent-1",
      isAssistAvailable: true,
    });
    const answers = [
      jsonResponse(
        { error: "x", reason: "START_FAILED", detail: "quota" },
        502,
      ),
      jsonResponse({ ok: true }),
    ];
    const sent: unknown[] = [];
    let closed = false;
    const model = new HelpModel({
      storage: memoryStorage(),
      platform: platformOverFetch((_url, init) => {
        sent.push(JSON.parse(String(init?.body)));
        return Promise.resolve(answers.shift() as Response);
      }),
      onClose: () => {
        closed = true;
      },
    });
    model.description = "help me";

    await model.submit();
    expect(model.agentError?.message).toBe(
      "Couldn't start this workspace. Try again. If this persists, report a bug.",
    );
    await model.retryAgentHelp();

    expect(closed).toBe(true);
    expect(sent).toEqual([sent[0], sent[0]]);
  });

  it("closes on a successful assist spawn", async () => {
    setPendingHelpLaunch({
      workspaceAgentId: "agent-1",
      isAssistAvailable: true,
    });
    let closed = false;
    const model = new HelpModel({
      storage: memoryStorage(),
      platform: platformOverFetch(() =>
        Promise.resolve(jsonResponse({ ok: true })),
      ),
      onClose: () => {
        closed = true;
      },
    });
    model.description = "help me";

    await model.submit();

    expect(closed).toBe(true);
  });

  it("persists the sticky remote-access preference", () => {
    const storage = memoryStorage();
    const model = new HelpModel({ storage });
    model.setRemoteAccessAllowed(true);
    expect(storage.values.get("minds.help.help-remote-access")).toBe("true");
    const next = new HelpModel({ storage });
    expect(next.isRemoteAccessAllowed).toBe(true);
  });

  it("opens in a browser that refuses the page its storage, and keeps each box for that form alone", () => {
    const refusing = {
      getItem: () => {
        throw new DOMException("The operation is insecure.", "SecurityError");
      },
      setItem: () => {
        throw new DOMException("The operation is insecure.", "SecurityError");
      },
    };

    const model = new HelpModel({ storage: refusing });
    expect(model.isRemoteAccessAllowed).toBe(false);
    expect(model.isLogsIncluded).toBe(true);
    expect(model.isTranscriptIncluded).toBe(true);

    model.setRemoteAccessAllowed(true);
    model.setLogsIncluded(false);
    model.setTranscriptIncluded(false);
    expect(model.isRemoteAccessAllowed).toBe(true);
    expect(model.isLogsIncluded).toBe(false);
    expect(model.isTranscriptIncluded).toBe(false);
  });

  it("opens where the page has no storage to ask for at all", () => {
    // No storage is handed in, and this suite's environment has none of its
    // own, as a browser that throws on the very name has none.
    const model = new HelpModel();

    expect(model.isRemoteAccessAllowed).toBe(false);
    model.setRemoteAccessAllowed(true);
    expect(model.isRemoteAccessAllowed).toBe(true);
  });

  it("includes workspace logs and the chat transcript unless the user has opted out", () => {
    const model = new HelpModel({ storage: memoryStorage() });
    expect(model.isLogsIncluded).toBe(true);
    expect(model.isTranscriptIncluded).toBe(true);
  });

  it("persists the sticky logs and transcript preferences independently", () => {
    const storage = memoryStorage();
    const model = new HelpModel({ storage });
    model.setLogsIncluded(false);
    expect(storage.values.get("minds.help.help-include-logs")).toBe("false");
    // Opting out of one says nothing about the other, which stays defaulted.
    expect(storage.values.has("minds.help.help-include-transcript")).toBe(
      false,
    );

    const next = new HelpModel({ storage });
    expect(next.isLogsIncluded).toBe(false);
    expect(next.isTranscriptIncluded).toBe(true);

    next.setLogsIncluded(true);
    next.setTranscriptIncluded(false);
    const third = new HelpModel({ storage });
    expect(third.isLogsIncluded).toBe(true);
    expect(third.isTranscriptIncluded).toBe(false);
  });

  it("files a report over a workspace shared with the account as the device's own, with no agent to ask", async () => {
    const calls: Array<{ url: string; body: unknown }> = [];
    setPendingHelpLaunch({
      workspaceAgentId: "agent-shared",
      isAssistAvailable: true,
    });
    const model = new HelpModel({
      storage: memoryStorage(),
      isWorkspaceOwned: (workspaceAgentId) =>
        workspaceAgentId !== "agent-shared",
      platform: platformOverFetch((url, init) => {
        calls.push({ url, body: JSON.parse(String(init?.body)) });
        return Promise.resolve(jsonResponse({ ok: true, event_id: "abc123" }));
      }),
    });
    model.description = "it broke";

    await model.submit();

    expect(model.mode).toBe("report");
    expect(model.launch.workspaceAgentId).toBe("");
    const reportCall = calls.find((call) => call.url === "/help/report");
    expect(reportCall?.body).toMatchObject({ workspace_agent_id: "" });
  });

  it("sends the diagnostics choices with the report", async () => {
    setPendingHelpLaunch({ workspaceAgentId: "agent-1" });
    const { calls, fetcher } = recordingFetcher({
      ok: true,
      event_id: "abc123",
    });
    const model = new HelpModel({
      storage: memoryStorage(),
      platform: platformOverFetch(fetcher),
    });
    model.description = "it broke";
    model.setTranscriptIncluded(false);

    await model.submit();

    const reportCall = calls.find((call) => call.url === "/help/report");
    expect(reportCall).toBeDefined();
    // Pinned exactly: this is the contract POST /help/report parses.
    expect(reportCall?.body).toEqual({
      description: "it broke",
      remote_access: false,
      workspace_agent_id: "agent-1",
      include_logs: true,
      include_transcript: false,
      error_details: "",
    });
  });
});

describe("HelpModel report-ID copy", () => {
  it("flashes the copied confirmation and clears it after the flash window", async () => {
    vi.useFakeTimers();
    try {
      const model = new HelpModel({
        storage: memoryStorage(),
        clipboardWrite: () => Promise.resolve(),
      });
      model.sentEventId = "abc123";

      await model.copyReportId();

      expect(model.isReportIdCopied).toBe(true);
      vi.runAllTimers();
      expect(model.isReportIdCopied).toBe(false);
    } finally {
      vi.useRealTimers();
    }
  });

  it("shows no confirmation when the clipboard write is rejected", async () => {
    // An insecure context or denied permission: the ID stays visible and
    // quotable, so the failure costs only the flash.
    const model = new HelpModel({
      storage: memoryStorage(),
      clipboardWrite: () => Promise.reject(new Error("denied")),
    });
    model.sentEventId = "abc123";

    await model.copyReportId();

    expect(model.isReportIdCopied).toBe(false);
  });
});

describe("stageHelpLaunchFromRoute", () => {
  it("keeps the agent's staged diagnosis when the route also names the machine", () => {
    // A route param must not blank the fields it does not carry: the
    // agent-report launch rides both carriers at once (see
    // stageHelpLaunchFromRoute).
    setPendingHelpLaunch({
      workspaceAgentId: "agent-1",
      description: "the diagnosis",
      isAgentReport: true,
      workspaceName: "octopus",
    });

    stageHelpLaunchFromRoute({ workspace: "agent-1" });

    const launch = takePendingHelpLaunch();
    expect(launch).toEqual({
      workspaceAgentId: "agent-1",
      isAssistAvailable: false,
      description: "the diagnosis",
      isAgentReport: true,
      workspaceName: "octopus",
      errorDetails: "",
      errorWorkspaceAgentId: "",
    });
  });

  it("lets the route's params win over the staged launch, field by field", () => {
    setPendingHelpLaunch({
      workspaceAgentId: "agent-1",
      description: "staged",
      workspaceName: "octopus",
    });

    stageHelpLaunchFromRoute({
      workspace: "agent-1",
      assist: "1",
      description: "from the link",
    });

    expect(takePendingHelpLaunch()).toEqual({
      workspaceAgentId: "agent-1",
      isAssistAvailable: true,
      description: "from the link",
      isAgentReport: false,
      workspaceName: "octopus",
      errorDetails: "",
      errorWorkspaceAgentId: "",
    });
  });

  it("drops a launch staged for a machine other than the one the route names", () => {
    // A launch left staged by an ask nothing consumed is not this route's:
    // merged, the form would be addressed to the machine the route names --
    // and so would the logs and transcript the report collects -- while
    // holding what the other machine said.
    setPendingHelpLaunch({
      workspaceAgentId: "agent-1",
      description: "the diagnosis",
      isAgentReport: true,
      workspaceName: "octopus",
    });

    stageHelpLaunchFromRoute({ workspace: "agent-2" });

    expect(takePendingHelpLaunch()).toEqual({
      workspaceAgentId: "agent-2",
      isAssistAvailable: false,
      description: "",
      isAgentReport: false,
      workspaceName: "",
      errorDetails: "",
      errorWorkspaceAgentId: "",
    });
  });

  it("keeps a machine's report off a Help opened over no machine", () => {
    // The titlebar bug button on Home routes to plain /help; a report staged
    // for a machine and never shown must not surface there as if it were this
    // open's own.
    setPendingHelpLaunch({
      workspaceAgentId: "agent-1",
      description: "the diagnosis",
      isAgentReport: true,
    });

    stageHelpLaunchFromRoute({});

    expect(takePendingHelpLaunch()).toBeNull();

    setPendingHelpLaunch({ description: "no machine", isAgentReport: true });

    stageHelpLaunchFromRoute({});

    expect(takePendingHelpLaunch()).toMatchObject({
      workspaceAgentId: "",
      description: "no machine",
    });
  });

  it("stages nothing when neither the route nor the opener carried a launch", () => {
    stageHelpLaunchFromRoute({});

    expect(takePendingHelpLaunch()).toBeNull();
  });
});

describe("HelpModel drafts", () => {
  function sentFetcher(): (
    url: string,
    init?: RequestInit,
  ) => Promise<Response> {
    return () => Promise.resolve(jsonResponse({ event_id: "evt-1" }));
  }

  it("reopens an agent's diagnosis, as the user edited it, after the form closed unsent", () => {
    forgetHelpDrafts();
    setPendingHelpLaunch({
      workspaceAgentId: "agent-1",
      description: "diagnosis",
      isAgentReport: true,
      workspaceName: "alpha",
    });
    const first = new HelpModel({ storage: memoryStorage() });
    first.description = "diagnosis\n\nand it froze";
    first.retainDraft();

    setPendingHelpLaunch({
      workspaceAgentId: "agent-1",
      isAssistAvailable: true,
    });
    const reopened = new HelpModel({ storage: memoryStorage() });

    expect(reopened.description).toBe("diagnosis\n\nand it froze");
    expect(reopened.launch.isAgentReport).toBe(true);
    expect(reopened.launch.workspaceName).toBe("alpha");
    expect(reopened.mode).toBe("report");
  });

  it("reopens what the user typed and an error's attached details", () => {
    forgetHelpDrafts();
    setPendingHelpLaunch({
      workspaceAgentId: "",
      errorDetails: "HTTP 502\nboom",
    });
    const first = new HelpModel({ storage: memoryStorage() });
    first.description = "it broke";
    first.retainDraft();

    const reopened = new HelpModel({ storage: memoryStorage() });

    expect(reopened.description).toBe("it broke");
    expect(reopened.launch.errorDetails).toBe("HTTP 502\nboom");
  });

  it("reopens an agent-help draft as a report once the workspace no longer offers an agent", () => {
    forgetHelpDrafts();
    setPendingHelpLaunch({
      workspaceAgentId: "agent-1",
      isAssistAvailable: true,
    });
    const first = new HelpModel({ storage: memoryStorage() });
    expect(first.mode).toBe("agent");
    first.description = "the sidebar froze";
    first.retainDraft();

    setPendingHelpLaunch({
      workspaceAgentId: "agent-1",
      isAssistAvailable: false,
    });
    const reopened = new HelpModel({ storage: memoryStorage() });

    expect(reopened.description).toBe("the sidebar froze");
    expect(reopened.launch.isAssistAvailable).toBe(false);
    expect(reopened.mode).toBe("report");
  });

  it("keeps a draft to its own machine", () => {
    forgetHelpDrafts();
    setPendingHelpLaunch({
      workspaceAgentId: "agent-1",
      description: "diagnosis",
      isAgentReport: true,
    });
    new HelpModel({ storage: memoryStorage() }).retainDraft();

    setPendingHelpLaunch({ workspaceAgentId: "agent-2" });
    expect(new HelpModel({ storage: memoryStorage() }).description).toBe("");
    setPendingHelpLaunch({ workspaceAgentId: "agent-1" });
    expect(new HelpModel({ storage: memoryStorage() }).description).toBe(
      "diagnosis",
    );
  });

  it("shows a new report's own content over an older draft", () => {
    forgetHelpDrafts();
    setPendingHelpLaunch({
      workspaceAgentId: "agent-1",
      description: "old",
      isAgentReport: true,
    });
    new HelpModel({ storage: memoryStorage() }).retainDraft();

    setPendingHelpLaunch({
      workspaceAgentId: "agent-1",
      description: "new",
      isAgentReport: true,
    });
    expect(new HelpModel({ storage: memoryStorage() }).description).toBe("new");
  });

  it("drops the draft once the report is sent", async () => {
    forgetHelpDrafts();
    setPendingHelpLaunch({
      workspaceAgentId: "agent-1",
      description: "diagnosis",
      isAgentReport: true,
    });
    const model = new HelpModel({
      storage: memoryStorage(),
      platform: platformOverFetch(sentFetcher()),
    });
    model.retainDraft();
    await model.submit();
    expect(model.phase).toBe("sent");
    model.retainDraft();

    setPendingHelpLaunch({ workspaceAgentId: "agent-1" });
    expect(new HelpModel({ storage: memoryStorage() }).description).toBe("");
  });

  it("drops a draft kept while the report was on its way once it is sent", async () => {
    forgetHelpDrafts();
    setPendingHelpLaunch({
      workspaceAgentId: "agent-1",
      description: "diagnosis",
      isAgentReport: true,
    });
    let answer: (response: Response) => void = () => {};
    const model = new HelpModel({
      storage: memoryStorage(),
      platform: platformOverFetch(
        () =>
          new Promise<Response>((resolve) => {
            answer = resolve;
          }),
      ),
    });
    const sending = model.submit();
    model.retainDraft();
    answer(jsonResponse({ event_id: "evt-1" }));
    await sending;
    expect(model.phase).toBe("sent");

    setPendingHelpLaunch({ workspaceAgentId: "agent-1" });
    expect(new HelpModel({ storage: memoryStorage() }).description).toBe("");
  });

  it("drops the draft once the user cleared what it held", () => {
    forgetHelpDrafts();
    setPendingHelpLaunch({ workspaceAgentId: "agent-1" });
    const first = new HelpModel({ storage: memoryStorage() });
    first.description = "typed";
    first.retainDraft();
    setPendingHelpLaunch({ workspaceAgentId: "agent-1" });
    const second = new HelpModel({ storage: memoryStorage() });
    expect(second.description).toBe("typed");
    second.description = "  ";
    second.retainDraft();

    setPendingHelpLaunch({ workspaceAgentId: "agent-1" });
    expect(new HelpModel({ storage: memoryStorage() }).description).toBe("");
  });

  it("starts over from this open once the user discards a reopened agent's report", () => {
    forgetHelpDrafts();
    setPendingHelpLaunch({
      workspaceAgentId: "agent-1",
      description: "diagnosis",
      isAgentReport: true,
    });
    const first = new HelpModel({ storage: memoryStorage() });
    expect(first.isDraftRestored).toBe(false);
    first.retainDraft();
    setPendingHelpLaunch({
      workspaceAgentId: "agent-1",
      isAssistAvailable: true,
    });
    const reopened = new HelpModel({ storage: memoryStorage() });
    expect(reopened.isDraftRestored).toBe(true);

    reopened.discardDraft();

    expect(reopened.isDraftRestored).toBe(false);
    expect(reopened.description).toBe("");
    expect(reopened.launch.isAgentReport).toBe(false);
    expect(reopened.mode).toBe("agent");
    reopened.retainDraft();
    setPendingHelpLaunch({ workspaceAgentId: "agent-1" });
    expect(new HelpModel({ storage: memoryStorage() }).isDraftRestored).toBe(
      false,
    );
  });
});

describe("HelpModel drafts kept across a reload", () => {
  const STORED_KEY = "minds.help.drafts";
  type DraftStorage = Pick<Storage, "getItem" | "setItem">;

  /** A form for agent-1's agent report, closed unsent with `storage`. */
  function closeAgentReport(storage: DraftStorage): void {
    setPendingHelpLaunch({
      workspaceAgentId: "agent-1",
      description: "diagnosis",
      isAgentReport: true,
      workspaceName: "alpha",
    });
    new HelpModel({ storage }).retainDraft();
  }

  /** Open a plain form over agent-1 after a reload: nothing in memory. */
  function reopenAfterReload(storage: DraftStorage): HelpModel {
    forgetHelpDrafts();
    setPendingHelpLaunch({ workspaceAgentId: "agent-1" });
    return new HelpModel({ storage });
  }

  function storedSet(storage: DraftStorage): {
    version: number;
    drafts: Record<string, Record<string, unknown>>;
  } {
    return JSON.parse(storage.getItem(STORED_KEY) ?? "null");
  }

  /** The stored draft kept for the form over `workspaceAgentId`. */
  function storedDraftOver(
    set: ReturnType<typeof storedSet>,
    workspaceAgentId: string,
  ): Record<string, unknown> {
    const draft = Object.values(set.drafts).find(
      (candidate) =>
        (candidate.launch as Record<string, unknown>).workspaceAgentId ===
        workspaceAgentId,
    );
    if (draft === undefined)
      throw new Error(`no draft over ${workspaceAgentId}`);
    return draft;
  }

  afterEach(() => {
    vi.useRealTimers();
    forgetHelpDrafts();
  });

  it("reopens an agent's report from storage", () => {
    const storage = memoryStorage();
    closeAgentReport(storage);

    const reopened = reopenAfterReload(storage);

    expect(reopened.description).toBe("diagnosis");
    expect(reopened.launch.isAgentReport).toBe(true);
    expect(reopened.launch.workspaceName).toBe("alpha");
  });

  it("drops the stored draft once the report is sent", async () => {
    const storage = memoryStorage();
    closeAgentReport(storage);
    forgetHelpDrafts();
    setPendingHelpLaunch({ workspaceAgentId: "agent-1" });
    const model = new HelpModel({
      storage,
      platform: platformOverFetch(() =>
        Promise.resolve(jsonResponse({ event_id: "evt-1" })),
      ),
    });
    await model.submit();
    model.retainDraft();

    expect(reopenAfterReload(storage).description).toBe("");
  });

  it.each([
    ["not JSON", () => "{not json"],
    ["not an object", () => JSON.stringify([1, 2])],
    [
      "another version",
      (raw: string) => raw.replace('"version":2', '"version":1'),
    ],
  ])("reads a stored set that is %s as empty", (_name, corrupt) => {
    const storage = memoryStorage();
    closeAgentReport(storage);
    storage.setItem(STORED_KEY, corrupt(storage.getItem(STORED_KEY) ?? ""));

    expect(reopenAfterReload(storage).description).toBe("");
  });

  it.each([
    [
      "a launch field missing",
      (d: Record<string, unknown>) => {
        delete (d.launch as Record<string, unknown>).errorDetails;
      },
    ],
    [
      "a launch field of another type",
      (d: Record<string, unknown>) => {
        (d.launch as Record<string, unknown>).isAgentReport = "yes";
      },
    ],
    [
      "an unknown mode",
      (d: Record<string, unknown>) => {
        d.mode = "chat";
      },
    ],
    [
      "no description",
      (d: Record<string, unknown>) => {
        delete d.description;
      },
    ],
    [
      "a save time in the future",
      (d: Record<string, unknown>) => {
        d.savedAt = Date.now() + 60_000;
      },
    ],
  ])("skips a stored draft with %s, keeping the others", (_name, corrupt) => {
    const storage = memoryStorage();
    closeAgentReport(storage);
    forgetHelpDrafts();
    setPendingHelpLaunch({ workspaceAgentId: "agent-2", errorDetails: "boom" });
    new HelpModel({ storage }).retainDraft();
    const set = storedSet(storage);
    corrupt(storedDraftOver(set, "agent-1"));
    storage.setItem(STORED_KEY, JSON.stringify(set));

    expect(reopenAfterReload(storage).description).toBe("");
    setPendingHelpLaunch({ workspaceAgentId: "agent-2" });
    expect(new HelpModel({ storage }).launch.errorDetails).toBe("boom");
  });

  it("does not reopen a draft older than a week", () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-12-01T00:00:00Z"));
    const storage = memoryStorage();
    closeAgentReport(storage);
    vi.setSystemTime(new Date("2026-12-07T23:00:00Z"));
    expect(reopenAfterReload(storage).description).toBe("diagnosis");
    vi.setSystemTime(new Date("2026-12-08T01:00:00Z"));
    expect(reopenAfterReload(storage).description).toBe("");
  });

  it("does not reopen a draft older than a week when the page was never reloaded", () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-12-01T00:00:00Z"));
    const storage = memoryStorage();
    closeAgentReport(storage);
    vi.setSystemTime(new Date("2026-12-08T01:00:00Z"));

    setPendingHelpLaunch({ workspaceAgentId: "agent-1" });
    expect(new HelpModel({ storage }).description).toBe("");
  });

  it("keeps the draft in memory when the storage refuses every read and write", () => {
    const refusing = {
      getItem: () => {
        throw new Error("denied");
      },
      setItem: () => {
        throw new Error("quota");
      },
    } satisfies DraftStorage;
    closeAgentReport(refusing);
    setPendingHelpLaunch({ workspaceAgentId: "agent-1" });
    expect(new HelpModel({ storage: refusing }).description).toBe("diagnosis");
  });
});

describe("HelpModel drafts per account", () => {
  /** Close agent-1's agent report unsent in `accountId`'s window. */
  function closeAgentReportAs(
    storage: Storage | ReturnType<typeof memoryStorage>,
    accountId: string,
  ): void {
    setPendingHelpLaunch({
      workspaceAgentId: "agent-1",
      description: `${accountId}'s diagnosis`,
      isAgentReport: true,
    });
    new HelpModel({ storage, accountId }).retainDraft();
  }

  function reopenAs(
    storage: Storage | ReturnType<typeof memoryStorage>,
    accountId: string,
  ): HelpModel {
    setPendingHelpLaunch({ workspaceAgentId: "agent-1" });
    return new HelpModel({ storage, accountId });
  }

  afterEach(() => {
    forgetHelpDrafts();
  });

  it("reopens a draft only for the account that left it, before and after a reload", () => {
    const storage = memoryStorage();
    closeAgentReportAs(storage, "user-a");

    expect(reopenAs(storage, "user-b").description).toBe("");
    expect(reopenAs(storage, "user-a").description).toBe("user-a's diagnosis");
    forgetHelpDrafts();
    expect(reopenAs(storage, "user-b").description).toBe("");
    expect(reopenAs(storage, "user-a").description).toBe("user-a's diagnosis");
  });

  it("keeps each account's draft over the same machine apart", () => {
    const storage = memoryStorage();
    closeAgentReportAs(storage, "user-a");
    closeAgentReportAs(storage, "user-b");
    forgetHelpDrafts();

    expect(reopenAs(storage, "user-a").description).toBe("user-a's diagnosis");
    expect(reopenAs(storage, "user-b").description).toBe("user-b's diagnosis");
  });

  it("does not reopen a stored draft that names another account than the one it is kept under", () => {
    const storage = memoryStorage();
    closeAgentReportAs(storage, "user-a");
    const raw = storage.getItem("minds.help.drafts") ?? "";
    storage.setItem(
      "minds.help.drafts",
      raw.replace('"accountId":"user-a"', '"accountId":"user-b"'),
    );
    forgetHelpDrafts();

    expect(reopenAs(storage, "user-a").description).toBe("");
  });

  it("forgets the drafts of an account that signs out, in memory and in storage, and keeps the others'", () => {
    const storage = memoryStorage();
    closeAgentReportAs(storage, "user-a");
    closeAgentReportAs(storage, "user-b");

    forgetHelpDraftsOf("user-a", storage);

    expect(reopenAs(storage, "user-a").description).toBe("");
    forgetHelpDrafts();
    expect(reopenAs(storage, "user-a").description).toBe("");
    expect(reopenAs(storage, "user-b").description).toBe("user-b's diagnosis");
  });
});
