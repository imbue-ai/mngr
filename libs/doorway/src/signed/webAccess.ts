import { existsSync, mkdirSync, readFileSync } from 'node:fs';
import * as http from 'node:http';
import { dirname, join } from 'node:path';

import { describeError } from '../errors.js';
import { boundPortOf, closeServer, listen, LISTEN_RETRY_INTERVAL_MILLISECONDS } from '../http.js';
import type { Logger } from '../logging.js';
import { writeFileAtomically } from '../machine/files.js';
import { isJsonObject, isStringArray, memberOf, parseJson, type JsonValue } from '../policy/json.js';
import type { PolicyLocation } from '../policy/policyFile.js';
import {
  WEB_ACCESS_STATE_FILENAME,
  type HostWebAccessState,
  type MachineWebAccessState,
  type SignedListenerReason,
  type SignedListenerStatus,
} from './types.js';

/**
 * Whether a workspace has web access, as each role of the doorway keeps it,
 * and the signed listener's port, which is bound only while it has.
 */

/**
 * Where the state of a workspace's web access is kept: beside its policy,
 * which is the machine's latchkey directory on a machine, and the host's
 * directory on the user's computer.
 */
export function webAccessStatePathOf(policy: PolicyLocation): string {
  return join(dirname(policy.permissionsPath), WEB_ACCESS_STATE_FILENAME);
}

/** What a state file holds as JSON, or null when there is none or it is not JSON. */
function readStateFile(path: string): JsonValue | null {
  if (!existsSync(path)) {
    return null;
  }
  try {
    return parseJson(readFileSync(path, 'utf-8'));
  } catch (error) {
    if (error instanceof SyntaxError) {
      return null;
    }
    throw error;
  }
}

/** What a machine keeps of its workspace's web access, or null when it keeps nothing it can read as that. */
export function readMachineWebAccess(path: string): MachineWebAccessState | null {
  const state = readStateFile(path);
  if (state === null || !isJsonObject(state)) {
    return null;
  }
  const isOpen = memberOf(state, 'is_open');
  const hostId = memberOf(state, 'host_id');
  return typeof isOpen === 'boolean' && typeof hostId === 'string' ? { is_open: isOpen, host_id: hostId } : null;
}

/** What the user's computer keeps of one host's web access, or null when it keeps nothing it can read as that. */
export function readHostWebAccess(path: string): HostWebAccessState | null {
  const state = readStateFile(path);
  if (state === null || !isJsonObject(state)) {
    return null;
  }
  const isOpen = memberOf(state, 'is_open');
  const ownerPublicKeys = memberOf(state, 'owner_public_keys');
  return typeof isOpen === 'boolean' && isStringArray(ownerPublicKeys)
    ? { is_open: isOpen, owner_public_keys: ownerPublicKeys }
    : null;
}

/** Keep a state, in a file only its owner reads. A file that holds it already is left as it is. */
export function writeWebAccessState(path: string, state: MachineWebAccessState | HostWebAccessState): void {
  const content = `${JSON.stringify(state)}\n`;
  if (existsSync(path) && readFileSync(path, 'utf-8') === content) {
    return;
  }
  mkdirSync(dirname(path), { recursive: true, mode: 0o700 });
  writeFileAtomically(path, content);
}

/** What a doorway's signed listener is to do now, as its role works it out from what it holds. */
export type SignedListenerPlan =
  | { readonly kind: 'CLOSED' }
  | { readonly kind: 'NOT_SERVING'; readonly reason: 'LISTEN_ADDRESS_MISSING' }
  | { readonly kind: 'NOT_SERVING'; readonly reason: 'ANSWER_KEY_UNREADABLE'; readonly detail: string }
  | { readonly kind: 'BIND'; readonly host: string; readonly port: number };

type BindingState = Pick<SignedListenerStatus, 'state' | 'reason'>;

interface BoundListener {
  readonly server: http.Server;
  readonly host: string;
  readonly port: number;
}

/**
 * The port of a signed listener: bound while the role's plan says to bind
 * it, and to the address the plan names. A port that cannot be bound, and a
 * key that cannot be read, are tried again every few seconds.
 */
export class SignedListenerBinding {
  private readonly handler: http.RequestListener;
  private readonly readPlan: () => SignedListenerPlan;
  private readonly logger: Logger;
  private bound: BoundListener | null = null;
  private current: BindingState = { state: 'CLOSED', reason: null };
  private refreshQueue: Promise<unknown> = Promise.resolve();
  private retryTimer: NodeJS.Timeout | null = null;
  private isStopped = false;

