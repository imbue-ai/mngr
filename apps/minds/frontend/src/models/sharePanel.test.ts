import { afterEach, describe, expect, it, vi } from "vitest";
import { installProfiling } from "../platform/desktop/profiling";
import { clearAppContextForTests } from "../app-context";
import {
  fakeProfilingEnvironment,
  postedProfileEvents,
  SAVED_SHARE_LINK_SUFFIX,
  settle,
  SHARING_LOCAL_READ_SUFFIX,
  sharePanelOptions,
  UNVERIFIED_REFUSAL,
} from "../testing";
import { WINDOW_LOGIN_LAPSED_SENTENCE } from "./errors";
import type { RequestResult, ResponseBody } from "./errors";
import { createAppQueryClient } from "./queryClient";
import type {
  MachineSharingResponse,
  SharingGrantList,
  SharingGrantsDocument,
  VisitingAgentEntry,
  VisitingAgentPendingInvite,
} from "./workspaceOptions";
import {
  connectorRefusal,
  connectorRefusalResponse,
  forwardedResponse,
  isResolveUserRequest,
  platformOverFetch,
  UNVERIFIED_REFUSAL_STATUS,
} from "../testing";
import { REWRITE_LIMIT } from "../platform/rebuiltWrite";
import { NEWER_WORKSPACE_SENTENCE } from "../platform/workspace/routes";
import {
  grantList,
  grantsDocument,
  grantsPushed,
  sharingStatus,
} from "../platform/workspace/sharing.testing";
import { shareFailureFrom } from "./shareFailures";
import { SharePanelModel } from "./sharePanel";
import type { Grant, SharePanelModelOptions } from "./sharePanel";

const WHOLE = "system_interface";

type FetchResult = RequestResult;

interface RecordedRequest {
  url: string;
  method: string;
  body: unknown;
}

type Responder = (
  url: string,
  init?: RequestInit,
) => FetchResult | Promise<FetchResult>;

interface Deferred {
  promise: Promise<FetchResult>;
  resolve: (result: FetchResult) => void;
}

/** A promise a test settles when it wants the write it stands for to land. */
function deferred(): Deferred {
  let resolve: (result: FetchResult) => void = () => undefined;
  const promise = new Promise<FetchResult>((resolveResult) => {
    resolve = resolveResult;
  });
  return { promise, resolve };
}

function makeSharePanel(
  responder: Responder,
  overrides: Partial<SharePanelModelOptions> = {},
  served: { isLocalReadServed?: boolean; isSavedLinkServed?: boolean } = {},
): { model: SharePanelModel; requests: RecordedRequest[] } {
  const requests: RecordedRequest[] = [];
  const model = new SharePanelModel(
    sharePanelOptions(
      {
      fetchJson: (url: string, init?: RequestInit) => {
        requests.push({
          url,
          method: init?.method ?? "GET",
          body:
            typeof init?.body === "string"
              ? (JSON.parse(init.body) as unknown)
              : null,
        });
        return Promise.resolve(responder(url, init));
      },
      ...overrides,
      },
      served,
    ),
  );
  return { model, requests };
}

function sharingResponse(
  overrides: Partial<MachineSharingResponse> = {},
): MachineSharingResponse {
  return {
    enabled: true,
    url: "https://m.relay.example/",
    grants: grantsDocument(),
    ...overrides,
  };
}

function okResult(body: unknown): FetchResult {
  return { ok: true, status: 200, body };
}

/** The 400 the grants route answers with when it refuses one domain. */
function refusalResult(domain: string): FetchResult {
  return {
    ok: false,
    status: 400,
    body: {
      error: "grant_refused",
      refusals: [
        {
          scope: "workspace",
          kind: "email_domain",
          value: domain,
          message: `${domain} cannot be granted permissions because it is a public email provider.`,
        },
      ],
    },
  };
}

/** The document a grants write is sending, for a stub that echoes it back the
 * way the route does. */
function sentDocument(init: RequestInit | undefined): SharingGrantsDocument {
  return (JSON.parse(init?.body as string) as { grants: SharingGrantsDocument })
    .grants;
}

/** The whole document a recorded grants write carried. */
function writtenDocument(request: RecordedRequest): SharingGrantsDocument {
  return (request.body as { grants: SharingGrantsDocument }).grants;
}

function grantsWrites(requests: RecordedRequest[]): RecordedRequest[] {
  return requests.filter(
    (request) => request.method === "PUT" && request.url.endsWith("/grants"),
  );
}

function grantValues(
  model: SharePanelModel,
  target = WHOLE,
): (string | null)[] {
  return model.grantsFor(target).map((grant) => grant.grantee.value);
}

/** The words a row shows for its failure, or null while it has not failed. */
function failureMessageOf(grant: Grant): string | null {
  return grant.status.state === "failed"
    ? grant.status.failure.error.message
    : null;
}

/** A row status that failed with the given sentence. */
function failedStatus(
  failedOperation: "add" | "remove",
  message: string,
  isRefused = false,
): unknown {
  return {
    state: "failed",
    failedOperation,
    failure: expect.objectContaining({
      error: expect.objectContaining({ message }),
    }),
    isRefused,
  };
}

/** What a refused invite or mobile-link send says, or null. */
function refusalMessageOf(
  state: { state: string } & { failure?: { error: { message: string } } },
): string | null {
  return state.state === "refused" && state.failure !== undefined
    ? state.failure.error.message
    : null;
}

/** The labels of the provisioning steps the panel reports as done. */
function stepsDone(model: SharePanelModel): string[] {
  return model.provisioningSteps
    .filter((step) => step.isDone)
    .map((step) => step.label);
}

describe("SharePanelModel profiling", () => {
  it("records a span per operation, naming the target and never the address", async () => {
    const environment = fakeProfilingEnvironment();
    const profiling = installProfiling(environment.options);
    try {
      const { model } = makeSharePanel(() => okResult(sharingResponse()));
      await model.load();
      model.addGrant(WHOLE, "email", "friend@example.com");
      await settle();
      await model.unpublish();
      await model.publish();

      environment.fireTimer();
      const events = postedProfileEvents(environment);
      expect(new Set(events.map((event) => event.name))).toEqual(
        new Set([
          "share_panel.load",
          "share_panel.refresh_outcomes",
          "share_panel.add_grant",
          "share_panel.write_grants",
          "share_panel.unpublish",
          "share_panel.publish",
        ]),
      );
      expect(
        events.find((event) => event.name === "share_panel.add_grant")?.args,
      ).toEqual({ target: WHOLE, kind: "email" });
      expect(JSON.stringify(events)).not.toContain("friend@example.com");
    } finally {
      profiling.uninstall();
    }
  });
});

describe("SharePanelModel load", () => {
  it("keys the sharing API by the workspace id when one is known", async () => {
    const { model, requests } = makeSharePanel(
      () => okResult(sharingResponse()),
      { agentId: "agent-" + "b".repeat(32) },
    );

    await model.load();

    expect(requests[0].url).toBe(
      "/api/v1/workspace-sharing/agent-" + "b".repeat(32),
    );
    expect(model.loadStatus).toBe("ready");
  });

  it("draws an app with the icon a read of its sharing names, and keeps the options' icons where a read names none", async () => {
    const named = makeSharePanel(
      () => okResult(sharingResponse({ service_icons: { web: "<svg id='read'/>" } })),
      { serviceIcons: { web: "<svg id='options'/>", docs: "<svg id='docs'/>" } },
    ).model;
    expect(named.targetIcon("web")).toBe("<svg id='options'/>");
    await named.load();
    expect(named.targetIcon("web")).toBe("<svg id='read'/>");
    // The read named every icon the workspace has.
    expect(named.targetIcon("docs")).toBeNull();

    const unnamed = makeSharePanel(() => okResult(sharingResponse()), {
      serviceIcons: { web: "<svg id='options'/>" },
    }).model;
    await unnamed.load();
    expect(unnamed.targetIcon("web")).toBe("<svg id='options'/>");
    expect(unnamed.targetIcon("docs")).toBeNull();
  });

  it("reads the grants of an unpublished workspace", async () => {
    const { model } = makeSharePanel(() =>
      okResult(
        sharingResponse({
          enabled: false,
          url: null,
          grants: grantsDocument({ emails: ["friend@example.com"] }),
        }),
      ),
    );

    await model.load();

    expect(model.isPublished).toBe(false);
    expect(grantValues(model)).toEqual(["friend@example.com"]);
  });

  it("leaves the granter's own address out of the rows, and keeps it in the document it writes", async () => {
    const { model, requests } = makeSharePanel((url, init) =>
      okResult(
        sharingResponse({
          grants:
            init?.method === "PUT"
              ? sentDocument(init)
              : grantsDocument({
                  emails: ["Owner@Example.com", "friend@example.com"],
                }),
        }),
      ),
    );

    await model.load();

    // Imbue Cloud grants a new workspace to its owner's address.
    expect(grantValues(model)).toEqual(["friend@example.com"]);
    expect(model.grantCount(WHOLE)).toBe(1);
    expect(model.inheritedGrants().map((grant) => grant.grantee.value)).toEqual(
      ["friend@example.com"],
    );

    model.addGrant(WHOLE, "email", "second@example.com");
    await settle();

    expect(
      new Set(writtenDocument(grantsWrites(requests)[0]).workspace.emails),
    ).toEqual(
      new Set([
        "Owner@Example.com",
        "friend@example.com",
        "second@example.com",
      ]),
    );
    expect(grantValues(model)).toEqual([
      "friend@example.com",
      "second@example.com",
    ]);
  });

  it("re-runs a failed removal while publishing is off", async () => {
    let writeCount = 0;
    const { model, requests } = makeSharePanel((url, init) => {
      if (init?.method === "DELETE")
        return okResult(
          sharingResponse({
            enabled: false,
            url: null,
            grants: grantsDocument({ emails: ["friend@example.com"] }),
          }),
        );
      if (init?.method === "PUT") {
        writeCount += 1;
        if (writeCount === 1) return { ok: false, status: 500, body: {} };
        return okResult(
          sharingResponse({
            enabled: false,
            url: null,
            grants: sentDocument(init),
          }),
        );
      }
      return okResult(
        sharingResponse({
          grants: grantsDocument({ emails: ["friend@example.com"] }),
        }),
      );
    });
    await model.load();
    await model.unpublish();
    expect(model.canAdd).toBe(false);

    model.removeGrant(WHOLE, model.grantsFor(WHOLE)[0].key);
    await settle();
    const restored = model.grantsFor(WHOLE)[0];
    expect(restored.status).toEqual(
      failedStatus(
        "remove",
        "Couldn't save this change. Try again. If this persists, report a bug.",
      ),
    );

    model.retryGrant(WHOLE, restored.key);
    await settle();

    expect(grantValues(model)).toEqual([]);
    expect(writtenDocument(grantsWrites(requests)[1]).workspace.emails).toEqual(
      [],
    );
  });

  it("refuses to edit against grants the backend could not read", async () => {
    const { model, requests } = makeSharePanel(() =>
      okResult(sharingResponse({ grants: null })),
    );

    await model.load();

    expect(model.loadStatus).toBe("load_failed");
    expect(model.loadFailure?.error.message).toContain(
      "Couldn't read who this workspace is shared with",
    );
    expect(model.loadFailure?.remedies).toEqual(["retry"]);
    // Adding against a list nobody has seen would replace it.
    expect(model.canAdd).toBe(false);

    model.addGrant(WHOLE, "email", "friend@example.com");
    await settle();

    expect(model.grantsFor(WHOLE)).toHaveLength(0);
    expect(grantsWrites(requests)).toHaveLength(0);
  });

  it("offers no retry of a row while the stored list is unknown", async () => {
    let isFirstRead = true;
    const { model, requests } = makeSharePanel(() => {
      if (isFirstRead) {
        isFirstRead = false;
        return okResult(
          sharingResponse({
            grants: grantsDocument({ emails: ["friend@example.com"] }),
          }),
        );
      }
      return okResult(sharingResponse({ grants: null }));
    });
    await model.load();
    const key = model.grantsFor(WHOLE)[0].key;
    await model.load();
    expect(model.canAdd).toBe(false);

    model.retryGrant(WHOLE, key);
    await settle();

    expect(grantsWrites(requests)).toHaveLength(0);
  });
});

describe("SharePanelModel adding a grant", () => {
  it("shows the row at once and settles it when the write lands", async () => {
    const write = deferred();
    const { model, requests } = makeSharePanel((url, init) => {
      if (init?.method === "PUT") return write.promise;
      return okResult(sharingResponse());
    });
    await model.load();

    model.addGrant(WHOLE, "email", "friend@example.com");

    expect(grantValues(model)).toEqual(["friend@example.com"]);
    expect(model.grantsFor(WHOLE)[0].status.state).toBe("saving");
    await settle();
    expect(grantsWrites(requests)).toHaveLength(1);
    expect(writtenDocument(grantsWrites(requests)[0]).workspace.emails).toEqual(
      ["friend@example.com"],
    );

    write.resolve(
      okResult(
        sharingResponse({
          grants: grantsDocument({ emails: ["friend@example.com"] }),
        }),
      ),
    );
    await settle();

    expect(model.grantsFor(WHOLE)[0].status.state).toBe("settled");
  });

  describe("a save answered that the grants changed somewhere else", () => {
    const GRANTS_MOVED: FetchResult = {
      ok: false,
      status: 409,
      body: {
        error:
          "Who this workspace is shared with changed somewhere else, so this change was not saved over it.",
        reason: "GRANTS_MOVED",
      },
    };

    /** A panel over a workspace that holds `read` until the panel's first
     * save, which finds that another client has stored `changedElsewhere`.
     * Each later save is stored as it was sent. */
    function panelWhoseFirstSaveFindsGrantsChanged(
      read: SharingGrantsDocument,
      changedElsewhere: SharingGrantsDocument,
    ): { model: SharePanelModel; requests: RecordedRequest[] } {
      let stored = read;
      let isFirstWrite = true;
      return makeSharePanel((_url, init) => {
        if (init?.method !== "PUT")
          return okResult(sharingResponse({ grants: stored }));
        if (isFirstWrite) {
          isFirstWrite = false;
          stored = changedElsewhere;
          return GRANTS_MOVED;
        }
        stored = sentDocument(init);
        return okResult(sharingResponse({ grants: stored }));
      });
    }

    it("reads the grants again and sends its change on top of what another client saved", async () => {
      // Another client admits carol after this panel read the grants.
      const { model, requests } = panelWhoseFirstSaveFindsGrantsChanged(
        grantsDocument({ emails: ["bob@example.com"] }),
        grantsDocument({ emails: ["bob@example.com", "carol@example.com"] }),
      );
      await model.load();

      model.addGrant(WHOLE, "email", "friend@example.com");
      await settle();

      const writes = grantsWrites(requests);
      expect(writes).toHaveLength(2);
      expect(writtenDocument(writes[0]).workspace.emails).toEqual([
        "bob@example.com",
        "friend@example.com",
      ]);
      expect([...writtenDocument(writes[1]).workspace.emails].sort()).toEqual([
        "bob@example.com",
        "carol@example.com",
        "friend@example.com",
      ]);
      expect([...grantValues(model)].sort()).toEqual([
        "bob@example.com",
        "carol@example.com",
        "friend@example.com",
      ]);
      expect(model.grantsFor(WHOLE).map((grant) => grant.status.state)).toEqual(
        ["settled", "settled", "settled"],
      );
    });

    it("still takes out a grant it was removing, and keeps what another client added", async () => {
      const { model, requests } = panelWhoseFirstSaveFindsGrantsChanged(
        grantsDocument({ emails: ["bob@example.com", "dan@example.com"] }),
        grantsDocument({
          emails: ["bob@example.com", "dan@example.com", "carol@example.com"],
        }),
      );
      await model.load();
      const dan = model
        .grantsFor(WHOLE)
        .find((grant) => grant.grantee.value === "dan@example.com");
      if (dan === undefined) throw new Error("the panel lists no row for dan");

      model.removeGrant(WHOLE, dan.key);
      await settle();

      const writes = grantsWrites(requests);
      expect(writes).toHaveLength(2);
      expect([...writtenDocument(writes[1]).workspace.emails].sort()).toEqual([
        "bob@example.com",
        "carol@example.com",
      ]);
      expect([...grantValues(model)].sort()).toEqual([
        "bob@example.com",
        "carol@example.com",
      ]);
    });

    it("gives up after the limit of saves built again, and offers the row's retry", async () => {
      const { model, requests } = makeSharePanel((_url, init) =>
        init?.method === "PUT"
          ? GRANTS_MOVED
          : okResult(sharingResponse({ grants: grantsDocument() })),
      );
      await model.load();

      model.addGrant(WHOLE, "email", "friend@example.com");
      await settle();

      expect(grantsWrites(requests)).toHaveLength(REWRITE_LIMIT + 1);
      expect(failureMessageOf(model.grantsFor(WHOLE)[0])).toBe(
        "Who this workspace is shared with kept changing somewhere else, so this change wasn't saved. *Try again.*",
      );
    });
  });

  it("saves a grant on the app target it was added to", async () => {
    const { model, requests } = makeSharePanel(() =>
      okResult(sharingResponse()),
    );
    await model.load();

    model.addGrant("web", "email", "friend@example.com");
    await settle();

    const document = writtenDocument(grantsWrites(requests)[0]);
    expect(document.services["web"].emails).toEqual(["friend@example.com"]);
    expect(document.workspace.emails).toEqual([]);
    expect(model.grantCount("web")).toBe(1);
    expect(model.grantCount(WHOLE)).toBe(0);
  });

  it("grants nothing while publishing is off", async () => {
    const { model, requests } = makeSharePanel(() =>
      okResult(sharingResponse({ enabled: false, url: null })),
    );
    await model.load();

    model.addGrant(WHOLE, "email", "friend@example.com");
    await settle();

    expect(model.grantsFor(WHOLE)).toHaveLength(0);
    expect(grantsWrites(requests)).toHaveLength(0);
    expect(model.addRow(WHOLE).refusalMessage).toBeNull();
  });
});

describe("SharePanelModel write queue", () => {
  it("coalesces every edit made during a write into exactly one further write", async () => {
    const writes: Deferred[] = [];
    const { model, requests } = makeSharePanel((url, init) => {
      if (init?.method === "PUT") {
        const write = deferred();
        writes.push(write);
        return write.promise;
      }
      return okResult(sharingResponse());
    });
    await model.load();

    model.addGrant(WHOLE, "email", "first@example.com");
    await settle();
    expect(writes).toHaveLength(1);

    model.addGrant(WHOLE, "email", "second@example.com");
    model.addGrant(WHOLE, "email_domain", "example.org");
    await settle();
    expect(writes).toHaveLength(1);

    writes[0].resolve(
      okResult(
        sharingResponse({
          grants: grantsDocument({ emails: ["first@example.com"] }),
        }),
      ),
    );
    await settle();

    expect(writes).toHaveLength(2);
    const second = writtenDocument(grantsWrites(requests)[1]);
    expect(second.workspace.emails).toEqual([
      "first@example.com",
      "second@example.com",
    ]);
    expect(second.workspace.email_domains).toEqual(["example.org"]);

    writes[1].resolve(
      okResult(
        sharingResponse({
          grants: grantsDocument({
            emails: ["first@example.com", "second@example.com"],
            email_domains: ["example.org"],
          }),
        }),
      ),
    );
    await settle();
    expect(writes).toHaveLength(2);
  });

  it("keeps a row added during a write that the write's readback cannot carry", async () => {
    const writes: Deferred[] = [];
    const { model } = makeSharePanel((url, init) => {
      if (init?.method === "PUT") {
        const write = deferred();
        writes.push(write);
        return write.promise;
      }
      return okResult(sharingResponse());
    });
    await model.load();

    model.addGrant(WHOLE, "email", "first@example.com");
    await settle();
    model.addGrant(WHOLE, "email", "second@example.com");

    writes[0].resolve(
      okResult(
        sharingResponse({
          grants: grantsDocument({ emails: ["first@example.com"] }),
        }),
      ),
    );
    await settle();

    expect(grantValues(model)).toEqual([
      "first@example.com",
      "second@example.com",
    ]);
    expect(model.grantsFor(WHOLE)[0].status.state).toBe("settled");
    expect(model.grantsFor(WHOLE)[1].status.state).toBe("saving");
  });
});

