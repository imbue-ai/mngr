// @vitest-environment jsdom

// The web client's callback address in a page: the web adapter acts on the
// page's own address and storage, and asks nothing of anyone.

import m from "mithril";
import { afterEach, describe, expect, it, vi } from "vitest";
import { mountInBody } from "../../../testing";
import { LandingNotice } from "../../../views/shell/LandingNotice";
import { createWebAdapter } from "../adapter";

const STATE = "5f0c9a1e.cGF5bG9hZA.41873";
const CALLBACK = `code=c-7731&state=${STATE}`;

afterEach(() => {
  window.localStorage.clear();
  window.history.replaceState(null, "", "/");
  vi.restoreAllMocks();
});

describe("the web client opened at its callback address", () => {
  it("leaves the callback for the waiting tab, clears its address, shows its sentence and asks nothing of the connector", () => {
    const fetched = vi.fn<typeof fetch>();
    const closed = vi.spyOn(window, "close").mockImplementation(() => undefined);
    window.history.replaceState(null, "", `/web/sign-in-callback#${CALLBACK}`);

    const sentence = createWebAdapter({ fetch: fetched, routePrefix: "/web" }).landingNotice();
    const page = mountInBody(() => m(LandingNotice, { sentence: sentence ?? "" }));

    expect(page.textContent).toBe(
      "You're almost done. Go back to the Imbue Studio tab to finish. You can close this tab.",
    );
    expect(JSON.parse(window.localStorage.getItem(`minds.signInCallback.${STATE}`) ?? "null")).toMatchObject({
      parameters: CALLBACK,
    });
    expect(window.location.pathname).toBe("/web/sign-in-callback");
    expect(window.location.hash).toBe("");
    expect(closed).toHaveBeenCalledTimes(1);
    expect(fetched).not.toHaveBeenCalled();
  });

  it("has no notice at any other address, where the app starts", () => {
    window.history.replaceState(null, "", `/web/#${CALLBACK}`);

    expect(createWebAdapter({ fetch: vi.fn<typeof fetch>(), routePrefix: "/web" }).landingNotice()).toBeNull();
    expect(window.localStorage.length).toBe(0);
    expect(window.location.hash).toBe(`#${CALLBACK}`);
  });
});
