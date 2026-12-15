// Creating a workspace on the web. The tab does three things:
//
// 1. Generate the workspace's SSH key, and encrypt the record's encrypted
//    part, which holds the private key, under the account's data key as the
//    tab holds it.
// 2. Ask the connector for a machine (`POST /hosts/claim`), with the public
//    key, the name, the region, the browser's release channel, the encrypted
//    part and the key it was sealed under, the colour, and what the connector
//    does not know of the workspace's initial data: the browser's timezone,
//    the account's update settings, and where the backups go, which on the
//    web is Imbue Cloud.
// 3. Wait for the workspace to answer this browser as its owner, and for its
//    status to say the initial data was applied.
//
// The connector does the rest inside the claim: it writes the workspace's
// whole record with the lease, hands the machine its initial data, and
// authorizes the tab's key as its last step. So the workspace itself does not
// depend on the tab once the claim is sent. A claim that failed left nothing,
// and one that answered left a workspace like any other.
//
// The tab reads nothing from the connector before the claim where the page
// already holds what a create needs. The name is checked against the records
// and machines the page has listed, the part is sealed under the key the tab
// holds, and the update settings are the ones read when the create form
// opened. A page that has listed none, or whose form read no settings, reads
// them first. The connector holds the claim to the name and the key: it
// refuses a name another workspace has (`name_taken`) and a key that is not
// the account's (`key_not_current`), and leases nothing. A name the user
// typed is then refused as taken. A name the tab chose itself is chosen again
// from lists read afresh, and claimed once more.
//
// The one thing the tab writes is the key the machine's doorway signs its
// answers with, which the claim answers as that doorway reported it
// (`doorway_answer_key`): the tab keeps it in the record's encrypted part,
// which the connector cannot write. A web client checks a machine's answers
// against that field alone, and this is the only time it takes the
// connector's word for the key. A claim that names no key, and a tab that
// never sees the claim's answer, write none, and the record then names none
// until a desktop writes it.
//
// The claim is one long request, and the workspace's id comes with its
// answer, so a create is named by an id of the tab's own until then. The tab
// keeps which workspace each id came to name for as long as it lives, so a
// creating page that is loaded again during step 3 waits for the workspace
// again. One loaded again while the claim runs knows no workspace for its id:
// that create is one this tab cannot follow, and the home page lists its
// workspace as being created.

import type { CreateAttemptFailure } from "../../../models/create";
import { connectorFailureOf } from "../../connector/failure";
import type { Machine } from "../../connector/machines";
import type {
  CreateEnd,
  CreateStep,
  LifecycleCreation,
} from "../../lifecycle/creation";
import type { Operation, Schedule } from "../../lifecycle/operation";
import { TextResponseBody } from "../../result";
import type { ClientResult, RequestOutcome } from "../../result";
import { newerWorkspaceSentence } from "../../workspace/routes";
import { isDefaultKeyReplaced } from "../account/dataKey";
import type { CheckedSealingKey } from "../account/dataKey";
import { initialUpdateSettingsOf } from "../account/heldSettings";
import {
  applySecretsActions,
  IMBUE_CLOUD_PROVIDER_KIND,
} from "../account/recordChanges";
import {
  encryptRecordSecrets,
  recordPartSealedFor,
} from "../account/recordSecrets";
import type { SessionAccount } from "../account/session";
import { webEntryUrl } from "../workspace/addresses";
import {
  normalizeWebChannel,
  readWebChannel,
  writeWebChannel,
} from "../channel";
import {
  generateWorkspaceSshKey,
  READY_LIMIT_MS,
  READY_POLL_INTERVAL_MS,
} from "./context";
import type { LifecycleContext } from "./context";
import { DEFAULT_WORKSPACE_COLOR, pickCreateColor } from "./createColor";
import {
  createNameOf,
  isNameTaken,
  NAME_TAKEN_CODE,
  namesAmong,
  namesInUse,
  nameTakenSentence,
  nextAutomaticName,
  ownerFirstNameOf,
} from "./duplicateName";
import type { AutomaticName, NamesInUse } from "./duplicateName";
import { connectorRefusal, refused, sentenceOf } from "./failures";
import type { FailedResult } from "./failures";
import type { ClaimedMachine, ClaimRequest } from "./machines";
import { IMBUE_CLOUD_REGIONS, nearestImbueCloudRegion } from "./nearestRegion";
import { runOperation, waitOn } from "./runningOperation";
import type { StepPlan } from "./stepEstimate";

/** The one provider a workspace is created on from the web, as the create
 * form names it. */
export const IMBUE_CLOUD_LAUNCH_MODE = "IMBUE_CLOUD";
/** The one place a web create's backups go. */
export const IMBUE_CLOUD_BACKUP_PROVIDER = "IMBUE_CLOUD";

/** A claim nothing answered: the connector may still be making the machine. */
export const CLAIM_OUTCOME_UNKNOWN_KIND = "OUTCOME_UNKNOWN";
/** The workspace was made, and has not answered this browser as its owner,
 * or said how its initial data stands, in the time a create allows. */
