import { describe, expect, it } from "vitest";
import type { CreateAttemptFailure, CreateAttemptRequestSummary } from "./create";
import type { FailurePlatform } from "./createFailureCopy";
import { failureCopy, interruptedLine, retryLabel, shortRepository } from "./createFailureCopy";

function request(
  overrides: Partial<CreateAttemptRequestSummary> = {},
): CreateAttemptRequestSummary {
  return {
    display_name: "workspace-1",
    launch_mode: "IMBUE_CLOUD",
    cloud_account: "",
    cloud_account_alias: "",
    cloud_account_backend_label: "",
    backup_provider: "IMBUE_CLOUD",
    region: "US-EAST-VA",
    instance_type: "",
    cpu_count: null,
    memory_gb: null,
    disk_gb: null,
    repository: "https://github.com/imbue-ai/default-workspace-template.git",
    branch: "minds-v0.6.1",
    ...overrides,
  };
}


describe("shortRepository", () => {
  it("trims only the github prefix and .git suffix", () => {
    expect(shortRepository("https://github.com/a/b.git")).toBe("a/b");
    expect(shortRepository("/Users/me/template")).toBe("/Users/me/template");
    expect(shortRepository("https://gitlab.com/a/b.git")).toBe(
      "https://gitlab.com/a/b",
    );
  });
});

