// What a request to any server answers with, whichever way it travelled.

/** A JSON object, its fields unchecked until something reads them. */
export type JsonObject = { readonly [key: string]: unknown };

/** A failed request's body: its JSON object, a TextResponseBody for anything
 * else it sent, or null when it sent nothing. */
export type ResponseBody = JsonObject | TextResponseBody | null;

/** Who produced a failure: nobody (no response arrived), the desktop's own
 * backend, or a server a pass-through forwarded the request to. */
export type AnsweredBy = "nobody" | "backend" | "upstream";

/** A request's status (0 when no response arrived) and, when it failed, its
 * body. `answeredBy` is absent on an outcome nothing classified, which reads
 * as the backend's. */
export interface RequestOutcome {
  status: number;
  body: ResponseBody;
  answeredBy?: AnsweredBy;
}

/** What a client method resolves with: the answer when it succeeded, else the
 * failure's outcome. It never rejects. */
export type ClientResult<T> =
  { ok: true; status: number; body: T } | ({ ok: false } & RequestOutcome);

/** A result whose answer nothing has typed yet. */
export type RequestResult = ClientResult<unknown>;

/** How a request reaches one server: the path is the server's own, never a
 * path of whatever carries the request there. */
export type Fetcher = (path: string, init?: RequestInit) => Promise<Response>;

/** A fetcher's answers read into results. */
export type JsonRequester = (
  path: string,
  init?: RequestInit,
) => Promise<RequestResult>;

/** The mark a pass-through puts on every answer it forwards. An answer
 * without it was produced by the desktop's own backend. */
export const UPSTREAM_MARK_HEADER = "X-Imbue-Studio-Passthrough-Upstream";

/** A response body that was not a JSON object (a proxy's or the app-wide
 * 500's plain text), kept under `error` so a caller that shows `error` as the
 * reason still finds it. Unlike a JSON body's `error`, it is never a sentence a
 * route wrote for the user. */
export class TextResponseBody {
  readonly error: string;

  constructor(text: string) {
    this.error = text;
  }
}

export function isJsonObject(value: unknown): value is JsonObject {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

/** A failed response's body as the error helpers read it; null when it sent
 * none (or the body could not be read). */
export async function readResponseBody(
  response: Response,
): Promise<ResponseBody> {
  return bodyFromText(await response.text().catch(() => ""));
}

/** A failed response's body from its text: a JSON object as itself, any other
 * text (JSON that is not an object included, which no route answers with) as a
 * TextResponseBody, and null for "". */
export function bodyFromText(text: string): ResponseBody {
  const parsed = jsonFromText(text);
  if (parsed instanceof TextResponseBody || isJsonObject(parsed)) return parsed;
  return text === "" ? null : new TextResponseBody(text);
}

/** A successful response's body from its text: its JSON, whatever its shape,
 * a TextResponseBody when it is not JSON, and null for "". */
export function jsonFromText(text: string): unknown {
  if (text === "") return null;
  try {
    return JSON.parse(text) as unknown;
  } catch {
    return new TextResponseBody(text);
  }
}

/** A result as the outcome a failure reader takes: a failure as it is, and
 * an answer that turned out to be unusable with its body kept as a failure's
 * would be. */
export function outcomeOf(result: RequestResult): RequestOutcome {
  if (!result.ok) return result;
  const body = result.body;
  if (body === null || body instanceof TextResponseBody || isJsonObject(body))
    return { status: result.status, body };
  return {
    status: result.status,
    body: new TextResponseBody(JSON.stringify(body)),
  };
}

/** Whether a successful answer is JSON a caller can read fields of: not an
 * empty or `null` body, and not text that is no JSON at all. A caller that
 * goes on to read a field treats any other answer as a failure. */
export function isReadableAnswer(body: unknown): boolean {
  return body !== null && !(body instanceof TextResponseBody);
}

/** Who answered a response: the upstream when a pass-through marked it as
 * forwarded, else the backend. */
export function answeredByOf(response: Response): AnsweredBy {
  // A fake response in a test may carry no headers at all.
  const mark = response.headers?.get(UPSTREAM_MARK_HEADER) ?? null;
  return mark === null ? "backend" : "upstream";
}

/** Read a fetcher's answer into a result. A failure to get any response
 * resolves with status 0 and never rejects: callers await this inside void'd
 * async model methods, where a rejection would go unhandled and leave their
 * busy flags set. */
export async function requestJson(
  fetcher: Fetcher,
  path: string,
  init?: RequestInit,
): Promise<RequestResult> {
  try {
    const response = await fetcher(path, init);
    // A success whose body cannot be read carried no answer, so its read
    // failure falls to the catch below; a refusal's status stands without its body.
    if (response.ok) {
      const body = jsonFromText(await response.text());
      return { ok: true, status: response.status, body };
    }
    const body = await readResponseBody(response);
    return {
      ok: false,
      status: response.status,
      body,
      answeredBy: answeredByOf(response),
    };
  } catch {
    return { ok: false, status: 0, body: null, answeredBy: "nobody" };
  }
}
