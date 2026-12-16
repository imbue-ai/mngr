// The web's answers about a report: the choice is the signed-in account's,
// kept in its settings document, and the destination is the one the build
// names (specs/web-desktop-consolidation/phase_5_web_error_reporting.md,
// sections 8.4 and 8.5).

import type { AccountReportingChoice } from "../../account/reportingChoice";
import type {
  PlatformErrorReports,
  ReportProject,
  ReportingAnswer,
} from "../../errorReports/platform";
import type { ClientResult } from "../../result";
import type { WebSession } from "../account/session";
import type {
  WebSettingsDocument,
  WebSettingsDocumentOptions,
} from "../account/settingsDocument";
import { browserIdIn } from "./browserId";
import { CHOICE_FRESH_FOR_MS } from "./choiceRecord";
import type { ChoiceRecord, ChoiceStorage } from "./choiceRecord";
import { probeMarkerIn, webReleaseOf } from "./destination";
import type { BuiltReporting } from "./destination";
import type { ReportingQuestion } from "./question";

const DROP: ReportingAnswer = { kind: "DROP" };
const UNKNOWN: ReportingAnswer = { kind: "UNKNOWN" };
const HTTP_UNAUTHORIZED = 401;

/** A page that reports nothing: its browser keeps nothing for it, so it has
 * no id to report under. */
export const NO_ERROR_REPORTS: PlatformErrorReports = {
  ask: () => Promise.resolve(DROP),
  probeMarker: () => null,
};

export interface WebErrorReportsDeps {
  /** Where the build reports to; null for a build that names nowhere. */
  readonly built: BuiltReporting | null;
  readonly deployId: string;
  readonly session: Pick<WebSession, "current" | "read">;
  readonly settings: Pick<WebSettingsDocument, "readReportingChoice">;
  readonly record: ChoiceRecord;
  readonly question: Pick<ReportingQuestion, "ask">;
  /** Where the browser's id is kept. */
  readonly storage: ChoiceStorage;
  readonly now?: () => number;
  /** The query string of the page's address. */
  readonly search: () => string;
}

/** What a settings document's reads and writes learn of the account's
 * answer, kept for the account the browser is signed in to. An answer that
 * was given ends the question the account was asked. */
export function keepingWhatIsLearned(
  record: ChoiceRecord,
  accountId: () => string,
  question: Pick<ReportingQuestion, "answered">,
): NonNullable<WebSettingsDocumentOptions["onReportingChoiceLearned"]> {
  return (answer, asOfMs) => {
    const signedIn = accountId();
    if (signedIn === "") return;
    record.learn(signedIn, answer, asOfMs);
    if (answer !== null) question.answered(signedIn);
  };
}

export function createWebErrorReports(
  deps: WebErrorReportsDeps,
): PlatformErrorReports {
  const { built, session, record } = deps;
  const now = deps.now ?? Date.now;

  /** The signed-in account's id, "" when nobody is signed in, and null when
   * the connector did not say. */
  async function signedInAccountId(): Promise<string | null> {
    const known = session.current();
    if (known !== null) return known.user_id;
    const read = await session.read();
    if (read.kind === "UNREACHABLE") return null;
    return read.kind === "SIGNED_IN" ? read.account.user_id : "";
  }

  /** The account's answer as the browser may act on it now, or undefined
   * when it could not be learned. */
  async function answerOf(
    accountId: string,
  ): Promise<boolean | null | undefined> {
    const held = record.fresh(accountId);
    if (held !== null) return held.answer;
    const begunAt = now();
    const read = await deps.settings.readReportingChoice();
    if (!read.ok || now() - begunAt > CHOICE_FRESH_FOR_MS) return undefined;
    // What the browser learned since the read was begun is the later word.
    return (record.fresh(accountId) ?? { answer: read.body }).answer;
  }

  return {
    async ask() {
      if (built === null) return DROP;
      const accountId = await signedInAccountId();
      if (accountId === null) return UNKNOWN;
      if (accountId === "" || record.isRefused(accountId)) return DROP;
      const answer = await answerOf(accountId);
      if (answer === undefined) return UNKNOWN;
      // Asked again after the wait: a no asked for meanwhile holds.
      if (answer === false || record.isRefused(accountId)) return DROP;
      const project: ReportProject = {
        dsn: built.dsn,
        environment: built.environment,
        release: webReleaseOf(deps.deployId),
      };
      if (answer === null)
        return {
          kind: "UNANSWERED",
          project,
          whenAnswered: () => deps.question.ask(accountId),
        };
      const userId = browserIdIn(deps.storage);
      if (userId === null) return DROP;
      return {
        kind: "SEND",
        destination: { ...project, client: "web", userId, tags: {} },
      };
    },
    probeMarker: () => probeMarkerIn(deps.search(), built),
  };
}

export interface WebReportingChoiceDeps {
  readonly session: Pick<WebSession, "accountId">;
  readonly settings: Pick<
    WebSettingsDocument,
    "readReportingChoice" | "writeReportingChoice"
  >;
  readonly record: ChoiceRecord;
  readonly question: Pick<ReportingQuestion, "onAsked">;
}

function notSignedInAs(): ClientResult<never> {
  return {
    ok: false,
    status: HTTP_UNAUTHORIZED,
    body: {
      error: "This browser is not signed in to that account.",
      reason: "NOT_SIGNED_IN",
    },
  };
}

/** The account's own choice, read and changed from the tab. Only the
 * signed-in account's is reached: the browser holds no other's session. */
export function createWebReportingChoice(
  deps: WebReportingChoiceDeps,
): AccountReportingChoice {
  const { session, settings, record, question } = deps;
  return {
    async read(accountId) {
      if (accountId !== session.accountId()) return notSignedInAs();
      return settings.readReportingChoice();
    },
    async write(accountId, isAllowed) {
      if (accountId !== session.accountId()) return notSignedInAs();
      // A yes that is asked for ends a no asked for before it, so that
      // whatever acts on the yes the moment it is stored finds no such no.
      if (isAllowed) record.clearRefusal(accountId);
      else record.refuse(accountId);
      const written = await settings.writeReportingChoice(isAllowed);
      // A stored no is what the record says from here on.
      if (written.ok) record.clearRefusal(accountId);
      else if (!isAllowed) record.refusalFailed(accountId);
      return written;
    },
    onLearnedElsewhere: (listener) => record.onLearnedElsewhere(listener),
    onAsked: (listener) => question.onAsked(listener),
  };
}

/** Store a no that was asked for in this browser and that the connector
 * never answered, because the page that asked was closed first. Answers
 * whether one was owed and is now stored. One the connector still does not
 * store stays owed, and holds in this browser meanwhile. */
export async function settleOwedRefusal(
  deps: Pick<WebReportingChoiceDeps, "settings" | "record">,
  accountId: string,
): Promise<boolean> {
  if (!deps.record.isRefusalOwed(accountId)) return false;
  const written = await deps.settings.writeReportingChoice(false);
  if (!written.ok) return false;
  deps.record.clearRefusal(accountId);
  return true;
}
