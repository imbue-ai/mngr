import { writeFileSync } from 'node:fs';
import { join } from 'node:path';

import { describe, expect, it } from 'vitest';

import {
  GATEWAY_PASSWORD_HEADER_NAME,
  MACHINE_GATEWAY_PASSWORD,
  makeTemporaryDirectory,
  openStreamOverTcp,
  readMachineKey,
  startAgentServingMachine,
  storeBearerToken,
  writeTwoPartStandInServiceCurl,
  type AgentServingMachine,
} from './support.js';

const ACCOUNT = 'alice@example.com';
const READ_PATH = '/gateway/https://slack.com/api/conversations.history?channel=C0481';
const FIRST_PART = 'first-part-58213;';
const SECOND_PART = 'second-part-90446;';

interface StreamedAnswer {
  /** What had arrived when the gate was opened. */
  readonly receivedBeforeGate: string;
  /** Everything that arrived. */
  readonly body: string;
  /** Whether the response ended as a whole one, and not as a connection that was cut. */
  readonly isComplete: boolean;
}

/** A machine that may read Slack for one account, whose curl answers in two parts around the file at `gatePath`. */
async function startMachineWithTwoPartCurl(gatePath: string, exitCode: number): Promise<AgentServingMachine> {
  const machine = await startAgentServingMachine(
    undefined,
    writeTwoPartStandInServiceCurl(gatePath, FIRST_PART, SECOND_PART, exitCode)
  );
  await storeBearerToken(machine.layout.latchkeyDirectory, readMachineKey(machine.layout), 'slack', ACCOUNT, 'xoxb-1');
  const grant = await machine.operate('policy/grant', {
    scope: 'slack-api',
    account: ACCOUNT,
    permissions: ['slack-read-all'],
  });
  expect(grant.status).toBe(200);
  return machine;
}

/** Read Slack as an agent, and open the gate once the first of the response's body has arrived. */
async function readWhileOpeningGate(machine: AgentServingMachine, gatePath: string): Promise<StreamedAnswer> {
  const pieces: string[] = [];
  const stream = await openStreamOverTcp(
    '127.0.0.1',
    machine.agentPort,
    { method: 'GET', path: READ_PATH, headers: { [GATEWAY_PASSWORD_HEADER_NAME]: MACHINE_GATEWAY_PASSWORD } },
    (chunk) => {
      pieces.push(chunk);
      if (pieces.length === 1) {
        writeFileSync(gatePath, '');
      }
    }
  );
  const isComplete = await stream.ended;
  return { receivedBeforeGate: pieces[0] ?? '', body: pieces.join(''), isComplete };
}

describe("a service's response through a machine's gateway", () => {
  it('reaches the agent while the service is still sending it', async () => {
    const gatePath = join(makeTemporaryDirectory(), 'gate');
    const machine = await startMachineWithTwoPartCurl(gatePath, 0);

    const answer = await readWhileOpeningGate(machine, gatePath);

    expect(answer.receivedBeforeGate).toBe(FIRST_PART);
    expect(answer.body).toBe(FIRST_PART + SECOND_PART);
    expect(answer.isComplete).toBe(true);
  });

  it('ends as a cut connection, and not as a whole response, when the transfer fails partway', async () => {
    const gatePath = join(makeTemporaryDirectory(), 'gate');
    // curl's exit code for a transfer that ended before all of it arrived.
    const machine = await startMachineWithTwoPartCurl(gatePath, 18);

    const answer = await readWhileOpeningGate(machine, gatePath);

    expect(answer.receivedBeforeGate).toBe(FIRST_PART);
    expect(answer.isComplete).toBe(false);
  });
});
