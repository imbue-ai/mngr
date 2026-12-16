// The desktop's answers about a report: the choice is the install's, which
// the backend keeps, and the backend knows the tier, the release and the
// install's id. The page asks it for every report, so a change of the
// setting holds in every window at that window's next report.

import type {
  PlatformErrorReports,
  ReportingAnswer,
} from "../errorReports/platform";
import { isJsonObject } from "../result";
import type { DesktopTransport } from "./transport";

const ERROR_REPORTING_PATH = "/ui/api/error-reporting";

const DROP: ReportingAnswer = { kind: "DROP" };
const UNKNOWN: ReportingAnswer = { kind: "UNKNOWN" };

function isText(value: unknown): value is string {
  return typeof value === "string";
}

/** What the backend answered, as an answer about a report. An answer of a
 * shape this build cannot read says nothing either way. */
function answerOf(body: unknown): ReportingAnswer {
  if (!isJsonObject(body)) return UNKNOWN;
  const { is_enabled, dsn, environment, release, git_sha, anonymous_user_id } =
    body;
  if (typeof is_enabled !== "boolean") return UNKNOWN;
  if (!is_enabled) return DROP;
  if (dsn === null || dsn === "") return DROP;
  if (
    !isText(dsn) ||
    !isText(environment) ||
    !isText(release) ||
    !isText(anonymous_user_id) ||
    anonymous_user_id === ""
  )
    return UNKNOWN;
  return {
    kind: "SEND",
    destination: {
      dsn,
      environment,
      release,
      client: "desktop",
      userId: anonymous_user_id,
      tags: isText(git_sha) && git_sha !== "" ? { git_sha } : {},
    },
  };
}

export function createDesktopErrorReports(
  transport: DesktopTransport,
): PlatformErrorReports {
  return {
    async ask() {
      const result = await transport.request(ERROR_REPORTING_PATH, {
        credentials: "same-origin",
        // The setting as it stands now, and never an answer kept from before.
        cache: "no-store",
      });
      return result.ok ? answerOf(result.body) : UNKNOWN;
    },
    // A tier is shown to deliver a report from the web client alone.
    probeMarker: () => null,
  };
}
