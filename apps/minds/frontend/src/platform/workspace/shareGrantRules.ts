// The rules deciding which entries a workspace's grants document may carry:
// what a save checks before anything is written, and what the share panel
// checks before a typed entry becomes a row. The desktop's backend runs the
// same rules for a workspace on a template from before the routes
// (share_grant_validation.py), and the connector applies its own when the
// grants are pushed and stays the authority.
//
// Addresses and domains are compared, and stored, trimmed and lowercased (a
// domain also loses a leading `@`), which is the form the workspace's gateway
// compares a visitor's address against. A refusal names that form in its
// message and carries the entry as it was sent in `value`, so the panel can
// mark the row the granter typed.
//
// An internationalized label is accepted as written and stored lowercased in
// Unicode, never as punycode: the gateway lowercases both sides and never
// decodes, so a punycode entry would match nobody.

import type {
  SharingGrantList,
  SharingGrantsDocument,
} from "../../models/workspaceOptions";

/** The scope a refusal names for the workspace's own lists; every other
 * scope is named by the app whose list carried the entry. */
export const WORKSPACE_GRANT_SCOPE = "workspace";

export type GrantRefusalKind = "user" | "email" | "email_domain";

/** One entry a grants document may not carry, and the reason the panel shows. */
export interface GrantRefusal {
  /** "workspace", or the name of the app whose list carried the entry. */
  scope: string;
  kind: GrantRefusalKind;
  /** The entry exactly as the caller sent it. */
  value: string;
  message: string;
}

/** What the rules judge an entry by, beside the document itself. */
export interface GrantRuleFacts {
  /** The granter's own address, which may never be granted. */
  readonly granterEmail: string;
  /** The mail providers anyone can sign up at, which no domain grant may name. */
  readonly publicEmailDomains: ReadonlySet<string>;
}

// Simpler than RFC 5321: a label is letters and digits of any script with
// inner hyphens, and the last label is letters only, at least two.
const DOMAIN_LABEL = String.raw`[\p{L}\p{N}](?:[\p{L}\p{N}]|-)*(?<!-)`;
const DOMAIN_PATTERN = new RegExp(
  `^${DOMAIN_LABEL}(?:\\.${DOMAIN_LABEL})*\\.\\p{L}{2,}$`,
  "u",
);
const EMAIL_LOCAL_PART_PATTERN = /^[^@\s]+$/;

/** The form an address is compared by, and stored as. */
export function normalizeGrantAddress(value: string): string {
  return value.trim().toLowerCase();
}

/** The form a user id is compared by, and stored as: an id is opaque, so its
 * case is kept. */
export function normalizeGrantUserId(value: string): string {
  return value.trim();
}

/** The form a domain is compared by, and stored as: `@example.com` is the
 * same grant as `example.com`. */
export function normalizeGrantDomain(value: string): string {
  const normalized = normalizeGrantAddress(value);
  return normalized.startsWith("@") ? normalized.slice(1) : normalized;
}

export function isEmailDomain(value: string): boolean {
  return DOMAIN_PATTERN.test(normalizeGrantDomain(value));
}

export function isEmailAddress(value: string): boolean {
  const normalized = normalizeGrantAddress(value);
  const separatorIdx = normalized.indexOf("@");
  if (separatorIdx < 0) return false;
  return (
    EMAIL_LOCAL_PART_PATTERN.test(normalized.slice(0, separatorIdx)) &&
    isEmailDomain(normalized.slice(separatorIdx + 1))
  );
}

function normalizedGrantList(grants: SharingGrantList): SharingGrantList {
  return {
    users: (grants.users ?? []).map(normalizeGrantUserId),
    emails: grants.emails.map(normalizeGrantAddress),
    email_domains: grants.email_domains.map(normalizeGrantDomain),
  };
}

/** `document` in the form it is stored in, so the file holds what was checked. */
export function normalizedGrantsDocument(
  document: SharingGrantsDocument,
): SharingGrantsDocument {
  return {
    workspace: normalizedGrantList(document.workspace),
    services: Object.fromEntries(
      Object.entries(document.services).map(([name, entry]) => [
        name,
        normalizedGrantList(entry),
      ]),
    ),
  };
}

/** The one domain a granter may grant as a whole: their own address's. ""
 * for an address at a public provider, which nobody may grant. */
export function grantableEmailDomain(
  granterEmail: string,
  publicEmailDomains: ReadonlySet<string>,
): string {
  const normalized = normalizeGrantAddress(granterEmail);
  const ownDomain = normalized.slice(normalized.lastIndexOf("@") + 1);
  return publicEmailDomains.has(ownDomain) ? "" : ownDomain;
}

/** Why a new address may not be granted, or null when it may. An entry is
 * judged against the list it sits in before its own value is, so a second
 * copy in one list is a duplicate whatever it holds. */
