// Creating a workspace on the web, over a fake connector: the claim that
// carries the workspace's record and its initial data, the wait for the
// workspace, a page that is loaded again, and a create that fails before and
// after its claim.

import { describe, expect, it } from "vitest";
import type { CreateEnd } from "../../lifecycle/creation";
import { operationEnd } from "../../lifecycle/operation";
import { TextResponseBody } from "../../result";
import type { ClientResult } from "../../result";
import {
  decryptRecordSecrets,
  withoutSealedFor,
} from "../account/recordSecrets";
import {
  CLAIMED_ANSWER_KEY_LINE,
  connectorKeyCheckOf,
  OWNER_EMAIL,
  OWNER_USER_ID,
  SHELL_LABEL,
  storedBundleOf,
  until,
  WORKSPACE_DOMAIN,
} from "../fakeConnector.testing";
import {
  keypairFromSeed,
  opensshPublicKeyLine,
  parseOpensshEd25519PrivateKeyPem,
} from "../account/sshKey";
import { generateWorkspaceSshKey, READY_LIMIT_MS } from "./context";
import { claimFailureOf, claimTimezoneOf } from "./creation";
import {
  after,
  begun,
  DATA_KEY,
  memoryTabStorage,
  never,
  PRIVATE_KEY_PEM,
  PUBLIC_KEY_LINE,
  refusalOf,
  stepsOf,
  uncheckedSealingKey,
  World,
} from "./fakes.testing";
import type { Tab } from "./fakes.testing";
import type { Machine } from "../../connector/machines";

const REQUEST = {
  host_name: "My Garden",
  region: "US-WEST-OR",
  color: "#3c3d06",
  launch_mode: "IMBUE_CLOUD",
  backup_provider: "IMBUE_CLOUD",
  account_id: OWNER_USER_ID,
};

/** The connector's own 503 for a claim that found no machine in the region asked for. */
const NO_MACHINE_IN_REGION_DETAIL =
  "No machines are available for this workspace in the requested region right now. " +
  "Try another region, or contact us at support@imbue.com.";

function failureOf(result: ClientResult<CreateEnd>) {
  if (!result.ok || result.body.outcome !== "failed")
    throw new Error(`expected a create that failed: ${JSON.stringify(result)}`);
  return result.body.failure;
}

function redirectOf(result: ClientResult<CreateEnd>): string {
  if (!result.ok || result.body.outcome !== "done")
    throw new Error(`expected a finished create: ${JSON.stringify(result)}`);
  return result.body.redirectUrl;
}

/** Start a create in `tab`, and let it run until it `hasGotTo` where the
 * test wants it; until it has ended when the test names nowhere. */
async function startCreate(tab: Tab, hasGotTo?: () => boolean) {
  const operation = begun(await tab.lifecycle.creation.create(REQUEST));
  let hasEnded = false;
  void operation.result.then(() => {
    hasEnded = true;
  });
  await until(hasGotTo ?? (() => hasEnded));
  return operation;
}

/** Where a create stands once it has asked the workspace who the browser is. */
function askedTheWorkspace(tab: Tab): () => boolean {
  return () => tab.reach.asked.length > 0;
}

/** The id of the one workspace the connector has made a machine for. */
function onlyWorkspaceId(world: World): string {
  expect(world.connector.machines).toHaveLength(1);
  return world.connector.machines[0].agent_id;
}

/** The claims the connector received, oldest first. */
function claimsOf(world: World) {
  return world.connector.sent.filter(
    (request) => request.path === "/hosts/claim",
  );
}

/** The account's machines as the connector lists them. */
function listedMachines(world: World): Machine[] {
  return world.connector.machines as unknown as Machine[];
}

/** The requests that write a record. A create on the web sends one: the key
 * its machine's answers are signed with, which the claim answers. */
function recordWritesOf(world: World): string[] {
  return world.connector
    .lines()
    .filter((line) => line.startsWith("PUT /sync/records"));
}

