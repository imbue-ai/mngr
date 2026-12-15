// The web's name and host name for a new workspace against host-name-cases.json, the
// cases the desktop's backend runs through its own naming
// (imbue/minds/desktop_client/host_name_cases_test.py). The file is read as
// it is, with nothing here naming a case, so a case added for the other
// maker runs here unchanged.

import { describe, expect, it } from "vitest";
import casesDocument from "../../../../host-name-cases.json";
import {
  createNameOf,
  HOST_NAME_SLUG_MAX_LENGTH,
  ownerFirstNameOf,
} from "./duplicateName";
import { sentenceOf } from "./failures";

interface HostNameCase {
  name: string;
  typed: string;
  owner?: { display_name: string | null; email: string };
  host_names_in_use: string[];
  display_names_in_use?: string[];
  host_name: string | null;
  refusal: string | null;
  workspace_name?: string;
}

interface HostNameOutcome {
  host_name: string | null;
  refusal: string | null;
  workspace_name?: string | null;
}

const CASES = casesDocument.cases as HostNameCase[];

/** What a create makes of the case's name, in the shape of the outcome the
 * case expects: its `workspace_name` only when the case has one. */
function outcomeOf(testCase: HostNameCase): HostNameOutcome {
  const chosen = createNameOf(
    testCase.typed,
    {
      displayNames: new Set(
        (testCase.display_names_in_use ?? []).map((name) =>
          name.trim().toLowerCase(),
        ),
      ),
      hostNames: new Set(testCase.host_names_in_use),
    },
    "host_name",
    testCase.owner === undefined
      ? null
      : ownerFirstNameOf(testCase.owner.display_name, testCase.owner.email),
  );
  const outcome: HostNameOutcome = chosen.ok
    ? { host_name: chosen.hostName, refusal: null, workspace_name: chosen.name }
    : {
        host_name: null,
        refusal: sentenceOf(chosen.refusal, ""),
        workspace_name: null,
      };
  if (testCase.workspace_name === undefined) delete outcome.workspace_name;
  return outcome;
}

function expectedOf(testCase: HostNameCase): HostNameOutcome {
  return testCase.workspace_name === undefined
    ? { host_name: testCase.host_name, refusal: testCase.refusal }
    : {
        host_name: testCase.host_name,
        refusal: testCase.refusal,
        workspace_name: testCase.workspace_name,
      };
}

describe("the shared cases of a new workspace's host name", () => {
  it("were written for the cap this build cuts a host name at", () => {
    expect(casesDocument.slug_max_length).toBe(HOST_NAME_SLUG_MAX_LENGTH);
  });

  it("hold a name cut at the cap, a name that is refused, and a name left empty", () => {
    expect(
      CASES.some(
        (testCase) =>
          testCase.typed.length > HOST_NAME_SLUG_MAX_LENGTH &&
          testCase.host_name?.length === HOST_NAME_SLUG_MAX_LENGTH,
      ),
    ).toBe(true);
    expect(CASES.some((testCase) => testCase.refusal !== null)).toBe(true);
    expect(CASES.some((testCase) => testCase.typed === "")).toBe(true);
  });

  it.each(CASES.map((testCase) => [testCase.name, testCase] as const))(
    "%s",
    (_name, testCase) => {
      expect(outcomeOf(testCase)).toEqual(expectedOf(testCase));
    },
  );
});