describe("SharePanelModel write failures", () => {
  it("offers a bug report for a change the workspace could not write", async () => {
    const { model } = makeSharePanel((url, init) => {
      if (init?.method === "PUT")
        return {
          ok: false,
          status: 502,
          body: { error: "exec died", reason: "WRITE_FAILED" },
        };
      return okResult(sharingResponse());
    });
    await model.load();

    model.addGrant(WHOLE, "email", "friend@example.com");
    await settle();

    const status = model.grantsFor(WHOLE)[0].status;
    expect(status).toEqual(
      failedStatus(
        "add",
        "Couldn't save this change to the workspace. Try again. If this persists, report a bug.",
      ),
    );
    expect(status.state === "failed" && status.failure.isBugReportOffered).toBe(
      true,
    );
  });

  it("marks the rows a failed write carried and saves them again on retry", async () => {
    let isFirstWrite = true;
    const { model, requests } = makeSharePanel((url, init) => {
      if (init?.method === "PUT") {
        if (isFirstWrite) {
          isFirstWrite = false;
          return { ok: false, status: 500, body: { error: "boom" } };
        }
        return okResult(
          sharingResponse({
            grants: grantsDocument({ emails: ["friend@example.com"] }),
          }),
        );
      }
      return okResult(sharingResponse());
    });
    await model.load();

    model.addGrant(WHOLE, "email", "friend@example.com");
    await settle();

    const row = model.grantsFor(WHOLE)[0];
    expect(row.status).toEqual(
      failedStatus(
        "add",
        "Couldn't save this change. Try again. If this persists, report a bug.",
      ),
    );
    // The route's own words are kept for the details.
    expect(
      row.status.state === "failed" ? row.status.failure.error.details : "",
    ).toContain("boom");

    model.retryGrant(WHOLE, row.key);
    expect(model.grantsFor(WHOLE)[0].status.state).toBe("saving");
    await settle();

    expect(model.grantsFor(WHOLE)[0].status.state).toBe("settled");
    expect(grantsWrites(requests)).toHaveLength(2);
  });

  it("words the reason a failed write gave, on every row it carried", async () => {
    const REASON =
      "This workspace is too old to be shared. *Update it, then try again.*";
    const { model } = makeSharePanel((url, init) => {
      if (init?.method === "PUT")
        return {
          ok: false,
          status: 502,
          body: { error: "no share gateway", reason: "WORKSPACE_TOO_OLD" },
        };
      return okResult(
        sharingResponse({
          grants: grantsDocument({ emails: ["friend@example.com"] }),
        }),
      );
    });
    await model.load();

    model.removeGrant(WHOLE, model.grantsFor(WHOLE)[0].key);
    model.addGrant(WHOLE, "email_domain", "acme.example");
    await settle();

    expect(model.grantsFor(WHOLE).map(failureMessageOf)).toEqual([
      REASON,
      REASON,
    ]);
  });

  it("reports a write that got no answer as Imbue Studio not responding", async () => {
    const { model } = makeSharePanel((url, init) => {
      if (init?.method === "PUT") return { ok: false, status: 0, body: null };
      return okResult(sharingResponse());
    });
    await model.load();

    model.addGrant(WHOLE, "email", "friend@example.com");
    await settle();

    expect(failureMessageOf(model.grantsFor(WHOLE)[0])).toBe(
      "Imbue Studio didn't respond. Try again in a moment.",
    );
  });

  it("marks the row a refusal names and saves the rest of that write again without it", async () => {
    const writes: Deferred[] = [];
    const { model, requests } = makeSharePanel((url, init) => {
      if (init?.method === "PUT") {
        const write = deferred();
        writes.push(write);
        return write.promise;
      }
      return okResult(sharingResponse());
    });
    await model.load();

    model.addGrant(WHOLE, "email_domain", "example.net");
    model.addGrant(WHOLE, "email", "friend@example.com");
    await settle();
    expect(writes).toHaveLength(1);

    writes[0].resolve(refusalResult("example.net"));
    await settle();

    const refused = model.grantsFor(WHOLE)[0];
    expect(refused.grantee.value).toBe("example.net");
    expect(failureMessageOf(refused)).toContain("public email provider");
    // The refusal wrote nothing, so the address that rode it is still unsaved.
    expect(model.grantsFor(WHOLE)[1].status.state).toBe("saving");

    expect(writes).toHaveLength(2);
    const second = writtenDocument(grantsWrites(requests)[1]);
    expect(second.workspace.email_domains).toEqual([]);
    expect(second.workspace.emails).toEqual(["friend@example.com"]);

    writes[1].resolve(
      okResult(
        sharingResponse({
          grants: grantsDocument({ emails: ["friend@example.com"] }),
        }),
      ),
    );
    await settle();

    expect(model.grantsFor(WHOLE)[0].status.state).toBe("failed");
    expect(model.grantsFor(WHOLE)[1].status.state).toBe("settled");
  });

  it("keeps a removal the refused write carried and sends it again", async () => {
    const writes: Deferred[] = [];
    const { model, requests } = makeSharePanel((url, init) => {
      if (init?.method === "PUT") {
        const write = deferred();
        writes.push(write);
        return write.promise;
      }
      return okResult(
        sharingResponse({
          grants: grantsDocument({ emails: ["friend@example.com"] }),
        }),
      );
    });
    await model.load();

    model.removeGrant(WHOLE, model.grantsFor(WHOLE)[0].key);
    model.addGrant(WHOLE, "email_domain", "example.net");
    await settle();

    writes[0].resolve(refusalResult("example.net"));
    await settle();

    expect(grantValues(model)).toEqual(["example.net"]);
    expect(writtenDocument(grantsWrites(requests)[1]).workspace.emails).toEqual(
      [],
    );
  });

  it("reports the rows of a refusal that names nothing it can drop", async () => {
    const { model, requests } = makeSharePanel((url, init) => {
      if (init?.method === "PUT") return refusalResult("elsewhere.example");
      return okResult(sharingResponse());
    });
    await model.load();

    model.addGrant(WHOLE, "email", "friend@example.com");
    await settle();

    expect(model.grantsFor(WHOLE)[0].status).toEqual(
      failedStatus("add", "Couldn't save this change."),
    );
    expect(grantsWrites(requests)).toHaveLength(1);
  });
});

describe("SharePanelModel removing a grant", () => {
  it("drops the row at once and keeps it gone once the write lands", async () => {
    const { model, requests } = makeSharePanel((url, init) => {
      if (init?.method === "PUT") return okResult(sharingResponse());
      return okResult(
        sharingResponse({
          grants: grantsDocument({ emails: ["friend@example.com"] }),
        }),
      );
    });
    await model.load();
    const key = model.grantsFor(WHOLE)[0].key;

    model.removeGrant(WHOLE, key);

    expect(grantValues(model)).toEqual([]);
    await settle();
    expect(writtenDocument(grantsWrites(requests)[0]).workspace.emails).toEqual(
      [],
    );
    expect(grantValues(model)).toEqual([]);
  });

  it("returns the row marked failed when the removal cannot be saved", async () => {
    const { model } = makeSharePanel((url, init) => {
      if (init?.method === "PUT") return { ok: false, status: 0, body: null };
      return okResult(
        sharingResponse({
          grants: grantsDocument({
            emails: ["first@example.com", "second@example.com"],
          }),
        }),
      );
    });
    await model.load();

    model.removeGrant(WHOLE, model.grantsFor(WHOLE)[0].key);
    await settle();

    expect(grantValues(model)).toEqual([
      "first@example.com",
      "second@example.com",
    ]);
    expect(model.grantsFor(WHOLE)[0].status).toEqual(
      failedStatus(
        "remove",
        "Imbue Studio didn't respond. Try again in a moment.",
      ),
    );
  });

  it("does not let a readback that raced a removal bring the row back", async () => {
    const writes: Deferred[] = [];
    const { model } = makeSharePanel((url, init) => {
      if (init?.method === "PUT") {
        const write = deferred();
        writes.push(write);
        return write.promise;
      }
      return okResult(
        sharingResponse({
          grants: grantsDocument({ emails: ["friend@example.com"] }),
        }),
      );
    });
    await model.load();

    model.addGrant(WHOLE, "email_domain", "example.org");
    await settle();
    model.removeGrant(WHOLE, model.grantsFor(WHOLE)[1].key);

    // The in-flight write was built before the removal, so its readback still
    // carries the removed address.
    writes[0].resolve(
      okResult(
        sharingResponse({
          grants: grantsDocument({
            emails: ["friend@example.com"],
            email_domains: ["example.org"],
          }),
        }),
      ),
    );
    await settle();
    expect(grantValues(model)).toEqual(["example.org"]);

    writes[1].resolve(
      okResult(
        sharingResponse({
          grants: grantsDocument({ email_domains: ["example.org"] }),
        }),
      ),
    );
    await settle();
    expect(grantValues(model)).toEqual(["example.org"]);
  });
});

describe("SharePanelModel row order", () => {
  it("puts domain grants first and sorts each group by name, across a readback", async () => {
    const { model } = makeSharePanel((url, init) => {
      if (init?.method === "PUT")
        return okResult(
          sharingResponse({
            grants: grantsDocument({
              emails: ["first@example.com", "second@example.com"],
              email_domains: ["example.org", "example.com"],
            }),
          }),
        );
      return okResult(
        sharingResponse({
          grants: grantsDocument({
            emails: ["first@example.com"],
            email_domains: ["example.org"],
          }),
        }),
      );
    });
    await model.load();
    expect(grantValues(model)).toEqual(["example.org", "first@example.com"]);

    model.addGrant(WHOLE, "email", "second@example.com");
    model.addGrant(WHOLE, "email_domain", "example.com");
    expect(grantValues(model)).toEqual([
      "example.com",
      "example.org",
      "first@example.com",
      "second@example.com",
    ]);

    await settle();

    expect(grantValues(model)).toEqual([
      "example.com",
      "example.org",
      "first@example.com",
      "second@example.com",
    ]);
  });

  it("sorts the rows a readback introduces in among the ones already there", async () => {
    const { model } = makeSharePanel((url, init) => {
      if (init?.method === "PUT")
        return okResult(
          sharingResponse({
            grants: grantsDocument({
              emails: ["mine@example.com", "theirs@example.com"],
              email_domains: ["example.org", "elsewhere.example"],
            }),
          }),
        );
      return okResult(
        sharingResponse({
          grants: grantsDocument({
            emails: ["mine@example.com"],
            email_domains: ["example.org"],
          }),
        }),
      );
    });
    await model.load();

    model.addGrant(WHOLE, "email", "later@example.com");
    await settle();

    expect(grantValues(model)).toEqual([
      "elsewhere.example",
      "example.org",
      "later@example.com",
      "mine@example.com",
      "theirs@example.com",
    ]);
  });
});

describe("SharePanelModel document building", () => {
  it("keeps the scopes of services the panel does not know about", async () => {
    const { model, requests } = makeSharePanel((url, init) => {
      if (init?.method === "PUT") return okResult(sharingResponse());
      return okResult(
        sharingResponse({
          grants: grantsDocument(
            {},
            { unregistered: grantList({ emails: ["other@example.com"] }) },
          ),
        }),
      );
    });
    await model.load();

    model.addGrant(WHOLE, "email", "friend@example.com");
    await settle();

    const document = writtenDocument(grantsWrites(requests)[0]);
    expect(document.services["unregistered"].emails).toEqual([
      "other@example.com",
    ]);
  });

  it("grants on a system app as on any other app", async () => {
    const { model, requests } = makeSharePanel(
      (url, init) => {
        if (init?.method === "PUT") return okResult(sharingResponse());
        return okResult(
          sharingResponse({
            grants: grantsDocument(
              {},
              { chat: grantList({ emails: ["first@example.com"] }) },
            ),
          }),
        );
      },
      { systemServices: ["chat"] },
    );
    await model.load();

    expect(model.grantCount("chat")).toBe(1);
    model.addGrant("chat", "email", "second@example.com");
    await settle();

    const document = writtenDocument(grantsWrites(requests)[0]);
    expect(document.services["chat"].emails).toEqual([
      "first@example.com",
      "second@example.com",
    ]);
  });
});

describe("SharePanelModel target selection", () => {
  it("counts grants per target and falls back to the whole workspace for an unknown one", async () => {
    const { model } = makeSharePanel(() =>
      okResult(
        sharingResponse({
          grants: grantsDocument(
            { emails: ["friend@example.com"], email_domains: ["example.org"] },
            { web: grantList({ emails: ["dev@example.com"] }) },
          ),
        }),
      ),
    );
    await model.load();

    expect(model.grantCount(WHOLE)).toBe(2);
    expect(model.grantCount("web")).toBe(1);
    expect(model.inheritedGrants().map((grant) => grant.key)).toEqual([
      "email_domain:example.org",
      "email:friend@example.com",
    ]);

    model.selectTarget("web");
    expect(model.currentTarget).toBe("web");
    model.selectTarget("nonesuch");
    expect(model.currentTarget).toBe(WHOLE);
  });

  it("offers a link only for a target whose label the backend knows", async () => {
    const { model } = makeSharePanel(() => okResult(sharingResponse()));
    await model.load();

    expect(model.hasLink(WHOLE)).toBe(true);
    expect(model.targetUrl(WHOLE)).toBe("https://shell-r4nd.m.relay.example/");
    expect(model.hasLink("docs")).toBe(false);
    expect(model.targetUrl("docs")).toBeNull();
  });
});

/** What the desktop keeps of a workspace's share link, answered the way its
 * route answers: `answer` takes the panel's requests to it and leaves every
 * other request to the test. */
function keptLinkRoute(kept: unknown = null): {
  readonly kept: () => unknown;
  readonly writes: unknown[];
  answer: (url: string, init?: RequestInit) => FetchResult | null;
} {
  let current = kept;
  const writes: unknown[] = [];
  return {
    kept: () => current,
    writes,
    answer: (url, init) => {
      if (!url.endsWith(SAVED_SHARE_LINK_SUFFIX)) return null;
      if (init?.method === "PUT") {
        current = (JSON.parse(init.body as string) as { link: unknown }).link;
        writes.push(current);
      }
      return okResult({ link: current });
    },
  };
}

/** A panel whose kept link `route` answers, and whose every other request
 * `otherwise` answers. */
function panelOverKeptLink(
  route: ReturnType<typeof keptLinkRoute>,
  otherwise: Responder,
  { isLocalReadServed = false }: { isLocalReadServed?: boolean } = {},
): SharePanelModel {
  return makeSharePanel(
    (url, init) => route.answer(url, init) ?? otherwise(url, init),
    {},
    { isLocalReadServed, isSavedLinkServed: true },
  ).model;
}

describe("SharePanelModel's kept link", () => {
  const KEPT_LINK = {
    url: "https://m.relay.example/",
    service_labels: { web: "web-r4nd", system_interface: "shell-r4nd" },
  };

  it("draws the link an earlier run confirmed while a later run's first read is out, then keeps the one that read says", async () => {
    const route = keptLinkRoute();
    const earlier = panelOverKeptLink(route, () => okResult(sharingResponse()));
    await earlier.load();
    await settle();
    earlier.dispose();
    expect(route.kept()).toEqual(KEPT_LINK);

    // A later run: nothing in memory (each panel brings a query client of its own), and its read held open.
    const read = deferred();
    const model = panelOverKeptLink(route, () => read.promise);
    const loading = model.load();
    await settle();

    expect(model.isPublicationKnown).toBe(false);
    expect(model.isStatusReadInFlight).toBe(true);
    expect(model.targetUrl(WHOLE)).toBeNull();
    expect(model.savedTargetUrl(WHOLE)).toBe("https://shell-r4nd.m.relay.example/");
    expect(model.savedTargetUrl("web")).toBe("https://web-r4nd.m.relay.example/");
    expect(model.savedTargetUrl("docs")).toBeNull();

    read.resolve(okResult(sharingResponse({ url: "https://moved.relay.example/" })));
    await loading;
    await settle();

    expect(model.isStatusReadInFlight).toBe(false);
    expect(model.savedTargetUrl(WHOLE)).toBeNull();
    expect(model.targetUrl(WHOLE)).toBe("https://shell-r4nd.moved.relay.example/");
    expect(route.kept()).toEqual({ ...KEPT_LINK, url: "https://moved.relay.example/" });
  });

  it("forgets the kept link once a read Imbue Cloud answered says sharing is off, and writes nothing for a link it already keeps", async () => {
    const route = keptLinkRoute(KEPT_LINK);
    const confirming = panelOverKeptLink(route, () => okResult(sharingResponse()));
    await confirming.load();
    await settle();
    confirming.dispose();
    expect(route.writes).toEqual([]);

    const read = deferred();
    const model = panelOverKeptLink(route, () => read.promise);
    const loading = model.load();
    read.resolve(okResult(sharingResponse({ enabled: false, url: null })));
    await loading;
    await settle();

    expect(model.savedTargetUrl(WHOLE)).toBeNull();
    expect(route.kept()).toBeNull();
    expect(route.writes).toEqual([null]);
  });

  it("forgets the kept link for a share that is off even when the kept copy could not be read", async () => {
    const route = keptLinkRoute(KEPT_LINK);
    const { model } = makeSharePanel(
      (url, init) =>
        url.endsWith(SAVED_SHARE_LINK_SUFFIX) && init?.method !== "PUT"
          ? { ok: false, status: 500, body: null }
          : (route.answer(url, init) ??
            okResult(sharingResponse({ enabled: false, url: null }))),
      {},
      { isSavedLinkServed: true },
    );
    await model.load();
    await settle();

    expect(route.kept()).toBeNull();
    expect(route.writes).toEqual([null]);
  });

  it("draws no kept copy that answers after Imbue Cloud has said, even while a later read is out", async () => {
    const keptRead = deferred();
    let statusRead: Responder = () =>
      okResult(sharingResponse({ enabled: false, url: null }));
    const { model } = makeSharePanel(
      (url, init) => {
        if (!url.endsWith(SAVED_SHARE_LINK_SUFFIX)) return statusRead(url, init);
        return init?.method === "PUT"
          ? okResult({ link: null })
          : keptRead.promise;
      },
      {},
      { isSavedLinkServed: true },
    );
    await model.load();
    statusRead = () =>
      okResult(sharingResponse({ publication_unknown_reason: "UNREADABLE" }));
    await model.load();
    statusRead = () => new Promise<FetchResult>(() => undefined);
    void model.load();
    keptRead.resolve(okResult({ link: KEPT_LINK }));
    await settle();

    expect(model.isCheckingPublication).toBe(true);
    expect(model.savedTargetUrl(WHOLE)).toBeNull();
  });

  it("leaves the kept link alone for a read only the workspace answered, and draws none once the workspace says it holds no share", async () => {
    const route = keptLinkRoute(KEPT_LINK);
    const model = panelOverKeptLink(
      route,
      (url) =>
        url.endsWith(SHARING_LOCAL_READ_SUFFIX)
          ? okResult(sharingResponse({ enabled: false, url: null, is_connector_pending: true }))
          : new Promise<FetchResult>(() => undefined),
      { isLocalReadServed: true },
    );
    void model.load();
    await settle();

    expect(model.isCheckingPublication).toBe(true);
    expect(model.savedTargetUrl(WHOLE)).toBeNull();
    expect(route.writes).toEqual([]);
  });

  it("draws a label only the kept copy has under the address the workspace says the share has moved to", async () => {
    const route = keptLinkRoute({
      ...KEPT_LINK,
      service_labels: { ...KEPT_LINK.service_labels, docs: "docs-r4nd" },
    });
    const model = panelOverKeptLink(
      route,
      (url) =>
        url.endsWith(SHARING_LOCAL_READ_SUFFIX)
          ? okResult(
              sharingResponse({
                url: "https://moved.relay.example/",
                is_connector_pending: true,
              }),
            )
          : new Promise<FetchResult>(() => undefined),
      { isLocalReadServed: true },
    );
    void model.load();
    await settle();

    expect(model.isCheckingPublication).toBe(true);
    expect(model.isAwaitingLabel("docs")).toBe(true);
    expect(model.savedTargetUrl("docs")).toBe(
      "https://docs-r4nd.moved.relay.example/",
    );
  });
});