describe("a create on the web", () => {
  it("says how far along it reads as each step begins, since nothing measures it", async () => {
    const world = new World();
    const tab = world.openTab();
    const operation = begun(await tab.lifecycle.creation.create(REQUEST));
    const readings: [string, number | null][] = [];
    operation.subscribe((progress) =>
      readings.push([
        progress.step,
        progress.weighted?.progress.percent ?? null,
      ]),
    );

    await operationEnd(operation);

    expect(readings.map(([step]) => step)).toEqual([
      "initializing",
      "creating-workspace",
      "waiting-for-ready",
      "done",
    ]);
    const [checking, claiming, waiting, done] = readings.map(
      ([, percent]) => percent ?? Number.NaN,
    );
    expect(checking).toBe(0);
    expect(claiming).toBeGreaterThan(checking);
    expect(waiting).toBeGreaterThan(claiming);
    expect(waiting).toBeLessThan(100);
    // The end is no step of the plan: the page fills the bar itself.
    expect(done).toBe(waiting);
  });

  it("claims a machine with the record's encrypted part and the initial data, waits for the workspace, and opens it", async () => {
    const world = new World();
    const tab = world.openTab();

    const started = await tab.lifecycle.creation.create(REQUEST);
    const operation = begun(started);
    const end = await operationEnd(operation);

    expect(started.status).toBe(202);
    expect(operation.id).toBe("create-1");
    const workspaceId = onlyWorkspaceId(world);
    expect(redirectOf(end)).toBe(`/goto/${workspaceId}/`);
    expect(stepsOf(operation)).toEqual([
      "initializing",
      "creating-workspace",
      "waiting-for-ready",
      "done",
    ]);

    const [claim] = claimsOf(world);
    expect(claim.body).toEqual({
      ssh_public_key: PUBLIC_KEY_LINE,
      host_name: "my-garden",
      display_name: "My Garden",
      region: "US-WEST-OR",
      channel: "beta",
      encrypted_secrets: expect.any(String) as unknown,
      sealing_key_check: connectorKeyCheckOf(DATA_KEY),
      color: "#3c3d06",
      initial_data: {
        timezone: "Europe/Berlin",
        update_settings: {
          is_auto_update_enabled: true,
          window_start_hour: 2,
          window_end_hour: 5,
        },
        backup_destination: "IMBUE_CLOUD",
      },
    });
    // The encrypted part is what SET_SSH_KEY leaves on a record that had
    // none. It names the account it is sealed for, and no workspace: the
    // claim is what answers the workspace's id.
    expect(
      await decryptRecordSecrets(
        DATA_KEY,
        claim.body?.["encrypted_secrets"] as string,
      ),
    ).toEqual({
      payload_format: 1,
      ssh_private_key: PRIVATE_KEY_PEM,
      sealed_for: {
        user_id: OWNER_USER_ID,
        workspace_id: null,
        provider_kind: "imbue_cloud",
      },
    });

    // The workspace is asked who the browser is, then how its initial data stands.
    expect(tab.reach.asked).toEqual([workspaceId]);
    expect(tab.statuses.asked).toEqual([workspaceId]);
    expect(tab.changes).toEqual([
      `claimed ${workspaceId}`,
      `created ${workspaceId}`,
    ]);
    // The claim told the page where the workspace is.
    expect(tab.reach.addresses.get(workspaceId)).toEqual({
      hostId: world.connector.machines[0].host_id,
      domain: WORKSPACE_DOMAIN,
      entryLabel: SHELL_LABEL,
    });
  });

  it("writes the record once, for the key the machine's answers are signed with: the connector wrote the rest with the claim", async () => {
    const world = new World();
    const tab = world.openTab();

    await operationEnd(await startCreate(tab));

    const workspaceId = onlyWorkspaceId(world);
    expect(recordWritesOf(world)).toEqual([
      `PUT /sync/records/by-workspace/${workspaceId}`,
    ]);
    const record = world.connector.records.get(workspaceId);
    expect(record).toMatchObject({
      display_name: "My Garden",
      color: "#3c3d06",
      device_label: "web",
      state: "active",
      revision: 2,
    });
    // The key the claim answered as the doorway's, which is not the host key
    // it answers of the machine, is kept beside the workspace's own, in the
    // part of the record the connector cannot read.
    expect(
      await decryptRecordSecrets(
        DATA_KEY,
        record?.["encrypted_secrets"] as string,
      ),
    ).toEqual({
      ssh_private_key: PRIVATE_KEY_PEM,
      doorway_answer_key: CLAIMED_ANSWER_KEY_LINE,
      payload_format: 1,
      // The write names the workspace the claim answered.
      sealed_for: {
        user_id: OWNER_USER_ID,
        workspace_id: workspaceId,
        provider_kind: "imbue_cloud",
      },
    });
  });

  it("finishes the create when the answer key could not be written", async () => {
    const refusing = new World();
    const refusingTab = refusing.openTab();
    refusing.connector.onClaim = () => {
      refusing.connector.answerNext(
        `PUT /sync/records/by-workspace/${onlyWorkspaceId(refusing)}`,
        500,
        { detail: "boom" },
      );
    };

    const refused = await operationEnd(await startCreate(refusingTab));

    expect(redirectOf(refused)).toBe(`/goto/${onlyWorkspaceId(refusing)}/`);
    // The write was tried and refused.
    expect(recordWritesOf(refusing)).toEqual([
      `PUT /sync/records/by-workspace/${onlyWorkspaceId(refusing)}`,
    ]);
    expect(
      withoutSealedFor(
        await decryptRecordSecrets(
          DATA_KEY,
          refusing.connector.records.get(onlyWorkspaceId(refusing))?.[
            "encrypted_secrets"
          ] as string,
        ),
      ),
    ).toEqual({ ssh_private_key: PRIVATE_KEY_PEM, payload_format: 1 });
  });

  it.each<{ name: string; answered: string | null | undefined }>([
    { name: "names none", answered: null },
    { name: "has no such field", answered: undefined },
    { name: "names an empty one", answered: " " },
  ])(
    "writes no answer key, and finishes the create, when the claim's answer $name, though it names the machine's host key",
    async ({ answered }) => {
      const world = new World();
      world.connector.doorwayAnswerKeyLine = answered;

      const end = await operationEnd(await startCreate(world.openTab()));

      expect(redirectOf(end)).toBe(`/goto/${onlyWorkspaceId(world)}/`);
      expect(recordWritesOf(world)).toEqual([]);
      expect(
        withoutSealedFor(
          await decryptRecordSecrets(
            DATA_KEY,
            world.connector.records.get(onlyWorkspaceId(world))?.[
              "encrypted_secrets"
            ] as string,
          ),
        ),
      ).toEqual({ ssh_private_key: PRIVATE_KEY_PEM, payload_format: 1 });
    },
  );

  it("carries an encrypted part that the account's data key opens to the private key of the public key it sent", async () => {
    const world = new World();
    const tab = world.openTab();
    tab.generateSshKey = generateWorkspaceSshKey;

    await operationEnd(await startCreate(tab));

    const [claim] = claimsOf(world);
    const secrets = await decryptRecordSecrets(
      DATA_KEY,
      claim.body?.["encrypted_secrets"] as string,
    );
    const keypair = await keypairFromSeed(
      parseOpensshEd25519PrivateKeyPem(secrets["ssh_private_key"] as string),
    );
    expect(opensshPublicKeyLine(keypair.publicKey, "minds-web")).toBe(
      claim.body?.["ssh_public_key"],
    );
  });

  it("is found again by the page that began it, under its own id and under its workspace's", async () => {
    const world = new World();
    const tab = world.openTab();
    tab.reach.fallback = "HANGS";

    const operation = await startCreate(tab, askedTheWorkspace(tab));

    expect(tab.lifecycle.creation.resume("create-1")).toBe(operation);
    expect(tab.lifecycle.creation.resume(onlyWorkspaceId(world))).toBe(
      operation,
    );
    expect(stepsOf(operation).at(-1)).toBe("waiting-for-ready");
  });

  it("is refused before anything is sent while the tab is locked", async () => {
    const world = new World();
    const tab = world.openTab();
    tab.isUnlocked = false;

    expect(
      refusalOf(await tab.lifecycle.creation.create(REQUEST)),
    ).toMatchObject({
      status: 409,
      body: { reason: "LOCKED" },
    });
    expect(world.connector.sent).toEqual([]);
  });

  it("claims nothing, and makes no key, when the key the tab holds is no longer the account's", async () => {
    const world = new World();
    const tab = world.openTab();
    let keyCount = 0;
    tab.generateSshKey = () => {
      keyCount += 1;
      return Promise.resolve({
        publicKeyLine: PUBLIC_KEY_LINE,
        privateKeyPem: PRIVATE_KEY_PEM,
      });
    };
    // The tab still holds a key, and the check of it against the account's
    // stored bundle finds it is not that bundle's.
    tab.sealingKey = () =>
      Promise.resolve({ ok: true, status: 200, body: null });

    const failure = failureOf(await operationEnd(await startCreate(tab)));

    expect(failure.error).toContain("Unlock the account");
    expect(failure.errorKind).toBe("");
    expect(keyCount).toBe(0);
    expect(claimsOf(world)).toEqual([]);
    expect(world.connector.machines).toEqual([]);
  });

  it("has the tab check its key at once when the connector refuses the claim for the key it names, and claims nothing", async () => {
    const world = new World();
    const tab = world.openTab();
    // A master password was set elsewhere between the tab's check and its
    // claim: the account's key is no longer the one the tab sealed under.
    world.connector.keyBundle = storedBundleOf(new Uint8Array(32).fill(7));

    const failure = failureOf(await operationEnd(await startCreate(tab)));

    expect(failure).toMatchObject({
      error:
        "The account's key changed while the workspace was being created, so no workspace was created. Try again.",
      errorKind: "",
    });
    expect(tab.keyCheckCount).toBe(1);
    expect(claimsOf(world)).toHaveLength(1);
    expect(world.connector.machines).toEqual([]);
    expect(world.connector.records.size).toBe(0);
  });

  it("claims no third time: a claim refused again for its key ends the create with nothing claimed", async () => {
    const world = new World();
    const tab = world.openTab();
    // The connector's secret was rotated under the open tab, and once more
    // before the claim sealed under the default key the tab read in its
    // place arrived.
    const keyReadAgain = new Uint8Array(32).fill(8);
    world.connector.defaultKey = new Uint8Array(32).fill(9);
    const keysInTurn = [DATA_KEY, keyReadAgain];
    tab.sealingKey = uncheckedSealingKey(
      () => keysInTurn.shift() ?? keyReadAgain,
      "DEFAULT",
    );

    const failure = failureOf(await operationEnd(await startCreate(tab)));

    expect(failure).toMatchObject({
      error:
        "The account's key changed while the workspace was being created, so no workspace was created. Try again.",
      errorKind: "",
    });
    expect(
      claimsOf(world).map((claim) => claim.body?.["sealing_key_check"]),
    ).toEqual([
      connectorKeyCheckOf(DATA_KEY),
      connectorKeyCheckOf(keyReadAgain),
    ]);
    expect(tab.keyCheckCount).toBe(2);
    expect(world.connector.machines).toEqual([]);
    expect(world.connector.records.size).toBe(0);
  });

  it("claims nothing when the tab's key could not be checked, and is tried again as a claim once it can", async () => {
    const world = new World();
    const tab = world.openTab();
    const checked = tab.sealingKey;
    tab.sealingKey = () =>
      Promise.resolve({
        ok: false,
        status: 0,
        body: null,
        answeredBy: "nobody",
      });

    const first = await startCreate(tab);

    expect(tab.lifecycle.creation.resume("create-1")).toBe(first);
    expect(failureOf(await operationEnd(first))).toMatchObject({
      error:
        "The account's key could not be checked, so no workspace was created.",
      errorKind: "",
    });
    expect(claimsOf(world)).toEqual([]);

    tab.sealingKey = checked;
    const again = tab.lifecycle.creation.resume("create-1", {
      isTryAgain: true,
    });
    expect(redirectOf(await operationEnd(again))).toBe(
      `/goto/${onlyWorkspaceId(world)}/`,
    );
  });

  it("gives a create with no name the first automatic name nothing has, reusing a gap", async () => {
    const world = new World();
    const tab = world.openTab();
    world.connector.addMachine("workspace-1");
    const renamed = world.connector.addMachine("unrelated");
    world.connector.writeRecord(renamed.agent_id, {
      display_name: "Workspace-3",
    });

    await operationEnd(
      begun(
        await tab.lifecycle.creation.create({ ...REQUEST, host_name: "  " }),
      ),
    );
    await operationEnd(
      begun(await tab.lifecycle.creation.create({ ...REQUEST, host_name: "" })),
    );

    expect(
      claimsOf(world).map((claim) => [
        claim.body?.["host_name"],
        claim.body?.["display_name"],
      ]),
    ).toEqual([
      ["workspace-2", "workspace-2"],
      ["workspace-4", "workspace-4"],
    ]);
  });

  it("asks for a machine in no region and no colour when the form named neither", async () => {
    const world = new World();
    const tab = world.openTab();

    await operationEnd(
      begun(await tab.lifecycle.creation.create({ host_name: "garden" })),
    );

    expect(claimsOf(world)[0].body).toMatchObject({
      region: null,
      color: null,
    });
  });

  it("leaves the update settings out of the claim when the account's settings cannot be read", async () => {
    const world = new World();
    const tab = world.openTab();
    world.isSettingsReadable = false;

    expect(redirectOf(await operationEnd(await startCreate(tab)))).toContain(
      "/goto/",
    );

    expect(claimsOf(world)[0].body?.["initial_data"]).toEqual({
      timezone: "Europe/Berlin",
      update_settings: null,
      backup_destination: "IMBUE_CLOUD",
    });
  });
});

