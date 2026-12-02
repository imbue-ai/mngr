import { afterEach, describe, expect, it, vi } from "vitest";
import { machineCatalog, machineSnapshot } from "../platform/machine/fixtures.testing";
import { platformOverJson } from "../testing";
import type { RequestResult } from "./errors";
import {
  forgetWarmedPermissionsOverview,
  readWarmedPermissionsOverview,
  warmPermissionsOverview,
} from "./permissionsPrefetch";
import { paneRoutes } from "./workspacePermissions.testing";

afterEach(() => {
  forgetWarmedPermissionsOverview();
  vi.useRealTimers();
});

const AGENT = "agent-ab12";
const ROUTES = paneRoutes(AGENT);

/** A backend that answers any machine's snapshot and catalog. */
function okFetch() {
  return vi.fn(async (url: string): Promise<RequestResult> => {
    if (url.endsWith("/machine/snapshot")) return { ok: true, status: 200, body: machineSnapshot() };
    if (url.endsWith("/machine/catalog")) return { ok: true, status: 200, body: machineCatalog() };
    return { ok: false, status: 404, body: null };
  });
}

function urlsAsked(fetchJson: ReturnType<typeof okFetch>): string[] {
  return fetchJson.mock.calls.map(([url]) => url);
}

describe("warmPermissionsOverview", () => {
  it("reads the machine's state the pane would read", async () => {
    const fetchJson = okFetch();

    warmPermissionsOverview(AGENT, platformOverJson(fetchJson));

    await expect(readWarmedPermissionsOverview(AGENT)).resolves.toEqual({
      ok: true,
      status: 200,
      body: { snapshot: machineSnapshot(), catalog: machineCatalog() },
    });
    // The machine's own state and nothing else: what this computer knows and
    // the pending requests are read by the pane that opens.
    expect(urlsAsked(fetchJson)).toEqual([ROUTES.snapshot, ROUTES.catalog]);
  });

  it("carries a refused read in its result, for the pane that spends it to report", async () => {
    const refusal: RequestResult = { ok: false, status: 502, body: { error: "gateway is down" } };

    warmPermissionsOverview(AGENT, platformOverJson(async () => refusal));

    await expect(readWarmedPermissionsOverview(AGENT)).resolves.toEqual(refusal);
  });

  it("reads once however many times the key is pointed at", async () => {
    // Each read asks the machine what it holds, so a read per mouse event is
    // exactly what a warm must not cost.
    const fetchJson = okFetch();

    warmPermissionsOverview(AGENT, platformOverJson(fetchJson));
    warmPermissionsOverview(AGENT, platformOverJson(fetchJson));
    warmPermissionsOverview(AGENT, platformOverJson(fetchJson));
    await readWarmedPermissionsOverview(AGENT);

    expect(urlsAsked(fetchJson)).toEqual([ROUTES.snapshot, ROUTES.catalog]);
  });

  it("answers only for the machine it was read for", () => {
    const fetchJson = okFetch();
    warmPermissionsOverview(AGENT, platformOverJson(fetchJson));

    expect(readWarmedPermissionsOverview("agent-other")).toBeNull();
    expect(readWarmedPermissionsOverview(AGENT)).not.toBeNull();
  });

  it("replaces a warm when another machine's key is pointed at", () => {
    // One window shows one panel, so the second machine is the one being opened.
    const fetchJson = okFetch();
    warmPermissionsOverview(AGENT, platformOverJson(fetchJson));

    warmPermissionsOverview("agent-cd34", platformOverJson(fetchJson));

    expect(readWarmedPermissionsOverview(AGENT)).toBeNull();
    expect(readWarmedPermissionsOverview("agent-cd34")).not.toBeNull();
  });

  it("stops answering once it is too old to trust", () => {
    // It covers a hand moving to a key. Past that, what it holds (a grant, a
    // pending request) has had time to change, and the pane reads for itself.
    vi.useFakeTimers();
    const fetchJson = okFetch();
    warmPermissionsOverview(AGENT, platformOverJson(fetchJson));
    expect(readWarmedPermissionsOverview(AGENT)).not.toBeNull();

    vi.advanceTimersByTime(15_001);

    expect(readWarmedPermissionsOverview(AGENT)).toBeNull();
  });

  it("re-reads for a machine whose warm has expired", async () => {
    // Only the clock is faked: the reads themselves have to run.
    vi.useFakeTimers({ toFake: ["Date"] });
    const fetchJson = okFetch();
    warmPermissionsOverview(AGENT, platformOverJson(fetchJson));
    await readWarmedPermissionsOverview(AGENT);

    vi.advanceTimersByTime(15_001);
    warmPermissionsOverview(AGENT, platformOverJson(fetchJson));
    await readWarmedPermissionsOverview(AGENT);

    expect(urlsAsked(fetchJson).filter((url) => url === ROUTES.snapshot)).toHaveLength(2);
    expect(readWarmedPermissionsOverview(AGENT)).not.toBeNull();
  });

  it("forgets the warm when asked", () => {
    warmPermissionsOverview(AGENT, platformOverJson(okFetch()));

    forgetWarmedPermissionsOverview();

    expect(readWarmedPermissionsOverview(AGENT)).toBeNull();
  });
});
