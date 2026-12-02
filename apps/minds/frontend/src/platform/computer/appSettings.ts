import type { NotificationStyle } from "../../models/notificationsUi";
import type { RequestResult } from "../result";

/** The app's own settings on this computer. A write that takes a version is
 * refused when the setting has changed since that version was read. */
export interface ComputerAppSettings {
  /** Every setting, with the account-keyed ones as `accountId`'s record has them. */
  get(accountId: string): Promise<RequestResult>;
  /** Whether unexpected errors are reported. */
  setErrorReporting(
    version: string,
    isEnabled: boolean,
  ): Promise<RequestResult>;
  /** Whether agents may run commands on this computer. */
  setRemoteExecution(
    version: string,
    isAllowed: boolean,
  ): Promise<RequestResult>;
  /** The browser a provider sign-in opens in; null for the default one. */
  setSignInBrowser(browserId: string | null): Promise<RequestResult>;
  /** How a notification is delivered. */
  setNotificationStyle(
    version: string,
    style: NotificationStyle,
  ): Promise<RequestResult>;
  /** Push one notification through the system's own path. */
  sendTestNotification(): Promise<RequestResult>;
}
