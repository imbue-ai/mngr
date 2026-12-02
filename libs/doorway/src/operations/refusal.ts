import { DoorwayError } from '../errors.js';
import type { OperationErrorCode } from './types.js';

/**
 * An operation is refused. The message is the sentence the client is
 * answered, so it holds no secret and no value of a credential. It may name
 * what the client asked about, as a service or a domain.
 */
export class OperationRefusal extends DoorwayError {
  readonly code: OperationErrorCode;
  /** What latchkey itself said, when it said anything. */
  readonly detail: string | null;
  /** What this refusal answers beside its error, as the members of the answer. */
  readonly extra: Readonly<Record<string, unknown>>;

  constructor(
    code: OperationErrorCode,
    message: string,
    detail: string | null = null,
    extra: Readonly<Record<string, unknown>> = {}
  ) {
    super(message);
    this.code = code;
    this.detail = detail;
    this.extra = extra;
  }
}
