import { describe, expect, it } from "vitest";
import { launchModeLabel } from "../../../models/create";
import type { CreateFormDefaults } from "../../../models/create";
import { CONNECTION_BACKEND_OPTIONS, retryPrefill } from "../../../testing";
import {
  CONNECTION_LAUNCH_PREFIX,
  CreateFormModel,
  DEFAULT_RESTIC_ENV,
  LOCAL_CONNECTION_SUFFIX,
  isMasterPasswordRequiredRefusal,
  normalizeCreateApiError,
  regionChoiceLabel,
} from "./form-model";

function buildDefaults(
  overrides: Partial<CreateFormDefaults> = {},
): CreateFormDefaults {
  return {
    account: {
      user_id: "user-1",
      email: "alice@example.com",
      state: "SIGNED_IN",
      is_connection_owner_eligible: true,
    },
    // The backend never sends the connection-only modes (AWS, GCP, AZURE, MODAL).
    launch_modes: ["IMBUE_CLOUD", "LIMA", "DOCKER", "VULTR"],
    selected_launch_mode: "IMBUE_CLOUD",
    docker_runtimes: ["RUNC", "RUNSC"],
    selected_docker_runtime: "RUNSC",
    backup_providers: ["IMBUE_CLOUD", "API_KEY", "CONFIGURE_LATER"],
    selected_backup_provider: "IMBUE_CLOUD",
    region_options_by_launch_mode: {
      IMBUE_CLOUD: ["us-west", "eu-central"],
      VULTR: ["ewr"],
      MODAL: ["any", "nearest", "us-east", "eu-west"],
      AWS: ["us-west-2", "us-east-1"],
    },
    region_selected_by_launch_mode: {
      IMBUE_CLOUD: "us-west",
      VULTR: "ewr",
      MODAL: "any",
      AWS: "us-west-2",
    },
    instance_types_by_backend: {
      AWS: [
        ["t3.large", "t3.large (8 GB)"],
        ["t3.xlarge", "t3.xlarge (16 GB)"],
      ],
    },
    default_instance_type_by_backend: { AWS: "t3.large" },
    machine_size_defaults_by_launch_mode: {
      DOCKER: { cpu_count: 4, memory_gb: 8, disk_gb: null },
      LIMA: { cpu_count: 2, memory_gb: 4, disk_gb: 100 },
      MODAL: { cpu_count: 2, memory_gb: 4, disk_gb: null },
      AWS: { cpu_count: null, memory_gb: null, disk_gb: 50 },
    },
    cloud_accounts: [
      {
        name: "aws_acct",
        alias: "team aws",
        backend: "aws",
        region: "us-west-2",
        owner_user_id: "user-1",
        is_region_pinned: true,
      },
      {
        name: "modal_acct",
        alias: "my modal",
        backend: "modal",
        region: "",
        owner_user_id: "local",
        is_region_pinned: false,
      },
    ],
    connection_backends: [...CONNECTION_BACKEND_OPTIONS],
    git_url: "https://github.com/imbue-ai/default-workspace-template.git",
    branch: "minds-v9.9.9",
    color: "#0b292b",
    prefill: null,
    local_prerequisites: [
      {
        key: "DOCKER",
        is_available: false,
        summary: "Docker is not installed.",
        install_command: "",
        docs_url: "https://d",
      },
      {
        key: "RUNSC",
        is_available: false,
        summary: "No runsc on macOS.",
        install_command: "",
        docs_url: "https://g",
      },
      {
        key: "LIMA",
        is_available: true,
        summary: "Lima is built in.",
        install_command: "",
        docs_url: "https://q",
      },
    ],
    local_launch_mode: "LIMA",
    ...overrides,
  };
}

/** A Linux machine with Docker running and nothing else. */
const LINUX_WITH_DOCKER: Partial<CreateFormDefaults> = {
  selected_docker_runtime: "RUNC",
  local_prerequisites: [
    {
      key: "DOCKER",
      is_available: true,
      summary: "Docker is running.",
      install_command: "",
      docs_url: "https://d",
    },
    {
      key: "RUNSC",
      is_available: false,
      summary: "gVisor (runsc) is not registered with Docker.",
      install_command: "sudo apt-get install -y runsc",
      docs_url: "https://g",
    },
    {
      key: "LIMA",
      is_available: false,
      summary: "QEMU is not installed.",
      install_command: "sudo apt-get install -y qemu-system-x86",
      docs_url: "https://q",
    },
  ],
  local_launch_mode: "DOCKER",
};

/** A Linux machine with no local backend runnable; the local preset still resolves to Docker. */
const LINUX_WITH_NOTHING: Partial<CreateFormDefaults> = {
  selected_docker_runtime: "RUNC",
  local_prerequisites: [
    {
      key: "DOCKER",
      is_available: false,
      summary: "Docker is not installed.",
      install_command: "",
      docs_url: "https://d",
    },
    {
      key: "RUNSC",
      is_available: false,
      summary: "No runsc.",
      install_command: "",
      docs_url: "https://g",
    },
    {
      key: "LIMA",
      is_available: false,
      summary: "QEMU is not installed.",
      install_command: "",
      docs_url: "https://q",
    },
  ],
  local_launch_mode: "DOCKER",
};