describe("what a claim leaves out of the initial data", () => {
  it("is update settings whose window has no length, which the connector refuses a claim for", async () => {
    const world = new World();
    const tab = world.openTab();
    world.accountSettings = {
      ...world.accountSettings,
      update_window_start_hour: 4,
      update_window_end_hour: 4,
    };

    expect(redirectOf(await operationEnd(await startCreate(tab)))).toContain(
      "/goto/",
    );

    expect(claimsOf(world)[0].body?.["initial_data"]).toEqual({
      timezone: "Europe/Berlin",
      update_settings: null,
      backup_destination: "IMBUE_CLOUD",
    });
  });

  it("is a zone the browser cannot tell, or names none of", () => {
    expect(claimTimezoneOf("Etc/Unknown")).toBeNull();
    expect(claimTimezoneOf("")).toBeNull();
    expect(claimTimezoneOf("America/Los_Angeles")).toBe("America/Los_Angeles");
  });
});

describe("a new name", () => {
  it("is refused before a create when another workspace of the account has it, in any case of letters", async () => {
    const world = new World();
    const tab = world.openTab();
    const other = world.connector.addMachine("unrelated-host");
    world.connector.writeRecord(other.agent_id, { display_name: "my GARDEN" });

    const refusal = refusalOf(await tab.lifecycle.creation.create(REQUEST));

    expect(refusal).toMatchObject({
      status: 409,
      body: {
        field: "host_name",
        code: "NAME_TAKEN",
        error:
          "There's already a workspace called My Garden. Pick a different name.",
      },
    });
    expect(claimsOf(world)).toEqual([]);
  });

  it("is refused before a create when it has no letter or digit to make a host name of", async () => {
    const world = new World();
    const tab = world.openTab();

    const refusal = refusalOf(
      await tab.lifecycle.creation.create({ ...REQUEST, host_name: " !!! " }),
    );

    expect(refusal).toMatchObject({
      status: 400,
      body: {
        field: "host_name",
        error: "Workspace name must include at least one letter or number.",
      },
    });
    expect(claimsOf(world)).toEqual([]);
  });

  it("makes the host name its machine is claimed under, and stays the display name as typed", async () => {
    const world = new World();
    const tab = world.openTab();

    await operationEnd(
      begun(
        await tab.lifecycle.creation.create({
          ...REQUEST,
          host_name: `  ${"A".repeat(31)} Tail: 2026  `,
        }),
      ),
    );

    expect(
      claimsOf(world).map((claim) => [
        claim.body?.["host_name"],
        claim.body?.["display_name"],
      ]),
    ).toEqual([["a".repeat(31), `${"A".repeat(31)} Tail: 2026`]]);
  });

  it("is refused when one of the account's machines has the host name it makes", async () => {
    const world = new World();
    const tab = world.openTab();
    const other = world.connector.addMachine("My-Garden");
    world.connector.writeRecord(other.agent_id, { display_name: "Allotment" });

    expect(
      refusalOf(await tab.lifecycle.creation.create(REQUEST)),
    ).toMatchObject({ status: 409, body: { code: "NAME_TAKEN" } });
    expect(claimsOf(world)).toEqual([]);
  });

  it("is free when only a destroyed workspace had it", async () => {
    const world = new World();
    const tab = world.openTab();
    const gone = world.connector.addMachine("my-garden");
    world.connector.writeRecord(gone.agent_id, {
      display_name: "My Garden",
      state: "destroyed",
    });
    world.connector.machines.length = 0;

    expect((await tab.lifecycle.creation.create(REQUEST)).ok).toBe(true);
  });

  it("is refused while a create of this tab's is still asking for a machine under it", async () => {
    const world = new World();
    const tab = world.openTab();
    // The first create never gets as far as its claim, so no list of the
    // connector's names its machine.
    tab.generateSshKey = () => never();
    begun(await tab.lifecycle.creation.create(REQUEST));

    expect(
      refusalOf(await tab.lifecycle.creation.create(REQUEST)),
    ).toMatchObject({ status: 409, body: { code: "NAME_TAKEN" } });
    expect(claimsOf(world)).toEqual([]);
    expect(world.connector.machines).toEqual([]);
  });

  it("is not taken on trust when the account's workspaces cannot be read", async () => {
    const world = new World();
    const tab = world.openTab();
    world.connector.answerNext("GET /workspaces", 503, { detail: "down" });

    expect(
      refusalOf(await tab.lifecycle.creation.create(REQUEST)),
    ).toMatchObject({ status: 503 });
    expect(claimsOf(world)).toEqual([]);
  });
});

