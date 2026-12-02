import type { RequestResult } from "../result";
import type { EventSourceLike } from "../streams";

/** The cloud connections this computer holds. */
export interface ComputerCloudAccounts {
  /** How a connection's registration or credential update stands. */
  operation(operationId: string): Promise<RequestResult>;
  /** The output of that operation, as it is produced. */
  operationLogs(operationId: string): EventSourceLike;
  /** The logins on this computer that a connection to `backend` may name. */
  localProfiles(backend: string): Promise<RequestResult>;
  /** Register a connection; its credentials are checked by the operation the answer names. */
  add(body: Record<string, string>): Promise<RequestResult>;
  /** Replace a connection's alias and credentials, checked the same way. */
  update(
    instance: string,
    body: Record<string, string>,
  ): Promise<RequestResult>;
  /** Read a connection again after it was fixed outside the app. */
  recheck(instance: string): Promise<RequestResult>;
  remove(instance: string): Promise<RequestResult>;
}
