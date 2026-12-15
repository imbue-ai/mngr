// The web's check of a new name, before a create and before a rename. A
// workspace is told from the account's others by its display name, and its
// machine by the host name made from it, so a name is refused when either is
// taken, in any case of letters.
//
// The host name is made as the desktop's backend makes it (`host_names.py`):
// `host-name-cases.json` holds the two to the same names and the same
// refusal, and `test_web_lifecycle_constants_alignment.py` to the same
// constants.

import type { Machine } from "../../connector/machines";
import type {
  WebWorkspaceRecords,
  WorkspaceRecord,
} from "../account/workspaceRecords";
import { connectorRefusal, recordRefusal, refused } from "./failures";
import type { FailedResult } from "./failures";
import type { MachineRoutes } from "./machines";

const ACTIVE_STATE = "active";
const NON_SLUG_RUN = /[^a-z0-9]+/g;
export const HOST_NAME_SLUG_MAX_LENGTH = 32;
const HTTP_BAD_REQUEST = 400;
const HTTP_CONFLICT = 409;

export const NAME_TAKEN_CODE = "NAME_TAKEN";

const NAME_WITHOUT_HOST_NAME_SENTENCE =
  "Workspace name must include at least one letter or number.";

/** `text`'s letters and digits in lower case, every run of anything else as
 * one dash, with no dash at either end. */
function slugCharactersOf(text: string): string {
  return text
    .toLowerCase()
    .replace(NON_SLUG_RUN, "-")
    .replace(/^-+|-+$/g, "");
}

/** The host name a display name makes: its letters and digits in lower case,
 * every run of anything else as one dash, cut to the cap, with no dash at
 * either end. Null for a name with no letter or digit, which makes none. */
export function hostNameSlugOf(displayName: string): string | null {
  const slug = slugCharactersOf(displayName)
    .slice(0, HOST_NAME_SLUG_MAX_LENGTH)
    .replace(/-+$/g, "");
  return slug === "" ? null : slug;
}

export function nameWithoutHostNameRefusal(field: string): FailedResult {
  return refused(HTTP_BAD_REQUEST, NAME_WITHOUT_HOST_NAME_SENTENCE, { field });
}

export interface DuplicateNameDeps {
  readonly records: Pick<WebWorkspaceRecords, "list">;
  readonly machines: Pick<MachineRoutes, "list">;
}

/** The names the account's workspaces and machines already have, in lower
 * case. */
export interface NamesInUse {
  /** The display names of the account's active workspaces. */
  readonly displayNames: ReadonlySet<string>;
  /** The host names of the account's machines. */
  readonly hostNames: ReadonlySet<string>;
}

/** The noun of the name a create with no name is given, as the desktop's
 * backend names one (`make_automatic_workspace_name`): "Gleb's Workspace", or
 * this alone without an owner. */
const AUTOMATIC_NAME_NOUN = "Workspace";
/** Of the name and of its slug: keeps the host name of "<name>'s Workspace
 * <number>" within the cap, so a number of up to four digits is never cut
 * off. */
const OWNER_FIRST_NAME_MAX_LENGTH = 15;
const EMAIL_WORD = /[A-Za-z0-9]+/;

/** The names in use among `records` and `machines`, leaving out those of
 * `exceptWorkspaceId`, which is the workspace being renamed. */
export function namesAmong(
  records: readonly WorkspaceRecord[],
  machines: readonly Machine[],
  exceptWorkspaceId: string | null,
): NamesInUse {
  return {
    displayNames: new Set(
      records
        .filter(
          (record) =>
            record.agent_id !== exceptWorkspaceId &&
            record.state === ACTIVE_STATE,
        )
        .map((record) => record.display_name.trim().toLowerCase()),
    ),
    hostNames: new Set(
      machines
        .filter((machine) => machine.agent_id !== exceptWorkspaceId)
        .map((machine) => machine.host_name.toLowerCase()),
    ),
  };
}

/** Read the names in use, leaving out those of `exceptWorkspaceId`, which is
 * the workspace being renamed. A list that could not be read is a refusal: a
 * name that cannot be checked is not taken on trust. */
export async function namesInUse(
  deps: DuplicateNameDeps,
  exceptWorkspaceId: string | null,
): Promise<
  | { readonly ok: true; readonly names: NamesInUse }
  | { readonly ok: false; readonly refusal: FailedResult }
