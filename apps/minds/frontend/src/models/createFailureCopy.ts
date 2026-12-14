// What the creation page says when a create did not finish: the failure sentence and the ways forward that fit
// its cause, and the notice for an attempt the app closed on. Pure functions over the attempt detail, so the page
// says the same thing for a live attempt and for one read back from its record.

import type { CreateAttemptFailure, CreateAttemptQuotaRefusal, CreateAttemptRequestSummary } from "./create";
import type { Capabilities } from "../platform/capabilities";
import { newerWorkspaceSentence } from "../platform/workspace/routes";
import type { GettingCurrent } from "../platform/workspace/routes";
import { fallbackErrorSentence } from "./errors";

const INTERRUPTED_LEAD = "The app closed while this workspace was being created.";

/** The interrupted attempt's notice; with a held Retry, why it can't be retried in place of the offer to. */
export function interruptedLine(retryUnavailableReason: string): string {
  return retryUnavailableReason === ""
    ? `${INTERRUPTED_LEAD} You can retry with the same settings or discard the partial workspace.`
    : `${INTERRUPTED_LEAD} ${retryUnavailableReason} You can discard the partial workspace.`;
}

/** What the failure notice says, and which ways forward fit it. Report a bug is always offered. */
export interface FailureCopy {
  message: string;
  /** Retry can help, possibly once the person deals with the cause outside Imbue Studio. */
  isRetryOffered: boolean;
  /** Imbue Cloud refused the create, and the workspace can be run on this computer instead. */
  isRunHereOffered: boolean;
  /** The account can't use Imbue Cloud at all, so running here turns its Imbue Cloud backups and sharing off. */
  isImbueCloudUnusable: boolean;
  /** This version is too old for Imbue Cloud, or for the template of the workspace the create made, and the app
   * has an updater: updating Imbue Studio is a way forward. */
  isUpdateOffered: boolean;
  /** The account's Imbue Cloud sign-in has expired, so Retry signs in again first. */
  isSignInRequired: boolean;
  /** The create made its workspace before it failed, so removing the workspace is a way forward. */
  isDiscardOffered: boolean;
}

/** What of a platform a failed create's sentence and ways forward depend on. */
export interface FailurePlatform extends Pick<Capabilities, "hasComputer" | "hasLocalProviders" | "hasAppUpdates"> {
  /** How the platform's client gets current, which the sentence of a client that is behind names. An app with
   * no updater to open (`hasAppUpdates`) is still brought current by updating it. */
  readonly gettingCurrent: GettingCurrent;
}

/** What the button that tries a failed create again reads. With the attempt's
 * record on the user's computer it reopens the create form; with no record
 * the same create is tried again. */
export function retryLabel(capabilities: Pick<Capabilities, "hasComputer">): string {
  return capabilities.hasComputer ? "Retry" : "Try again";
}

/** A full commit id, which the Branch field also takes. */
const FULL_COMMIT_SHA = /^[0-9a-f]{40}$/;

/** A plan limit as the person would count it, by the connector's entitlement name. */
function planLimitPhrase(refusal: CreateAttemptQuotaRefusal | null): string {
  if (refusal === null) return "You've reached a limit on your plan.";
  const limit = refusal.limit.toLocaleString("en-US");
  const workspaces = refusal.limit === 1 ? "workspace" : "workspaces";
  switch (refusal.entitlement) {
    case "max_remote_workspaces":
      return `You've reached your plan's limit of ${limit} running ${workspaces} on Imbue Cloud.`;
    case "max_total_workspaces":
      return `You've reached your plan's limit of ${limit} ${workspaces} on Imbue Cloud.`;
    case "max_active_machine_units":
      return `You've reached your plan's limit of ${limit} GB of memory across your running workspaces.`;
    case "max_total_machine_disk_gb":
      return `You've reached your plan's limit of ${limit} GB of workspace storage.`;
    default:
      return "You've reached a limit on your plan.";
  }
}