describe("CreateFormModel", () => {
  it("applies presets by filling the advanced selects (the submit source of truth)", () => {
    const model = new CreateFormModel();
    model.applyDefaults(buildDefaults({ account: null }));
    model.applyPreset("local");
    expect(model.launchValue).toBe("LIMA");
    expect(model.backupProvider).toBe("CONFIGURE_LATER");
    // Picking remote on the device picks Imbue Cloud; the account comes from the window, never from the pick.
    model.applyPreset("remote");
    expect(model.launchValue).toBe("IMBUE_CLOUD");
    expect(model.accountId).toBe("");
  });

  it("points the own-cloud preset at the first connection on offer under the selected owner, else Vultr", () => {
    const model = new CreateFormModel();
    model.applyDefaults(buildDefaults());
    model.applyPreset("own-cloud");
    expect(model.launchValue).toBe("CONNECTION:aws_acct");
    expect(model.launchSelection()).toEqual({ mode: "AWS", cloudAccount: "aws_acct" });
    // Under an account the preset leaves Imbue backups on.
    expect(model.backupProvider).toBe("IMBUE_CLOUD");

    model.applyDefaults(buildDefaults({ cloud_accounts: [] }));
    model.applyPreset("own-cloud");
    expect(model.launchValue).toBe("VULTR");

    // With no account selected, only this device's connections are on offer: the account's own is not.
    model.applyDefaults(buildDefaults());
    model.accountId = "";
    model.applyPreset("own-cloud");
    expect(model.launchValue).toBe("CONNECTION:modal_acct");
  });

  it("points the local preset at whichever local backend this machine can run", () => {
    // On a Linux box with Docker but no QEMU the local preset must not pick Lima.
    const model = new CreateFormModel();
    model.applyDefaults(buildDefaults(LINUX_WITH_DOCKER));
    model.applyPreset("local");
    expect(model.launchValue).toBe("DOCKER");
    expect(model.unmetPrerequisiteForSubmit()).toBeNull();
  });

  it("names the unmet prerequisite behind the current selection, runtime included", () => {
    const model = new CreateFormModel();
    model.applyDefaults(buildDefaults(LINUX_WITH_DOCKER));
    model.launchValue = "LIMA";
    expect(model.unmetPrerequisiteForSubmit()?.summary).toBe(
      "QEMU is not installed.",
    );
    model.launchValue = "DOCKER";
    model.runtime = "RUNSC";
    expect(model.unmetPrerequisiteForSubmit()?.key).toBe("RUNSC");
    model.runtime = "RUNC";
    expect(model.unmetPrerequisiteForSubmit()).toBeNull();
    // Cloud modes depend on nothing local.
    model.launchValue = "IMBUE_CLOUD";
    expect(model.unmetPrerequisiteForSubmit()).toBeNull();
  });

  it("holds submit on the local preset's backend through the compute select it fills", () => {
    // The create would only fail, slowly, where the notice already says what
    // to do, so a click on the local card with nothing runnable is refused too.
    const model = new CreateFormModel();
    model.applyDefaults(buildDefaults(LINUX_WITH_DOCKER));
    model.applyPreset("local");
    expect(model.unmetPrerequisiteForSubmit()).toBeNull();

    model.applyDefaults(buildDefaults(LINUX_WITH_NOTHING));
    model.applyPreset("local");
    expect(model.unmetPrerequisiteForSubmit()?.summary).toBe(
      "Docker is not installed.",
    );
    // Check again found Docker up: the same selection submits.
    model.refreshPrerequisites(buildDefaults(LINUX_WITH_DOCKER));
    expect(model.unmetPrerequisiteForSubmit()).toBeNull();
  });

  it("keys the local preset's need on the local backend, not on the current selection", () => {
    // The local card's notice must say what the preset would need, whichever
    // mode the advanced view has selected: Docker is ready here, so nothing,
    // even while the selected mode (Lima) has its own unmet need.
    const model = new CreateFormModel();
    expect(model.unmetPrerequisiteForLocalPreset()).toBeNull();
    model.applyDefaults(buildDefaults(LINUX_WITH_DOCKER));
    model.launchValue = "LIMA";
    expect(model.unmetPrerequisiteForLaunchMode()?.key).toBe("LIMA");
    expect(model.unmetPrerequisiteForLocalPreset()).toBeNull();

    // A Linux with no Docker: the preset still resolves to Docker, and its
    // need is reported even while a cloud mode is selected.
    model.applyDefaults(buildDefaults(LINUX_WITH_NOTHING));
    model.launchValue = "IMBUE_CLOUD";
    expect(model.unmetPrerequisiteForLaunchMode()).toBeNull();
    expect(model.unmetPrerequisiteForLocalPreset()?.summary).toBe(
      "Docker is not installed.",
    );
  });

  it("re-reads the prerequisites without disturbing the rest of the form", () => {
    const model = new CreateFormModel();
    model.applyDefaults(buildDefaults(LINUX_WITH_DOCKER));
    model.applyPreset("local");
    model.hostName = "my-box";
    const lima = {
      key: "LIMA" as const,
      is_available: true,
      summary: "Ready.",
      install_command: "",
      docs_url: "https://q",
    };
    const limaReady = buildDefaults({
      ...LINUX_WITH_DOCKER,
      local_prerequisites: [lima],
      local_launch_mode: "LIMA",
    });
    model.refreshPrerequisites(limaReady);
    expect(model.hostName).toBe("my-box");
    // The local preset follows the refreshed choice.
    expect(model.launchValue).toBe("LIMA");
    expect(model.unmetPrerequisiteForSubmit()).toBeNull();

    // An explicit pick (which the view makes by clearing the preset) stays put.
    model.selectedPreset = null;
    model.launchValue = "DOCKER";
    model.refreshPrerequisites(limaReady);
    expect(model.launchValue).toBe("DOCKER");
  });

  it("requires an account only for imbue_cloud compute or backups", () => {
    const model = new CreateFormModel();
    model.applyDefaults(buildDefaults({ account: null }));
    model.launchValue = "IMBUE_CLOUD";
    expect(model.imbueCloudNeedsAccount()).toBe(true);
    model.launchValue = "LIMA";
    model.backupProvider = "CONFIGURE_LATER";
    expect(model.imbueCloudNeedsAccount()).toBe(false);
  });

  it("takes up a mid-form sign-in's account without disturbing the rest of the form", () => {
    const model = new CreateFormModel();
    model.applyDefaults(buildDefaults({ account: null }));
    model.hostName = "my-machine";
    expect(model.imbueCloudNeedsAccount()).toBe(true);
    expect(model.selectedAccountEmail()).toBe("");

    model.adoptAccount(
      buildDefaults({
        account: {
          user_id: "user-new",
          email: "new@example.com",
          state: "SIGNED_IN",
          is_connection_owner_eligible: true,
        },
      }),
    );

    expect(model.accountId).toBe("user-new");
    expect(model.selectedAccountEmail()).toBe("new@example.com");
    expect(model.imbueCloudNeedsAccount()).toBe(false);
    expect(model.hostName).toBe("my-machine");
    expect(model.launchValue).toBe("IMBUE_CLOUD");
  });

  it("reports whether a sign-in's account could keep the selected compute", () => {
    const model = new CreateFormModel();
    model.applyDefaults(buildDefaults());
    model.launchValue = `${CONNECTION_LAUNCH_PREFIX}aws_acct`;
    const signedIn = buildDefaults({
      account: {
        user_id: "user-new",
        email: "new@example.com",
        state: "SIGNED_IN",
        is_connection_owner_eligible: true,
      },
    });

    // The window moved to another account: the first one's connection is not offered under the new one.
    expect(model.adoptAccount(signedIn)).toBe(false);
    expect(model.accountId).toBe("user-new");
    expect(model.launchValue).toBe("IMBUE_CLOUD");

    // A this-device-only connection is offered under every account, so it survives the account change.
    model.launchValue = `${CONNECTION_LAUNCH_PREFIX}modal_acct`;
    expect(model.adoptAccount(signedIn)).toBe(true);
    expect(model.launchValue).toBe(`${CONNECTION_LAUNCH_PREFIX}modal_acct`);

    model.launchValue = "LIMA";
    expect(model.adoptAccount(signedIn)).toBe(true);
    expect(model.launchValue).toBe("LIMA");
  });

  it("offers the connections a sign-in's account owns", () => {
    const model = new CreateFormModel();
    model.applyDefaults(buildDefaults({ account: null, cloud_accounts: [] }));
    const signedIn = buildDefaults({
      account: {
        user_id: "user-new",
        email: "new@example.com",
        state: "SIGNED_IN",
        is_connection_owner_eligible: true,
      },
      cloud_accounts: [
        {
          name: "aws_synced",
          alias: "synced aws",
          backend: "aws",
          region: "us-west-2",
          owner_user_id: "user-new",
          is_region_pinned: true,
        },
      ],
    });

    model.adoptAccount(signedIn);

    expect(model.accountId).toBe("user-new");
    expect(
      model
        .launchOptions()
        .some(
          (option) => option.value === `${CONNECTION_LAUNCH_PREFIX}aws_synced`,
        ),
    ).toBe(true);
  });

  it("follows the window's account, including off it, when the defaults are re-read", () => {
    const model = new CreateFormModel();
    model.applyDefaults(buildDefaults());
    model.adoptAccount(
      buildDefaults({
        account: {
          user_id: "user-2",
          email: "bob@example.com",
          state: "SIGNED_IN",
          is_connection_owner_eligible: true,
        },
      }),
    );
    expect(model.accountId).toBe("user-2");
    expect(model.selectedAccountEmail()).toBe("bob@example.com");

    model.adoptAccount(buildDefaults({ account: null }));
    expect(model.accountId).toBe("");
    expect(model.selectedAccountEmail()).toBe("");
  });

  it("offers a just-added this-device-only connection under the selected account and selects it, leaving the account alone", () => {
    const model = new CreateFormModel();
    model.applyDefaults(buildDefaults());
    model.hostName = "my-machine";
    expect(model.accountId).toBe("user-1");

    model.adoptConnection({
      name: "gcp_new",
      alias: "new gcp",
      backend: "gcp",
      region: "us-central1-a",
      owner_user_id: "local",
      is_region_pinned: true,
    });

    expect(model.accountId).toBe("user-1");
    expect(model.launchValue).toBe(`${CONNECTION_LAUNCH_PREFIX}gcp_new`);
    expect(model.selectedPreset).toBeNull();
    expect(
      model
        .launchOptions()
        .find((option) => option.value === model.launchValue)?.label,
    ).toBe(`new gcp (GCP)${LOCAL_CONNECTION_SUFFIX}`);
    expect(model.hostName).toBe("my-machine");
  });

  it("never moves the account pick to a just-added connection's owner", () => {
    const model = new CreateFormModel();
    model.applyDefaults(buildDefaults({ account: null }));
    model.launchValue = "LIMA";

    model.adoptConnection({
      name: "aws_new",
      alias: "new aws",
      backend: "aws",
      region: "us-west-2",
      owner_user_id: "user-9",
      is_region_pinned: true,
    });

    // The connection is on offer once its owner is picked; until then the selection stands.
    expect(model.accountId).toBe("");
    expect(model.launchValue).toBe("LIMA");
    model.accountId = "user-9";
    expect(
      model.launchOptions().some((option) => option.value === `${CONNECTION_LAUNCH_PREFIX}aws_new`),
    ).toBe(true);
  });

  it("says whether the window's account is locked here", () => {
    const model = new CreateFormModel();
    model.applyDefaults(buildDefaults());
    expect(model.isSelectedAccountLocked()).toBe(false);
    model.adoptAccount(
      buildDefaults({
        account: {
          user_id: "user-2",
          email: "bob@example.com",
          state: "LOCKED",
          is_connection_owner_eligible: false,
        },
      }),
    );
    expect(model.isSelectedAccountLocked()).toBe(true);
    model.adoptAccount(buildDefaults({ account: null }));
    expect(model.isSelectedAccountLocked()).toBe(false);
  });

  it("resolves a connection selection into the backend mode plus the instance name", () => {
    const model = new CreateFormModel();
    model.applyDefaults(buildDefaults());
    model.launchValue = `${CONNECTION_LAUNCH_PREFIX}aws_acct`;
    expect(model.launchSelection()).toEqual({
      mode: "AWS",
      cloudAccount: "aws_acct",
    });
    // A pinned backend's connection has no region picker, a note instead.
    expect(model.regionOptions()).toEqual([]);
    expect(model.pinnedRegion()).toBe("us-west-2");
    // The machine-size options come from the backend.
    expect(model.instanceTypeOptions().map(([value]) => value)).toEqual([
      "t3.large",
      "t3.xlarge",
    ]);
    expect(model.selectedInstanceType()).toBe("t3.large");
  });

  it("offers the region picker for a connection whose backend places per create", () => {
    const model = new CreateFormModel();
    model.applyDefaults(buildDefaults());
    model.accountId = "";
    model.launchValue = `${CONNECTION_LAUNCH_PREFIX}modal_acct`;
    expect(model.launchSelection()).toEqual({
      mode: "MODAL",
      cloudAccount: "modal_acct",
    });
    expect(model.pinnedRegion()).toBe("");
    // Modal leads with its two placement choices and defaults to no constraint at all.
    expect(model.regionOptions()).toEqual(["any", "nearest", "us-east", "eu-west"]);
    expect(model.selectedRegion()).toBe("any");
    expect(model.submitBody().region).toBe("any");
    expect(model.regionOptions().map(regionChoiceLabel)).toEqual([
      "Any (cheapest)",
      "Nearest to me",
      "us-east",
      "eu-west",
    ]);
    model.setRegion("eu-west");
    expect(model.submitBody().region).toBe("eu-west");
  });

  it("offers the account's own connections, then this device's, after the device providers and Imbue Cloud", () => {
    const model = new CreateFormModel();
    model.applyDefaults(buildDefaults());
    expect(model.launchOptions().map((option) => option.value)).toEqual([
      "IMBUE_CLOUD",
      "LIMA",
      "DOCKER",
      "VULTR",
      `${CONNECTION_LAUNCH_PREFIX}aws_acct`,
      `${CONNECTION_LAUNCH_PREFIX}modal_acct`,
    ]);
    const labelOf = (value: string): string | undefined =>
      model.launchOptions().find((option) => option.value === value)?.label;
    expect(labelOf(`${CONNECTION_LAUNCH_PREFIX}aws_acct`)).toBe("team aws (AWS)");
    // A this-device-only connection under an account reads apart from the account's own.
    expect(labelOf(`${CONNECTION_LAUNCH_PREFIX}modal_acct`)).toBe(`my modal (Modal)${LOCAL_CONNECTION_SUFFIX}`);
    expect(labelOf("IMBUE_CLOUD")).toBe(launchModeLabel("IMBUE_CLOUD"));
    // No account: only this device's connections, unsuffixed, and Imbue Cloud unusable.
    model.accountId = "";
    const localOptions = model.launchOptions();
    expect(localOptions.map((option) => option.value)).toEqual([
      "IMBUE_CLOUD",
      "LIMA",
      "DOCKER",
      "VULTR",
      `${CONNECTION_LAUNCH_PREFIX}modal_acct`,
    ]);
    expect(localOptions[0].isDisabled).toBe(true);
    expect(localOptions[4].label).toBe("my modal (Modal)");
  });

  it("drops a selected account-owned connection when its account is no longer picked, and keeps a this-device-only one", () => {
    const model = new CreateFormModel();
    model.applyDefaults(buildDefaults());
    model.launchValue = `${CONNECTION_LAUNCH_PREFIX}aws_acct`;
    model.accountId = "";
    model.syncLaunchValueToSelectedAccount();
    expect(model.launchValue).toBe("LIMA");
    // A this-device-only connection is offered under every account, so picking one keeps it.
    model.accountId = "user-1";
    model.launchValue = `${CONNECTION_LAUNCH_PREFIX}modal_acct`;
    model.syncLaunchValueToSelectedAccount();
    expect(model.launchValue).toBe(`${CONNECTION_LAUNCH_PREFIX}modal_acct`);
    // A selection the new owner still holds is kept.
    model.launchValue = `${CONNECTION_LAUNCH_PREFIX}aws_acct`;
    model.syncLaunchValueToSelectedAccount();
    expect(model.launchValue).toBe(`${CONNECTION_LAUNCH_PREFIX}aws_acct`);
  });

  it("clears the preset card when the account change moves the compute selection", () => {
    const model = new CreateFormModel();
    model.applyDefaults(buildDefaults());
    model.applyPreset("remote");
    expect(model.launchValue).toBe("IMBUE_CLOUD");
    // A sync that keeps the selection keeps the card.
    model.syncLaunchValueToSelectedAccount();
    expect(model.selectedPreset).toBe("remote");
    // "No account" cannot run Imbue Cloud: the compute falls back and the card no longer describes it.
    model.accountId = "";
    model.syncLaunchValueToSelectedAccount();
    expect(model.launchValue).toBe("LIMA");
    expect(model.selectedPreset).toBeNull();
  });

  it("falls back to the machine's own local mode when no account is selected", () => {
    const model = new CreateFormModel();
    model.applyDefaults(buildDefaults(LINUX_WITH_DOCKER));
    model.launchValue = `${CONNECTION_LAUNCH_PREFIX}aws_acct`;
    model.accountId = "";
    model.syncLaunchValueToSelectedAccount();
    expect(model.launchValue).toBe("DOCKER");
    model.launchValue = "IMBUE_CLOUD";
    model.syncLaunchValueToSelectedAccount();
    expect(model.launchValue).toBe("DOCKER");
  });

  it("keeps an explicit region pick per provider but resets across providers", () => {
    const model = new CreateFormModel();
    model.applyDefaults(buildDefaults());
    model.launchValue = "IMBUE_CLOUD";
    expect(model.selectedRegion()).toBe("us-west");
    model.setRegion("eu-central");
    expect(model.selectedRegion()).toBe("eu-central");
    model.launchValue = "VULTR";
    expect(model.selectedRegion()).toBe("ewr");
    model.launchValue = "IMBUE_CLOUD";
    expect(model.selectedRegion()).toBe("eu-central");
  });

  it("blocks submit on a stale-free taken verdict only for the exact name and scope", () => {
    const model = new CreateFormModel();
    model.applyDefaults(buildDefaults());
    model.hostName = "taken-name";
    const key = model.hostNameAvailabilityKey();
    model.applyAvailabilityVerdict(key, false);
    expect(model.validateHostNameFormatForSubmit()).toBe(false);
    // Editing the name makes the verdict stale: submit falls through to the
    // server's own conflict check.
    model.hostName = "taken-name-2";
    expect(model.validateHostNameFormatForSubmit()).toBe(true);
  });

  it("builds the submit body from the advanced selects and omits the runtime off docker", () => {
    const model = new CreateFormModel();
    model.applyDefaults(buildDefaults());
    model.gitUrl = " https://example.com/repo.git ";
    model.launchValue = "IMBUE_CLOUD";
    const body = model.submitBody();
    expect(body.git_url).toBe("https://example.com/repo.git");
    expect(body.launch_mode).toBe("IMBUE_CLOUD");
    expect(body.region).toBe("us-west");
    expect(body.runtime).toBeUndefined();
    model.launchValue = "DOCKER";
    expect(model.submitBody().runtime).toBe("RUNSC");
  });

  it("says whether the doorway is switched on, for a compute mode the env offers it for", () => {
    const model = new CreateFormModel();
    model.applyDefaults({ ...buildDefaults(), doorway_launch_modes: ["IMBUE_CLOUD", "VULTR"] });
    model.launchValue = "IMBUE_CLOUD";
    expect(model.isDoorwayOffered()).toBe(true);
    // Off is said too: a create that leaves it out follows the env's default.
    expect(model.submitBody().use_doorway).toBe(false);

    model.useDoorway = true;
    expect(model.submitBody().use_doorway).toBe(true);

    // The switch is left on, and a mode with no machine of its own does not send it.
    model.launchValue = "DOCKER";
    expect(model.isDoorwayOffered()).toBe(false);
    expect(model.submitBody().use_doorway).toBeUndefined();
  });

  it("starts the doorway's switch where the env's default is", () => {
    const model = new CreateFormModel();
    model.applyDefaults({
      ...buildDefaults(),
      doorway_launch_modes: ["IMBUE_CLOUD"],
      is_doorway_on_by_default: true,
    });
    model.launchValue = "IMBUE_CLOUD";
    expect(model.useDoorway).toBe(true);
    expect(model.submitBody().use_doorway).toBe(true);

    model.useDoorway = false;
    expect(model.submitBody().use_doorway).toBe(false);
  });

  it("offers the doorway for no compute mode where the env names none", () => {
    const model = new CreateFormModel();
    model.applyDefaults(buildDefaults());
    model.launchValue = "IMBUE_CLOUD";
    model.useDoorway = true;

    expect(model.isDoorwayOffered()).toBe(false);
    expect(model.submitBody().use_doorway).toBeUndefined();
  });

  it("turns sharing and Imbue backups on by default under an account, and off without one", () => {
    const model = new CreateFormModel();
    model.applyDefaults(buildDefaults());
    expect(model.submitBody().enable_web_access).toBe(true);
    expect(model.backupProvider).toBe("IMBUE_CLOUD");

    // No account: the server refuses both, so the form drops them.
    model.accountId = "";
    model.syncLaunchValueToSelectedAccount();
    expect(model.submitBody().enable_web_access).toBe(false);
    expect(model.backupProvider).toBe("CONFIGURE_LATER");

    // Back under an account: both come back on.
    model.accountId = "user-1";
    model.syncLaunchValueToSelectedAccount();
    expect(model.enableWebAccess).toBe(true);
    expect(model.backupProvider).toBe("IMBUE_CLOUD");

    // A fresh form with no account at all starts with both off.
    const alone = new CreateFormModel();
    alone.applyDefaults(buildDefaults({ account: null }));
    expect(alone.submitBody().enable_web_access).toBe(false);
    expect(alone.backupProvider).toBe("CONFIGURE_LATER");
  });

  it("keeps a sharing switch or backup provider the user set by hand across account changes", () => {
    const model = new CreateFormModel();
    model.applyDefaults(buildDefaults());
    model.setWebAccess(false);
    model.setBackupProvider("API_KEY");

    model.accountId = "";
    model.syncLaunchValueToSelectedAccount();
    expect(model.enableWebAccess).toBe(false);
    expect(model.backupProvider).toBe("API_KEY");

    model.accountId = "user-1";
    model.syncLaunchValueToSelectedAccount();
    expect(model.enableWebAccess).toBe(false);
    expect(model.backupProvider).toBe("API_KEY");

    // A preset no longer forces the backup provider either way.
    model.applyPreset("local");
    expect(model.backupProvider).toBe("API_KEY");
  });

  it("seeds the repository and branch from the server defaults", () => {
    const model = new CreateFormModel();
    model.applyDefaults(buildDefaults());
    expect(model.gitUrl).toBe(
      "https://github.com/imbue-ai/default-workspace-template.git",
    );
    expect(model.branch).toBe("minds-v9.9.9");
  });

  it("keeps a deep-linked repository and its blank latest-version branch over the defaults", () => {
    const model = new CreateFormModel();
    model.gitUrl = "https://example.com/template.git";
    model.applyDefaults(buildDefaults());
    expect(model.gitUrl).toBe("https://example.com/template.git");
    // Blank means "the repo's latest version" for an explicit repository, so
    // the default branch must not be paired with it.
    expect(model.branch).toBe("");
  });

  it("seeds the restic env with the default so the textarea and submit agree", () => {
    const model = new CreateFormModel();
    model.applyDefaults(buildDefaults());
    // The textarea renders model state verbatim, so what the user sees on an
    // untouched form is exactly what an API_KEY submit sends.
    expect(model.backupApiKeyEnv).toBe(DEFAULT_RESTIC_ENV);
    model.backupProvider = "API_KEY";
    expect(model.submitBody().backup_api_key_env).toBe(DEFAULT_RESTIC_ENV);
  });

  it("keeps a retry prefill's saved restic env instead of the seeded default", () => {
    const model = new CreateFormModel();
    const prefill = retryPrefill({ backup_provider: "API_KEY", backup_api_key_env: "RESTIC_REPOSITORY=s3:saved" });
    model.applyDefaults(buildDefaults({ prefill }));
    expect(model.backupApiKeyEnv).toBe("RESTIC_REPOSITORY=s3:saved");
  });

  it("applies a retry prefill including the connection selection and one-shot machine size", () => {
    const model = new CreateFormModel();
    model.applyDefaults(
      buildDefaults({
        prefill: retryPrefill({
          launch_mode: "AWS",
          region: "us-east-1",
          cloud_account: "aws_acct",
          instance_type: "t3.xlarge",
        }),
      }),
    );
    expect(model.launchValue).toBe(`${CONNECTION_LAUNCH_PREFIX}aws_acct`);
    expect(model.isAdvancedOpen).toBe(true);
    expect(model.selectedInstanceType()).toBe("t3.xlarge");
    expect(model.submitBody().cloud_account).toBe("aws_acct");
  });

  it("keeps a retry prefill's backup provider under an account instead of the account's Imbue backups default", () => {
    const model = new CreateFormModel();
    model.applyDefaults(
      buildDefaults({
        prefill: {
          git_url: "https://example.com/repo.git",
          branch: "main",
          host_name: "old-name",
          launch_mode: "LIMA",
          docker_runtime: "RUNC",
          backup_provider: "API_KEY",
          backup_api_key_env: "RESTIC_REPOSITORY=s3:saved",
          region: "",
          cloud_account: "",
          instance_type: "",
          cpu_count: null,
          memory_gb: null,
          disk_gb: null,
          color: "#123456",
          unavailable_reason: "",
        },
      }),
    );
    expect(model.accountId).toBe("user-1");
    expect(model.backupProvider).toBe("API_KEY");
    expect(model.submitBody().backup_provider).toBe("API_KEY");

    // The attempt's choice holds across account changes, like one the user made by hand.
    model.accountId = "";
    model.syncLaunchValueToSelectedAccount();
    model.accountId = "user-1";
    model.syncLaunchValueToSelectedAccount();
    expect(model.backupProvider).toBe("API_KEY");
  });

  it("carries the app a retried attempt was created with into the retry's create request", () => {
    const model = new CreateFormModel();
    model.applyDefaults(
      buildDefaults({
        prefill: retryPrefill({
          app_git_url: "https://github.com/example/todo-app-77302",
          app_branch: "v1.4.0",
        }),
      }),
    );

    const body = model.submitBody();

    expect(body.git_url).toBe("https://github.com/acme/widgets.git");
    expect(body.app_git_url).toBe("https://github.com/example/todo-app-77302");
    expect(body.app_branch).toBe("v1.4.0");
  });

  it("sends no app fields for a create without an app, as before apps existed", () => {
    const model = new CreateFormModel();
    model.applyDefaults(buildDefaults({ prefill: retryPrefill() }));

    const body = model.submitBody();

    expect(body).not.toHaveProperty("app_git_url");
    expect(body).not.toHaveProperty("app_branch");
  });

  it("sends an app with no version when its link named none", () => {
    const model = new CreateFormModel();
    model.applyDefaults(buildDefaults());
    model.appGitUrl = " https://github.com/example/todo-app-77302 ";

    const body = model.submitBody();

    expect(body.app_git_url).toBe("https://github.com/example/todo-app-77302");
    expect(body).not.toHaveProperty("app_branch");
  });

  it("keeps a retry prefill's this-device-only connection under the window's account", () => {
    const model = new CreateFormModel();
    model.applyDefaults(
      buildDefaults({
        prefill: {
          git_url: "https://example.com/repo.git",
          branch: "main",
          host_name: "old-name",
          launch_mode: "MODAL",
          docker_runtime: "RUNC",
          backup_provider: "API_KEY",
          backup_api_key_env: "",
          // modal_acct is the local profile's connection, offered under every account.
          region: "",
          cloud_account: "modal_acct",
          instance_type: "",
          cpu_count: null,
          memory_gb: null,
          disk_gb: null,
          color: "#123456",
          unavailable_reason: "",
        },
      }),
    );
    expect(model.accountId).toBe("user-1");
    expect(model.launchValue).toBe(`${CONNECTION_LAUNCH_PREFIX}modal_acct`);
    expect(model.submitBody().cloud_account).toBe("modal_acct");
  });

  it("applies none of a retry prefill whose connection is gone, and exposes the reason instead", () => {
    const model = new CreateFormModel();
    const reason = "The connection this attempt used was removed, so it can't be retried.";
    model.applyDefaults(
      buildDefaults({
        prefill: {
          git_url: "https://example.com/repo.git",
          branch: "main",
          host_name: "old-name",
          launch_mode: "GCP",
          docker_runtime: "RUNC",
          backup_provider: "API_KEY",
          backup_api_key_env: "RESTIC_REPOSITORY=s3:saved",
          region: "us-central1-a",
          cloud_account: "gcp_gone",
          instance_type: "e2-standard-4",
          cpu_count: null,
          memory_gb: null,
          disk_gb: null,
          color: "#123456",
          unavailable_reason: reason,
        },
      }),
    );
    expect(model.retryUnavailableReason).toBe(reason);
    // The form reads as a fresh one: the shipped defaults, the opening preset, nothing of the attempt.
    expect(model.hostName).toBe("");
    expect(model.gitUrl).toBe("https://github.com/imbue-ai/default-workspace-template.git");
    expect(model.branch).toBe("minds-v9.9.9");
    expect(model.color).toBe("#0b292b");
    expect(model.launchValue).toBe("IMBUE_CLOUD");
    expect(model.backupProvider).toBe("IMBUE_CLOUD");
    expect(model.backupApiKeyEnv).toBe(DEFAULT_RESTIC_ENV);
    expect(model.selectedPreset).toBe("remote");
    expect(model.isAdvancedOpen).toBe(false);
    expect(model.submitBody().cloud_account).toBe("");

    // A usable prefill clears the reason again.
    model.applyDefaults(buildDefaults());
    expect(model.retryUnavailableReason).toBe("");
  });

  it("falls back from a retry prefill's account-owned connection when the window is another account's", () => {
    const model = new CreateFormModel();
    model.applyDefaults(
      buildDefaults({
        account: {
          user_id: "user-2",
          email: "bob@example.com",
          state: "SIGNED_IN",
          is_connection_owner_eligible: true,
        },
        prefill: {
          git_url: "https://example.com/repo.git",
          branch: "main",
          host_name: "old-name",
          launch_mode: "AWS",
          docker_runtime: "RUNC",
          backup_provider: "API_KEY",
          backup_api_key_env: "",
          // The attempt's account signed out; the window is another account's, and aws_acct is user-1's.
          region: "",
          cloud_account: "aws_acct",
          instance_type: "",
          cpu_count: null,
          memory_gb: null,
          disk_gb: null,
          color: "#123456",
          unavailable_reason: "",
        },
      }),
    );
    expect(model.accountId).toBe("user-2");
    expect(model.launchValue).toBe("IMBUE_CLOUD");
    expect(model.submitBody().cloud_account).toBe("");
  });

  it("falls back from a retry prefill's connection-only mode whose connection is gone", () => {
    const model = new CreateFormModel();
    model.applyDefaults(
      buildDefaults({
        prefill: {
          git_url: "https://example.com/repo.git",
          branch: "main",
          host_name: "old-name",
          launch_mode: "MODAL",
          docker_runtime: "RUNC",
          backup_provider: "API_KEY",
          backup_api_key_env: "",
          region: "",
          // The backend blanks a connection that no longer exists, keeping the mode.
          cloud_account: "",
          instance_type: "",
          cpu_count: null,
          memory_gb: null,
          disk_gb: null,
          color: "#123456",
          unavailable_reason: "",
        },
      }),
    );
    expect(model.launchValue).toBe("IMBUE_CLOUD");
    expect(
      model
        .launchOptions()
        .some((option) => option.value === model.launchValue),
    ).toBe(true);
  });
});