describe("the end of a create", () => {
  it.each([
    [
      "the workspace's own reason when it could not apply its initial data",
      {
        state: "FAILED",
        detail: "the backup part was refused",
        appliedAt: null,
      },
      "The new workspace could not apply the settings it was created with: the backup part was refused",
    ],
    [
      "that the workspace did not take its initial data when it found none",
      { state: "NONE", detail: "", appliedAt: null },
      "The new workspace did not take the settings it was created with.",
    ],
    [
      "the same for a status with no account of the initial data",
      null,
      "The new workspace did not take the settings it was created with.",
    ],
    [
      "the same for a state this build does not know",
      { state: "APPLYING_LATER", detail: "", appliedAt: null },
      "The new workspace did not take the settings it was created with.",
    ],
  ])("is a failure with %s", async (_what, initialData, sentence) => {
    const world = new World();
    const tab = world.openTab();
    world.connector.onClaim = () => {
      tab.statuses.initialData.set(onlyWorkspaceId(world), initialData);
    };

    const failure = failureOf(await operationEnd(await startCreate(tab)));

    expect(failure).toMatchObject({
      error: sentence,
      errorKind: "INITIAL_DATA_NOT_APPLIED",
    });
    // The workspace is one like any other, whose record holds its answer key.
    expect(world.connector.machines).toHaveLength(1);
    expect(recordWritesOf(world)).toHaveLength(1);
  });

  it("says to reload for a workspace that is too new for this build", async () => {
    const world = new World();
    const tab = world.openTab();
    world.connector.onClaim = () => {
      tab.statuses.initialData.set(onlyWorkspaceId(world), "TOO_NEW");
    };

    const failure = failureOf(await operationEnd(await startCreate(tab)));

    expect(failure.error).toContain("Reload this page");
    // The kind is what words it as a workspace that was made, with no
    // second try offered.
    expect(failure.errorKind).toBe("WORKSPACE_TOO_NEW");
  });

  it("gives the workspace three minutes to answer as its owner, then fails as one that has not answered", async () => {
    const world = new World();
    const tab = world.openTab();
    tab.reach.fallback = "NOT_ANSWERING";

    const operation = await startCreate(tab, askedTheWorkspace(tab));
    await world.clock.advance(READY_LIMIT_MS - 1);
    expect(stepsOf(operation).at(-1)).toBe("waiting-for-ready");
    const end = await after(world.clock, 1, operationEnd(operation));

    expect(failureOf(end)).toMatchObject({
      errorKind: "WORKSPACE_NOT_ANSWERING",
    });
    expect(tab.reach.asked.length).toBeGreaterThan(1);
  });

  it("gives a status that goes unanswered the same time, then fails the same way", async () => {
    const world = new World();
    const tab = world.openTab();
    world.connector.onClaim = () => {
      tab.statuses.initialData.set(onlyWorkspaceId(world), "UNREACHED");
    };

    const operation = await startCreate(
      tab,
      () => tab.statuses.asked.length > 0,
    );
    await world.clock.advance(READY_LIMIT_MS - 1);
    expect(stepsOf(operation).at(-1)).toBe("waiting-for-ready");
    const end = await after(world.clock, 1, operationEnd(operation));

    expect(failureOf(end)).toMatchObject({
      errorKind: "WORKSPACE_NOT_ANSWERING",
    });
    expect(tab.statuses.asked.length).toBeGreaterThan(1);
  });

  it("waits for the workspace again when a create that it did not answer is tried again", async () => {
    const world = new World();
    const tab = world.openTab();
    tab.reach.fallback = "NOT_ANSWERING";
    const first = await startCreate(tab, askedTheWorkspace(tab));
    failureOf(
      await after(world.clock, READY_LIMIT_MS + 10_000, operationEnd(first)),
    );
    // The page that began the create was handed its end.
    expect(tab.lifecycle.creation.resume("create-1")).toBe(first);

    tab.reach.fallback = null;
    const again = tab.lifecycle.creation.resume("create-1", {
      isTryAgain: true,
    });

    expect(again).not.toBe(first);
    expect(redirectOf(await operationEnd(again))).toBe(
      `/goto/${onlyWorkspaceId(world)}/`,
    );
    expect(claimsOf(world)).toHaveLength(1);
  });

  it("waits for the workspace again when tried again from a page opened under the workspace's id", async () => {
    const world = new World();
    const tab = world.openTab();
    tab.reach.fallback = "NOT_ANSWERING";
    const first = await startCreate(tab, askedTheWorkspace(tab));
    const workspaceId = onlyWorkspaceId(world);
    // The home page's row opens the create under its workspace's id.
    expect(tab.lifecycle.creation.resume(workspaceId)).toBe(first);
    failureOf(
      await after(world.clock, READY_LIMIT_MS + 10_000, operationEnd(first)),
    );

    tab.reach.fallback = null;
    const again = tab.lifecycle.creation.resume(workspaceId, {
      isTryAgain: true,
    });

    expect(again).not.toBe(first);
    expect(redirectOf(await operationEnd(again))).toBe(`/goto/${workspaceId}/`);
    expect(claimsOf(world)).toHaveLength(1);
  });

  it("does not wait on a browser that cannot act on a workspace, and ends as a create whose workspace was made", async () => {
    const world = new World();
    const tab = world.openTab();
    tab.reach.fallback = "BROWSER_UNSUPPORTED";

    const end = await operationEnd(await startCreate(tab));

    expect(failureOf(end)).toMatchObject({
      error: "the workspace is BROWSER_UNSUPPORTED",
      errorKind: "WORKSPACE_NOT_ANSWERING",
    });
    expect(tab.reach.asked).toHaveLength(1);
  });

  it("is a failed create when the tab's own code throws", async () => {
    const world = new World();
    const tab = world.openTab();
    tab.generateSshKey = () => Promise.reject(new Error("no entropy"));

    const end = await operationEnd(await startCreate(tab));

    expect(failureOf(end).error).toBe("no entropy");
    expect(claimsOf(world)).toEqual([]);
  });
});

