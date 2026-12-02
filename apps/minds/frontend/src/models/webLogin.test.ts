import { describe, expect, it, vi } from "vitest";
import { jsonResponse, platformOverFetch } from "../testing";
import { POLL_INTERVAL_MS, WebLoginModel, consumeWebLoginParams } from "./webLogin";

/** A model whose start request stays pending until the test settles it, so
 * dismiss() can be interleaved with the in-flight request. */
function makeModelWithDeferredStart(): {
  model: WebLoginModel;
  resolve: (response: Response) => void;
  reject: (reason: Error) => void;
} {
  const settlers = {
    resolve: (_response: Response) => {},
    reject: (_reason: Error) => {},
  };
  const model = new WebLoginModel(
    platformOverFetch(() =>
      new Promise<Response>((resolve, reject) => {
        settlers.resolve = resolve;
        settlers.reject = reject;
      })),
    () => {},
  );
  return { model, resolve: (r) => settlers.resolve(r), reject: (e) => settlers.reject(e) };
}

/** A model whose status polls answer from a scripted sequence of flow states,
 * so a test can walk one sign-in from waiting through to done and count the
 * raises it asked for along the way. */
function makeModelWithStatusScript(states: readonly string[]): {
  model: WebLoginModel;
  raiseCount: () => number;
} {
  const remaining = [...states];
  let raises = 0;
  const model = new WebLoginModel(
    platformOverFetch((input) =>
      Promise.resolve(
        String(input).includes("/web-login/start")
          ? jsonResponse({ flow_id: "flow-1" })
          : jsonResponse({ state: remaining.shift() ?? "waiting" }),
      )),
    () => {},
    () => {
      raises += 1;
    },
  );
  return { model, raiseCount: () => raises };
}