describe("SharePanelModel publication state", () => {
  it("does not claim the switch is off before the status read answers", async () => {
    const read = deferred();
    const { model } = makeSharePanel(() => read.promise);

    const loading = model.load();

    expect(model.isPublicationKnown).toBe(false);
    expect(model.isCheckingPublication).toBe(true);

    read.resolve(okResult(sharingResponse()));
    await loading;

    expect(model.isPublicationKnown).toBe(true);
    expect(model.isCheckingPublication).toBe(false);
    expect(model.isPublished).toBe(true);
  });

  it("leaves the switch undrawn, not off, when the first read fails", async () => {
    const { model } = makeSharePanel(() => ({
      ok: false,
      status: 502,
      body: { error: "relay down" },
    }));

    await model.load();

    expect(model.isPublicationKnown).toBe(false);
    expect(model.isCheckingPublication).toBe(false);
    expect(model.loadStatus).toBe("load_failed");
  });

  it("draws what an earlier panel read at once, and reads again behind it", async () => {
    const queryClient = createAppQueryClient();
    const earlier = makeSharePanel(
      () =>
        okResult(
          sharingResponse({
            grants: grantsDocument({ emails: ["friend@example.com"] }),
          }),
        ),
      { queryClient },
    );
    await earlier.model.load();
    earlier.model.dispose();
    const read = deferred();
    const { model, requests } = makeSharePanel(() => read.promise, {
      queryClient,
    });

    const loading = model.load();

    expect(model.isPublicationKnown).toBe(true);
    expect(model.isPublished).toBe(true);
    expect(model.isLive).toBe(true);
    expect(model.isRevalidating).toBe(true);
    expect(model.loadStatus).toBe("ready");
    expect(grantValues(model)).toEqual(["friend@example.com"]);

    read.resolve(okResult(sharingResponse({ enabled: false, url: null })));
    await loading;

    const statusReads = requests.filter(
      (request) =>
        !request.url.endsWith("/invitation-outcomes") &&
        !request.url.endsWith("/readiness"),
    );
    expect(statusReads).toHaveLength(1);
    expect(model.isRevalidating).toBe(false);
    expect(model.isPublished).toBe(false);
    expect(grantValues(model)).toEqual([]);
  });

  it("cancels the read behind a cached switch when it is thrown, so a stale answer cannot move it back", async () => {
    const queryClient = createAppQueryClient();
    const earlier = makeSharePanel(
      () => okResult(sharingResponse({ enabled: false, url: null })),
      { queryClient },
    );
    await earlier.model.load();
    earlier.model.dispose();
    const read = deferred();
    const { model } = makeSharePanel(
      (url, init) =>
        init?.method === "PUT" ? okResult(sharingResponse()) : read.promise,
      { queryClient },
    );
    const loading = model.load();
    expect(model.isPublished).toBe(false);
    expect(model.isRevalidating).toBe(true);

    await model.publish();

    expect(model.isPublished).toBe(true);
    expect(model.isRevalidating).toBe(false);

    read.resolve(okResult(sharingResponse({ enabled: false, url: null })));
    await loading;

    expect(model.isPublished).toBe(true);
    expect(model.machineUrl).toBe("https://m.relay.example/");
    expect(model.loadStatus).toBe("ready");
  });

  it("starts a later panel from the publication the switch reached", async () => {
    const queryClient = createAppQueryClient();
    const earlier = makeSharePanel(
      (url, init) =>
        okResult(
          init?.method === "PUT"
            ? sharingResponse()
            : sharingResponse({ enabled: false, url: null }),
        ),
      { queryClient },
    );
    await earlier.model.load();
    await earlier.model.publish();
    earlier.model.dispose();
    const { model } = makeSharePanel(() => new Promise(() => undefined), {
      queryClient,
    });

    void model.load();

    expect(model.isPublished).toBe(true);
    expect(model.machineUrl).toBe("https://m.relay.example/");
  });

  it("shows a toggle an earlier panel left in flight, and takes its answer", async () => {
    const queryClient = createAppQueryClient();
    const write = deferred();
    const earlier = makeSharePanel(
      (url, init) =>
        init?.method === "PUT"
          ? write.promise
          : okResult(sharingResponse({ enabled: false, url: null })),
      { queryClient },
    );
    await earlier.model.load();
    const publishing = earlier.model.publish();
    earlier.model.dispose();
    const { model } = makeSharePanel(() => new Promise(() => undefined), {
      queryClient,
    });
    void model.load();

    expect(model.isPublished).toBe(true);
    expect(model.publishWrite).toEqual({ state: "publishing" });
    expect(model.isLive).toBe(false);

    write.resolve(okResult(sharingResponse()));
    await publishing;

    expect(model.isPublished).toBe(true);
    expect(model.publishWrite).toEqual({ state: "idle" });
    expect(model.machineUrl).toBe("https://m.relay.example/");
    expect(model.isAwaitingLink).toBe(true);
  });
});

describe("SharePanelModel publishing", () => {
  it("flips the switch before the publish write resolves", async () => {
    const write = deferred();
    const { model } = makeSharePanel((url, init) => {
      if (init?.method === "PUT") return write.promise;
      return okResult(sharingResponse({ enabled: false, url: null }));
    });
    await model.load();
    expect(model.canAdd).toBe(false);

    const publishing = model.publish();

    expect(model.isPublished).toBe(true);
    expect(model.publishWrite).toEqual({ state: "publishing" });
    expect(model.canAdd).toBe(true);

    write.resolve(okResult(sharingResponse()));
    await publishing;

    expect(model.publishWrite).toEqual({ state: "idle" });
    expect(model.machineUrl).toBe("https://m.relay.example/");
  });

  it("flips the switch back and keeps the reason when the publish fails", async () => {
    const { model } = makeSharePanel((url, init) => {
      if (init?.method === "PUT")
        return {
          ok: false,
          status: 502,
          body: { error: "the connector refused the share" },
        };
      return okResult(sharingResponse({ enabled: false, url: null }));
    });
    await model.load();

    await model.publish();

    expect(model.isPublished).toBe(false);
    const write = model.publishWrite;
    expect(write.state === "failed" ? write.failure.error : null).toEqual({
      message:
        "Couldn't turn sharing on. Try again. If this persists, report a bug.",
      details: expect.stringContaining("the connector refused the share"),
    });
  });

  it("says how full the plan is and points at the shared-workspaces page when the share quota is full", async () => {
    const { model } = makeSharePanel((url, init) => {
      if (init?.method === "PUT")
        return {
          ok: false,
          status: 403,
          body: {
            error: "Could not publish this workspace: Shared workspace limit reached (3 of 3).",
            reason: "SHARE_LIMIT_REACHED",
            code: "quota_exceeded",
            shared_workspaces_path: "/workspaces/shared",
            limit: 3,
            current: 3,
          },
        };
      return okResult(sharingResponse({ enabled: false, url: null }));
    });
    await model.load();

    await model.publish();

    const write = model.publishWrite;
    const failure = write.state === "failed" ? write.failure : null;
    expect(failure?.error).toEqual({
      message:
        "Your plan allows 3 shared workspaces and 3 are shared already. *Turn sharing off for one of them, then try again.*",
      details: expect.stringContaining("Shared workspace limit reached (3 of 3)"),
    });
    expect(failure?.remedies).toEqual(["review_shared_workspaces"]);
    expect(failure?.remedyPath).toBe("/workspaces/shared");
    expect(failure?.isBugReportOffered).toBe(false);
  });

  it("gives a guest its own sentence and no shared-workspaces page", async () => {
    const { model } = makeSharePanel((url, init) => {
      if (init?.method === "PUT")
        return {
          ok: false,
          status: 502,
          body: { error: "Could not publish this workspace: waitlisted", reason: "WAITLISTED" },
        };
      return okResult(sharingResponse({ enabled: false, url: null }));
    });
    await model.load();

    await model.publish();

    const write = model.publishWrite;
    const failure = write.state === "failed" ? write.failure : null;
    expect(failure?.error.message).toContain("Your account is still on the waitlist");
    expect(failure?.remedies).toEqual([]);
  });

  it("keeps every grant when publishing is turned off", async () => {
    const { model } = makeSharePanel((url, init) => {
      const grants = grantsDocument({
        emails: ["friend@example.com"],
        email_domains: ["example.org"],
      });
      if (init?.method === "DELETE")
        return okResult(sharingResponse({ enabled: false, url: null, grants }));
      return okResult(sharingResponse({ grants }));
    });
    await model.load();

    await model.unpublish();

    expect(model.isPublished).toBe(false);
    expect(model.publishWrite).toEqual({ state: "idle" });
    expect(model.canAdd).toBe(false);
    expect(grantValues(model)).toEqual(["example.org", "friend@example.com"]);
  });

  it("flips the switch back on when the unpublish fails", async () => {
    const { model } = makeSharePanel((url, init) => {
      if (init?.method === "DELETE")
        return { ok: false, status: 502, body: { error: "relay unreachable" } };
      return okResult(sharingResponse());
    });
    await model.load();

    await model.unpublish();

    expect(model.isPublished).toBe(true);
    const write = model.publishWrite;
    expect(write.state === "failed" ? write.failure.error : null).toEqual({
      message:
        "Couldn't turn sharing off. Try again. If this persists, report a bug.",
      details: expect.stringContaining("relay unreachable"),
    });
  });

  it("throws the switch only once a save already on its way has answered", async () => {
    const grantsWrite = deferred();
    const { model, requests } = makeSharePanel((url, init) => {
      if (init?.method === "PUT" && url.endsWith("/grants"))
        return grantsWrite.promise;
      if (init?.method === "PUT") return okResult(sharingResponse());
      return okResult(
        sharingResponse({
          enabled: false,
          url: null,
          grants: grantsDocument({ emails: ["friend@example.com"] }),
        }),
      );
    });
    const switchWrites = (): RecordedRequest[] =>
      requests.filter(
        (request) => request.method === "PUT" && !request.url.endsWith("/grants"),
      );
    await model.load();

    model.removeGrant(WHOLE, model.grantsFor(WHOLE)[0].key);
    await settle();
    const publishing = model.publish();
    await settle();
    // The backend gives the workspace its address from the grants it reads
    // then, which a save still on its way has not reached.
    expect(switchWrites()).toEqual([]);
    expect(model.isPublished).toBe(true);
    expect(model.publishWrite).toEqual({ state: "publishing" });

    grantsWrite.resolve(
      okResult(sharingResponse({ enabled: false, url: null })),
    );
    await publishing;

    expect(switchWrites()).toHaveLength(1);
    expect(requests.indexOf(switchWrites()[0])).toBeGreaterThan(
      requests.indexOf(grantsWrites(requests)[0]),
    );
    expect(model.isPublished).toBe(true);
    expect(model.publishWrite).toEqual({ state: "idle" });
  });

  it("does not let the readback of a save sent before the switch was thrown move the switch back", async () => {
    const grantsWrite = deferred();
    const unpublishWrite = deferred();
    const { model } = makeSharePanel((url, init) => {
      if (init?.method === "PUT" && url.endsWith("/grants"))
        return grantsWrite.promise;
      if (init?.method === "DELETE") return unpublishWrite.promise;
      return okResult(sharingResponse());
    });
    await model.load();

    model.addGrant(WHOLE, "email", "friend@example.com");
    await settle();
    const unpublishing = model.unpublish();
    await settle();
    expect(model.isPublished).toBe(false);

    // The save was sent while the workspace still had its address, and says so.
    grantsWrite.resolve(okResult(sharingResponse()));
    await settle();
    expect(model.isPublished).toBe(false);

    unpublishWrite.resolve(
      okResult(sharingResponse({ enabled: false, url: null })),
    );
    await unpublishing;
    expect(model.isPublished).toBe(false);
  });
});

describe("SharePanelModel link published before this session", () => {
  /** A model loading an already-published workspace whose readiness check
   * answers `readiness`. */
  async function loadedPublishedPanel(
    readiness: unknown,
  ): Promise<SharePanelModel> {
    const { model } = makeSharePanel((url) =>
      url.endsWith("/readiness")
        ? okResult(readiness)
        : okResult(sharingResponse()),
    );
    await model.load();
    await settle();
    return model;
  }

  it("names a link that is down for a reason the workspace's gateway gave, keeping the link shown", async () => {
    const model = await loadedPublishedPanel({
      ready: false,
      gateway_state: "up",
      gateway_error:
        "relay relay-1 presented a certificate other than the one pinned for it, so its tunnel stays down",
      gateway_is_support_needed: true,
    });

    expect(model.isLive).toBe(true);
    expect(model.isPublishedLinkFailing).toBe(true);
    expect(model.isGatewaySupportNeeded).toBe(true);
  });

  it("says nothing when the link only failed to answer, which can be a blip", async () => {
    const model = await loadedPublishedPanel({
      ready: false,
      gateway_state: "up",
    });

    expect(model.isLive).toBe(true);
    expect(model.isPublishedLinkFailing).toBe(false);
  });

  it("says nothing about a link that answers", async () => {
    const model = await loadedPublishedPanel({ ready: true });

    expect(model.isPublishedLinkFailing).toBe(false);
  });

  it("checks a link published again elsewhere afresh, dropping the old link's failure", async () => {
    let isPublished = true;
    let readiness: unknown = {
      ready: false,
      gateway_state: "up",
      gateway_is_support_needed: true,
    };
    const { model, requests } = makeSharePanel((url) => {
      if (url.endsWith("/readiness")) return okResult(readiness);
      return okResult(
        isPublished
          ? sharingResponse()
          : sharingResponse({ enabled: false, url: null }),
      );
    });
    await model.load();
    await settle();
    expect(model.isPublishedLinkFailing).toBe(true);

    isPublished = false;
    await model.load();
    await settle();
    isPublished = true;
    readiness = { ready: true };
    await model.load();
    await settle();

    expect(model.isLive).toBe(true);
    expect(model.isPublishedLinkFailing).toBe(false);
    expect(
      requests.filter((request) => request.url.endsWith("/readiness")),
    ).toHaveLength(2);
  });

  it("does not check again a link it watched go live", async () => {
    let isPublished = false;
    const scheduled: (() => void)[] = [];
    const { model, requests } = makeSharePanel(
      (url, init) => {
        if (url.endsWith("/readiness")) return okResult({ ready: true });
        if (init?.method === "PUT") isPublished = true;
        return okResult(
          isPublished
            ? sharingResponse()
            : sharingResponse({ enabled: false, url: null }),
        );
      },
      {
        setTimer: (callback: () => void) => {
          scheduled.push(callback);
          return scheduled.length;
        },
        clearTimer: () => undefined,
      },
    );
    await model.load();
    await model.publish();
    scheduled.shift()?.();
    await settle();
    expect(model.isLive).toBe(true);

    await model.load();
    await settle();

    expect(model.isLive).toBe(true);
    expect(
      requests.filter((request) => request.url.endsWith("/readiness")),
    ).toHaveLength(1);
  });
});

describe("SharePanelModel provisioning", () => {
  /** A model that answers the readiness poll from `readinessBodies` in turn,
   * with the scheduled probes for the test to run and the timers it cleared. */
  function makeProvisioningPanel(readinessBodies: unknown[]): {
    model: SharePanelModel;
    scheduled: (() => void)[];
    cleared: number[];
    probeCount: () => number;
  } {
    const scheduled: (() => void)[] = [];
    const cleared: number[] = [];
    let probes = 0;
    const { model } = makeSharePanel(
      (url, init) => {
        if (url.endsWith("/readiness")) {
          const body =
            readinessBodies[Math.min(probes, readinessBodies.length - 1)];
          probes += 1;
          return okResult(body);
        }
        // The load and the unpublish answer unpublished; only the publish
        // hands back a link.
        if (init?.method === "PUT") return okResult(sharingResponse());
        return okResult(sharingResponse({ enabled: false, url: null }));
      },
      {
        setTimer: (callback: () => void) => {
          scheduled.push(callback);
          return scheduled.length;
        },
        clearTimer: (timerId: number) => {
          cleared.push(timerId);
        },
      },
    );
    return { model, scheduled, cleared, probeCount: () => probes };
  }

  it("advances the checklist from the readiness poll", async () => {
    // The previous share's stamp is only a baseline: the relay step is done
    // when it CHANGES, not when one merely exists.
    const { model, scheduled } = makeProvisioningPanel([
      {
        ready: false,
        cert_not_after: null,
        last_tunnel_login_at: "2026-01-01 00:00:00",
      },
      {
        ready: false,
        cert_not_after: "2027-01-01",
        last_tunnel_login_at: "2026-01-01 00:00:00",
      },
      {
        ready: false,
        cert_not_after: "2027-01-01",
        last_tunnel_login_at: "2026-08-13 12:00:00",
      },
      {
        ready: true,
        cert_not_after: "2027-01-01",
        last_tunnel_login_at: "2026-08-13 12:00:00",
      },
    ]);
    await model.load();
    expect(stepsDone(model)).toEqual([]);
    expect(model.activeProvisioningStep.label).toBe("Creating link");

    await model.publish();

    expect(stepsDone(model)).toEqual(["Creating link"]);
    expect(model.activeProvisioningStep.label).toBe("Setting up encryption");
    expect(model.isAwaitingLink).toBe(true);

    scheduled.shift()?.();
    await settle();
    expect(stepsDone(model)).toEqual(["Creating link"]);

    scheduled.shift()?.();
    await settle();
    expect(stepsDone(model)).toEqual([
      "Creating link",
      "Setting up encryption",
    ]);
    expect(model.activeProvisioningStep.label).toBe(
      "Connecting this workspace",
    );

    scheduled.shift()?.();
    await settle();
    expect(stepsDone(model)).toEqual([
      "Creating link",
      "Setting up encryption",
      "Connecting this workspace",
    ]);
    expect(model.activeProvisioningStep.label).toBe("Checking the link works");

    scheduled.shift()?.();
    await settle();
    expect(stepsDone(model)).toEqual([
      "Creating link",
      "Setting up encryption",
      "Connecting this workspace",
      "Checking the link works",
    ]);
    expect(model.activeProvisioningStep.label).toBe("Checking the link works");
    expect(model.isAwaitingLink).toBe(false);
  });

  it("surfaces a retrying gateway and keeps polling, then stops once it halts", async () => {
    const { model, scheduled } = makeProvisioningPanel([
      {
        ready: false,
        gateway_state: "retrying",
        gateway_error:
          "certificate provisioning failed: connector refused the CSR (503)",
        gateway_failed_attempt_count: 2,
        gateway_next_retry_at: "2026-09-13T12:01:00+00:00",
      },
      {
        ready: false,
        gateway_state: "halted",
        gateway_error:
          "certificate provisioning failed: connector refused the CSR (409)",
        gateway_is_support_needed: true,
        gateway_failed_attempt_count: 3,
        gateway_next_retry_at: null,
      },
    ]);
    await model.load();
    await model.publish();

    scheduled.shift()?.();
    await settle();
    expect(model.gatewayState).toBe("retrying");
    expect(model.gatewayError).toContain("refused the CSR (503)");
    expect(model.gatewayFailedAttemptCount).toBe(2);
    expect(model.gatewayNextRetryAt).toBe("2026-09-13T12:01:00+00:00");
    expect(model.isGatewaySupportNeeded).toBe(false);
    expect(model.isProvisioningHalted).toBe(false);
    expect(scheduled).toHaveLength(1);

    // Halted: only publishing again would try, so the poll stops and the link
    // stays not-live with the reason beside it.
    scheduled.shift()?.();
    await settle();
    expect(model.isProvisioningHalted).toBe(true);
    expect(model.gatewayError).toContain("refused the CSR (409)");
    expect(model.isGatewaySupportNeeded).toBe(true);
    expect(model.isLive).toBe(false);
    expect(model.isAwaitingLink).toBe(true);
    expect(scheduled).toHaveLength(0);
  });

  it("forgets a gateway state the poll no longer reports", async () => {
    const { model, scheduled } = makeProvisioningPanel([
      {
        ready: false,
        gateway_state: "retrying",
        gateway_error: "still trying",
      },
      { ready: false },
    ]);
    await model.load();
    await model.publish();

    scheduled.shift()?.();
    await settle();
    expect(model.gatewayState).toBe("retrying");

    scheduled.shift()?.();
    await settle();

    expect(model.gatewayState).toBeNull();
    expect(model.gatewayError).toBeNull();
    expect(model.gatewayFailedAttemptCount).toBe(0);
    expect(model.gatewayNextRetryAt).toBeNull();
  });

  it("stops the provisioning poll when publishing is turned off", async () => {
    const { model, scheduled, cleared, probeCount } = makeProvisioningPanel([
      { ready: false },
    ]);
    await model.load();
    await model.publish();
    expect(scheduled).toHaveLength(1);

    await model.unpublish();

    expect(cleared).not.toHaveLength(0);
    const probesBeforeStop = probeCount();
    scheduled.shift()?.();
    await settle();
    expect(probeCount()).toBe(probesBeforeStop);
    expect(scheduled).toHaveLength(0);
  });

  it("keeps polling while an app's link has no label yet", async () => {
    const { model, scheduled } = makeProvisioningPanel([
      { ready: true, service_labels: { docs: "docs-r4nd" } },
    ]);
    await model.load();
    await model.publish();
    model.selectTarget("docs");
    expect(model.isAwaitingLabel("docs")).toBe(true);
    expect(model.hasLink("docs")).toBe(false);

    // Selecting a target restarts the poll, so the timer the previous target
    // left behind answers nothing; drain until the label lands.
    while (scheduled.length > 0 && !model.hasLink("docs")) {
      scheduled.shift()?.();
      await settle();
    }

    expect(model.isAwaitingLabel("docs")).toBe(false);
    expect(model.hasLink("docs")).toBe(true);
  });
});

describe("SharePanelModel injected clock and timers", () => {
  it("reports the clock and runs timers through the hooks it was given", async () => {
    const delays: number[] = [];
    const cancelled: number[] = [];
    let ranCount = 0;
    const { model } = makeSharePanel(() => okResult(sharingResponse()), {
      monotonicNowMs: () => 1234,
      setTimer: (callback: () => void, delayMs: number) => {
        delays.push(delayMs);
        callback();
        return delays.length;
      },
      clearTimer: (handle: number) => {
        cancelled.push(handle);
      },
    });

    expect(model.nowMs()).toBe(1234);
    const handle = model.schedule(() => {
      ranCount += 1;
    }, 50);
    model.cancel(handle);

    expect(delays).toEqual([50]);
    expect(ranCount).toBe(1);
    expect(cancelled).toEqual([handle]);
  });
});

