// An account's settings document at the connector, read and written from the
// tab: quiet hours, auto-update and its one-time offer's answer,
// whether notifications are on, the keybindings a workspace's apps read, and
// the account's answer on whether the web client reports its errors.
//
// The document is the account's one document of kind `settings`, and its
// metadata's keys are the settings' own names, as the desktop's backend
// keeps them (imbue/minds/desktop_client/settings/schema.py). A write names
// the fields it changes and is merged onto the document as stored; one the
// connector refuses because the document moved is built again on the
// document it answered.
//
// The desktop's backend reads and writes its replica of the same document,
// and account-settings-cases.json at the front end's root holds the cases
// both run: what a stored document resolves to, what a change writes, and
// what is refused.

import type { components } from "../../../generated/connector";
import type {
  AccountSettings,
  AccountSettingsWrite,
} from "../../../models/accountSettings";
import type { AccountSettingsDocument } from "../../account/settingsDocument";
import { connectorResult, createConnectorApi } from "../../connector/api";
import { connectorFailureOf } from "../../connector/failure";
import { ended, moved, writeRebuildingOnRefusal } from "../../rebuiltWrite";
import { isJsonEqual } from "./recordChanges";
import type { ClientResult, Fetcher, JsonObject } from "../../result";

type AccountDocument = components["schemas"]["AccountDocumentModel"];

const SETTINGS_KIND = "settings";
const SETTINGS_DOCUMENT_ID = "default";
const ACTIVE_STATE = "active";
const DELETED_STATE = "deleted";

/** The newest shape of the settings record this build writes. A record at a
 * higher one was written by a newer client: it is read, and never written. */
export const SUPPORTED_SETTINGS_FORMAT = 1;
/** The newest format of an account document this build writes, which the
 * connector locks a document's writes by: one stored above it is a newer
 * client's, as one above `SUPPORTED_SETTINGS_FORMAT` is. */
const SUPPORTED_DOCUMENT_FORMAT = 1;
/** The hours an armed update may start in when the account never chose. */
export const DEFAULT_UPDATE_WINDOW: readonly [number, number] = [2, 5];
/** The settings of an account that never chose any. */
const DEFAULT_SETTINGS: ResolvedAccountSettings = {
  settings_format: SUPPORTED_SETTINGS_FORMAT,
  update_window_start_hour: DEFAULT_UPDATE_WINDOW[0],
  update_window_end_hour: DEFAULT_UPDATE_WINDOW[1],
  auto_update_workspaces: false,
  auto_update_prompt_decision: null,
  notifications_enabled: true,
  keybindings: {},
};
/** The fields a change may name. */
const WRITABLE_FIELDS: ReadonlySet<string> = new Set<
  keyof AccountSettingsWrite
>([
  "update_window_start_hour",
  "update_window_end_hour",
  "auto_update_workspaces",
  "auto_update_prompt_decision",
  "notifications_enabled",
]);
/** The fields of a change that are switches. */
const SWITCH_FIELDS: readonly (keyof AccountSettingsWrite)[] = [
  "auto_update_workspaces",
  "notifications_enabled",
];

const HTTP_BAD_REQUEST = 400;
const HTTP_CONFLICT = 409;
const REVISION_CONFLICT_CODE = "revision_conflict";
const DOCUMENT_FORMAT_TOO_NEW_CODE = "document_format_too_new";

/** The key under which the document holds the account's answer on whether
 * the web client reports its errors: true or false once the account gave
 * one, and no key while it never has. The desktop's settings model does not
 * declare the key, and keeps it as one it does not know
 * (specs/web-desktop-consolidation/phase_5_web_error_reporting.md, ER-D15). */
export const REPORTING_CHOICE_KEY = "web_error_reporting_enabled";

/** Keybinding assignments, by app name then action id. */
export type AccountKeybindings = Record<string, Record<string, string[]>>;

/** The account's settings as resolved: each one's stored value, or its
 * default where the account never chose. */
export interface ResolvedAccountSettings extends AccountSettings {
  readonly keybindings: AccountKeybindings;
}