describe("a creating page that is loaded again", () => {
  it("waits for the workspace again when it was loaded during the wait", async () => {
    const world = new World();
    const storage = memoryTabStorage();
    const tab = world.openTab(storage);
    tab.reach.fallback = "HANGS";
    await startCreate(tab, askedTheWorkspace(tab));
    const workspaceId = onlyWorkspaceId(world);

    const reloaded = world.openTab(storage);
    const end = await operationEnd(
      reloaded.lifecycle.creation.resume("create-1"),
    );

    expect(redirectOf(end)).toBe(`/goto/${workspaceId}/`);
    expect(reloaded.reach.asked).toEqual([workspaceId]);
    expect(reloaded.statuses.asked).toEqual([workspaceId]);
    // Nothing of the create is sent again: neither its claim, nor the one
    // write of its record.
    expect(claimsOf(world)).toHaveLength(1);
    expect(recordWritesOf(world)).toHaveLength(1);
  });

  it("cannot follow a create it was loaded during the claim of, and says nothing of how that create ended", async () => {
    const world = new World();
    const storage = memoryTabStorage();
    const tab = world.openTab(storage);
    world.connector.onClaim = () => never();
    await startCreate(tab, () => claimsOf(world).length === 1);
    const sentBefore = world.connector.sent.length;

    const reloaded = world.openTab(storage);
    const end = await operationEnd(
      reloaded.lifecycle.creation.resume("create-1"),
    );

    expect(end.ok).toBe(false);
    expect(world.connector.sent).toHaveLength(sentBefore);
    expect(reloaded.reach.asked).toEqual([]);
  });

  it("cannot follow a workspace another tab is creating, by that workspace's id", async () => {
    const world = new World();
    const tab = world.openTab();
    tab.reach.fallback = "HANGS";
    await startCreate(tab, askedTheWorkspace(tab));

    const other = world.openTab();
    const end = await operationEnd(
      other.lifecycle.creation.resume(onlyWorkspaceId(world)),
    );

    expect(end.ok).toBe(false);
    expect(other.reach.asked).toEqual([]);
  });
});

