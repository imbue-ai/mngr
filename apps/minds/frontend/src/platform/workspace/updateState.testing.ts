// A workspace's account of its updates, as its update read and every write
// of its update routes answer it, for a test's fake of a workspace.

import type { UiWorkspaceUpdateFacts } from "../feed/messages";
import type { JsonObject } from "../result";

type HandedOverRowState = NonNullable<UiWorkspaceUpdateFacts["row_state"]>;

/** What a desktop's backend hands over of a workspace on an older template
 * that is a minor release behind the build: the workspace's updates in the
 * shape its own update read would answer, `state` over an idle one, and what
 * only the backend knows beside it. */
export function handedOverRowState(
  overrides: Partial<Omit<HandedOverRowState, "state">> = {},
  state: JsonObject = {},
): HandedOverRowState {
  return {
    state: updateStateDocument({
      installed_version: "minds-v0.3.9",
      settings: null,
      channel_version: null,
      ...state,
    }) as unknown as HandedOverRowState["state"],
    availability: "OUT_OF_DATE",
    unknown_reason: null,
    supported_version: "minds-v0.4.1",
    is_current: true,
    dispatch_failure: null,
    ...overrides,
  };
}

/** The run a workspace shows, with every member its account carries. */
export function updateRunDocument(overrides: JsonObject = {}): JsonObject {
  return {
    started_at: null,
    chat_agent_name: "",
    chat_id: "",
    is_chat_gone: false,
    started_by: null,
    target_ref: "",
    override_ref: "",
    is_holding: false,
    hold_detail: "",
    verdict: null,
    verdict_detail: "",
    in_place_compatible_ref: "",
    updated_to: "",
    recurrence_id: "",
    ...overrides,
  };
}

/** An armed schedule, with every member a workspace's account carries. */
export function updateScheduleDocument(overrides: JsonObject = {}): JsonObject {
  return {
    target_ref: "minds-v0.4.1",
    override_ref: "",
    is_auto_armed: false,
    window_opens_at: null,
    window_closes_at: null,
    last_skip_reason: null,
    last_skip_code: "",
    ...overrides,
  };
}

/** What an idle workspace on minds-v0.3.12, whose release channel is on
 * minds-v0.4.1, answers about its updates. */
export function updateStateDocument(overrides: JsonObject = {}): JsonObject {
  return {
    as_of: 1_800_000_000,
    installed_version: "minds-v0.3.12",
    settings: {
      channel: "stable",
      feed_base_url: "https://updates.example",
      is_auto_update_enabled: true,
      is_auto_update_enabled_here: null,
      window_start_hour: 2,
      window_end_hour: 5,
      window_start_hour_here: null,
      window_end_hour_here: null,
    },
    channel_version: {
      channel: "stable",
      template_ref: "minds-v0.4.1",
      read_at: 1_700_000_000,
      checked_at: 1_700_000_000,
      error: "",
    },
    activity: "IDLE",
    run: null,
    start_failure: null,
    schedule: null,
    needs_sign_in: false,
    is_update_skipped: false,
    will_self_arm: false,
    is_backup_configured: false,
    allowed_actions: ["START", "SCHEDULE", "SKIP"],
    run_record: null,
    last_start: null,
    ...overrides,
  };
}