/**
 * The failure notice for a create attempt: "Couldn't create <name>." and a
 * sentence for the cause when the server recognised one (`errorKind`), else
 * the fallback. The raw error never goes in the sentence; the page keeps it
 * behind See details. A non-empty `retryUnavailableReason` holds Retry, so the
 * sentence gives that reason instead of a step that ends in Retry.
 */
export function failureCopy(
  workspaceName: string,
  failure: CreateAttemptFailure,
  request: CreateAttemptRequestSummary | null,
  platform: FailurePlatform,
  retryUnavailableReason = "",
): FailureCopy {
  const copy = causeCopy(workspaceName, failure, request, platform);
  if (!copy.isRetryOffered || retryUnavailableReason === "") return copy;
  const name = workspaceName || "the workspace";
  const lead = failure.errorKind === "OUTCOME_UNKNOWN" ? outcomeUnknownLead(name) : `Couldn't create ${name}.`;
  const runHere = copy.isRunHereOffered ? " You can run this workspace on this computer instead." : "";
  return { ...copy, message: `${lead} ${retryUnavailableReason}${runHere}` };
}

function outcomeUnknownLead(name: string): string {
  return `Something went wrong while creating ${name}, and Imbue Studio couldn't tell whether the workspace was made.`;
}

function notTakenLead(workspaceName: string): string {
  return `${workspaceName || "The workspace"} was created, but it didn't take the settings it was created with.`;
}

/** The ways forward of a create that failed once its workspace was made. The
 * workspace has its record and is listed like any other, so another create
 * under its name would collide with it: no Retry. It is kept or removed. */
const KEPT_OR_REMOVED: Partial<Omit<FailureCopy, "message">> = {
  isRetryOffered: false,
  isDiscardOffered: true,
};

