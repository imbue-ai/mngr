import type { components } from "../../generated/connector";
import type { ClientResult } from "../result";
import { connectorResult } from "./api";
import type { ConnectorApi } from "./api";

export type UserRecord = components["schemas"]["IdentityRecord"];

/** The accounts of other people, as any signed-in account may read them. */
export interface ConnectorUsers {
  /** The record of the account with this id. */
  get(userId: string): Promise<ClientResult<UserRecord>>;
  /** The record of the account that owns a verified address; a 404 when no
   * account does. */
  resolve(email: string): Promise<ClientResult<UserRecord>>;
}

export function createUsers(api: ConnectorApi): ConnectorUsers {
  return {
    get: (userId) =>
      connectorResult(
        api.GET("/users/{user_id}", { params: { path: { user_id: userId } } }),
      ),
    resolve: (email) =>
      connectorResult(
        api.GET("/users/resolve", { params: { query: { email } } }),
      ),
  };
}
