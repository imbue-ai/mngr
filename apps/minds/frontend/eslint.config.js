import eslint from "@eslint/js";
import tseslint from "typescript-eslint";
import backendRoutePrefixes from "./backend-route-prefixes.json" with { type: "json" };

// Only src/platform reaches a server. Everything else calls a client, so no
// other module may send a request itself or name one of the backend's routes
// (specs/web-desktop-consolidation/phase_3_front_end_seam.md, section 4.9).
// backend-route-prefixes.json lists the prefixes of the backend's routes that
// answer something other than the page; a backend test holds it to the routes
// the backend registers.
const escapedPrefixes = backendRoutePrefixes
  .map((prefix) => prefix.replace(/[.*+?^${}()|[\]\\/]/g, "\\$&"))
  .join("|");
const ROUTE_NAME_MESSAGE =
  "Only src/platform names a backend route. Call a client method instead (src/platform/adapter.ts).";
const REQUEST_MESSAGE =
  "Only src/platform sends a request. Call a client method instead (src/platform/adapter.ts).";
// A platform may have no computer of the user's behind it, so nothing outside
// src/platform may assume the computer client: it is taken behind the
// capability that hides the feature that needs it
// (specs/web-desktop-consolidation/phase_5_web_build.md, section 4.4).
const COMPUTER_MESSAGE =
  "Only src/platform and the tests assume a computer client. Take it behind the capability that hides the feature, with computerFor or askComputer (src/platform/adapter.ts).";
// Mithril assigns `spellcheck` to the element's property, which is a boolean:
// any text given for it, "false" included, turns the browser's spellcheck on.
const SPELLCHECK_MESSAGE =
  'Set spellcheck with the boolean false or true. The text "false" turns spellcheck on.';
// The platform is chosen when the front end is built: the web build takes
// `current.web` where the desktop's takes `current`, and nothing else names an
// implementation. So that neither build carries the other's, what both builds
// share imports neither implementation, and each implementation keeps to
// itself (specs/web-desktop-consolidation/phase_5_web_build.md, section 4.2).
const DESKTOP_IMPLEMENTATION = {
  group: ["**/desktop/**"],
  message:
    "Only src/platform/desktop, src/platform/current.ts and the tests import the desktop's implementation: anything else would carry it into the web build.",
};
const WEB_IMPLEMENTATION = {
  group: ["**/web/**", "**/current.web"],
  message:
    "Only src/platform/web, src/platform/current.web.ts and the tests import the web's implementation: anything else would carry it into the desktop's build.",
};
const PLATFORM_TEST_FILES = ["src/**/*.test.ts", "src/**/*.testing.ts"];

export default tseslint.config(
  eslint.configs.recommended,
  ...tseslint.configs.recommended,
  {
    ignores: ["dist/", "src/generated/"],
  },
  {
    // Allow the conventional `_`-prefixed unused args/vars -- these are
    // intentionally kept as signature placeholders.
    rules: {
      "@typescript-eslint/no-unused-vars": [
        "error",
        {
          argsIgnorePattern: "^_",
          varsIgnorePattern: "^_",
          caughtErrorsIgnorePattern: "^_",
          destructuredArrayIgnorePattern: "^_",
        },
      ],
    },
  },
  {
    files: ["src/platform/**/*.ts"],
    ignores: [
      "src/platform/desktop/**",
      "src/platform/web/**",
      "src/platform/current.ts",
      "src/platform/current.web.ts",
      "src/platform/prototype/**",
      "src/platform/current.prototype.ts",
      ...PLATFORM_TEST_FILES,
    ],
    rules: {
      "no-restricted-imports": [
        "error",
        { patterns: [DESKTOP_IMPLEMENTATION, WEB_IMPLEMENTATION] },
      ],
    },
  },
  {
    // The prototype is the desktop's adapter over a fake backend.
    files: [
      "src/platform/desktop/**/*.ts",
      "src/platform/current.ts",
      "src/platform/prototype/**/*.ts",
      "src/platform/current.prototype.ts",
    ],
    ignores: PLATFORM_TEST_FILES,
    rules: {
      "no-restricted-imports": ["error", { patterns: [WEB_IMPLEMENTATION] }],
    },
  },
  {
    files: ["src/platform/web/**/*.ts", "src/platform/current.web.ts"],
    ignores: PLATFORM_TEST_FILES,
    rules: {
      "no-restricted-imports": [
        "error",
        { patterns: [DESKTOP_IMPLEMENTATION] },
      ],
    },
  },
  {
    files: ["src/**/*.ts"],
    ignores: [
      "src/platform/**",
      "src/**/*.test.ts",
      "src/**/*.testing.ts",
      "src/testing.ts",
    ],
    rules: {
      "no-restricted-globals": [
        "error",
        { name: "fetch", message: REQUEST_MESSAGE },
        { name: "EventSource", message: REQUEST_MESSAGE },
        { name: "WebSocket", message: REQUEST_MESSAGE },
      ],
      "no-restricted-properties": [
        "error",
        { object: "window", property: "fetch", message: REQUEST_MESSAGE },
        { object: "globalThis", property: "fetch", message: REQUEST_MESSAGE },
        {
          object: "navigator",
          property: "sendBeacon",
          message: REQUEST_MESSAGE,
        },
      ],
      // A platform's own implementation is reached through the adapter.
      "no-restricted-imports": [
        "error",
        {
          patterns: [
            {
              group: ["**/platform/desktop/**"],
              message:
                "Only src/platform and the tests reach the desktop's implementation. Take what you need from the adapter (src/platform/adapter.ts).",
            },
            {
              // `current.web` is the web build's adapter, which the build
              // puts in the place of `current`: importing it by name would
              // carry the web's implementation into the desktop's bundle.
              group: ["**/platform/web/**", "**/platform/current.web"],
              message:
                "Only src/platform and the tests reach the web's implementation. Take what you need from the adapter (src/platform/adapter.ts).",
            },
            {
              group: ["**/platform/adapter"],
              importNames: ["requireComputer"],
              message: COMPUTER_MESSAGE,
            },
          ],
        },
      ],
      "no-restricted-syntax": [
        "error",
        {
          selector: `Literal[value=/^(${escapedPrefixes})/]`,
          message: ROUTE_NAME_MESSAGE,
        },
        {
          selector: `TemplateElement[value.raw=/^(${escapedPrefixes})/]`,
          message: ROUTE_NAME_MESSAGE,
        },
        {
          selector:
            "MemberExpression[computed=false][property.name='computer']",
          message: COMPUTER_MESSAGE,
        },
        {
          selector:
            "MemberExpression[computed=true][property.value='computer']",
          message: COMPUTER_MESSAGE,
        },
        {
          selector:
            "ObjectPattern > Property[computed=false][key.name='computer']",
          message: COMPUTER_MESSAGE,
        },
        {
          selector:
            "Property[computed=false][key.name='spellcheck'] > Literal.value[raw=/^[\"']/]",
          message: SPELLCHECK_MESSAGE,
        },
      ],
    },
  },
);
