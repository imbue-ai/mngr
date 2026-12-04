import type { ClientResult, RequestResult } from "../result";
import type {
  MachineRequestGrantLimitedBody,
  MachineRequestResolveAnswer,
  MachineRequestResolveBody,
  MachineRequestsAnswer,
  RequestGetAnswer,
  RequestResolveBody,
  RequestsListAnswer,
} from "./operations";
import { readAnswer } from "./sender";
import type { OperationSender } from "./sender";
import {
  isMachineRequestResolveAnswer,
  isMachineRequestsAnswer,
} from "./shapes";

/** The permission requests agents have filed and the user has yet to answer.
 *
 * A machine whose doorway names `requests.resolve` keeps its requests and
 * their verdicts itself, and `listKept` and `resolveKept` are its own
 * operations. Any other machine's requests are kept by the user's computer,
 * and `resolve` is its backend's. */
export interface MachineRequests {
  /** Every pending request, of every workspace. */
  list(): Promise<ClientResult<RequestsListAnswer>>;
  /** Whether the pending requests have been read at least once. Where
   * `list` answers from what the page itself has read of the machines, it
   * answers none until they have been, which is not an empty queue. */
  hasReadPending(): boolean;
  /** One request, with its dialog's content for the kinds that concern a computer. */
  get(
    workspaceId: string,
    requestId: string,
  ): Promise<ClientResult<RequestGetAnswer>>;
  /** Record a verdict and send the agent its notice. For a request for a
   * third-party service this is the whole of a denial, and the last step of
   * an approval. A denial outlives the page that sent it. */
  resolve(
    workspaceId: string,
    requestId: string,
    verdict: RequestResolveBody,
  ): Promise<ClientResult<unknown>>;
  /** The requests one machine keeps, and the verdicts it gave in the last
   * day. */
  listKept(workspaceId: string): Promise<ClientResult<MachineRequestsAnswer>>;
  /** Record a verdict on the machine that keeps the request, with the grant
   * it writes for a third-party service. A request another client gave the
   * other verdict is refused with `REQUEST_RESOLVED`, which carries the
   * verdict it has. The machine tells no agent: its caller does. A denial
   * is sent to outlive the page that sent it, where the platform's sender
   * can keep a request alive. */
  resolveKept(
    workspaceId: string,
    verdict: MachineRequestResolveBody,
  ): Promise<ClientResult<MachineRequestResolveAnswer>>;
  /** Grant a request for a third-party service for a number of requests, on
   * the machine that keeps it. Only a machine whose doorway names
   * `requests.grant-limited` takes it. A request that has a verdict already
   * is refused as `resolveKept` refuses one, and the machine tells no agent. */
  grantKeptLimited(
    workspaceId: string,
    grant: MachineRequestGrantLimitedBody,
  ): Promise<ClientResult<MachineRequestResolveAnswer>>;
  /** The verdicts already given on one workspace's requests. */
  resolutions(workspaceId: string): Promise<RequestResult>;
  /** Approve a request for a computer's own feature with the choices made in
   * its dialog. For a machine that keeps its requests this does the
   * computer's part alone, and answers the notice for the agent. */
  grant(requestId: string, choices: FormData): Promise<RequestResult>;
  /** Refuse a request for a computer's own feature. The request outlives the page that sent it. */
  deny(requestId: string): Promise<RequestResult>;
}

export type KeptMachineRequests = Pick<
  MachineRequests,
  "listKept" | "resolveKept" | "grantKeptLimited"
>;

/** `sender` reaches the machine's own doorway: no backend answers these for a
 * machine that does not name them. */
export function createKeptRequests(sender: OperationSender): KeptMachineRequests {
  return {
    listKept: async (workspaceId) =>
      readAnswer(
        await sender.read(workspaceId, "requests"),
        isMachineRequestsAnswer,
      ),
    resolveKept: async (workspaceId, verdict) =>
      readAnswer(
        await sender.send(workspaceId, "requests.resolve", verdict, {
          isKeptAlive: verdict.verdict === "DENIED",
        }),
        isMachineRequestResolveAnswer,
      ),
    grantKeptLimited: async (workspaceId, grant) =>
      readAnswer(
        await sender.send(workspaceId, "requests.grant-limited", grant),
        isMachineRequestResolveAnswer,
      ),
  };
}