export interface WebSettingsDocument extends AccountSettingsDocument {
  /** The account's settings as they stand at the connector. */
  read(): Promise<ClientResult<ResolvedAccountSettings>>;
  /** The account's answer on reporting, as it stands at the connector: null
   * while the account never gave one. */
  readReportingChoice(): Promise<ClientResult<boolean | null>>;
  /** Store the account's answer on reporting, and answer it as stored. */
  writeReportingChoice(
    isAllowed: boolean,
  ): Promise<ClientResult<boolean | null>>;
}

export interface WebSettingsDocumentOptions {
  readonly now?: () => number;
  /** Called each time the tab learns what the connector stores of the
   * account's answer on reporting, whatever the document was read or written
   * for. `asOfMs` is when a read was begun, and when a write was answered. */
  readonly onReportingChoiceLearned?: (
    choice: boolean | null,
    asOfMs: number,
  ) => void;
}

function isHour(value: unknown): value is number {
  return (
    typeof value === "number" &&
    Number.isInteger(value) &&
    value >= 0 &&
    value <= 23
  );
}

function isMap(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function isWholeNumber(value: unknown): value is number {
  return typeof value === "number" && Number.isInteger(value);
}

function isSwitch(value: unknown): value is boolean {
  return typeof value === "boolean";
}

function isDecisionOrNone(
  value: unknown,
): value is ResolvedAccountSettings["auto_update_prompt_decision"] {
  return value === null || value === "accepted" || value === "declined";
}

/** The keybindings out of a document's metadata, or null for anything that
 * is not an app to action to chord-list map. */
export function keybindingsOf(raw: unknown): AccountKeybindings | null {
  if (!isMap(raw)) return null;
  const parsed: AccountKeybindings = {};
  for (const [appName, byAction] of Object.entries(raw)) {
    if (!isMap(byAction)) return null;
    const actions: Record<string, string[]> = {};
    for (const [actionId, chords] of Object.entries(byAction)) {
      if (
        !Array.isArray(chords) ||
        chords.some((chord) => typeof chord !== "string")
      )
        return null;
      actions[actionId] = chords as string[];
    }
    parsed[appName] = actions;
  }
  return parsed;
}

/** What a document holds under `key`: the setting's default where it holds
 * nothing, and null where it holds a value the setting does not take. */
function held<Setting>(
  stored: JsonObject,
  key: string,
  fallback: Setting,
  takes: (value: unknown) => value is Setting,
): { value: Setting } | null {
  const value = stored[key];
  if (value === undefined) return { value: fallback };
  return takes(value) ? { value } : null;
}

/** A document's metadata as the settings it holds, each one the account
 * never chose at its default, or null for a document that holds a value its
 * setting does not take: an hour outside the day, a switch that is no
 * boolean, an answer or keybindings of a shape this build does not know. */
function settingsHeldBy(stored: JsonObject): ResolvedAccountSettings | null {
  const format = held(
    stored,
    "settings_format",
    DEFAULT_SETTINGS.settings_format,
    isWholeNumber,
  );
  const start = held(
    stored,
    "update_window_start_hour",
    DEFAULT_SETTINGS.update_window_start_hour,
    isHour,
  );
  const end = held(
    stored,
    "update_window_end_hour",
    DEFAULT_SETTINGS.update_window_end_hour,
    isHour,
  );
  const autoUpdate = held(
    stored,
    "auto_update_workspaces",
    DEFAULT_SETTINGS.auto_update_workspaces,
    isSwitch,
  );
  const decision = held(
    stored,
    "auto_update_prompt_decision",
    DEFAULT_SETTINGS.auto_update_prompt_decision,
    isDecisionOrNone,
  );
  const notifications = held(
    stored,
    "notifications_enabled",
    DEFAULT_SETTINGS.notifications_enabled,
    isSwitch,
  );
  const keybindings =
    stored["keybindings"] === undefined
      ? {}
      : keybindingsOf(stored["keybindings"]);
  if (
    format === null ||
    start === null ||
    end === null ||
    autoUpdate === null ||
    decision === null ||
    notifications === null ||
    keybindings === null
  )
    return null;
  return {
    settings_format: format.value,
    update_window_start_hour: start.value,
    update_window_end_hour: end.value,
    auto_update_workspaces: autoUpdate.value,
    auto_update_prompt_decision: decision.value,
    notifications_enabled: notifications.value,
    keybindings,
  };
}

/** The account's answer on reporting as a document's metadata holds it. A
 * value that is neither true nor false is no answer. */
export function reportingChoiceOf(metadata: JsonObject | null): boolean | null {
  const value = metadata?.[REPORTING_CHOICE_KEY];
  return isSwitch(value) ? value : null;
}

/** A document's metadata as the settings it resolves to. A document that
 * holds one value its setting does not take is read as holding nothing at
 * all. */
export function resolveAccountSettings(
  metadata: JsonObject | null,
): ResolvedAccountSettings {
  return (
    settingsHeldBy(metadata ?? {}) ?? { ...DEFAULT_SETTINGS, keybindings: {} }
  );
}

/** A refusal of the tab's own, which is no answer of any shape. */
function refusal(
  status: number,
  error: string,
  reason: string,
  detail = "",
): ClientResult<never> {
  return {
    ok: false,
    status,
    body: { error, reason, ...(detail === "" ? {} : { detail }) },
  };
}

function savedByNewerClient(detail: string): ClientResult<never> {
  return refusal(
    HTTP_CONFLICT,
    "These settings were saved by a newer version of Imbue Studio; reload the page to change them.",
    "SETTINGS_TOO_NEW",
    detail,
  );
}

/** The record as a write answers it: the settings with no keybindings, which
 * the settings page does not edit. */
function asWritten(metadata: JsonObject | null): AccountSettings {
  const { keybindings: _keybindings, ...settings } =
    resolveAccountSettings(metadata);
  return settings;
}

export function createWebSettingsDocument(
  fetcher: Fetcher,
  options: WebSettingsDocumentOptions = {},
): WebSettingsDocument {
  const api = createConnectorApi(fetcher);
  const now = options.now ?? Date.now;

  function metadataOf(document: AccountDocument | null): JsonObject | null {
    return document === null || document.state === DELETED_STATE
      ? null
      : document.metadata;
  }

  async function stored(): Promise<ClientResult<AccountDocument | null>> {
    const begunAt = now();
    const listed = await connectorResult(
      api.GET("/sync/documents/{kind}", {
        params: { path: { kind: SETTINGS_KIND } },
      }),
    );
    if (!listed.ok) return listed;
    const document =
      listed.body.documents.find(
        (each) => each.doc_id === SETTINGS_DOCUMENT_ID,
      ) ?? null;
    options.onReportingChoiceLearned?.(
      reportingChoiceOf(metadataOf(document)),
      begunAt,
    );
    return { ...listed, body: document };
  }

  /** Merge `named` onto the document as stored, building the write again on
   * the document the connector answers when it refuses one because the
   * document moved. Answers the metadata as written. */
  async function writeNamed(
    named: JsonObject,
  ): Promise<ClientResult<JsonObject>> {
    const read = await stored();
    if (!read.ok) return read;
    return writeRebuildingOnRefusal<
      AccountDocument | null,
      ClientResult<JsonObject>
    >(
      read.body,
      async (current, refusalCount) => {
        const existing = metadataOf(current);
        const format = existing?.["settings_format"];
        if (isWholeNumber(format) && format > SUPPORTED_SETTINGS_FORMAT)
          return ended(
            savedByNewerClient(
              `The stored settings record is format ${format}.`,
            ),
          );
        const documentFormat =
          current?.document_format ?? SUPPORTED_DOCUMENT_FORMAT;
        if (documentFormat > SUPPORTED_DOCUMENT_FORMAT)
          return ended(
            savedByNewerClient(
              `The stored settings document is format ${documentFormat}.`,
            ),
          );
        // Only the fields the write names land: a setting never chosen stays
        // absent from the document, which is what "never chosen" means to it.
        const metadata = {
          ...(existing ?? {}),
          ...named,
          settings_format: SUPPORTED_SETTINGS_FORMAT,
        };
        // Written, such a document would resolve to the defaults, and the
        // change with them.
        if (settingsHeldBy(metadata) === null)
          return ended(
            refusal(
              HTTP_CONFLICT,
              "These settings hold a value this version of Imbue Studio cannot read, so the change was not saved.",
              "SETTINGS_UNREADABLE",
            ),
          );
        // Another client made the same change meanwhile: a write built
        // again on its document would change nothing, and is not sent.
        if (
          refusalCount > 0 &&
          existing !== null &&
          isJsonEqual(metadata, existing)
        ) {
          options.onReportingChoiceLearned?.(
            reportingChoiceOf(existing),
            now(),
          );
          return ended({ ok: true, status: 200, body: existing });
        }
        const stamp = new Date().toISOString();
        const written = await connectorResult(
          api.PUT("/sync/documents/{kind}/{doc_id}", {
            params: {
              path: { kind: SETTINGS_KIND, doc_id: SETTINGS_DOCUMENT_ID },
            },
            // The stamps are the connector's own; it ignores what a request
            // sends for them. The payload is left out, which keeps it.
            body: {
              kind: SETTINGS_KIND,
              doc_id: SETTINGS_DOCUMENT_ID,
              document_format: SUPPORTED_DOCUMENT_FORMAT,
              revision: (current?.revision ?? 0) + 1,
              state: ACTIVE_STATE,
              metadata,
              created_at: current?.created_at ?? stamp,
              updated_at: stamp,
            },
          }),
        );
        if (written.ok) {
          options.onReportingChoiceLearned?.(
            reportingChoiceOf(written.body.metadata),
            now(),
          );
          return ended({
            ok: true,
            status: written.status,
            body: written.body.metadata,
          });
        }
        const failure = connectorFailureOf(written);
        if (
          written.status === HTTP_CONFLICT &&
          failure.code === DOCUMENT_FORMAT_TOO_NEW_CODE
        )
          return ended(savedByNewerClient(failure.message));
        const answered = failure.fields["stored"];
        if (
          written.status !== HTTP_CONFLICT ||
          failure.code !== REVISION_CONFLICT_CODE ||
          answered === null ||
          typeof answered !== "object"
        )
          return ended(written);
        return moved(answered as AccountDocument);
      },
      () =>
        refusal(
          HTTP_CONFLICT,
          "Your settings kept changing while they were saved; the change was not saved. Try again.",
          "CONFLICT",
        ),
    );
  }

  return {
    async read() {
      const read = await stored();
      if (!read.ok) return read;
      return { ...read, body: resolveAccountSettings(metadataOf(read.body)) };
    },

    async put(_accountId, write: AccountSettingsWrite) {
      const sent = Object.entries(write).filter(
        ([, value]) => value !== undefined,
      );
      // A field left out and one sent as null read the same: neither is
      // changed.
      const named = Object.fromEntries(
        sent.filter(([, value]) => value !== null),
      );
      const decision: unknown = named["auto_update_prompt_decision"];
      const isEveryValueTaken =
        SWITCH_FIELDS.every(
          (field) => named[field] === undefined || isSwitch(named[field]),
        ) &&
        (decision === undefined || isDecisionOrNone(decision));
      if (
        sent.some(([field]) => !WRITABLE_FIELDS.has(field)) ||
        !isEveryValueTaken
      )
        return refusal(
          HTTP_BAD_REQUEST,
          "That is no change to these settings.",
          "INVALID_CHANGE",
        );
      const start: unknown = named["update_window_start_hour"];
      const end: unknown = named["update_window_end_hour"];
      if ((start === undefined) !== (end === undefined))
        return refusal(
          HTTP_BAD_REQUEST,
          "Quiet hours need both a start and an end hour",
          "INVALID_WINDOW",
        );
      if (start !== undefined && !(isHour(start) && isHour(end)))
        return refusal(
          HTTP_BAD_REQUEST,
          "Quiet hours start and end on whole hours from 0 to 23.",
          "INVALID_WINDOW",
        );
      if (start !== undefined && start === end)
        return refusal(
          HTTP_BAD_REQUEST,
          "Quiet hours need a start and end that differ.",
          "EMPTY_WINDOW",
        );
      const written = await writeNamed(named);
      return written.ok
        ? { ...written, body: asWritten(written.body) }
        : written;
    },

    async readReportingChoice() {
      const read = await stored();
      if (!read.ok) return read;
      return { ...read, body: reportingChoiceOf(metadataOf(read.body)) };
    },

    async writeReportingChoice(isAllowed) {
      const written = await writeNamed({ [REPORTING_CHOICE_KEY]: isAllowed });
      return written.ok
        ? { ...written, body: reportingChoiceOf(written.body) }
        : written;
    },
  };
}
