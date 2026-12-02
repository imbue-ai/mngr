import { describe, expect, it } from "vitest";
import {
  catalogPermission,
  catalogScope,
  catalogService,
  machineCatalog,
  machineSnapshot,
} from "../platform/machine/fixtures.testing";
import {
  findScope,
  findService,
  grantedPermissionsOf,
  isExperimentalService,
  routeOf,
  scopeInfosOf,
  storedAccountsOf,
} from "./catalogReading";

describe("a service's scopes as the pages read them", () => {
  it("offers the wildcard first, then the catalog's permissions in its order", () => {
    const service = catalogService({
      scopes: [
        catalogScope({ permissions: [catalogPermission("slack-read-all"), catalogPermission("slack-write-all")] }),
      ],
    });

    const infos = scopeInfosOf(service);

    expect(infos).toHaveLength(1);
    expect(infos[0].serviceName).toBe("slack");
    expect(infos[0].scope).toBe("slack-api");
    expect(infos[0].displayName).toBe("Slack");
    expect(infos[0].permissionSchemas).toEqual(["any", "slack-read-all", "slack-write-all"]);
  });

  it("keeps a description only for the permissions the catalog describes", () => {
    const service = catalogService({
      scopes: [
        catalogScope({
          description: "Any interaction with the Slack API.",
          permissions: [
            catalogPermission("slack-read-all", "All read operations."),
            catalogPermission("slack-write-all"),
          ],
        }),
      ],
    });

    expect([...scopeInfosOf(service)[0].descriptionByPermissionName]).toEqual([
      ["slack-read-all", "All read operations."],
    ]);
  });

  it("yields one record for each scope of a service that exposes several", () => {
    const service = catalogService({
      name: "google",
      display_name: "Google",
      scopes: [
        catalogScope({
          scope: "google-gmail-api",
          display_name: "Gmail",
          permissions: [catalogPermission("gmail-read")],
        }),
        catalogScope({
          scope: "google-drive-api",
          display_name: "Drive",
          permissions: [catalogPermission("drive-read")],
        }),
      ],
    });
    const catalog = machineCatalog([service]);

    expect(scopeInfosOf(service).map((info) => info.scope)).toEqual(["google-gmail-api", "google-drive-api"]);
    expect(findScope(catalog, "google-gmail-api")?.info.displayName).toBe("Gmail");
    expect(findScope(catalog, "google-drive-api")?.info.displayName).toBe("Drive");
  });

  it("does not offer the wildcard twice for a catalog that lists it", () => {
    const service = catalogService({
      name: "demo",
      scopes: [
        catalogScope({ scope: "demo-api", permissions: [catalogPermission("any"), catalogPermission("demo-read")] }),
      ],
    });

    expect(scopeInfosOf(service)[0].permissionSchemas).toEqual(["any", "demo-read"]);
  });

  it("still offers the wildcard for a scope with no permissions of its own", () => {
    const service = catalogService({
      name: "linear",
      scopes: [catalogScope({ scope: "linear-api", display_name: "Linear", permissions: [] })],
    });

    expect(scopeInfosOf(service)[0].permissionSchemas).toEqual(["any"]);
  });

  it("sets the implicit permissions aside from the ones offered, and keeps their descriptions", () => {
    const service = catalogService({
      name: "notion-mcp",
      display_name: "Notion (MCP)",
      scopes: [
        catalogScope({
          scope: "notion-mcp-api",
          display_name: "Notion (MCP)",
          permissions: [
            catalogPermission("notion-mcp-session", "Open an MCP session.", true),
            catalogPermission("notion-mcp-read-all", "Read everything."),
            catalogPermission("notion-mcp-search"),
          ],
        }),
      ],
    });

    const info = scopeInfosOf(service)[0];

    expect(info.permissionSchemas).toEqual(["any", "notion-mcp-read-all", "notion-mcp-search"]);
    expect(info.implicitPermissionSchemas).toEqual(["notion-mcp-session"]);
    expect(Object.fromEntries(info.descriptionByPermissionName)).toEqual({
      "notion-mcp-session": "Open an MCP session.",
      "notion-mcp-read-all": "Read everything.",
    });
  });
});

describe("looking a scope or a service up in the catalog", () => {
  it("finds the service that exposes a scope, which is what a request names", () => {
    const catalog = machineCatalog([catalogService({ scopes: [catalogScope({ permissions: [] })] })]);

    const found = findScope(catalog, "slack-api");

    expect(found?.service.name).toBe("slack");
    expect(found?.info.serviceName).toBe("slack");
    expect(found?.info.displayName).toBe("Slack");
    expect(findService(catalog, "slack")?.name).toBe("slack");
  });

  it("finds nothing for a scope or a service the catalog does not hold", () => {
    const catalog = machineCatalog([]);

    expect(findService(catalog, "nonexistent")).toBeNull();
    expect(findScope(catalog, "nonexistent-api")).toBeNull();
  });

  it("reads only a service a plugin adds as experimental", () => {
    expect(isExperimentalService(catalogService({ kind: "PLUGIN" }))).toBe(true);
    expect(isExperimentalService(catalogService({ kind: "BUILT_IN" }))).toBe(false);
    expect(isExperimentalService(catalogService({ kind: "REGISTERED" }))).toBe(false);
  });
});

describe("what a snapshot holds for one service", () => {
  const snapshot = machineSnapshot({
    accounts: [
      { service: "github", account: "", credential_type: "authorizationBearer" },
      { service: "slack", account: "alice@x", credential_type: "authorizationBearer" },
      { service: "slack", account: "bob@x", credential_type: "authorizationBearer" },
    ],
    grants: [
      { scope: "slack-api", account: "alice@x", permissions: ["slack-read-all"] },
      { scope: "slack-api", account: "bob@x", permissions: ["slack-write-all"] },
      { scope: "slack-api", account: "alice@x", permissions: ["slack-chat-read", "slack-read-all"] },
      { scope: "github-rest-api", account: "", permissions: ["github-read-all"] },
    ],
    routes: [{ service: "slack", route: ["device-7f3a91", "self"] }],
  });

  it("lists the service's stored accounts as the snapshot orders them", () => {
    expect(storedAccountsOf(snapshot, "slack")).toEqual(["alice@x", "bob@x"]);
    expect(storedAccountsOf(snapshot, "github")).toEqual([""]);
    expect(storedAccountsOf(snapshot, "aws")).toEqual([]);
  });

  it("unions every grant the snapshot lists for a scope and an account", () => {
    expect([...grantedPermissionsOf(snapshot, "slack-api", "alice@x")].sort()).toEqual([
      "slack-chat-read",
      "slack-read-all",
    ]);
    expect([...grantedPermissionsOf(snapshot, "slack-api", "bob@x")]).toEqual(["slack-write-all"]);
    expect(grantedPermissionsOf(snapshot, "slack-api", "").size).toBe(0);
  });

  it("reads a service with no route as leaving from the machine itself", () => {
    expect(routeOf(snapshot, "slack")).toEqual(["device-7f3a91", "self"]);
    expect(routeOf(snapshot, "github")).toEqual(["self"]);
  });
});
