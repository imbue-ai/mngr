import type { Logger } from '../logging.js';
import type { OwnerAnswer, OwnerCall } from '../owner.js';
import { ensureAnswerKey } from './answerKey.js';
import { EnvelopeKey } from './envelope.js';
import { createSignedRequestListener } from './listener.js';
import { NonceCache, type AudienceResolution } from './profile.js';
import { inspectPrivateKeyFile, publicKeyLineOf, readPrivateKeyFile, type AnswerKey } from './sshKeys.js';
import type { SignedListenerStatus } from './types.js';
import { SignedListenerBinding } from './webAccess.js';

/** What a role of the doorway makes its signed listener from. Each function is called when its answer is needed. */
export interface RoleSignedListenerOptions {
  readonly logger: Logger;
  /** The file of the key answers are signed with. */
  readonly answerKeyPath: string;
  /** What the role makes of the audience a request names. */
  readonly resolveAudience: (audience: string) => AudienceResolution;
  /** Whether the role's state says its listener is to be bound. One that answers false is planned as closed. */
  readonly isOpen: () => boolean;
  /** Where the listener binds, or null for a role that holds no address for it. */
  readonly readListenAddress: () => { readonly host: string; readonly port: number } | null;
  /** The host the status names. */
  readonly readHostId: () => string | null;
  /** Carry out an inner request as the owner socket would have. */
  readonly carryOut: (call: OwnerCall) => Promise<OwnerAnswer>;
}

export interface RoleSignedListener {
  readonly binding: SignedListenerBinding;
  readonly status: () => SignedListenerStatus;
}

/**
 * The signed listener of a role, which binds nothing before it is first
 * looked at. Its answer key is made when no file is there, and read from the
 * file for each answer, each plan and each status.
 */
export async function createRoleSignedListener(options: RoleSignedListenerOptions): Promise<RoleSignedListener> {
  const { logger, answerKeyPath } = options;
  ensureAnswerKey(answerKeyPath, logger);
  const readAnswerKey = (): AnswerKey | null => readPrivateKeyFile(answerKeyPath);
  const binding: SignedListenerBinding = new SignedListenerBinding(
    createSignedRequestListener({
      logger,
      envelopeKey: await EnvelopeKey.generate(),
      nonces: new NonceCache(),
      resolveAudience: (audience) => options.resolveAudience(audience),
      readAnswerKey,
      reportAnswerKeyUnreadable: () => {
        binding.refreshOrLog();
      },
      carryOut: (call) => options.carryOut(call),
    }),
    () => {
      if (!options.isOpen()) {
        return { kind: 'CLOSED' };
      }
      const answerKey = inspectPrivateKeyFile(answerKeyPath);
      if (answerKey.key === null) {
        return { kind: 'NOT_SERVING', reason: 'ANSWER_KEY_UNREADABLE', detail: answerKey.problem };
      }
      const address = options.readListenAddress();
      return address === null
        ? { kind: 'NOT_SERVING', reason: 'LISTEN_ADDRESS_MISSING' }
        : { kind: 'BIND', host: address.host, port: address.port };
    },
    logger
  );
  return {
    binding,
    status: () => {
      const answerKey = readAnswerKey();
      return {
        ...binding.stateWithAnswerKey(answerKey !== null),
        host_id: options.readHostId(),
        answer_key: answerKey === null ? null : publicKeyLineOf(answerKey.publicKey),
      };
    },
  };
}
