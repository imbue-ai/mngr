import { describeError, DocumentError } from '../errors.js';
import type { SerialQueue } from '../serialQueue.js';
import { announceDevice } from './announceDevice.js';
import { applyState } from './applyState.js';
import type { DocumentContext } from './context.js';
import {
  completedAnswer,
  failedAnswer,
  parseDocument,
  policyChangedAnswer,
  type Document,
  type HandlerResult,
} from './document.js';
import { forgetRequest } from './forgetRequest.js';
import { listRequests } from './listRequests.js';
import { readState } from './readState.js';

type DocumentHandler = (
  document: Document,
  context: DocumentContext
) => HandlerResult | Promise<HandlerResult>;

const HANDLER_BY_NAME: ReadonlyMap<string, DocumentHandler> = new Map<string, DocumentHandler>([
  ['read-state', readState],
  ['apply-state', applyState],
  ['announce-device', announceDevice],
  ['list-requests', listRequests],
  ['forget-request', forgetRequest],
]);

export function isDocumentName(name: string): boolean {
  return HANDLER_BY_NAME.has(name);
}

/**
 * Answers the five documents, one at a time: a document is applied as a whole
 * before the next one starts, so two desktops that apply at once cannot
 * interleave their entries. The turns are those of `queue`, which the owner's
 * operations and the agents' filings take theirs in too.
 */
export class DocumentDispatcher {
  private readonly context: DocumentContext;
  private readonly queue: SerialQueue;

  constructor(context: DocumentContext, queue: SerialQueue) {
    this.context = context;
    this.queue = queue;
  }

  /** The body of the answer to one document, whatever its outcome. */
  async answer(name: string, documentText: string): Promise<string> {
    const handler = HANDLER_BY_NAME.get(name);
    if (handler === undefined) {
      return failedAnswer(`this machine's doorway does not know the document ${name}`);
    }
    try {
      const result = await this.queue.run(async () => handler(parseDocument(documentText), this.context));
      if ('isPolicyChanged' in result) {
        return policyChangedAnswer();
      }
      return completedAnswer('afterTurn' in result ? await result.afterTurn() : result);
    } catch (error) {
      const reason = describeError(error);
      if (!(error instanceof DocumentError)) {
        // A refusal is for the sender alone. A failure of the filesystem's is logged on the machine as well.
        this.context.logger.error(`The document ${name} failed: ${reason}`);
      }
      return failedAnswer(reason);
    }
  }
}
