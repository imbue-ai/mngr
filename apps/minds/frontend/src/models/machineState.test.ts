import { describe, expect, it } from "vitest";
import { catalogService, machineCatalog, machineSnapshot } from "../platform/machine/fixtures.testing";
import type { RequestResult } from "./errors";
import { platformOverJson, settle, withoutComputer } from "../testing";
import { NO_COMPUTER } from "../machine/thisComputer";
import {
  readComputerGrants,
  readFolderSyncs,
  readMachineState,
  readMachineStateAfresh,
  readThisComputer,
} from "./machineState";

const AGENT_ID = "agent-" + "a".repeat(8);
const MACHINE = `/ui/api/workspaces/${AGENT_ID}/machine`;

/** A platform whose backend answers `answer` and records each path asked. */
function recording(answer: (url: string) => RequestResult) {
  const asked: string[] = [];
  const platform = platformOverJson((url) => {
    asked.push(url);
    return Promise.resolve(answer(url));
  });
  return { platform, asked };
}

const ok = (body: unknown): RequestResult => ({ ok: true, status: 200, body });

describe("reading a machine's state", () => {
  it("reads the snapshot, and the catalog it names", async () => {
    const { platform, asked } = recording((url) =>
      ok(url.endsWith("/catalog") ? machineCatalog() : machineSnapshot()),
    );

    const state = await readMachineState(platform.machine, AGENT_ID);

    expect(state).toEqual({ ok: true, status: 200, body: { snapshot: machineSnapshot(), catalog: machineCatalog() } });
    expect(asked).toEqual([`${MACHINE}/snapshot`, `${MACHINE}/catalog`]);
  });

  it("asks for the catalog only when it holds none of the snapshot's version", async () => {
    let version = "catalog-1";
    const { platform, asked } = recording((url) =>
      ok(
        url.endsWith("/catalog")
          ? machineCatalog([catalogService()], version)
          : machineSnapshot({ catalog_version: version }),
      ),
    );

    await readMachineState(platform.machine, AGENT_ID);
    await readMachineState(platform.machine, AGENT_ID);
    version = "catalog-2";
    const state = await readMachineState(platform.machine, AGENT_ID);

    expect(asked.filter((url) => url.endsWith("/catalog"))).toHaveLength(2);
    expect(state.ok && state.body.catalog.version).toBe("catalog-2");
  });

  it("asks again for a catalog that could not be read", async () => {
    let isCatalogRefused = true;
    const { platform, asked } = recording((url) => {
      if (!url.endsWith("/catalog")) return ok(machineSnapshot());
      return isCatalogRefused ? { ok: false, status: 502, body: { error: "unreachable" } } : ok(machineCatalog());
    });

    const refused = await readMachineState(platform.machine, AGENT_ID);
    isCatalogRefused = false;
    const read = await readMachineState(platform.machine, AGENT_ID);

    expect(refused.ok).toBe(false);
    expect(read.ok).toBe(true);
    expect(asked.filter((url) => url.endsWith("/catalog"))).toHaveLength(2);
  });

  it("answers the snapshot's failure, and asks for no catalog", async () => {
    const { platform, asked } = recording(() => ({ ok: false, status: 502, body: { error: "unreachable" } }));

    const state = await readMachineState(platform.machine, AGENT_ID);

    expect(state.ok).toBe(false);
    expect(asked).toEqual([`${MACHINE}/snapshot`]);
  });
});

describe("two pages that read one machine at the same moment", () => {
  /** A platform whose snapshot reads are held until the test releases them. */
  function holdingSnapshots() {
    const releases: (() => void)[] = [];
    const asked: string[] = [];
    const platform = platformOverJson(async (url) => {
      asked.push(url);
      if (url.endsWith("/snapshot")) await new Promise<void>((release) => releases.push(release));
      return ok(url.endsWith("/catalog") ? machineCatalog() : machineSnapshot());
    });
    /** Answer every snapshot read that has gone out. */
    const release = async (): Promise<void> => {
      await settle();
      releases.splice(0).forEach((answer) => answer());
    };
    return { platform, asked, release };
  }

  const snapshotReads = (asked: readonly string[]): number => asked.filter((url) => url.endsWith("/snapshot")).length;

  it("share one read of its snapshot", async () => {
    const { platform, asked, release } = holdingSnapshots();

    const dialog = readMachineState(platform.machine, AGENT_ID);
    const tab = readMachineState(platform.machine, AGENT_ID);
    await release();

    expect(await tab).toEqual(await dialog);
    expect(snapshotReads(asked)).toBe(1);
  });

  it("read again once that read has been answered", async () => {
    const { platform, asked } = recording((url) => ok(url.endsWith("/catalog") ? machineCatalog() : machineSnapshot()));

    await readMachineState(platform.machine, AGENT_ID);
    await readMachineState(platform.machine, AGENT_ID);

    expect(snapshotReads(asked)).toBe(2);
  });

  it("read each machine by itself", async () => {
    const other = "agent-" + "b".repeat(8);
    const { platform, asked, release } = holdingSnapshots();

    const first = readMachineState(platform.machine, AGENT_ID);
    const second = readMachineState(platform.machine, other);
    await release();
    await Promise.all([first, second]);

    expect(snapshotReads(asked)).toBe(2);
  });

  it("do not hand a read begun before a change to the page that made it", async () => {
    const { platform, asked, release } = holdingSnapshots();

    const before = readMachineState(platform.machine, AGENT_ID);
    const afterChange = readMachineStateAfresh(platform.machine, AGENT_ID);
    // A page that opens now joins the read that follows the change.
    const opening = readMachineState(platform.machine, AGENT_ID);
    await release();
    await Promise.all([before, afterChange, opening]);

    expect(snapshotReads(asked)).toBe(2);
  });

  it("share a read that failed, and ask again afterwards", async () => {
    let isRefused = true;
    const { platform, asked } = recording((url) => {
      if (url.endsWith("/catalog")) return ok(machineCatalog());
      return isRefused ? { ok: false, status: 502, body: { error: "unreachable" } } : ok(machineSnapshot());
    });

    const [first, second] = await Promise.all([
      readMachineState(platform.machine, AGENT_ID),
      readMachineState(platform.machine, AGENT_ID),
    ]);
    isRefused = false;
    const third = await readMachineState(platform.machine, AGENT_ID);

    expect([first.ok, second.ok, third.ok]).toEqual([false, false, true]);
    expect(snapshotReads(asked)).toBe(2);
  });
});

