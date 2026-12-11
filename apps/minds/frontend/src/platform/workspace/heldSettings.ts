// The settings a workspace holds: three things written into it from its
// owning account's settings, through its own routes. The profile snapshot
// its apps read, the timezone it applies when it boots, and the update
// settings its dispatcher arms updates by.
//
// A new workspace has all three from its initial data. A client writes them
// afterwards when it opens a workspace, and when the account's settings
// change while the workspace is reachable. Every write is sent each time and
// can be sent again: the profile route leaves an equal snapshot alone, the
// timezone lands only where none is recorded, and update settings equal to
// the ones stored change nothing, which the write reports.
//
// Three of the update settings are the workspace's own, which its owner sets
// in the workspace's settings: its own answer on auto-update, and its own
// quiet hours, which are set apart from that answer. A write of the account's
// settings leaves all three out, a write of one of the owner's two leaves the
// other out, and the route keeps the stored value of one a request leaves
// out, so no client can wipe an answer the owner gave in another.
//
// The release channel is the workspace's own too, once it holds one: its
// owner changes it on the workspace's Updates page, and a write of the
// account's settings sends back the one stored.

import { TextResponseBody } from "../result";
import type { ClientResult, JsonObject, RequestOutcome } from "../result";
import { isLoginLapsed } from "./refusals";
import type {
  WorkspaceOperation,
  WorkspaceRouteCall,
  WorkspaceRoutes,
} from "./routes";

/** What the owning account's settings say one workspace should hold. */
export interface HeldSettingsSource {
  /** The profile snapshot document to write, whole; null when the client has none to write. */
  readonly profile_snapshot: JsonObject | null;
  /** The release channel this client is on, which a workspace that holds no update settings yet is given. */
  readonly channel: string;
  /** Where the channels' files are read from; "" on a tier that publishes none. */
  readonly feed_base_url: string;
  readonly is_auto_update_enabled: boolean;
  readonly window_start_hour: number;
  readonly window_end_hour: number;
  /** The workspace's own auto-update answer as a client kept it before workspaces held it; null when it kept none. */
  readonly own_auto_update: boolean | null;
  /** The workspace's own hours as that client kept them: both set, or both
   * null when it kept none. */
  readonly own_window_start_hour: number | null;
  readonly own_window_end_hour: number | null;
}

/** The update settings a workspace holds from its owning account. */
interface AccountUpdateSettings {
  readonly channel: string;
  readonly feed_base_url: string;
  readonly is_auto_update_enabled: boolean;
  readonly window_start_hour: number;
  readonly window_end_hour: number;
}

/** The update settings that are the workspace's own, as its route names them. */
interface OwnUpdateSettingsFields {
  /** The workspace's own answer, which wins over the account's; null when it has none. */
  readonly is_auto_update_enabled_here: boolean | null;
  /** The workspace's own hours, which win over the account's: both set, or
   * both null when it has none. */
  readonly window_start_hour_here: number | null;
  readonly window_end_hour_here: number | null;
}

/** The update settings as a workspace stores them. */
export type HeldUpdateSettings = AccountUpdateSettings & OwnUpdateSettingsFields;

/** What the route is sent: a field of the workspace's own that is left out
 * keeps its stored value, and one sent as null is cleared. */
type UpdateSettingsRequest = AccountUpdateSettings &
  Partial<OwnUpdateSettingsFields>;

/** What a workspace's owner set for this workspace alone. Each is left as
 * the workspace holds it when absent. */
export interface OwnUpdateSettings {
  /** On, off, or null to follow the account's setting. */
  readonly isAutoUpdateEnabledHere?: boolean | null;
  /** The quiet hours [start, end) the workspace does its own work in, or
   * null for the account's. */
  readonly windowHere?: readonly [number, number] | null;
}

/** What a page changes of the update settings a workspace holds. */
interface UpdateSettingsChange {
  /** What replaces the settings that are the workspace's own; null leaves them all as they are. */
  readonly own: OwnUpdateSettings | null;
  /** The release channel the workspace moves to; null leaves it on its own. */
  readonly channel: string | null;
}

const NO_CHANGE: UpdateSettingsChange = { own: null, channel: null };

/** What came of one of the three.
 *
 * - WRITTEN: the workspace now holds what was sent.
 * - UNCHANGED: it already held it, and was left as it was.
 * - SKIPPED: nothing was sent. The workspace's template is from before the
 *   part's route, the client had nothing to write, or the call did not ask
 *   for this part.
 * - REFUSED: the route, or this build, refused the write.
 * - FAILED: the route failed, the workspace stopped answering, or what the
 *   write needed could not be read. */