describe("SharePanelModel validation before the row", () => {
  /** A panel whose workspace already grants friend@example.com. */
  async function loadedPanel(): Promise<SharePanelModel> {
    const { model } = makeSharePanel(() =>
      okResult(
        sharingResponse({
          grants: grantsDocument({ emails: ["friend@example.com"] }),
        }),
      ),
    );
    await model.load();
    return model;
  }

  it("refuses a public mail provider as a domain grant", async () => {
    const model = await loadedPanel();

    model.addGrant(WHOLE, "email_domain", "gmail.com");

    expect(model.addRow(WHOLE).refusalMessage).toBe(
      "gmail.com cannot be granted permissions because it is a public email provider.",
    );
    expect(grantValues(model)).toEqual(["friend@example.com"]);
  });

  it("refuses text that is not an email address", async () => {
    const model = await loadedPanel();

    model.addGrant(WHOLE, "email", "example.com");

    expect(model.addRow(WHOLE).refusalMessage).toBe(
      "example.com is not an email address.",
    );
    expect(grantValues(model)).toEqual(["friend@example.com"]);
  });

  it("refuses text that is not a domain", async () => {
    const model = await loadedPanel();

    model.addGrant(WHOLE, "email_domain", "someone@example.com");

    expect(model.addRow(WHOLE).refusalMessage).toBe(
      "someone@example.com is not a domain.",
    );
  });

  it("refuses an address the target already grants, whatever its case", async () => {
    const model = await loadedPanel();

    model.addGrant(WHOLE, "email", "Friend@Example.com");

    expect(model.addRow(WHOLE).refusalMessage).toBe(
      "friend@example.com is already granted here.",
    );
    expect(grantValues(model)).toEqual(["friend@example.com"]);
  });

  it("refuses the granter's own address", async () => {
    const model = await loadedPanel();

    model.addGrant(WHOLE, "email", "owner@example.com");

    expect(model.addRow(WHOLE).refusalMessage).toBe(
      "owner@example.com is your own address.",
    );
    expect(grantValues(model)).toEqual(["friend@example.com"]);
  });

  it("refuses the granter's own address as their own when the stored grants name it and no row shows it", async () => {
    const { model, requests } = makeSharePanel(() =>
      okResult(
        sharingResponse({
          grants: grantsDocument({
            emails: ["owner@example.com", "friend@example.com"],
          }),
        }),
      ),
    );
    await model.load();

    model.addGrant(WHOLE, "email", "Owner@Example.com");
    await settle();

    expect(model.addRow(WHOLE).refusalMessage).toBe(
      "owner@example.com is your own address.",
    );
    expect(grantValues(model)).toEqual(["friend@example.com"]);
    expect(grantsWrites(requests)).toEqual([]);
  });

  it("clears the refusal and the typed text when an entry is accepted", async () => {
    const model = await loadedPanel();
    model.addGrant(WHOLE, "email", "owner@example.com");
    model.addRow(WHOLE).value = "colleague@example.com";

    model.addGrant(WHOLE, "email", "colleague@example.com");

    expect(model.addRow(WHOLE).refusalMessage).toBeNull();
    expect(model.addRow(WHOLE).value).toBe("");
    expect(grantValues(model)).toEqual([
      "colleague@example.com",
      "friend@example.com",
    ]);
  });

  it("takes a domain typed with a leading @ as the domain itself", async () => {
    const model = await loadedPanel();

    model.addGrant(WHOLE, "email_domain", "@acme.com");

    expect(model.addRow(WHOLE).refusalMessage).toBeNull();
    expect(grantValues(model)).toEqual(["acme.com", "friend@example.com"]);
  });

  it("takes a domain whose labels are not ASCII", async () => {
    const model = await loadedPanel();

    model.addGrant(WHOLE, "email_domain", "münchen.de");

    expect(model.addRow(WHOLE).refusalMessage).toBeNull();
    expect(grantValues(model)).toEqual(["münchen.de", "friend@example.com"]);
  });

  it("refuses a domain other than the granter's own when the options name one", async () => {
    const { model } = makeSharePanel(
      () =>
        okResult(
          sharingResponse({
            grants: grantsDocument({ emails: ["friend@example.com"] }),
          }),
        ),
      { grantableEmailDomain: "example.com" },
    );
    await model.load();

    model.addGrant(WHOLE, "email_domain", "partner.org");
    expect(model.addRow(WHOLE).refusalMessage).toBe(
      "partner.org is not your domain; you can only share with everyone at example.com.",
    );
    expect(grantValues(model)).toEqual(["friend@example.com"]);

    model.addGrant(WHOLE, "email_domain", " Example.COM ");
    expect(model.addRow(WHOLE).refusalMessage).toBeNull();
    expect(grantValues(model)).toEqual(["example.com", "friend@example.com"]);
  });

  it("refuses every domain grant for a granter at a public provider, as the save does", async () => {
    const { model } = makeSharePanel(
      () =>
        okResult(
          sharingResponse({
            grants: grantsDocument({ emails: ["friend@example.com"] }),
          }),
        ),
      { grantableEmailDomain: "" },
    );
    await model.load();

    model.addGrant(WHOLE, "email_domain", "partner.org");

    expect(model.addRow(WHOLE).refusalMessage).toBe(
      "partner.org cannot be granted: domain grants need an account at a non-public email domain, and yours is at a public provider.",
    );
    expect(grantValues(model)).toEqual(["friend@example.com"]);
  });

  it("refuses a public provider however it was typed", async () => {
    const model = await loadedPanel();

    model.addGrant(WHOLE, "email_domain", " GMail.com ");

    expect(model.addRow(WHOLE).refusalMessage).toBe(
      "gmail.com cannot be granted permissions because it is a public email provider.",
    );
    expect(grantValues(model)).toEqual(["friend@example.com"]);
  });

  it("stores an address in the form the workspace compares it by", async () => {
    const model = await loadedPanel();

    model.addGrant(WHOLE, "email", "  Colleague@Example.COM ");

    expect(grantValues(model)).toEqual([
      "colleague@example.com",
      "friend@example.com",
    ]);
  });

  it("refuses a duplicate against the app's own list rather than the workspace's", async () => {
    const { model } = makeSharePanel(() =>
      okResult(
        sharingResponse({
          grants: grantsDocument(
            { emails: ["friend@example.com"] },
            { web: grantList({ emails: ["dev@example.com"] }) },
          ),
        }),
      ),
    );
    await model.load();

    model.addGrant("web", "email", "friend@example.com");

    expect(model.addRow("web").refusalMessage).toBeNull();
    expect(grantValues(model, "web")).toEqual([
      "dev@example.com",
      "friend@example.com",
    ]);
  });
});

describe("SharePanelModel identity upgrade", () => {
  it("upgrades a resolved address in place and saves it as an account grant", async () => {
    const { model, requests } = makeSharePanel((url, init) => {
      if (isResolveUserRequest(url))
        return okResult({
          user_id: "user-2",
          email: "friend@example.com",
          display_name: "Friend",
          profile_picture_url: null,
        });
      if (init?.method === "PUT")
        return okResult(
          sharingResponse({
            grants: (
              JSON.parse(init.body as string) as {
                grants: SharingGrantsDocument;
              }
            ).grants,
            identities: {
              "user-2": {
                user_id: "user-2",
                email: "friend@example.com",
                display_name: "Friend",
                profile_picture_url: null,
              },
            },
          }),
        );
      return okResult(
        sharingResponse({
          grants: grantsDocument({ email_domains: ["example.org"] }),
        }),
      );
    });
    await model.load();

    model.addGrant(WHOLE, "email", "friend@example.com");
    const added = model.grantsFor(WHOLE)[1];
    const key = added.key;
    expect(added.grantee.kind).toBe("email");

    await settle();

    const upgraded = model.grantsFor(WHOLE)[1];
    expect(upgraded.key).toBe(key);
    expect(upgraded.grantee).toEqual({
      kind: "user",
      userId: "user-2",
      value: "friend@example.com",
    });
    expect(model.identityFor("user-2")?.display_name).toBe("Friend");
    const lastWrite = grantsWrites(requests).slice(-1)[0];
    expect(writtenDocument(lastWrite).workspace.users).toEqual(["user-2"]);
    expect(writtenDocument(lastWrite).workspace.emails).toEqual([]);
  });

  it("leaves the row an invited address when no account answers", async () => {
    const { model } = makeSharePanel((url, init) => {
      if (isResolveUserRequest(url))
        return { ok: false, status: 404, body: { error: "not found" } };
      if (init?.method === "PUT")
        return okResult(
          sharingResponse({
            grants: grantsDocument({ emails: ["friend@example.com"] }),
          }),
        );
      return okResult(sharingResponse());
    });
    await model.load();

    model.addGrant(WHOLE, "email", "friend@example.com");
    await settle();

    const row = model.grantsFor(WHOLE)[0];
    expect(row.grantee).toEqual({ kind: "email", value: "friend@example.com" });
    expect(row.status.state).toBe("settled");
  });

  it("looks up no account for a domain grant", async () => {
    const { model, requests } = makeSharePanel((url, init) => {
      if (init?.method === "PUT")
        return okResult(
          sharingResponse({
            grants: grantsDocument({ email_domains: ["example.org"] }),
          }),
        );
      return okResult(sharingResponse());
    });
    await model.load();

    model.addGrant(WHOLE, "email_domain", "example.org");
    await settle();

    expect(requests.some((request) => isResolveUserRequest(request.url))).toBe(
      false,
    );
  });
});

describe("SharePanelModel stale answers", () => {
  it("ignores a load answered after a write that already landed", async () => {
    const heldLoads: Deferred[] = [];
    let isFirstLoad = true;
    const { model } = makeSharePanel((url, init) => {
      if (init?.method === "PUT" && url.endsWith("/grants"))
        return okResult(
          sharingResponse({
            grants: grantsDocument({ emails: ["friend@example.com"] }),
          }),
        );
      if (init?.method === "PUT") return okResult(sharingResponse());
      if (url.endsWith("/invitation-outcomes"))
        return okResult({ outcomes: [] });
      if (isResolveUserRequest(url))
        return { ok: false, status: 404, body: null };
      if (url.endsWith("/invitations"))
        return okResult({ outcome: "invited", invited_at: null });
      if (isFirstLoad) {
        isFirstLoad = false;
        return okResult(sharingResponse({ enabled: false, url: null }));
      }
      const held = deferred();
      heldLoads.push(held);
      return held.promise;
    });
    await model.load();
    await model.publish();

    const reload = model.load();
    model.addGrant(WHOLE, "email", "friend@example.com");
    await settle();
    expect(model.grantsFor(WHOLE)[0].status.state).toBe("settled");

    heldLoads[0].resolve(
      okResult(sharingResponse({ grants: grantsDocument() })),
    );
    await reload;

    expect(grantValues(model)).toEqual(["friend@example.com"]);
    expect(model.loadStatus).toBe("ready");
  });

  it("keeps a row added while the publish was still answering", async () => {
    const heldPublishes: Deferred[] = [];
    const { model } = makeSharePanel((url, init) => {
      if (init?.method === "PUT" && url.endsWith("/grants"))
        return okResult(
          sharingResponse({
            grants: grantsDocument({ emails: ["friend@example.com"] }),
          }),
        );
      if (init?.method === "PUT") {
        const held = deferred();
        heldPublishes.push(held);
        return held.promise;
      }
      return okResult(sharingResponse({ enabled: false, url: null }));
    });
    await model.load();

    const publishing = model.publish();
    model.addGrant(WHOLE, "email", "friend@example.com");
    await settle();

    heldPublishes[0].resolve(
      okResult(sharingResponse({ grants: grantsDocument() })),
    );
    await publishing;

    expect(grantValues(model)).toEqual(["friend@example.com"]);
    expect(model.isPublished).toBe(true);
    expect(model.machineUrl).toBe("https://m.relay.example/");
  });

  it("holds a save made while the switch is still answering, and sends it once the switch has", async () => {
    const heldPublishes: Deferred[] = [];
    const { model, requests } = makeSharePanel((url, init) => {
      if (init?.method === "PUT" && url.endsWith("/grants"))
        return okResult(
          sharingResponse({
            grants: grantsDocument({ emails: ["friend@example.com"] }),
          }),
        );
      if (init?.method === "PUT") {
        const held = deferred();
        heldPublishes.push(held);
        return held.promise;
      }
      return okResult(sharingResponse({ enabled: false, url: null }));
    });
    const grantsSaves = (): RecordedRequest[] =>
      requests.filter(
        (request) => request.method === "PUT" && request.url.endsWith("/grants"),
      );
    await model.load();

    const publishing = model.publish();
    model.addGrant(WHOLE, "email", "friend@example.com");
    model.addGrant(WHOLE, "email", "other@example.com");
    await settle();
    // The backend gives the workspace its address from the grants it read
    // first: a save landing in between would be overwritten or never synced.
    expect(grantsSaves()).toEqual([]);

    heldPublishes[0].resolve(
      okResult(sharingResponse({ grants: grantsDocument() })),
    );
    await publishing;
    await settle();

    expect(grantsSaves()).toHaveLength(1);
    expect(grantsSaves()[0].body).toMatchObject({
      grants: {
        workspace: { emails: ["friend@example.com", "other@example.com"] },
      },
    });
    const publishIndex = requests.findIndex(
      (request) => request.method === "PUT" && !request.url.endsWith("/grants"),
    );
    expect(requests.indexOf(grantsSaves()[0])).toBeGreaterThan(publishIndex);
  });

  it("holds an edit made during a save when the switch is thrown before that save answers", async () => {
    const heldSaves: Deferred[] = [];
    const unpublishWrite = deferred();
    const { model, requests } = makeSharePanel((url, init) => {
      if (init?.method === "PUT" && url.endsWith("/grants")) {
        const held = deferred();
        heldSaves.push(held);
        return held.promise;
      }
      if (init?.method === "DELETE") return unpublishWrite.promise;
      return okResult(sharingResponse());
    });
    const stored = grantsDocument({ emails: ["friend@example.com"] });
    await model.load();

    model.addGrant(WHOLE, "email", "friend@example.com");
    await settle();
    // Made while the first save is on its way, so it rides the one after it.
    model.addGrant(WHOLE, "email", "other@example.com");
    void model.unpublish();
    heldSaves[0].resolve(okResult(sharingResponse({ grants: stored })));
    await settle();
    expect(grantsWrites(requests)).toHaveLength(1);

    unpublishWrite.resolve(
      okResult(sharingResponse({ enabled: false, url: null, grants: stored })),
    );
    await settle();

    expect(grantsWrites(requests)).toHaveLength(2);
    expect(writtenDocument(grantsWrites(requests)[1]).workspace.emails).toEqual(
      ["friend@example.com", "other@example.com"],
    );
  });

  it("sends a save that was waiting for the switch once the switch has answered, when the panel is closed first", async () => {
    const publishWrite = deferred();
    const { model, requests } = makeSharePanel((url, init) => {
      if (init?.method === "PUT" && url.endsWith("/grants"))
        return okResult(sharingResponse());
      if (init?.method === "PUT") return publishWrite.promise;
      return okResult(sharingResponse({ enabled: false, url: null }));
    });
    await model.load();

    void model.publish();
    model.addGrant(WHOLE, "email", "friend@example.com");
    await settle();
    model.dispose();
    await settle();
    // Sent now, it could land between the backend's read of the grants and
    // its write of them.
    expect(grantsWrites(requests)).toEqual([]);

    publishWrite.resolve(okResult(sharingResponse()));
    await settle();

    expect(grantsWrites(requests)).toHaveLength(1);
    expect(JSON.stringify(grantsWrites(requests)[0].body)).toContain(
      "friend@example.com",
    );
  });

  it("sends a save that was waiting for the switch once the switch has answered, when the panel is closed during another save", async () => {
    const heldSaves: Deferred[] = [];
    const unpublishWrite = deferred();
    const { model, requests } = makeSharePanel((url, init) => {
      if (init?.method === "PUT" && url.endsWith("/grants")) {
        const held = deferred();
        heldSaves.push(held);
        return held.promise;
      }
      if (init?.method === "DELETE") return unpublishWrite.promise;
      return okResult(sharingResponse());
    });
    await model.load();

    model.addGrant(WHOLE, "email", "friend@example.com");
    await settle();
    void model.unpublish();
    // Taken back while the switch is in the air: the save of it waits.
    model.removeGrant(WHOLE, model.grantsFor(WHOLE)[0].key);
    await settle();
    model.dispose();
    heldSaves[0].resolve(okResult(sharingResponse()));
    await settle();
    expect(grantsWrites(requests)).toHaveLength(1);

    unpublishWrite.resolve(
      okResult(sharingResponse({ enabled: false, url: null })),
    );
    await settle();

    const saves = grantsWrites(requests);
    expect(saves).toHaveLength(2);
    expect(JSON.stringify(saves[0].body)).toContain("friend@example.com");
    expect(JSON.stringify(saves[1].body)).not.toContain("friend@example.com");
  });

  it("leaves the switch off when an unpublish answers before an earlier publish", async () => {
    const heldPublishes: Deferred[] = [];
    const { model } = makeSharePanel((url, init) => {
      if (init?.method === "PUT") {
        const held = deferred();
        heldPublishes.push(held);
        return held.promise;
      }
      if (init?.method === "DELETE")
        return okResult(sharingResponse({ enabled: false, url: null }));
      return okResult(sharingResponse({ enabled: false, url: null }));
    });
    await model.load();

    const publishing = model.publish();
    await model.unpublish();
    expect(model.isPublished).toBe(false);

    heldPublishes[0].resolve(okResult(sharingResponse()));
    await publishing;

    expect(model.isPublished).toBe(false);
    expect(model.publishWrite).toEqual({ state: "idle" });
    expect(model.machineUrl).toBeNull();
  });

  it("does not call the link live when a load answers during a provisioning wait", async () => {
    const scheduled: (() => void)[] = [];
    const { model } = makeSharePanel(
      (url, init) => {
        if (url.endsWith("/readiness")) return okResult({ ready: false });
        if (init?.method === "PUT") return okResult(sharingResponse());
        return okResult(sharingResponse());
      },
      {
        setTimer: (callback: () => void) => {
          scheduled.push(callback);
          return scheduled.length;
        },
      },
    );
    await model.load();
    await model.publish();
    expect(model.isLive).toBe(false);
    const scheduledBeforeLoad = scheduled.length;

    await model.load();

    expect(model.isLive).toBe(false);
    expect(model.isAwaitingLink).toBe(true);
    scheduled[scheduledBeforeLoad - 1]();
    await settle();
    expect(scheduled.length).toBeGreaterThan(scheduledBeforeLoad);
  });

  it("schedules no second probe when the poll restarts during one probe", async () => {
    const scheduled: (() => void)[] = [];
    const heldProbes: Deferred[] = [];
    const { model } = makeSharePanel(
      (url, init) => {
        if (url.endsWith("/readiness")) {
          const held = deferred();
          heldProbes.push(held);
          return held.promise;
        }
        if (init?.method === "PUT") return okResult(sharingResponse());
        return okResult(sharingResponse({ enabled: false, url: null }));
      },
      {
        setTimer: (callback: () => void) => {
          scheduled.push(callback);
          return scheduled.length;
        },
      },
    );
    await model.load();
    await model.publish();

    scheduled[0]();
    await settle();
    expect(heldProbes).toHaveLength(1);

    // Stopped and restarted on the same target while the probe is in flight.
    model.selectTarget("web");
    model.selectTarget(WHOLE);
    const scheduledBeforeAnswer = scheduled.length;

    heldProbes[0].resolve(okResult({ ready: false }));
    await settle();

    expect(scheduled.length).toBe(scheduledBeforeAnswer);
  });
});

