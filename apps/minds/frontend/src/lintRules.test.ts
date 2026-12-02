// The front end's own lint configuration, run over a line of code as a file
// at a given path: what shows that a restriction refuses what it is there to
// refuse, and admits the files it exempts.

import { fileURLToPath } from "node:url";
import { ESLint } from "eslint";
import { describe, expect, it } from "vitest";

const FRONTEND_ROOT = fileURLToPath(new URL("..", import.meta.url));

/** The rules that object to `code` as the file at `filePath` (relative to the front end's root). */
async function objectingRules(
  code: string,
  filePath: string,
): Promise<string[]> {
  const eslint = new ESLint({ cwd: FRONTEND_ROOT });
  const [result] = await eslint.lintText(code, { filePath });
  return result.messages.map((message) => message.ruleId ?? "");
}

const REQUIRE_COMPUTER =
  'import { requireComputer } from "../platform/adapter";\nexport const probe = requireComputer;\n';
const IMPORT_GET_PLATFORM =
  'import { getPlatform } from "../platform/current";\n';
/** The ways to write a read of the adapter's computer client: as a member,
 * taken apart under its own name or another, and named as a string. */
const COMPUTER_READS = [
  IMPORT_GET_PLATFORM + "export const probe = getPlatform().computer;\n",
  IMPORT_GET_PLATFORM + "export const { computer } = getPlatform();\n",
  IMPORT_GET_PLATFORM +
    "const { computer: client } = getPlatform();\nexport const probe = client;\n",
  IMPORT_GET_PLATFORM + 'export const probe = getPlatform()["computer"];\n',
];
const TAKE_COMPUTER_BEHIND_A_CAPABILITY =
  'import { computerFor } from "../platform/adapter";\nimport { getPlatform } from "../platform/current";\n' +
  'export const probe = computerFor(getPlatform(), "hasComputer");\n';

/** An import of one platform's own implementation, from a file two
 * directories below `src`. */
function importOfPlatform(platform: string, modulePath: string): string {
  return `import * as probe from "../../platform/${platform}/${modulePath}";\nexport default probe;\n`;
}

describe(
  "the lint rule that keeps a platform's implementation behind the adapter",
  { timeout: 60_000 },
  () => {
    it.each([
      ["desktop", "adapter"],
      ["desktop", "workspace/addresses"],
      ["web", "adapter"],
      ["web", "feed/feed"],
      ["web", "account/workspaceRecords"],
      ["web", "signing/client"],
    ])(
      "refuses an import of src/platform/%s/%s from outside src/platform",
      async (platform, modulePath) => {
        for (const filePath of [
          "src/views/pages/probe.ts",
          "src/models/nested/probe.ts",
        ])
          expect(
            await objectingRules(
              importOfPlatform(platform, modulePath),
              filePath,
            ),
          ).toEqual(["no-restricted-imports"]);
      },
    );

    it("refuses an import of the web build's adapter by its own name", async () => {
      expect(
        await objectingRules(
          'import { getPlatform } from "../../platform/current.web";\nexport const probe = getPlatform;\n',
          "src/views/pages/probe.ts",
        ),
      ).toEqual(["no-restricted-imports"]);
    });

    it("admits such an import in the platform's own implementation and in the tests", async () => {
      for (const platform of ["desktop", "web"])
        for (const filePath of [
          `src/platform/${platform}/lifecycle/probe.ts`,
          "src/views/pages/probe.test.ts",
          "src/views/pages/probe.testing.ts",
          "src/platform/lifecycle/probe.test.ts",
          "src/platform/lifecycle/probe.testing.ts",
        ])
          expect(
            await objectingRules(
              importOfPlatform(platform, "adapter"),
              filePath,
            ),
          ).toEqual([]);
    });

    it("admits an import of the adapter itself", async () => {
      expect(
        await objectingRules(
          'import { getPlatform } from "../../platform/current";\nexport const probe = getPlatform;\n',
          "src/views/pages/probe.ts",
        ),
      ).toEqual([]);
    });
  },
);

/** An import of `modulePath` as a file of `src/platform` writes one. */
function importInPlatform(modulePath: string): string {
  return `import * as probe from "${modulePath}";\nexport default probe;\n`;
}