export type HeldSettingsPartOutcome =
  "WRITTEN" | "UNCHANGED" | "SKIPPED" | "REFUSED" | "FAILED";

export interface HeldSettingsPart {
  readonly outcome: HeldSettingsPartOutcome;
  /** Why, for a refusal or a failure, in the route's own words where it gave some; "" otherwise. */
  readonly detail: string;
}

/** What one write came to. A caller that runs in the background reads
 * nothing of it; one that answers a person shows `failureDetail` when it is
 * not "". */
export interface HeldSettingsWrite {
  /** ASKED: the workspace said which routes it serves, and each part says
   * what came of it. NEWER_WORKSPACE and NOT_REACHED: nothing was sent, and
   * every part is SKIPPED. LOGIN_LAPSED: this client's login with what
   * carries its requests has lapsed, so nothing was written, and every part
   * is SKIPPED. */
  readonly reach: "ASKED" | "NEWER_WORKSPACE" | "NOT_REACHED" | "LOGIN_LAPSED";
  readonly profile: HeldSettingsPart;
  readonly timezone: HeldSettingsPart;
  readonly updateSettings: HeldSettingsPart;
  /** What the workspace answered a write of its update settings that it
   * took, whose `state` is its account of its updates as the write left
   * them; absent when no such write was taken. */
  readonly updateSettingsAnswer?: JsonObject;
  /** Why the write did not do all it was asked to: why the workspace was
   * sent nothing, else the detail of the first part that was refused or
   * failed. "" when every part was written, unchanged or skipped. */
  readonly failureDetail: string;
}

export interface WorkspaceHeldSettings {
  /** Write the three into one workspace: callable on its own, for one workspace, by any caller. */
  write(workspaceId: string): Promise<HeldSettingsWrite>;
  /** Set what is this workspace's own of its update settings, which wins
   * over the account's. Only the update settings are written; a SKIPPED
   * `updateSettings` is a workspace on a template from before they were held. */
  setOwnUpdateSettings(
    workspaceId: string,
    own: OwnUpdateSettings,
  ): Promise<HeldSettingsWrite>;
  /** Move this workspace to another release channel. Only the update
   * settings are written; a SKIPPED `updateSettings` is a workspace on a
   * template from before they were held, which follows no channel. */
  setChannel(workspaceId: string, channel: string): Promise<HeldSettingsWrite>;
}

const PROFILE_PATH = "/api/workspace/profile";
const TIMEZONE_PATH = "/api/workspace/timezone";
const UPDATE_PATH = "/api/workspace/update";
const UPDATE_SETTINGS_PATH = "/api/workspace/update/settings";

const SKIPPED: HeldSettingsPart = { outcome: "SKIPPED", detail: "" };
const UNREADABLE_ANSWER =
  "the workspace answered with something this app cannot read";

type OperationWay = "ROUTE" | "OLDER_TEMPLATE";

/** What a browser names when it cannot tell its zone, which no workspace's
 * tz database holds. */
const UNKNOWN_ZONE = "Etc/Unknown";

/** The client's own IANA zone; "" where the browser names none. */
function clientZone(): string {
  return Intl.DateTimeFormat().resolvedOptions().timeZone ?? "";
}

function failed(detail: string): HeldSettingsPart {
  return { outcome: "FAILED", detail };
}

/** What a route's call came to as a part. `read` answers what a 2xx means,
 * or null for one it cannot read. */
function partOfCall<Answer extends object>(
  call: WorkspaceRouteCall<Answer>,
  read: (answer: Answer) => "WRITTEN" | "UNCHANGED" | null,
): HeldSettingsPart {
  switch (call.reach) {
    case "SERVED": {
      if (call.refusal !== null)
        return { outcome: "REFUSED", detail: call.refusal.detail };
      const outcome = call.answer === null ? null : read(call.answer);
      return outcome === null
        ? failed(UNREADABLE_ANSWER)
        : { outcome, detail: "" };
    }
    case "NOT_SERVED":
      return SKIPPED;
    case "NEWER_WORKSPACE":
      return { outcome: "REFUSED", detail: call.failureDetail };
    case "NOT_REACHED":
    case "FAILED":
      return failed(call.failureDetail);
  }
}

/** Whether a write route that says so wrote anything. */
function writtenOrUnchanged(answer: {
  is_written?: unknown;
}): "WRITTEN" | "UNCHANGED" | null {
  if (typeof answer.is_written !== "boolean") return null;
  return answer.is_written ? "WRITTEN" : "UNCHANGED";
}