describe("a create whose claim is running", () => {
  it("is the create of its machine as soon as the connector lists that machine, before the claim has answered", async () => {
    const world = new World();
    const tab = world.openTab();
    world.connector.onClaim = () => never();
    const operation = await startCreate(
      tab,
      () => claimsOf(world).length === 1,
    );
    const machine = world.connector.machines[0];
    expect(machine.is_claim_running).toBe(true);
    expect(tab.lifecycle.creation.isRunning(machine.agent_id)).toBe(false);

    tab.lifecycle.creation.learnClaimed(listedMachines(world));

    expect(tab.lifecycle.creation.isRunning(machine.agent_id)).toBe(true);
    expect(tab.lifecycle.creation.resume(machine.agent_id)).toBe(operation);
  });

  it("is not another tab's: a machine whose claim runs is no create of a tab that did not send it", async () => {
    const world = new World();
    const tab = world.openTab();
    const other = world.openTab();
    world.connector.onClaim = () => never();
    await startCreate(tab, () => claimsOf(world).length === 1);

    other.lifecycle.creation.learnClaimed(listedMachines(world));

    expect(
      other.lifecycle.creation.isRunning(world.connector.machines[0].agent_id),
    ).toBe(false);
  });
});

describe("a claim that failed", () => {
  it("ends as a failed create that left nothing, which the page that began it is handed", async () => {
    const world = new World();
    const tab = world.openTab();
    world.connector.answerNext("POST /hosts/claim", 503, {
      detail: NO_MACHINE_IN_REGION_DETAIL,
    });

    const operation = await startCreate(tab);

    // The page keeps no record of the request, so the create's end names the region asked for.
    expect(failureOf(await operation.result)).toMatchObject({
      errorKind: "NO_CLOUD_CAPACITY",
      error: NO_MACHINE_IN_REGION_DETAIL,
      requestedRegion: "US-WEST-OR",
    });
    expect(stepsOf(operation).at(-1)).toBe("failed");
    expect(world.connector.machines).toEqual([]);
    expect(world.connector.records.size).toBe(0);
    expect(recordWritesOf(world)).toEqual([]);
    expect(tab.lifecycle.creation.resume("create-1")).toBe(operation);
  });

  it("is tried again as a new claim with a new key, under the same id", async () => {
    const world = new World();
    const tab = world.openTab();
    tab.generateSshKey = generateWorkspaceSshKey;
    world.connector.answerNext("POST /hosts/claim", 502, {
      detail: "Failed to adopt the claimed host: timeout",
    });
    const first = await startCreate(tab);
    expect(tab.lifecycle.creation.resume("create-1")).toBe(first);

    const again = tab.lifecycle.creation.resume("create-1", {
      isTryAgain: true,
    });
    const end = await operationEnd(again);

    expect(again.id).toBe("create-1");
    expect(redirectOf(end)).toBe(`/goto/${onlyWorkspaceId(world)}/`);
    const claims = claimsOf(world);
    expect(claims).toHaveLength(2);
    expect(claims[1].body?.["ssh_public_key"]).not.toBe(
      claims[0].body?.["ssh_public_key"],
    );
    expect(claims[1].body?.["encrypted_secrets"]).not.toBe(
      claims[0].body?.["encrypted_secrets"],
    );
  });

  it("is tried again from a page opened under the id of the machine the claim was making", async () => {
    const world = new World();
    const tab = world.openTab();
    let drop: () => void = () => undefined;
    world.connector.onClaim = () =>
      new Promise<void>((_, reject) => {
        drop = () => reject(new TypeError("Failed to fetch"));
      });
    const first = await startCreate(tab, () => claimsOf(world).length === 1);
    const machineId = world.connector.machines[0].agent_id;
    tab.lifecycle.creation.learnClaimed(listedMachines(world));
    expect(tab.lifecycle.creation.resume(machineId)).toBe(first);
    // The claim fails, and the connector releases what it made.
    world.connector.machines.length = 0;
    world.connector.records.clear();
    drop();
    failureOf(await operationEnd(first));
    world.connector.onClaim = () => undefined;

    expect(tab.lifecycle.creation.resume(machineId)).toBe(first);
    const again = tab.lifecycle.creation.resume(machineId, {
      isTryAgain: true,
    });

    expect(again).not.toBe(first);
    expect(redirectOf(await operationEnd(again))).toBe(
      `/goto/${onlyWorkspaceId(world)}/`,
    );
    expect(claimsOf(world)).toHaveLength(2);
  });

  it("is answered as it ended to a page that is only loaded again, however often, and claims nothing more", async () => {
    const world = new World();
    const tab = world.openTab();
    world.connector.dropNext("POST /hosts/claim");
    const first = await startCreate(tab);

    const loadedAgain = [
      tab.lifecycle.creation.resume("create-1"),
      tab.lifecycle.creation.resume("create-1"),
      tab.lifecycle.creation.resume("create-1", { isTryAgain: false }),
    ];

    expect(loadedAgain).toEqual([first, first, first]);
    expect(failureOf(await operationEnd(loadedAgain[2]))).toMatchObject({
      errorKind: "OUTCOME_UNKNOWN",
    });
    expect(claimsOf(world)).toHaveLength(1);
  });

  it("is not tried again once a machine has its name: the claim nothing answered made its workspace after all", async () => {
    const world = new World();
    const tab = world.openTab();
    world.connector.dropNext("POST /hosts/claim");
    const first = await startCreate(tab);
    expect(tab.lifecycle.creation.resume("create-1")).toBe(first);
    // The connector carried the claim without the tab.
    world.connector.addMachine("my-garden");

    const again = tab.lifecycle.creation.resume("create-1", {
      isTryAgain: true,
    });

    expect(failureOf(await operationEnd(again))).toMatchObject({
      errorKind: "NAME_TAKEN",
    });
    expect(claimsOf(world)).toHaveLength(1);
    expect(world.connector.machines).toHaveLength(1);
  });

  it("is not tried again on trust when the account's workspaces cannot be read, and can be tried once they can", async () => {
    const world = new World();
    const tab = world.openTab();
    world.connector.answerNext("POST /hosts/claim", 502, { detail: "no" });
    const first = await startCreate(tab);
    expect(tab.lifecycle.creation.resume("create-1")).toBe(first);
    world.connector.answerNext("GET /workspaces", 503, { detail: "down" });

    const unread = tab.lifecycle.creation.resume("create-1", {
      isTryAgain: true,
    });
    expect(failureOf(await operationEnd(unread)).error).toBe("down");
    expect(claimsOf(world)).toHaveLength(1);

    const again = tab.lifecycle.creation.resume("create-1", {
      isTryAgain: true,
    });
    expect(redirectOf(await operationEnd(again))).toBe(
      `/goto/${onlyWorkspaceId(world)}/`,
    );
  });

  it("is tried again from a create that ended before its claim was sent", async () => {
    const world = new World();
    const tab = world.openTab();
    tab.generateSshKey = () => Promise.reject(new Error("no entropy"));
    const first = await startCreate(tab);
    expect(tab.lifecycle.creation.resume("create-1")).toBe(first);
    expect(claimsOf(world)).toEqual([]);

    tab.generateSshKey = generateWorkspaceSshKey;
    const again = tab.lifecycle.creation.resume("create-1", {
      isTryAgain: true,
    });

    expect(again).not.toBe(first);
    expect(redirectOf(await operationEnd(again))).toBe(
      `/goto/${onlyWorkspaceId(world)}/`,
    );
  });

  it("says the outcome is not known when nothing answered the claim, which the connector may still be carrying", async () => {
    const world = new World();
    const tab = world.openTab();
    world.connector.dropNext("POST /hosts/claim");

    expect(failureOf(await operationEnd(await startCreate(tab)))).toMatchObject(
      { errorKind: "OUTCOME_UNKNOWN" },
    );
  });
});