describe("SharePanelModel failed operations", () => {
  /** A status document granting Carol as the account she is, plus whatever
   * else `workspace` names. */
  function carolGranted(
    workspace: Partial<SharingGrantList> = {},
  ): MachineSharingResponse {
    return sharingResponse({
      grants: grantsDocument({ users: ["user-2"], ...workspace }),
      identities: {
        "user-2": {
          user_id: "user-2",
          email: "carol@example.net",
          display_name: "Carol Reyes",
          profile_picture_url: null,
        },
      },
    });
  }

  it("shows a removed person again when they are re-added before the removal lands", async () => {
    const writes: Deferred[] = [];
    const { model } = makeSharePanel((url, init) => {
      if (isResolveUserRequest(url))
        return { ok: false, status: 404, body: { error: "not found" } };
      if (init?.method === "PUT") {
        const write = deferred();
        writes.push(write);
        return write.promise;
      }
      return okResult(carolGranted());
    });
    /** Answer the oldest write in flight with a document granting Carol as the
     * account she is, which is not the address her re-added row was typed as. */
    const landWrite = async (
      workspace: Partial<SharingGrantList> = {},
    ): Promise<void> => {
      writes.shift()?.resolve(okResult(carolGranted(workspace)));
      await settle();
    };
    await model.load();
    expect(grantValues(model)).toEqual(["carol@example.net"]);

    model.removeGrant(WHOLE, model.grantsFor(WHOLE)[0].key);
    await settle();
    await landWrite();

    model.addGrant(WHOLE, "email", "carol@example.net");
    await settle();
    await landWrite();
    expect(grantValues(model)).toEqual(["carol@example.net"]);
    expect(model.grantsFor(WHOLE)[0].status.state).toBe("settled");

    model.addGrant(WHOLE, "email_domain", "acme.example");
    await settle();
    await landWrite({ email_domains: ["acme.example"] });

    expect(grantValues(model)).toEqual(["acme.example", "carol@example.net"]);
  });

  it("keeps a failed removal's person granted until Retry takes them out", async () => {
    let writeCount = 0;
    const { model, requests } = makeSharePanel((url, init) => {
      if (init?.method === "PUT") {
        writeCount += 1;
        if (writeCount === 1) return { ok: false, status: 500, body: {} };
        return okResult(sharingResponse({ grants: sentDocument(init) }));
      }
      return okResult(
        sharingResponse({
          grants: grantsDocument({ emails: ["friend@example.com"] }),
        }),
      );
    });
    await model.load();

    model.removeGrant(WHOLE, model.grantsFor(WHOLE)[0].key);
    await settle();

    const restored = model.grantsFor(WHOLE)[0];
    expect(restored.grantee.value).toBe("friend@example.com");
    expect(restored.status).toEqual(
      failedStatus(
        "remove",
        "Couldn't save this change. Try again. If this persists, report a bug.",
      ),
    );

    model.addGrant(WHOLE, "email_domain", "acme.example");
    await settle();
    expect(writtenDocument(grantsWrites(requests)[1]).workspace.emails).toEqual(
      ["friend@example.com"],
    );

    model.retryGrant(WHOLE, restored.key);
    expect(grantValues(model)).toEqual(["acme.example"]);
    await settle();

    expect(writtenDocument(grantsWrites(requests)[2]).workspace.emails).toEqual(
      [],
    );
    expect(grantValues(model)).toEqual(["acme.example"]);
  });

  it("leaves a failed add ungranted until Retry puts it back in", async () => {
    let writeCount = 0;
    const { model, requests } = makeSharePanel((url, init) => {
      if (init?.method === "PUT") {
        writeCount += 1;
        if (writeCount === 1) return { ok: false, status: 500, body: {} };
        return okResult(sharingResponse({ grants: sentDocument(init) }));
      }
      return okResult(sharingResponse());
    });
    await model.load();

    model.addGrant(WHOLE, "email", "friend@example.com");
    await settle();

    const failed = model.grantsFor(WHOLE)[0];
    expect(failed.status).toEqual(
      failedStatus(
        "add",
        "Couldn't save this change. Try again. If this persists, report a bug.",
      ),
    );

    model.addGrant(WHOLE, "email_domain", "acme.example");
    await settle();
    expect(writtenDocument(grantsWrites(requests)[1]).workspace.emails).toEqual(
      [],
    );

    model.retryGrant(WHOLE, failed.key);
    await settle();

    expect(writtenDocument(grantsWrites(requests)[2]).workspace.emails).toEqual(
      ["friend@example.com"],
    );
    expect(model.grantsFor(WHOLE)[1].status.state).toBe("settled");
  });
});

describe("SharePanelModel status read failures", () => {
  it("reports a failed status read and leaves no poll running", async () => {
    const scheduled: (() => void)[] = [];
    const { model } = makeSharePanel(
      () => ({ ok: false, status: 502, body: { error: "relay down" } }),
      {
        setTimer: (callback: () => void) => {
          scheduled.push(callback);
          return scheduled.length;
        },
      },
    );

    await model.load();

    expect(model.loadStatus).toBe("load_failed");
    expect(model.loadFailure?.error).toEqual({
      message:
        "Couldn't check who this workspace is shared with. Try again. If this persists, report a bug.",
      details: expect.stringContaining("relay down"),
    });
    expect(model.canAdd).toBe(false);
    expect(scheduled).toHaveLength(0);
  });

  it("reads again when a target is selected after the read failed", async () => {
    let isFirstRead = true;
    const { model, requests } = makeSharePanel(() => {
      if (isFirstRead) {
        isFirstRead = false;
        return { ok: false, status: 502, body: { error: "relay down" } };
      }
      return okResult(
        sharingResponse({
          grants: grantsDocument({ emails: ["friend@example.com"] }),
        }),
      );
    });
    await model.load();
    expect(model.loadStatus).toBe("load_failed");

    model.selectTarget("web");
    await settle();

    const statusReads = requests.filter(
      (request) =>
        !request.url.endsWith("/invitation-outcomes") &&
        !request.url.endsWith("/readiness"),
    );
    expect(statusReads).toHaveLength(2);
    expect(model.loadStatus).toBe("ready");
    expect(model.currentTarget).toBe("web");
    expect(grantValues(model)).toEqual(["friend@example.com"]);
  });
});

describe("SharePanelModel invitations", () => {
  const OUTCOMES_SUFFIX = "/invitation-outcomes";
  const INVITATIONS_SUFFIX = "/invitations";
  const INVITED_AT = "2026-09-30T12:00:00+00:00";

  /** A published, synced panel: the whole workspace grants one address, one
   * account and one domain, and the web app grants one more address. The
   * outcomes route answers with `outcomes`, which a test may grow. */
  function invitablePanel(
    respondToInvite: Responder = () =>
      okResult({ outcome: "invited", invited_at: INVITED_AT }),
    outcomes: unknown[] = [],
    overrides: Partial<SharePanelModelOptions> = {},
    isPublished: () => boolean = () => true,
  ): { model: SharePanelModel; requests: RecordedRequest[] } {
    return makeSharePanel((url, init) => {
      if (url.endsWith(OUTCOMES_SUFFIX)) return okResult({ outcomes });
      if (url.endsWith(INVITATIONS_SUFFIX)) return respondToInvite(url, init);
      return okResult(
        sharingResponse({
          enabled: init?.method === "DELETE" ? false : isPublished(),
          grants: grantsDocument(
            {
              users: ["user-2"],
              emails: ["friend@example.com"],
              email_domains: ["acme.example"],
            },
            { web: grantList({ emails: ["dev@example.com"] }) },
          ),
          identities: {
            "user-2": {
              user_id: "user-2",
              email: "carol@example.com",
              display_name: "Carol",
              profile_picture_url: null,
            },
          },
          grants_synced: true,
        }),
      );
    }, overrides);
  }

  function rowOf(model: SharePanelModel, target: string, value: string): Grant {
    const row = model
      .grantsFor(target)
      .find((grant) => grant.grantee.value === value);
    expect(row, `no row for ${value}`).toBeDefined();
    return row as Grant;
  }

  function inviteRequests(requests: RecordedRequest[]): RecordedRequest[] {
    return requests.filter((request) =>
      request.url.endsWith(INVITATIONS_SUFFIX),
    );
  }

  it("reads what the granter may learn about each row once the document is in", async () => {
    const { model, requests } = invitablePanel(undefined, [
      {
        kind: "email",
        value: "friend@example.com",
        app: WHOLE,
        outcome: "invited",
        invited_at: "2026-09-29T00:00:00+00:00",
      },
      {
        kind: "user",
        value: "user-2",
        app: WHOLE,
        outcome: "joined",
        joined_at: "2026-09-28T00:00:00+00:00",
        last_visited_at: "2026-09-29T00:00:00+00:00",
      },
      { kind: "email", value: "dev@example.com", app: "web", outcome: null },
    ]);

    await model.load();
    await settle();

    expect(
      requests.filter((request) => request.url.endsWith(OUTCOMES_SUFFIX)),
    ).toHaveLength(1);
    expect(model.grantsSynced).toBe(true);
    expect(
      model.outcomeFor(WHOLE, rowOf(model, WHOLE, "friend@example.com")),
    ).toEqual({
      kind: "invited",
      invitedAt: "2026-09-29T00:00:00+00:00",
      joinedAt: null,
      lastVisitedAt: null,
    });
    expect(
      model.outcomeFor(WHOLE, rowOf(model, WHOLE, "carol@example.com")),
    ).toEqual({
      kind: "joined",
      invitedAt: null,
      joinedAt: "2026-09-28T00:00:00+00:00",
      lastVisitedAt: "2026-09-29T00:00:00+00:00",
    });
    expect(
      model.outcomeFor("web", rowOf(model, "web", "dev@example.com")),
    ).toBeNull();
  });

  it("takes the outcomes from a document that carries them and reads nothing more", async () => {
    const { model, requests } = makeSharePanel(() =>
      okResult(
        sharingResponse({
          grants: grantsDocument({
            users: ["user-2"],
            emails: ["friend@example.com"],
          }),
          identities: {
            "user-2": {
              user_id: "user-2",
              email: "carol@example.com",
              display_name: "Carol",
              profile_picture_url: null,
            },
          },
          grants_synced: true,
          invitation_outcomes: [
            {
              kind: "email",
              value: "friend@example.com",
              app: WHOLE,
              outcome: "invited",
              invited_at: INVITED_AT,
            },
            { kind: "user", value: "user-2", app: WHOLE, outcome: null },
          ],
        }),
      ),
    );

    await model.load();
    await settle();

    expect(
      requests.filter((request) => request.url.endsWith(OUTCOMES_SUFFIX)),
    ).toHaveLength(0);
    expect(
      model.outcomeFor(WHOLE, rowOf(model, WHOLE, "friend@example.com")),
    ).toEqual({
      kind: "invited",
      invitedAt: INVITED_AT,
      joinedAt: null,
      lastVisitedAt: null,
    });
    // The outcomes are known, so a person with none has never been here.
    expect(
      model.workspaceAccessFor(WHOLE, rowOf(model, WHOLE, "carol@example.com")),
    ).toEqual({ kind: "never" });
  });

  it("takes the outcomes a save answers with, which also settles who still needs an invitation", async () => {
    const { model, requests } = makeSharePanel((url, init) => {
      if (init?.method === "PUT" && url.endsWith("/grants"))
        return okResult(
          sharingResponse({
            grants: sentDocument(init),
            grants_synced: true,
            invitation_outcomes: [
              {
                kind: "email",
                value: "newcomer@example.com",
                app: WHOLE,
                outcome: "invited",
                invited_at: INVITED_AT,
              },
            ],
          }),
        );
      return okResult(
        sharingResponse({ grants_synced: true, invitation_outcomes: [] }),
      );
    });
    await model.load();
    await settle();

    model.addGrant(WHOLE, "email", "newcomer@example.com");
    await settle();
    await settle();

    expect(
      requests.filter((request) => request.url.endsWith(OUTCOMES_SUFFIX)),
    ).toHaveLength(0);
    // Imbue Cloud already knows the newcomer was invited, so the panel does
    // not ask for a first invitation of its own.
    expect(inviteRequests(requests)).toHaveLength(0);
    expect(
      model.outcomeFor(WHOLE, rowOf(model, WHOLE, "newcomer@example.com")),
    ).toEqual({
      kind: "invited",
      invitedAt: INVITED_AT,
      joinedAt: null,
      lastVisitedAt: null,
    });
  });

  it("does not read the outcomes again after an invite answers", async () => {
    const { model, requests } = invitablePanel();
    await model.load();
    await settle();
    const readsAfterLoad = requests.filter((request) =>
      request.url.endsWith(OUTCOMES_SUFFIX),
    ).length;
    const friend = rowOf(model, WHOLE, "friend@example.com");

    await model.invite(WHOLE, friend.key);
    await settle();

    expect(inviteRequests(requests)).toHaveLength(1);
    expect(
      requests.filter((request) => request.url.endsWith(OUTCOMES_SUFFIX)),
    ).toHaveLength(readsAfterLoad);
    expect(model.outcomeFor(WHOLE, friend)).toEqual({
      kind: "invited",
      invitedAt: INVITED_AT,
      joinedAt: null,
      lastVisitedAt: null,
    });
  });

  it("offers Invite only for a saved person who has not joined, on a published workspace whose document has reached Imbue Cloud", async () => {
    let isPublished = true;
    const { model } = invitablePanel(
      undefined,
      [
        {
          kind: "user",
          value: "user-2",
          app: WHOLE,
          outcome: "joined",
          joined_at: "2026-09-28T00:00:00+00:00",
        },
      ],
      {},
      () => isPublished,
    );
    await model.load();
    await settle();
    const friend = rowOf(model, WHOLE, "friend@example.com");

    expect(model.canInvite(WHOLE, friend)).toBe(true);
    expect(model.canInvite("web", rowOf(model, "web", "dev@example.com"))).toBe(
      true,
    );
    // Joined is the one outcome that proves the grant worked: nothing to send.
    expect(
      model.canInvite(WHOLE, rowOf(model, WHOLE, "carol@example.com")),
    ).toBe(false);
    // Nobody at a domain is ever notified.
    expect(model.canInvite(WHOLE, rowOf(model, WHOLE, "acme.example"))).toBe(
      false,
    );

    model.grantsSynced = false;
    expect(model.isGrantsSyncPending).toBe(true);
    expect(model.canInvite(WHOLE, friend)).toBe(false);

    model.grantsSynced = true;
    expect(model.isGrantsSyncPending).toBe(false);

    // Unpublishing is read from the document, so the panel is taken there by a
    // load rather than by setting the flag.
    isPublished = false;
    await model.load();
    await settle();
    expect(model.isPublished).toBe(false);
    expect(
      model.canInvite(WHOLE, rowOf(model, WHOLE, "friend@example.com")),
    ).toBe(false);
  });

  it("invites an address on the whole workspace and an account on an app, the row pending meanwhile", async () => {
    const answer = deferred();
    const outcomes: unknown[] = [];
    const { model, requests } = invitablePanel(() => answer.promise, outcomes);
    await model.load();
    await settle();
    const friend = rowOf(model, WHOLE, "friend@example.com");

    const inviting = model.invite(WHOLE, friend.key);
    expect(model.inviteStateFor(friend.key)).toEqual({ state: "inviting" });
    expect(model.canInvite(WHOLE, friend)).toBe(false);
    outcomes.push({
      kind: "email",
      value: "friend@example.com",
      app: WHOLE,
      outcome: "invited",
      invited_at: INVITED_AT,
    });
    answer.resolve(okResult({ outcome: "invited", invited_at: INVITED_AT }));
    await inviting;
    await settle();

    expect(inviteRequests(requests).map((request) => request.method)).toEqual([
      "POST",
    ]);
    // The invitation carries the target's own link, which the mail sends.
    expect(inviteRequests(requests)[0].body).toEqual({
      email: "friend@example.com",
      app: null,
      link: "https://shell-r4nd.m.relay.example/",
      workspace_name: null,
      app_display_name: null,
    });
    expect(model.inviteStateFor(friend.key)).toEqual({ state: "idle" });
    expect(model.outcomeFor(WHOLE, friend)).toEqual({
      kind: "invited",
      invitedAt: INVITED_AT,
      joinedAt: null,
      lastVisitedAt: null,
    });

    await model.invite("web", rowOf(model, "web", "dev@example.com").key);
    await model.invite(WHOLE, rowOf(model, WHOLE, "carol@example.com").key);

    expect(
      inviteRequests(requests)
        .slice(1)
        .map((request) => request.body),
    ).toEqual([
      {
        email: "dev@example.com",
        app: "web",
        link: "https://web-r4nd.m.relay.example/",
        workspace_name: null,
        app_display_name: null,
      },
      {
        user_id: "user-2",
        app: null,
        link: "https://shell-r4nd.m.relay.example/",
        workspace_name: null,
        app_display_name: null,
      },
    ]);
  });

  it("says why nothing was sent when the allowance or the cooldown refused, and only until the next load", async () => {
    let refusal = "too_soon";
    const { model } = invitablePanel(() => okResult({ outcome: refusal }));
    await model.load();
    await settle();
    const friend = rowOf(model, WHOLE, "friend@example.com");

    await model.invite(WHOLE, friend.key);
    expect(refusalMessageOf(model.inviteStateFor(friend.key))).toBe(
      "You invited this person too recently.",
    );
    expect(model.outcomeFor(WHOLE, friend)).toBeNull();
    // A refusal is no bar to trying again.
    expect(model.canInvite(WHOLE, friend)).toBe(true);

    refusal = "over_allowance";
    await model.invite(WHOLE, friend.key);
    expect(refusalMessageOf(model.inviteStateFor(friend.key))).toBe(
      "Access granted, but you've reached your invitation email limit for now.",
    );

    await model.load();
    expect(
      model.inviteStateFor(rowOf(model, WHOLE, "friend@example.com").key),
    ).toEqual({
      state: "idle",
    });
  });

  it("keeps a could-not-invite answer as the row's outcome, without a reason", async () => {
    const outcomes: unknown[] = [];
    const { model } = invitablePanel(() => {
      outcomes.push({
        kind: "email",
        value: "friend@example.com",
        app: WHOLE,
        outcome: "could_not_invite",
      });
      return okResult({ outcome: "could_not_invite" });
    }, outcomes);
    await model.load();
    await settle();
    const friend = rowOf(model, WHOLE, "friend@example.com");

    await model.invite(WHOLE, friend.key);

    expect(model.inviteStateFor(friend.key)).toEqual({ state: "idle" });
    expect(model.outcomeFor(WHOLE, friend)?.kind).toBe("could_not_invite");
  });

  it("reports Imbue Cloud's refusal by its code, and words any other failure as its own", async () => {
    let answer: FetchResult = {
      ok: false,
      status: 409,
      body: connectorRefusal("not_invitable", "already joined"),
    };
    const { model } = invitablePanel(() => answer);
    await model.load();
    await settle();
    const friend = rowOf(model, WHOLE, "friend@example.com");

    await model.invite(WHOLE, friend.key);
    expect(refusalMessageOf(model.inviteStateFor(friend.key))).toBe(
      "This person has already joined.",
    );

    // A link that has not reached Imbue Cloud is not a person who joined.
    answer = {
      ok: false,
      status: 409,
      body: connectorRefusal("no_workspace_link", "no link yet"),
    };
    await model.invite(WHOLE, friend.key);
    expect(refusalMessageOf(model.inviteStateFor(friend.key))).toBe(
      "This workspace's link isn't ready yet. Invite again in a minute.",
    );

    answer = {
      ok: false,
      status: 502,
      body: { detail: "the connector is unreachable" },
    };
    await model.invite(WHOLE, friend.key);
    expect(refusalMessageOf(model.inviteStateFor(friend.key))).toBe(
      "Couldn't send the invitation. Try again. If this persists, report a bug.",
    );
  });

  it("loads again a moment after a document that did not reach Imbue Cloud, so it is sent again", async () => {
    const timers: (() => void)[] = [];
    let isSynced = false;
    const { model, requests } = makeSharePanel(
      (url) => {
        if (url.endsWith(OUTCOMES_SUFFIX)) return okResult({ outcomes: [] });
        return okResult(
          sharingResponse({
            grants: grantsDocument({ emails: ["friend@example.com"] }),
            grants_synced: isSynced,
          }),
        );
      },
      {
        setTimer: (callback) => {
          timers.push(callback);
          return timers.length;
        },
      },
    );

    await model.load();
    await settle();
    expect(model.isGrantsSyncPending).toBe(true);
    expect(
      model.canInvite(WHOLE, rowOf(model, WHOLE, "friend@example.com")),
    ).toBe(false);
    expect(timers).toHaveLength(1);

    isSynced = true;
    timers[0]();
    await settle();

    expect(model.grantsSynced).toBe(true);
    expect(model.isGrantsSyncPending).toBe(false);
    expect(
      requests.filter(
        (request) =>
          request.method === "GET" &&
          !request.url.endsWith(OUTCOMES_SUFFIX) &&
          !request.url.endsWith("/readiness"),
      ),
    ).toHaveLength(2);
    // Synced now: nothing more to schedule.
    expect(timers).toHaveLength(1);
  });

  it("reads the outcomes again after a save lands and after publishing, never while unpublished", async () => {
    const { model, requests } = invitablePanel();
    await model.load();
    await settle();
    const reads = (): number =>
      requests.filter((request) => request.url.endsWith(OUTCOMES_SUFFIX))
        .length;
    const afterLoad = reads();
    expect(afterLoad).toBe(1);

    model.addGrant(WHOLE, "email", "newcomer@example.com");
    await settle();
    await settle();
    expect(reads()).toBeGreaterThan(afterLoad);
    const afterAdd = reads();

    await model.unpublish();
    await settle();
    expect(reads()).toBe(afterAdd);

    await model.publish();
    await settle();
    expect(reads()).toBeGreaterThan(afterAdd);
  });

  it("requests an invitation on its own when a person is granted, once the save reaches Imbue Cloud, and never for a domain", async () => {
    const invitePayloads: { email?: string }[] = [];
    const invitedAddresses = new Set<string>();
    const { model } = makeSharePanel((url, init) => {
      if (url.endsWith(OUTCOMES_SUFFIX))
        return okResult({
          outcomes: [...invitedAddresses].map((email) => ({
            kind: "email",
            value: email,
            app: WHOLE,
            outcome: "invited",
            invited_at: INVITED_AT,
          })),
        });
      if (url.endsWith(INVITATIONS_SUFFIX)) {
        const body = JSON.parse(init?.body as string) as { email?: string };
        invitePayloads.push(body);
        if (body.email !== undefined) invitedAddresses.add(body.email);
        return okResult({ outcome: "invited", invited_at: INVITED_AT });
      }
      if (init?.method === "PUT" && url.endsWith("/grants"))
        return okResult(
          sharingResponse({ grants: sentDocument(init), grants_synced: true }),
        );
      return okResult(
        sharingResponse({ grants: grantsDocument(), grants_synced: true }),
      );
    });
    await model.load();
    await settle();

    // Granting a person is what asks: no Invite is pressed.
    model.addGrant(WHOLE, "email", "newcomer@example.com");
    await settle();
    await settle();

    expect(invitePayloads).toEqual([
      {
        email: "newcomer@example.com",
        app: null,
        link: "https://shell-r4nd.m.relay.example/",
        workspace_name: null,
        app_display_name: null,
      },
    ]);
    expect(
      model.invitationStatusIndicator(
        WHOLE,
        rowOf(model, WHOLE, "newcomer@example.com"),
      ).kind,
    ).toBe("invited");

    // A domain grant notifies nobody, so none is requested for it.
    model.addGrant(WHOLE, "email_domain", "acme.example");
    await settle();
    await settle();
    expect(invitePayloads).toHaveLength(1);

    // The automatic request fires once; a settled, invited row is left alone.
    model.addGrant(WHOLE, "email", "newcomer@example.com");
    await settle();
    await settle();
    expect(invitePayloads).toHaveLength(1);
  });

  it("reduces each row to a single typed status indicator state", async () => {
    const { model } = invitablePanel(undefined, [
      {
        kind: "email",
        value: "friend@example.com",
        app: WHOLE,
        outcome: "invited",
        invited_at: INVITED_AT,
      },
      {
        kind: "user",
        value: "user-2",
        app: WHOLE,
        outcome: "joined",
        joined_at: "2026-09-28T00:00:00+00:00",
        last_visited_at: "2026-09-29T00:00:00+00:00",
      },
    ]);
    await model.load();
    await settle();

    expect(
      model.invitationStatusIndicator(
        WHOLE,
        rowOf(model, WHOLE, "friend@example.com"),
      ),
    ).toEqual({
      kind: "invited",
      at: INVITED_AT,
      canReinvite: true,
    });
    expect(
      model.invitationStatusIndicator(
        WHOLE,
        rowOf(model, WHOLE, "carol@example.com"),
      ),
    ).toEqual({
      kind: "joined",
      firstAt: "2026-09-28T00:00:00+00:00",
      lastAt: "2026-09-29T00:00:00+00:00",
    });
    // A domain row, and a person with nothing known yet, show nothing.
    expect(
      model.invitationStatusIndicator(
        WHOLE,
        rowOf(model, WHOLE, "acme.example"),
      ),
    ).toEqual({ kind: "none" });
    expect(
      model.invitationStatusIndicator(
        "web",
        rowOf(model, "web", "dev@example.com"),
      ),
    ).toEqual({ kind: "none" });
  });

  it("shows the refusal as the status indicator state, with a re-invite still offered", async () => {
    const { model } = invitablePanel(() => okResult({ outcome: "too_soon" }));
    await model.load();
    await settle();
    const friend = rowOf(model, WHOLE, "friend@example.com");

    await model.invite(WHOLE, friend.key);

    expect(model.invitationStatusIndicator(WHOLE, friend)).toEqual({
      kind: "refused",
      failure: expect.objectContaining({
        error: expect.objectContaining({
          message: "You invited this person too recently.",
        }),
      }),
      canReinvite: true,
    });
  });

  it("tells whether each person has opened the workspace, from the visits the outcomes route reports", async () => {
    const { model } = invitablePanel(undefined, [
      {
        kind: "user",
        value: "user-2",
        app: WHOLE,
        outcome: "joined",
        joined_at: "2026-09-28T00:00:00+00:00",
        last_visited_at: "2026-09-29T00:00:00+00:00",
      },
    ]);
    await model.load();
    await settle();

    expect(
      model.workspaceAccessFor(WHOLE, rowOf(model, WHOLE, "carol@example.com")),
    ).toEqual({ kind: "accessed", at: "2026-09-29T00:00:00+00:00" });
    // The address had no account when it was granted, which is all the panel
    // ever learns about accounts (spec O3).
    expect(
      model.workspaceAccessFor(
        WHOLE,
        rowOf(model, WHOLE, "friend@example.com"),
      ),
    ).toEqual({ kind: "not_a_user" });
    expect(
      model.workspaceAccessFor(WHOLE, rowOf(model, WHOLE, "acme.example")),
    ).toBeNull();
  });

  it("counts an invited address as having opened the workspace once its owner has visited", async () => {
    const { model } = invitablePanel(undefined, [
      {
        kind: "email",
        value: "friend@example.com",
        app: WHOLE,
        outcome: "joined",
        joined_at: "2026-09-30T00:00:00+00:00",
        last_visited_at: null,
      },
    ]);
    await model.load();
    await settle();

    expect(
      model.workspaceAccessFor(
        WHOLE,
        rowOf(model, WHOLE, "friend@example.com"),
      ),
    ).toEqual({ kind: "accessed", at: "2026-09-30T00:00:00+00:00" });
  });

  it("says an account never opened the workspace only once the outcomes route has answered", async () => {
    let isOutcomesReadable = false;
    const { model } = makeSharePanel((url) => {
      if (url.endsWith("/invitation-outcomes"))
        return isOutcomesReadable
          ? okResult({ outcomes: [] })
          : { ok: false, status: 502, body: {} };
      return okResult(
        sharingResponse({
          grants: grantsDocument({ users: ["user-2"] }),
          identities: {
            "user-2": {
              user_id: "user-2",
              email: "carol@example.com",
              display_name: "Carol",
              profile_picture_url: null,
            },
          },
          grants_synced: true,
        }),
      );
    });
    await model.load();
    await settle();

    expect(
      model.workspaceAccessFor(WHOLE, rowOf(model, WHOLE, "carol@example.com")),
    ).toBeNull();

    isOutcomesReadable = true;
    await model.load();
    await settle();

    expect(
      model.workspaceAccessFor(WHOLE, rowOf(model, WHOLE, "carol@example.com")),
    ).toEqual({ kind: "never" });
  });

  it("says nothing about a person whose row is still being saved", async () => {
    const { model } = makeSharePanel((url, init) =>
      isResolveUserRequest(url) || init?.method === "PUT"
        ? new Promise<FetchResult>(() => undefined)
        : okResult(sharingResponse({ grants_synced: true })),
    );
    await model.load();
    await settle();

    model.addGrant(WHOLE, "email", "newcomer@example.com");

    const row = rowOf(model, WHOLE, "newcomer@example.com");
    expect(row.status.state).toBe("saving");
    expect(model.workspaceAccessFor(WHOLE, row)).toBeNull();
  });
});