function isWholeNumber(value: unknown): value is number {
  return typeof value === "number" && Number.isInteger(value);
}

/** The settings a workspace's update read says it holds: null when it holds
 * none, undefined when what it answered is not settings. */
function storedSettingsOf(
  settings: unknown,
): HeldUpdateSettings | null | undefined {
  if (settings === null || settings === undefined) return null;
  if (typeof settings !== "object" || Array.isArray(settings)) return undefined;
  const {
    channel,
    feed_base_url,
    is_auto_update_enabled,
    is_auto_update_enabled_here = null,
    window_start_hour,
    window_end_hour,
    window_start_hour_here = null,
    window_end_hour_here = null,
  } = settings as Record<string, unknown>;
  if (
    typeof channel !== "string" ||
    typeof feed_base_url !== "string" ||
    typeof is_auto_update_enabled !== "boolean" ||
    !(
      is_auto_update_enabled_here === null ||
      typeof is_auto_update_enabled_here === "boolean"
    ) ||
    !isWholeNumber(window_start_hour) ||
    !isWholeNumber(window_end_hour) ||
    !(window_start_hour_here === null || isWholeNumber(window_start_hour_here)) ||
    !(window_end_hour_here === null || isWholeNumber(window_end_hour_here))
  )
    return undefined;
  return {
    channel,
    feed_base_url,
    is_auto_update_enabled,
    is_auto_update_enabled_here,
    window_start_hour,
    window_end_hour,
    window_start_hour_here,
    window_end_hour_here,
  };
}

/** Whether the workspace would hold the same settings after `request` as it
 * holds now: every field the request names is the one stored. A field the
 * request leaves out is one the route leaves as it is. */
function isLeavingSettingsAsStored(
  stored: HeldUpdateSettings,
  request: UpdateSettingsRequest,
): boolean {
  return Object.entries(request).every(
    ([field, value]) => stored[field as keyof HeldUpdateSettings] === value,
  );
}

function sourceFailureDetail(outcome: RequestOutcome): string {
  const body = outcome.body;
  const said =
    body === null || body instanceof TextResponseBody ? null : body.error;
  const why =
    typeof said === "string" && said !== ""
      ? said
      : outcome.status === 0
        ? "no answer came"
        : `HTTP ${outcome.status}`;
  return `the account's settings could not be read: ${why}`;
}

/** The update settings' part of a write, with what the route answered a
 * write it took. */
interface UpdateSettingsWritten {
  readonly part: HeldSettingsPart;
  readonly answer: JsonObject | null;
}

const UPDATE_SETTINGS_SKIPPED: UpdateSettingsWritten = {
  part: SKIPPED,
  answer: null,
};

function writeOf(
  profile: HeldSettingsPart,
  timezone: HeldSettingsPart,
  updateSettings: UpdateSettingsWritten,
): HeldSettingsWrite {
  const unmet = [profile, timezone, updateSettings.part].find(
    (part) => part.outcome === "REFUSED" || part.outcome === "FAILED",
  );
  return {
    reach: "ASKED",
    profile,
    timezone,
    updateSettings: updateSettings.part,
    ...(updateSettings.answer === null
      ? {}
      : { updateSettingsAnswer: updateSettings.answer }),
    failureDetail: unmet?.detail ?? "",
  };
}

function nothingSent(
  reach: "NEWER_WORKSPACE" | "NOT_REACHED" | "LOGIN_LAPSED",
  failureDetail: string,
): HeldSettingsWrite {
  return {
    reach,
    profile: SKIPPED,
    timezone: SKIPPED,
    updateSettings: SKIPPED,
    failureDetail,
  };
}

/** One workspace's writes, which run one after another: the update settings
 * are read before they are written, so two at once could each undo the
 * other's. */
interface Lane {
  /** When everything started for the workspace so far has ended. */
  tail: Promise<unknown>;
  /** The newest write, while it has yet to read the account's settings: a
   * call made now joins it, since it will write what they say now. */
  joinable: Promise<HeldSettingsWrite> | null;
}

/** `source` answers what a workspace's owning account says it should hold.
 * `zone` answers the client's own IANA zone, "" when it is unknown. */
