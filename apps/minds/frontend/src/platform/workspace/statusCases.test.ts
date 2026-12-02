// The front end's reading of a workspace's status against
// workspace-status-cases.json, the cases the desktop's backend runs through
// its own reader (imbue/minds/desktop_client/workspace_status_cases_test.py).
// The file is read as it is, with nothing here naming a case, so a case
// added for the other reader runs here unchanged.

import { describe, expect, it } from "vitest";
import casesDocument from "../../../workspace-status-cases.json";
import {
  SUPPORTED_WORKSPACE_COMPATIBILITY,
  WORKSPACE_STATUS_PATH,
  WORKSPACE_STATUS_SCHEMA,
  createWorkspaceRoutes,
} from "./routes";
import type { WorkspaceStatusRead } from "./routes";

interface StatusAnswer {
  status: number;
  body: string;
}

interface StatusStep {
  answer: StatusAnswer | null;
  reading: Record<string, unknown>;
}

interface StatusCase {
  name: string;
  steps: StatusStep[];
}

const WORKSPACE = "agent-" + "c".repeat(32);

/** A reading in the shape of a case's `reading`. */
function readingOf(read: WorkspaceStatusRead): Record<string, unknown> {
  if (read.isTooNew) return { kind: "TOO_NEW" };
  if (read.reach === "NOT_REACHED") return { kind: "NOT_REACHED" };
  if (read.status === null) return { kind: "OLDER_TEMPLATE" };
  const initialData = read.status.initialData;
  return {
    kind: "SERVED",
    template_ref: read.status.templateRef,
    operations: [...read.status.operations].sort(),
    compatibility: read.status.compatibility,
    initial_data:
      initialData === null
        ? null
        : {
            state: initialData.state,
            detail: initialData.detail,
            applied_at: initialData.appliedAt,
          },
  };
}

/** The reading after each of the case's answers, each read made afresh. */
async function readingsOf(
  testCase: StatusCase,
): Promise<Record<string, unknown>[]> {
  const answers = testCase.steps.map((step) => step.answer);
  const asked: string[] = [];
  const routes = createWorkspaceRoutes(
    () => async (path) => {
      asked.push(path);
      const answer = answers.shift();
      if (answer === undefined) throw new Error("the case has no such answer");
      if (answer === null) throw new Error("no answer came");
      // A status without a body cannot be given one, and a redirect is built
      // as any other answer: nothing here follows it.
      return {
        status: answer.status,
        text: async () => answer.body,
      } as Response;
    },
    () => null,
    "UPDATE_APP",
  );
  const readings: Record<string, unknown>[] = [];
  for (const _ of testCase.steps)
    readings.push(
      readingOf(await routes.status(WORKSPACE, { isFresh: true })),
    );
  expect(asked).toEqual(testCase.steps.map(() => WORKSPACE_STATUS_PATH));
  return readings;
}

describe("the shared cases of a workspace's status", () => {
  it("were written for the schema and the number this build knows", () => {
    expect(casesDocument.status_schema).toBe(WORKSPACE_STATUS_SCHEMA);
    expect(casesDocument.supported_compatibility).toBe(
      SUPPORTED_WORKSPACE_COMPATIBILITY,
    );
  });

  it("cover every kind of reading", () => {
    const kinds = new Set(
      (casesDocument.cases as StatusCase[]).flatMap((testCase) =>
        testCase.steps.map((step) => step.reading.kind),
      ),
    );
    expect([...kinds].sort()).toEqual([
      "NOT_REACHED",
      "OLDER_TEMPLATE",
      "SERVED",
      "TOO_NEW",
    ]);
  });

  it.each(
    (casesDocument.cases as StatusCase[]).map(
      (testCase) => [testCase.name, testCase] as const,
    ),
  )("%s", async (_name, testCase) => {
    expect(await readingsOf(testCase)).toEqual(
      testCase.steps.map((step) => step.reading),
    );
  });
});
