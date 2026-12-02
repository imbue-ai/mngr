// The workspace AI-key mint page's state: the page's context read and the
// mint request, each with the error the page shows when it fails. The key is
// created on the connector, under the account that owns the workspace.

import m from "mithril";
import type { PlatformAdapter } from "../platform/adapter";
import { isUnknownWorkspaceRefusal } from "../platform/connector/workspaceKeys";
import type { WorkspaceKey } from "../platform/connector/workspaceKeys";
import { getPlatform } from "../platform/current";
import { outcomeOf } from "../platform/result";
import type { RequestOutcome, UserFacingError } from "./errors";
import {
  TextResponseBody,
  fallbackErrorSentence,
  responseDetails,
} from "./errors";
import { isReconnectNeeded, reconnectError } from "./reconnect";

export interface AiKeysContext {
  workspace_id: string;
  workspace_display_name: string;
  /** The user id of the account that owns the workspace; "" when none does. */
  account_id: string;
  account_email: string;
  error_message: string;
}

const MINT_FAILED = "Couldn't create a key for this workspace";

/** What a mint says for a workspace no account signed in here owns. The page
 * offers no mint for one: its context read already says so, with the way to
 * link an account. */
const NO_OWNING_ACCOUNT_SENTENCE =
  "This workspace has no associated Imbue account. Associate one on the workspace's settings page first.";

/** The credentials as the workspace's sign-in dialog reads them: one
 * `NAME=value` line for the proxy's address and one for the key. */
export function workspaceCredentialsText(key: WorkspaceKey): string {
  return `ANTHROPIC_BASE_URL=${key.base_url}\nANTHROPIC_API_KEY=${key.key}\n`;
}

/** The error for a mint that failed, and whether it was this window's own
 * login that was refused. */
function mintFailure(outcome: RequestOutcome): {
  error: UserFacingError;
  isWindowLoginLapsed: boolean;
} {
  if (outcome.status === 0) {
    return {
      error: {
        message:
          "Imbue Studio didn't respond. Select Create key again in a moment.",
        details: "No response.",
      },
      isWindowLoginLapsed: false,
    };
  }
  if (isReconnectNeeded(outcome))
    return { error: reconnectError(outcome), isWindowLoginLapsed: true };
  const message = isUnknownWorkspaceRefusal(outcome)
    ? "This workspace isn't known to Imbue Cloud yet. Try again in a moment."
    : fallbackErrorSentence(MINT_FAILED);
  return {
    error: { message, details: responseDetails(outcome) },
    isWindowLoginLapsed: false,
  };
}

export class AiKeysMintModel {
  context: AiKeysContext | null = null;
  loadError: UserFacingError | null = null;
  /** The last load or mint was refused for this window's lapsed login, not a failed request. */
  isWindowLoginLapsed = false;
  isMinting = false;
  hasMintedOnce = false;
  statusMessage = "";
  mintError: UserFacingError | null = null;
  credentialBlob = "";

  private readonly platform: PlatformAdapter;
  private readonly redraw: () => void;

  constructor(
    platform: PlatformAdapter = getPlatform(),
    redraw: () => void = m.redraw,
  ) {
    this.platform = platform;
    this.redraw = redraw;
  }

  async load(workspace: string): Promise<void> {
    this.loadError = null;
    this.isWindowLoginLapsed = false;
    this.context = null;
    this.redraw();
    const result = await this.platform.account.aiKeys.context(workspace);
    const payload = result.ok && result.status === 200 ? result.body : null;
    if (
      payload !== null &&
      typeof payload === "object" &&
      !(payload instanceof TextResponseBody)
    ) {
      this.context = payload as AiKeysContext;
    } else {
      const outcome = outcomeOf(result);
      this.isWindowLoginLapsed = isReconnectNeeded(outcome);
      this.loadError = this.isWindowLoginLapsed
        ? reconnectError(outcome)
        : {
            message: fallbackErrorSentence("Couldn't load this page"),
            details: responseDetails(outcome),
          };
    }
    this.redraw();
  }

  async mint(): Promise<void> {
    const context = this.context;
    if (context === null || this.isMinting) return;
    this.isMinting = true;
    this.statusMessage = "Creating key...";
    this.mintError = null;
    this.isWindowLoginLapsed = false;
    this.redraw();
    const connector =
      context.account_id === ""
        ? null
        : this.platform.connector(context.account_id);
    const result =
      connector === null
        ? null
        : await connector.workspaceKeys.mint(context.workspace_id);
    if (result === null) {
      this.statusMessage = "";
      this.mintError = { message: NO_OWNING_ACCOUNT_SENTENCE, details: "" };
    } else if (!result.ok) {
      this.statusMessage = "";
      const failure = mintFailure(result);
      this.isWindowLoginLapsed = failure.isWindowLoginLapsed;
      this.mintError = failure.error;
    } else if (!isUsableKey(result.body)) {
      this.statusMessage = "";
      // Never the answer itself behind See details: it may hold half a key.
      this.mintError = {
        message: fallbackErrorSentence(MINT_FAILED),
        details: `HTTP ${result.status}`,
      };
    } else {
      const credentials = workspaceCredentialsText(result.body);
      // Always reveal the blob so the user can copy manually if the
      // clipboard write is rejected (insecure context, permissions).
      this.credentialBlob = credentials;
      this.hasMintedOnce = true;
      try {
        await navigator.clipboard.writeText(credentials);
        this.statusMessage =
          "Credentials copied to your clipboard. Paste them into the workspace sign-in dialog.";
      } catch {
        this.statusMessage =
          "Key created. Copy the credentials below and paste them into the workspace sign-in dialog.";
      }
    }
    this.isMinting = false;
    this.redraw();
  }
}

/** Whether a mint's answer carries the values the credentials are written from. */
function isUsableKey(body: Partial<WorkspaceKey> | null): body is WorkspaceKey {
  return (
    typeof body?.key === "string" &&
    body.key !== "" &&
    typeof body.base_url === "string" &&
    body.base_url !== ""
  );
}
