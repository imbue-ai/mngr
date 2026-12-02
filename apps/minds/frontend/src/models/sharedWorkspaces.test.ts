import { describe, expect, it } from "vitest";
import { AccountSharesServers, hostedOf, stopSharing } from "../platform/connector/shares.testing";
import {
  accountEntry,
  forwardedResponse,
  jsonResponse,
  platformOverFetch,
  secondAccountEntry,
  settle,
  sharedWorkspaceRow as row,
} from "../testing";
import { SharedWorkspacesModel, type SharedWorkspacesDeps } from "./sharedWorkspaces";

/** The model's requests answered by servers that hold what makes each account's rows; an account they hold
 * nothing for is one Imbue Cloud fails to read. */
class FakeDeps implements SharedWorkspacesDeps {
  servers = new AccountSharesServers();
  platform = platformOverFetch(
    async (url, init) => this.servers.answer(url, init) ?? jsonResponse({ error: "Not Found" }, 404),
  );
  redrawCount = 0;

  /** The reads of what this computer runs, one for each time an account's shares were listed. */
  listings(): string[] {
    return this.servers.sent.filter((line) => line.endsWith("/hosted"));
  }

  redraw(): void {
    this.redrawCount += 1;
  }
}

/** A share whose workspace was destroyed, which another computer ran. */
function leakedRow(): ReturnType<typeof row> {
  return row({
    host_id: "host-" + "b".repeat(32),
    workspace_id: "agent-gone",
    record_state: "destroyed",
    is_likely_leaked: true,
    is_hosted_here: false,
    device_label: "laptop",
  });
}

