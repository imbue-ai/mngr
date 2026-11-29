// This computer as the suites of this directory join it with a machine's
// snapshot. Deliberately NOT named *.test.ts so vitest does not collect it.

import { NO_COMPUTER } from "./thisComputer";
import type { ThisComputer } from "./thisComputer";

/** A computer that has the device id, and nothing else a platform may lack. */
export function thisComputer(
  deviceId: string,
  overrides: Partial<Omit<ThisComputer, "deviceId">> = {},
): ThisComputer {
  return { ...NO_COMPUTER, deviceId, ...overrides };
}