export const WORKSPACE_NOT_ANSWERING_KIND = "WORKSPACE_NOT_ANSWERING";
/** The workspace was made, and did not apply the initial data it was handed. */
export const INITIAL_DATA_NOT_APPLIED_KIND = "INITIAL_DATA_NOT_APPLIED";
/** The workspace was made, on a template this build is too old for. */
export const WORKSPACE_TOO_NEW_KIND = "WORKSPACE_TOO_NEW";

const CREATE_ID_PREFIX = "create-";
const CREATE_ALIAS_KEY_PREFIX = "minds-web-create:";
const ACTIVE_STATE = "active";
const INITIAL_DATA_APPLIED = "APPLIED";
const INITIAL_DATA_FAILED = "FAILED";
const HTTP_OK = 200;
const HTTP_ACCEPTED = 202;
const HTTP_UNAUTHORIZED = 401;
const HTTP_NOT_FOUND = 404;
const HTTP_CONFLICT = 409;
const HTTP_UPGRADE_REQUIRED = 426;
const HTTP_UNAVAILABLE = 503;

/** How long each step of a web create usually takes, in seconds: the tab's
 * work before the claim, which is no time to speak of, the claim (the
 * connector leases, adopts and starts a baked machine in one request, and
 * answers once the workspace's certificate is in place), the wait for the
 * workspace's gateway to answer, and what is left once it has: the workspace
 * answers its owner and says its initial data is applied. */
const CREATE_STEP_PLAN: StepPlan<CreateStep> = [
  ["initializing", 0],
  ["creating-workspace", 11],
  ["waiting-for-ready", 4.5],
  ["opening-workspace", 4],
];

const SIGNED_OUT_SENTENCE = "You are signed out of Imbue Studio.";
const LOCKED_SENTENCE =
  "Unlock the account with its master password before creating a workspace: the workspace's key is kept with the account's secrets.";
const KEY_NOT_CURRENT_SENTENCE =
  "The account's key changed while the workspace was being created, so no workspace was created. Try again.";
const KEY_NOT_CURRENT_CODE = "key_not_current";
/** The connector's refusal of a claim whose name another workspace has. */
const CLAIM_NAME_TAKEN_CODE = "name_taken";
const NOT_FOLLOWED_SENTENCE =
  "This tab is not following that create. If its workspace was made, it is listed on the home page.";
const INITIAL_DATA_NOT_TAKEN_SENTENCE =
  "The new workspace did not take the settings it was created with.";
const NAMES_NOT_READ_SENTENCE =
  "The account's workspaces could not be read, so the name could not be checked.";

function stringOf(value: unknown): string {
  return typeof value === "string" ? value : "";
}

function failedCreate(
  error: string,
  fields: Partial<CreateAttemptFailure> = {},
): ClientResult<CreateEnd> {
  return {
    ok: true,
    status: 200,
    body: {
      outcome: "failed",
      failure: {
        error,
        errorKind: "",
        quotaRefusal: null,
        providerRemediation: "",
        ...fields,
      },
    },
  };
}

function lastCreateStep(result: ClientResult<CreateEnd>): CreateStep {
  return result.ok && result.body.outcome === "done" ? "done" : "failed";
}

/** How a claim that did not succeed reads on the creating page, which words
 * the refusals a new machine can meet by their kind. */
export function claimFailureOf(failed: RequestOutcome): CreateAttemptFailure {
  const { code, message, fields } = connectorFailureOf(failed);
  const failure: CreateAttemptFailure = {
    error:
      message ||
      (failed.status === 0
        ? "The connector did not answer the request for a machine."
        : `The request for a machine failed (HTTP ${failed.status}).`),
    errorKind: "",
    quotaRefusal: null,
    providerRemediation: "",
  };
  // A claim nothing answered may still be running at the connector, which
  // carries it without the tab. So may one that something in front of the
  // connector answered, having given up on the long request: the connector
  // words every failure as a JSON object, and an answer that is none is not
  // its own.
  const isConnectorsWording =
    failed.body !== null && !(failed.body instanceof TextResponseBody);
  if (
    failed.status === 0 ||
    failed.answeredBy === "nobody" ||
    !isConnectorsWording
  )
    return { ...failure, errorKind: CLAIM_OUTCOME_UNKNOWN_KIND };
  if (failed.answeredBy !== "upstream") return failure;
  if (failed.status === HTTP_UPGRADE_REQUIRED)
    return { ...failure, errorKind: "CLIENT_TOO_OLD" };
  if (code === "email_not_verified")
    return { ...failure, errorKind: "EMAIL_NOT_VERIFIED" };
  if (code === "account_suspended")
    return { ...failure, errorKind: "ACCOUNT_SUSPENDED" };
  if (code === "quota_exceeded") {
    const limit = fields["limit"];
    const entitlement = fields["entitlement"];
    if (typeof limit !== "number" || typeof entitlement !== "string")
      return failure;
    // A plan that allows no machine at all is the guest plan.
    return {
      ...failure,
      // 'WAITLISTED' here is a legacy synonym for 'is a guest account'.
      errorKind: limit === 0 ? "WAITLISTED" : "QUOTA_EXCEEDED",
      quotaRefusal: { entitlement, limit },
    };
  }
  // The claim's own 503s carry no code, and each says that no machine can
  // be given now: the pool is empty, or the tier cannot hand one out. The
  // connector's other 503s carry a code.
  if (failed.status === HTTP_UNAVAILABLE && code === null)
    return { ...failure, errorKind: "NO_CLOUD_CAPACITY" };
  return failure;
}

