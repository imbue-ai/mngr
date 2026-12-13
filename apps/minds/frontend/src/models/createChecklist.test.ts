import { describe, expect, it } from "vitest";
import type { CreateStep } from "../platform/lifecycle/creation";
import {
  CHECKLIST_INTRO_MS,
  CHECKLIST_MIN_ACTIVE_MS,
  CreateChecklistClock,
  FRESH_CREATE_WITHIN_MS,
  WORKSPACE_STARTED_AFTER_MS,
  checklistAt,
} from "./createChecklist";
import type { ChecklistItem, ChecklistMoments } from "./createChecklist";

const START_MS = Date.parse("2026-12-12T15:50:44Z");
/** When the list of a create the page saw begin at START_MS starts, its opening over. */
const SHOWN_MS = START_MS + CHECKLIST_INTRO_MS;

function statesOf(items: readonly ChecklistItem[] | null): string {
  return (items ?? []).map((item) => item.state).join(" ");
}

function textsOf(items: readonly ChecklistItem[] | null): string[] {
  return (items ?? []).map((item) => item.text);
}

/** A create that has just begun, shown after the page's opening animation, with nothing reported yet. */
function moments(overrides: Partial<ChecklistMoments> = {}): ChecklistMoments {
  return {
    startedAtMs: START_MS,
    shownAtMs: SHOWN_MS,
    claimedAtMs: null,
    connectedAtMs: null,
    ...overrides,
  };
}

describe("a create's checklist", () => {
  it("says each item in the words of the state it is in", () => {
    expect(textsOf(checklistAt(START_MS, moments()))).toEqual([
      "Create your keys",
      "Start your workspace",
      "Set up encryption",
      "Connect",
    ]);
    expect(textsOf(checklistAt(SHOWN_MS, moments()))).toEqual([
      "Creating your keys",
      "Start your workspace",
      "Set up encryption",
      "Connect",
    ]);
    expect(textsOf(checklistAt(SHOWN_MS + 4000, moments()))).toEqual([
      "Created your keys",
      "Starting your workspace",
      "Set up encryption",
      "Connect",
    ]);
    expect(textsOf(checklistAt(SHOWN_MS + 7000, moments()))).toEqual([
      "Created your keys",
      "Started your workspace",
      "Setting up encryption",
      "Connect",
    ]);
    const claimed = moments({ claimedAtMs: SHOWN_MS + 7000 });
    expect(textsOf(checklistAt(SHOWN_MS + 10_000, claimed))).toEqual([
      "Created your keys",
      "Started your workspace",
      "Set up encryption",
      "Connecting",
    ]);
    const connected = moments({ claimedAtMs: SHOWN_MS + 7000, connectedAtMs: SHOWN_MS + 11_000 });
    expect(textsOf(checklistAt(SHOWN_MS + 12_000, connected))).toEqual([
      "Created your keys",
      "Started your workspace",
      "Set up encryption",
      "Connected",
    ]);
  });

  it("plans every item until it is shown, and then starts the first", () => {
    expect(statesOf(checklistAt(SHOWN_MS - 1, moments()))).toBe("planned planned planned planned");
    expect(statesOf(checklistAt(SHOWN_MS, moments()))).toBe("active planned planned planned");
  });

  it("keeps an item active for its least time, though what it stands for was over before it was shown", () => {
    expect(statesOf(checklistAt(SHOWN_MS + CHECKLIST_MIN_ACTIVE_MS - 1, moments()))).toBe(
      "active planned planned planned",
    );
    expect(statesOf(checklistAt(SHOWN_MS + CHECKLIST_MIN_ACTIVE_MS, moments()))).toBe("done active planned planned");
  });

  it("takes the workspace as started once the time that usually takes has passed, where nothing reports it", () => {
    // Shown as the create begins, so the second item is active from three seconds in.
    const unopened = moments({ shownAtMs: START_MS });

    expect(statesOf(checklistAt(START_MS + WORKSPACE_STARTED_AFTER_MS - 1, unopened))).toBe(
      "done active planned planned",
    );
    expect(statesOf(checklistAt(START_MS + WORKSPACE_STARTED_AFTER_MS, unopened))).toBe("done done active planned");
  });

  it("stands on the item a step of the create reports until that step is reached, however long it takes", () => {
    expect(statesOf(checklistAt(SHOWN_MS + 120_000, moments()))).toBe("done done active planned");
    const claimed = moments({ claimedAtMs: SHOWN_MS + 120_000 });
    expect(statesOf(checklistAt(SHOWN_MS + 120_000, claimed))).toBe("done done done active");
    expect(statesOf(checklistAt(SHOWN_MS + 600_000, claimed))).toBe("done done done active");
    const connected = moments({ claimedAtMs: SHOWN_MS + 120_000, connectedAtMs: SHOWN_MS + 600_000 });
    expect(statesOf(checklistAt(SHOWN_MS + 600_000, connected))).toBe("done done done done");
  });

  it("takes a step that was reached as the end of everything before it, and still shows each item its least time", () => {
    // The workspace answers two seconds in, while the first item is still active.
    const early = moments({ shownAtMs: START_MS, claimedAtMs: START_MS + 1000, connectedAtMs: START_MS + 2000 });

    expect(statesOf(checklistAt(START_MS + 2000, early))).toBe("active planned planned planned");
    expect(statesOf(checklistAt(START_MS + CHECKLIST_MIN_ACTIVE_MS, early))).toBe("done active planned planned");
    expect(statesOf(checklistAt(START_MS + 2 * CHECKLIST_MIN_ACTIVE_MS, early))).toBe("done done active planned");
    expect(statesOf(checklistAt(START_MS + 3 * CHECKLIST_MIN_ACTIVE_MS, early))).toBe("done done done active");
    expect(statesOf(checklistAt(START_MS + 4 * CHECKLIST_MIN_ACTIVE_MS, early))).toBe("done done done done");
  });

  it("takes a workspace that answers, with no word of its claim, as claimed too", () => {
    const connected = moments({ connectedAtMs: SHOWN_MS + 9000 });

    expect(statesOf(checklistAt(SHOWN_MS + 9000, connected))).toBe("done done done active");
  });
});

