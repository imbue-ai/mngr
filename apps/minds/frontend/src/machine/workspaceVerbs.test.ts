import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";
import { WORKSPACE_VERBS } from "./workspaceVerbs";

/** The file the gateway's extension builds each verb's permission from. */
const CATALOG_FILE = fileURLToPath(
  new URL(
    "../../../../../libs/mngr_latchkey/imbue/mngr_latchkey/extensions/workspace_permissions.json",
    import.meta.url,
  ),
);

interface CatalogVerb {
  permission: string;
  display_name: string;
  description: string;
  path: { kind: string };
}

describe("the Studio API's verbs", () => {
  it("are the ones the gateway's extension reads, in its order", () => {
    const catalog = JSON.parse(readFileSync(CATALOG_FILE, "utf8")) as { verbs: CatalogVerb[] };

    expect(WORKSPACE_VERBS).toEqual(
      catalog.verbs.map((verb) => ({
        permission: verb.permission,
        displayName: verb.display_name,
        description: verb.description,
        isTargeted: verb.path.kind === "targeted",
      })),
    );
  });
});
