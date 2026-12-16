// What the page's error reporting asks of the platform it runs on. Whose
// choice governs a report, and where a report goes, differ between the
// platforms; how a report is made does not.

/** The Sentry project a report is for, and the build it is a report of. */
export interface ReportProject {
  /** The address of the Sentry project. */
  readonly dsn: string;
  /** The tier the page belongs to, in Sentry's word for it. */
  readonly environment: string;
  readonly release: string;
}

/** Where a report goes, and what it is marked with. */
export interface ReportDestination extends ReportProject {
  /** Which client sent the report. */
  readonly client: "web" | "desktop";
  /** The random id the client keeps, which no server maps to an account. */
  readonly userId: string;
  /** What else the report is tagged with. */
  readonly tags: Readonly<Record<string, string>>;
}

/** What a platform answers when it is asked about one report.
 *
 * - `SEND`: the choice that governs the page is yes, as far as the platform
 *   can know it now. The report goes to `destination`.
 * - `DROP`: the choice is no, nobody is there to make it, or the page has
 *   nowhere to report to.
 * - `UNKNOWN`: the platform could not find out.
 * - `UNANSWERED`: whoever makes the choice has never made it. A report waits
 *   for them, and is one for `project`. */
export type ReportingAnswer =
  | { readonly kind: "SEND"; readonly destination: ReportDestination }
  | { readonly kind: "DROP" }
  | { readonly kind: "UNKNOWN" }
  | {
      readonly kind: "UNANSWERED";
      readonly project: ReportProject;
      /** Asks whoever makes the choice, once however often it is called,
       * and settles when the page knows what became of the question: true
       * once they have answered, and false once they are no longer there to
       * answer. */
      readonly whenAnswered: () => Promise<boolean>;
    };

export interface PlatformErrorReports {
  /** Whether a report made now may be sent, and where to, from the choice
   * as it stands when asked. It never rejects. */
  ask(): Promise<ReportingAnswer>;
  /** The marker of an uncaught error this page load was asked to raise, to
   * show that its tier delivers a report; null where nothing asked, and on a
   * platform or a tier that has no such trigger. */
  probeMarker(): string | null;
}
