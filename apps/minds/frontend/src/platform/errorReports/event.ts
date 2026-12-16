// The event a report is sent as. Two things are decided here and nowhere
// else: what is built from a failure, and which parts of an event may leave
// the page (specs/web-desktop-consolidation/phase_5_web_error_reporting.md,
// section 7.5). The second is a list of what is kept, so a part the SDK comes
// to add is not sent until it is listed here.

import type {
  ErrorEvent as SentryErrorEvent,
  Event as SentryEvent,
  Exception,
  StackFrame,
  defaultStackParser,
} from "@sentry/browser";
import type { ReportDestination } from "./platform";
import type { ReportedFailure, ThrownPart } from "./thrown";

type Mechanism = NonNullable<Exception["mechanism"]>;
/** Reads a stack as a browser wrote it into frames, the innermost last. */
export type StackParser = typeof defaultStackParser;

// An address is a scheme, `://`, and what follows up to whatever ends an
// address in running text.
const ADDRESS_PATTERN = /[a-z][a-z0-9+.-]*:\/\/[^\s"'<>()]*/gi;
const QUERY_OR_FRAGMENT_MARK = /[?#]/g;
// A browser writes none of a blank, `"`, `<` and `>` into an address, and
// can write any other character into a query string or a fragment. So a word
// of the others holds the whole of an address that is in it.
const WORD_PATTERN = /[^\s"<>]+/g;
// A query string or a fragment that stands alone: its mark, a name, and `=`.
const NAMED_VALUE_START = /^[?#][^?#&=]+=/;

/** `line` with every address in it cut at its query string or its fragment. */
function cutAbsoluteAddresses(line: string): string {
  return line.replace(ADDRESS_PATTERN, (address) => {
    const cutAt = address.search(QUERY_OR_FRAGMENT_MARK);
    return cutAt === -1 ? address : address.slice(0, cutAt);
  });
}

/** `word` up to where a query string or a fragment begins in it: its first
 * `?` or `#` that a `/` stands before, or that a name and `=` follow. */
function cutWord(word: string): string {
  const firstSlashAt = word.indexOf("/");
  for (const mark of word.matchAll(QUERY_OR_FRAGMENT_MARK)) {
    const isAfterSlash = firstSlashAt !== -1 && firstSlashAt < mark.index;
    if (isAfterSlash || NAMED_VALUE_START.test(word.slice(mark.index)))
      return word.slice(0, mark.index);
  }
  return word;
}

/** `text` with every query string and every fragment cut from it, either of
 * which can carry a token, a code or an id. Whatever is written with a `/` is
 * taken for an address, with or without a scheme or a host. */
export function cutAddresses(text: string): string {
  return text.replace(WORD_PATTERN, cutWord);
}

function cutIfAny(text: string | undefined): string | undefined {
  return text === undefined ? undefined : cutAddresses(text);
}

export interface BuildEventDeps {
  readonly parseStack: StackParser;
  readonly userAgent: string;
}

function exceptionOf(
  part: ThrownPart,
  mechanism: Mechanism,
  parseStack: StackParser,
): Exception {
  const frames = part.stack === "" ? [] : parseStack(part.stack);
  return {
    type: part.type,
    value: part.text,
    mechanism,
    ...(frames.length > 0 ? { stacktrace: { frames } } : {}),
  };
}

/** What an event says of `failure` itself, and nothing of where it goes:
 * the part the SDK's filters read. */
export function failureEvent(
  failure: ReportedFailure,
  parseStack: StackParser,
): SentryEvent {
  const failed = exceptionOf(
    failure,
    { type: failure.origin, handled: false, exception_id: 0 },
    parseStack,
  );
  // Each cause is the cause of the one before it, and Sentry reads the
  // values from the first cause to the failure itself.
  const causes = failure.causes.map((cause, index) =>
    exceptionOf(
      cause,
      {
        type: "chained",
        handled: false,
        source: "cause",
        exception_id: index + 1,
        parent_id: index,
      },
      parseStack,
    ),
  );
  return {
    level: "error",
    exception: { values: [...causes.reverse(), failed] },
  };
}

/** The event of one failure, before the SDK has added what it adds. */
export function buildEvent(
  failure: ReportedFailure,
  destination: ReportDestination,
  deps: BuildEventDeps,
): SentryEvent {
  return {
    ...failureEvent(failure, deps.parseStack),
    tags: { ...destination.tags, client: destination.client },
    user: { id: destination.userId },
    request: { headers: { "User-Agent": deps.userAgent } },
  };
}

// A line of source is the front end's own code as it was built, and holds
// nothing of the page's session: a path written in it stays as written, so
// that the line reads as the file does.
function cutIn(lines: readonly string[] | undefined): string[] | undefined {
  return lines?.map(cutAbsoluteAddresses);
}

/** `source` without the members that are undefined. */
function defined<Members extends object>(source: Members): Members {
  return Object.fromEntries(
    Object.entries(source).filter(([, value]) => value !== undefined),
  ) as Members;
}

function sendableFrame(frame: StackFrame): StackFrame {
  return defined({
    filename: cutIfAny(frame.filename),
    function: cutIfAny(frame.function),
    module: cutIfAny(frame.module),
    lineno: frame.lineno,
    colno: frame.colno,
    in_app: frame.in_app,
    pre_context: cutIn(frame.pre_context),
    context_line:
      frame.context_line === undefined
        ? undefined
        : cutAbsoluteAddresses(frame.context_line),
    post_context: cutIn(frame.post_context),
  });
}

function sendableMechanism(mechanism: Mechanism): Mechanism {
  return defined({
    type: mechanism.type,
    handled: mechanism.handled,
    source: mechanism.source,
    exception_id: mechanism.exception_id,
    parent_id: mechanism.parent_id,
  });
}

function sendableException(exception: Exception): Exception {
  const frames = exception.stacktrace?.frames;
  return defined({
    type: cutIfAny(exception.type),
    value: cutIfAny(exception.value),
    mechanism:
      exception.mechanism === undefined
        ? undefined
        : sendableMechanism(exception.mechanism),
    stacktrace:
      frames === undefined ? undefined : { frames: frames.map(sendableFrame) },
  });
}

function sendableTags(
  tags: SentryEvent["tags"],
): SentryEvent["tags"] | undefined {
  if (tags === undefined) return undefined;
  return Object.fromEntries(
    Object.entries(tags).map(([name, value]) => [
      name,
      typeof value === "string" ? cutAddresses(value) : value,
    ]),
  );
}

/** What any report says of where it comes from and who sent it, whatever
 * it is a report of: those parts of `prepared`, with every address cut. */
export function sendableCommonParts(prepared: SentryEvent) {
  const userAgent = cutIfAny(prepared.request?.headers?.["User-Agent"]);
  return defined({
    event_id: prepared.event_id,
    timestamp: prepared.timestamp,
    platform: prepared.platform,
    level: prepared.level,
    environment: prepared.environment,
    release: prepared.release,
    tags: sendableTags(prepared.tags),
    // The report itself says, whatever the SDK's own default is, that Sentry
    // is to take neither the address it arrives from nor a place derived
    // from that address: an empty location is one Sentry does not fill in.
    user: defined({ id: prepared.user?.id, geo: {} }),
    sdk: defined({
      name: prepared.sdk?.name,
      version: prepared.sdk?.version,
      settings: { infer_ip: "never" as const },
    }),
    request:
      userAgent === undefined
        ? undefined
        : { headers: { "User-Agent": userAgent } },
  });
}

/** The event that leaves the page: a new one that holds the parts of
 * `prepared` a report may hold, with every address cut, and nothing else. */
export function sendableEvent(prepared: SentryEvent): SentryErrorEvent {
  const values = prepared.exception?.values;
  const kept = defined({
    ...sendableCommonParts(prepared),
    exception:
      values === undefined
        ? undefined
        : { values: values.map(sendableException) },
  });
  // An event with no type is an error's.
  return { type: undefined, ...kept };
}
