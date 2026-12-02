import type { components } from "../../generated/connector";
import type { ClientResult } from "../result";
import { connectorResult } from "./api";
import type { ConnectorApi } from "./api";

export type AuthSandboxMint = components["schemas"]["CreateAuthSandboxRequest"];
export type AuthSandbox = components["schemas"]["CreateAuthSandboxResponse"];
export type AuthSandboxSession =
  components["schemas"]["StartAuthSandboxResponse"];
export type AuthSandboxStatus =
  components["schemas"]["AuthSandboxStatusResponse"];
export type AuthSandboxRemoval =
  components["schemas"]["DeleteAuthSandboxResponse"];

/** The state of a sandbox the connector has destroyed, or that ended by itself. */
export const AUTH_SANDBOX_DESTROYED = "destroyed";

/** The code of a mint refused because the account has claimed as many
 * sandboxes as it may for now. */
export const AUTH_SANDBOX_LIMIT_CODE = "auth_sandbox_limit";

/** The code of a mint refused because another mint of the account's is under
 * way. The connector takes one at a time, and the next once that one is
 * answered. */
export const AUTH_SANDBOX_MINT_IN_PROGRESS_CODE =
  "auth_sandbox_mint_in_progress";

/** The sandboxes a browser sign-in runs in: short-lived machines the
 * connector makes, hands to one account and destroys. The connector is given
 * the digests of the two tokens that admit their holder to a sandbox, and
 * never a token. */
export interface ConnectorAuthSandboxes {
  /** Claim a sandbox for the account. It counts against the account's limits
   * whether or not a sign-in follows. */
  mint(request: AuthSandboxMint): Promise<ClientResult<AuthSandbox>>;
  /** Start the clock of a sandbox's session. A second call answers the same end. */
  start(sandboxId: string): Promise<ClientResult<AuthSandboxSession>>;
  get(sandboxId: string): Promise<ClientResult<AuthSandboxStatus>>;
  /** Destroy a sandbox now. One that is already destroyed answers the same. */
  remove(sandboxId: string): Promise<ClientResult<AuthSandboxRemoval>>;
}

export function createAuthSandboxes(api: ConnectorApi): ConnectorAuthSandboxes {
  const named = (sandboxId: string) => ({
    params: { path: { auth_sandbox_id: sandboxId } },
  });
  return {
    mint: (request) =>
      connectorResult(api.POST("/auth-sandboxes", { body: request })),
    start: (sandboxId) =>
      connectorResult(
        api.POST("/auth-sandboxes/{auth_sandbox_id}/start", named(sandboxId)),
      ),
    get: (sandboxId) =>
      connectorResult(
        api.GET("/auth-sandboxes/{auth_sandbox_id}", named(sandboxId)),
      ),
    remove: (sandboxId) =>
      connectorResult(
        api.DELETE("/auth-sandboxes/{auth_sandbox_id}", named(sandboxId)),
      ),
  };
}