describe("what the panel calls a target", () => {
  const inert = () => ({ ok: true, status: 200, body: {} });

  it("calls an app what the workspace calls it", () => {
    const { model } = makeSharePanel(inert, {
      appServices: ["files", "web"],
      serviceDisplayNames: { files: "File Viewer" },
    });

    expect(model.targetDisplayName("files")).toBe("File Viewer");
    // An app that registered no display name is called by its own name.
    expect(model.targetDisplayName("web")).toBe("web");
  });

  it("keeps a name that could never be a hostname label", () => {
    const { model } = makeSharePanel(inert, {
      appServices: ["imbue-hud"],
      serviceDisplayNames: { "imbue-hud": "Imbue HUD" },
    });

    expect(model.targetDisplayName("imbue-hud")).toBe("Imbue HUD");
  });

  it("marks a name two apps share, so their rows can be told apart", () => {
    const { model } = makeSharePanel(inert, {
      appServices: ["hud", "hud-dev", "files"],
      serviceDisplayNames: {
        hud: "Imbue HUD",
        "hud-dev": "Imbue HUD",
        files: "File Viewer",
      },
    });

    expect(model.isDisplayNameAmbiguous("hud")).toBe(true);
    expect(model.isDisplayNameAmbiguous("hud-dev")).toBe(true);
    expect(model.isDisplayNameAmbiguous("files")).toBe(false);
  });

  it("marks nothing when the apps have no display name of their own", () => {
    const { model } = makeSharePanel(inert, {
      appServices: ["web", "docs"],
      serviceDisplayNames: {},
    });

    expect(model.isDisplayNameAmbiguous("web")).toBe(false);
  });
});

describe("SharePanelModel local read", () => {
  const LOCAL_URL = "https://m.relay.example/";

  function localDocument(
    overrides: Partial<MachineSharingResponse> = {},
  ): MachineSharingResponse {
    return sharingResponse({
      enabled: true,
      url: LOCAL_URL,
      grants: grantsDocument({ emails: ["friend@example.com"] }),
      is_connector_pending: true,
      ...overrides,
    });
  }

  /** A panel whose local read answers `local`, and whose fresh read is held
   * until `answerFresh` releases it. */
  function heldFreshRead(local: FetchResult): {
    model: SharePanelModel;
    requests: RecordedRequest[];
    answerFresh: (result: FetchResult) => void;
  } {
    let release: (result: FetchResult) => void = () => undefined;
    const requests: RecordedRequest[] = [];
    const model = new SharePanelModel(
      sharePanelOptions(
        {
          fetchJson: (url, init) => {
            requests.push({ url, method: init?.method ?? "GET", body: null });
            if (url.endsWith(SHARING_LOCAL_READ_SUFFIX))
              return Promise.resolve(local);
            if (url.endsWith("/invitation-outcomes"))
              return Promise.resolve(okResult({ outcomes: [] }));
            return new Promise((resolve) => {
              release = resolve;
            });
          },
        },
        { isLocalReadServed: true },
      ),
    );
    return { model, requests, answerFresh: (result) => release(result) };
  }

  it("asks for the local document beside the fresh one on a first load", async () => {
    const { model, requests, answerFresh } = heldFreshRead(
      okResult(localDocument()),
    );

    const loading = model.load();
    await settle();

    expect(requests.map((request) => request.url.split("/").at(-1))).toEqual([
      "local",
      expect.stringMatching(/^host-/),
    ]);
    answerFresh(okResult(sharingResponse()));
    await loading;
  });

  it("draws from the local document while the fresh read is out, with the publication unconfirmed", async () => {
    const { model } = heldFreshRead(okResult(localDocument()));

    void model.load();
    await settle();

    expect(model.isSharingDocumentKnown).toBe(true);
    expect(model.isSharingDocumentLoading).toBe(false);
    expect(model.isPublished).toBe(true);
    expect(model.isPublicationKnown).toBe(false);
    expect(model.isCheckingPublication).toBe(true);
    expect(model.targetUrl("system_interface")).toBe(
      "https://shell-r4nd.m.relay.example/",
    );
    expect(model.isAwaitingLink).toBe(false);
    expect(model.isGrantListKnown).toBe(true);
    expect(model.canAdd).toBe(true);
    expect(model.grantCount("system_interface")).toBe(1);
  });

  it("asks Imbue Cloud for nothing on the strength of the local document", async () => {
    const { model, requests } = heldFreshRead(okResult(localDocument()));

    void model.load();
    await settle();

    expect(
      requests.filter(
        (request) =>
          request.url.endsWith("/invitation-outcomes") ||
          request.url.endsWith("/invitations") ||
          request.url.endsWith("/readiness"),
      ),
    ).toEqual([]);
  });

  it("settles on the fresh read's document when it answers", async () => {
    const { model, answerFresh } = heldFreshRead(okResult(localDocument()));
    const loading = model.load();
    await settle();

    answerFresh(
      okResult(sharingResponse({ enabled: false, url: null, grants: grantsDocument() })),
    );
    await loading;

    expect(model.isPublicationKnown).toBe(true);
    expect(model.isPublished).toBe(false);
    expect(model.grantCount("system_interface")).toBe(0);
  });

  it("ignores a local document that answers after the fresh read has", async () => {
    let answerLocal: (result: FetchResult) => void = () => undefined;
    const model = new SharePanelModel(
      sharePanelOptions(
        {
          fetchJson: (url) => {
            if (url.endsWith(SHARING_LOCAL_READ_SUFFIX))
              return new Promise((resolve) => {
                answerLocal = resolve;
              });
            if (url.endsWith("/invitation-outcomes"))
              return Promise.resolve(okResult({ outcomes: [] }));
            return Promise.resolve(
              okResult(sharingResponse({ enabled: false, url: null })),
            );
          },
        },
        { isLocalReadServed: true },
      ),
    );
    await model.load();

    answerLocal(okResult(localDocument()));
    await settle();

    expect(model.isPublished).toBe(false);
    expect(model.isPublicationKnown).toBe(true);
  });

  it("stays loading when the local read fails, leaving the fresh read to say what happened", async () => {
    const { model } = heldFreshRead({ ok: false, status: 500, body: null });

    void model.load();
    await settle();

    expect(model.isSharingDocumentKnown).toBe(false);
    expect(model.isSharingDocumentLoading).toBe(true);
  });

  it("stays loading on a local document from a workspace that could not be read", async () => {
    const { model } = heldFreshRead(okResult(localDocument({ enabled: false, url: null, grants: null })));

    void model.load();
    await settle();

    expect(model.isSharingDocumentKnown).toBe(false);
    expect(model.isSharingDocumentLoading).toBe(true);
  });

  it("does not ask for the local document again once a document is on screen", async () => {
    const { model, requests } = makeSharePanel(
      (url) =>
        url.endsWith("/invitation-outcomes")
          ? okResult({ outcomes: [] })
          : okResult(sharingResponse()),
      {},
      { isLocalReadServed: true },
    );
    await model.load();
    const localReadsAfterFirstLoad = requests.filter((request) =>
      request.url.endsWith(SHARING_LOCAL_READ_SUFFIX),
    ).length;

    await model.load();

    expect(localReadsAfterFirstLoad).toBe(1);
    expect(
      requests.filter((request) => request.url.endsWith(SHARING_LOCAL_READ_SUFFIX)),
    ).toHaveLength(1);
  });
});

describe("SharePanelModel mobile access link", () => {
  const MOBILE_SUFFIX = "/mobile-access-link";

  afterEach(() => {
    vi.unstubAllGlobals();
    clearAppContextForTests();
  });

  /** A published, live panel whose whole-workspace link is ready, so the
   * control is offered. The mobile-link route answers with `respond`. */
  function linkablePanel(
    respond: Responder = () =>
      okResult({ outcome: "sent", recipient_email: "owner@example.com" }),
    isPublished = true,
  ): { model: SharePanelModel; requests: RecordedRequest[] } {
    return makeSharePanel((url, init) => {
      if (url.endsWith(MOBILE_SUFFIX)) return respond(url, init);
      if (url.endsWith("/invitation-outcomes"))
        return okResult({ outcomes: [] });
      return okResult(
        sharingResponse({ enabled: isPublished, grants_synced: true }),
      );
    });
  }

  function mobileRequests(requests: RecordedRequest[]): RecordedRequest[] {
    return requests.filter((request) => request.url.endsWith(MOBILE_SUFFIX));
  }

  it("names the link and no address, since where it goes is not the panel's to choose", async () => {
    const { model, requests } = linkablePanel();
    await model.load();

    await model.sendMobileAccessLink();

    expect(mobileRequests(requests)).toEqual([
      {
        url: expect.stringContaining(MOBILE_SUFFIX),
        method: "POST",
        body: {
          link: "https://shell-r4nd.m.relay.example/",
          workspace_name: null,
          app_name: null,
        },
      },
    ]);
    expect(model.mobileLinkState).toEqual({
      state: "sent",
      recipientEmail: "owner@example.com",
    });
  });

  it("asks Imbue Cloud for no link and no invitation for a workspace whose machine is not known", async () => {
    const { model, requests } = makeSharePanel(
      () =>
        okResult(
          sharingResponse({
            grants_synced: true,
            invitation_outcomes: [],
            grants: grantsDocument({ emails: ["friend@example.com"] }),
          }),
        ),
      { agentId: "agent-" + "b".repeat(32), hostId: "" },
    );
    const notFound = "Imbue Studio can't find this workspace right now. Try again in a moment.";
    await model.load();
    await settle();
    const friend = model.grantsFor(WHOLE)[0];

    await model.sendMobileAccessLink();
    await model.invite(WHOLE, friend.key);

    expect(
      requests.filter((request) => request.url.includes("/shares/")),
    ).toEqual([]);
    expect(refusalMessageOf(model.mobileLinkState)).toBe(notFound);
    expect(refusalMessageOf(model.inviteStateFor(friend.key))).toBe(notFound);
  });

  it("falls back to the signed-in address when the answer does not name one", async () => {
    const { model } = linkablePanel(() => okResult({ outcome: "sent" }));
    await model.load();

    await model.sendMobileAccessLink();

    expect(model.mobileLinkState).toEqual({
      state: "sent",
      recipientEmail: "owner@example.com",
    });
  });

  it("says the send failed when the route answered without sending", async () => {
    const { model } = linkablePanel(() => okResult({ outcome: "failed" }));
    await model.load();

    await model.sendMobileAccessLink();

    expect(refusalMessageOf(model.mobileLinkState)).toBe(
      "Couldn't send the email. Try again. If this persists, report a bug.",
    );
  });

  it("says the same thing for either refusal, naming no internal state", async () => {
    const noAccessPoint =
      "This workspace's link isn't ready yet. If you've just turned on " +
      "sharing, try again in a few minutes.";
    for (const error of ["no_workspace_link", "not_published"]) {
      const { model } = linkablePanel(() => ({
        ok: false,
        status: 409,
        body: connectorRefusal(error, "not ready"),
      }));
      await model.load();

      await model.sendMobileAccessLink();

      expect(refusalMessageOf(model.mobileLinkState)).toBe(noAccessPoint);
    }
  });

  it("reads an unverified-email refusal as an ordinary failed send, the refusal behind See details", async () => {
    const { model, requests } = linkablePanel(() => ({
      ok: false,
      status: UNVERIFIED_REFUSAL_STATUS,
      body: UNVERIFIED_REFUSAL,
    }));
    await model.load();

    await model.sendMobileAccessLink();

    expect(model.mobileLinkState).toEqual({
      state: "refused",
      failure: expect.objectContaining({
        error: {
          message:
            "Couldn't send the email. Try again. If this persists, report a bug.",
          details: expect.stringContaining("email_not_verified"),
        },
      }),
    });
    expect(mobileRequests(requests)).toHaveLength(1);
  });

  it("offers nothing to click while sharing is off, and sends nothing if asked", async () => {
    const { model, requests } = linkablePanel(undefined, false);
    await model.load();

    expect(model.canSendMobileAccessLink).toBe(false);
    await model.sendMobileAccessLink();

    expect(mobileRequests(requests)).toEqual([]);
    expect(model.mobileLinkState).toEqual({ state: "idle" });
  });

  it("stays askable while the workspace's address is still coming up", async () => {
    const { model } = linkablePanel();
    await model.load();
    model.isLive = false;

    expect(model.canSendMobileAccessLink).toBe(true);
  });

  it("clears what a past request said when the panel is looked at again", async () => {
    const { model } = linkablePanel();
    await model.load();
    await model.sendMobileAccessLink();

    await model.load();

    expect(model.mobileLinkState).toEqual({ state: "idle" });
  });

  it("names the app whose page it is on, and keeps that app's answer to that app's page", async () => {
    const { model, requests } = linkablePanel();
    await model.load();
    model.selectTarget("web");

    await model.sendMobileAccessLink();

    expect(mobileRequests(requests)).toEqual([
      {
        url: expect.stringContaining(MOBILE_SUFFIX),
        method: "POST",
        body: {
          link: "https://web-r4nd.m.relay.example/",
          workspace_name: null,
          app_name: "web",
        },
      },
    ]);
    expect(model.mobileLinkState).toEqual({
      state: "sent",
      recipientEmail: "owner@example.com",
    });
    model.selectTarget("system_interface");
    expect(model.mobileLinkState).toEqual({ state: "idle" });
  });

  it("offers nothing to click on an app that has no link of its own yet", async () => {
    const { model, requests } = linkablePanel();
    await model.load();
    model.selectTarget("docs");

    expect(model.isMobileLinkAwaitingAppLink).toBe(true);
    expect(model.canSendMobileAccessLink).toBe(false);
    await model.sendMobileAccessLink();

    expect(mobileRequests(requests)).toEqual([]);
    model.selectTarget("web");
    expect(model.isMobileLinkAwaitingAppLink).toBe(false);
    expect(model.canSendMobileAccessLink).toBe(true);
  });

  it("says an app's link is not ready in the app's own terms", async () => {
    const { model } = linkablePanel(() => ({
      ok: false,
      status: 409,
      body: { error: "no_workspace_link", message: "not ready" },
    }));
    await model.load();
    model.selectTarget("web");

    await model.sendMobileAccessLink();

    expect(refusalMessageOf(model.mobileLinkState)).toBe(
      "This app's link isn't ready yet. If you've just turned on sharing, " +
        "try again in a few minutes.",
    );
  });
});

