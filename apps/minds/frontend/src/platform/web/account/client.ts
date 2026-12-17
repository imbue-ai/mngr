// The account client on the web: every call is the tab's own, to the
// connector that served the page, as the one account the browser session is
// for. The account's data key is held in the tab.

import type { AccountClient } from "../../account/client";
import type { AccountAccess } from "../../account/access";
import type { AccountReportingChoice } from "../../account/reportingChoice";
import { createAccountPlan } from "../../account/plan";
import { createAccountProfile } from "../../account/profile";
import type { Fetcher } from "../../result";
import { createConnectorApi } from "../../connector/api";
import { connectorFailureOf } from "../../connector/failure";
import { createPlan } from "../../connector/plan";
import { createWebAccessCheck } from "../../connector/webAccess";
import { createProfile } from "../../connector/profile";
import {
  connectorRefusal,
  recordRefusal,
  refused,
} from "../lifecycle/failures";
import type { FailedResult } from "../lifecycle/failures";
import { createWebAccess } from "./access";
import type { DataKeyStore } from "./dataKey";
import { createWebDestroyedWorkspaces } from "./destroyedWorkspaces";
import { createWebHeldSettings } from "./heldSettings";
import { createWebMasterPassword } from "./masterPassword";
import { DESKTOP_DOWNLOAD_PATH, sessionFailureSentence } from "./session";
import type { WebSession } from "./session";
import type { WebSettingsDocument } from "./settingsDocument";
import type { WebWorkspaceRecords } from "./workspaceRecords";

const HTTP_UNAUTHORIZED = 401;
const HTTP_NOT_FOUND = 404;
const HTTP_CONFLICT = 409;
const ACTIVE_STATE = "active";
// The connector's refusal to take the record of a leased machine off the
// list, and the codes the home page words a refused removal by.
const CONNECTOR_LEASE_ACTIVE_CODE = "lease_active";
const LEASE_ACTIVE_CODE = "LEASE_ACTIVE";
const RECORD_TOO_NEW_CODE = "RECORD_TOO_NEW";
const WEB_LOGIN_FLOW_ID = "web";

export interface WebAccountDeps {
  /** Reaches the connector as the signed-in account. */
  readonly connector: Fetcher;
  readonly session: WebSession;
  readonly dataKey: DataKeyStore;
  readonly records: WebWorkspaceRecords;
  readonly settings: WebSettingsDocument;
  /** The account's own choice on whether the web client reports its errors. */
  readonly reportingChoice: AccountReportingChoice;
  /** The release channel this browser is on. */
  readonly channel?: () => string;
  readonly now?: () => number;
  /** Called once the account has been signed out from this page. */
  readonly onSignedOut: () => void;
  /** Takes the browser to another page of the connector's. */
  readonly leaveFor: (url: string) => void;
  /** Called with what each read of the account's gate answered. */
  readonly onAccessRead: (access: AccountAccess) => void;
  /** Called when a change to the account's records should be shown at once. */
  readonly onRecordsChanged: () => void;
  /** Called when the account's name or picture changed, and the session should be read again at once. */
  readonly onIdentityChanged: () => void;
}

function notSignedIn(): FailedResult {
  return refused(HTTP_UNAUTHORIZED, "You are signed out of Imbue Studio.", {
    reason: "NOT_SIGNED_IN",
  });
}

