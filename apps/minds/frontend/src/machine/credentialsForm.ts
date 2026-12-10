// A service's credentials form: whether a service is connected by a browser
// sign-in, by typing values in, or by either, the fields to type, their
// labels, whether a name is asked for the account, and how the form is worded.
//
// The fields come from the machine's catalog, which reads them out of the
// command latchkey stores a service's credentials with. The command itself is
// the machine's: a page sends the values, and the machine runs it.

import type { CatalogService } from "../platform/machine/operations";
import { DEFAULT_ACCOUNT } from "./accounts";
import { ownValue } from "./ownValue";
import type { CredentialParameter, ManualCredentialsPrompt, ServiceSignIn } from "./views";

/** The header a registered service sends a typed token under when it names none. */
export const DEFAULT_CREDENTIAL_HEADER = "Authorization: Bearer {token}";

/** A field's name as the label of its input: `access-key-id` reads "Access key id". */
export function humanizeParameterName(name: string): string {
  const spaced = name.replaceAll("-", " ").replaceAll("_", " ").trim();
  return spaced.charAt(0).toUpperCase() + spaced.slice(1);
}

export function credentialParametersOf(fields: readonly string[]): CredentialParameter[] {
  return fields.map((name) => ({ name, label: humanizeParameterName(name) }));
}

/** How a service's next account is connected. `isAccountStored` says the
 * service already has an account: the first is the unnamed default, and every
 * later one typed in is named by the user. `hasBrowserSignIn` is whether the
 * client the page is drawn in has a browser to sign in with: one that has
 * none connects a service by the values the catalog says to type. A service
 * that signs in and takes typed values too carries both. */
export function buildServiceSignIn(
  service: CatalogService,
  isAccountStored: boolean,
  hasBrowserSignIn: boolean,
): ServiceSignIn {
  const parameters = credentialParametersOf(service.sign_in.credential_fields);
  return {
    is_browser_supported: service.sign_in.is_browser_supported && hasBrowserSignIn,
    credential_parameters: parameters,
    is_account_name_required: isAccountStored && parameters.length > 0,
    is_browser_sign_in_missing: service.sign_in.is_browser_supported && !hasBrowserSignIn,
  };
}

/** What connecting a service does. A service with neither a browser sign-in
 * the client can run nor a field to type cannot be connected from a page, so
 * its row says so and opens no form. */
export type ConnectAction = "browser_sign_in" | "credential_form" | "unconnectable";

export function connectActionFor(signIn: ServiceSignIn): ConnectAction {
  if (signIn.is_browser_supported) return "browser_sign_in";
  return signIn.credential_parameters.length > 0 ? "credential_form" : "unconnectable";
}

/** Whether a service that signs in through a browser can be connected by
 * typing values in instead: a token, for nearly every one. */
export function hasCredentialAlternative(signIn: ServiceSignIn): boolean {
  return signIn.is_browser_supported && signIn.credential_parameters.length > 0;
}

/** What a form holds for one field, trimmed, since these are pasted credentials. */
function typedValue(valueByParameterName: Readonly<Record<string, string>>, parameterName: string): string {
  return (ownValue(valueByParameterName, parameterName) ?? "").trim();
}

/** Whether an open form carries everything the machine needs. A blank value
 * is refused there, so the submit waits for all of them. */
export function isCredentialFormComplete(
  signIn: ServiceSignIn,
  valueByParameterName: Readonly<Record<string, string>>,
  accountName: string,
): boolean {
  if (signIn.credential_parameters.length === 0) return false;
  if (signIn.is_account_name_required && accountName.trim() === "") return false;
  return signIn.credential_parameters.every((parameter) => typedValue(valueByParameterName, parameter.name) !== "");
}

export function typedCredentialValues(
  parameters: readonly CredentialParameter[],
  valueByParameterName: Readonly<Record<string, string>>,
): Record<string, string> {
  return Object.fromEntries(
    parameters.map((parameter) => [parameter.name, typedValue(valueByParameterName, parameter.name)]),
  );
}