describe("SharePanelModel failures it can tell apart", () => {
  it("says a link that never answered is not answering, rather than showing it as ready", async () => {
    const scheduled: (() => void)[] = [];
    let nowMs = 0;
    const { model, requests } = makeSharePanel(
      (url, init) => {
        if (url.endsWith("/readiness")) return okResult({ ready: false });
        if (init?.method === "PUT") return okResult(sharingResponse());
        if (init?.method === "DELETE")
          return okResult(sharingResponse({ enabled: false, url: null }));
        return okResult(sharingResponse({ enabled: false, url: null }));
      },
      {
        setTimer: (callback: () => void) => {
          scheduled.push(callback);
          return scheduled.length;
        },
        monotonicNowMs: () => nowMs,
      },
    );
    await model.load();
    await model.publish();

    nowMs = 5 * 60_000 + 1;
    scheduled.shift()?.();
    await settle();

    expect(model.isLive).toBe(false);
    expect(model.isLinkDeadlinePassed).toBe(true);
    expect(scheduled).toHaveLength(0);

    // Try again turns sharing off and on, which starts a fresh wait.
    await model.republish();
    const writes = requests
      .map((request) => request.method)
      .filter((method) => method !== "GET");
    expect(writes.slice(-2)).toEqual(["DELETE", "PUT"]);
    expect(model.isLinkDeadlinePassed).toBe(false);
    expect(model.isAwaitingLink).toBe(true);
  });

  it("draws a share whose address move failed as on, and fixes it by turning sharing off and on", async () => {
    let isMoveBroken = true;
    const { model, requests } = makeSharePanel((url, init) => {
      if (init?.method === "DELETE")
        return okResult(sharingResponse({ enabled: false, url: null }));
      if (init?.method === "PUT") return okResult(sharingResponse());
      if (isMoveBroken)
        return {
          ok: false,
          status: 502,
          body: {
            error: "Failed to write share files",
            reason: "ADDRESS_MOVE_FAILED",
          },
        };
      return okResult(sharingResponse());
    });

    await model.load();

    expect(model.isPublicationKnown).toBe(true);
    expect(model.isPublished).toBe(true);
    expect(model.loadFailure?.remedies).toEqual(["restart_sharing"]);
    expect(model.loadFailure?.error.details).toContain(
      "Failed to write share files",
    );

    isMoveBroken = false;
    await model.republish();

    expect(
      requests
        .map((request) => request.method)
        .filter((method) => method !== "GET")
        .slice(-2),
    ).toEqual(["DELETE", "PUT"]);
    expect(model.isPublished).toBe(true);
  });

  it("does not draw a workspace whose share could not be read as unshared", async () => {
    const { model } = makeSharePanel(() =>
      okResult(
        sharingResponse({
          enabled: false,
          url: null,
          publication_unknown_reason: "UNREADABLE",
        }),
      ),
    );

    await model.load();

    expect(model.isPublicationKnown).toBe(false);
    expect(model.loadFailure?.error.message).toBe(
      "Couldn't check whether this workspace is shared. Try again. If this persists, report a bug.",
    );
    expect(model.loadFailure?.remedies).toEqual(["retry"]);
    expect(model.loadFailure?.isBugReportOffered).toBe(true);
  });

  it("asks for the owner's sign-in when the owner is signed out", async () => {
    const { model } = makeSharePanel(() =>
      okResult(
        sharingResponse({
          enabled: false,
          url: null,
          publication_unknown_reason: "OWNER_SIGNED_OUT",
        }),
      ),
    );

    await model.load();

    expect(model.loadFailure?.remedies).toEqual(["sign_in"]);
  });

  it("offers a start, not an update, when a stopped workspace could not be reached to share it", async () => {
    let liveness = "STOPPED";
    const { model } = makeSharePanel(
      (url, init) => {
        if (init?.method === "PUT")
          return {
            ok: false,
            status: 502,
            body: { error: "exec failed", reason: "WORKSPACE_UNREACHABLE" },
          };
        return okResult(sharingResponse({ enabled: false, url: null }));
      },
      { workspaceLiveness: () => liveness },
    );
    await model.load();

    await model.publish();

    const failure = (): {
      message: string;
      remedies: readonly string[];
    } | null => {
      const write = model.publishWrite;
      return write.state === "failed"
        ? {
            message: write.failure.error.message,
            remedies: write.failure.remedies,
          }
        : null;
    };
    expect(failure()).toEqual({
      message: "This workspace is stopped. *Start it, then try again.*",
      remedies: ["start_workspace"],
    });
    liveness = "RUNNING";
    expect(failure()).toEqual({
      message:
        "Couldn't reach this workspace to set up sharing. *Make sure it's running, then try again.*",
      remedies: ["retry_publication"],
    });
  });

  it("names what a running workspace couldn't be reached for", () => {
    const unreachable = {
      status: 502,
      body: { error: "exec failed", reason: "WORKSPACE_UNREACHABLE" },
    };
    const running = { isWorkspaceStopped: false };

    expect(
      (["publish", "save", "invite"] as const).map(
        (operation) =>
          shareFailureFrom(operation, unreachable, running).error.message,
      ),
    ).toEqual([
      "Couldn't reach this workspace to set up sharing. *Make sure it's running, then try again.*",
      "Couldn't reach this workspace to save this change. *Make sure it's running, then try again.*",
      "Couldn't reach this workspace to send the invitation. *Make sure it's running, then try again.*",
    ]);
  });

  it("reads the workspace again once Try again reaches it after it couldn't be reached", async () => {
    let isReachable = false;
    const { model } = makeSharePanel(
      (_url, init) => {
        if (init?.method === "PUT")
          return isReachable
            ? okResult(sharingResponse())
            : {
                ok: false,
                status: 502,
                body: { error: "exec failed", reason: "WORKSPACE_UNREACHABLE" },
              };
        return okResult(
          sharingResponse({
            enabled: isReachable,
            grants: isReachable ? grantsDocument({ emails: ["kim@example.com"] }) : null,
          }),
        );
      },
      { workspaceLiveness: () => "RUNNING" },
    );
    await model.load();
    await model.publish();
    expect(model.loadFailure).not.toBeNull();

    isReachable = true;
    await model.retryPublication();

    expect(model.publishWrite.state).toBe("idle");
    expect(model.loadFailure).toBeNull();
    expect(grantValues(model)).toEqual(["kim@example.com"]);
  });

  it("lets the read after a start clear what the stopped workspace's read could not say", async () => {
    // A panel opened after the workspace started draws the cached document
    // from while it was stopped (no grant list) before the fresh read answers
    // with one; the fresh read is what the panel must end on.
    const queryClient = createAppQueryClient();
    const whileStopped = makeSharePanel(
      (url, init) =>
        init?.method === "PUT"
          ? {
              ok: false,
              status: 502,
              body: { error: "exec failed", reason: "WORKSPACE_UNREACHABLE" },
            }
          : okResult(sharingResponse({ enabled: false, url: null, grants: null })),
      { queryClient, workspaceLiveness: () => "STOPPED" },
    );
    await whileStopped.model.load();
    await whileStopped.model.publish();
    expect(whileStopped.model.publishWrite.state).toBe("failed");
    whileStopped.model.dispose();

    const read = deferred();
    const { model } = makeSharePanel(() => read.promise, {
      queryClient,
      workspaceLiveness: () => "RUNNING",
    });
    const loading = model.load();
    expect(model.loadFailure).not.toBeNull();
    expect(model.publishWrite.state).toBe("failed");

    read.resolve(
      okResult(
        sharingResponse({
          enabled: false,
          url: null,
          grants: grantsDocument({ emails: ["kim@example.com"] }),
        }),
      ),
    );
    await loading;

    expect(model.loadFailure).toBeNull();
    expect(model.isGrantListKnown).toBe(true);
    expect(grantValues(model)).toEqual(["kim@example.com"]);
    expect(model.publishWrite.state).toBe("idle");
  });

  it("keeps this panel's own failed toggle through the reads it runs afterwards", async () => {
    // The panel re-reads on its own (a grants-sync retry, a target change
    // after a failed load); none of those is the user acting on the failure,
    // so its notice and Try again stay.
    const { model } = makeSharePanel((_url, init) =>
      init?.method === "PUT"
        ? { ok: false, status: 502, body: { error: "upstream", reason: "CONNECTOR_FAILED" } }
        : okResult(sharingResponse({ enabled: false, url: null })),
    );
    await model.load();
    await model.publish();

    await model.load();

    expect(model.publishWrite.state).toBe("failed");
  });

  it.each([
    { direction: "on", method: "PUT", isPublishing: true },
    { direction: "off", method: "DELETE", isPublishing: false },
  ])(
    "throws the switch $direction again the way the failed toggle threw it",
    async ({ method, isPublishing }) => {
      let isConnectorDown = true;
      const { model, requests } = makeSharePanel((_url, init) => {
        if (init?.method === method && isConnectorDown)
          return { ok: false, status: 502, body: { error: "upstream", reason: "CONNECTOR_FAILED" } };
        const isOn = init?.method === undefined ? !isPublishing : init.method === "PUT";
        return okResult(sharingResponse({ enabled: isOn, url: null }));
      });
      await model.load();
      if (isPublishing) await model.publish();
      else await model.unpublish();
      const write = model.publishWrite;
      expect(write.state === "failed" ? write.failure.remedies : null).toEqual([
        "retry_publication",
      ]);

      isConnectorDown = false;
      await model.retryPublication();

      expect(requests.filter((request) => request.method === method)).toHaveLength(2);
      expect(model.publishWrite.state).toBe("idle");
      expect(model.isPublished).toBe(isPublishing);
    },
  );

  it("asks a stopped workspace to be started to read its grant list", async () => {
    const { model } = makeSharePanel(
      () => okResult(sharingResponse({ grants: null })),
      { workspaceLiveness: () => "STOPPED" },
    );

    await model.load();

    expect(model.loadFailure?.error.message).toBe(
      "Start this workspace to see and edit who it's shared with.",
    );
    expect(model.loadFailure?.remedies).toEqual(["start_workspace"]);
  });

  it("marks a refused entry as one to remove rather than retry", async () => {
    const { model } = makeSharePanel((url, init) => {
      if (init?.method === "PUT") return refusalResult("example.net");
      return okResult(sharingResponse());
    });
    await model.load();

    model.addGrant(WHOLE, "email_domain", "example.net");
    await settle();

    expect(model.grantsFor(WHOLE)[0].status).toEqual(
      failedStatus(
        "add",
        "example.net cannot be granted permissions because it is a public email provider.",
        true,
      ),
    );
  });

  it("names the plan's numbers when the share limit refuses a publish", async () => {
    const { model } = makeSharePanel((url, init) => {
      if (init?.method === "PUT")
        return {
          ok: false,
          status: 502,
          body: {
            error:
              "shares create: user already has 3 shared workspaces (max 3)",
            reason: "SHARE_LIMIT_REACHED",
            limit: 3,
            current: 3,
          },
        };
      return okResult(sharingResponse({ enabled: false, url: null }));
    });
    await model.load();

    await model.publish();

    const write = model.publishWrite;
    expect(write.state === "failed" ? write.failure.error.message : null).toBe(
      "Your plan allows 3 shared workspaces and 3 are shared already. *Turn sharing off for one of them, then try again.*",
    );
  });
});

