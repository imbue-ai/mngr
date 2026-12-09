// Shared account-connectors fixtures. Deliberately NOT named *.test.ts so vitest does not collect it, the same
// rule src/testing.ts follows.

import type { PlatformAdapter } from "../platform/adapter";
import type { ClientResult } from "../platform/result";
import type { AccountConnectorsSetting, WorkspaceAccountConnectors } from "../platform/workspace/accountConnectors";
import type { AnswersByHand } from "../testing";
import { answersByHand } from "../testing";

export const CONNECTORS_ON: AccountConnectorsSetting = { is_enabled: true };
export const CONNECTORS_OFF: AccountConnectorsSetting = { is_enabled: false };

export type AccountConnectorsResult = ClientResult<AccountConnectorsSetting>;

export interface SentConnectorsRequest {
  workspaceId: string;
  method: "GET" | "PUT";
  /** What a PUT asked `is_enabled` to be; null for a GET. */
  body: boolean | null;
}

export interface HandAnsweredConnectors extends Pick<
  AnswersByHand<AccountConnectorsResult>,
  "answer" | "answerNewest"
> {
  client: WorkspaceAccountConnectors;
  /** What the client was asked, in order. */
  sent: SentConnectorsRequest[];
}

/** A workspace's connectors setting whose reads and writes a test answers by hand. */
export function handAnsweredConnectors(): HandAnsweredConnectors {
  const sent: SentConnectorsRequest[] = [];
  const answers = answersByHand<AccountConnectorsResult>();
  return {
    client: {
      get: (workspaceId) => {
        sent.push({ workspaceId, method: "GET", body: null });
        return answers.wait();
      },
      put: (workspaceId, isEnabled) => {
        sent.push({ workspaceId, method: "PUT", body: isEnabled });
        return answers.wait();
      },
    },
    sent,
    answer: answers.answer,
    answerNewest: answers.answerNewest,
  };
}

/** `platform` with `client` as its workspace client's connectors group. */
export function platformWithConnectors(platform: PlatformAdapter, client: WorkspaceAccountConnectors): PlatformAdapter {
  return { ...platform, workspace: { ...platform.workspace, accountConnectors: client } };
}
