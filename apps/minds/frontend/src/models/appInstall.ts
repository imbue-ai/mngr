// Adding a published app to a workspace the user already has: the install
// page's "Add to a workspace". The desktop client runs the workspace's own
// installer and starts the chat whose install-app skill sets the app up with
// the user (ui_api_app_install.py); the call answers once that chat exists,
// or says what the install came to.

import type { RequestResult, UserFacingError } from "./errors";
import { errorFromSentenceResponse } from "./errors";
import { defaultFetchJson } from "./workspaceOptions";

/** How adding an app ended: the sentence to show, or the refusal with the installer's own words in its details. */
export type AppAddition =
  | { isAdded: true; message: string }
  | { isAdded: false; error: UserFacingError };

const WHAT_FAILED = "Imbue Studio couldn't add the app to this workspace";

/**
 * Install the app at `gitUrl` (at `branch`, or its latest version when that is "") into the workspace
 * `workspaceAgentId`. Resolves when the chat that sets it up has started, which can take minutes.
 */
export async function addAppToWorkspace(
  workspaceAgentId: string,
  gitUrl: string,
  branch: string,
  fetchJson: (url: string, init?: RequestInit) => Promise<RequestResult> = defaultFetchJson,
): Promise<AppAddition> {
  const result = await fetchJson("/ui/api/apps/install", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ workspace_agent_id: workspaceAgentId, git_url: gitUrl, branch }),
  });
  if (!result.ok) return { isAdded: false, error: errorFromSentenceResponse(WHAT_FAILED, result) };
  const message = (result.body as { message?: unknown } | null)?.message;
  return { isAdded: true, message: typeof message === "string" ? message : "The app is installed." };
}