describe("the clock of a create's checklist", () => {
  it("has no list until the create reports a step", () => {
    expect(new CreateChecklistClock().itemsAt(START_MS)).toBeNull();
  });

  it("plays the opening animation for a create it sees begin, from its first look, and then starts the list", () => {
    const clock = new CreateChecklistClock();
    const seenAtMs = START_MS + FRESH_CREATE_WITHIN_MS;
    clock.noteStep("initializing", seenAtMs, START_MS, false);
    clock.noteStep("creating-workspace", seenAtMs + 100, seenAtMs + 100, false);

    expect(clock.isIntroPlayed).toBe(true);
    expect(statesOf(clock.itemsAt(seenAtMs + CHECKLIST_INTRO_MS - 1))).toBe("planned planned planned planned");
    expect(statesOf(clock.itemsAt(seenAtMs + CHECKLIST_INTRO_MS))).toBe("active planned planned planned");
  });

  it("moves on as the create reports that its machine was claimed and that its workspace answers", () => {
    const clock = new CreateChecklistClock();
    clock.noteStep("creating-workspace", START_MS, START_MS, false);
    expect(statesOf(clock.itemsAt(SHOWN_MS + 9000))).toBe("done done active planned");
    clock.noteStep("waiting-for-ready", SHOWN_MS + 9000, SHOWN_MS + 9000, false);
    expect(statesOf(clock.itemsAt(SHOWN_MS + 9000))).toBe("done done done active");
    clock.noteStep("opening-workspace", SHOWN_MS + 13_000, SHOWN_MS + 13_000, false);
    expect(statesOf(clock.itemsAt(SHOWN_MS + 13_000))).toBe("done done done done");
  });

  it("keeps the moment a step was first reported, whatever is reported after it", () => {
    const clock = new CreateChecklistClock();
    clock.noteStep("creating-workspace", START_MS, START_MS, false);
    clock.noteStep("waiting-for-ready", SHOWN_MS + 6000, SHOWN_MS + 6000, false);
    clock.noteStep("waiting-for-ready", SHOWN_MS + 60_000, SHOWN_MS + 60_000, false);
    clock.noteStep("failed", SHOWN_MS + 61_000, null, false);

    // Encryption was done at nine seconds, the later of its least time and the claim's answer at six.
    expect(statesOf(clock.itemsAt(SHOWN_MS + 9000))).toBe("done done done active");
  });

  it("plays no opening animation under reduced motion, and starts the list as the create begins", () => {
    const clock = new CreateChecklistClock();
    clock.noteStep("initializing", START_MS, START_MS, true);

    expect(clock.isIntroPlayed).toBe(false);
    expect(statesOf(clock.itemsAt(START_MS))).toBe("active planned planned planned");
  });

  it("plays none for a create it first sees some way in, and places the list where that create stands", () => {
    const clock = new CreateChecklistClock();
    const seenAtMs = START_MS + FRESH_CREATE_WITHIN_MS + 6500;
    clock.noteStep("creating-workspace", seenAtMs, START_MS, false);

    expect(clock.isIntroPlayed).toBe(false);
    expect(statesOf(clock.itemsAt(seenAtMs))).toBe("done active planned planned");
  });

  it("takes a create that says nothing of when its step began as beginning when it is first seen", () => {
    const clock = new CreateChecklistClock();
    clock.noteStep("creating-workspace", START_MS, null, false);

    expect(clock.isIntroPlayed).toBe(true);
    expect(statesOf(clock.itemsAt(START_MS + CHECKLIST_INTRO_MS))).toBe("active planned planned planned");
  });

  it("takes a step said to begin after the page's own time as beginning when it is first seen", () => {
    const clock = new CreateChecklistClock();
    // With no opening the list is shown from the create's start, which a start still to come would hold back.
    clock.noteStep("creating-workspace", START_MS, START_MS + 30_000, true);

    expect(statesOf(clock.itemsAt(START_MS))).toBe("active planned planned planned");
    expect(statesOf(clock.itemsAt(START_MS + WORKSPACE_STARTED_AFTER_MS))).toBe("done done active planned");
  });

  it("starts on the last item for a create whose machine was claimed before the page looked", () => {
    const clock = new CreateChecklistClock();
    clock.noteStep("waiting-for-ready", START_MS, START_MS, false);

    expect(clock.isIntroPlayed).toBe(false);
    expect(statesOf(clock.itemsAt(START_MS))).toBe("done done done active");
    clock.noteStep("opening-workspace", START_MS + 4000, START_MS + 4000, false);
    expect(statesOf(clock.itemsAt(START_MS + 4000))).toBe("done done done done");
  });

  it.each<[CreateStep, string]>([
    ["waiting-for-ready", "done done done active"],
    ["opening-workspace", "done done done done"],
    ["installing-app", "done done done done"],
    ["done", "done done done done"],
  ])("takes the step %s as word of every step a create reports before it", (step, expected) => {
    const clock = new CreateChecklistClock();
    clock.noteStep("creating-workspace", START_MS, START_MS, true);
    const reportedAtMs = START_MS + 60_000;
    clock.noteStep(step, reportedAtMs, reportedAtMs, true);

    expect(statesOf(clock.itemsAt(reportedAtMs - 1))).toBe("done done active planned");
    expect(statesOf(clock.itemsAt(reportedAtMs + CHECKLIST_MIN_ACTIVE_MS))).toBe(expected);
  });

  it.each<CreateStep>(["opening-workspace", "installing-app", "done"])(
    "has every item done for a create it first sees on the step %s, whose workspace already answers",
    (step) => {
      const clock = new CreateChecklistClock();
      clock.noteStep(step, START_MS, START_MS, false);

      expect(clock.isIntroPlayed).toBe(false);
      expect(statesOf(clock.itemsAt(START_MS))).toBe("done done done done");
    },
  );

  it("has no list for a create it only ever sees as failed", () => {
    const clock = new CreateChecklistClock();
    clock.noteStep("failed", START_MS, null, false);

    expect(clock.itemsAt(START_MS)).toBeNull();
  });
});
