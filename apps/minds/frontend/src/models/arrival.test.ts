import { describe, expect, it } from "vitest";
import {
  type ArrivalFacts,
  arrivalVerdict,
  firstWorkspaceStartOf,
  routeWithoutArrival,
} from "./arrival";

const EMPTY_LIST: ArrivalFacts = {
  isListLoaded: true,
  hasOwnWorkspaces: false,
  isDiscovering: false,
};

describe("arrivalVerdict", () => {
  it("starts the first workspace of an account whose read list holds nothing of its own", () => {
    expect(arrivalVerdict("create", EMPTY_LIST)).toBe("START_FIRST_WORKSPACE");
  });

  it("keeps an account with a workspace on its home page, whether or not discovery has finished", () => {
    expect(
      arrivalVerdict("create", { ...EMPTY_LIST, hasOwnWorkspaces: true }),
    ).toBe("STAY_HOME");
    expect(
      arrivalVerdict("create", {
        ...EMPTY_LIST,
        hasOwnWorkspaces: true,
        isDiscovering: true,
      }),
    ).toBe("STAY_HOME");
  });

  it("waits while the list has not been read, whatever else it seems to say", () => {
    expect(
      arrivalVerdict("create", { ...EMPTY_LIST, isListLoaded: false }),
    ).toBe("WAIT");
    expect(
      arrivalVerdict("create", {
        ...EMPTY_LIST,
        isListLoaded: false,
        hasOwnWorkspaces: true,
      }),
    ).toBe("WAIT");
  });

  it("waits while an empty list may still be discovered into", () => {
    expect(
      arrivalVerdict("create", { ...EMPTY_LIST, isDiscovering: true }),
    ).toBe("WAIT");
  });

  it("asks nothing of an address with no ask, or one this build does not know", () => {
    expect(arrivalVerdict(null, EMPTY_LIST)).toBe("NOT_ASKED");
    expect(arrivalVerdict("", EMPTY_LIST)).toBe("NOT_ASKED");
    expect(arrivalVerdict("settings", EMPTY_LIST)).toBe("NOT_ASKED");
  });
});

describe("firstWorkspaceStartOf", () => {
  it("follows an accepted create on its creating page", () => {
    expect(firstWorkspaceStartOf({ status: 202, data: { operation_id: "create-1" } })).toEqual({
      kind: "FOLLOW_CREATE",
      operationId: "create-1",
    });
  });

  it("opens the form for a create refused with any status, the master password's refusal included", () => {
    expect(firstWorkspaceStartOf({ status: 400, data: { error: "bad" } })).toEqual({ kind: "OPEN_FORM" });
    expect(
      firstWorkspaceStartOf({ status: 409, data: { error: "e", code: "master_password_required" } }),
    ).toEqual({ kind: "OPEN_FORM" });
    expect(firstWorkspaceStartOf({ status: 503, data: {} })).toEqual({ kind: "OPEN_FORM" });
  });

  it("stays home for a create that got no answer, or an acceptance naming nothing to follow", () => {
    expect(firstWorkspaceStartOf({ status: 0, data: {} })).toEqual({ kind: "STAY_HOME" });
    expect(firstWorkspaceStartOf({ status: 202, data: {} })).toEqual({ kind: "STAY_HOME" });
  });
});

describe("routeWithoutArrival", () => {
  it("drops the ask and the query it leaves empty", () => {
    expect(routeWithoutArrival("/account/user-a/?arrive=create")).toBe(
      "/account/user-a/",
    );
  });

  it("keeps every other parameter as it was written, in its place", () => {
    expect(
      routeWithoutArrival(
        "/account/user-a/?shared=k%2B1&arrive=create&tab=a+b",
      ),
    ).toBe("/account/user-a/?shared=k%2B1&tab=a+b");
  });

  it("keeps a value that holds a question mark, and a fragment after the ask", () => {
    expect(
      routeWithoutArrival("/account/user-a/?next=/a?b=1&arrive=create#top"),
    ).toBe("/account/user-a/?next=/a?b=1#top");
    expect(routeWithoutArrival("/account/user-a/?arrive=create#top")).toBe(
      "/account/user-a/#top",
    );
  });

  it("drops an ask however its name is encoded, and leaves a route with none as it was", () => {
    expect(routeWithoutArrival("/account/user-a/?%61rrive=create")).toBe(
      "/account/user-a/",
    );
    expect(routeWithoutArrival("/account/user-a/?arrival=create")).toBe(
      "/account/user-a/?arrival=create",
    );
    expect(routeWithoutArrival("/account/user-a/")).toBe("/account/user-a/");
    expect(routeWithoutArrival("/account/user-a/?%zz=1&arrive=create")).toBe(
      "/account/user-a/?%zz=1",
    );
  });
});