describe("SharedWorkspacesModel", () => {
  it("loads one section per signed-in account and counts the leaked rows", async () => {
    const first = accountEntry({ email: "person@example.com" });
    const second = secondAccountEntry();
    const deps = new FakeDeps();
    deps.servers.set(first.user_id, { email: first.email, rows: [row(), leakedRow()] });
    const model = new SharedWorkspacesModel(deps);

    await model.load([first, second]);

    expect(model.isLoaded).toBe(true);
    expect(model.sections.map((section) => section.email)).toEqual([first.email, second.email]);
    expect(model.sections[0].rows).toEqual([
      row({ account_email: first.email }),
      { ...leakedRow(), account_email: first.email },
    ]);
    // The second account's read failed: its section says so without failing the page.
    expect(model.sections[1].rows).toBeNull();
    expect(model.sections[1].failure?.error).toEqual({
      message:
        "Couldn't read this account's shared workspaces from Imbue Cloud. Try again. If this persists, report a bug.",
      details: expect.stringContaining("connector down"),
    });
    expect(model.sections[1].failure?.remedies).toEqual(["retry"]);
    expect(model.rowCount).toBe(2);
    expect(model.leakedCount).toBe(1);
  });

  it("re-reads the shares only when the set of signed-in accounts changes", async () => {
    const first = accountEntry({ email: "person@example.com" });
    const second = secondAccountEntry();
    const deps = new FakeDeps();
    deps.servers.set(first.user_id, { email: first.email, rows: [row()] });
    const model = new SharedWorkspacesModel(deps);

    model.syncAccounts([first]);
    model.syncAccounts([first]);
    await settle();
    expect(deps.listings()).toEqual([hostedOf(first.user_id)]);

    model.syncAccounts([first, second]);
    await settle();
    expect(deps.listings()).toEqual([
      hostedOf(first.user_id),
      hostedOf(first.user_id),
      hostedOf(second.user_id),
    ]);
    expect(model.sections.map((section) => section.email)).toEqual([first.email, second.email]);
  });

  it("removes the share of a workspace that is elsewhere at the connector, and re-reads that section", async () => {
    const account = accountEntry({ email: "person@example.com" });
    const deps = new FakeDeps();
    const gone = leakedRow();
    deps.servers.set(account.user_id, { email: account.email, rows: [row(), gone] });
    const model = new SharedWorkspacesModel(deps);
    await model.load([account]);
    model.armedHostId = gone.host_id;
    deps.servers.sent.length = 0;

    await model.remove(model.sections[0], gone.host_id);

    // This computer runs no such workspace, and says so, before the share is removed where it lives.
    expect(deps.servers.sent.slice(0, 3)).toEqual([
      stopSharing(account.user_id, gone.host_id),
      `GET /shares/${gone.host_id}/status`,
      `DELETE /shares/${gone.host_id}`,
    ]);
    expect(model.armedHostId).toBeNull();
    expect(model.removingHostIds.size).toBe(0);
    expect(model.removeFailure).toBeNull();
    expect(model.sections[0].rows?.map((entry) => entry.host_id)).toEqual([row().host_id]);
  });

  it("leaves the share of a workspace this computer runs to the computer, which stops sharing it", async () => {
    const account = accountEntry({ email: "person@example.com" });
    const deps = new FakeDeps();
    deps.servers.set(account.user_id, { email: account.email, rows: [row(), leakedRow()] });
    const model = new SharedWorkspacesModel(deps);
    await model.load([account]);
    deps.servers.sent.length = 0;

    await model.remove(model.sections[0], row().host_id);

    expect(deps.servers.sent[0]).toBe(stopSharing(account.user_id, row().host_id));
    // Nothing was removed at the connector by the window itself.
    expect(deps.servers.sent.filter((line) => line.startsWith("DELETE /shares/"))).toEqual([]);
    expect(model.removeFailure).toBeNull();
    expect(model.sections[0].rows?.map((entry) => entry.host_id)).toEqual([leakedRow().host_id]);
  });

  it("keeps the row and says the removal failed in our words, with the server's behind the details", async () => {
    const account = accountEntry({ email: "person@example.com" });
    const deps = new FakeDeps();
    deps.servers.set(account.user_id, { email: account.email, rows: [row()] });
    deps.servers.intercept = (line) =>
      line === stopSharing(account.user_id, row().host_id)
        ? jsonResponse(
            { error: "Could not remove this share: the connector is down.", reason: "CONNECTOR_FAILED" },
            502,
          )
        : null;
    const model = new SharedWorkspacesModel(deps);
    await model.load([account]);

    await model.remove(model.sections[0], row().host_id);

    expect(model.removeFailure?.error).toEqual({
      message: "Couldn't remove this share. Try again. If this persists, report a bug.",
      details: expect.stringContaining("the connector is down"),
    });
    expect(model.removeFailure?.isBugReportOffered).toBe(true);
    expect(model.sections[0].rows).toHaveLength(1);
  });

  it("asks an account whose Imbue Cloud sign-in expired to sign in again", async () => {
    const account = accountEntry({ email: "person@example.com" });
    const deps = new FakeDeps();
    deps.servers.set(account.user_id, { email: account.email, rows: [row()] });
    deps.servers.intercept = (line) =>
      line === "GET /shares" ? forwardedResponse({ detail: "Missing Bearer credentials" }, 401) : null;
    const model = new SharedWorkspacesModel(deps);

    await model.load([account]);

    expect(model.sections[0].failure?.error.message).toBe(
      "Your Imbue Cloud sign-in has expired. *Sign in again, then try again.*",
    );
    expect(model.sections[0].failure?.remedies).toEqual(["sign_in"]);
    expect(model.sections[0].failure?.isBugReportOffered).toBe(false);
  });

  it("reads a failed section again on Try again", async () => {
    const account = accountEntry({ email: "person@example.com" });
    const deps = new FakeDeps();
    const model = new SharedWorkspacesModel(deps);
    await model.load([account]);
    expect(model.sections[0].failure).not.toBeNull();
    deps.servers.set(account.user_id, { email: account.email, rows: [row()] });

    await model.reloadSection(model.sections[0]);

    expect(model.sections[0].failure).toBeNull();
    expect(model.sections[0].rows).toHaveLength(1);
  });

  it("reads the device's own account, which has no connector to ask, as not signed in", async () => {
    const deps = new FakeDeps();
    const model = new SharedWorkspacesModel(deps);

    await model.load([accountEntry({ user_id: "local" })]);

    expect(deps.servers.sent).toEqual([]);
    expect(model.sections[0].rows).toBeNull();
    expect(model.sections[0].failure?.error.message).toBe(
      "This account isn't signed in any more. Sign in again to see its shared workspaces.",
    );
    expect(model.sections[0].failure?.remedies).toEqual(["sign_in"]);
  });
});