describe("CreateFormModel machine size", () => {
  it("offers the numeric size fields only for the modes sized by numbers, pre-filled with their defaults", () => {
    const model = new CreateFormModel();
    model.applyDefaults(buildDefaults());
    model.launchValue = "IMBUE_CLOUD";
    expect(model.machineSizeDraft()).toBeNull();
    expect(model.submitBody().cpu_count).toBeUndefined();
    model.launchValue = "DOCKER";
    expect(model.machineSizeDraft()).toEqual({ cpu_count: "4", memory_gb: "8", disk_gb: "" });
    model.launchValue = "LIMA";
    expect(model.machineSizeDraft()).toEqual({ cpu_count: "2", memory_gb: "4", disk_gb: "100" });
  });

  it("offers a cloud mode its disk alone, and submits only that", () => {
    const model = new CreateFormModel();
    model.applyDefaults(buildDefaults());
    model.launchValue = "CONNECTION:aws_acct";
    expect(model.machineSizeDraft()).toEqual({ cpu_count: "", memory_gb: "", disk_gb: "50" });
    model.setMachineSizeField("disk_gb", "120");
    const body = model.submitBody();
    expect(body.cpu_count).toBeUndefined();
    expect(body.memory_gb).toBeUndefined();
    expect(body.disk_gb).toBe(120);
  });

  it("sends the typed size as whole numbers, keeping a pick per mode", () => {
    const model = new CreateFormModel();
    model.applyDefaults(buildDefaults());
    model.launchValue = "DOCKER";
    model.setMachineSizeField("memory_gb", "16");
    let body = model.submitBody();
    expect(body.cpu_count).toBe(4);
    expect(body.memory_gb).toBe(16);
    expect(body.disk_gb).toBeUndefined();
    // Lima starts from its own defaults; the docker edit is remembered on return.
    model.launchValue = "LIMA";
    body = model.submitBody();
    expect(body.cpu_count).toBe(2);
    expect(body.memory_gb).toBe(4);
    expect(body.disk_gb).toBe(100);
    model.launchValue = "DOCKER";
    expect(model.submitBody().memory_gb).toBe(16);
  });

  it("refuses a size that is not a whole number of at least 1", () => {
    const model = new CreateFormModel();
    model.applyDefaults(buildDefaults());
    model.launchValue = "DOCKER";
    expect(model.invalidMachineSizeDimensions()).toEqual([]);
    model.setMachineSizeField("cpu_count", "0");
    model.setMachineSizeField("memory_gb", "1.5");
    expect(model.invalidMachineSizeDimensions()).toEqual(["cpu_count", "memory_gb"]);
    model.setMachineSizeField("cpu_count", " 2 ");
    model.setMachineSizeField("memory_gb", "");
    expect(model.invalidMachineSizeDimensions()).toEqual(["memory_gb"]);
  });

  it("restores a retry prefill's size for the mode it was chosen for", () => {
    const model = new CreateFormModel();
    model.applyDefaults(
      buildDefaults({
        prefill: retryPrefill({ launch_mode: "LIMA", cpu_count: 6, memory_gb: 12, disk_gb: 250 }),
      }),
    );
    expect(model.launchValue).toBe("LIMA");
    expect(model.machineSizeDraft()).toEqual({ cpu_count: "6", memory_gb: "12", disk_gb: "250" });
    const body = model.submitBody();
    expect([body.cpu_count, body.memory_gb, body.disk_gb]).toEqual([6, 12, 250]);
  });

  it("drops a retry prefill's size once its mode fell back, so another mode starts from its own defaults", () => {
    const model = new CreateFormModel();
    model.applyDefaults(
      buildDefaults({
        prefill: {
          git_url: "https://example.com/repo.git",
          branch: "",
          host_name: "",
          launch_mode: "MODAL",
          docker_runtime: "RUNC",
          backup_provider: "CONFIGURE_LATER",
          backup_api_key_env: "",
          region: "",
          // The attempt's connection no longer exists, so the mode falls back to Imbue Cloud.
          cloud_account: "",
          instance_type: "",
          cpu_count: 8,
          memory_gb: 32,
          disk_gb: null,
          color: "#123456",
          unavailable_reason: "",
        },
      }),
    );
    expect(model.launchValue).toBe("IMBUE_CLOUD");
    model.launchValue = "DOCKER";
    expect(model.machineSizeDraft()).toEqual({ cpu_count: "4", memory_gb: "8", disk_gb: "" });
  });
});

