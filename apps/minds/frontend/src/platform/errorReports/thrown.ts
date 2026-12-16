// What a report says of a thrown value: its type, its text and its stack, and
// those of the failures it names as its cause. Nothing else of the value is
// read, so a value that is no error (an answer a promise was rejected with,
// say) is reported by its kind and never by what it holds.

/** How a failure reached the page: through the window's `error` event, or
 * through its `unhandledrejection` event. */
export type FailureOrigin = "onerror" | "onunhandledrejection";

/** How much of an error's text is reported. An error's text is whatever the
 * code that raised it wrote, so the cut bounds what one can carry. */
export const TEXT_LIMIT = 500;
/** How much of an error's type is reported. A type is whatever the code that
 * raised the error named it, and a name is short. */
export const TYPE_LIMIT = 100;
/** How many of the failures an error names as its cause are reported. */
export const CAUSE_LIMIT = 5;
const STACK_LIMIT = 20_000;

export interface ThrownPart {
  readonly type: string;
  readonly text: string;
  /** The stack as the browser wrote it, or "" where the value had none. */
  readonly stack: string;
}

/** One failure as it is reported, taken from the thrown value when it was
 * raised: nothing that happens to the value afterwards changes it. */
export interface ReportedFailure extends ThrownPart {
  readonly origin: FailureOrigin;
  /** The failures this one names as its cause, the nearest first. */
  readonly causes: readonly ThrownPart[];
}

/** Where an `error` event that carries no error says the failure was. */
export interface FailurePosition {
  readonly message: string;
  readonly filename: string;
  readonly line: number;
  readonly column: number;
}

function isError(value: unknown): value is Error {
  return value instanceof Error;
}

function cut(text: string, limit: number): string {
  return text.length > limit ? text.slice(0, limit) : text;
}

function partOf(error: Error): ThrownPart {
  const name = typeof error.name === "string" ? error.name : "";
  const className: unknown = error.constructor?.name;
  return {
    type: cut(
      name || (typeof className === "string" && className) || "Error",
      TYPE_LIMIT,
    ),
    text: cut(String(error.message ?? ""), TEXT_LIMIT),
    stack: typeof error.stack === "string" ? cut(error.stack, STACK_LIMIT) : "",
  };
}

function causesOf(error: Error): ThrownPart[] {
  const causes: ThrownPart[] = [];
  const seen = new Set<unknown>([error]);
  let cause: unknown = error.cause;
  while (isError(cause) && !seen.has(cause) && causes.length < CAUSE_LIMIT) {
    seen.add(cause);
    causes.push(partOf(cause));
    cause = cause.cause;
  }
  return causes;
}

function kindOf(value: unknown): string {
  if (value === null) return "null";
  if (typeof value !== "object") return typeof value;
  const className: unknown = Object.getPrototypeOf(value)?.constructor?.name;
  return typeof className === "string" && className !== ""
    ? className
    : "object";
}

function typeOfValue(origin: FailureOrigin): string {
  return origin === "onunhandledrejection" ? "UnhandledRejection" : "Error";
}

function readValue(
  value: unknown,
  origin: FailureOrigin,
  position: FailurePosition | undefined,
): ReportedFailure {
  if (isError(value))
    return { origin, ...partOf(value), causes: causesOf(value) };
  if (typeof value === "string")
    return {
      origin,
      type: typeOfValue(origin),
      text: cut(value, TEXT_LIMIT),
      stack: "",
      causes: [],
    };
  if ((value === undefined || value === null) && position !== undefined)
    return {
      origin,
      type: "Error",
      text: cut(position.message, TEXT_LIMIT),
      // In the form the browser writes a frame in, so that what reads a
      // stack reads this one too.
      stack: `Error: ${cut(position.message, TEXT_LIMIT)}\n    at ${position.filename}:${position.line}:${position.column}`,
      causes: [],
    };
  const verb = origin === "onunhandledrejection" ? "rejected with" : "thrown";
  return {
    origin,
    type: typeOfValue(origin),
    text: `A value that is no error was ${verb}: ${kindOf(value)}`,
    stack: "",
    causes: [],
  };
}

/** What is reported of `value`. `position` is what an `error` event said of
 * a failure it carried no error for. It never throws: a value whose members
 * cannot be read is reported as one. */
export function readThrown(
  value: unknown,
  origin: FailureOrigin,
  position?: FailurePosition,
): ReportedFailure {
  try {
    return readValue(value, origin, position);
  } catch {
    return {
      origin,
      type: typeOfValue(origin),
      text: "A thrown value could not be read",
      stack: "",
      causes: [],
    };
  }
}

/** What tells one failure from another: two with the same type, text and
 * stack are the same failure raised again. */
export function fingerprintOf(failure: ReportedFailure): string {
  return `${failure.type}\n${failure.text}\n${failure.stack}`;
}
