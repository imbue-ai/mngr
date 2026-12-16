// Where this build of the web client reports to. The deploy step builds the
// destination in for the tier it deploys, so a tab needs to ask nobody which
// tier it belongs to. A build made any other way names none, and reports
// nothing.

// Set by the web build's configuration from the deploy step's
// MINDS_WEB_ERROR_REPORT_DSN and MINDS_WEB_ERROR_REPORT_ENVIRONMENT. A build
// made any other way defines neither.
declare const __MINDS_ERROR_REPORT_DSN__: string | undefined;
declare const __MINDS_ERROR_REPORT_ENVIRONMENT__: string | undefined;

export interface BuiltReporting {
  /** The address of the Sentry project of the build's tier. */
  readonly dsn: string;
  /** The tier, in Sentry's word for it. */
  readonly environment: string;
}

/** The environment of the tiers a report may be asked for on, to show that
 * the tier delivers one: development and CI. */
const PROBE_ENVIRONMENT = "development";
const PROBE_PARAMETER = "reporting-probe";
const PROBE_MARKER_UNSAFE = /[^A-Za-z0-9-]/g;
const PROBE_MARKER_MAX_CHARS = 64;

/** Where this build reports to, or null for a build that names nowhere. */
export function builtReporting(): BuiltReporting | null {
  const dsn =
    typeof __MINDS_ERROR_REPORT_DSN__ === "string"
      ? __MINDS_ERROR_REPORT_DSN__
      : "";
  const environment =
    typeof __MINDS_ERROR_REPORT_ENVIRONMENT__ === "string"
      ? __MINDS_ERROR_REPORT_ENVIRONMENT__
      : "";
  return dsn !== "" && environment !== "" ? { dsn, environment } : null;
}

/** The release a report of the deploy `deployId` names. */
export function webReleaseOf(deployId: string): string {
  return `minds-web@${deployId}`;
}

/** The marker the page's address asks an uncaught error to be raised with,
 * cut to what is safe to put in an error's text. Null when the address asks
 * for none, and on every build but one for a development or CI tier. */
export function probeMarkerIn(
  search: string,
  built: BuiltReporting | null,
): string | null {
  if (built?.environment !== PROBE_ENVIRONMENT) return null;
  const asked = new URLSearchParams(search).get(PROBE_PARAMETER);
  if (asked === null) return null;
  const marker = asked
    .replace(PROBE_MARKER_UNSAFE, "")
    .slice(0, PROBE_MARKER_MAX_CHARS);
  return marker === "" ? null : marker;
}