describe("normalizeCreateApiError", () => {
  it("normalizes the three error shapes into one", () => {
    expect(
      normalizeCreateApiError({ error: "bad url", field: "git_url" }),
    ).toEqual({
      message: "bad url",
      field: "git_url",
      redirectUrl: "",
    });
    expect(
      normalizeCreateApiError({
        error: "no account",
        redirect_url: "/auth/signup",
      }).redirectUrl,
    ).toBe("/auth/signup");
    expect(normalizeCreateApiError(null).message).toBe(
      "Could not create the workspace.",
    );
  });

  it("names the caller's operation when the body carries no message", () => {
    expect(
      normalizeCreateApiError({}, "Could not set up the connection.").message,
    ).toBe("Could not set up the connection.");
    expect(
      normalizeCreateApiError(
        { error: "bad key" },
        "Could not set up the connection.",
      ).message,
    ).toBe("bad key");
  });
});

describe("CreateFormModel.isOwnStorageHeldForMasterPassword", () => {
  function formUnder(isMasterPasswordSet: boolean): CreateFormModel {
    const defaults = buildDefaults();
    const model = new CreateFormModel();
    model.applyDefaults({
      ...defaults,
      account: { ...defaults.account!, is_master_password_set: isMasterPasswordSet },
    });
    return model;
  }

  it("holds storage of the user's own back from a create on Imbue Cloud under an account with no master password", () => {
    const model = formUnder(false);
    model.applyPreset("remote");

    expect(model.launchSelection().mode).toBe("IMBUE_CLOUD");
    expect(model.isOwnStorageHeldForMasterPassword()).toBe(true);
  });

  it("holds it back from no create off Imbue Cloud, and from none under an account with a master password", () => {
    const local = formUnder(false);
    local.applyPreset("local");
    expect(local.isOwnStorageHeldForMasterPassword()).toBe(false);

    const protectedAccount = formUnder(true);
    protectedAccount.applyPreset("remote");
    expect(protectedAccount.isOwnStorageHeldForMasterPassword()).toBe(false);
  });
});

