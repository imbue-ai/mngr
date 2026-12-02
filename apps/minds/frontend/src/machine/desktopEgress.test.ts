import { describe, expect, it } from "vitest";
import { machineSnapshot } from "../platform/machine/fixtures.testing";
import type { MachineSnapshot } from "../platform/machine/operations";
import {
  buildDesktopEgressSetting,
  describeWhyDesktopEgressIsUnsupported,
  listWorkspaceDesktops,
  routesByServiceName,
} from "./desktopEgress";
import { thisComputer } from "./thisComputer.testing";

const DEVICE_ID = "device-7f3a91";
const OTHER_DEVICE_ID = "device-c04e55";
const THIRD_DEVICE_ID = "device-19bd02";

/** A machine of its own keeps its credentials in a store no other workspace reads. */
function machine(isMachineOfItsOwn: boolean): MachineSnapshot {
  return machineSnapshot({ is_store_shared: !isMachineOfItsOwn });
}

describe("describeWhyDesktopEgressIsUnsupported", () => {
  it.each([
    ["", true, "device id"],
    [DEVICE_ID, false, "machine of its own"],
  ])(
    "names the condition that is not met for the device id %j on a machine of its own: %j",
    (deviceId, isMachineOfItsOwn, expectedFragment) => {
      const reason = describeWhyDesktopEgressIsUnsupported(thisComputer(deviceId), machine(isMachineOfItsOwn));

      expect(reason).not.toBeNull();
      expect(reason).toContain(expectedFragment);
    },
  );

  it("is null when every condition is met", () => {
    expect(describeWhyDesktopEgressIsUnsupported(thisComputer(DEVICE_ID), machine(true))).toBeNull();
  });
});

describe("buildDesktopEgressSetting", () => {
  it.each([
    ["", true],
    [DEVICE_ID, false],
  ])(
    "shows an unsupported setting as off whatever the route, for the device id %j on a machine of its own: %j",
    (deviceId, isMachineOfItsOwn) => {
      const setting = buildDesktopEgressSetting(thisComputer(deviceId), machine(isMachineOfItsOwn), [
        DEVICE_ID,
      ]);

      expect(setting).toEqual({ is_supported: false, mode: "OFF", route: ["self"] });
    },
  );

  it.each([
    [["self"], "OFF"],
    [[DEVICE_ID], "ON"],
    [[OTHER_DEVICE_ID], "CUSTOM"],
    [[DEVICE_ID, "self"], "CUSTOM"],
    [[OTHER_DEVICE_ID, DEVICE_ID], "CUSTOM"],
  ])("reports the supported route %j as it is, in the mode %s", (hops, expectedMode) => {
    const setting = buildDesktopEgressSetting(thisComputer(DEVICE_ID), machine(true), hops);

    expect(setting).toEqual({ is_supported: true, mode: expectedMode, route: hops });
  });
});

describe("listWorkspaceDesktops", () => {
  it("leads with this computer, then names each other desktop once", () => {
    const routeByServiceName = new Map([
      ["slack", [OTHER_DEVICE_ID, DEVICE_ID, "self"]],
      ["github", [THIRD_DEVICE_ID, OTHER_DEVICE_ID]],
    ]);

    // The others follow the services by name, then each route's own order.
    expect(listWorkspaceDesktops(DEVICE_ID, routeByServiceName)).toEqual([
      { device_id: DEVICE_ID, is_this_computer: true },
      { device_id: THIRD_DEVICE_ID, is_this_computer: false },
      { device_id: OTHER_DEVICE_ID, is_this_computer: false },
    ]);
  });

  it.each([[[]], [[["slack", ["self"]]]], [[["slack", [DEVICE_ID, "self"]]]]] as [[string, string[]][]][])(
    "offers this computer alone when no route names another: %j",
    (routes) => {
      expect(listWorkspaceDesktops(DEVICE_ID, new Map(routes))).toEqual([
        { device_id: DEVICE_ID, is_this_computer: true },
      ]);
    },
  );

  it("names no computer as this one without a device id", () => {
    const routeByServiceName = new Map([["slack", [OTHER_DEVICE_ID, "self"]]]);

    expect(listWorkspaceDesktops("", routeByServiceName)).toEqual([
      { device_id: OTHER_DEVICE_ID, is_this_computer: false },
    ]);
    expect(listWorkspaceDesktops("", new Map())).toEqual([]);
  });
});

describe("routesByServiceName", () => {
  it("is every route the snapshot names, by its service", () => {
    const snapshot = machineSnapshot({
      routes: [
        { service: "slack", route: [OTHER_DEVICE_ID, "self"] },
        { service: "github", route: [DEVICE_ID] },
      ],
    });

    expect([...routesByServiceName(snapshot)]).toEqual([
      ["slack", [OTHER_DEVICE_ID, "self"]],
      ["github", [DEVICE_ID]],
    ]);
    expect(routesByServiceName(machineSnapshot()).size).toBe(0);
  });
});