describe(
  "the lint rule that keeps each platform's implementation out of the other's build",
  { timeout: 60_000 },
  () => {
    it.each([
      ["../desktop/adapter", "src/platform/workspace/probe.ts"],
      ["./desktop/workspace/addresses", "src/platform/probe.ts"],
      ["../web/adapter", "src/platform/workspace/probe.ts"],
      ["./web/feed/feed", "src/platform/probe.ts"],
      ["./current.web", "src/platform/probe.ts"],
    ])(
      "refuses an import of %s in %s, which both builds carry",
      async (modulePath, filePath) => {
        expect(
          await objectingRules(importInPlatform(modulePath), filePath),
        ).toEqual(["no-restricted-imports"]);
      },
    );

    it.each([
      ["../../web/adapter", "src/platform/desktop/workspace/probe.ts"],
      ["../current.web", "src/platform/desktop/probe.ts"],
      ["./web/adapter", "src/platform/current.ts"],
      ["../../desktop/adapter", "src/platform/web/workspace/probe.ts"],
      ["./desktop/adapter", "src/platform/current.web.ts"],
    ])(
      "refuses an import of %s in %s, which is the other platform's",
      async (modulePath, filePath) => {
        expect(
          await objectingRules(importInPlatform(modulePath), filePath),
        ).toEqual(["no-restricted-imports"]);
      },
    );

    it.each([
      ["./desktop/adapter", "src/platform/current.ts"],
      ["./web/adapter", "src/platform/current.web.ts"],
      ["../adapter", "src/platform/desktop/workspace/probe.ts"],
      ["../adapter", "src/platform/web/workspace/probe.ts"],
      ["../workspace/routes", "src/platform/web/probe.ts"],
      ["./current", "src/platform/probe.ts"],
    ])("admits an import of %s in %s", async (modulePath, filePath) => {
      expect(
        await objectingRules(importInPlatform(modulePath), filePath),
      ).toEqual([]);
    });
  },
);

describe(
  "the lint rule that keeps the computer client behind a capability",
  { timeout: 60_000 },
  () => {
    it("refuses requireComputer outside src/platform", async () => {
      expect(
        await objectingRules(REQUIRE_COMPUTER, "src/models/probe.ts"),
      ).toEqual(["no-restricted-imports"]);
      expect(
        await objectingRules(REQUIRE_COMPUTER, "src/views/pages/probe.ts"),
      ).toEqual(["no-restricted-imports"]);
    });

    it("refuses a read of the adapter's computer client outside src/platform, however it is written", async () => {
      for (const code of COMPUTER_READS)
        expect(await objectingRules(code, "src/models/probe.ts")).toEqual([
          "no-restricted-syntax",
        ]);
    });

    it("admits the client taken behind the capability that hides its feature", async () => {
      expect(
        await objectingRules(
          TAKE_COMPUTER_BEHIND_A_CAPABILITY,
          "src/models/probe.ts",
        ),
      ).toEqual([]);
    });

    it("admits both in src/platform and in the tests", async () => {
      for (const filePath of [
        "src/platform/probe.ts",
        "src/models/probe.test.ts",
        "src/models/probe.testing.ts",
      ]) {
        expect(await objectingRules(REQUIRE_COMPUTER, filePath)).toEqual([]);
        for (const code of COMPUTER_READS)
          expect(await objectingRules(code, filePath)).toEqual([]);
      }
    });
  },
);

/** A field's attributes with `spellcheck` set to `value`, as the source writes it. */
function fieldWithSpellcheck(value: string): string {
  return `export const attrs = { name: "token", spellcheck: ${value} };\n`;
}

describe(
  "the lint rule that keeps a field's spellcheck a boolean",
  { timeout: 60_000 },
  () => {
    it.each(['"false"', "'false'", '"true"'])(
      "refuses spellcheck set with the text %s",
      async (value) => {
        expect(
          await objectingRules(
            fieldWithSpellcheck(value),
            "src/views/pages/probe.ts",
          ),
        ).toEqual(["no-restricted-syntax"]);
      },
    );

    it.each(["false", "true"])(
      "admits spellcheck set with the boolean %s",
      async (value) => {
        expect(
          await objectingRules(
            fieldWithSpellcheck(value),
            "src/views/pages/probe.ts",
          ),
        ).toEqual([]);
      },
    );
  },
);