export function emailRefusalMessage(
  normalized: string,
  granterEmail: string,
  alreadyGranted: ReadonlySet<string>,
  stored: ReadonlySet<string>,
): string | null {
  if (alreadyGranted.has(normalized))
    return `${normalized} is already granted here.`;
  if (stored.has(normalized)) return null;
  if (!isEmailAddress(normalized))
    return `${normalized} is not an email address.`;
  if (normalized === normalizeGrantAddress(granterEmail))
    return `${normalized} is your own address.`;
  return null;
}

/** Why a new domain may not be granted, or null when it may. `ownDomain` is
 * what `grantableEmailDomain` answers for the granter. */
export function emailDomainRefusalMessage(
  normalized: string,
  ownDomain: string,
  publicEmailDomains: ReadonlySet<string>,
  alreadyGranted: ReadonlySet<string>,
  stored: ReadonlySet<string>,
): string | null {
  if (alreadyGranted.has(normalized))
    return `${normalized} is already granted here.`;
  if (stored.has(normalized)) return null;
  if (!isEmailDomain(normalized)) return `${normalized} is not a domain.`;
  if (publicEmailDomains.has(normalized))
    return `${normalized} cannot be granted permissions because it is a public email provider.`;
  if (ownDomain === "")
    return `${normalized} cannot be granted: domain grants need an account at a non-public email domain, and yours is at a public provider.`;
  if (normalized !== ownDomain)
    return `${normalized} is not your domain; you can only share with everyone at ${ownDomain}.`;
  return null;
}

function userRefusalMessage(
  normalized: string,
  alreadyGranted: ReadonlySet<string>,
  stored: ReadonlySet<string>,
): string | null {
  // Emptiness is judged before duplication: a blank is not an entry at all,
  // so a second blank is not a duplicate of the first.
  if (stored.has(normalized)) return null;
  if (normalized === "") return "This entry is empty.";
  if (alreadyGranted.has(normalized))
    return `${normalized} is already granted here.`;
  return null;
}

/** The refusals of one list's entries of one kind, each entry judged against
 * the ones before it in the list. */
function refuseEntries(
  values: readonly string[],
  scope: string,
  kind: GrantRefusalKind,
  normalize: (value: string) => string,
  refusalMessage: (
    normalized: string,
    alreadyGranted: ReadonlySet<string>,
  ) => string | null,
): GrantRefusal[] {
  const alreadyGranted = new Set<string>();
  const refusals: GrantRefusal[] = [];
  for (const value of values) {
    const normalized = normalize(value);
    const message = refusalMessage(normalized, alreadyGranted);
    if (message !== null) refusals.push({ scope, kind, value, message });
    alreadyGranted.add(normalized);
  }
  return refusals;
}

function refuseNewEntries(
  grants: SharingGrantList,
  storedGrants: SharingGrantList,
  scope: string,
  facts: GrantRuleFacts,
): GrantRefusal[] {
  const storedUserIds = new Set(
    (storedGrants.users ?? []).map(normalizeGrantUserId),
  );
  const storedAddresses = new Set(
    storedGrants.emails.map(normalizeGrantAddress),
  );
  const storedDomains = new Set(
    storedGrants.email_domains.map(normalizeGrantDomain),
  );
  const ownDomain = grantableEmailDomain(
    facts.granterEmail,
    facts.publicEmailDomains,
  );
  return [
    ...refuseEntries(
      grants.users ?? [],
      scope,
      "user",
      normalizeGrantUserId,
      (normalized, alreadyGranted) =>
        userRefusalMessage(normalized, alreadyGranted, storedUserIds),
    ),
    ...refuseEntries(
      grants.emails,
      scope,
      "email",
      normalizeGrantAddress,
      (normalized, alreadyGranted) =>
        emailRefusalMessage(
          normalized,
          facts.granterEmail,
          alreadyGranted,
          storedAddresses,
        ),
    ),
    ...refuseEntries(
      grants.email_domains,
      scope,
      "email_domain",
      normalizeGrantDomain,
      (normalized, alreadyGranted) =>
        emailDomainRefusalMessage(
          normalized,
          ownDomain,
          facts.publicEmailDomains,
          alreadyGranted,
          storedDomains,
        ),
    ),
  ];
}

const NO_GRANTS: SharingGrantList = { users: [], emails: [], email_domains: [] };

/** Every entry `document` adds that must not be granted, the workspace's scope
 * first and then each app's by name. An entry `storedDocument` already holds
 * is in force and is never refused again, so only what a save introduces is
 * checked. */
export function validateGrantsDocument(
  document: SharingGrantsDocument,
  storedDocument: SharingGrantsDocument,
  facts: GrantRuleFacts,
): GrantRefusal[] {
  const refusals = refuseNewEntries(
    document.workspace,
    storedDocument.workspace,
    WORKSPACE_GRANT_SCOPE,
    facts,
  );
  for (const appName of Object.keys(document.services).sort())
    refusals.push(
      ...refuseNewEntries(
        document.services[appName],
        Object.hasOwn(storedDocument.services, appName)
          ? storedDocument.services[appName]
          : NO_GRANTS,
        appName,
        facts,
      ),
    );
  return refusals;
}
