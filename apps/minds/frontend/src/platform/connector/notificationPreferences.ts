import type { components } from "../../generated/connector";
import type { ClientResult } from "../result";
import { connectorResult } from "./api";
import type { ConnectorApi } from "./api";

export type NotificationPreferences =
  components["schemas"]["NotificationPreferences"];

/** A change to the account's channels: one left out keeps the value the
 * connector stores, whatever another client has set it to meanwhile. */
export type NotificationPreferencesChange =
  components["schemas"]["NotificationPreferencesRequest"];

/** Which notifications the account receives. */
export interface ConnectorNotificationPreferences {
  get(): Promise<ClientResult<NotificationPreferences>>;
  /** Set the channels the change names, and answer every channel as it
   * stands afterwards. */
  set(
    change: NotificationPreferencesChange,
  ): Promise<ClientResult<NotificationPreferences>>;
}

export function createNotificationPreferences(
  api: ConnectorApi,
): ConnectorNotificationPreferences {
  return {
    get: () =>
      connectorResult(api.GET("/accounts/me/notification-preferences")),
    set: (change) =>
      connectorResult(
        api.PUT("/accounts/me/notification-preferences", { body: change }),
      ),
  };
}