describe("CreateFormModel.isMasterPasswordQuestionRaised", () => {
  /** The form under an account as the backend describes its master password, on this computer with backups. */
  function localFormUnder(isMasterPasswordSet: boolean, isDeclined: boolean): CreateFormModel {
    const defaults = buildDefaults();
    const model = new CreateFormModel();
    model.applyDefaults({
      ...defaults,
      account: {
        ...defaults.account!,
        is_master_password_set: isMasterPasswordSet,
        is_master_password_declined_for_local_backups: isDeclined,
      },
    });
    model.applyPreset("local");
    return model;
  }

  it("is raised by a create off Imbue Cloud, with backups, under an account with no master password that was not asked", () => {
    const model = localFormUnder(false, false);
    expect(model.backupProvider).toBe("IMBUE_CLOUD");
    expect(model.isMasterPasswordQuestionRaised()).toBe(true);

    for (const launchValue of ["DOCKER", "LIMA", "VULTR", `${CONNECTION_LAUNCH_PREFIX}aws_acct`]) {
      model.launchValue = launchValue;
      expect(model.isMasterPasswordQuestionRaised(), launchValue).toBe(true);
    }
    model.setBackupProvider("API_KEY");
    expect(model.isMasterPasswordQuestionRaised()).toBe(true);
  });

  it("is not raised on Imbue Cloud, with backups off, with a master password, after Not now, or under no account", () => {
    const onCloud = localFormUnder(false, false);
    onCloud.applyPreset("remote");
    expect(onCloud.isMasterPasswordQuestionRaised()).toBe(false);

    const withoutBackups = localFormUnder(false, false);
    withoutBackups.setBackupProvider("CONFIGURE_LATER");
    expect(withoutBackups.isMasterPasswordQuestionRaised()).toBe(false);

    expect(localFormUnder(true, false).isMasterPasswordQuestionRaised()).toBe(false);
    expect(localFormUnder(false, true).isMasterPasswordQuestionRaised()).toBe(false);

    const onTheDevice = new CreateFormModel();
    onTheDevice.applyDefaults(buildDefaults({ account: null }));
    onTheDevice.applyPreset("local");
    onTheDevice.setBackupProvider("API_KEY");
    expect(onTheDevice.isMasterPasswordQuestionRaised()).toBe(false);
  });

  it("is not raised on a platform that says nothing of the account's master password", () => {
    const model = new CreateFormModel();
    model.applyDefaults(buildDefaults());
    model.applyPreset("local");

    expect(model.isMasterPasswordQuestionRaised()).toBe(false);
  });

  it("stops being raised once the account answered either way, and is raised again when the backend says it has not", () => {
    const afterSet = localFormUnder(false, false);
    afterSet.noteMasterPasswordAnswer("SET");
    expect(afterSet.isMasterPasswordQuestionRaised()).toBe(false);
    expect(afterSet.selectedAccount()?.is_master_password_set).toBe(true);

    const afterNotNow = localFormUnder(false, false);
    afterNotNow.noteMasterPasswordAnswer("DECLINED");
    expect(afterNotNow.isMasterPasswordQuestionRaised()).toBe(false);
    expect(afterNotNow.selectedAccount()?.is_master_password_set).toBe(false);

    afterNotNow.noteMasterPasswordUnanswered();
    expect(afterNotNow.isMasterPasswordQuestionRaised()).toBe(true);
  });
});

describe("isMasterPasswordRequiredRefusal", () => {
  it("is the create front door's 409 that carries the code, and no other refusal", () => {
    expect(
      isMasterPasswordRequiredRefusal({ status: 409, data: { error: "x", code: "master_password_required" } }),
    ).toBe(true);
    expect(isMasterPasswordRequiredRefusal({ status: 409, data: { error: "That name is taken.", field: "host_name" } })).toBe(
      false,
    );
    expect(isMasterPasswordRequiredRefusal({ status: 400, data: { code: "master_password_required" } })).toBe(false);
  });
});

describe("CreateFormModel.isSlowStartCompute", () => {
  it("is false only for Imbue Cloud: every other compute boots a machine from scratch", () => {
    const model = new CreateFormModel();
    model.applyDefaults(buildDefaults());
    expect(model.launchValue).toBe("IMBUE_CLOUD");
    expect(model.isSlowStartCompute()).toBe(false);

    for (const launchValue of ["DOCKER", "LIMA", "VULTR", `${CONNECTION_LAUNCH_PREFIX}aws_acct`]) {
      model.launchValue = launchValue;
      expect(model.isSlowStartCompute(), launchValue).toBe(true);
    }
  });
});