describe("claimFailureOf", () => {
  const upstream = (status: number, detail: unknown) => ({
    status,
    body: { detail } as never,
    answeredBy: "upstream" as const,
  });

  it("words a plan that allows no machine as the waitlist", () => {
    expect(
      claimFailureOf(
        upstream(403, {
          code: "quota_exceeded",
          message: "You are on the waitlist.",
          entitlement: "max_remote_workspaces",
          limit: 0,
          current: 0,
        }),
      ),
    ).toMatchObject({
      errorKind: "WAITLISTED",
      quotaRefusal: { entitlement: "max_remote_workspaces", limit: 0 },
    });
  });

  it("names an unverified email, a suspended account and a build the connector refuses", () => {
    expect(
      claimFailureOf(
        upstream(403, { code: "email_not_verified", message: "Verify." }),
      ),
    ).toMatchObject({ errorKind: "EMAIL_NOT_VERIFIED", error: "Verify." });
    expect(
      claimFailureOf(
        upstream(403, { code: "account_suspended", message: "Suspended." }),
      ),
    ).toMatchObject({ errorKind: "ACCOUNT_SUSPENDED" });
    expect(claimFailureOf(upstream(426, "Reload the page."))).toMatchObject({
      errorKind: "CLIENT_TOO_OLD",
    });
  });

  it("reads the claim's own 503 as no machine to give, and a coded one as itself", () => {
    expect(
      claimFailureOf(upstream(503, NO_MACHINE_IN_REGION_DETAIL)),
    ).toMatchObject({
      errorKind: "NO_CLOUD_CAPACITY",
      error: NO_MACHINE_IN_REGION_DETAIL,
    });
    expect(
      claimFailureOf(
        upstream(503, {
          code: "auth_upstream_unavailable",
          message: "Try again.",
        }),
      ),
    ).toMatchObject({ errorKind: "", error: "Try again." });
  });

  it("reads an answer that is not the connector's wording as a claim whose outcome is not known", () => {
    // A proxy that gave up on the long request answers a page of its own,
    // or nothing, while the connector may still be carrying the claim.
    for (const body of [
      new TextResponseBody("<html>504 Gateway Time-out</html>"),
      null,
    ])
      expect(
        claimFailureOf({ status: 504, body, answeredBy: "upstream" }),
      ).toMatchObject({ errorKind: "OUTCOME_UNKNOWN" });
  });

  it("gives any other failure its sentence and no kind", () => {
    expect(
      claimFailureOf(
        upstream(502, "Failed to adopt the claimed host: timeout"),
      ),
    ).toEqual({
      error: "Failed to adopt the claimed host: timeout",
      errorKind: "",
      quotaRefusal: null,
      providerRemediation: "",
    });
    expect(
      claimFailureOf({ status: 0, body: null, answeredBy: "nobody" }).error,
    ).toBe("The connector did not answer the request for a machine.");
  });
});

