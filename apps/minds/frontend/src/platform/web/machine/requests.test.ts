// The web's requests group over reads whose answers the test lands in the
// order it chooses.

import { describe, expect, it } from "vitest";
import type { MachineRequestsAnswer } from "../../machine/operations";
import { machineRequest } from "../../machine/fixtures.testing";
import type { ClientResult } from "../../result";
import { createPendingRequestsBook, createWebRequests } from "./requests";

describe("the web's reads of one machine's requests", () => {
  it("keep the answer of the read that began last, whichever lands last", async () => {
    const book = createPendingRequestsBook();
    const landings: ((answer: MachineRequestsAnswer) => void)[] = [];
    const requests = createWebRequests({
      kept: {
        listKept: () =>
          new Promise<ClientResult<MachineRequestsAnswer>>((resolve) => {
            landings.push((body) => resolve({ ok: true, status: 200, body }));
          }),
        resolveKept: () => Promise.reject(new Error("no verdict is sent")),
        grantKeptLimited: () => Promise.reject(new Error("no verdict is sent")),
      },
      book,
      workspaceOf: () => ({ name: "Alpha", accent: "#0b292b" }),
    });
    const earlier = requests.listKept("agent-alpha");
    const later = requests.listKept("agent-alpha");

    // The later read lands first, with a request filed after the earlier
    // one was answered on the machine.
    landings[1]({
      pending: [
        machineRequest({ request_id: "req-old" }),
        machineRequest({ request_id: "req-new" }),
      ],
      resolved: [],
    });
    await later;
    landings[0]({
      pending: [machineRequest({ request_id: "req-old" })],
      resolved: [],
    });
    const earlierAnswer = await earlier;

    expect(
      book
        .pending()
        .map((held) => held.request.request_id)
        .sort(),
    ).toEqual(["req-new", "req-old"]);
    // Its own caller is still answered what the machine answered it.
    expect(earlierAnswer).toMatchObject({
      ok: true,
      body: { pending: [{ request_id: "req-old" }] },
    });
  });
});
