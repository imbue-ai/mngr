import type { components } from "../../generated/connector";
import type { ClientResult } from "../result";
import { connectorResult } from "./api";
import type { ConnectorApi } from "./api";

export type NotificationPreferences =
  components["schemas"]["NotificationPreferences"];

/** Which notifications the account receives. */
export interface ConnectorNotificationPreferences {
  get(): Promise<ClientResult<NotificationPreferences>>;
  /** Set every channel, and answer them as they stand afterwards. */
  set(
    preferences: NotificationPreferences,
  ): Promise<ClientResult<NotificationPreferences>>;
}

export function createNotificationPreferences(
  api: ConnectorApi,
): ConnectorNotificationPreferences {
  return {
    get: () =>
      connectorResult(api.GET("/accounts/me/notification-preferences")),
    set: (preferences) =>
      connectorResult(
        api.PUT("/accounts/me/notification-preferences", {
          body: preferences,
        }),
      ),
  };
}
