// The event a bug report filed from the page is sent as. Two things are
// decided here and nowhere else: what is built from a report, and which
// parts of an event may leave the page for one. The second is a list of what
// is kept, as it is for a report of a failure (`errorReports/event.ts`).
//
// A bug report is found the way the desktop's are: the tag
// `manually_submitted`, a title that begins `[bug report]`, and one document
// under `extra.bug_report` whose members are named as the desktop's backend
// names them (`report_collector.py`).

import type { Event as SentryEvent } from "@sentry/browser";
import { cutAddresses, sendableCommonParts } from "../../errorReports/event";
import type { ReportDestination } from "../../errorReports/platform";

/** The workspace a report is about. */
export interface ReportedWorkspace {
  readonly agentId: string;
  /** What the account's record says of it; null for a workspace the page
   * holds no record of. */
  readonly record: {
    readonly name: string;
    readonly hostId: string;
    readonly providerKind: string;
  } | null;
}

/** One bug report as the page files it. */
export interface FiledBugReport {
  /** What the person wrote; "" for a report sent on an error's details alone. */
  readonly description: string;
  /** What an error display attached: the sentence the person saw and
   * everything under it. "" for none. */
  readonly errorDetails: string;
  readonly isRemoteAccessRequested: boolean;
  readonly isLogsRequested: boolean;
  readonly isTranscriptRequested: boolean;
  /** The signed-in account's address, by which whoever reads the report
   * answers it; "" for a page that does not know who is signed in. */
  readonly accountEmail: string;
  /** Null for a report about the app itself. */
  readonly workspace: ReportedWorkspace | null;
}

/** A file that travels beside the event. */
export interface BugReportAttachment {
  readonly filename: string;
  readonly data: string;
  readonly contentType: string;
}

export const DESCRIPTION_FILE = "description.txt";
export const ERROR_DETAILS_FILE = "error-details.txt";
/** The files a bug report may attach, and no other. */
export const BUG_REPORT_ATTACHMENT_NAMES: ReadonlySet<string> = new Set([
  DESCRIPTION_FILE,
  ERROR_DETAILS_FILE,
]);

/** How much of a text the document holds. Sentry's scrubber replaces a whole
 * text of the document with `[Filtered]` when it finds a word such as "auth"
 * or "token" anywhere in it, so the copy that can be relied on is the
 * attached file, and the one here is only the one that is quick to read. */
export const INLINE_TEXT_MAX_CHARS = 10_000;

const TITLE_MAX_CHARS = 120;
const LINE_BREAK = /\r\n|\r|\n/;
const MANUALLY_SUBMITTED_TAG = "manually_submitted";
const FINGERPRINT_PREFIX = "manual-bug-report";
const DOCUMENT_KEY = "bug_report";
const NO_ARCHIVE_NOTE =
  "a report filed from the web client carries no workspace archive";

/** A report's title: the first line of what the person wrote, else of what
 * the error held, as the desktop's backend titles one. */
export function bugReportTitle(
  description: string,
  errorDetails: string,
): string {
  const said = description.trim() || errorDetails.trim();
  const title = said.split(LINE_BREAK)[0].slice(0, TITLE_MAX_CHARS).trim();
  return title === ""
    ? "[bug report] (no description)"
    : `[bug report] ${title}`;
}

function inlineCopy(text: string, file: string): string {
  return text.length <= INLINE_TEXT_MAX_CHARS
    ? text
    : `${text.slice(0, INLINE_TEXT_MAX_CHARS)}\n[cut here: ${file}, attached to this report, holds all of it]`;
}

export interface BuildBugReportDeps {
  readonly userAgent: string;
  /** The id the event is sent under. */
  readonly eventId: string;
}

/** The event of one bug report, before the SDK has added what it adds. */
export function buildBugReportEvent(
  report: FiledBugReport,
  destination: ReportDestination,
  deps: BuildBugReportDeps,
): SentryEvent {
  const { workspace } = report;
  return {
    level: "info",
    message: bugReportTitle(report.description, report.errorDetails),
    // Each report is an issue of its own. Sentry would otherwise group every
    // report into one, and two reports of one fault are still two people to
    // answer.
    fingerprint: [FINGERPRINT_PREFIX, deps.eventId],
    tags: {
      ...destination.tags,
      client: destination.client,
      [MANUALLY_SUBMITTED_TAG]: "true",
    },
    user: { id: destination.userId },
    request: { headers: { "User-Agent": deps.userAgent } },
    extra: {
      [DOCUMENT_KEY]: {
        description: inlineCopy(report.description, DESCRIPTION_FILE),
        ...(report.errorDetails === ""
          ? {}
          : {
              error_details: inlineCopy(
                report.errorDetails,
                ERROR_DETAILS_FILE,
              ),
            }),
        basics: {
          minds_release_id: destination.release,
          // The page adds this, so it is cut as the request's own copy is.
          platform: cutAddresses(deps.userAgent),
        },
        remote_access_requested: report.isRemoteAccessRequested,
        logs_requested: report.isLogsRequested,
        transcript_requested: report.isTranscriptRequested,
        collection_note: workspace === null ? null : NO_ARCHIVE_NOTE,
        app_diagnostics: {
          signed_in_account_emails:
            report.accountEmail === "" ? [] : [report.accountEmail],
        },
        ...(workspace === null
          ? {}
          : {
              workspace: {
                agent_id: workspace.agentId,
                ...(workspace.record === null
                  ? {}
                  : {
                      agent_name: workspace.record.name,
                      host_id: workspace.record.hostId,
                      provider_name: workspace.record.providerKind,
                    }),
              },
            }),
      },
    },
  };
}

/** What a report attaches: what the person wrote and what the error held,
 * each whole and as written. */
export function bugReportAttachments(
  report: FiledBugReport,
): BugReportAttachment[] {
  return [
    { filename: DESCRIPTION_FILE, data: report.description },
    { filename: ERROR_DETAILS_FILE, data: report.errorDetails },
  ]
    .filter((file) => file.data !== "")
    .map((file) => ({ ...file, contentType: "text/plain" }));
}

/** The event that leaves the page for a bug report: a new one that holds the
 * parts of `prepared` a bug report may hold, and nothing else. The title and
 * the document are the person's own words and what they were shown before
 * they sent it, so both leave as written. */
export function sendableBugReport(prepared: SentryEvent): SentryEvent {
  return {
    ...sendableCommonParts(prepared),
    message: prepared.message,
    fingerprint: prepared.fingerprint,
    extra: { [DOCUMENT_KEY]: prepared.extra?.[DOCUMENT_KEY] },
  };
}
