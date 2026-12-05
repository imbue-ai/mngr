// Each workspace's timezone beside this computer's: what the Timezone group in
// Workspace settings shows, and what decides whether the titlebar offers to
// switch the workspace to this computer's zone. The workspace inherits a zone
// when it is created; the app offers a switch when the two clocks differ and
// never makes one unasked, and once the user has chosen the workspace's zone
// it stops offering.

import m from "mithril";
import type { PlatformAdapter } from "../platform/adapter";
import { askComputer } from "../platform/adapter";
import { getPlatform } from "../platform/current";
import { errorMessageFromBody } from "./errors";

/** Response shape of GET /ui/api/workspaces/<id>/timezone (ui_api_options.py). */
export interface WorkspaceTimezoneData {
  /** False when the workspace could not be read (stopped, offline). */
  is_available: boolean;
  /** The zone the workspace runs on; "" when unknown. */
  timezone: string;
  is_chosen_by_user: boolean;
  /** This computer's zone; "" when it cannot be determined. */
  computer_timezone: string;
  is_different_from_computer: boolean;
  is_switch_offered: boolean;
  /** What a person calls the workspace's zone; "" when unknown. */
  timezone_name: string;
  /** What a person calls this computer's zone; "" when unknown. */
  computer_timezone_name: string;
  /** The zones the list offers, ordered by their UTC offset now. */
  timezone_choices: TimezoneChoice[];
  /** The choice that keeps the workspace's clock; "" when unknown. */
  selected_timezone_choice: string;
}

export interface TimezoneChoice {
  /** The tz name the workspace is set to. */
  zone: string;
  /** What the list shows: the zone's UTC offset now, then its name. */
  label: string;
}

/** How long a read stands before the workspace is read again. The shell asks
 * on every redraw, each read is a command run in the workspace, and neither
 * its zone nor this computer's changes often. */
export const READ_FRESH_MS = 10 * 60_000;
/** A workspace that could not be read is asked again sooner: it is usually just starting. */
const UNAVAILABLE_READ_FRESH_MS = 30_000;

interface HeldRead {
  data: WorkspaceTimezoneData | null;
  readAtMs: number;
  isLoading: boolean;
}

/** A zone as a person reads it: its name and its local time now. */
export function describeZoneWithLocalTime(
  zone: string,
  name: string,
  now: Date,
): string {
  if (!zone) return "Unknown";
  try {
    const time = new Intl.DateTimeFormat(undefined, {
      timeZone: zone,
      hour: "numeric",
      minute: "2-digit",
    }).format(now);
    return `${name} (${time} now)`;
  } catch {
    return name;
  }
}

/** The titlebar's quiet line for an offered switch. */
export function timezoneSwitchTooltip(data: WorkspaceTimezoneData): string {
  return (
    `This workspace runs on ${data.timezone_name} time, and this computer is on ` +
    `${data.computer_timezone_name}. Open to switch it, or keep it as it is.`
  );
}

export class WorkspaceTimezoneStore {
  private readonly heldByAgentId = new Map<string, HeldRead>();
  private readonly latestReadSerialByAgentId = new Map<string, number>();
  private readSerial = 0;
  private readonly savingAgentIds = new Set<string>();
  private readonly saveErrorByAgentId = new Map<string, string>();
  private readonly platformOverride: PlatformAdapter | null;
  private readonly redrawImpl: () => void;
  private readonly nowMsImpl: () => number;

  constructor(
    dependencies: {
      platform?: PlatformAdapter;
      redraw?: () => void;
      nowMs?: () => number;
    } = {},
  ) {
    this.platformOverride = dependencies.platform ?? null;
    this.redrawImpl = dependencies.redraw ?? (() => m.redraw());
    this.nowMsImpl = dependencies.nowMs ?? Date.now;
  }

  /** The running app's adapter is taken at each request, not when the store is
   * built at boot, so it is the one the page settled on. */
  private platform(): PlatformAdapter {
    return this.platformOverride ?? getPlatform();
  }

  /** The last read for a workspace, or null before one has answered. */
  dataFor(agentId: string): WorkspaceTimezoneData | null {
    return this.heldByAgentId.get(agentId)?.data ?? null;
  }

  isLoading(agentId: string): boolean {
    return this.heldByAgentId.get(agentId)?.isLoading ?? false;
  }

  isSaving(agentId: string): boolean {
    return this.savingAgentIds.has(agentId);
  }

  /** Why the last change failed; "" when it did not. */
  saveErrorFor(agentId: string): string {
    return this.saveErrorByAgentId.get(agentId) ?? "";
  }

  /** Read the workspace's zone unless a recent read still stands or one is in flight. */
  refreshIfStale(agentId: string): void {
    const held = this.heldByAgentId.get(agentId);
    if (held !== undefined) {
      if (held.isLoading) return;
      const freshMs =
        held.data?.is_available === true
          ? READ_FRESH_MS
          : UNAVAILABLE_READ_FRESH_MS;
      if (this.nowMsImpl() - held.readAtMs < freshMs) return;
    }
    void this.refresh(agentId);
  }

  async refresh(agentId: string): Promise<void> {
    const serial = ++this.readSerial;
    this.latestReadSerialByAgentId.set(agentId, serial);
    const previous = this.heldByAgentId.get(agentId);
    this.heldByAgentId.set(agentId, {
      data: previous?.data ?? null,
      readAtMs: previous?.readAtMs ?? 0,
      isLoading: true,
    });
    const result = await askComputer(
      this.platform(),
      "hasComputer",
      (computer) => computer.workspaceSettings.timezone(agentId),
    );
    // A read started before a change can answer after the read that follows
    // it; only the newest read may land, or the old zone would come back.
    if (this.latestReadSerialByAgentId.get(agentId) !== serial) return;
    // A failed request keeps what was known, marked unreadable so it is asked
    // again on the short clock and no switch is offered from a stale read.
    const previousData = this.heldByAgentId.get(agentId)?.data ?? null;
    const data = result.ok
      ? (result.body as WorkspaceTimezoneData)
      : previousData === null
        ? null
        : { ...previousData, is_available: false, is_switch_offered: false };
    this.heldByAgentId.set(agentId, {
      data,
      readAtMs: this.nowMsImpl(),
      isLoading: false,
    });
    this.redrawImpl();
  }

  /**
   * Set the workspace's zone: a named zone as the user's own choice, or null
   * to follow this computer's zone again. Resolves to whether it was applied.
   */
  async setTimezone(agentId: string, zone: string | null): Promise<boolean> {
    this.savingAgentIds.add(agentId);
    this.saveErrorByAgentId.delete(agentId);
    this.redrawImpl();
    const result = await askComputer(
      this.platform(),
      "hasComputer",
      (computer) => computer.workspaceSettings.setTimezone(agentId, zone),
    );
    if (!result.ok) {
      this.savingAgentIds.delete(agentId);
      this.saveErrorByAgentId.set(
        agentId,
        errorMessageFromBody(result.body, `HTTP ${result.status}`),
      );
      this.redrawImpl();
      return false;
    }
    // Saving lasts through the re-read: until it answers, the controls would
    // offer the old zone's choices and a click could undo the change.
    await this.refresh(agentId);
    this.savingAgentIds.delete(agentId);
    this.redrawImpl();
    return true;
  }
}
