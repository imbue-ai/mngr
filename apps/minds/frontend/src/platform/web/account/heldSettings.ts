// What the account's settings say a workspace should hold, on the web: the
// profile snapshot built from the account's settings document, the release
// channel this browser is on, where the channels' files are read from, and
// the account's auto-update setting and window.

import type { AccountHeldSettings } from "../../account/heldSettings";
import { requestJson } from "../../result";
import type { ClientResult, Fetcher } from "../../result";
import type { HeldSettingsSource } from "../../workspace/heldSettings";
import { readWebChannel } from "../channel";
import type { WebSession } from "./session";
import type {
  ResolvedAccountSettings,
  WebSettingsDocument,
} from "./settingsDocument";

/** The account's own update settings, as a workspace holds them. */
export interface AccountUpdateSettings {
  readonly is_auto_update_enabled: boolean;
  readonly window_start_hour: number;
  readonly window_end_hour: number;
}

/** What the account's settings say a workspace should hold of its updates. */
export function heldUpdateSettingsOf(
  settings: ResolvedAccountSettings,
): AccountUpdateSettings {
  return {
    is_auto_update_enabled: settings.auto_update_workspaces,
    window_start_hour: settings.update_window_start_hour,
    window_end_hour: settings.update_window_end_hour,
  };
}

/** The update settings a workspace is created with, or null for a window
 * of no length: a workspace refuses one, which would fail its create, and
 * is given the account's settings when it is first opened. */
export function initialUpdateSettingsOf(
  settings: ResolvedAccountSettings,
): AccountUpdateSettings | null {
  return settings.update_window_start_hour === settings.update_window_end_hour
    ? null
    : heldUpdateSettingsOf(settings);
}

/** The shape of the snapshot this build writes, which the template pins
 * (workspace_profile_contract.json) and the desktop's backend writes too. */
export const PROFILE_SNAPSHOT_FORMAT = 1;
/** Who a snapshot written from a browser says wrote it. */
const WRITTEN_BY_WEB = "web";

const VERSION_PATH = "/version";

const NOT_SIGNED_IN: ClientResult<HeldSettingsSource> = {
  ok: false,
  status: 401,
  body: { error: "You are signed out of Imbue Studio." },
};

export interface WebHeldSettingsDeps {
  readonly session: WebSession;
  readonly settings: WebSettingsDocument;
  /** Reaches the connector that served the page. */
  readonly connector: Fetcher;
  /** The release channel this browser is on. */
  readonly channel?: () => string;
  readonly now?: () => Date;
}

export function createWebHeldSettings(
  deps: WebHeldSettingsDeps,
): AccountHeldSettings {
  // The tier's release feed does not move while a tab is open, so it is
  // asked for once; a connector that could not say is asked again.
  let feedBaseUrl: Promise<string | null> | null = null;

  function readFeedBaseUrl(): Promise<string | null> {
    feedBaseUrl ??= requestJson(deps.connector, VERSION_PATH).then((answer) => {
      const named = answer.ok
        ? (answer.body as { update_feed_base_url?: unknown } | null)
            ?.update_feed_base_url
        : undefined;
      if (typeof named === "string") return named;
      feedBaseUrl = null;
      return null;
    });
    return feedBaseUrl;
  }

  return {
    async forWorkspace() {
      const account = deps.session.current();
      if (account === null) return NOT_SIGNED_IN;
      const [settings, feed] = await Promise.all([
        deps.settings.read(),
        readFeedBaseUrl(),
      ]);
      if (!settings.ok) return settings;
      if (feed === null)
        return {
          ok: false,
          status: 502,
          body: {
            error:
              "Imbue Studio did not say where its release channels are published.",
          },
        };
      return {
        ok: true,
        status: 200,
        body: {
          // The owner's user id is the account id: the web shows one
          // account, and a workspace it acts on is that account's.
          profile_snapshot: {
            snapshot_format: PROFILE_SNAPSHOT_FORMAT,
            account_id: account.user_id,
            owner_user_id: account.user_id,
            written_at: (deps.now ?? (() => new Date()))().toISOString(),
            written_by: WRITTEN_BY_WEB,
            keybindings: settings.body.keybindings,
          },
          channel: (deps.channel ?? readWebChannel)(),
          feed_base_url: feed,
          ...heldUpdateSettingsOf(settings.body),
          // The web never kept what is a workspace's own outside the workspace.
          own_auto_update: null,
          own_window_start_hour: null,
          own_window_end_hour: null,
        },
      };
    },
  };
}
