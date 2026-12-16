// The create of an account's first workspace, sent without the form: what the
// create form would send from its defaults under its remote preset (Imbue
// Cloud), or its local one when the defaults say the first run is local.

import type { CreateFormDefaults } from "../../../models/create";
import { fetchCreateFormDefaults } from "../../../models/create";
import { CreateFormModel } from "./form-model";

/**
 * Whether a cached defaults payload can still back a cloud create under the
 * account. The start page reads the defaults when it mounts, before anyone
 * has signed in; a payload read under another account (or none) cannot name
 * this one for the create to run under.
 */
export function areDefaultsStale(defaults: CreateFormDefaults | null, accountId: string): boolean {
  return defaults === null || defaults.account?.user_id !== accountId;
}

/** The create form as the first workspace's create fills it in: its remote preset, or its local one when the
 * defaults say the first run is local. */
function firstRunForm(defaults: CreateFormDefaults, accountId: string): CreateFormModel {
  const model = new CreateFormModel();
  model.applyDefaults(defaults);
  model.accountId = accountId;
  model.applyPreset(defaults.is_first_run_local === true ? "local" : "remote");
  return model;
}

/** The first workspace's create under the account, submitted without the form. */
export function firstWorkspaceCreateBody(defaults: CreateFormDefaults, accountId: string): Record<string, unknown> {
  return { ...firstRunForm(defaults, accountId).submitBody() };
}

/** Whether the first workspace's create raises the question of setting a master password, by the form's own rule. */
export function isFirstRunCreateAskingAboutBackups(defaults: CreateFormDefaults, accountId: string): boolean {
  return firstRunForm(defaults, accountId).isMasterPasswordQuestionRaised();
}

/**
 * The defaults the first workspace's create under the account is built from:
 * `cached` where it names the account, else a read that skips the local
 * probes, read again with them when it says the first run is local, which
 * needs them. Rejects when the defaults cannot be read.
 */
export async function readFirstWorkspaceDefaults(
  accountId: string,
  cached: CreateFormDefaults | null,
): Promise<CreateFormDefaults> {
  const loaded =
    cached !== null && !areDefaultsStale(cached, accountId)
      ? cached
      : await fetchCreateFormDefaults(null, accountId, true);
  return loaded.is_first_run_local === true ? fetchCreateFormDefaults(null, accountId, false) : loaded;
}