describe("failureCopy", () => {
  /** A platform with the user's computer behind it, and one with none. */
  const HERE: FailurePlatform = {
    hasComputer: true,
    hasLocalProviders: true,
    hasAppUpdates: true,
    gettingCurrent: "UPDATE_APP",
  };
  const NO_COMPUTER: FailurePlatform = {
    hasComputer: false,
    hasLocalProviders: false,
    hasAppUpdates: false,
    gettingCurrent: "RELOAD_PAGE",
  };

  function failure(errorKind: string, overrides: Partial<CreateAttemptFailure> = {}): CreateAttemptFailure {
    return { error: "", errorKind, quotaRefusal: null, providerRemediation: "", ...overrides };
  }

  it("says what failed in our words and never repeats the tool's output", () => {
    const copy = failureCopy("alpha", failure(""), request(), HERE);
    expect(copy.message).toBe("Couldn't create alpha. Try again. If this persists, report a bug.");
    expect(copy).toMatchObject({ isRetryOffered: true, isRunHereOffered: false, isUpdateOffered: false });
    expect(failureCopy("", failure(""), null, HERE).message).toContain("Couldn't create the workspace.");
  });

  it("says a workspace that did not take its settings was made, and offers to keep it or remove it, with no Retry", () => {
    const raw = "The new workspace could not apply the settings it was created with: timezone: 'Nowhere' is not a timezone";
    const copy = failureCopy("alpha", failure("SETTINGS_NOT_CONFIRMED", { error: raw }), request(), HERE);
    expect(copy.message).toBe(
      "alpha was created, but it didn't take the settings it was created with. *Select Dismiss to keep it*: " +
        "Imbue Studio writes its settings when you open it, and its Backups page turns its backups on. " +
        "*Select Discard to remove it.*",
    );
    // The workspace exists, so a second create under its name would collide with it.
    expect(copy).toMatchObject({ isRetryOffered: false, isDiscardOffered: true, isUpdateOffered: false });
    // A reason Retry is held changes nothing where no Retry is offered.
    expect(failureCopy("alpha", failure("SETTINGS_NOT_CONFIRMED"), request(), HERE, "Its connection was removed.")).toEqual(copy);
    expect(failureCopy("", failure("SETTINGS_NOT_CONFIRMED"), null, HERE).message).toContain("The workspace was created, but");
    // No other failure leaves a workspace to remove.
    expect(failureCopy("alpha", failure(""), request(), HERE).isDiscardOffered).toBe(false);
    expect(failureCopy("alpha", failure("OUTCOME_UNKNOWN"), request(), HERE).isDiscardOffered).toBe(false);
  });

  it("says a workspace too new for this app was made, in the sentence every such workspace gets, and offers the update", () => {
    const copy = failureCopy("alpha", failure("WORKSPACE_TOO_NEW"), request(), HERE);
    expect(copy.message).toBe(
      "alpha was created. This workspace is on a newer version than this copy of Imbue Studio can work with. " +
        "Update Imbue Studio, then try again. *Select Dismiss to keep the workspace, or Discard to remove it.*",
    );
    expect(copy).toMatchObject({ isRetryOffered: false, isDiscardOffered: true, isUpdateOffered: true });
  });

  it("says a workspace too new for a page to reload was made, where to find it, and offers no second try", () => {
    const copy = failureCopy("alpha", failure("WORKSPACE_TOO_NEW"), null, NO_COMPUTER);
    expect(copy.message).toBe(
      "alpha was created. This workspace is on a newer version than this copy of Imbue Studio can work with. " +
        "Reload this page, then try again. It is listed on the home page in the meantime.",
    );
    expect(copy).toMatchObject({ isRetryOffered: false, isDiscardOffered: false, isUpdateOffered: false });
    expect(copy.message).not.toMatch(/Discard|Dismiss|Update Imbue Studio/);
  });

  it("says a workspace that has not answered was made, and offers to wait for it again", () => {
    const copy = failureCopy("alpha", failure("WORKSPACE_NOT_ANSWERING"), null, NO_COMPUTER);
    expect(copy.message).toBe(
      "alpha was created, but it hasn't answered yet. It may still be starting: *select Try again to wait for it*. " +
        "It is listed on the home page in the meantime.",
    );
    expect(copy).toMatchObject({ isRetryOffered: true, isDiscardOffered: false, isRunHereOffered: false });
  });

  it("says an earlier try or another create may have made the workspace of a taken name, and offers no further try", () => {
    const copy = failureCopy("alpha", failure("NAME_TAKEN"), null, NO_COMPUTER);
    expect(copy.message).toBe(
      "Couldn't create alpha. There's already a workspace called alpha: " +
        "an earlier try or another create may have made it. *Check your workspaces list.*",
    );
    expect(copy).toMatchObject({ isRetryOffered: false, isDiscardOffered: false });
    // A page that knows no name names none, and still sends the user to the list before another create: the name
    // may be one nobody typed, and the workspace may be one an earlier try made.
    const unnamed = failureCopy("", failure("NAME_TAKEN"), null, NO_COMPUTER);
    expect(unnamed.message).toBe(
      "Couldn't create the workspace. Another workspace already has its name: " +
        "an earlier try or another create may have made it. " +
        "*Check your workspaces list, and create it again from home if it isn't there.*",
    );
    expect(unnamed).toMatchObject({ isRetryOffered: false, isDiscardOffered: false });
    // With the attempt's record, Retry reopens the form, where another name is picked.
    expect(failureCopy("alpha", failure("NAME_TAKEN"), request(), HERE)).toMatchObject({
      message: "Couldn't create alpha. There's already a workspace called alpha. *Select Retry and pick a different name.*",
      isRetryOffered: true,
    });
  });

  it("says what a workspace that did not apply its initial data is owed, and offers no second create and no removal", () => {
    const copy = failureCopy("alpha", failure("INITIAL_DATA_NOT_APPLIED"), null, NO_COMPUTER);
    expect(copy.message).toBe(
      "alpha was created, but it didn't take the settings it was created with. It is listed on the home page: " +
        "*open it there to give it your settings, and turn its backups on from its Backup page in Settings*.",
    );
    expect(copy).toMatchObject({ isRetryOffered: false, isDiscardOffered: false, isRunHereOffered: false });
    // The sentence names nothing a platform with no record of the attempt lacks.
    expect(copy.message).not.toMatch(/Discard|Dismiss|Retry/);
  });

  it("words an unreachable provider from the fix the provider named, and falls back when it named none", () => {
    const docker = failureCopy(
      "alpha",
      failure("PROVIDER_UNAVAILABLE", { providerRemediation: "start Docker on ssh://me@spare" }),
      request({ launch_mode: "DOCKER" }),
      HERE,
    );
    expect(docker.message).toBe("Couldn't create alpha. To fix it, *start Docker on ssh://me@spare, then select Retry*.");
    expect(docker.isRetryOffered).toBe(true);
    const unnamed = failureCopy("alpha", failure("PROVIDER_UNAVAILABLE"), request({ launch_mode: "DOCKER" }), HERE);
    expect(unnamed.message).toBe("Couldn't create alpha. Try again. If this persists, report a bug.");
    const checkout = failureCopy("alpha", failure("BRANCH_CHECKOUT_FAILED"), request({ branch: "feature-x" }), HERE);
    expect(checkout.message).toContain("couldn't switch its code to the branch feature-x");
  });

  it("blames a refused clone on the branch only when it named a commit, the one ref the server cannot look up", () => {
    // A missing branch or tag arrives as its own kind, so a refused clone of a named branch is about the repository.
    const namedBranch = failureCopy("alpha", failure("GITHUB_AUTH_REQUIRED"), request({ branch: "v2" }), HERE).message;
    const noBranch = failureCopy("alpha", failure("GIT_AUTH_REQUIRED"), request({ branch: "" }), HERE).message;
    const commit = failureCopy("alpha", failure("GITHUB_AUTH_REQUIRED"), request({ branch: "a".repeat(40) }), HERE).message;
    expect(namedBranch).toContain("the address may be wrong");
    expect(namedBranch).not.toContain("branch");
    expect(noBranch).not.toContain("branch");
    expect(commit).toContain("that commit may not exist");
    expect(failureCopy("alpha", failure("GIT_SSH_AUTH_REQUIRED"), request(), HERE).message).toContain("SSH key");
  });

  it("names the repository and the branch it lacks, with Retry", () => {
    const copy = failureCopy(
      "alpha",
      failure("GIT_REF_NOT_FOUND"),
      request({ repository: "https://github.com/acme/widgets.git", branch: "v9" }),
      HERE,
    );
    expect(copy.message).toBe(
      "Couldn't create alpha. acme/widgets has no branch or tag called v9. *Clear the Branch field to use " +
        "its default branch, or enter one that exists, then select Retry*.",
    );
    expect(copy).toMatchObject({ isRetryOffered: true, isRunHereOffered: false });
  });

  it("asks an account whose sign-in expired to sign in again, and retries after it", () => {
    const copy = failureCopy("alpha", failure("IMBUE_CLOUD_SIGN_IN_REQUIRED"), request(), HERE);
    expect(copy.message).toBe(
      "Couldn't create alpha. Your Imbue sign-in has expired. *Sign in again*, and it will be created as you asked.",
    );
    expect(copy).toMatchObject({ isRetryOffered: true, isRunHereOffered: false, isSignInRequired: true });
  });

  it("offers every Imbue Cloud refusal a run on this computer, Retry only where retrying can help", () => {
    const ways = (errorKind: string) => {
      const { message: _message, ...rest } = failureCopy("alpha", failure(errorKind), request(), HERE);
      return rest;
    };
    // The account can't use Imbue Cloud at all: running here also turns its Imbue Cloud backups and sharing off.
    // Accepting the invite takes the account off the guest plan, so Retry can then go through.
    expect(ways("WAITLISTED")).toEqual({
      isRetryOffered: true,
      isRunHereOffered: true,
      isImbueCloudUnusable: true,
      isUpdateOffered: false,
      isDiscardOffered: false,
      isSignInRequired: false,
    });
    expect(ways("ACCOUNT_SUSPENDED")).toMatchObject({ isRetryOffered: false, isImbueCloudUnusable: true });
    expect(ways("EMAIL_NOT_VERIFIED")).toMatchObject({ isRetryOffered: true, isImbueCloudUnusable: true });
    expect(ways("CLIENT_TOO_OLD")).toEqual({
      isRetryOffered: false,
      isRunHereOffered: true,
      isImbueCloudUnusable: true,
      isUpdateOffered: true,
      isDiscardOffered: false,
      isSignInRequired: false,
    });
    // A limit or a full cloud leaves the account's backups and sharing usable.
    expect(ways("QUOTA_EXCEEDED")).toMatchObject({ isRetryOffered: true, isRunHereOffered: true, isImbueCloudUnusable: false });
    expect(ways("NO_CLOUD_CAPACITY")).toMatchObject({ isRetryOffered: true, isRunHereOffered: true, isImbueCloudUnusable: false });
  });

  it("words Imbue Cloud's refusals for a platform with no computer: its own button, and no run on this computer", () => {
    const messageOf = (errorKind: string, overrides: Partial<CreateAttemptFailure> = {}): string =>
      failureCopy("alpha", failure(errorKind, overrides), null, NO_COMPUTER).message;
    expect(retryLabel(HERE)).toBe("Retry");
    expect(retryLabel(NO_COMPUTER)).toBe("Try again");
    expect(messageOf("EMAIL_NOT_VERIFIED")).toBe(
      "Couldn't create alpha. Verify your email before creating a workspace on Imbue Cloud: *click the link in the " +
        "verification email Imbue Cloud sent you (check your spam folder too), then select Try again*.",
    );
    expect(messageOf("WAITLISTED")).toBe(
      "Couldn't create alpha. Your account is still on the waitlist, so it can't run workspaces on Imbue Cloud yet. " +
        "*Open the invite link in your invitation email and accept the invite, then select Try again*.",
    );
    expect(messageOf("QUOTA_EXCEEDED", { quotaRefusal: { entitlement: "max_total_workspaces", limit: 3 } })).toBe(
      "Couldn't create alpha. You've reached your plan's limit of 3 workspaces on Imbue Cloud. " +
        "*Remove a workspace you no longer need, then select Try again*.",
    );
    // A create with no record of its request names the region in its end.
    expect(messageOf("NO_CLOUD_CAPACITY", { requestedRegion: "US-WEST-OR" })).toBe(
      "Couldn't create alpha. Imbue Cloud is out of capacity in US-WEST-OR right now. Try another region, or " +
        "contact us on Discord or at support@imbue.com.",
    );
    expect(messageOf("NO_CLOUD_CAPACITY")).toBe(
      "Couldn't create alpha. Imbue Cloud is out of capacity in that region right now. Try another region, or " +
        "contact us on Discord or at support@imbue.com.",
    );
    expect(messageOf("ACCOUNT_SUSPENDED")).toBe(
      "Couldn't create alpha. This account is suspended. *If you believe this is a mistake, contact support@imbue.com*.",
    );
    // A page a server serves is brought current by loading it again, and has no updater to open.
    expect(failureCopy("alpha", failure("CLIENT_TOO_OLD"), null, NO_COMPUTER)).toEqual({
      message:
        "Couldn't create alpha. This version of Imbue Studio is too old to create workspaces on Imbue Cloud. " +
        "*Reload this page to get the current version*.",
      isRetryOffered: false,
      isRunHereOffered: false,
      isImbueCloudUnusable: true,
      isUpdateOffered: false,
      isDiscardOffered: false,
      isSignInRequired: false,
    });
    for (const errorKind of ["EMAIL_NOT_VERIFIED", "WAITLISTED", "QUOTA_EXCEEDED", "NO_CLOUD_CAPACITY", "ACCOUNT_SUSPENDED"]) {
      expect(failureCopy("alpha", failure(errorKind), null, NO_COMPUTER).isRunHereOffered).toBe(false);
      expect(messageOf(errorKind)).not.toMatch(/Retry|this computer/);
    }
  });

  it("offers a run on this computer only where a workspace can be made on it", () => {
    const cloudOnly: FailurePlatform = { ...HERE, hasLocalProviders: false };
    const copy = failureCopy("alpha", failure("NO_CLOUD_CAPACITY"), request(), cloudOnly);
    expect(copy.isRunHereOffered).toBe(false);
    expect(copy.message).toBe(
      "Couldn't create alpha. Imbue Cloud is out of capacity in US-EAST-VA right now. Try another region, or " +
        "contact us on Discord or at support@imbue.com.",
    );
    expect(failureCopy("alpha", failure("EMAIL_NOT_VERIFIED"), request(), cloudOnly).message).toContain(
      "then select Retry*.",
    );
  });

  it("names the desktop's button and its run on this computer in Imbue Cloud's refusals", () => {
    expect(failureCopy("alpha", failure("EMAIL_NOT_VERIFIED"), request(), HERE).message).toBe(
      "Couldn't create alpha. Verify your email before creating a workspace on Imbue Cloud: *click the link in the " +
        "verification email Imbue Cloud sent you (check your spam folder too), then select Retry*, or *run this " +
        "workspace on this computer instead*.",
    );
    expect(failureCopy("alpha", failure("CLIENT_TOO_OLD"), request(), HERE).message).toBe(
      "Couldn't create alpha. This version of Imbue Studio is too old to create workspaces on Imbue Cloud. " +
        "*Update Imbue Studio*, or *run this workspace on this computer instead*.",
    );
    expect(failureCopy("alpha", failure("NO_CLOUD_CAPACITY"), request({ region: "US-WEST-OR" }), HERE).message).toBe(
      "Couldn't create alpha. Imbue Cloud is out of capacity in US-WEST-OR right now. Try another region, or " +
        "contact us on Discord or at support@imbue.com, or *run this workspace on this computer instead*.",
    );
    expect(failureCopy("alpha", failure("NO_CLOUD_CAPACITY"), request({ region: "" }), HERE).message).toContain(
      "Imbue Cloud is out of capacity in that region right now.",
    );
  });

  it("says to update an app that has no updater to open, and offers no button for one", () => {
    // The desktop's page in a plain browser: loading it again brings nothing current.
    const noUpdater: FailurePlatform = { ...HERE, hasAppUpdates: false };
    expect(failureCopy("alpha", failure("CLIENT_TOO_OLD"), request(), noUpdater)).toMatchObject({
      message:
        "Couldn't create alpha. This version of Imbue Studio is too old to create workspaces on Imbue Cloud. " +
        "*Update Imbue Studio*, or *run this workspace on this computer instead*.",
      isUpdateOffered: false,
    });
    expect(failureCopy("alpha", failure("WORKSPACE_TOO_NEW"), request(), noUpdater)).toMatchObject({
      message:
        "alpha was created. This workspace is on a newer version than this copy of Imbue Studio can work with. " +
        "Update Imbue Studio, then try again. *Select Dismiss to keep the workspace, or Discard to remove it.*",
      isUpdateOffered: false,
    });
  });

  it("gives a held Retry's reason in place of any step that ends in a retry", () => {
    const reason = "The connection this attempt used was removed, so it can't be retried.";
    for (const errorKind of ["", "NAME_TAKEN", "GIT_REF_NOT_FOUND", "PROVIDER_UNAVAILABLE", "TARGET_UNRESOLVED"]) {
      const message = failureCopy("alpha", failure(errorKind, { providerRemediation: "start Docker" }), request(), HERE, reason)
        .message;
      expect(message).toBe(`Couldn't create alpha. ${reason}`);
    }
    // A create that may have gone through still says so.
    expect(failureCopy("alpha", failure("OUTCOME_UNKNOWN"), request(), HERE, reason).message).toBe(
      `Something went wrong while creating alpha, and Imbue Studio couldn't tell whether the workspace was made. ${reason}`,
    );
    expect(failureCopy("alpha", failure("QUOTA_EXCEEDED"), request(), HERE, reason).message).toBe(
      `Couldn't create alpha. ${reason} You can run this workspace on this computer instead.`,
    );
  });

  it("asks for no retry where none is offered", () => {
    for (const errorKind of ["ACCOUNT_SUSPENDED", "CLIENT_TOO_OLD"]) {
      const copy = failureCopy("alpha", failure(errorKind), request(), HERE);
      expect(copy.isRetryOffered).toBe(false);
      expect(copy.message).not.toMatch(/try again|Retry/i);
    }
  });

  it("names the plan limit that refused the create", () => {
    const copy = failureCopy(
      "alpha",
      failure("QUOTA_EXCEEDED", { quotaRefusal: { entitlement: "max_total_workspaces", limit: 3 } }),
      request(),
      HERE,
    );
    expect(copy.message).toContain("limit of 3 workspaces on Imbue Cloud");
    const limitOfOneSentences = {
      max_remote_workspaces: "limit of 1 running workspace on Imbue Cloud",
      max_total_workspaces: "limit of 1 workspace on Imbue Cloud",
    };
    for (const [entitlement, sentence] of Object.entries(limitOfOneSentences)) {
      const limitOfOne = failureCopy(
        "alpha",
        failure("QUOTA_EXCEEDED", { quotaRefusal: { entitlement, limit: 1 } }),
        request(),
        HERE,
      );
      expect(limitOfOne.message).toContain(sentence);
    }
    const unknownLimit = failureCopy(
      "alpha",
      failure("QUOTA_EXCEEDED", { quotaRefusal: { entitlement: "max_widgets", limit: 3 } }),
      request(),
      HERE,
    );
    expect(unknownLimit.message).toContain("You've reached a limit on your plan.");
  });
});


describe("interruptedLine", () => {
  it("offers a retry and a discard, or says why the retry is held", () => {
    expect(interruptedLine("")).toBe(
      "The app closed while this workspace was being created. You can retry with the same settings or discard " +
        "the partial workspace.",
    );
    expect(interruptedLine("Its connection was removed.")).toBe(
      "The app closed while this workspace was being created. Its connection was removed. You can discard the " +
        "partial workspace.",
    );
  });
});
