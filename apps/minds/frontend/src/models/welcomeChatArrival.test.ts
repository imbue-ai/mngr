import { describe, expect, it } from "vitest";
import { settle } from "../testing";
import { WELCOME_CHAT_WAIT_BOUND_MS, WelcomeChatArrival } from "./welcomeChatArrival";
import type { WelcomeChatLanding, WorkspaceReporting } from "./welcomeChatArrival";

/** A template from before either report: it reports nothing. */
const REPORTS_NOTHING: WorkspaceReporting = { reportsChatOnScreen: false, reportsProviderChooserOnScreen: false };
const REPORTS_BOTH: WorkspaceReporting = { reportsChatOnScreen: true, reportsProviderChooserOnScreen: true };

function makeArrival(): {
  arrival: WelcomeChatArrival;
  boundDelays: number[];
  fireBound: () => void;
  landings: (WelcomeChatLanding | null)[];
} {
  const boundDelays: number[] = [];
  let bound: (() => void) | null = null;
  const arrival = new WelcomeChatArrival(
    (handler, delayMs) => {
      boundDelays.push(delayMs);
      bound = handler;
      return boundDelays.length as unknown as ReturnType<typeof setTimeout>;
    },
    () => {
      bound = null;
    },
  );
  const landings: (WelcomeChatLanding | null)[] = [];
  void arrival.begin().then((landing) => landings.push(landing));
  return { arrival, boundDelays, fireBound: () => bound?.(), landings };
}

describe("WelcomeChatArrival", () => {
  it("does not land until the workspace reports something on screen", async () => {
    const { arrival, landings } = makeArrival();
    await settle();
    expect(landings).toEqual([]);

    // A workspace that promises its reports has only said they are coming.
    arrival.noteWorkspaceReady(REPORTS_BOTH);
    await settle();
    expect(landings).toEqual([]);
  });

  it("lands on the provider chooser", async () => {
    const { arrival, landings } = makeArrival();
    arrival.noteWorkspaceReady(REPORTS_BOTH);
    arrival.noteProviderChooserOnScreen();
    await settle();
    expect(landings).toEqual(["PROVIDER_CHOOSER_ON_SCREEN"]);

    arrival.noteChatOnScreen();
    await settle();
    expect(landings).toEqual(["PROVIDER_CHOOSER_ON_SCREEN"]);
  });

  it("lands on a chat reported on screen by a workspace that shows no chooser", async () => {
    // A workspace with a provider already signed in shows no chooser.
    const { arrival, landings } = makeArrival();
    arrival.noteWorkspaceReady(REPORTS_BOTH);
    arrival.noteChatOnScreen();
    await settle();
    expect(landings).toEqual(["ON_SCREEN"]);
  });

  it("lands at once for a workspace that announces it reports neither", async () => {
    const { arrival, landings } = makeArrival();
    arrival.noteWorkspaceReady(REPORTS_NOTHING);
    await settle();
    expect(landings).toEqual(["NO_CHAT_REPORT"]);
  });

  it("goes on waiting for a workspace that promises one of the two reports", async () => {
    const chooserOnly = makeArrival();
    chooserOnly.arrival.noteWorkspaceReady({ reportsChatOnScreen: false, reportsProviderChooserOnScreen: true });
    await settle();
    expect(chooserOnly.landings).toEqual([]);
    chooserOnly.arrival.noteProviderChooserOnScreen();
    await settle();
    expect(chooserOnly.landings).toEqual(["PROVIDER_CHOOSER_ON_SCREEN"]);

    const chatOnly = makeArrival();
    chatOnly.arrival.noteWorkspaceReady({ reportsChatOnScreen: true, reportsProviderChooserOnScreen: false });
    await settle();
    expect(chatOnly.landings).toEqual([]);
    chatOnly.arrival.noteChatOnScreen();
    await settle();
    expect(chatOnly.landings).toEqual(["ON_SCREEN"]);
  });

  it("lands at the bound when nothing is reported, so the user is never stranded", async () => {
    const { boundDelays, fireBound, landings } = makeArrival();
    expect(boundDelays).toEqual([WELCOME_CHAT_WAIT_BOUND_MS]);
    expect(landings).toEqual([]);
    fireBound();
    await settle();
    expect(landings).toEqual(["TIMED_OUT"]);
  });

  it("answers null when cancelled and ignores everything after", async () => {
    const { arrival, fireBound, landings } = makeArrival();
    arrival.cancel();
    arrival.noteChatOnScreen();
    arrival.noteProviderChooserOnScreen();
    arrival.noteWorkspaceReady(REPORTS_NOTHING);
    fireBound();
    await settle();
    expect(landings).toEqual([null]);
  });

  it("gives way to a later wait, which is the one the reports then answer", async () => {
    const { arrival, landings } = makeArrival();
    const later: (WelcomeChatLanding | null)[] = [];
    void arrival.begin().then((landing) => later.push(landing));
    await settle();
    expect(landings).toEqual([null]);
    expect(later).toEqual([]);

    arrival.noteChatOnScreen();
    await settle();
    expect(later).toEqual(["ON_SCREEN"]);
  });
});
