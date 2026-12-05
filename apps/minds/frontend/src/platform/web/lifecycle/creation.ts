// Creating a workspace on the web. The tab does three things:
//
// 1. Generate the workspace's SSH key, and encrypt the record's encrypted
//    part, which holds the private key, under the account's data key, once
//    that key is known to be the account's.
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
  namesInUse,
} from "./duplicateName";
import type { NamesInUse } from "./duplicateName";
import { connectorRefusal, refused, sentenceOf } from "./failures";
import type { FailedResult } from "./failures";
import type { ClaimRequest } from "./machines";
import { runOperation, waitOn } from "./runningOperation";
import type { StepPlan } from "./stepEstimate";

/** The one provider a workspace is created on from the web, as the create
 * form names it. */
export const IMBUE_CLOUD_LAUNCH_MODE = "IMBUE_CLOUD";
/** The one place a web create's backups go. */
export const IMBUE_CLOUD_BACKUP_PROVIDER = "IMBUE_CLOUD";

/** The regions a machine can be asked for. No operation of the connector
 * lists them, so they are the labels its machines carry, as the desktop's
 * backend holds them too (imbue/minds/desktop_client/region_preference.py). */
export const IMBUE_CLOUD_REGIONS: readonly string[] = [
  "US-EAST-VA",
  "US-WEST-OR",
];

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

/** How long each step of a web create usually takes, in seconds: the checks
 * before the claim, the claim (the connector leases, adopts and starts a
 * baked machine in one request), and the wait for the workspace to answer
 * its owner and say its initial data is applied. */
const CREATE_STEP_PLAN: StepPlan<CreateStep> = [
  ["initializing", 2],
  ["creating-workspace", 12],
  ["waiting-for-ready", 30],
];

const SIGNED_OUT_SENTENCE = "You are signed out of Imbue Studio.";
const LOCKED_SENTENCE =
  "Unlock the account with its master password before creating a workspace: the workspace's key is kept with the account's secrets.";
const KEY_NOT_CHECKED_SENTENCE =
  "The account's key could not be checked, so no workspace was created.";
const KEY_NOT_CURRENT_SENTENCE =
  "The account's key changed while the workspace was being created, so no workspace was created. Try again.";
