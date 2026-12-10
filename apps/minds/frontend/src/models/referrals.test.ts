// An account's referrals: reading them, ending the new-referrals notice, asking
// for more, and when the titlebar reads them again.

import { describe, expect, it } from "vitest";
import type { MyReferrals } from "../platform/connector/referrals";
import {
  connectorPassthroughUrl,
  forwardedResponse,
  platformOverFetch,
} from "../testing";
import { REFERRALS_REFRESH_MS, ReferralsModel } from "./referrals";

const ACCOUNT_ID = "user-1";
const REFERRALS_URL = connectorPassthroughUrl(ACCOUNT_ID, "/accounts/me/referrals");
const SEEN_URL = connectorPassthroughUrl(
  ACCOUNT_ID,
  "/accounts/me/referrals/seen",
);
const REQUEST_URL = connectorPassthroughUrl(
  ACCOUNT_ID,
  "/accounts/me/referrals/requests",
);

function referrals(overrides: Partial<MyReferrals> = {}): MyReferrals {
  return {
    link_url: "https://accounts.example.com/join/tok",
    remaining_referrals: 5,
    used_referrals: 0,
    has_unseen_referrals: true,
    requested_at: null,
    paused_message: null,
    ...overrides,
  };
}

/** A model over a connector that answers each path from `answers`, recording every request. */
function modelOver(
  answers: Record<string, () => Response>,
  now: () => number = () => 0,
): { model: ReferralsModel; requested: string[] } {
  const requested: string[] = [];
  const platform = platformOverFetch(async (path: string) => {
    requested.push(path);
    const answer = answers[path];
    return answer === undefined
      ? new Response("{}", { status: 404 })
      : answer();
  });
  return {
    model: new ReferralsModel(
      () => platform,
      () => {},
      now,
      () => {},
    ),
    requested,
  };
}

describe("ReferralsModel", () => {
  it("opening the section reads the invites and ends an unseen notice", async () => {
    const { model, requested } = modelOver({
      [REFERRALS_URL]: () => forwardedResponse(referrals()),
      [SEEN_URL]: () =>
        forwardedResponse(referrals({ has_unseen_referrals: false })),
    });

    await model.open(ACCOUNT_ID);

    expect(requested).toEqual([REFERRALS_URL, SEEN_URL]);
    expect(model.hasUnseenReferrals(ACCOUNT_ID)).toBe(false);
    expect(model.stateFor(ACCOUNT_ID).referrals?.remaining_referrals).toBe(5);
  });

  it("opening the section leaves a seen notice alone", async () => {
    const { model, requested } = modelOver({
      [REFERRALS_URL]: () =>
        forwardedResponse(referrals({ has_unseen_referrals: false })),
    });

    await model.open(ACCOUNT_ID);

    expect(requested).toEqual([REFERRALS_URL]);
  });

  it("a failed read is remembered for the section to word", async () => {
    const { model } = modelOver({
      [REFERRALS_URL]: () => forwardedResponse({ detail: "boom" }, 500),
    });

    await model.load(ACCOUNT_ID);

    expect(model.stateFor(ACCOUNT_ID).isReadFailed).toBe(true);
    expect(model.stateFor(ACCOUNT_ID).referrals).toBeNull();
  });

  it("asking for more keeps the request the connector answers", async () => {
    const { model } = modelOver({
      [REQUEST_URL]: () =>
        forwardedResponse(
          referrals({
            link_url: null,
            remaining_referrals: 0,
            requested_at: "2026-12-04T00:00:00Z",
          }),
        ),
    });

    await model.requestMore(ACCOUNT_ID);

    expect(model.stateFor(ACCOUNT_ID).referrals?.requested_at).toBe(
      "2026-12-04T00:00:00Z",
    );
    expect(model.stateFor(ACCOUNT_ID).isRequestFailed).toBe(false);
  });

  it("sends the form's trimmed note and closes the form once the request lands", async () => {
    const bodies: unknown[] = [];
    const platform = platformOverFetch(async (path: string, init) => {
      if (path === REQUEST_URL) bodies.push(JSON.parse(String(init?.body)));
      return forwardedResponse(
        referrals({ requested_at: "2026-12-04T00:00:00Z" }),
      );
    });
    const model = new ReferralsModel(
      () => platform,
      () => {},
      () => 0,
      () => {},
    );
    model.startRequest(ACCOUNT_ID);
    model.setRequestNote(ACCOUNT_ID, "  For my design team  ");
    model.setRequestedReferrals(ACCOUNT_ID, 12);

    await model.requestMore(ACCOUNT_ID);

    expect(bodies).toEqual([
      { note: "For my design team", requested_referrals: 12 },
    ]);
    expect(model.stateFor(ACCOUNT_ID).requestedReferrals).toBe(5);
    expect(model.stateFor(ACCOUNT_ID).isComposingRequest).toBe(false);
    expect(model.stateFor(ACCOUNT_ID).requestNote).toBe("");
  });

  it("keeps the asked-for count between 1 and 100, falling back to 5 for anything unreadable", () => {
    const { model } = modelOver({});

    model.setRequestedReferrals(ACCOUNT_ID, 0);
    const low = model.stateFor(ACCOUNT_ID).requestedReferrals;
    model.setRequestedReferrals(ACCOUNT_ID, 500);
    const high = model.stateFor(ACCOUNT_ID).requestedReferrals;
    model.setRequestedReferrals(ACCOUNT_ID, Number.NaN);
    const unreadable = model.stateFor(ACCOUNT_ID).requestedReferrals;

    expect([low, high, unreadable]).toEqual([1, 100, 5]);
  });

  it("a failed request says so and keeps nothing", async () => {
    const { model } = modelOver({
      [REQUEST_URL]: () => forwardedResponse({ detail: "boom" }, 500),
    });

    await model.requestMore(ACCOUNT_ID);

    expect(model.stateFor(ACCOUNT_ID).isRequestFailed).toBe(true);
  });

  it("schedules one redraw per refresh interval, so an idle window still reads again", () => {
    const scheduled: number[] = [];
    let redraws = 0;
    const model = new ReferralsModel(
      () => platformOverFetch(async () => forwardedResponse(referrals())),
      () => {
        redraws += 1;
      },
      () => 0,
      (run, delayMs) => {
        scheduled.push(delayMs);
        run();
      },
    );

    model.ensureFresh(ACCOUNT_ID);

    expect(scheduled[0]).toBe(REFERRALS_REFRESH_MS);
    expect(REFERRALS_REFRESH_MS).toBe(60 * 1000);
    expect(redraws).toBeGreaterThan(0);
  });

  it("the titlebar reads again only once an answer is older than the refresh interval", async () => {
    let nowMs = 0;
    const { model, requested } = modelOver(
      { [REFERRALS_URL]: () => forwardedResponse(referrals()) },
      () => nowMs,
    );

    model.ensureFresh(ACCOUNT_ID);
    await Promise.resolve();
    await new Promise((resolve) => setTimeout(resolve, 0));
    nowMs = REFERRALS_REFRESH_MS - 1;
    model.ensureFresh(ACCOUNT_ID);
    nowMs = REFERRALS_REFRESH_MS;
    model.ensureFresh(ACCOUNT_ID);
    await new Promise((resolve) => setTimeout(resolve, 0));

    expect(requested).toEqual([REFERRALS_URL, REFERRALS_URL]);
  });
});