/** The labels of the fields a form's values leave blank. */
export function blankCredentialLabels(
  parameters: readonly CredentialParameter[],
  valueByParameterName: Readonly<Record<string, string>>,
): string[] {
  return parameters
    .filter((parameter) => typedValue(valueByParameterName, parameter.name) === "")
    .map((parameter) => parameter.label);
}

/** The account typed credentials are stored under. The choice of a new
 * account is the unnamed default, which is what a service's first account
 * is; once a service has one, the user names the next. */
export function typedCredentialsAccount(
  accountChoice: string,
  submittedAccountName: string,
  isAccountNameRequired: boolean,
  newAccountValue: string,
): string {
  if (isAccountNameRequired) return submittedAccountName.trim();
  return accountChoice === newAccountValue ? DEFAULT_ACCOUNT : accountChoice;
}

export interface CredentialInputsDescription {
  /** The inputs as a noun phrase: "a token", "the access key id and secret access key". */
  nounPhrase: string;
  /** The pronoun that refers back to them. */
  pronoun: string;
  /** How the user supplies them. */
  verb: string;
  /** The inputs once they are filled in: "this token", "these values". */
  demonstrative: string;
}

function withIndefiniteArticle(noun: string): string {
  const article = "aeiou".includes(noun.charAt(0).toLowerCase()) ? "an" : "a";
  return `${article} ${noun}`;
}

/** A form's inputs as the user would name them, so the copy never says
 * "credentials", which would read as a username and password. */
export function describeCredentialInputs(parameters: readonly CredentialParameter[]): CredentialInputsDescription {
  const names = parameters.map((parameter) => parameter.label.charAt(0).toLowerCase() + parameter.label.slice(1));
  if (names.length === 1)
    return {
      nounPhrase: withIndefiniteArticle(names[0]),
      pronoun: "it",
      verb: "Paste",
      demonstrative: `this ${names[0]}`,
    };
  const joined = `${names.slice(0, -1).join(", ")} and ${names[names.length - 1]}`;
  return { nounPhrase: `the ${joined}`, pronoun: "them", verb: "Enter", demonstrative: "these values" };
}

/** What a dialog says of a service this client has no way to connect: it has
 * no browser sign-in the client can run, and nothing can be asked for. */
export function unusableCredentialFormMessage(displayName: string): string {
  return `Imbue Studio can't set up ${displayName} from here yet. You can deny this request -- the agent is told.`;
}

function credentialFormMessage(
  displayName: string,
  isBrowserSupported: boolean,
  parameters: readonly CredentialParameter[],
): string {
  const inputs = describeCredentialInputs(parameters);
  // Without a sign-in the form is the only way in, and the instruction says why.
  const opening = isBrowserSupported
    ? `Imbue Studio needs ${inputs.nounPhrase} for ${displayName}.`
    : `${displayName} does not support browser sign-in, so Imbue Studio needs ${inputs.nounPhrase}.`;
  return (
    `${opening} Get ${inputs.pronoun} from ${displayName}, then Approve stores ${inputs.pronoun} and ` +
    "grants the permission."
  );
}

/** The form a grant dialog shows for a service of the catalog, or null when
 * it offers none. A service with no browser sign-in always gets its form,
 * usable or not: an unusable one is the error the dialog has to show, since
 * there is no other way in. A service with a sign-in gets the form only as a
 * working alternative, on a client that has a browser to sign in with
 * (`hasBrowserSignIn`). On one that has none the form is the only way in, and
 * where the service takes no typed value the dialog says it cannot be set up
 * from there. */
export function manualCredentialsPromptFor(
  service: CatalogService,
  displayName: string,
  hasBrowserSignIn: boolean,
): ManualCredentialsPrompt | null {
  const parameters = credentialParametersOf(service.sign_in.credential_fields);
  const isBrowserSupported = service.sign_in.is_browser_supported;
  if (parameters.length === 0) {
    if (!isBrowserSupported) return { parameters: [], message: unusableCredentialFormMessage(displayName) };
    return hasBrowserSignIn ? null : { parameters: [], message: unusableCredentialFormMessage(displayName) };
  }
  return { parameters, message: credentialFormMessage(displayName, isBrowserSupported, parameters) };
}