const KEY_NOT_CURRENT_CODE = "key_not_current";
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
    // A plan that allows no machine at all is the waitlist's.
    return {
      ...failure,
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
  // The creates this tab began that ended before a page asked for them, and
  // the ids of the ones a page has been handed.
  const endedUnseen = new Map<string, Operation<CreateStep, CreateEnd>>();
  const seenCreateIds = new Set<string>();
  // The creates that ended with no claim answered, by create id, each with
  // its request and the host name it asked for. Such a create left nothing,
  // so trying it again is a new claim, which only the user asks for: until
  // then the create is answered as it ended.
  const unclaimed = new Map<
    string,
    {
      readonly request: Record<string, unknown>;
      readonly hostName: string;
      readonly ended: Operation<CreateStep, CreateEnd>;
    }
  >();
  // The creates whose claim has not answered, by the host name each asked for.
  const claiming = new Map<string, Operation<CreateStep, CreateEnd>>();
  // The create of this tab's that each workspace's id names: a row of the
  // home page opens a create's page under its workspace's id, and that page
  // outlives the create's run.
  const createIdOf = new Map<string, string>();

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
   * until the page that began it asks. */
  function follow(
    ids: readonly string[],
    operation: Operation<CreateStep, CreateEnd>,
  ): void {
    for (const id of ids) running.set(id, operation);
    void operation.result.then(() => {
      for (const [id, each] of running)
        if (each === operation) running.delete(id);
      if (!seenCreateIds.delete(operation.id))
        endedUnseen.set(operation.id, operation);
      // Its workspace read as being created for as long as the create ran,
      // however the create ended.
      const workspaceId = workspaceIdOf(operation.id);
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

  /** Step 3, which this tab runs again for a workspace whose create it began. */
  async function awaitWorkspace(
    workspaceId: string,
    report: (step: CreateStep) => void,
    schedule: Schedule,
  ): Promise<ClientResult<CreateEnd>> {
    report("waiting-for-ready");
    const deadline = context.now() + READY_LIMIT_MS;
    const reached = await context.waitForOwner(workspaceId, schedule);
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
  }

  /** What the claim carries of the workspace's initial data: what the
   * connector does not know. Update settings that cannot be read are left
   * out, as ones whose window has no length are: the workspace is given
   * them when it is first opened. */
  async function initialDataOf(): Promise<ClaimRequest["initial_data"]> {
    const settings = await deps.settings.read();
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

  /** Steps 1 and 2, then the rest. `claimed` is told the workspace's id as
   * soon as the claim answers it. */
  async function runCreate(
    request: Record<string, unknown>,
    hostName: string,
    claimed: (workspaceId: string) => void,
    report: (step: CreateStep) => void,
    schedule: Schedule,
  ): Promise<ClientResult<CreateEnd>> {
    const checked = await deps.sealingKey();
    if (!checked.ok)
      return failedCreate(sentenceOf(checked, KEY_NOT_CHECKED_SENTENCE));
    const sealing = checked.body;
    if (sealing === null) return failedCreate(LOCKED_SENTENCE);
    const region = stringOf(request["region"]);
    const key = await (deps.generateSshKey ?? generateWorkspaceSshKey)();
    const initialData = await initialDataOf();
    report("creating-workspace");
    const claimUnder = async (sealedUnder: CheckedSealingKey) =>
      machines.claim({
        ssh_public_key: key.publicKeyLine,
        host_name: hostName,
        display_name: stringOf(request["host_name"]).trim(),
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
    const isRefusedForItsKey = (
      claim: Awaited<ReturnType<typeof claimUnder>>,
    ): boolean =>
      !claim.ok && connectorFailureOf(claim).code === KEY_NOT_CURRENT_CODE;
    let answered = await claimUnder(sealing);
    if (isRefusedForItsKey(answered)) {
      // The key was replaced between the check and the claim. Nothing was
      // claimed, and the tab's key is checked against the account's at once.
      // A tab that check leaves holding none is locked. Where it finds the
      // default key replaced, the claim is made once more, under the key the
      // tab now holds.
      await deps.onKeyNotCurrent?.();
      if (deps.dataKey() === null)
        return failedCreate(KEY_NOT_CURRENT_SENTENCE);
      const checkedAgain = await deps.sealingKey();
      const sealingNow = checkedAgain.ok ? checkedAgain.body : null;
      if (sealingNow === null || !isDefaultKeyReplaced(sealing, sealingNow))
        return failedCreate(KEY_NOT_CURRENT_SENTENCE);
      answered = await claimUnder(sealingNow);
      if (isRefusedForItsKey(answered)) {
        await deps.onKeyNotCurrent?.();
        return failedCreate(KEY_NOT_CURRENT_SENTENCE);
      }
    }
    if (!answered.ok) {
      const failure = claimFailureOf(answered);
      return failedCreate(failure.error, failure);
    }
    const workspaceId = answered.body.agent_id;
    claimed(workspaceId);
    await keepAnswerKey(workspaceId, answered.body.doorway_answer_key);
    if (answered.body.entry_label)
      reach.addresses.learn(workspaceId, {
        hostId: answered.body.host_id,
        domain: answered.body.workspace_domain,
        entryLabel: answered.body.entry_label,
      });
    context.changed(workspaceId, "claimed");
    return awaitWorkspace(workspaceId, report, schedule);
  }

  /** The names in use now: those of the account's workspaces and machines,
   * and the host names the claims of this tab's other creates are asking
   * for, which are in no list of the connector's until each has leased its
   * machine. */
  async function namesNow(
    // The create that asks, whose own claim does not take its name from it.
    // Read once the lists have answered: a create that is tried again asks
    // from inside its operation, before that operation can be named.
    own: () => Operation<CreateStep, CreateEnd> | null,
  ): Promise<
    | { readonly ok: true; readonly names: NamesInUse }
    | { readonly ok: false; readonly refusal: FailedResult }
  > {
    const inUse = await namesInUse({ records, machines }, null);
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
   * may claim. Its name is checked afresh: the claim before it may have made
   * its workspace after all, where nothing answered it, and the connector
   * refuses no second machine of the same name. */
  async function triedAgainEnd(
    request: Record<string, unknown>,
    own: () => Operation<CreateStep, CreateEnd>,
  ): Promise<ClientResult<CreateEnd> | null> {
    const inUse = await namesNow(own);
    if (!inUse.ok)
      return failedCreate(sentenceOf(inUse.refusal, NAMES_NOT_READ_SENTENCE));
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
    request: Record<string, unknown>,
    hostName: string,
    schedule: Schedule,
    isTriedAgain: boolean,
  ): Operation<CreateStep, CreateEnd> {
    unclaimed.delete(createId);
    let isClaimed = false;
    const claimEnded = (): void => {
      if (claiming.get(hostName) === operation) claiming.delete(hostName);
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
              ? await triedAgainEnd(request, () => operation)
              : null;
            if (ended !== null) return ended;
            return runCreate(
              request,
              hostName,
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
              report,
              schedule,
            );
          })(),
        ),
      lastCreateStep,
      createEstimate,
    );
    claiming.set(hostName, operation);
    void operation.result.then(() => {
      claimEnded();
      if (!isClaimed)
        unclaimed.set(createId, { request, hostName, ended: operation });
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
            [IMBUE_CLOUD_LAUNCH_MODE]: IMBUE_CLOUD_REGIONS[0],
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
      const inUse = await namesNow(() => null);
      if (!inUse.ok) return inUse.refusal;
      // The form asks for no name: one left empty is given the next free
      // automatic one, as the desktop's backend gives it.
      const chosen = createNameOf(
        stringOf(request["host_name"]).trim(),
        inUse.names,
        "host_name",
      );
      if (!chosen.ok) return chosen.refusal;
      return {
        ok: true,
        status: HTTP_ACCEPTED,
        body: beginCreate(
          newCreateId(),
          { ...request, host_name: chosen.name },
          chosen.hostName,
          context.scheduleOf(options),
          false,
        ),
      };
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
          ? beginCreate(
              createId,
              left.request,
              left.hostName,
              context.scheduleOf(options),
              true,
            )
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
            awaitWorkspace(awaited, report, context.scheduleOf(options)),
          ),
        lastCreateStep,
        createEstimate,
      );
      follow([createId, awaited], operation);
      return operation;
    },
  };
}