/** What a browser names when it cannot tell which zone it is in. */
const UNKNOWN_ZONE = "Etc/Unknown";

/** The zone a claim carries for the one a browser names: none where the
 * browser names none or cannot tell, which a workspace would not know. */
export function claimTimezoneOf(browserZone: string): string | null {
  return browserZone === "" || browserZone === UNKNOWN_ZONE
    ? null
    : browserZone;
}

export function browserTimezone(): string | null {
  return claimTimezoneOf(Intl.DateTimeFormat().resolvedOptions().timeZone);
}

/** What a create asks the connector for a machine under. */
interface CreateAsk {
  readonly request: Record<string, unknown>;
  /** The host name its claim asks for. */
  readonly hostName: string;
  /** Whether the tab chose the name, for a form that named none. */
  readonly isNameAutomatic: boolean;
  /** Who a name of the tab's own choosing is made for, as `nextAutomaticName`
   * takes it. */
  readonly ownerFirstName: string | null;
  /** Whether the connector refused that name of the tab's own choosing and
   * no other was chosen in its place. The name is another workspace's, and
   * no claim under it made one, so a try again chooses another. */
  readonly isNameRefused: boolean;
}

/** The web's creation group, with what its own feed asks of it. */
export interface WebCreation extends LifecycleCreation {
  /** Whether this tab is running the create of `workspaceId` now. */
  isRunning(workspaceId: string): boolean;
  /** Tell the creates of this tab whose claim has not answered which
   * workspace each is making, from the connector's list of machines: the
   * workspace's id comes with the claim's answer, and its machine is listed
   * as soon as the claim has leased it. */
  learnClaimed(machines: readonly Machine[]): void;
}

