// A stand-in for Sentry's ingest host: a `fetch` that keeps each envelope it
// was handed, read into its parts, so that a test reads what the real SDK
// sent for a bug report.

export interface ReceivedItem {
  readonly header: Record<string, unknown>;
  /** An attachment's bytes as text, and any other item as the JSON it held. */
  readonly payload: unknown;
}

export interface ReceivedEnvelope {
  readonly url: string;
  readonly referrerPolicy: ReferrerPolicy | undefined;
  readonly credentials: RequestCredentials | undefined;
  readonly header: Record<string, unknown>;
  readonly items: readonly ReceivedItem[];
}

const NEWLINE = 0x0a;

function bytesOf(body: unknown): Uint8Array {
  if (typeof body === "string") return new TextEncoder().encode(body);
  if (body instanceof Uint8Array) return body;
  throw new Error("an envelope is sent as text or as bytes");
}

/** An envelope's header and items. An item that names its length is read by
 * it, since an attachment's bytes may hold a line break. */
export function readEnvelope(
  body: unknown,
): Pick<ReceivedEnvelope, "header" | "items"> {
  const bytes = bytesOf(body);
  const decoder = new TextDecoder();
  let at = 0;
  const line = (): string => {
    const end = bytes.indexOf(NEWLINE, at);
    const stop = end === -1 ? bytes.length : end;
    const text = decoder.decode(bytes.subarray(at, stop));
    at = stop + 1;
    return text;
  };
  const header = JSON.parse(line()) as Record<string, unknown>;
  const items: ReceivedItem[] = [];
  while (at < bytes.length) {
    const itemHeader = JSON.parse(line()) as Record<string, unknown>;
    let text: string;
    if (typeof itemHeader.length === "number") {
      text = decoder.decode(bytes.subarray(at, at + itemHeader.length));
      at += itemHeader.length + 1;
    } else {
      text = line();
    }
    items.push({
      header: itemHeader,
      payload: itemHeader.type === "attachment" ? text : JSON.parse(text),
    });
  }
  return { header, items };
}

/** A `fetch` that keeps each envelope it was handed, and answers each with
 * what `answer` gives: a success when left out. */
export function fakeSentry(
  answer: () => Promise<Response> = async () => new Response("{}"),
): { envelopes: ReceivedEnvelope[]; fetch: typeof fetch } {
  const envelopes: ReceivedEnvelope[] = [];
  return {
    envelopes,
    fetch: async (input, init) => {
      envelopes.push({
        url: String(input),
        referrerPolicy: init?.referrerPolicy,
        credentials: init?.credentials,
        ...readEnvelope(init?.body),
      });
      return answer();
    },
  };
}

/** The event an envelope carries. */
export function eventOf(envelope: ReceivedEnvelope): Record<string, unknown> {
  const item = envelope.items.find((each) => each.header.type === "event");
  if (item === undefined) throw new Error("the envelope carries no event");
  return item.payload as Record<string, unknown>;
}

/** What an envelope attaches, by the name of each file. */
export function attachmentsOf(
  envelope: ReceivedEnvelope,
): Record<string, string> {
  return Object.fromEntries(
    envelope.items
      .filter((each) => each.header.type === "attachment")
      .map((each) => [String(each.header.filename), String(each.payload)]),
  );
}
