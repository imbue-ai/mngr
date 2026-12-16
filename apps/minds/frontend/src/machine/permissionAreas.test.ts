import { describe, expect, it } from "vitest";
import { catalogPermission, catalogScope, catalogService } from "../platform/machine/fixtures.testing";
import type { CatalogService } from "../platform/machine/operations";
import { scopeInfosOf } from "./catalogReading";
import type { ScopeInfo } from "./catalogReading";
import {
  classifyPermission,
  describeImplicitPermissions,
  groupPermissionsByArea,
} from "./permissionAreas";

function onlyScopeOf(service: CatalogService): ScopeInfo {
  const infos = scopeInfosOf(service);
  expect(infos).toHaveLength(1);
  return infos[0];
}

function slackInfo(): ScopeInfo {
  return onlyScopeOf(
    catalogService({
      scopes: [
        catalogScope({
          permissions: [
            catalogPermission("slack-read-all", "All reads."),
            catalogPermission("slack-write-all", "All writes."),
            catalogPermission("slack-chat-read", "Get permalinks."),
            catalogPermission("slack-chat-write", "Send messages."),
          ],
        }),
      ],
    }),
  );
}

/** A hosted MCP service: the session handshake every grant carries, beside
 * two permissions the user picks. */
function notionMcpInfo(): ScopeInfo {
  return onlyScopeOf(
    catalogService({
      name: "notion-mcp",
      display_name: "Notion (MCP)",
      scopes: [
        catalogScope({
          scope: "notion-mcp-api",
          display_name: "Notion (MCP)",
          permissions: [
            catalogPermission("notion-mcp-session", "Open and maintain an MCP session.", true),
            catalogPermission("notion-mcp-read-all", "Read everything."),
            catalogPermission("notion-mcp-search", "Search the workspace."),
          ],
        }),
      ],
    }),
  );
}

/** A scope none of whose own permissions covers everything. */
function notionSearchOnlyInfo(): ScopeInfo {
  return onlyScopeOf(
    catalogService({
      name: "notion",
      display_name: "Notion",
      scopes: [
        catalogScope({
          scope: "notion-api",
          display_name: "Notion",
          permissions: [catalogPermission("notion-search", "Search the workspace.")],
        }),
      ],
    }),
  );
}

describe("classifyPermission", () => {
  it.each([
    ["slack-read-all", "slack-api", "slack", "Full access", "Read everything"],
    ["slack-write-all", "slack-api", "slack", "Full access", "Change everything"],
    ["slack-chat-read", "slack-api", "slack", "Chat", "Read chat"],
    ["slack-chat-write", "slack-api", "slack", "Chat", "Manage chat"],
    ["github-read-repos", "github-rest-api", "github", "Repos", "Read repos"],
    ["github-git-read", "github-git", "github", "Full access", "Read everything"],
    ["google-gmail-send-messages", "google-gmail-api", "google-gmail", "Messages", "Send messages"],
    ["aws-s3", "aws", "aws", "S3", "S3"],
    ["slack-search", "slack-api", "slack", "Search", "Search"],
    ["everything", "claude-ai", "claude-ai", "Full access", "Everything"],
    ["any", "slack-api", "slack", "Full access", "Everything (unrestricted)"],
  ])(
    "reads %s of the scope %s under the heading and label its name's convention gives",
    (name, scope, serviceName, expectedHeading, expectedLabel) => {
      const { heading, label } = classifyPermission(name, scope, serviceName);

      expect([heading, label]).toEqual([expectedHeading, expectedLabel]);
    },
  );
});

describe("groupPermissionsByArea", () => {
  it("leads with full access, the wildcard first in it, and groups every permission once", () => {
    const info = slackInfo();

    const groups = groupPermissionsByArea(info);

    expect(groups.map((group) => [group.heading, group.permissions.map((classified) => classified.permission)])).toEqual([
      ["Full access", ["any", "slack-read-all", "slack-write-all"]],
      ["Chat", ["slack-chat-read", "slack-chat-write"]],
    ]);
    const offered = groups.flatMap((group) => group.permissions.map((classified) => classified.permission));
    expect([...offered].sort()).toEqual([...info.permissionSchemas].sort());
  });

  it("gives the wildcard a full-access group of its own where no other permission covers everything", () => {
    const groups = groupPermissionsByArea(notionSearchOnlyInfo());

    expect(groups.map((group) => [group.heading, group.permissions.map((classified) => classified.permission)])).toEqual([
      ["Full access", ["any"]],
      ["Search", ["notion-search"]],
    ]);
  });

  it("labels every permission in words, never by its name", () => {
    const labelByPermission = new Map(
      groupPermissionsByArea(slackInfo()).flatMap((group) =>
        group.permissions.map((classified) => [classified.permission, classified.label] as const),
      ),
    );

    expect(Object.fromEntries(labelByPermission)).toEqual({
      any: "Everything (unrestricted)",
      "slack-read-all": "Read everything",
      "slack-write-all": "Change everything",
      "slack-chat-read": "Read chat",
      "slack-chat-write": "Manage chat",
    });
  });
});

describe("describeImplicitPermissions", () => {
  it("reads the catalog's description, and is empty for a scope with nothing implicit", () => {
    expect(describeImplicitPermissions(notionMcpInfo())).toBe(
      "Granted along with anything below: Open and maintain an MCP session.",
    );
    expect(describeImplicitPermissions(slackInfo())).toBe("");
  });

  it("falls back to the label read off the name when the catalog describes nothing", () => {
    const undescribed: ScopeInfo = { ...notionMcpInfo(), descriptionByPermissionName: new Map() };

    expect(describeImplicitPermissions(undescribed)).toBe("Granted along with anything below: Session");
  });
});