  constructor(handler: http.RequestListener, readPlan: () => SignedListenerPlan, logger: Logger) {
    this.handler = handler;
    this.readPlan = readPlan;
    this.logger = logger;
  }

  /**
   * The state for a status that names the answer key as it reads now. A
   * listener that is bound while its key cannot be read can sign no answer,
   * so it is said to be not serving, and is looked at again, which unbinds it.
   */
  stateWithAnswerKey(isAnswerKeyReadable: boolean): BindingState {
    if (this.current.state !== 'OPEN' || isAnswerKeyReadable) {
      return this.current;
    }
    this.refreshOrLog();
    return { state: 'NOT_SERVING', reason: 'ANSWER_KEY_UNREADABLE' };
  }

  /** Read the plan again as `refresh` does, and log a failure where `refresh` rejects with it. */
  refreshOrLog(): Promise<void> {
    return this.refresh().catch((error: unknown) => {
      this.logger.error(`The signed listener could not be looked at again: ${describeError(error)}`);
    });
  }

  address(): { readonly host: string; readonly port: number } | null {
    return this.bound === null ? null : { host: this.bound.host, port: boundPortOf(this.bound.server) };
  }

  /** Read the plan again, and bind or unbind the port by it. */
  refresh(): Promise<void> {
    const refreshed = this.refreshQueue.then(() => this.refreshNow());
    this.refreshQueue = refreshed.catch(() => undefined);
    return refreshed;
  }

  async stop(): Promise<void> {
    this.isStopped = true;
    this.clearRetry();
    await this.refreshQueue;
    await this.unbind();
  }

  private clearRetry(): void {
    if (this.retryTimer !== null) {
      clearTimeout(this.retryTimer);
      this.retryTimer = null;
    }
  }

  private scheduleRetry(): void {
    this.clearRetry();
    if (this.isStopped) {
      return;
    }
    this.retryTimer = setTimeout(() => {
      this.retryTimer = null;
      this.refresh().catch((error: unknown) => {
        this.logger.error(`Trying the signed listener again failed: ${describeError(error)}`);
        this.scheduleRetry();
      });
    }, LISTEN_RETRY_INTERVAL_MILLISECONDS);
  }

  /** A request in flight is ended with the listener: whoever closed it wants nothing more served. */
  private async unbind(): Promise<void> {
    const bound = this.bound;
    if (bound === null) {
      return;
    }
    this.bound = null;
    await closeServer(bound.server, () => Promise.resolve(), 0);
  }

  /** Note what the listener is not serving for, once for as long as it stays so, and try again shortly. */
  private notServing(reason: SignedListenerReason, explanation: string): void {
    if (this.current.reason !== reason) {
      this.logger.warning(`The signed listener is not serving: ${explanation}; trying again shortly`);
    }
    this.current = { state: 'NOT_SERVING', reason };
    this.scheduleRetry();
  }

  private async refreshNow(): Promise<void> {
    this.clearRetry();
    if (this.isStopped) {
      return;
    }
    const plan = this.readPlan();
    if (plan.kind === 'CLOSED') {
      await this.unbind();
      this.current = { state: 'CLOSED', reason: null };
      return;
    }
    if (plan.kind === 'NOT_SERVING') {
      await this.unbind();
      if (plan.reason === 'ANSWER_KEY_UNREADABLE') {
        this.notServing(plan.reason, `the key its answers are signed with cannot be used: ${plan.detail}`);
      } else {
        // The address arrives with a document, which has the listener looked at again.
        this.current = { state: 'NOT_SERVING', reason: plan.reason };
      }
      return;
    }
    if (this.bound !== null && this.bound.host === plan.host && this.bound.port === plan.port) {
      this.current = { state: 'OPEN', reason: null };
      return;
    }
    await this.unbind();
    const server = http.createServer(this.handler);
    try {
      await listen(server, { kind: 'address', host: plan.host, port: plan.port });
    } catch (error) {
      this.notServing(
        'LISTEN_FAILED',
        `it could not be bound to ${plan.host}:${String(plan.port)}: ${describeError(error)}`
      );
      return;
    }
    if (this.isStopped) {
      await closeServer(server, () => Promise.resolve(), 0);
      return;
    }
    this.bound = { server, host: plan.host, port: plan.port };
    this.current = { state: 'OPEN', reason: null };
    this.logger.info(`Serving signed requests on ${plan.host}:${String(boundPortOf(server))}`);
  }
}
