import type { AccountSettingsWrite } from "../../models/accountSettings";
import type { RequestResult } from "../result";

/** An account's settings document: the update window, auto-update and its
 * one-time offer's answer, and whether notifications are on. */
export interface AccountSettingsDocument {
  /** Change the fields named, and answer the document as it stands afterwards. */
  put(accountId: string, write: AccountSettingsWrite): Promise<RequestResult>;
}
