// The connector's client API, typed by the description the connector checks
// in. Only the operations the connector lists for the front end exist here,
// so a call to any other does not type-check.

import createClient from "openapi-fetch";
import type { Client } from "openapi-fetch";
import type { paths } from "../../generated/connector";
import { answeredByOf, bodyFromText } from "../result";
import type { ClientResult, Fetcher, ResponseBody } from "../result";

export type ConnectorApi = Client<paths>;

// openapi-fetch builds a Request, which needs an absolute address. The origin
// is never dialled: the fetcher is handed the path, and decides where it goes.
const PLACEHOLDER_ORIGIN = "http://connector.invalid";

/** The connector's operations over a fetcher that reaches the connector. */
export function createConnectorApi(fetcher: Fetcher): ConnectorApi {
  return createClient<paths>({
    baseUrl: PLACEHOLDER_ORIGIN,
    fetch: async (request: Request) => {
      const url = new URL(request.url);
      const isBodiless = request.method === "GET" || request.method === "HEAD";
      return fetcher(`${url.pathname}${url.search}`, {
        method: request.method,
        headers: request.headers,
        body: isBodiless ? undefined : await request.text(),
      });
    },
  });
}

function failureBody(error: unknown): ResponseBody {
  if (error === undefined || error === null) return null;
  if (typeof error === "string") return bodyFromText(error);
  return bodyFromText(JSON.stringify(error));
}

/** One connector call as a result. It never rejects: a request that got no
 * response answers status 0. */
export async function connectorResult<T>(
  call: Promise<{ data?: T; error?: unknown; response: Response }>,
): Promise<ClientResult<T>> {
  try {
    const { data, error, response } = await call;
    if (response.ok)
      return { ok: true, status: response.status, body: data as T };
    return {
      ok: false,
      status: response.status,
      body: failureBody(error),
      answeredBy: answeredByOf(response),
    };
  } catch {
    return { ok: false, status: 0, body: null, answeredBy: "nobody" };
  }
}
