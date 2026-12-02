// Whether this tab is behind the connector that serves it. A tab left open
// across a deploy is the web's only way of being older than its server, and
// reloading is its only remedy, so the tab compares the deploy it was built
// for with the one the connector now names and offers to reload when they
// differ.

import { requestJson } from "../result";
import type { Fetcher } from "../result";
import type { Schedule } from "../lifecycle/operation";

// Set by the web build's configuration from the deploy step's MINDS_DEPLOY_ID.
// A build made any other way defines nothing.
declare const __MINDS_DEPLOY_ID__: string | undefined;

/** The deploy id of a build that was made outside a deploy. */
export const DEV_DEPLOY_ID = "dev";

/** How often an open tab asks the connector which deploy it is. */
export const DEPLOY_CHECK_INTERVAL_MS = 5 * 60 * 1000;

const VERSION_PATH = "/version";

/** The deploy this page was built for. */
export function builtDeployId(): string {
  return typeof __MINDS_DEPLOY_ID__ === "string" && __MINDS_DEPLOY_ID__ !== ""
    ? __MINDS_DEPLOY_ID__
    : DEV_DEPLOY_ID;
}

export interface DeployCheck {
  /** Whether a newer deploy than this page's is known of. Once true it stays
   * true: nothing but a reload brings the page current. */
  isBehind(): boolean;
  /** Ask the connector once, and answer `isBehind()` afterwards. A connector
   * that does not answer, or names no deploy, says nothing either way. */
  check(): Promise<boolean>;
  /** Record that the page is behind, learned some other way: a workspace
   * whose compatibility number is above what this build knows. */
  noteBehind(): void;
  /** Ask now and then every `DEPLOY_CHECK_INTERVAL_MS`, until the page is
   * found behind or the function this answers is called. */
  start(schedule: Schedule): () => void;
  /** Call `listener` once, when the page is first found behind; at once when
   * it already is. Answers a function that takes the listener off. */
  onBehind(listener: () => void): () => void;
}

/** `connector` reaches the connector that served the page, and `deployId` is
 * the deploy the page was built for. */
export function createDeployCheck(
  connector: Fetcher,
  deployId: string = builtDeployId(),
): DeployCheck {
  let isBehind = false;
  const listeners = new Set<() => void>();

  function noteBehind(): void {
    if (isBehind) return;
    isBehind = true;
    for (const listener of [...listeners]) listener();
    listeners.clear();
  }

  async function check(): Promise<boolean> {
    // A build made outside a deploy has no deploy to compare.
    if (isBehind || deployId === DEV_DEPLOY_ID) return isBehind;
    const answered = await requestJson(connector, VERSION_PATH);
    const served = answered.ok
      ? (answered.body as { deploy_id?: unknown } | null)?.deploy_id
      : undefined;
    if (typeof served === "string" && served !== "" && served !== deployId)
      noteBehind();
    return isBehind;
  }

  return {
    isBehind: () => isBehind,
    check,
    noteBehind,
    start(schedule) {
      let isStopped = false;
      const tick = (): void => {
        if (isStopped || isBehind || deployId === DEV_DEPLOY_ID) return;
        void check().then(() => schedule(tick, DEPLOY_CHECK_INTERVAL_MS));
      };
      tick();
      return () => {
        isStopped = true;
      };
    },
    onBehind(listener) {
      if (isBehind) {
        listener();
        return () => undefined;
      }
      listeners.add(listener);
      return () => {
        listeners.delete(listener);
      };
    },
  };
}