export function createWebCreation(context: LifecycleContext): WebCreation {
  const { deps } = context;
  const { machines, records, reach } = deps;
  const newCreateId =
    deps.newCreateId ?? (() => `${CREATE_ID_PREFIX}${crypto.randomUUID()}`);
  const createEstimate = { plan: CREATE_STEP_PLAN, now: context.now };

  // The creates this tab is running, under each id a page may know one by.
  const running = new Map<string, Operation<CreateStep, CreateEnd>>();
  // The creates this tab began that ended with no page following them, and
  // the ids of the ones a page has been handed.
  const endedUnseen = new Map<string, Operation<CreateStep, CreateEnd>>();
  const seenCreateIds = new Set<string>();
  // The creates that ended with no claim answered, by create id, each with
  // what it asked for. Such a create left nothing, so trying it again is a
  // new claim, which only the user asks for: until then the create is
  // answered as it ended.
  const unclaimed = new Map<
    string,
    CreateAsk & { readonly ended: Operation<CreateStep, CreateEnd> }
  >();
  // The creates whose claim has not answered, by the host name each asked for.
  const claiming = new Map<string, Operation<CreateStep, CreateEnd>>();
  // The create of this tab's that each workspace's id names: a row of the
  // home page opens a create's page under its workspace's id, and that page
  // outlives the create's run.
  const createIdOf = new Map<string, string>();
  // The workspaces whose create has reached `opening-workspace` and has not
  // ended: each answers at its address, and its page can be loaded there.
  const openable = new Set<string>();
  // The workspaces whose create reached that step, until the create's end is
  // kept or dropped: the page that followed such a create left for the
  // workspace, and was not there to be handed how the create ended.
  const leftFor = new Set<string>();
  // The account's settings as read when the create form last opened, which a
  // create takes its update settings from.
  let settingsAtFormOpen: ReturnType<typeof deps.settings.read> | null = null;

  function tabStorage(): Pick<
    Storage,
    "getItem" | "setItem" | "removeItem"
  > | null {
    if (deps.tabStorage !== undefined) return deps.tabStorage;
    return typeof sessionStorage === "undefined" ? null : sessionStorage;
  }

  /** The workspace a create's id came to name, or null for an id whose claim
   * this tab never saw answered. A create a row of the home page names is
   * named by its workspace. */
  function workspaceIdOf(createId: string): string | null {
    const kept = tabStorage()?.getItem(`${CREATE_ALIAS_KEY_PREFIX}${createId}`);
    if (kept !== null && kept !== undefined) return kept;
    return createId.startsWith(CREATE_ID_PREFIX) ? null : createId;
  }

  /** Keep `operation` where a page finds it, under each of `ids`, for as
   * long as it runs. A create nobody was handed before it ended is kept
   * until the page that began it asks. So is one that did not end as done
   * after its page had left for its workspace: that page comes back to be
   * told how it ended, and waiting for the workspace again could take as
   * long as the create did. */
  function follow(
    ids: readonly string[],
    operation: Operation<CreateStep, CreateEnd>,
  ): void {
    for (const id of ids) running.set(id, operation);
    void operation.result.then((result) => {
      for (const [id, each] of running)
        if (each === operation) running.delete(id);
      const workspaceId = workspaceIdOf(operation.id);
      const isPageGone = workspaceId !== null && leftFor.delete(workspaceId);
      const isDone = result.ok && result.body.outcome === "done";
      const isHandedToAPage = seenCreateIds.delete(operation.id);
      if (!isHandedToAPage || (isPageGone && !isDone))
        endedUnseen.set(operation.id, operation);
      // Its workspace read as being created for as long as the create ran,
      // however the create ended.
      if (workspaceId !== null) deps.onOperationEnded?.(workspaceId);
    });
  }

  /** A create that stopped on a defect ends as a failed create: the creating
   * page reads how a create ended, and waits for good on one that does not. */
  function endingAsCreate(
    run: Promise<ClientResult<CreateEnd>>,
  ): Promise<ClientResult<CreateEnd>> {
    return run.catch((thrown: unknown) => {
      console.error("A create stopped on an error", thrown);
      return failedCreate(
        thrown instanceof Error ? thrown.message : String(thrown),
      );
    });
  }

  /** Ask the workspace's status, afresh, until it is one that says how the
   * initial data stands or the time a create allows has passed. The boot
   * applies the document before any service runs, so the first status the
   * workspace answers settles it. */
  async function initialDataEnd(
    workspaceId: string,
    schedule: Schedule,
    deadline: number,
  ): Promise<ClientResult<CreateEnd> | null> {
    for (;;) {
      const read = await deps.routes.status(workspaceId, { isFresh: true });
      if (read.isTooNew)
        return failedCreate(
          newerWorkspaceSentence(deps.routes.gettingCurrent),
          { errorKind: WORKSPACE_TOO_NEW_KIND },
        );
      if (read.reach !== "NOT_REACHED") {
        const initialData = read.status?.initialData ?? null;
        if (initialData?.state === INITIAL_DATA_APPLIED) return null;
        // A web create is made on the template its release channel names,
        // which hands every workspace its initial data: a status without the
        // member, or with any state but the one that says it was applied, is
        // a workspace that did not take it.
        return failedCreate(
          initialData?.state === INITIAL_DATA_FAILED &&
            initialData.detail !== ""
            ? `The new workspace could not apply the settings it was created with: ${initialData.detail}`
            : INITIAL_DATA_NOT_TAKEN_SENTENCE,
          { errorKind: INITIAL_DATA_NOT_APPLIED_KIND },
        );
      }
      if (context.now() >= deadline)
        return failedCreate(
          `The new workspace did not say whether it applied the settings it was created with (${read.failureDetail}).`,
          { errorKind: WORKSPACE_NOT_ANSWERING_KIND },
        );
      await waitOn(schedule, READY_POLL_INTERVAL_MS);
    }
  }

  /** Step 3, which this tab runs again for a workspace whose create it
   * began. `isAddressHeld` says the claim has just answered where the
   * workspace is. */
  async function awaitWorkspace(
    workspaceId: string,
    report: (step: CreateStep) => void,
    schedule: Schedule,
    isAddressHeld: boolean,
  ): Promise<ClientResult<CreateEnd>> {
    report("waiting-for-ready");
    const deadline = context.now() + READY_LIMIT_MS;
    try {
      // The page loads the workspace as soon as its gateway answers: a
      // frame it loads there is signed in on its way, so the workspace's
      // first page loads beside what is left of the create, and not after it.
      const reached = await context.waitForOwner(
        workspaceId,
        schedule,
        isAddressHeld
          ? () => {
              openable.add(workspaceId);
              leftFor.add(workspaceId);
              report("opening-workspace");
            }
          : undefined,
      );
      if (!reached.isOwner)
        return failedCreate(reached.detail, {
          errorKind: WORKSPACE_NOT_ANSWERING_KIND,
        });
      const failed = await initialDataEnd(workspaceId, schedule, deadline);
      if (failed !== null) return failed;
      context.changed(workspaceId, "created");
      return {
        ok: true,
        status: 200,
        body: { outcome: "done", redirectUrl: webEntryUrl(workspaceId) },
      };
    } finally {
      openable.delete(workspaceId);
    }
  }

  /** What the claim carries of the workspace's initial data: what the
   * connector does not know. Update settings that cannot be read are left
   * out, as ones whose window has no length are: the workspace is given
   * them when it is first opened. */
  async function initialDataOf(): Promise<ClaimRequest["initial_data"]> {
    // A workspace is given the account's settings as they stand when it is
    // first opened, so the copy from the form's opening is recent enough.
    // One that could not be read then is read again.
    const atFormOpen =
      settingsAtFormOpen === null ? null : await settingsAtFormOpen;
    const settings =
      atFormOpen !== null && atFormOpen.ok
        ? atFormOpen
        : await deps.settings.read();
    return {
      timezone: (deps.timezone ?? browserTimezone)(),
      update_settings: settings.ok
        ? initialUpdateSettingsOf(settings.body)
        : null,
      backup_destination: IMBUE_CLOUD_BACKUP_PROVIDER,
    };
  }

  /** Write the key the new machine's doorway signs its answers with, as the
   * claim answered it, into the workspace's record. A claim that names none
   * (its machine runs no doorway with a signed listener, or the connector
   * answers no such field) leaves the record as it is. A write that fails
   * does not fail the create: the workspace works, and its permissions are
   * managed from a desktop, which writes the field itself, until then. */
  async function keepAnswerKey(
    workspaceId: string,
    doorwayAnswerKey: string | null | undefined,
  ): Promise<void> {
    if (typeof doorwayAnswerKey !== "string" || doorwayAnswerKey.trim() === "")
      return;
    const written = await records.applyChange(workspaceId, {
      secrets: [
        {
          action: "SET_DOORWAY_ANSWER_KEY",
          doorway_answer_key: doorwayAnswerKey.trim(),
        },
      ],
    });
    if (!written.ok)
      console.warn(
        `The answer key of ${workspaceId}'s machine was not written to its record`,
        written.failure,
      );
  }

  /** Forget each workspace `learnClaimed` took for the one `create` is
   * making, once the connector has refused the create the name it was
   * matched by: a machine listed under that name is another create's. No
   * claim of the create's has answered by then, so every id it is kept under
   * but its own is such a workspace's. */
  function forgetLearnedFor(create: Operation<CreateStep, CreateEnd>): void {
    for (const [workspaceId, each] of running)
      if (each === create && workspaceId !== create.id) {
        running.delete(workspaceId);
        createIdOf.delete(workspaceId);
      }
  }

  /** Steps 1 and 2, then the rest. `claimed` is told the workspace's id as
   * soon as the claim answers it. `renamed` is told null when the connector
   * refuses a name of the tab's own choosing, and then the name the create
   * is claimed under instead. */
  async function runCreate(
    { request, hostName, isNameAutomatic, ownerFirstName }: CreateAsk,
    own: () => Operation<CreateStep, CreateEnd>,
    claimed: (workspaceId: string) => void,
    renamed: (name: AutomaticName | null) => void,
    report: (step: CreateStep) => void,
    schedule: Schedule,
  ): Promise<ClientResult<CreateEnd>> {
    const sealing = await deps.heldSealingKey();
    if (sealing === null) return failedCreate(LOCKED_SENTENCE);
    const region = stringOf(request["region"]);
    const key = await (deps.generateSshKey ?? generateWorkspaceSshKey)();
    const initialData = await initialDataOf();
    report("creating-workspace");
    // The name the claim asks for: the one the create began with, until a
    // name of the tab's own choosing is found taken.
    let name = {
      display: stringOf(request["host_name"]).trim(),
      host: hostName,
    };
    const claimUnder = async (sealedUnder: CheckedSealingKey) =>
      machines.claim({
        ssh_public_key: key.publicKeyLine,
        host_name: name.host,
        display_name: name.display,
        region: region === "" ? null : region,
        channel: (deps.channel ?? readWebChannel)(),
        // What `SET_SSH_KEY` leaves on a record that had no encrypted part.
        // The workspace has no id until the claim answers it, so the part
        // names the account alone, and the first client to write it again
        // names the workspace.
        encrypted_secrets: await encryptRecordSecrets(
          sealedUnder.key,
          recordPartSealedFor(
            applySecretsActions(null, [
              { action: "SET_SSH_KEY", ssh_private_key: key.privateKeyPem },
            ]),
            sealedUnder.userId,
            null,
            IMBUE_CLOUD_PROVIDER_KIND,
          ),
        ),
        sealing_key_check: sealedUnder.keyCheck,
        color: stringOf(request["color"]) || null,
        initial_data: initialData,
      });
    const isRefusedForItsKey = (claim: ClientResult<ClaimedMachine>): boolean =>
      !claim.ok && connectorFailureOf(claim).code === KEY_NOT_CURRENT_CODE;
    const isRefusedForItsName = (
      claim: ClientResult<ClaimedMachine>,
    ): boolean =>
      !claim.ok && connectorFailureOf(claim).code === CLAIM_NAME_TAKEN_CODE;
    let sealedUnder = sealing;
    /** The answer to a claim under the name the create asks for now, or null
     * when the create ends for its key with nothing claimed. The connector
     * looks at a claim's name before its key, so the claim under a name
     * chosen again can be the first it refuses for the key. */
    const claimHeldToKey =
      async (): Promise<ClientResult<ClaimedMachine> | null> => {
        const answered = await claimUnder(sealedUnder);
        if (!isRefusedForItsKey(answered)) return answered;
        // The key the tab holds is not the account's. Nothing was claimed, and
        // the tab's key is checked against the account's at once. A tab that
        // check leaves holding none is locked, and only a default key is ever
        // replaced by another to claim under. Where the check finds the
        // default key replaced, the claim is made once more, under the key
        // the tab now holds.
        await deps.onKeyNotCurrent?.();
        if (deps.dataKey() === null || sealedUnder.keyState !== "DEFAULT")
          return null;
        const checkedAgain = await deps.sealingKey();
        const sealingNow = checkedAgain.ok ? checkedAgain.body : null;
        if (
          sealingNow === null ||
          !isDefaultKeyReplaced(sealedUnder, sealingNow)
        )
          return null;
        sealedUnder = sealingNow;
        const answeredAgain = await claimUnder(sealingNow);
        if (!isRefusedForItsKey(answeredAgain)) return answeredAgain;
        await deps.onKeyNotCurrent?.();
        return null;
      };
    let answered = await claimHeldToKey();
    if (answered === null) return failedCreate(KEY_NOT_CURRENT_SENTENCE);
    if (isRefusedForItsName(answered)) {
      // Another workspace took the name since the page listed the account's.
      // Nothing was claimed. A name the user typed is theirs to change. One
      // the tab chose is chosen again, from lists read now, and claimed once
      // more.
      forgetLearnedFor(own());
      if (!isNameAutomatic)
        return failedCreate(nameTakenSentence(name.display), {
          errorKind: NAME_TAKEN_CODE,
        });
      renamed(null);
      const inUse = await namesNow(own, true);
      if (!inUse.ok)
        return failedCreate(sentenceOf(inUse.refusal, NAMES_NOT_READ_SENTENCE));
      const nextName = nextAutomaticName(inUse.names, ownerFirstName);
      name = { display: nextName.name, host: nextName.hostName };
      renamed(nextName);
      answered = await claimHeldToKey();
      if (answered === null) return failedCreate(KEY_NOT_CURRENT_SENTENCE);
      if (isRefusedForItsName(answered)) {
        forgetLearnedFor(own());
        renamed(null);
        return failedCreate(nameTakenSentence(nextName.name), {
          errorKind: NAME_TAKEN_CODE,
        });
      }
    }
    if (!answered.ok) {
      const failure = claimFailureOf(answered);
      return failedCreate(failure.error, {
        ...failure,
        requestedRegion: region,
      });
    }
    const workspaceId = answered.body.agent_id;
    claimed(workspaceId);
    // Written beside the wait: the workspace is still booting, and nothing
    // the wait asks reads the record.
    const answerKeyKept = keepAnswerKey(
      workspaceId,
      answered.body.doorway_answer_key,
    );
    const isAddressHeld = Boolean(answered.body.entry_label);
    if (answered.body.entry_label)
      reach.addresses.learn(workspaceId, {
        hostId: answered.body.host_id,
        domain: answered.body.workspace_domain,
        entryLabel: answered.body.entry_label,
      });
    context.changed(workspaceId, "claimed");
    const [ended] = await Promise.all([
      awaitWorkspace(workspaceId, report, schedule, isAddressHeld),
      answerKeyKept,
    ]);
    return ended;
  }

  /** The names in use: those of the account's workspaces and machines, and
   * the host names the claims of this tab's other creates are asking for,
   * which are in no list of the connector's until each has leased its
   * machine. They are taken from the lists the page already holds, however
   * old, and read from the connector only where it holds none yet or
   * `isReadAfresh` asks. */
  async function namesNow(
    // The create that asks, whose own claim does not take its name from it.
    // Read once the lists have answered: a create that is tried again asks
    // from inside its operation, before that operation can be named.
    own: () => Operation<CreateStep, CreateEnd> | null,
    isReadAfresh: boolean,
  ): Promise<
    | { readonly ok: true; readonly names: NamesInUse }
    | { readonly ok: false; readonly refusal: FailedResult }
  > {
    const held = isReadAfresh ? null : deps.heldLists();
    const inUse =
      held === null
        ? await namesInUse({ records, machines }, null)
        : {
            ok: true as const,
            names: namesAmong(held.records, held.machines, null),
          };
    if (!inUse.ok) return inUse;
    const asking = own();
    const asked = [...claiming]
      .filter(([, operation]) => operation !== asking)
      .map(([hostName]) => hostName);
    return {
      ok: true,
      names: {
        displayNames: inUse.names.displayNames,
        hostNames: new Set([...inUse.names.hostNames, ...asked]),
      },
    };
  }

  /** How a create that is tried again ends before it claims, or null when it
   * may claim. Its name is checked against lists read afresh: the claim
   * before it may have made its workspace after all, where nothing answered
   * it, and the page that asks should say so. A name the connector refused
   * made no workspace, so another is chosen from those lists in its place,
   * which `renamed` is told. */
  async function triedAgainEnd(
    { request, isNameRefused, ownerFirstName }: CreateAsk,
    own: () => Operation<CreateStep, CreateEnd>,
    renamed: (name: AutomaticName) => void,
  ): Promise<ClientResult<CreateEnd> | null> {
    const inUse = await namesNow(own, true);
    if (!inUse.ok)
      return failedCreate(sentenceOf(inUse.refusal, NAMES_NOT_READ_SENTENCE));
    if (isNameRefused) {
      renamed(nextAutomaticName(inUse.names, ownerFirstName));
      return null;
    }
    const name = stringOf(request["host_name"]).trim();
    return isNameTaken(inUse.names, name)
      ? failedCreate(
          `There is already a workspace called ${name}: an earlier try may have made it.`,
          { errorKind: NAME_TAKEN_CODE },
        )
      : null;
  }

  /** Begin a create under `createId`: its first claim, or, with
   * `isTriedAgain`, a new one after the one before ended with none answered. */
  function beginCreate(
    createId: string,
    first: CreateAsk,
    schedule: Schedule,
    isTriedAgain: boolean,
  ): Operation<CreateStep, CreateEnd> {
    unclaimed.delete(createId);
    let isClaimed = false;
    // What the create asks for now: a name of the tab's own choosing is
    // replaced when the connector says another workspace took it.
    let asked = first;
    const claimEnded = (): void => {
      if (claiming.get(asked.hostName) === operation)
        claiming.delete(asked.hostName);
    };
    const renamed = (name: AutomaticName | null): void => {
      claimEnded();
      if (name === null) {
        asked = { ...asked, isNameRefused: true };
        return;
      }
      asked = {
        ...asked,
        request: { ...asked.request, host_name: name.name },
        hostName: name.hostName,
        isNameRefused: false,
      };
      claiming.set(name.hostName, operation);
    };
    const operation: Operation<CreateStep, CreateEnd> = runOperation<
      CreateStep,
      CreateEnd
    >(
      createId,
      "initializing",
      (report) =>
        endingAsCreate(
          (async () => {
            const ended = isTriedAgain
              ? await triedAgainEnd(asked, () => operation, renamed)
              : null;
            if (ended !== null) return ended;
            return runCreate(
              asked,
              () => operation,
              (workspaceId) => {
                isClaimed = true;
                claimEnded();
                createIdOf.set(workspaceId, createId);
                tabStorage()?.setItem(
                  `${CREATE_ALIAS_KEY_PREFIX}${createId}`,
                  workspaceId,
                );
                running.set(workspaceId, operation);
              },
              renamed,
              report,
              schedule,
            );
          })(),
        ),
      lastCreateStep,
      createEstimate,
    );
    if (!first.isNameRefused) claiming.set(first.hostName, operation);
    void operation.result.then(() => {
      claimEnded();
      if (!isClaimed) unclaimed.set(createId, { ...asked, ended: operation });
    });
    follow([createId], operation);
    return operation;
  }

  /** The create of a page that asks for one this tab cannot follow: its end
   * says nothing of how the create ended. */
  function notFollowed(operationId: string): Operation<CreateStep, CreateEnd> {
    return runOperation<CreateStep, CreateEnd>(
      operationId,
      "initializing",
      () => Promise.resolve(refused(HTTP_NOT_FOUND, NOT_FOLLOWED_SENTENCE)),
      lastCreateStep,
    );
  }

  /** Who the form is for. A page that has opened its account already holds
   * it; one that has not asks who is signed in, and not for the account's
   * plan and usage, which the form shows none of. */
  async function signedInAccount(): Promise<
    | { readonly ok: true; readonly account: SessionAccount }
    | { readonly ok: false; readonly refusal: FailedResult }
  > {
    const held = deps.session.current();
    if (held !== null) return { ok: true, account: held };
    const read = await deps.session.read();
    switch (read.kind) {
      case "SIGNED_IN":
        return { ok: true, account: read.account };
      case "SIGNED_OUT":
        return {
          ok: false,
          refusal: refused(HTTP_UNAUTHORIZED, SIGNED_OUT_SENTENCE),
        };
      case "UNREACHABLE":
        return { ok: false, refusal: connectorRefusal(read.outcome) };
    }
  }

  return {
    channelChoice: {
      read: () => normalizeWebChannel((deps.channel ?? readWebChannel)()),
      write: deps.writeChannel ?? writeWebChannel,
    },

    isRunning: (workspaceId) => running.has(workspaceId),

    learnClaimed(listed) {
      for (const machine of listed) {
        if (machine.is_claim_running !== true) continue;
        const operation = claiming.get(machine.host_name);
        if (operation === undefined) continue;
        running.set(machine.agent_id, operation);
        createIdOf.set(machine.agent_id, operation.id);
      }
    },

    async formOptions() {
      // Read beside what the form is drawn from, for the create it leads to.
      settingsAtFormOpen = deps.settings.read();
      const [signedIn, listed] = await Promise.all([
        signedInAccount(),
        records.list(),
      ]);
      if (!signedIn.ok) return signedIn.refusal;
      const account = signedIn.account;
      // The colour suggested is the one the fewest workspaces wear. When the
      // records cannot be read the palette's first is suggested.
      const wornColors = listed.ok
        ? listed.value
            .filter((record) => record.state === ACTIVE_STATE)
            .map((record) => record.color ?? DEFAULT_WORKSPACE_COLOR)
        : [];
      return {
        ok: true,
        status: HTTP_OK,
        body: {
          account: {
            user_id: account.user_id,
            email: account.email,
            state: deps.dataKey() !== null ? "SIGNED_IN" : "LOCKED",
            is_connection_owner_eligible: false,
          },
          launch_modes: [IMBUE_CLOUD_LAUNCH_MODE],
          selected_launch_mode: IMBUE_CLOUD_LAUNCH_MODE,
          docker_runtimes: [],
          selected_docker_runtime: "",
          backup_providers: [IMBUE_CLOUD_BACKUP_PROVIDER],
          selected_backup_provider: IMBUE_CLOUD_BACKUP_PROVIDER,
          region_options_by_launch_mode: {
            [IMBUE_CLOUD_LAUNCH_MODE]: IMBUE_CLOUD_REGIONS,
          },
          region_selected_by_launch_mode: {
            [IMBUE_CLOUD_LAUNCH_MODE]: nearestImbueCloudRegion(
              (deps.timezone ?? browserTimezone)(),
            ),
          },
          // A machine's size is not chosen when it is made: the connector
          // gives every new one the size its tier is set to, and a resize
          // changes it afterwards.
          instance_types_by_backend: {},
          default_instance_type_by_backend: {},
          machine_size_defaults_by_launch_mode: {},
          cloud_accounts: [],
          connection_backends: [],
          // The channel names the template a web create uses, so the form
          // has no repository or branch to offer.
          git_url: "",
          branch: "",
          color: pickCreateColor(wornColors),
          prefill: null,
          local_prerequisites: [],
          local_launch_mode: "",
          is_first_run_local: false,
        },
      };
    },

    async create(request, options) {
      if (deps.dataKey() === null)
        return refused(HTTP_CONFLICT, LOCKED_SENTENCE, { reason: "LOCKED" });
      const inUse = await namesNow(() => null, false);
      if (!inUse.ok) return inUse.refusal;
      // The form asks for no name: one left empty is given the next free
      // automatic one, made for the account's owner as the desktop's backend
      // makes it. The owner is the account the page holds, so nothing is
      // asked of the connector before the claim.
      const typed = stringOf(request["host_name"]).trim();
      const account = deps.session.current();
      const ownerFirstName =
        account === null
          ? null
          : ownerFirstNameOf(account.display_name, account.email);
      const chosen = createNameOf(
        typed,
        inUse.names,
        "host_name",
        ownerFirstName,
      );
      if (!chosen.ok) return chosen.refusal;
      return {
        ok: true,
        status: HTTP_ACCEPTED,
        body: beginCreate(
          newCreateId(),
          {
            request: { ...request, host_name: chosen.name },
            hostName: chosen.hostName,
            isNameAutomatic: typed === "",
            ownerFirstName,
            isNameRefused: false,
          },
          context.scheduleOf(options),
          false,
        ),
      };
    },

    entryWhileCreating(operationId) {
      const workspaceId = workspaceIdOf(
        createIdOf.get(operationId) ?? operationId,
      );
      return workspaceId !== null && openable.has(workspaceId)
        ? webEntryUrl(workspaceId)
        : null;
    },

    resume(operationId, options) {
      const createId = createIdOf.get(operationId) ?? operationId;
      const workspaceId = workspaceIdOf(createId);
      const under =
        running.get(createId) ??
        (workspaceId === null ? undefined : running.get(workspaceId)) ??
        endedUnseen.get(createId);
      if (under !== undefined) {
        if (!endedUnseen.delete(under.id)) seenCreateIds.add(under.id);
        return under;
      }
      seenCreateIds.add(createId);
      const left = unclaimed.get(createId);
      if (left !== undefined)
        return options?.isTryAgain === true
          ? beginCreate(createId, left, context.scheduleOf(options), true)
          : left.ended;
      // The tab kept which workspace this id came to name only for a create
      // it began, so a workspace's own id is waited on only where this tab
      // holds or held its create.
      const awaited =
        workspaceId !== null && workspaceId !== createId ? workspaceId : null;
      if (awaited === null) return notFollowed(operationId);
      const operation = runOperation<CreateStep, CreateEnd>(
        createId,
        "waiting-for-ready",
        (report) =>
          endingAsCreate(
            awaitWorkspace(awaited, report, context.scheduleOf(options), false),
          ),
        lastCreateStep,
        createEstimate,
      );
      follow([createId, awaited], operation);
      return operation;
    },
  };
}