describe("WebLoginModel", () => {
  it("stays dismissed when the start request resolves after the user cancelled", async () => {
    const { model, resolve } = makeModelWithDeferredStart();
    const startPromise = model.start("sign in to continue");
    expect(model.state).toBe("starting");

    model.dismiss();
    expect(model.isOpen).toBe(false);

    resolve(jsonResponse({ flow_id: "flow-1" }));
    await startPromise;

    expect(model.state).toBe("idle");
    expect(model.isOpen).toBe(false);
  });

  it("stays dismissed when the start request fails after the user cancelled", async () => {
    const { model, reject } = makeModelWithDeferredStart();
    const startPromise = model.start();
    expect(model.state).toBe("starting");

    model.dismiss();

    reject(new Error("network down"));
    await startPromise;

    expect(model.state).toBe("idle");
    expect(model.error).toBeNull();
  });

  it("says it couldn't start the sign-in, without naming a cause, when the answer is unusable or missing", async () => {
    const crashed = makeModelWithDeferredStart();
    const crashedStart = crashed.model.start();
    crashed.resolve(new Response("Internal Server Error", { status: 500 }));
    await crashedStart;

    const unanswered = makeModelWithDeferredStart();
    const unansweredStart = unanswered.model.start();
    unanswered.reject(new TypeError("Failed to fetch"));
    await unansweredStart;

    const sentence =
      "Imbue Studio couldn't start the sign-in. Try again. If this persists, report a bug.";
    expect(crashed.model.state).toBe("error");
    expect(crashed.model.error).toEqual({
      message: sentence,
      details: "HTTP 500\nInternal Server Error",
    });
    expect(unanswered.model.error?.message).toBe(sentence);
    expect(unanswered.model.error?.details).toContain("Failed to fetch");
  });

  it("keeps the start route's own refusal behind See details, under the same sentence", async () => {
    const refused = makeModelWithDeferredStart();
    const refusedStart = refused.model.start();
    refused.resolve(jsonResponse({ status: "ERROR", error: "imbue_cloud_cli is not configured" }, 503));
    await refusedStart;

    expect(refused.model.state).toBe("error");
    expect(refused.model.error?.message).toBe(
      "Imbue Studio couldn't start the sign-in. Try again. If this persists, report a bug.",
    );
    expect(refused.model.error?.details).toContain("HTTP 503");
    expect(refused.model.error?.details).toContain("imbue_cloud_cli is not configured");
  });

  it("moves to waiting when the start request succeeds without a dismiss", async () => {
    const { model, resolve } = makeModelWithDeferredStart();
    const startPromise = model.start();

    resolve(jsonResponse({ flow_id: "flow-1" }));
    await startPromise;

    expect(model.state).toBe("waiting");
    // Silence the poll timer the successful start scheduled.
    model.dismiss();
  });

  it("brings the app to the front once the sign-in lands, and only once", async () => {
    vi.useFakeTimers();
    try {
      const { model, raiseCount } = makeModelWithStatusScript(["running", "finishing", "finishing", "done"]);
      await model.start();
      // Signing in happens in the browser; nothing to come back to yet.
      expect(raiseCount()).toBe(0);

      await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS);
      expect(model.state).toBe("waiting");
      expect(raiseCount()).toBe(0);

      await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS);
      expect(model.state).toBe("finishing");
      expect(raiseCount()).toBe(1);

      // The poller keeps running while the account is mirrored; a raise per
      // tick would take focus back off the user every second.
      await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS);
      expect(model.state).toBe("finishing");
      expect(raiseCount()).toBe(1);

      await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS);
      expect(model.state).toBe("done");
      expect(raiseCount()).toBe(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it("brings the app to the front for a sign-in that never reported finishing", async () => {
    // A mirror fast enough that the poll straight after it reads "done".
    vi.useFakeTimers();
    try {
      const { model, raiseCount } = makeModelWithStatusScript(["done"]);
      await model.start();

      await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS);

      expect(model.state).toBe("done");
      expect(raiseCount()).toBe(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it("raises again for a second sign-in", async () => {
    // The guard is per flow: adding an account after the first one still
    // hands focus back.
    vi.useFakeTimers();
    try {
      const { model, raiseCount } = makeModelWithStatusScript(["done", "done"]);
      await model.start();
      await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS);
      expect(raiseCount()).toBe(1);

      model.dismiss();
      await model.start();
      await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS);

      expect(raiseCount()).toBe(2);
    } finally {
      vi.useRealTimers();
    }
  });

  it("brings the app to the front when the account lands before any poll does", async () => {
    // What re-picking a recently used account looks like: the accounts channel
    // carries it, the surface waiting on it dismisses the flow, and the poller
    // dies before it ever reads "finishing".
    vi.useFakeTimers();
    try {
      const { model, raiseCount } = makeModelWithStatusScript(["running"]);
      await model.start();
      expect(raiseCount()).toBe(0);

      model.noteSignedIn();
      model.dismiss();

      expect(raiseCount()).toBe(1);
      // The poll is dead, so nothing raises a second time.
      await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS * 3);
      expect(raiseCount()).toBe(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it("does not raise twice when the poll already saw the sign-in land", async () => {
    vi.useFakeTimers();
    try {
      const { model, raiseCount } = makeModelWithStatusScript(["finishing"]);
      await model.start();
      await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS);
      expect(raiseCount()).toBe(1);

      model.noteSignedIn();

      expect(raiseCount()).toBe(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it("ignores a signed-in note with no flow in flight", () => {
    // An account arriving on the channel for any other reason -- a second
    // window signing in, a startup frame -- must not pull focus.
    const { model, raiseCount } = makeModelWithStatusScript([]);

    model.noteSignedIn();

    expect(model.state).toBe("idle");
    expect(raiseCount()).toBe(0);
  });

  it("closes on sign-in instead of confirming it when asked to", async () => {
    // Settings' Accounts tab shows the new account itself, so "You're signed in" on
    // top of it would only be one more thing to dismiss.
    vi.useFakeTimers();
    try {
      const { model, raiseCount } = makeModelWithStatusScript(["done"]);
      await model.start("", { isClosedOnSignIn: true });

      await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS);

      expect(model.state).toBe("idle");
      expect(model.isOpen).toBe(false);
      expect(raiseCount()).toBe(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it("keeps closing on sign-in across a retry", async () => {
    vi.useFakeTimers();
    try {
      const { model } = makeModelWithStatusScript(["error", "done"]);
      await model.start("", { isClosedOnSignIn: true });
      await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS);
      expect(model.state).toBe("error");

      await model.retry();
      await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS);

      expect(model.state).toBe("idle");
    } finally {
      vi.useRealTimers();
    }
  });

  it("does not bring the app to the front when the sign-in fails", async () => {
    vi.useFakeTimers();
    try {
      const { model, raiseCount } = makeModelWithStatusScript(["error"]);
      await model.start();

      await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS);

      expect(model.state).toBe("error");
      expect(raiseCount()).toBe(0);
    } finally {
      vi.useRealTimers();
    }
  });
});

describe("WebLoginModel a failed sign-in", () => {
  /** A model whose flow starts and then reports `failure` as its status. */
  async function failedWith(failure: Record<string, unknown>): Promise<WebLoginModel> {
    const model = new WebLoginModel(
      platformOverFetch((input) =>
        Promise.resolve(
          String(input).includes("/web-login/start")
            ? jsonResponse({ flow_id: "flow-1" })
            : jsonResponse({ state: "error", ...failure }),
        )),
      () => {},
      () => {},
    );
    await model.start();
    await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS);
    return model;
  }

  it("shows the flow's sentence with what lay under it behind See details, with no Try again when signing in again can't help", async () => {
    vi.useFakeTimers();
    try {
      const sentence =
        "Imbue signed you in, but Imbue Studio couldn't save the sign-in on this computer. " +
        "Report a bug so we can look into it.";
      const model = await failedWith({
        error: sentence,
        error_details: "Signed in as a@example.com, but recording the account on this computer failed",
        is_retry_offered: false,
      });

      expect(model.state).toBe("error");
      expect(model.error).toEqual({
        message: sentence,
        details: "Signed in as a@example.com, but recording the account on this computer failed",
      });
      expect(model.isRetryOffered).toBe(false);
    } finally {
      vi.useRealTimers();
    }
  });

  it("offers Try again for a failure that signing in again can fix", async () => {
    vi.useFakeTimers();
    try {
      const model = await failedWith({
        error: "The sign-in timed out before your browser finished. Click Try again.",
        error_details: "auth login: TIMED_OUT",
        is_retry_offered: true,
      });

      expect(model.state).toBe("error");
      expect(model.isRetryOffered).toBe(true);
    } finally {
      vi.useRealTimers();
    }
  });
});

describe("WebLoginModel's landed account", () => {
  it("keeps the user id, email and workspace count the poll reports, and clears them for the next flow", async () => {
    vi.useFakeTimers();
    try {
      const bodies = [
        { state: "waiting", active_workspace_count: null },
        { state: "done", user_id: "user-9", email: "nine@example.com", active_workspace_count: 3 },
        { state: "waiting" },
      ];
      const model = new WebLoginModel(
        platformOverFetch((input) =>
          Promise.resolve(
            String(input).includes("/web-login/start") ? jsonResponse({ flow_id: "flow-1" }) : jsonResponse(bodies.shift()),
          )),
        () => {},
        () => {},
      );
      await model.start();
      await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS);
      expect([model.state, model.userId, model.email, model.activeWorkspaceCount]).toEqual(["waiting", "", "", null]);
      await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS);
      expect([model.state, model.userId, model.email, model.activeWorkspaceCount]).toEqual([
        "done",
        "user-9",
        "nine@example.com",
        3,
      ]);

      model.dismiss();
      await model.start();
      expect([model.userId, model.email, model.activeWorkspaceCount]).toEqual(["", "", null]);
    } finally {
      vi.useRealTimers();
    }
  });
});

describe("WebLoginModel.start joining a waiting sign-in", () => {
  function makeModel(startBody: object): { model: WebLoginModel; openedUrls: string[] } {
    const openedUrls: string[] = [];
    const model = new WebLoginModel(
      platformOverFetch((input) =>
        Promise.resolve(
          String(input).includes("/web-login/start") ? jsonResponse(startBody) : jsonResponse({ state: "waiting" }),
        )),
      () => {},
      () => {},
      (url) => openedUrls.push(url),
    );
    return { model, openedUrls };
  }

  it("opens the waiting sign-in's page in the browser again", async () => {
    const { model, openedUrls } = makeModel({
      flow_id: "flow-1",
      is_already_running: true,
      login_url: "https://accounts.example.com/login?next=x",
    });

    await model.start();

    expect(model.state).toBe("waiting");
    expect(openedUrls).toEqual(["https://accounts.example.com/login?next=x"]);
  });

  it("leaves opening the browser to the new sign-in itself", async () => {
    const { model, openedUrls } = makeModel({ flow_id: "flow-2" });

    await model.start();

    expect(openedUrls).toEqual([]);
  });
});

describe("consumeWebLoginParams", () => {
  it("returns the message and strips both params when the sign-in is requested", () => {
    const params = new URLSearchParams("web-login=1&web-login-message=please%20sign%20in&keep=me");

    const message = consumeWebLoginParams(params);

    expect(message).toBe("please sign in");
    expect(params.get("web-login")).toBeNull();
    expect(params.get("web-login-message")).toBeNull();
    expect(params.get("keep")).toBe("me");
  });

  it("returns an empty message when the request carries none", () => {
    const params = new URLSearchParams("web-login=1");

    expect(consumeWebLoginParams(params)).toBe("");
  });

  it("returns null and leaves params alone when no sign-in is requested", () => {
    const params = new URLSearchParams("foo=bar");

    expect(consumeWebLoginParams(params)).toBeNull();
    expect(params.get("foo")).toBe("bar");
  });

  it("treats other web-login values as no request", () => {
    expect(consumeWebLoginParams(new URLSearchParams("web-login=0"))).toBeNull();
  });
});