export function createWebAccountClient(deps: WebAccountDeps): AccountClient {
  const { session, dataKey, records, settings } = deps;
  const connectorApi = createConnectorApi(deps.connector);
  const connectorPlan = createPlan(connectorApi);
  const connectorProfile = createProfile(connectorApi, deps.connector);

  return {
    access: createWebAccess(
      session,
      dataKey,
      deps.leaveFor,
      createWebAccessCheck(connectorApi),
      deps.onAccessRead,
    ),

    aiKeys: {
      async context(workspace) {
        const account = session.current();
        if (account === null) return notSignedIn();
        const listed = await records.list();
        if (!listed.ok) return recordRefusal(listed.failure);
        const record = listed.value.find(
          (each) => each.agent_id === workspace || each.host_id === workspace,
        );
        return {
          ok: true,
          status: 200,
          body: {
            workspace_id: record?.agent_id ?? workspace,
            workspace_display_name: record?.display_name ?? "",
            account_id: record === undefined ? "" : account.user_id,
            account_email: record === undefined ? "" : account.email,
            error_message:
              record === undefined
                ? "This workspace is not one of this account's."
                : "",
          },
        };
      },
    },

    destroyedWorkspaces: createWebDestroyedWorkspaces(deps.connector),

    heldSettings: createWebHeldSettings({
      session,
      settings,
      connector: deps.connector,
      channel: deps.channel,
      now: () => new Date((deps.now ?? Date.now)()),
    }),

    masterPassword: createWebMasterPassword({
      connector: deps.connector,
      session,
      dataKey,
      records,
    }),

    // The one account a tab changes is the browser session's, and the feed's
    // next read of the session is what brings its new name or picture to the page.
    profile: createAccountProfile({
      connector: (accountId) => (accountId === session.accountId() ? connectorProfile : null),
      identityChanged: async () => deps.onIdentityChanged(),
    }),

    // Freeing an account's backup space is a desktop operation, so the web
    // has no part of its own to add to the read.
    plan: createAccountPlan({
      source: () => ({
        // The plan and its usage are read here, for the page that shows
        // them: the session's read asks only who is signed in.
        async account() {
          const answered = await connectorPlan.get();
          if (!answered.ok)
            return answered.status === HTTP_UNAUTHORIZED
              ? notSignedIn()
              : answered;
          // The answer names whose plan it is. Another account's than the
          // page was opened for is a session that changed hands, which a
          // read of the session finds and acts on.
          if (answered.body.user_id !== session.accountId())
            await session.read();
          return answered;
        },
        backupUsage: () => connectorPlan.backupUsage(),
      }),
    }),

    reportingChoice: deps.reportingChoice,

    sessions: {
      async signOut() {
        const result = await session.signOut();
        if (!result.ok) return result;
        // The device's keys go with the session, so the master password
        // guards the secrets again for whoever signs in next.
        await dataKey.forget();
        deps.onSignedOut();
        return result;
      },
      chooseAccountUrl: () => session.chooseAccountUrl(),
      desktopDownloadUrl: () => DESKTOP_DOWNLOAD_PATH,
    },

    settingsDocument: settings,

    webLogin: {
      // Signing in is a page of the connector's own. The flow the sign-in
      // model follows is answered as one that is already waiting, so that it
      // opens the page; the flow has landed when the connector answers the
      // account.
      start: () =>
        Promise.resolve({
          ok: true,
          status: 200,
          body: {
            flow_id: WEB_LOGIN_FLOW_ID,
            is_already_running: true,
            login_url: session.signInUrl(),
          },
        }),
      async status(flowId) {
        if (flowId !== WEB_LOGIN_FLOW_ID)
          return refused(HTTP_NOT_FOUND, "No such sign-in is waiting.");
        const read = await session.read();
        if (read.kind === "SIGNED_IN")
          return {
            ok: true,
            status: 200,
            body: {
              state: "done",
              login_url: session.signInUrl(),
              user_id: read.account.user_id,
              email: read.account.email,
            },
          };
        if (read.kind === "UNREACHABLE" && read.outcome.status !== 0)
          return {
            ok: true,
            status: 200,
            body: {
              state: "error",
              error: sessionFailureSentence(read.outcome),
              is_retry_offered: true,
            },
          };
        return {
          ok: true,
          status: 200,
          body: { state: "waiting", login_url: session.signInUrl() },
        };
      },
    },

    workspaceRecords: {
      async remove(hostId) {
        const listed = await records.list();
        if (!listed.ok) return recordRefusal(listed.failure);
        const record = listed.value.find(
          (each) => each.host_id === hostId && each.state === ACTIVE_STATE,
        );
        // A record that is already off the list is what was asked for.
        if (record === undefined)
          return { ok: true, status: 200, body: { ok: true } };
        const retired = await records.retire(record);
        if (!retired.ok) {
          const failure = retired.failure;
          if (failure.kind === "RECORD_TOO_NEW")
            return refused(HTTP_CONFLICT, failure.message, {
              code: RECORD_TOO_NEW_CODE,
            });
          if (failure.kind !== "REQUEST_FAILED") return recordRefusal(failure);
          // The record is not stale: its machine is still leased, and
          // removing the workspace is what gives the machine up.
          return connectorFailureOf(failure.outcome).code ===
            CONNECTOR_LEASE_ACTIVE_CODE
            ? connectorRefusal(failure.outcome, { code: LEASE_ACTIVE_CODE })
            : connectorRefusal(failure.outcome);
        }
        deps.onRecordsChanged();
        return { ok: true, status: 200, body: { ok: true } };
      },
    },
  };
}
