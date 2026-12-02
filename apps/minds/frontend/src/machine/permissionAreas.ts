// How a scope's permissions are grouped, labelled and ordered wherever they
// are shown: the Permissions tab and the grant dialog read one service the
// same way.

import { WILDCARD_PERMISSION_NAME } from "./catalogReading";
import type { ScopeInfo } from "./catalogReading";

const FULL_ACCESS_HEADING = "Full access";
const FULL_ACCESS_GROUP_KEY = "aa-full-access";
const EXTRAS_HEADING = "Extras";
const EXTRAS_GROUP_KEY = "zz-extras";

const IMPLICIT_NOTE_PREFIX = "Granted along with anything below: ";

/** The verbs a name may open with: it then reads as "<Verb> <object>" and is
 * grouped by the object. */
const LEADING_VERBS: ReadonlySet<string> = new Set([
  "read",
  "write",
  "send",
  "get",
  "list",
  "search",
  "create",
  "update",
  "delete",
  "manage",
  "query",
  "fetch",
  "move",
  "duplicate",
  "check",
]);

export interface ClassifiedPermission {
  permission: string;
  label: string;
}

export interface PermissionAreaGroup {
  heading: string;
  isExtras: boolean;
  permissions: ClassifiedPermission[];
}

function capitalize(text: string): string {
  return text.charAt(0).toUpperCase() + text.slice(1).toLowerCase();
}

function stripServicePrefix(permission: string, prefixes: readonly string[]): string {
  const longestFirst = [...prefixes].sort((left, right) => right.length - left.length);
  for (const prefix of longestFirst) {
    if (permission.startsWith(`${prefix}-`)) return permission.slice(prefix.length + 1);
  }
  return permission;
}

/** The group a permission belongs to, that group's heading, and the
 * permission's own label, read off its name. Names follow a handful of
 * conventions (`slack-chat-read`, `github-read-repos`, `<service>-read-all`,
 * a bare `aws-s3`), so this is a heuristic: a shape it does not know gets a
 * group of its own, and nothing is ever dropped. */
export function classifyPermission(
  permission: string,
  scope: string,
  serviceName: string,
): { groupKey: string; heading: string; label: string } {
  if (permission === WILDCARD_PERMISSION_NAME)
    return { groupKey: EXTRAS_GROUP_KEY, heading: EXTRAS_HEADING, label: "Everything (unrestricted)" };
  const remainder = stripServicePrefix(permission, [scope, serviceName]);
  const fullAccess = (label: string) => ({ groupKey: FULL_ACCESS_GROUP_KEY, heading: FULL_ACCESS_HEADING, label });
  if (remainder === "read-all" || remainder === "read") return fullAccess("Read everything");
  if (remainder === "write-all" || remainder === "write") return fullAccess("Change everything");
  if (remainder === "everything" || remainder === "all") return fullAccess("Everything");
  const tokens = remainder.split("-").filter((token) => token !== "");
  if (tokens.length === 0) return { groupKey: remainder, heading: remainder, label: permission };
  const about = (subject: string, label: string) => ({ groupKey: subject, heading: capitalize(subject), label });
  if (tokens.length > 1 && tokens[tokens.length - 1] === "read") {
    const subject = tokens.slice(0, -1).join(" ");
    return about(subject, `Read ${subject}`);
  }
  if (tokens.length > 1 && tokens[tokens.length - 1] === "write") {
    const subject = tokens.slice(0, -1).join(" ");
    return about(subject, `Manage ${subject}`);
  }
  if (tokens.length > 1 && LEADING_VERBS.has(tokens[0])) {
    const subject = tokens.slice(1).join(" ");
    return about(subject, `${capitalize(tokens[0])} ${subject}`);
  }
  const subject = tokens.join(" ");
  return about(subject, capitalize(subject));
}

/** One scope's grantable permissions under the headings a page draws: full
 * access first, then each group where it first appears, the wildcard last. */
export function groupPermissionsByArea(info: ScopeInfo): PermissionAreaGroup[] {
  const groups = new Map<string, { heading: string; permissions: ClassifiedPermission[] }>();
  for (const permission of info.permissionSchemas) {
    const { groupKey, heading, label } = classifyPermission(permission, info.scope, info.serviceName);
    const group = groups.get(groupKey) ?? { heading, permissions: [] };
    groups.set(groupKey, group);
    group.permissions.push({ permission, label });
  }
  const rank = (key: string): number => {
    if (key === FULL_ACCESS_GROUP_KEY) return 0;
    return key === EXTRAS_GROUP_KEY ? 2 : 1;
  };
  const keys = [...groups.keys()];
  const ordered = keys
    .map((key, index) => ({ key, index }))
    .sort((left, right) => rank(left.key) - rank(right.key) || left.index - right.index);
  return ordered.map(({ key }) => {
    const group = groups.get(key);
    if (group === undefined) throw new Error(`no group was made for ${key}`);
    return { heading: group.heading, isExtras: key === EXTRAS_GROUP_KEY, permissions: group.permissions };
  });
}

/** What a scope's grants carry without a choice; "" when nothing is implicit.
 * A permission that cannot be turned off on its own is no toggle, but the
 * user should still be able to find out it is there. */
export function describeImplicitPermissions(info: ScopeInfo): string {
  if (info.implicitPermissionSchemas.length === 0) return "";
  const descriptions = info.implicitPermissionSchemas.map(
    (permission) =>
      info.descriptionByPermissionName.get(permission) ??
      classifyPermission(permission, info.scope, info.serviceName).label,
  );
  return IMPLICIT_NOTE_PREFIX + descriptions.join(" ");
}
