// The checklist the creation page draws for a create that delivers no lines of its output (the web's): what the
// create does, in items a user can follow, each planned, then active, then done.
//
// It is purely something to read. A create tells its page little while it runs: that it began, that its machine
// was claimed, and that its workspace answers. So the list keeps its own time. An item is active for at least
// CHECKLIST_MIN_ACTIVE_MS, an item nothing reports is done once the time it usually takes has passed, and an item
// a step of the create reports is done only when that step is reached, so a create that runs long stands on the
// item that is taking the time. Nothing waits on the list: the page moves on when the create says so, wherever the
// list stands.

import type { CreateStep } from "../platform/lifecycle/creation";

export type ChecklistItemState = "planned" | "active" | "done";

export interface ChecklistItem {
  readonly id: string;
  readonly state: ChecklistItemState;
  /** The item's words for the state it is in. */
  readonly text: string;
}

interface ChecklistEntry {
  readonly id: string;
  readonly planned: string;
  readonly active: string;
  readonly done: string;
}

export const CREATE_CHECKLIST: readonly ChecklistEntry[] = [
  { id: "keys", planned: "Create your keys", active: "Creating your keys", done: "Created your keys" },
  {
    id: "workspace",
    planned: "Start your workspace",
    active: "Starting your workspace",
    done: "Started your workspace",
  },
  { id: "encryption", planned: "Set up encryption", active: "Setting up encryption", done: "Set up encryption" },
  { id: "connection", planned: "Connect", active: "Connecting", done: "Connected" },
];

/** The least time an item is drawn as active before the next one is. */
export const CHECKLIST_MIN_ACTIVE_MS = 3000;
/** How long the page's opening animation plays before the first item becomes active. */
export const CHECKLIST_INTRO_MS = 5000;
/** How long after a create begins its workspace has usually started, which no step of the create reports. */
export const WORKSPACE_STARTED_AFTER_MS = 11_000;
/** A create the page first sees within this long of its beginning is one the page was opened for. */
export const FRESH_CREATE_WITHIN_MS = 1500;

/** The moments a create's checklist is drawn from, in milliseconds since the epoch. */
export interface ChecklistMoments {
  /** When the create began. */
  readonly startedAtMs: number;
  /** When the first item becomes active. */
  readonly shownAtMs: number;
  /** When the create's machine was claimed, which is when its certificate was in place; null until then. */
  readonly claimedAtMs: number | null;
  /** When the workspace answered at its address; null until then. */
  readonly connectedAtMs: number | null;
}

/** When what each item stands for is over, in the list's order: never, for one whose step has not been reached. */
function itemEndsOf(moments: ChecklistMoments): number[] {
  const connected = moments.connectedAtMs ?? Number.POSITIVE_INFINITY;
  // A step that was reached says that everything before it is over too.
  const claimed = Math.min(moments.claimedAtMs ?? Number.POSITIVE_INFINITY, connected);
  return [
    moments.startedAtMs,
    Math.min(moments.startedAtMs + WORKSPACE_STARTED_AFTER_MS, claimed),
    claimed,
    connected,
  ];
}

/** The list as it reads at `nowMs`. */
export function checklistAt(nowMs: number, moments: ChecklistMoments): ChecklistItem[] {
  const ends = itemEndsOf(moments);
  let activeAtMs = moments.shownAtMs;
  return CREATE_CHECKLIST.map((entry, index) => {
    const doneAtMs = Math.max(activeAtMs + CHECKLIST_MIN_ACTIVE_MS, ends[index]);
    const state: ChecklistItemState = nowMs < activeAtMs ? "planned" : nowMs < doneAtMs ? "active" : "done";
    activeAtMs = doneAtMs;
    return { id: entry.id, state, text: entry[state] };
  });
}

/** The steps of a create whose machine has been claimed. */
const CLAIMED_STEPS: ReadonlySet<CreateStep> = new Set<CreateStep>([
  "waiting-for-ready",
  "opening-workspace",
  "installing-app",
  "done",
]);
/** The steps of a create whose workspace answers. */
const CONNECTED_STEPS: ReadonlySet<CreateStep> = new Set<CreateStep>(["opening-workspace", "installing-app", "done"]);

/** A moment long past, for what was over before the page first saw the create. */
const LONG_AGO_MS = 0;

/** Keeps a create's moments as its page is told its steps, and reads its checklist from them. */
export class CreateChecklistClock {
  private moments: ChecklistMoments | null = null;
  private isIntroPlayedForCreate = false;

  /** Whether the page plays its opening animation for this create: only one it was opened for, as it began. */
  get isIntroPlayed(): boolean {
    return this.isIntroPlayedForCreate;
  }

  /**
   * Take the step the create is on. `stepBeganAtMs` is when the step began, where the create says, which places a
   * create the page first sees some way into its claim. `isMotionReduced` drops the opening animation.
   */
  noteStep(step: CreateStep, nowMs: number, stepBeganAtMs: number | null, isMotionReduced: boolean): void {
    if (step === "failed") return;
    const isClaimed = CLAIMED_STEPS.has(step);
    const isConnected = CONNECTED_STEPS.has(step);
    if (this.moments === null) {
      if (isClaimed) {
        // The page was loaded again, or opened late: everything before this step was over before it looked.
        this.moments = {
          startedAtMs: LONG_AGO_MS,
          shownAtMs: LONG_AGO_MS,
          claimedAtMs: LONG_AGO_MS,
          connectedAtMs: isConnected ? LONG_AGO_MS : null,
        };
        return;
      }
      const startedAtMs = Math.min(stepBeganAtMs ?? nowMs, nowMs);
      this.isIntroPlayedForCreate = !isMotionReduced && nowMs - startedAtMs <= FRESH_CREATE_WITHIN_MS;
      this.moments = {
        startedAtMs,
        // The opening animation starts when the page first draws the list, which is now.
        shownAtMs: this.isIntroPlayedForCreate ? nowMs + CHECKLIST_INTRO_MS : startedAtMs,
        claimedAtMs: null,
        connectedAtMs: null,
      };
      return;
    }
    this.moments = {
      ...this.moments,
      claimedAtMs: this.moments.claimedAtMs ?? (isClaimed ? nowMs : null),
      connectedAtMs: this.moments.connectedAtMs ?? (isConnected ? nowMs : null),
    };
  }

  /** The list as it reads at `nowMs`; null until the create has reported a step. */
  itemsAt(nowMs: number): ChecklistItem[] | null {
    return this.moments === null ? null : checklistAt(nowMs, this.moments);
  }
}