function causeCopy(
  workspaceName: string,
  failure: CreateAttemptFailure,
  request: CreateAttemptRequestSummary | null,
  platform: FailurePlatform,
): FailureCopy {
  const name = workspaceName || "the workspace";
  const couldNot = `Couldn't create ${name}.`;
  const branch = request?.branch ?? "";
  // Imbue Cloud's refusals are met wherever a workspace is created, so their
  // sentences name this platform's button and its other ways forward. The
  // other causes are those of a create the user's computer runs.
  const retry = retryLabel(platform);
  const isRunHere = platform.hasComputer && platform.hasLocalProviders;
  const orRunHere = isRunHere ? ", or *run this workspace on this computer instead*." : ".";
  const copyOf = (message: string, ways: Partial<Omit<FailureCopy, "message">> = {}): FailureCopy => ({
    message,
    isRetryOffered: true,
    isRunHereOffered: false,
    isImbueCloudUnusable: false,
    isUpdateOffered: false,
    isSignInRequired: false,
    isDiscardOffered: false,
    ...ways,
  });
  // A missing branch or tag is told apart (GIT_REF_NOT_FOUND) whenever the
  // remote answers; a commit is not probed, so only for one can a refused
  // fetch still mean it isn't there.
  const isCommit = FULL_COMMIT_SHA.test(branch);
  const branchClause = isCommit ? "that commit may not exist" : "the address may be wrong";
  const checkWhat = isCommit ? "Check the address and commit" : "Check the address";
  switch (failure.errorKind) {
    case "GITHUB_AUTH_REQUIRED":
      return copyOf(
        `${couldNot} Imbue Studio couldn't get its repository. It may be private, or ${branchClause}. ` +
          `*${checkWhat}, then select Retry*.`,
      );
    case "GIT_AUTH_REQUIRED":
      return copyOf(
        `${couldNot} Imbue Studio couldn't get its repository. It may need a sign-in, or ${branchClause}. ` +
          `*${checkWhat}, then select Retry*.`,
      );
    case "GIT_SSH_AUTH_REQUIRED":
      return copyOf(
        `${couldNot} Imbue Studio couldn't get its repository. This computer's SSH key may not have access to it, ` +
          `or ${branchClause}. *${checkWhat} and that your SSH key can read the repository, then select Retry*.`,
      );
    case "GIT_REF_NOT_FOUND":
      return copyOf(
        `${couldNot} ${request?.repository ? shortRepository(request.repository) : "Its repository"} ` +
          `has no branch or tag called ${branch || "that"}. *Clear the Branch field to use its default ` +
          "branch, or enter one that exists, then select Retry*.",
      );
    case "BRANCH_CHECKOUT_FAILED":
      return copyOf(
        `${couldNot} Imbue Studio couldn't switch its code to the branch ${branch || "you named"}. *Check that the ` +
          "branch exists and that no uncommitted changes are in the way, then select Retry*.",
      );
    case "LOCAL_PATH_MISSING":
      return copyOf(
        `${couldNot} There's no folder at ${request?.repository || "that path"} on this computer. ` +
          "*Check the path, then select Retry*.",
      );
    case "PROVIDER_UNAVAILABLE":
      // The provider's own next step, worded as the recovery card words it.
      if (failure.providerRemediation) {
        return copyOf(`${couldNot} To fix it, *${failure.providerRemediation}, then select Retry*.`);
      }
      break;
    case "NAME_TAKEN":
      if (platform.hasComputer)
        return copyOf(`${couldNot} There's already a workspace called ${name}. *Select Retry and pick a different name.*`);
      // With no record of the attempt to reopen the form from, no other name can be picked here. The name is one
      // another create took first, or one an earlier try took itself, since a create is tried again as it was.
      // A page that knows no name for the create cannot say which name was taken, and the user may have typed none.
      // It cannot tell an earlier try's workspace from another create's either, and a second create beside the
      // first would make a second workspace: the list is checked before anything is created again.
      return workspaceName
        ? copyOf(
            `${couldNot} There's already a workspace called ${workspaceName}: ` +
              "an earlier try or another create may have made it. *Check your workspaces list.*",
            { isRetryOffered: false },
          )
        : copyOf(
            `${couldNot} Another workspace already has its name: an earlier try or another create may have made it. ` +
              "*Check your workspaces list, and create it again from home if it isn't there.*",
            { isRetryOffered: false },
          );
    case "EMAIL_NOT_VERIFIED":
      return copyOf(
        `${couldNot} Verify your email before creating a workspace on Imbue Cloud: *click the link in the ` +
          `verification email Imbue Cloud sent you (check your spam folder too), then select ${retry}*${orRunHere}`,
        { isRunHereOffered: isRunHere, isImbueCloudUnusable: true },
      );
    case "IMBUE_CLOUD_SIGN_IN_REQUIRED":
      return copyOf(
        `${couldNot} Your Imbue sign-in has expired. *Sign in again*, and it will be created as you asked.`,
        { isSignInRequired: true },
      );
    case "ACCOUNT_SUSPENDED":
      return copyOf(
        `${couldNot} This account is suspended. *If you believe this is a mistake, contact support@imbue.com*` +
          orRunHere,
        { isRetryOffered: false, isRunHereOffered: isRunHere, isImbueCloudUnusable: true },
      );
    case "CLIENT_TOO_OLD":
      return copyOf(
        `${couldNot} This version of Imbue Studio is too old to create workspaces on Imbue Cloud. ` +
          `*${platform.gettingCurrent === "UPDATE_APP" ? "Update Imbue Studio" : "Reload this page to get the current version"}*` +
          orRunHere,
        {
          isRetryOffered: false,
          isRunHereOffered: isRunHere,
          isImbueCloudUnusable: true,
          isUpdateOffered: platform.hasAppUpdates,
        },
      );
    case "NO_CLOUD_CAPACITY": {
      // A region is named by its code, as the create form's picker names it.
      const region = request?.region || failure.requestedRegion || "that region";
      return copyOf(
        `${couldNot} Imbue Cloud is out of capacity in ${region} right now. Try another region, or contact us ` +
          `on Discord or at support@imbue.com${orRunHere}`,
        { isRunHereOffered: isRunHere },
      );
    }
    // 'WAITLISTED' and 'waitlist' here are legacy synonyms for 'is a guest account'.
    case "WAITLISTED":
      return copyOf(
        `${couldNot} Your account is still on the waitlist, so it can't run workspaces on Imbue Cloud yet. ` +
          `*Open the invite link in your invitation email and accept the invite, then select ${retry}*${orRunHere}`,
        { isRunHereOffered: isRunHere, isImbueCloudUnusable: true },
      );
    case "QUOTA_EXCEEDED":
      return copyOf(
        `${couldNot} ${planLimitPhrase(failure.quotaRefusal)} *Remove a workspace you no longer need, then select ` +
          `${retry}*${orRunHere}`,
        { isRunHereOffered: isRunHere },
      );
    case "OUTCOME_UNKNOWN":
      return copyOf(
        `${outcomeUnknownLead(name)} *Check your workspaces list before trying again.* If this persists, report a bug.`,
      );
    case "SETTINGS_NOT_CONFIRMED":
      // The workspace's own reason, where it gave one, is the raw error
      // behind See details.
      return copyOf(
        `${notTakenLead(workspaceName)} ` +
          "*Select Dismiss to keep it*: Imbue Studio writes its settings when you open it, and its Backups page " +
          "turns its backups on. *Select Discard to remove it.*",
        KEPT_OR_REMOVED,
      );
    case "WORKSPACE_TOO_NEW": {
      const created =
        `${workspaceName || "The workspace"} was created. ` +
        newerWorkspaceSentence(platform.gettingCurrent);
      // With no record of the attempt there is nothing to dismiss or discard: the workspace is on the home page
      // like any other, and waiting for it again would end the same way.
      return platform.hasComputer
        ? copyOf(`${created} *Select Dismiss to keep the workspace, or Discard to remove it.*`, {
            ...KEPT_OR_REMOVED,
            isUpdateOffered: platform.hasAppUpdates,
          })
        : copyOf(`${created} It is listed on the home page in the meantime.`, {
            isRetryOffered: false,
            isUpdateOffered: platform.hasAppUpdates,
          });
    }
    case "WORKSPACE_NOT_ANSWERING":
      // The workspace is on the home page like any other, and may only be
      // slow to start.
      return copyOf(
        `${workspaceName || "The workspace"} was created, but it hasn't answered yet. It may still be starting: ` +
          `*select ${retry} to wait for it*. It is listed on the home page in the meantime.`,
      );
    case "INITIAL_DATA_NOT_APPLIED":
      // The workspace's own reason, where it gave one, is the raw error
      // behind See details. Every workspace is given its settings when it is
      // opened, and its Backup page turns its backups on.
      return copyOf(
        `${notTakenLead(workspaceName)} It is listed on the home page: *open it there to give it your ` +
          "settings, and turn its backups on from its Backup page in Settings*.",
        { isRetryOffered: false },
      );
    case "TARGET_UNRESOLVED":
      return copyOf(
        `Couldn't work out where to run ${name}. *Select Retry and choose where the workspace should run.*`,
      );
    case "TEMPLATE_UNREADABLE":
      return copyOf(
        `Couldn't create ${name}: this template's settings can't be read. ` +
          "*Choose a different template or branch, then select Retry*.",
      );
    default:
      break;
  }
  return copyOf(fallbackErrorSentence(`Couldn't create ${name}`));
}

/** A repository the way people say it: the github.com prefix and .git suffix trimmed. */
export function shortRepository(repository: string): string {
  return repository
    .replace(/^https:\/\/github\.com\//, "")
    .replace(/\.git$/, "");
}