export function createHeldSettings(
  routes: WorkspaceRoutes,
  source: (workspaceId: string) => Promise<ClientResult<HeldSettingsSource>>,
  zone: () => string = clientZone,
): WorkspaceHeldSettings {
  const lanes = new Map<string, Lane>();

  const laneOf = (workspaceId: string): Lane => {
    const kept = lanes.get(workspaceId);
    if (kept !== undefined) return kept;
    const lane: Lane = { tail: Promise.resolve(), joinable: null };
    lanes.set(workspaceId, lane);
    return lane;
  };

  /** Which way each operation goes, or the write that sends nothing: a
   * workspace that is too new, or one that could not be asked, whether for
   * itself or for this client's lapsed login. */
  const waysOf = async (
    workspaceId: string,
    operations: readonly WorkspaceOperation[],
  ): Promise<OperationWay[] | HeldSettingsWrite> => {
    const ways: OperationWay[] = [];
    // One after another: the first asks the workspace its status, and the
    // rest read the answer that one kept.
    for (const operation of operations) {
      const way = await routes.pathFor(workspaceId, operation);
      if (way.path !== "ROUTE" && way.path !== "OLDER_TEMPLATE")
        return nothingSent(way.path, way.failureDetail);
      ways.push(way.path);
    }
    return ways;
  };

  const writeProfile = async (
    workspaceId: string,
    snapshot: JsonObject | null,
  ): Promise<HeldSettingsPart> => {
    if (snapshot === null) return SKIPPED;
    return partOfCall(
      await routes.call<{ is_written?: unknown }>(workspaceId, {
        operation: "profile.write",
        method: "PUT",
        path: PROFILE_PATH,
        body: snapshot,
      }),
      writtenOrUnchanged,
    );
  };

  const writeTimezone = async (
    workspaceId: string,
  ): Promise<HeldSettingsPart> => {
    const name = zone();
    if (name === "" || name === UNKNOWN_ZONE) return SKIPPED;
    return partOfCall(
      await routes.call<{ is_written?: unknown }>(workspaceId, {
        operation: "timezone.write",
        method: "PUT",
        path: TIMEZONE_PATH,
        // Never replacing: a zone the owner chose, or an earlier client
        // recorded, stands.
        body: { zone: name, is_replacing: false },
      }),
      writtenOrUnchanged,
    );
  };

  /** The fields of the workspace's own that a write names. A write of the
   * account's settings names none, so the route keeps what the workspace
   * holds of each. */
  const ownFieldsOf = (
    own: OwnUpdateSettings | null,
    stored: HeldUpdateSettings | null,
    from: HeldSettingsSource,
  ): Partial<OwnUpdateSettingsFields> => {
    if (own !== null)
      return {
        ...(own.isAutoUpdateEnabledHere === undefined
          ? {}
          : { is_auto_update_enabled_here: own.isAutoUpdateEnabledHere }),
        ...(own.windowHere === undefined
          ? {}
          : {
              window_start_hour_here: own.windowHere?.[0] ?? null,
              window_end_hour_here: own.windowHere?.[1] ?? null,
            }),
      };
    // CLEANUP: drop this branch with `own_auto_update` and the two
    // `own_window_*_hour` fields, once no client keeps a workspace's own
    // update settings in a file of its own: a workspace given its first
    // settings takes what its client kept for it, this once.
    if (stored === null && from.own_auto_update !== null)
      return {
        is_auto_update_enabled_here: from.own_auto_update,
        ...(from.own_window_start_hour !== null &&
        from.own_window_end_hour !== null
          ? {
              window_start_hour_here: from.own_window_start_hour,
              window_end_hour_here: from.own_window_end_hour,
            }
          : {}),
      };
    return {};
  };

  const writeUpdateSettings = async (
    workspaceId: string,
    from: HeldSettingsSource,
    change: UpdateSettingsChange,
  ): Promise<UpdateSettingsWritten> => {
    const read = await routes.call<{ settings?: unknown }>(workspaceId, {
      operation: "update.read",
      method: "GET",
      path: UPDATE_PATH,
    });
    if (read.answer === null)
      return { part: partOfCall(read, () => null), answer: null };
    const stored = storedSettingsOf(read.answer.settings);
    if (stored === undefined)
      return { part: failed(UNREADABLE_ANSWER), answer: null };
    const request: UpdateSettingsRequest = {
      // The channel is the workspace's once it holds one: a client that
      // opens it does not move it to its own, and so does not undo a move
      // its owner made on the Updates page.
      channel: change.channel ?? stored?.channel ?? from.channel,
      // A client that knows no feed leaves the workspace the one it holds:
      // without one the workspace stops reading its channel.
      feed_base_url: from.feed_base_url || stored?.feed_base_url || "",
      is_auto_update_enabled: from.is_auto_update_enabled,
      window_start_hour: from.window_start_hour,
      window_end_hour: from.window_end_hour,
      ...ownFieldsOf(change.own, stored, from),
    };
    const isLeftAsStored =
      stored !== null && isLeavingSettingsAsStored(stored, request);
    // CLEANUP: answer UNCHANGED without sending, once no supported desktop
    // ships an update dispatcher of its own. Such a desktop points the
    // workspace's cron line at the one it ships, which arms nothing by
    // itself, and the workspace's route puts its own back with each write.
    const call = await routes.call(workspaceId, {
      operation: "update.settings.write",
      method: "PUT",
      path: UPDATE_SETTINGS_PATH,
      body: { ...request },
    });
    const part = partOfCall(call, () =>
      isLeftAsStored ? "UNCHANGED" : "WRITTEN",
    );
    const isTaken = part.outcome === "WRITTEN" || part.outcome === "UNCHANGED";
    return { part, answer: isTaken ? call.answer : null };
  };

  const writeAll = async (
    workspaceId: string,
    closeToJoiners: () => void,
  ): Promise<HeldSettingsWrite> => {
    const ways = await waysOf(workspaceId, [
      "profile.write",
      "timezone.write",
      "update.settings.write",
    ]);
    closeToJoiners();
    if (!Array.isArray(ways)) return ways;
    const [profileWay, timezoneWay, settingsWay] = ways;
    if (!ways.includes("ROUTE"))
      return writeOf(SKIPPED, SKIPPED, UPDATE_SETTINGS_SKIPPED);
    const asked = await source(workspaceId);
    if (!asked.ok && isLoginLapsed(asked))
      return nothingSent("LOGIN_LAPSED", sourceFailureDetail(asked));
    if (!asked.ok) {
      const unread = failed(sourceFailureDetail(asked));
      return writeOf(
        profileWay === "ROUTE" ? unread : SKIPPED,
        // The zone is the client's own, so it is written all the same.
        timezoneWay === "ROUTE" ? await writeTimezone(workspaceId) : SKIPPED,
        {
          part: settingsWay === "ROUTE" ? unread : SKIPPED,
          answer: null,
        },
      );
    }
    const from = asked.body;
    const [profile, timezone, updateSettings] = await Promise.all([
      profileWay === "ROUTE"
        ? writeProfile(workspaceId, from.profile_snapshot)
        : SKIPPED,
      timezoneWay === "ROUTE" ? writeTimezone(workspaceId) : SKIPPED,
      settingsWay === "ROUTE"
        ? writeUpdateSettings(workspaceId, from, NO_CHANGE)
        : UPDATE_SETTINGS_SKIPPED,
    ]);
    return writeOf(profile, timezone, updateSettings);
  };

  const writeChange = async (
    workspaceId: string,
    change: UpdateSettingsChange,
  ): Promise<HeldSettingsWrite> => {
    const ways = await waysOf(workspaceId, ["update.settings.write"]);
    if (!Array.isArray(ways)) return ways;
    if (ways[0] !== "ROUTE")
      return writeOf(SKIPPED, SKIPPED, UPDATE_SETTINGS_SKIPPED);
    const asked = await source(workspaceId);
    // A status kept from before the login lapsed still names the route: the
    // account's settings are then the first thing the lapse refuses.
    if (!asked.ok && isLoginLapsed(asked))
      return nothingSent("LOGIN_LAPSED", sourceFailureDetail(asked));
    const updateSettings = asked.ok
      ? await writeUpdateSettings(workspaceId, asked.body, change)
      : { part: failed(sourceFailureDetail(asked)), answer: null };
    return writeOf(SKIPPED, SKIPPED, updateSettings);
  };

  const changing = (
    workspaceId: string,
    change: UpdateSettingsChange,
  ): Promise<HeldSettingsWrite> => {
    const lane = laneOf(workspaceId);
    const run = lane.tail.then(() => writeChange(workspaceId, change));
    lane.tail = run;
    return run;
  };

  return {
    write: (workspaceId) => {
      const lane = laneOf(workspaceId);
      if (lane.joinable !== null) return lane.joinable;
      const run = lane.tail.then(() =>
        writeAll(workspaceId, () => {
          lane.joinable = null;
        }),
      );
      lane.joinable = run;
      lane.tail = run;
      return run;
    },
    setOwnUpdateSettings: (workspaceId, own) =>
      changing(workspaceId, { own, channel: null }),
    setChannel: (workspaceId, channel) =>
      changing(workspaceId, { own: null, channel }),
  };
}
