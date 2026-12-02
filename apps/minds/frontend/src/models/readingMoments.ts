// The window's own moments at which what it shows of each workspace is read
// again: when it regains focus, and when it becomes visible.

import type { WorkspaceReadings } from "../platform/workspace/readings";

/** Read every workspace again each time the window regains focus or becomes
 * visible. Answers how to stop. */
export function followWindowAttention(
  readings: Pick<WorkspaceReadings, "refreshAll">,
  target: Window = window,
): () => void {
  const onAttention = (): void => {
    if (target.document.visibilityState !== "hidden") readings.refreshAll();
  };
  target.addEventListener("focus", onAttention);
  target.document.addEventListener("visibilitychange", onAttention);
  return () => {
    target.removeEventListener("focus", onAttention);
    target.document.removeEventListener("visibilitychange", onAttention);
  };
}