> {
  const [listedRecords, listedMachines] = await Promise.all([
    deps.records.list(),
    deps.machines.list(),
  ]);
  if (!listedRecords.ok)
    return { ok: false, refusal: recordRefusal(listedRecords.failure) };
  if (!listedMachines.ok)
    return { ok: false, refusal: connectorRefusal(listedMachines) };
  return {
    ok: true,
    names: namesAmong(
      listedRecords.value,
      listedMachines.body,
      exceptWorkspaceId,
    ),
  };
}

/** Whether another workspace has `name`, or another machine the host name it
 * makes, in any case of letters. */
export function isNameTaken(names: NamesInUse, name: string): boolean {
  const hostName = hostNameSlugOf(name);
  return (
    names.displayNames.has(name.trim().toLowerCase()) ||
    (hostName !== null && names.hostNames.has(hostName))
  );
}

/** The owner name an automatic workspace name is made for, as the desktop's
 * backend picks it (`owner_first_name_for_workspace_names`): the first word of
 * the account's display name when it has a letter or digit a host name can
 * hold, cut until its slug fits, else the first run of letters and digits of
 * the email address's local part with a capital. Null when neither has one. */
export function ownerFirstNameOf(
  accountDisplayName: string | null,
  accountEmail: string,
): string | null {
  const firstWord = (accountDisplayName ?? "").trim().split(/\s+/)[0] ?? "";
  if (firstWord !== "") {
    const letters = Array.from(firstWord).slice(0, OWNER_FIRST_NAME_MAX_LENGTH);
    // A letter can make a longer slug than itself: "\u0130" lowercases to two.
    while (
      slugCharactersOf(letters.join("")).length > OWNER_FIRST_NAME_MAX_LENGTH
    )
      letters.pop();
    const cut = letters.join("");
    if (slugCharactersOf(cut) !== "") return cut;
  }
  const emailWord = EMAIL_WORD.exec(accountEmail.split("@")[0] ?? "");
  if (emailWord === null) return null;
  const word = emailWord[0].slice(0, OWNER_FIRST_NAME_MAX_LENGTH);
  return word.charAt(0).toUpperCase() + word.slice(1);
}

/** A name the tab chose for a create and the host name it makes. */
export interface AutomaticName {
  readonly name: string;
  readonly hostName: string;
}

/** The name a create with no name is given and its host name: the first of
 * "Gleb's Workspace", "Gleb's Workspace 2", ... that nothing has, or of
 * "Workspace", "Workspace 2", ... without an owner. */
export function nextAutomaticName(
  names: NamesInUse,
  ownerFirstName: string | null,
): AutomaticName {
  const base =
    ownerFirstName === null
      ? AUTOMATIC_NAME_NOUN
      : `${ownerFirstName}'s ${AUTOMATIC_NAME_NOUN}`;
  for (let number = 1; ; number += 1) {
    const name = number === 1 ? base : `${base} ${number}`;
    const hostName = hostNameSlugOf(name);
    if (hostName !== null && !isNameTaken(names, name))
      return { name, hostName };
  }
}

/** What a name another workspace has is refused with, as a sentence. */
export function nameTakenSentence(name: string): string {
  return `There's already a workspace called ${name.trim()}. Pick a different name.`;
}

export function nameTakenRefusal(name: string, field: string): FailedResult {
  return refused(HTTP_CONFLICT, nameTakenSentence(name), {
    field,
    code: NAME_TAKEN_CODE,
  });
}

/** The name a create is made under and the host name of its machine, from
 * the name the user typed, trimmed: a name left empty is given the next
 * automatic one, made for `ownerFirstName`. A typed name that makes no host
 * name is refused, and so is one that is taken. */
export function createNameOf(
  typed: string,
  names: NamesInUse,
  field: string,
  ownerFirstName: string | null,
):
  | { readonly ok: true; readonly name: string; readonly hostName: string }
  | { readonly ok: false; readonly refusal: FailedResult } {
  if (typed === "")
    return { ok: true, ...nextAutomaticName(names, ownerFirstName) };
  const hostName = hostNameSlugOf(typed);
  if (hostName === null)
    return { ok: false, refusal: nameWithoutHostNameRefusal(field) };
  if (isNameTaken(names, typed))
    return { ok: false, refusal: nameTakenRefusal(typed, field) };
  return { ok: true, name: typed, hostName };
}

/** The refusal of `name` when it is taken; null for a name that is free. */
export async function duplicateNameRefusal(
  deps: DuplicateNameDeps,
  name: string,
  exceptWorkspaceId: string | null,
  field: string,
): Promise<FailedResult | null> {
  const inUse = await namesInUse(deps, exceptWorkspaceId);
  if (!inUse.ok) return inUse.refusal;
  return isNameTaken(inUse.names, name) ? nameTakenRefusal(name, field) : null;
}
