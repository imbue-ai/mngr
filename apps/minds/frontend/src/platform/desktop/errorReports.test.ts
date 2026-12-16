// The desktop's answers about a report, over a backend the test answers for.

import { describe, expect, it } from "vitest";
import type { RequestResult } from "../result";
import { createDesktopErrorReports } from "./errorReports";
import { desktopTransportOverJson } from "./transport";

const ANSWER = {
  is_enabled: true,
  dsn: "https://key@ingest.example/9",
  environment: "staging",
  release: "0.10.8",
  git_sha: "0123abc",
  anonymous_user_id: "ef".repeat(16),
};

function reportsOver(answer: () => RequestResult) {
  const sent: { path: string; init?: RequestInit }[] = [];
  const reports = createDesktopErrorReports(
    desktopTransportOverJson(async (path, init) => {
      sent.push({ path, init });
      return answer();
    }),
  );
  return { reports, sent };
}

function answering(body: unknown): () => RequestResult {
  return () => ({ ok: true, status: 200, body });
}

describe("createDesktopErrorReports", () => {
  it("sends a report where the backend says, marked as the backend says", async () => {
    const { reports, sent } = reportsOver(answering(ANSWER));

    expect(await reports.ask()).toEqual({
      kind: "SEND",
      destination: {
        dsn: ANSWER.dsn,
        environment: "staging",
        release: "0.10.8",
        client: "desktop",
        userId: ANSWER.anonymous_user_id,
        tags: { git_sha: "0123abc" },
      },
    });
    expect(sent).toEqual([
      {
        path: "/ui/api/error-reporting",
        init: { credentials: "same-origin", cache: "no-store" },
      },
    ]);
  });

  it("asks the backend for every report, so a change of the install's setting holds at the next one", async () => {
    let isEnabled = true;
    const { reports, sent } = reportsOver(() =>
      answering({ ...ANSWER, is_enabled: isEnabled })(),
    );

    expect(await reports.ask()).toMatchObject({ kind: "SEND" });
    isEnabled = false;
    expect(await reports.ask()).toEqual({ kind: "DROP" });
    isEnabled = true;
    expect(await reports.ask()).toMatchObject({ kind: "SEND" });
    expect(sent).toHaveLength(3);
  });

  it("drops a report for an install with no project to report to", async () => {
    for (const dsn of [null, ""]) {
      const { reports } = reportsOver(answering({ ...ANSWER, dsn }));
      expect(await reports.ask()).toEqual({ kind: "DROP" });
    }
  });

  it("leaves the commit out of a report the backend names none for", async () => {
    const { reports } = reportsOver(answering({ ...ANSWER, git_sha: "" }));

    expect(await reports.ask()).toMatchObject({ destination: { tags: {} } });
  });

  it("cannot say while the backend does not answer, or refuses", async () => {
    for (const status of [0, 401, 503]) {
      const { reports } = reportsOver(() => ({
        ok: false,
        status,
        body: null,
      }));
      expect(await reports.ask()).toEqual({ kind: "UNKNOWN" });
    }
  });

  it("cannot say for an answer it cannot read", async () => {
    const unreadable: unknown[] = [
      null,
      "enabled",
      { ...ANSWER, is_enabled: "yes" },
      { ...ANSWER, environment: 3 },
      { ...ANSWER, release: undefined },
      { ...ANSWER, anonymous_user_id: "" },
    ];
    for (const body of unreadable) {
      const { reports } = reportsOver(answering(body));
      expect(await reports.ask()).toEqual({ kind: "UNKNOWN" });
    }
  });

  it("has no probe", () => {
    expect(reportsOver(answering(ANSWER)).reports.probeMarker()).toBeNull();
  });
});