describe("what the create form may offer", () => {
  it.each([
    { timezone: "America/Los_Angeles", region: "US-WEST-OR" },
    { timezone: "America/New_York", region: "US-EAST-VA" },
    { timezone: null, region: "US-EAST-VA" },
  ])(
    "suggests the region nearest a browser in $timezone",
    async ({ timezone, region }) => {
      const world = new World();
      world.browserTimezone = timezone;
      const tab = world.openTab();

      const options = await tab.lifecycle.creation.formOptions(
        OWNER_USER_ID,
        true,
      );

      expect(options).toMatchObject({
        ok: true,
        body: { region_selected_by_launch_mode: { IMBUE_CLOUD: region } },
      });
    },
  );

  it("is a name and a region on Imbue Cloud, with Imbue Cloud backups", async () => {
    const world = new World();
    const tab = world.openTab();
    const worn = world.connector.addMachine("garden");
    world.connector.writeRecord(worn.agent_id, { color: "#492222" });

    const options = await tab.lifecycle.creation.formOptions(
      OWNER_USER_ID,
      true,
    );

    expect(options).toMatchObject({
      ok: true,
      body: {
        account: {
          user_id: OWNER_USER_ID,
          email: OWNER_EMAIL,
          state: "SIGNED_IN",
          is_connection_owner_eligible: false,
        },
        launch_modes: ["IMBUE_CLOUD"],
        selected_launch_mode: "IMBUE_CLOUD",
        backup_providers: ["IMBUE_CLOUD"],
        selected_backup_provider: "IMBUE_CLOUD",
        region_options_by_launch_mode: {
          IMBUE_CLOUD: ["US-EAST-VA", "US-WEST-OR"],
        },
        region_selected_by_launch_mode: { IMBUE_CLOUD: "US-EAST-VA" },
        machine_size_defaults_by_launch_mode: {},
        instance_types_by_backend: {},
        cloud_accounts: [],
        connection_backends: [],
        docker_runtimes: [],
        local_prerequisites: [],
        prefill: null,
        // The first colour of the palette is worn, so the second is suggested.
        color: "#0b292b",
      },
    });
  });

  it("says the account is locked while the tab holds no data key", async () => {
    const world = new World();
    const tab = world.openTab();
    tab.isUnlocked = false;

    expect(
      await tab.lifecycle.creation.formOptions(OWNER_USER_ID, false),
    ).toMatchObject({ body: { account: { state: "LOCKED" } } });
  });

  it("asks who is signed in and never for the account's plan and usage, and asks nothing of a page that already knows", async () => {
    const world = new World();
    const tab = world.openTab();

    const first = await tab.lifecycle.creation.formOptions(OWNER_USER_ID, true);
    const again = await tab.lifecycle.creation.formOptions(OWNER_USER_ID, true);

    expect([first.ok, again.ok]).toEqual([true, true]);
    expect(
      world.connector.lines().filter((line) => line === "GET /accounts/api/me"),
    ).toHaveLength(1);
    expect(world.connector.lines()).not.toContain("GET /account");
  });

  it("answers the failure when who is signed in cannot be read", async () => {
    const world = new World();
    const tab = world.openTab();
    world.connector.answerNext("GET /accounts/api/me", 503, {
      detail: "The sign-in service is down 40917",
    });

    expect(
      refusalOf(await tab.lifecycle.creation.formOptions(OWNER_USER_ID, true)),
    ).toMatchObject({
      status: 503,
      body: { error: "The sign-in service is down 40917" },
    });
  });

  it("refuses a browser that is signed out", async () => {
    const world = new World();
    const tab = world.openTab();
    world.connector.isSignedIn = false;

    expect(
      refusalOf(await tab.lifecycle.creation.formOptions(OWNER_USER_ID, true)),
    ).toMatchObject({
      status: 401,
      body: { error: "You are signed out of Imbue Studio." },
    });
  });
});

describe("generateWorkspaceSshKey", () => {
  it("makes a new key each time, as the line that authorizes it and the file that holds it", async () => {
    const first = await generateWorkspaceSshKey();
    const second = await generateWorkspaceSshKey();

    expect(first.publicKeyLine).toMatch(/^ssh-ed25519 \S+ minds-web$/);
    expect(first.publicKeyLine).not.toBe(second.publicKeyLine);
    // The file holds the key the line authorizes.
    const seed = parseOpensshEd25519PrivateKeyPem(first.privateKeyPem);
    const keypair = await keypairFromSeed(seed);
    expect(opensshPublicKeyLine(keypair.publicKey, "minds-web")).toBe(
      first.publicKeyLine,
    );
  });
});