describe("SharePanelModel visiting agents", () => {
  const AGENTS_SUFFIX = "/agents";
  const INVITES_SUFFIX = "/agents/invites";

  function agentEntry(
    overrides: Partial<VisitingAgentEntry> = {},
  ): VisitingAgentEntry {
    return {
      agent_id: "va-" + "1".repeat(32),
      name: "Josh Claude",
      fingerprint: "SHA256:abc",
      scope: "workspace",
      granter: "user:owner",
      created_at: "2026-10-15T18:00:00+00:00",
      expires_at: null,
      last_seen_at: null,
      ...overrides,
    };
  }

  function agentsPanel(
    respond: Responder = (url) =>
      url.endsWith(AGENTS_SUFFIX)
        ? okResult({ agents: [agentEntry()] })
        : okResult({
            code: "7K3M-QX9A-2PFH",
            expires_at: "2026-10-15T18:15:00+00:00",
            scope: "workspace",
            auth_origin: "https://auth-x.alpha.example.com",
            instructions: "Join with 7K3M-QX9A-2PFH",
          }),
  ): { model: SharePanelModel; requests: RecordedRequest[] } {
    return makeSharePanel((url, init) => {
      if (
        url.endsWith(AGENTS_SUFFIX) ||
        url.endsWith(INVITES_SUFFIX) ||
        url.includes("/agents/va-") ||
        url.includes("/agents/invites/vi-")
      )
        return respond(url, init);
      if (url.endsWith("/invitation-outcomes"))
        return okResult({ outcomes: [] });
      return okResult(sharingResponse({ enabled: true, grants_synced: true }));
    });
  }

  it("reads the agents once on demand and lists them", async () => {
    const { model, requests } = agentsPanel();
    expect(model.visitingAgentsLoadState).toBe("idle");

    await model.ensureVisitingAgentsLoaded();
    await model.ensureVisitingAgentsLoaded();

    expect(model.visitingAgentsLoadState).toBe("ready");
    expect(model.visitingAgentList.map((agent) => agent.name)).toEqual([
      "Josh Claude",
    ]);
    expect(
      requests.filter((request) => request.url.endsWith(AGENTS_SUFFIX)),
    ).toHaveLength(1);
  });

  it("says a failed read in our words, with the route's behind the details", async () => {
    const { model } = agentsPanel(() => ({
      ok: false,
      status: 502,
      body: { error: "Could not run agent-access" },
    }));
    await model.reloadVisitingAgents();
    expect(model.visitingAgentsLoadState).toBe("failed");
    const failure = model.visitingAgentsLoadFailure;
    expect(failure?.error).toEqual({
      message:
        "Couldn't load the agents invited to this workspace. Try again. If this persists, report a bug.",
      details: expect.stringContaining("Could not run agent-access"),
    });
    expect(failure?.isBugReportOffered).toBe(true);
  });

  it("asks for a start when the read failed on a stopped workspace", async () => {
    const { model } = makeSharePanel(
      (url) =>
        url.endsWith(AGENTS_SUFFIX)
          ? { ok: false, status: 502, body: { error: "Could not run agent-access" } }
          : okResult(sharingResponse({ enabled: true, grants_synced: true })),
      { workspaceLiveness: () => "STOPPED" },
    );
    await model.reloadVisitingAgents();
    const failure = model.visitingAgentsLoadFailure;
    expect(failure?.error.message).toBe(
      "Start this workspace to see the agents invited to it.",
    );
    expect(failure?.remedies).toEqual(["start_workspace"]);
    expect(failure?.isBugReportOffered).toBe(false);
  });

  it("says a workspace too old for visiting agents needs an update", async () => {
    const { model } = agentsPanel(() => ({
      ok: false,
      status: 409,
      body: {
        error: "This workspace predates visiting agents; update it",
        reason: "AGENTS_UNSUPPORTED",
      },
    }));
    await model.reloadVisitingAgents();
    const failure = model.visitingAgentsLoadFailure;
    expect(failure?.error.message).toBe(
      "This workspace is too old to invite agents into. *Update it, then try again.*",
    );
    expect(failure?.remedies).toEqual(["update_workspace"]);
  });

  it("mints an invite scoped to the target and holds the instructions", async () => {
    const { model, requests } = agentsPanel();

    await model.inviteVisitingAgent(model.wholeService);
    const whole = requests.find((request) =>
      request.url.endsWith(INVITES_SUFFIX),
    );
    expect(whole).toEqual({
      url: expect.stringContaining(INVITES_SUFFIX),
      method: "POST",
      body: { scope: "workspace" },
    });
    expect(model.visitingAgentInviteState).toEqual({
      state: "minted",
      target: model.wholeService,
      invite: expect.objectContaining({ code: "7K3M-QX9A-2PFH" }),
    });

    model.dismissVisitingAgentInvite();
    expect(model.visitingAgentInviteState).toEqual({ state: "idle" });

    await model.inviteVisitingAgent("web");
    const app = requests
      .filter((request) => request.url.endsWith(INVITES_SUFFIX))
      .at(-1);
    expect(app?.body).toEqual({ scope: ["web"] });
    expect(model.visitingAgentInviteState).toMatchObject({
      state: "minted",
      target: "web",
    });
  });

  it("re-reads the agents when the minted instructions are dismissed", async () => {
    let agents = [agentEntry()];
    const { model, requests } = agentsPanel((url) =>
      url.endsWith(AGENTS_SUFFIX)
        ? okResult({ agents })
        : okResult({
            code: "C",
            expires_at: "2026-10-15T18:15:00+00:00",
            scope: "workspace",
            auth_origin: "https://auth-x.alpha.example.com",
            instructions: "x",
          }),
    );
    await model.ensureVisitingAgentsLoaded();
    await model.inviteVisitingAgent(model.wholeService);
    agents = [
      agentEntry(),
      agentEntry({ agent_id: "va-" + "2".repeat(32), name: "Ada" }),
    ];

    model.dismissVisitingAgentInvite();
    await settle();

    expect(model.visitingAgentInviteState).toEqual({ state: "idle" });
    expect(model.visitingAgentList.map((agent) => agent.name)).toEqual([
      "Josh Claude",
      "Ada",
    ]);
    expect(
      requests.filter((request) => request.url.endsWith(AGENTS_SUFFIX)),
    ).toHaveLength(2);
  });

  it("says why an invite was refused, with the route's words behind the details", async () => {
    let body: ResponseBody = {
      error: "This workspace is not associated with a signed-in account, so nobody can invite an agent",
      reason: "NOT_LINKED",
    };
    let status = 409;
    const { model } = agentsPanel((url) =>
      url.endsWith(INVITES_SUFFIX)
        ? { ok: false, status, body }
        : okResult({ agents: [] }),
    );

    await model.inviteVisitingAgent(model.wholeService);
    const linked = model.visitingAgentInviteState;
    expect(linked.state === "refused" ? linked.target : null).toBe(
      model.wholeService,
    );
    expect(linked.state === "refused" ? linked.failure : null).toMatchObject({
      error: {
        message:
          "Link this workspace to your Imbue Cloud account before inviting agents into it.",
        details: expect.stringContaining("not associated with a signed-in account"),
      },
      remedies: ["open_account_settings"],
      isBugReportOffered: false,
    });

    body = { error: "The workspace is published, but its share is not set up", reason: "SHARE_NOT_SET_UP" };
    status = 502;
    await model.inviteVisitingAgent(model.wholeService);
    const unset = model.visitingAgentInviteState;
    expect(unset.state === "refused" ? unset.failure.remedies : null).toEqual([
      "restart_sharing",
    ]);

    body = { error: "agent-access in agent-x is broken: boom" };
    await model.inviteVisitingAgent(model.wholeService);
    const unexplained = model.visitingAgentInviteState;
    expect(unexplained.state === "refused" ? unexplained.failure : null).toMatchObject({
      error: {
        message: "Couldn't create the invitation. Try again. If this persists, report a bug.",
      },
      isBugReportOffered: true,
    });
  });

  it("revokes an agent and drops it from the list, or keeps it with the refusal", async () => {
    const kept = agentEntry({ agent_id: "va-" + "2".repeat(32), name: "Ada" });
    const gone = agentEntry({ agent_id: "va-" + "3".repeat(32), name: "Bo" });
    const { model, requests } = agentsPanel((url, init) => {
      if (url.endsWith(AGENTS_SUFFIX))
        return okResult({ agents: [agentEntry(), kept, gone] });
      if (init?.method === "DELETE" && url.endsWith(kept.agent_id))
        return { ok: false, status: 502, body: { error: "Could not run agent-access" } };
      if (init?.method === "DELETE" && url.endsWith(gone.agent_id))
        return { ok: false, status: 404, body: { error: "no agent", reason: "AGENT_GONE" } };
      return okResult({ revoked: agentEntry().agent_id });
    });
    await model.ensureVisitingAgentsLoaded();

    await model.revokeVisitingAgent(agentEntry().agent_id);
    expect(model.visitingAgentList.map((agent) => agent.name)).toEqual(["Ada", "Bo"]);
    expect(
      requests.find((request) => request.method === "DELETE")?.url,
    ).toContain(`/agents/${agentEntry().agent_id}`);

    // An agent the workspace no longer knows has no access left: that is the revoke done.
    await model.revokeVisitingAgent(gone.agent_id);
    expect(model.visitingAgentList.map((agent) => agent.name)).toEqual(["Ada"]);
    expect(model.visitingAgentRevokeFailure).toBeNull();

    await model.revokeVisitingAgent(kept.agent_id);
    expect(model.visitingAgentList.map((agent) => agent.name)).toEqual(["Ada"]);
    expect(model.visitingAgentRevokeFailure?.error).toEqual({
      message: "Couldn't remove this agent's access. Try again. If this persists, report a bug.",
      details: expect.stringContaining("Could not run agent-access"),
    });
  });

  const ALL_OPERATIONS = ["grants.apps.write", "invites.read", "invites.cancel"];

  function waitingInvite(
    overrides: Partial<VisitingAgentPendingInvite> = {},
  ): VisitingAgentPendingInvite {
    return {
      invite_id: "vi-" + "1".repeat(32),
      scope: ["web"],
      granter: "user:owner",
      name_hint: "",
      created_at: "2026-10-15T18:00:00+00:00",
      expires_at: "2026-10-16T18:00:00+00:00",
      grant_expires_at: null,
      ...overrides,
    };
  }

  it("offers what the workspace names in its list of agents, and nothing more from one that names nothing", async () => {
    const older = agentsPanel();
    await older.model.ensureVisitingAgentsLoaded();
    expect(older.model.canEditVisitingAgentApps).toBe(false);
    expect(older.model.isPendingVisitingAgentInvitesListed).toBe(false);
    expect(older.model.canCancelVisitingAgentInvites).toBe(false);
    expect(
      older.requests.filter((request) => request.url.endsWith(INVITES_SUFFIX)),
    ).toEqual([]);

    const newer = agentsPanel((url) =>
      url.endsWith(AGENTS_SUFFIX)
        ? okResult({ agents: [], operations: [...ALL_OPERATIONS, "a.later.one"] })
        : okResult({ invites: [waitingInvite()] }),
    );
    await newer.model.ensureVisitingAgentsLoaded();
    await settle();
    expect(newer.model.canEditVisitingAgentApps).toBe(true);
    expect(newer.model.canCancelVisitingAgentInvites).toBe(true);
    // The invitations not used yet are read as soon as the workspace says it lists them.
    expect(newer.model.pendingVisitingAgentInvites).toEqual([waitingInvite()]);
  });

  it("changes an agent's apps in place, and drops an agent whose last app went", async () => {
    const named = agentEntry({ agent_id: "va-" + "2".repeat(32), name: "Ada", scope: ["web"] });
    const { model, requests } = agentsPanel((url, init) => {
      if (url.endsWith(AGENTS_SUFFIX))
        return okResult({ agents: [agentEntry(), named], operations: ALL_OPERATIONS });
      if (url.endsWith(INVITES_SUFFIX)) return okResult({ invites: [] });
      const change = JSON.parse(String(init?.body)) as { add_apps: string[]; remove_apps: string[] };
      return change.remove_apps.length > 0
        ? okResult({ agent: null, revoked: named.agent_id })
        : okResult({ agent: { ...named, scope: ["docs", "web"] }, revoked: null });
    });
    await model.ensureVisitingAgentsLoaded();
    expect(model.appsAddableToVisitingAgent(named)).toEqual(["docs"]);
    expect(model.appsAddableToVisitingAgent(agentEntry())).toEqual([]);

    await model.editVisitingAgentApps(named.agent_id, { addApps: ["docs"], removeApps: [] });

    const sent = requests.find((request) => request.method === "PATCH");
    expect(sent?.url).toContain(`/agents/${named.agent_id}`);
    expect(model.visitingAgentList.map((agent) => agent.scope)).toEqual(["workspace", ["docs", "web"]]);
    expect(model.isEditingVisitingAgent(named.agent_id)).toBe(false);
    expect(model.visitingAgentEditFailure).toBeNull();

    await model.editVisitingAgentApps(named.agent_id, { addApps: [], removeApps: ["docs", "web"] });
    expect(model.visitingAgentList.map((agent) => agent.name)).toEqual(["Josh Claude"]);
  });

  it("drops an agent the workspace no longer knows, and says a refused change and reads the agents again", async () => {
    const gone = agentEntry({ agent_id: "va-" + "3".repeat(32), name: "Bo", scope: ["web"] });
    const refused = agentEntry({ agent_id: "va-" + "4".repeat(32), name: "Cy", scope: ["web"] });
    const { model, requests } = agentsPanel((url, init) => {
      if (url.endsWith(AGENTS_SUFFIX)) return okResult({ agents: [gone, refused], operations: ALL_OPERATIONS });
      if (url.endsWith(INVITES_SUFFIX)) return okResult({ invites: [] });
      if (init?.method === "PATCH" && url.endsWith(gone.agent_id))
        return { ok: false, status: 404, body: { error: "no agent", reason: "AGENT_GONE" } };
      return {
        ok: false,
        status: 409,
        body: { error: "agent has access to the whole workspace", reason: "AGENT_EDIT_REFUSED" },
      };
    });
    await model.ensureVisitingAgentsLoaded();

    await model.editVisitingAgentApps(gone.agent_id, { addApps: [], removeApps: ["web"] });
    expect(model.visitingAgentList.map((agent) => agent.name)).toEqual(["Cy"]);
    expect(model.visitingAgentEditFailure).toBeNull();

    const listReadsBefore = requests.filter((request) => request.url.endsWith(AGENTS_SUFFIX)).length;
    await model.editVisitingAgentApps(refused.agent_id, { addApps: ["docs"], removeApps: [] });
    await settle();
    expect(model.visitingAgentEditFailure?.error).toEqual({
      message:
        "The workspace didn't accept this change to the agent's access. " +
        "Its access may have changed since this page was loaded.",
      details: expect.stringContaining("whole workspace"),
    });
    expect(requests.filter((request) => request.url.endsWith(AGENTS_SUFFIX))).toHaveLength(listReadsBefore + 1);
  });

  it("sends an agent one write at a time: a removal asked for during a change, or a change during a removal, is not sent", async () => {
    const changing = agentEntry({ agent_id: "va-" + "5".repeat(32), name: "Di", scope: ["web"] });
    const leaving = agentEntry({ agent_id: "va-" + "6".repeat(32), name: "Ed", scope: ["web"] });
    const writes: Record<string, Deferred> = { PATCH: deferred(), DELETE: deferred() };
    const { model, requests } = agentsPanel((url, init) => {
      if (url.endsWith(AGENTS_SUFFIX)) return okResult({ agents: [changing, leaving], operations: ALL_OPERATIONS });
      if (url.endsWith(INVITES_SUFFIX)) return okResult({ invites: [] });
      return writes[init?.method ?? ""].promise;
    });
    await model.ensureVisitingAgentsLoaded();

    const change = model.editVisitingAgentApps(changing.agent_id, { addApps: ["docs"], removeApps: [] });
    const removal = model.revokeVisitingAgent(leaving.agent_id);
    expect(model.isVisitingAgentBusy(changing.agent_id)).toBe(true);
    expect(model.isVisitingAgentBusy(leaving.agent_id)).toBe(true);

    await model.revokeVisitingAgent(changing.agent_id);
    await model.editVisitingAgentApps(leaving.agent_id, { addApps: [], removeApps: ["web"] });
    await settle();

    const sent = (): string[] =>
      requests.filter((request) => request.method !== "GET").map((request) => `${request.method} ${request.url.slice(-35)}`);
    expect(sent()).toEqual([`PATCH ${changing.agent_id}`, `DELETE ${leaving.agent_id}`]);

    writes.PATCH.resolve(okResult({ agent: { ...changing, scope: ["docs", "web"] }, revoked: null }));
    writes.DELETE.resolve(okResult({ revoked: leaving.agent_id }));
    await Promise.all([change, removal]);
    expect(model.isVisitingAgentBusy(changing.agent_id)).toBe(false);
    expect(model.visitingAgentList.map((agent) => agent.scope)).toEqual([["docs", "web"]]);
    // With the change landed, the agent's controls answer again.
    await model.revokeVisitingAgent(changing.agent_id);
    expect(sent()).toHaveLength(3);
  });

  it("cancels an invitation and drops it, with the minted code it was for, or keeps it with the refusal", async () => {
    const minted = waitingInvite();
    const kept = waitingInvite({ invite_id: "vi-" + "2".repeat(32) });
    const used = waitingInvite({ invite_id: "vi-" + "3".repeat(32) });
    const { model, requests } = agentsPanel((url, init) => {
      if (url.endsWith(AGENTS_SUFFIX)) return okResult({ agents: [], operations: ALL_OPERATIONS });
      if (init?.method === "POST")
        return okResult({
          invite_id: minted.invite_id,
          code: "7K3M-QX9A-2PFH",
          expires_at: minted.expires_at,
          scope: ["web"],
          auth_origin: "https://auth-x.alpha.example.com",
          instructions: "Join with 7K3M-QX9A-2PFH",
        });
      if (init?.method === "DELETE" && url.endsWith(kept.invite_id))
        return { ok: false, status: 502, body: { error: "Could not run agent-access" } };
      if (init?.method === "DELETE" && url.endsWith(used.invite_id))
        return { ok: false, status: 404, body: { error: "no invite is waiting", reason: "AGENT_INVITE_GONE" } };
      if (init?.method === "DELETE") return okResult({ cancelled: minted.invite_id });
      return okResult({ invites: [minted, kept, used] });
    });
    await model.ensureVisitingAgentsLoaded();
    await model.inviteVisitingAgent("web");
    await settle();
    expect(model.visitingAgentInviteState.state).toBe("minted");
    expect(model.pendingVisitingAgentInvites).toHaveLength(3);

    // An invitation that was used or has expired joins nobody: that is the cancel done.
    await model.cancelVisitingAgentInvite(used.invite_id);
    expect(model.pendingVisitingAgentInvites.map((invite) => invite.invite_id)).toEqual([
      minted.invite_id,
      kept.invite_id,
    ]);
    expect(model.visitingAgentInviteState.state).toBe("minted");

    await model.cancelVisitingAgentInvite(minted.invite_id);
    expect(requests.filter((request) => request.method === "DELETE").map((request) => request.url)).toEqual([
      expect.stringContaining(`/agents/invites/${used.invite_id}`),
      expect.stringContaining(`/agents/invites/${minted.invite_id}`),
    ]);
    expect(model.pendingVisitingAgentInvites.map((invite) => invite.invite_id)).toEqual([kept.invite_id]);
    // The code on screen was the cancelled invitation's, so it is put away.
    expect(model.visitingAgentInviteState).toEqual({ state: "idle" });

    await model.cancelVisitingAgentInvite(kept.invite_id);
    expect(model.pendingVisitingAgentInvites.map((invite) => invite.invite_id)).toEqual([kept.invite_id]);
    expect(model.visitingAgentInviteCancelFailure?.error).toEqual({
      message: "Couldn't cancel this invitation. Try again. If this persists, report a bug.",
      details: expect.stringContaining("Could not run agent-access"),
    });
  });

  it("says the invitations not used yet could not be read, and reads them again with the agents", async () => {
    let isBroken = true;
    const { model } = agentsPanel((url) => {
      if (url.endsWith(AGENTS_SUFFIX)) return okResult({ agents: [], operations: ALL_OPERATIONS });
      return isBroken
        ? { ok: false, status: 502, body: { error: "Could not run agent-access" } }
        : okResult({ invites: [waitingInvite()] });
    });
    await model.ensureVisitingAgentsLoaded();
    await settle();
    expect(model.pendingVisitingAgentInvitesFailure?.error.message).toBe(
      "Couldn't load the invitations that haven't been used yet. Try again. If this persists, report a bug.",
    );
    expect(model.pendingVisitingAgentInvitesFailure?.remedies).toEqual(["reload_visiting_agents"]);

    isBroken = false;
    await model.reloadVisitingAgents();
    await settle();
    expect(model.pendingVisitingAgentInvitesFailure).toBeNull();
    expect(model.pendingVisitingAgentInvites).toEqual([waitingInvite()]);
  });
});

describe("a sharing failure on a workspace this app is too old for", () => {
  it("says the workspace needs a newer Imbue Studio, whatever was asked of it, and offers the app's update and no retry", () => {
    for (const operation of ["load", "save", "publish", "agents_load"] as const) {
      const failure = shareFailureFrom(
        operation,
        {
          status: 409,
          body: {
            error: NEWER_WORKSPACE_SENTENCE,
            code: "NEWER_WORKSPACE",
            remedy: "UPDATE_APP",
            reason: "NEWER_WORKSPACE",
          },
        },
        { isWorkspaceStopped: false },
      );

      expect(failure.error.message).toBe(NEWER_WORKSPACE_SENTENCE);
      expect(failure.remedies).toEqual(["UPDATE_APP"]);
      expect(failure.isBugReportOffered).toBe(false);
    }
  });
});

describe("a sharing failure of a window whose login with the app has lapsed", () => {
  const OPERATIONS = ["load", "save", "invite", "publish"] as const;

  it("says so whatever was asked, and offers the restart that reconnects the window and no retry", () => {
    for (const operation of OPERATIONS) {
      const failure = shareFailureFrom(
        operation,
        {
          status: 401,
          body: { error: "Not authenticated" },
          answeredBy: "backend",
        },
        { isWorkspaceStopped: false },
      );

      expect(failure.error.message).toBe(WINDOW_LOGIN_LAPSED_SENTENCE);
      expect(failure.remedies).toEqual(["RESTART_APP"]);
      expect(failure.isBugReportOffered).toBe(false);
    }
  });

  it("leaves a 401 of the connector's, which is the account's session, to its own sentence", () => {
    for (const operation of OPERATIONS) {
      const failure = shareFailureFrom(
        operation,
        {
          status: 401,
          body: { detail: "Invalid token" },
          answeredBy: "upstream",
        },
        { isWorkspaceStopped: false },
      );

      expect(failure.error.message).not.toBe(WINDOW_LOGIN_LAPSED_SENTENCE);
      expect(failure.remedies).not.toContain("RESTART_APP");
    }
  });
});

describe("SharePanelModel on a workspace that serves the sharing routes", () => {
  const HOST = "host-" + "a".repeat(32);
  const WORKSPACE = "agent-" + "b".repeat(32);
  const SHELL = `/ui/api/passthrough/workspace/${WORKSPACE}/system_interface`;
  const CONNECTOR = "/ui/api/passthrough/connector/user-owner";

  it("tells the operations who shares the workspace, what it is called and where its shell is entered", async () => {
    const sent: { line: string; body: unknown }[] = [];
    const model = new SharePanelModel(
      sharePanelOptions({
        agentId: WORKSPACE,
        ownerAccountId: "user-owner",
        workspaceName: "Alpha",
        platform: platformOverFetch(async (path, init) => {
          const line = `${init?.method ?? "GET"} ${path}`;
          sent.push({
            line,
            body: typeof init?.body === "string" ? JSON.parse(init.body) : null,
          });
          if (line === `GET ${SHELL}/api/workspace/status`)
            return sharingStatus();
          if (line === `GET ${SHELL}/api/workspace/sharing`)
            return forwardedResponse({
              is_shared: true,
              grants: grantsDocument({ emails: ["friend@example.com"] }),
              grants_error: "",
              shareable_apps: [
                { name: "notes", label: "notes-r4nd", display_name: "Notes", is_system: true },
                { name: "web", label: "web-r4nd", display_name: "Web", is_system: false },
                { name: "system_interface", label: "shell-r4nd", display_name: "", is_system: true },
              ],
            });
          if (line === `PUT ${CONNECTOR}/shares/${HOST}/grants`)
            return grantsPushed();
          return forwardedResponse({ detail: "not found" }, 404);
        }),
      }),
    );

    await model.load();
    await settle();

    expect(model.loadStatus).toBe("ready");
    expect(model.isPublished).toBe(true);
    expect(grantValues(model)).toEqual(["friend@example.com"]);
    expect(model.targetUrl("web")).toBe("https://web-r4nd.m.relay.example/");
    // The targets are the workspace's own list: an app the options named and
    // the workspace no longer has is gone, and the shell is no app of its own.
    expect(model.appTargets).toEqual(["web"]);
    expect(model.systemTargets).toEqual(["notes"]);
    expect(model.targetDisplayName("notes")).toBe("Notes");
    const push = sent.find(
      (request) => request.line === `PUT ${CONNECTOR}/shares/${HOST}/grants`,
    );
    expect(push?.body).toMatchObject({
      workspace_name: "Alpha",
      targets: {
        system_interface: { label: "shell-r4nd", display_name: "Alpha" },
        web: { label: "web-r4nd", display_name: "Web" },
        notes: { label: "notes-r4nd", display_name: "Notes" },
      },
    });
    // The backend's own handler is not asked for a workspace that serves the route. Readiness and the kept link
    // are the backend's for every workspace, so the check of the already-shared link and the panel's open may ask
    // them.
    expect(
      sent.some(
        (request) =>
          request.line.includes("/api/v1/workspace-sharing/") &&
          !request.line.endsWith("/readiness") &&
          !request.line.endsWith(SAVED_SHARE_LINK_SUFFIX),
      ),
    ).toBe(false);
  });

  it("keeps the targets the options named for a workspace whose sharing answer lists no apps", async () => {
    const model = new SharePanelModel(
      sharePanelOptions({
        agentId: WORKSPACE,
        ownerAccountId: "user-owner",
        platform: platformOverFetch(async (path, init) => {
          const line = `${init?.method ?? "GET"} ${path}`;
          if (line === `GET ${SHELL}/api/workspace/status`)
            return sharingStatus();
          if (line === `GET ${SHELL}/api/workspace/sharing`)
            return forwardedResponse({
              is_shared: false,
              grants: grantsDocument({}, { web: grantList({ emails: ["dev@example.com"] }) }),
              grants_error: "",
            });
          return forwardedResponse({ detail: "not found" }, 404);
        }),
      }),
    );

    await model.load();
    await settle();

    expect(model.loadStatus).toBe("ready");
    expect(model.appTargets).toEqual(["web", "docs"]);
    expect(grantValues(model, "web")).toEqual(["dev@example.com"]);
  });

  it("takes an entry Imbue Cloud refused back out of a workspace that had already stored it", async () => {
    const refusal = {
      scope: "workspace",
      kind: "email_domain",
      value: "example.com",
      message:
        "example.com cannot be granted permissions because it is a public email provider.",
    };
    // A workspace that refuses a save built on another revision of its
    // grants, and a connector that refuses a domain this client's own rules
    // let through, once it is pushed.
    let stored = grantsDocument({ emails: ["friend@example.com"] });
    let revisionCount = 1;
    const model = new SharePanelModel(
      sharePanelOptions({
        agentId: WORKSPACE,
        ownerAccountId: "user-owner",
        platform: platformOverFetch(async (path, init) => {
          const line = `${init?.method ?? "GET"} ${path}`;
          const body =
            typeof init?.body === "string"
              ? (JSON.parse(init.body) as {
                  grants: SharingGrantsDocument;
                  expected_revision?: string;
                  workspace: SharingGrantList;
                })
              : null;
          if (line === `GET ${SHELL}/api/workspace/status`)
            return sharingStatus();
          if (line === `GET ${SHELL}/api/workspace/sharing`)
            return forwardedResponse({
              is_shared: true,
              grants: stored,
              grants_error: "",
              grants_revision: `rev-${revisionCount}`,
            });
          if (line === `PUT ${SHELL}/api/workspace/sharing/grants` && body) {
            if (
              body.expected_revision !== undefined &&
              body.expected_revision !== `rev-${revisionCount}`
            )
              return forwardedResponse(
                {
                  detail: "The grants changed after they were read.",
                  code: "GRANTS_MOVED",
                  grants: stored,
                  grants_revision: `rev-${revisionCount}`,
                },
                409,
              );
            stored = body.grants;
            revisionCount += 1;
            return forwardedResponse({
              grants: stored,
              grants_revision: `rev-${revisionCount}`,
            });
          }
          if (line === `PUT ${CONNECTOR}/shares/${HOST}/grants` && body)
            return body.workspace.email_domains.includes("example.com")
              ? connectorRefusalResponse("grants_refused", {
                  refusals: [refusal],
                })
              : grantsPushed();
          return forwardedResponse({ detail: "not found" }, 404);
        }),
      }),
    );
    await model.load();
    await settle();

    model.addGrant(WHOLE, "email_domain", "example.com");
    await settle();

    expect(stored).toEqual(grantsDocument({ emails: ["friend@example.com"] }));
    const refused = model
      .grantsFor(WHOLE)
      .find((grant) => grant.grantee.value === "example.com");
    if (refused === undefined)
      throw new Error("the panel lists no row for the refused domain");
    expect(failureMessageOf(refused)).toBe(refusal.message);
  });
});
