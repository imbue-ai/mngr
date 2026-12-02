import type { AccountHeldSettings } from "../../account/heldSettings";
import { isReadableAnswer } from "../../result";
import type { ClientResult, JsonObject } from "../../result";
import type { HeldSettingsSource } from "../../workspace/heldSettings";
import { segment } from "../paths";
import type { DesktopTransport } from "../transport";

function isWholeNumber(value: unknown): value is number {
  return typeof value === "number" && Number.isInteger(value);
}

/** The source out of the backend's answer, or null for anything that is not one. */
function sourceFromBody(body: unknown): HeldSettingsSource | null {
  if (!isReadableAnswer(body) || typeof body !== "object") return null;
  const {
    profile_snapshot,
    channel,
    feed_base_url,
    is_auto_update_enabled,
    window_start_hour,
    window_end_hour,
    own_auto_update,
    own_window_start_hour,
    own_window_end_hour,
  } = body as Record<string, unknown>;
  if (
    typeof profile_snapshot !== "object" ||
    Array.isArray(profile_snapshot) ||
    typeof channel !== "string" ||
    typeof feed_base_url !== "string" ||
    typeof is_auto_update_enabled !== "boolean" ||
    !isWholeNumber(window_start_hour) ||
    !isWholeNumber(window_end_hour) ||
    !(own_auto_update === null || typeof own_auto_update === "boolean") ||
    !(own_window_start_hour === null || isWholeNumber(own_window_start_hour)) ||
    !(own_window_end_hour === null || isWholeNumber(own_window_end_hour)) ||
    (own_window_start_hour === null) !== (own_window_end_hour === null)
  )
    return null;
  return {
    profile_snapshot: profile_snapshot as JsonObject | null,
    channel,
    feed_base_url,
    is_auto_update_enabled,
    window_start_hour,
    window_end_hour,
    own_auto_update,
    own_window_start_hour,
    own_window_end_hour,
  };
}

export function createDesktopHeldSettings(
  transport: DesktopTransport,
): AccountHeldSettings {
  return {
    forWorkspace: async (
      workspaceId,
    ): Promise<ClientResult<HeldSettingsSource>> => {
      const result = await transport.request(
        `/ui/api/workspaces/${segment(workspaceId)}/held-settings`,
        { credentials: "same-origin" },
      );
      if (!result.ok) return result;
      const source = sourceFromBody(result.body);
      if (source === null)
        return {
          ok: false,
          status: result.status,
          body: {
            error: "the app answered with something this page cannot read",
          },
          answeredBy: "backend",
        };
      return { ok: true, status: result.status, body: source };
    },
  };
}
