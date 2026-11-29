// The account client on the web: every call is the tab's own, to the
// connector that served the page, as the one account the browser session is
// for. The account's data key is held in the tab.

import type { AccountClient } from "../../account/client";
import { createAccountPlan } from "../../account/plan";
import type { Fetcher, RequestResult } from "../../result";
import { createConnectorApi } from "../../connector/api";
import { connectorFailureOf } from "../../connector/failure";
import { createPlan } from "../../connector/plan";
import {
  connectorRefusal,
  recordRefusal,
  refused,
} from "../lifecycle/failures";
import type { FailedResult } from "../lifecycle/failures";
import {
  createWebAccess,
  dataKeyFailureSentence,
  MASTER_PASSWORD_MIN_LENGTH,
  MASTER_PASSWORD_TOO_SHORT_SENTENCE,
} from "./access";
import type { DataKeyStore } from "./dataKey";
import { createWebDestroyedWorkspaces } from "./destroyedWorkspaces";
import { createWebHeldSettings } from "./heldSettings";
import { sessionFailureSentence } from "./session";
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
  /** The release channel this browser is on. */
  readonly channel?: () => string;
  readonly now?: () => number;
  /** Called once the account has been signed out from this page. */
  readonly onSignedOut: () => void;
  /** Called when a change to the account's records should be shown at once. */
  readonly onRecordsChanged: () => void;
}

function notSignedIn(): FailedResult {
  return refused(HTTP_UNAUTHORIZED, "You are signed out of Imbue Studio.", {
    reason: "NOT_SIGNED_IN",
  });
}

export function createWebAccountClient(deps: WebAccountDeps): AccountClient {
  const { session, dataKey, records, settings } = deps;
  const connectorPlan = createPlan(createConnectorApi(deps.connector));

  return {
    access: createWebAccess(session, dataKey),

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

    lockedAccounts: {
      // The home page's unlock form posts here, for a tab that lost its key
      // after the page was drawn. The form asks nothing about the device, so
      // what the device remembers of the account stays as the gate left it.
      async unlock(password) {
        const accountId = session.accountId();
        if (accountId === "") return notSignedIn();
        const unlocked = await dataKey.unlock(accountId, password, null);
        if (unlocked.ok) return { ok: true, status: 200, body: { ok: true } };
        return unlocked.failure.kind === "REQUEST_FAILED"
          ? { ok: false, ...unlocked.failure.outcome }
          : refused(
              HTTP_UNAUTHORIZED,
              dataKeyFailureSentence(unlocked.failure),
            );
      },
    },

    masterPassword: {
      async change(newPassword) {
        const account = session.current();
        if (account === null)
          return refused(HTTP_UNAUTHORIZED, "No account is signed in.", {
            reason: "NO_ACCOUNTS",
          });
        const answer = (error: string | null): RequestResult => ({
          ok: true,
          status: 200,
          body: {
            ok: error === null,
            results: [
              {
                account: account.email,
                is_ok: error === null,
                ...(error === null ? {} : { error }),
              },
            ],
          },
        });
        // An account on the web always has a master password, so a new one
        // is held to what a first one is, and none is no choice.
        if (newPassword.length < MASTER_PASSWORD_MIN_LENGTH)
          return answer(MASTER_PASSWORD_TOO_SHORT_SENTENCE);
        const changed = await dataKey.rewrapHeldKey(
          account.user_id,
          newPassword,
        );
        if (changed.ok) return answer(null);
        return changed.failure.kind === "REQUEST_FAILED"
          ? { ok: false, ...changed.failure.outcome }
          : answer(dataKeyFailureSentence(changed.failure));
      },
    },

    // Freeing an account's backup space is a desktop operation, so the web
    // has no part of its own to add to the read.
    plan: createAccountPlan({
      source: () => ({
        // Through the session, which the page's account is drawn from: a
        // plan that moved shows there too.
        async account() {
          const read = await session.read();
          if (read.kind === "SIGNED_OUT") return notSignedIn();
          if (read.kind === "UNREACHABLE")
            return { ok: false, ...read.outcome };
          return { ok: true, status: 200, body: read.account };
        },
        backupUsage: () => connectorPlan.backupUsage(),
      }),
    }),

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
