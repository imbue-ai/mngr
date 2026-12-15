// The plan and usage section of the accounts page, built from the
// connector's account answer.

import type { AccountPlanView } from "../../models/accountsDetail";
import type { AccountInfo, BackupUsage } from "../connector/plan";

const BYTES_PER_GB = 1024 ** 3;

/** The name a person is shown for a stored plan name, where the two differ. */
export const PLAN_DISPLAY_NAME_BY_NAME: Readonly<Record<string, string>> = {
  explorer: "Contributor",
  free: "Explorer",
};

/** `value` with `digits` decimals, a value exactly half way between two of
 * them going to the even one: a quarter of a gigabyte reads 0.2 GB, where
 * `toFixed` sends it up to 0.3. */
function fixed(value: number, digits: number): string {
  // Only an odd number of these binary fractions is exactly half way.
  const fractions = value * 2 ** (digits + 1);
  if (!Number.isInteger(fractions) || fractions % 2 === 0)
    return value.toFixed(digits);
  const below = (fractions * 5 ** digits - 1) / 2;
  const even = below % 2 === 0 ? below : below + 1;
  return (even / 10 ** digits).toFixed(digits);
}

function gigabytes(byteCount: number): string {
  return `${fixed(byteCount / BYTES_PER_GB, 1)} GB`;
}

function dollars(amount: number): string {
  return `$${fixed(amount, 2)}`;
}

function planDisplayName(planName: string): string {
  return (
    PLAN_DISPLAY_NAME_BY_NAME[planName] ??
    planName.charAt(0).toUpperCase() + planName.slice(1).toLowerCase()
  );
}

function wholeNumber(value: unknown): number {
  return typeof value === "number" && Number.isFinite(value)
    ? Math.trunc(value)
    : 0;
}

function amount(value: unknown): number {
  return typeof value === "number" && Number.isFinite(value) ? value : 0;
}

function fieldsOf(value: unknown): Record<string, unknown> {
  return value !== null && typeof value === "object"
    ? (value as Record<string, unknown>)
    : {};
}

/** The connector's account answer with the backup store's own count of what
 * the account's backups hold, and the limit the store holds them to, in
 * place of the answer's. The store counts every upload as it lands, and it is
 * what a cleanup of the account's backups measures against. */
export function withBackupStorageUsage(
  info: AccountInfo,
  stored: BackupUsage,
): AccountInfo {
  return {
    ...info,
    usage: { ...info.usage, total_bucket_bytes: stored.used_bytes },
    entitlements: {
      ...info.entitlements,
      max_total_bucket_bytes: stored.quota_bytes,
    },
  };
}

/** The section as the page draws it. An answer that lacks a field reads as
 * an account with none of it. */
export function accountPlanViewOf(info: AccountInfo): AccountPlanView {
  const answered = fieldsOf(info);
  const usage = fieldsOf(answered["usage"]);
  const entitlements = fieldsOf(answered["entitlements"]);
  const used = (key: string): number => wholeNumber(usage[key]);
  const allowed = (key: string): number => wholeNumber(entitlements[key]);
  const planName =
    typeof answered["plan_name"] === "string" ? answered["plan_name"] : "";
  const availablePlans: unknown = answered["available_plans"];
  return {
    plan_name: planName,
    plan_display_name: planDisplayName(planName),
    available_plans: Array.isArray(availablePlans)
      ? availablePlans.filter(
          (plan): plan is string => typeof plan === "string",
        )
      : [],
    usage_rows: [
      {
        label: "Remote workspaces",
        used: String(used("remote_workspaces")),
        limit: String(allowed("max_remote_workspaces")),
        note: "Stopped remote workspaces still count until destroyed.",
      },
      {
        label: "Backup storage",
        used: gigabytes(used("total_bucket_bytes")),
        limit: gigabytes(allowed("max_total_bucket_bytes")),
        note: "Total across all workspace backups; new backups pause while over the limit until space is freed.",
      },
      {
        label: "Backup repositories",
        used: String(used("buckets")),
        limit: String(allowed("max_buckets")),
        note: "",
      },
      {
        label: "AI spend (Imbue Cloud)",
        used: dollars(amount(usage["llm_spend_usd_this_period"])),
        limit: `${dollars(amount(entitlements["monthly_llm_spend_usd"]))} / month`,
        note: "Applies only to Imbue-Cloud-provided AI; your own subscription or API key is never limited.",
      },
      {
        label: "Synced workspaces",
        used: String(used("active_synced_workspaces")),
        limit: String(allowed("max_active_synced_workspaces")),
        note: "",
      },
      {
        label: "Shared workspaces",
        used: String(used("shared_workspaces")),
        limit: String(allowed("max_shared_workspaces")),
        note: "A share of a destroyed or missing workspace still counts until you remove it.",
      },
    ],
    // Offers the cleanup of the account's backups.
    is_over_storage_quota:
      used("total_bucket_bytes") > allowed("max_total_bucket_bytes"),
    // Offers the review of destroyed workspaces' backups: their repositories
    // count against the cap until they are deleted.
    is_at_bucket_quota: used("buckets") >= allowed("max_buckets"),
    is_sharing_workspaces: used("shared_workspaces") > 0,
  };
}
