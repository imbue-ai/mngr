import { describe, expect, it } from "vitest";
import type { RequestResult } from "./errors";
import { platformOverJson, timezoneData } from "../testing";
import {
  WorkspaceTimezoneStore,
  describeZoneWithLocalTime,
} from "./workspaceTimezone";

const AGENT = "agent-" + "7".repeat(8);
const TIMEZONE_URL = `/ui/api/workspaces/${AGENT}/timezone`;

interface Recorded {
  url: string;
  method: string;
  body: unknown;
}

function storeAnswering(
  answer: (url: string, method: string) => RequestResult,
): {
  store: WorkspaceTimezoneStore;
  requests: Recorded[];
  clock: { nowMs: number };
} {
  const requests: Recorded[] = [];
  const clock = { nowMs: 1_000_000 };
  const store = new WorkspaceTimezoneStore({
    platform: platformOverJson((url, init) => {
      const method = init?.method ?? "GET";
      requests.push({
        url,
        method,
        body:
          init?.body === undefined
            ? undefined
            : (JSON.parse(String(init.body)) as unknown),
      });
      return Promise.resolve(answer(url, method));
    }),
    redraw: () => undefined,
    nowMs: () => clock.nowMs,
  });
  return { store, requests, clock };
}

async function settled(): Promise<void> {
  await new Promise((resolve) => setTimeout(resolve, 0));
}

describe("WorkspaceTimezoneStore", () => {
  it("reads a workspace once, and again only after the read has gone stale", async () => {
    const { store, requests, clock } = storeAnswering(() => ({
      ok: true,
      status: 200,
      body: timezoneData(),
    }));

    store.refreshIfStale(AGENT);
    // A second ask while the first is in flight sends nothing.
    store.refreshIfStale(AGENT);
    await settled();
    expect(store.dataFor(AGENT)?.timezone).toBe("America/Los_Angeles");
    expect(requests.map((request) => request.url)).toEqual([TIMEZONE_URL]);

    clock.nowMs += 60_000;
    store.refreshIfStale(AGENT);
    expect(requests).toHaveLength(1);

    clock.nowMs += 10 * 60_000;
    store.refreshIfStale(AGENT);
    await settled();
    expect(requests).toHaveLength(2);
  });

  it("asks a workspace it could not read again sooner, since it is usually just starting", async () => {
    const { store, requests, clock } = storeAnswering(() => ({
      ok: true,
      status: 200,
      body: timezoneData({
        is_available: false,
        timezone: "",
        is_switch_offered: false,
      }),
    }));

    store.refreshIfStale(AGENT);
    await settled();
    clock.nowMs += 31_000;
    store.refreshIfStale(AGENT);
    await settled();

    expect(requests).toHaveLength(2);
  });

  it("keeps the last read through a failed one, but stops offering a switch from it", async () => {
    let isFailing = false;
    const { store } = storeAnswering(() =>
      isFailing
        ? {
            ok: false,
            status: 0,
            body: { error: "Could not reach the app server." },
          }
        : { ok: true, status: 200, body: timezoneData() },
    );
    await store.refresh(AGENT);
    expect(store.dataFor(AGENT)?.is_switch_offered).toBe(true);

    isFailing = true;
    await store.refresh(AGENT);

    expect(store.dataFor(AGENT)).toMatchObject({
      timezone: "America/Los_Angeles",
      is_available: false,
      is_switch_offered: false,
    });
  });

  it("sends a chosen zone, or null to follow this computer, and re-reads after the change", async () => {
    const { store, requests } = storeAnswering(() => ({
      ok: true,
      status: 200,
      body: timezoneData({
        timezone: "Europe/Paris",
        is_chosen_by_user: true,
        is_switch_offered: false,
      }),
    }));

    expect(await store.setTimezone(AGENT, "Europe/Paris")).toBe(true);
    expect(await store.setTimezone(AGENT, null)).toBe(true);

    expect(requests).toEqual([
      {
        url: `/api/v1/workspaces/${AGENT}`,
        method: "PATCH",
        body: { timezone: "Europe/Paris" },
      },
      { url: TIMEZONE_URL, method: "GET", body: undefined },
      {
        url: `/api/v1/workspaces/${AGENT}`,
        method: "PATCH",
        body: { timezone: null },
      },
      { url: TIMEZONE_URL, method: "GET", body: undefined },
    ]);
    expect(store.dataFor(AGENT)?.timezone).toBe("Europe/Paris");
  });

  it("lets only the newest read land, so a read from before a change cannot bring the old zone back", async () => {
    const pending: ((answer: RequestResult) => void)[] = [];
    const store = new WorkspaceTimezoneStore({
      platform: platformOverJson(
        () =>
          new Promise((resolve) => {
            pending.push(resolve);
          }),
      ),
      redraw: () => undefined,
    });

    const beforeChange = store.refresh(AGENT);
    const afterChange = store.refresh(AGENT);
    pending[1]({
      ok: true,
      status: 200,
      body: timezoneData({
        timezone: "America/New_York",
        is_switch_offered: false,
      }),
    });
    await afterChange;
    pending[0]({ ok: true, status: 200, body: timezoneData() });
    await beforeChange;

    expect(store.dataFor(AGENT)).toMatchObject({
      timezone: "America/New_York",
      is_switch_offered: false,
    });
    expect(store.isLoading(AGENT)).toBe(false);
  });

  it("counts as saving until the re-read after a change has answered", async () => {
    let answerRead = (): void => undefined;
    const store = new WorkspaceTimezoneStore({
      platform: platformOverJson((_url, init) =>
        init?.method === "PATCH"
          ? Promise.resolve({ ok: true, status: 200, body: {} })
          : new Promise((resolve) => {
              answerRead = () =>
                resolve({ ok: true, status: 200, body: timezoneData() });
            }),
      ),
      redraw: () => undefined,
    });

    const applied = store.setTimezone(AGENT, "Europe/Paris");
    await settled();
    expect(store.isSaving(AGENT)).toBe(true);

    answerRead();
    expect(await applied).toBe(true);
    expect(store.isSaving(AGENT)).toBe(false);
  });

  it("reports why a change failed, and clears it on the next attempt", async () => {
    let isRefusing = true;
    const { store } = storeAnswering((_url, method) =>
      method === "PATCH" && isRefusing
        ? {
            ok: false,
            status: 409,
            body: { error: "Start the workspace, then try again." },
          }
        : { ok: true, status: 200, body: timezoneData() },
    );

    expect(await store.setTimezone(AGENT, "Europe/Paris")).toBe(false);
    expect(store.saveErrorFor(AGENT)).toBe(
      "Start the workspace, then try again.",
    );
    expect(store.isSaving(AGENT)).toBe(false);

    isRefusing = false;
    expect(await store.setTimezone(AGENT, "Europe/Paris")).toBe(true);
    expect(store.saveErrorFor(AGENT)).toBe("");
  });
});

describe("describeZoneWithLocalTime", () => {
  it("names the zone with its local time, and says when the zone is unknown", () => {
    const noonUtc = new Date(Date.UTC(2026, 10, 3, 12, 0, 0));
    expect(
      describeZoneWithLocalTime("Asia/Tokyo", "Tokyo, Seoul", noonUtc),
    ).toMatch(/^Tokyo, Seoul \((9:00\sPM|21:00) now\)$/);
    expect(describeZoneWithLocalTime("", "", noonUtc)).toBe("Unknown");
  });
});