describe("reading the grants this computer keeps for a workspace", () => {
  const OWN = [{ name: "remote-execution-host-here", is_granted: true, is_defined: false }];

  it("reads the list this computer keeps", async () => {
    const { platform, asked } = recording(() => ok({ own_permissions: OWN }));

    const grants = await readComputerGrants(platform, AGENT_ID);

    expect(grants).toEqual({ ok: true, status: 200, body: { own_permissions: OWN } });
    expect(asked).toEqual([`${MACHINE}/device-grants`]);
  });

  it("answers the failure of a read that was refused", async () => {
    const { platform } = recording(() => ({ ok: false, status: 500, body: { error: "could not be read" } }));

    expect((await readComputerGrants(platform, AGENT_ID)).ok).toBe(false);
  });

  it("asks nothing on a platform with no computer, which keeps none", async () => {
    const { platform, asked } = recording(() => ok({ own_permissions: OWN }));

    const grants = await readComputerGrants(withoutComputer(platform), AGENT_ID);

    expect(grants).toEqual({ ok: true, status: 200, body: { own_permissions: null } });
    expect(asked).toEqual([]);
  });
});

describe("reading what this computer knows", () => {
  it("reads who the computer is", async () => {
    const { platform, asked } = recording(() =>
      ok({
        device_id: "host-here",
        hostname: "kims-laptop",
        home_dir: "/home/kim",
        is_command_execution_enabled: true,
        is_folder_sync_supported: true,
        account_choosing_sign_in_services: ["google-gmail"],
      }),
    );

    const computer = await readThisComputer(platform);

    expect(computer).toEqual({
      deviceId: "host-here",
      homeDirectory: "/home/kim",
      isCommandExecutionAllowed: true,
      isFolderSyncSupported: true,
      accountChoosingSignInServices: ["google-gmail"],
    });
    expect(asked).toEqual(["/ui/api/this-computer"]);
  });

  it("reads a computer that did not answer as one that has none of it", async () => {
    const { platform } = recording(() => ({ ok: false, status: 0, body: null }));

    expect(await readThisComputer(platform)).toEqual(NO_COMPUTER);
  });

  it("asks nothing on a platform with no computer", async () => {
    const { platform, asked } = recording(() => ok({}));

    expect(await readThisComputer(withoutComputer(platform))).toEqual(NO_COMPUTER);
    expect(asked).toEqual([]);
  });
});

describe("reading how a workspace's folder syncs stand", () => {
  it("names each shared path, so each is answered a row", async () => {
    const rows = [{ path: "/home/kim/notes", sync: null, sync_unavailable_reason: "" }];
    const { platform, asked } = recording(() => ok({ rows, is_sync_supported: true }));

    const syncs = await readFolderSyncs(platform, AGENT_ID, ["/home/kim/notes", "/home/kim/my docs"]);

    expect(syncs).toEqual(rows);
    expect(asked).toEqual([
      `/ui/api/workspaces/${AGENT_ID}/folder-syncs?shared_path=%2Fhome%2Fkim%2Fnotes&shared_path=%2Fhome%2Fkim%2Fmy%20docs`,
    ]);
  });

  it("names none when nothing is shared", async () => {
    const { platform, asked } = recording(() => ok({ rows: [] }));

    expect(await readFolderSyncs(platform, AGENT_ID, [])).toEqual([]);
    expect(asked).toEqual([`/ui/api/workspaces/${AGENT_ID}/folder-syncs`]);
  });

  it("answers nothing for a read that was not answered", async () => {
    const { platform } = recording(() => ({ ok: false, status: 0, body: null }));

    expect(await readFolderSyncs(platform, AGENT_ID, [])).toBeNull();
  });
});
