// The plan section built from the connector's account answer.

import { describe, expect, it } from "vitest";
import { accountInfo } from "../../testing";
import type { AccountInfo } from "../connector/plan";
import { accountPlanViewOf, withBackupStorageUsage } from "./planView";

const GB = 1024 ** 3;

function info(
  usage: Record<string, unknown>,
  entitlements: Record<string, unknown>,
  planName = "explorer",
): AccountInfo {
  return accountInfo({
    plan_name: planName,
    available_plans: ["explorer", "paid"],
    usage,
    entitlements,
  } as Partial<AccountInfo>);
}

/** An explorer account that is within every limit of its plan. */
function explorerInfo(): AccountInfo {
  return info(
    {
      remote_workspaces: 1,
      buckets: 2,
      total_bucket_bytes: 1.5 * GB,
      llm_spend_usd_this_period: 12.345,
      llm_budget_resets_at: "2026-08-01T00:00:00Z",
      active_synced_workspaces: 4,
      shared_workspaces: 3,
    },
    {
      max_remote_workspaces: 2,
      max_buckets: 5,
      max_total_bucket_bytes: 50 * GB,
      monthly_llm_spend_usd: 0.0,
      max_active_synced_workspaces: 200,
      max_shared_workspaces: 50,
    },
  );
}

function rowOf(view: ReturnType<typeof accountPlanViewOf>, label: string) {
  const row = view.usage_rows.find((each) => each.label === label);
  if (row === undefined) throw new Error(`no row is labelled ${label}`);
  return row;
}

describe("the plan view", () => {
  it("words each quota as the accounts page shows it", () => {
    const view = accountPlanViewOf(
      info(
        {
          remote_workspaces: 2,
          total_bucket_bytes: 1.5 * GB,
          buckets: 3,
          llm_spend_usd_this_period: 1.234,
          active_synced_workspaces: 4,
          shared_workspaces: 1,
        },
        {
          max_remote_workspaces: 5,
          max_total_bucket_bytes: 10 * GB,
          max_buckets: 6,
          monthly_llm_spend_usd: 20,
          max_active_synced_workspaces: 8,
          max_shared_workspaces: 2,
        },
      ),
    );

    expect(view.plan_display_name).toBe("Contributor");
    expect(view.available_plans).toEqual(["explorer", "paid"]);
    expect(
      view.usage_rows.map((row) => [row.label, row.used, row.limit]),
    ).toEqual([
      ["Remote workspaces", "2", "5"],
      ["Backup storage", "1.5 GB", "10.0 GB"],
      ["Backup repositories", "3", "6"],
      ["AI spend (Imbue Cloud)", "$1.23", "$20.00 / month"],
      ["Synced workspaces", "4", "8"],
      ["Shared workspaces", "1", "2"],
    ]);
    expect(view.is_over_storage_quota).toBe(false);
    expect(view.is_at_bucket_quota).toBe(false);
    expect(view.is_sharing_workspaces).toBe(true);
  });

  it("names the plan and prints a spend and a plan with no AI budget to the cent", () => {
    const view = accountPlanViewOf(explorerInfo());

    expect(view.plan_name).toBe("explorer");
    expect(view.plan_display_name).toBe("Contributor");
    expect(rowOf(view, "Backup storage")).toMatchObject({
      used: "1.5 GB",
      limit: "50.0 GB",
    });
    expect(rowOf(view, "AI spend (Imbue Cloud)")).toMatchObject({
      used: "$12.35",
      limit: "$0.00 / month",
    });
    expect(rowOf(view, "Shared workspaces")).toMatchObject({
      used: "3",
      limit: "50",
    });
  });

  it("prints storage with one decimal, and a figure exactly half way to the even one", () => {
    const stored = (bytes: number): string =>
      rowOf(
        accountPlanViewOf(info({ total_bucket_bytes: bytes }, {})),
        "Backup storage",
      ).used;
    const spent = (dollars: number): string =>
      rowOf(
        accountPlanViewOf(info({ llm_spend_usd_this_period: dollars }, {})),
        "AI spend (Imbue Cloud)",
      ).used;

    expect(stored(0)).toBe("0.0 GB");
    expect(stored(50 * GB)).toBe("50.0 GB");
    expect(stored(Math.trunc(1.5 * GB))).toBe("1.5 GB");
    expect(stored(0.25 * GB)).toBe("0.2 GB");
    expect(stored(0.75 * GB)).toBe("0.8 GB");
    expect(stored(1.25 * GB)).toBe("1.2 GB");
    expect(stored(0.25 * GB + 1)).toBe("0.3 GB");
    expect(spent(12.125)).toBe("$12.12");
    expect(spent(12.375)).toBe("$12.38");
    expect(spent(12.13)).toBe("$12.13");
  });

  it("shows the free plan as Explorer, and reads a missing number as none", () => {
    const view = accountPlanViewOf(info({}, {}, "free"));

    expect(view.plan_name).toBe("free");
    expect(view.plan_display_name).toBe("Explorer");
    expect(view.usage_rows[0]).toMatchObject({ used: "0", limit: "0" });
    // No room for a repository is the cap reached.
    expect(view.is_at_bucket_quota).toBe(true);
    expect(view.is_sharing_workspaces).toBe(false);
  });

  it("offers the shared workspaces only while the account holds a share", () => {
    const noneShared = info({ remote_workspaces: 1, shared_workspaces: 0 }, {});
    // A connector from before the count answers none at all.
    const noCount = info({ remote_workspaces: 1 }, {});

    expect(accountPlanViewOf(explorerInfo()).is_sharing_workspaces).toBe(true);
    expect(accountPlanViewOf(noneShared).is_sharing_workspaces).toBe(false);
    expect(accountPlanViewOf(noCount).is_sharing_workspaces).toBe(false);
  });

  it("says when the stored backups are over the plan's room", () => {
    const within = accountPlanViewOf(explorerInfo());
    const over = accountPlanViewOf(
      info(
        { total_bucket_bytes: 51 * GB },
        { max_total_bucket_bytes: 50 * GB },
      ),
    );

    expect(within.is_over_storage_quota).toBe(false);
    expect(over.is_over_storage_quota).toBe(true);
  });

  it("reads an answer with no fields as an account with nothing", () => {
    const view = accountPlanViewOf({} as AccountInfo);

    expect(view.plan_name).toBe("");
    expect(view.available_plans).toEqual([]);
    expect(rowOf(view, "Remote workspaces").used).toBe("0");
    expect(rowOf(view, "Backup storage").limit).toBe("0.0 GB");
  });
});

describe("the backup store's count over the account's answer", () => {
  it("replaces the stored bytes and their limit, and nothing else", () => {
    const answered = explorerInfo();

    const view = accountPlanViewOf(
      withBackupStorageUsage(answered, {
        used_bytes: 60 * GB,
        quota_bytes: 50 * GB,
        hard_limit_bytes: 55 * GB,
        mode: "active",
      }),
    );

    expect(rowOf(view, "Backup storage")).toMatchObject({
      used: "60.0 GB",
      limit: "50.0 GB",
    });
    expect(view.is_over_storage_quota).toBe(true);
    expect(rowOf(view, "Backup repositories").used).toBe("2");
    expect(answered.usage.total_bucket_bytes).toBe(1.5 * GB);
  });
});
