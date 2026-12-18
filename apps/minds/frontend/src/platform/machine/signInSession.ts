// A browser sign-in that runs in a browser the page itself has to show: what
// the shell draws of it, and what a person can do with it from there
// (specs/web-desktop-consolidation/phase_11_sign_in_on_the_web.md, section
// 4.9, specs/sign-in-layer-cleanup/spec.md, and
// specs/web-own-browser-sign-in/spec.md, section 4.8). A platform whose
// sign-in opens a browser of its own has none.

import type { RequestOutcome } from "../result";

export type SignInPhase =
  /** A browser is being made ready. */
  | "PREPARING"
  /** The browser is shown, and the person is logging in. */
  | "SIGNING_IN"
  /** The account the sign-in stored is being handed to the workspace's machine. */
  | "DELIVERING"
  /** The machine is being told what to keep of the browser. */
  | "REMEMBERING"
  /** A step failed, and `retry` runs it again. */
  | "FAILED"
  /** The browser's time ran out, and `retry` starts over with another. */
  | "EXPIRED";

/** Whether the workspace's machine keeps the browser for the next sign-in. */
export interface SignInRemember {
  readonly isOn: boolean;
  set(isOn: boolean): void;
}

/** The login page of a sign-in that runs in the browser the page itself is
 * shown in, in a tab of its own. */
export interface SignInOwnBrowser {
  /** Null until there is one. */
  readonly url: string | null;
  readonly isOpened: boolean;
  markOpened(): void;
}

export interface SignInSession {
  /** The display name of the service being signed in to. Null while a
   * browser is made ready ahead of anyone asking for a sign-in: nothing is
   * shown then, and the frame is loaded where it cannot be seen. */
  readonly service: string | null;
  readonly phase: SignInPhase;
  /** The address of the browser's picture for a frame, once there is one. */
  readonly frameUrl: string | null;
  /** The same picture for a tab of its own, for a browser that shows nothing in the frame. */
  readonly tabUrl: string | null;
  /** When the browser's time ends, in milliseconds since the epoch, once it
   * has started to run. */
  readonly expiresAt: number | null;
  /** Null where the machine cannot keep a browser, or is not asked to. */
  readonly remember: SignInRemember | null;
  /** Null for a sign-in in a browser the page shows in a frame. For one in
   * the person's own browser there is no frame, no tab of the frame's and
   * nothing to remember. */
  readonly ownBrowser: SignInOwnBrowser | null;
  /** The refusal, when the phase is `FAILED` or `EXPIRED`. */
  readonly failure: RequestOutcome | null;
  /** Run the step that failed again, or start over after the time ran out. */
  retry(): void;
  /** End the sign-in, and the session with it. */
  cancel(): void;
}
