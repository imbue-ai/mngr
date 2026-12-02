import type { UiSwitchAccountRequest } from "../../generated/ui";
import type { RequestResult } from "../result";

/** Which account each of the app's windows shows. */
export interface ComputerWindows {
  /** Move a window to another account, and answer the route it lands on. */
  switchAccount(request: UiSwitchAccountRequest): Promise<RequestResult>;
  /** The account a route belongs to, when the route alone does not say. */
  routeAccount(path: string, query: string): Promise<RequestResult>;
}
