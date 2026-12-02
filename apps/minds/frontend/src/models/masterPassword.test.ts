import { describe, expect, it } from "vitest";
import type { Fetcher } from "../platform/result";
import {
  jsonResponse,
  platformOverFetch,
  settle,
  withoutComputer,
} from "../testing";
import {
  BackupsQuestionModel,
  MasterPasswordSectionModel,
  PASSWORDS_DIFFER_SENTENCE,
  masterPasswordReadError,
  newPasswordDraftProblem,
  removalBlockerLabel,
} from "./masterPassword";
import type { BackupsQuestionAnswer } from "./masterPassword";

const ACCOUNT_ID = "user-alice";
const BASE_PATH = `/ui/api/accounts/${ACCOUNT_ID}/master-password`;

/** A fetcher that records what it was sent and answers each request from `answer`. */
function recordingFetcher(
  answer: (path: string, method: string) => Response | Promise<Response>,
): {
  fetcher: Fetcher;
  sent: string[];
} {
  const sent: string[] = [];
  const fetcher: Fetcher = (path, init) => {
    const method = init?.method ?? "GET";
    sent.push(`${method} ${path}`);
    return Promise.resolve(answer(path, method));
  };
  return { fetcher, sent };
}

describe("a new master password typed twice", () => {
  it("is sent only when the two fields hold the same password, compared exactly as typed", () => {
    expect(
      newPasswordDraftProblem({
        password: "correct horse",
        confirmation: "correct horse",
      }),
    ).toBe("");
    expect(
      newPasswordDraftProblem({
        password: "correct horse",
        confirmation: "correct horse ",
      }),
    ).toBe(PASSWORDS_DIFFER_SENTENCE);
    expect(
      newPasswordDraftProblem({
        password: "Correct horse",
        confirmation: "correct horse",
      }),
    ).toBe(PASSWORDS_DIFFER_SENTENCE);
  });
});

describe("what stands in the way of a removal", () => {
  it("is named with what it is, and a destroyed workspace as one", () => {
    const blocker = { id: "x", name: "the name", isDestroyed: false };

    expect(removalBlockerLabel({ ...blocker, kind: "CONNECTION" })).toBe(
      "the name (cloud connection)",
    );
    expect(removalBlockerLabel({ ...blocker, kind: "WORKSPACE" })).toBe(
      "the name (workspace)",
    );
    expect(
      removalBlockerLabel({ ...blocker, kind: "WORKSPACE", isDestroyed: true }),
    ).toBe("the name (destroyed workspace, whose backups are still kept)");
    expect(removalBlockerLabel({ ...blocker, kind: "DOCUMENT" })).toBe(
      "the name (synced document)",
    );
  });
});

describe("a status that could not be read", () => {
  it("is said in our words, with what the platform said behind See details", () => {
    expect(
      masterPasswordReadError({ kind: "LOCKED", message: "Enter it first." }),
    ).toEqual({
      message:
        "Couldn't load your master password settings. Try again. If this persists, report a bug.",
      details: "Enter it first.",
    });
    expect(
      masterPasswordReadError({
        kind: "REQUEST_FAILED",
        message: "No signed-in account has that id",
        outcome: {
          status: 404,
          body: { error: "No signed-in account has that id" },
        },
      }).details,
    ).toBe(
      "No signed-in account has that id HTTP 404\nNo signed-in account has that id",
    );
  });
});

describe("the card's section model", () => {
  it("sends one unlock for a form submitted twice, and keeps the password while it is on its way", async () => {
    let release: (response: Response) => void = () => undefined;
    const { fetcher, sent } = recordingFetcher((path, method) =>
      method === "POST"
        ? new Promise<Response>((resolve) => {
            release = resolve;
          })
        : jsonResponse({
            state: path === BASE_PATH ? "LOCKED" : "SET",
            removal_blockers: [],
          }),
    );
    const section = new MasterPasswordSectionModel(
      ACCOUNT_ID,
      platformOverFetch(fetcher),
      () => undefined,
    );
    await section.read();
    section.unlockPassword = "correct horse";

    void section.unlock();
    void section.unlock();
    await settle();

    expect(sent.filter((request) => request.startsWith("POST"))).toEqual([
      `POST ${BASE_PATH}/unlock`,
    ]);
    expect(section.isBusy).toBe(true);
    expect(section.unlockPassword).toBe("correct horse");

    release(
      jsonResponse(
        {
          refusal: "WRONG_PASSWORD",
          error: "That is not it.",
          removal_blockers: [],
        },
        403,
      ),
    );
    await settle();

    expect(section.isBusy).toBe(false);
    expect(section.error).toBe("That is not it.");
    expect(section.unlockPassword).toBe("correct horse");
  });
});

describe("what the card's section model keeps of a password that was typed", () => {
  /** A backend whose account is in `state.current`, which refuses a set as already set. */
  function sectionOver(state: { current: string }): MasterPasswordSectionModel {
    const { fetcher } = recordingFetcher((_path, method) =>
      method === "POST"
        ? jsonResponse(
            { refusal: "ALREADY_SET", error: "It has one.", removal_blockers: [] },
            409,
          )
        : jsonResponse({ state: state.current, removal_blockers: [] }),
    );
    return new MasterPasswordSectionModel(
      ACCOUNT_ID,
      platformOverFetch(fetcher),
      () => undefined,
    );
  }

  it("holds none of it for the forms a refused set leads to, when the account turned out to have one", async () => {
    const state = { current: "NOT_SET" };
    const section = sectionOver(state);
    await section.read();
    section.draft = { password: "correct horse", confirmation: "correct horse" };
    // Another device set a master password since the card read the status.
    state.current = "LOCKED";

    await section.set();

    expect(section.status?.state).toBe("LOCKED");
    expect(section.error).toBe("It has one.");
    expect(section.draft).toEqual({ password: "", confirmation: "" });
  });

  it("keeps it when the refusal leaves the same form drawn", async () => {
    const state = { current: "NOT_SET" };
    const section = sectionOver(state);
    await section.read();
    section.draft = { password: "correct horse", confirmation: "correct horse" };

    await section.set();

    expect(section.draft).toEqual({
      password: "correct horse",
      confirmation: "correct horse",
    });
  });

  it("holds nothing typed or said before when the card is opened again", async () => {
    const state = { current: "LOCKED" };
    const section = sectionOver(state);
    await section.open();
    section.unlockPassword = "typed and never sent";
    section.error = "The sentence of an earlier refusal.";

    await section.open();

    expect(section.unlockPassword).toBe("");
    expect(section.error).toBe("");
  });
});

describe("what a refused removal named", () => {
  it("holds Remove while the card stays open, and no longer once it is opened again", async () => {
    const named = { kind: "CONNECTION", id: "conn-1", name: "team aws", is_destroyed: false };
    const { fetcher } = recordingFetcher((_path, method) =>
      method === "POST"
        ? jsonResponse(
            { refusal: "REMOVAL_BLOCKED", error: "It protects these.", removal_blockers: [named] },
            409,
          )
        : jsonResponse({ state: "SET", removal_blockers: [] }),
    );
    const section = new MasterPasswordSectionModel(
      ACCOUNT_ID,
      platformOverFetch(fetcher),
      () => undefined,
    );
    await section.open();

    await section.remove();

    expect(section.removalBlockers.map((blocker) => blocker.name)).toEqual(["team aws"]);

    await section.open();

    expect(section.removalBlockers).toEqual([]);
  });
});

describe("the question a create raises", () => {
  /** A question asked of the account, with what its callbacks were told. */
  function asked(fetcher: Fetcher, platformOf = platformOverFetch) {
    const answers: BackupsQuestionAnswer[] = [];
    const found: string[] = [];
    const question = new BackupsQuestionModel(
      platformOf(fetcher),
      () => undefined,
    );
    question.ask(
      ACCOUNT_ID,
      (answer) => answers.push(answer),
      () => found.push("set"),
    );
    return { question, answers, found };
  }

  it("tells whoever asked that the account already has a master password, and keeps asking", async () => {
    const { fetcher } = recordingFetcher(() =>
      jsonResponse(
        {
          refusal: "ALREADY_SET",
          error: "A master password was set on another device.",
          removal_blockers: [],
        },
        409,
      ),
    );
    const { question, answers, found } = asked(fetcher);
    question.draft = {
      password: "correct horse",
      confirmation: "correct horse",
    };

    await question.setPassword();

    expect(found).toEqual(["set"]);
    expect(answers).toEqual([]);
    expect(question.isAsking).toBe(true);
    expect(question.error).toBe("A master password was set on another device.");
  });

  it("answers nobody when it is put away, and holds nothing of what was typed", () => {
    const { fetcher, sent } = recordingFetcher(() => jsonResponse({}));
    const { question, answers } = asked(fetcher);
    question.draft = {
      password: "correct horse",
      confirmation: "correct horse",
    };

    question.cancel();

    expect(question.isAsking).toBe(false);
    expect(question.draft).toEqual({ password: "", confirmation: "" });
    expect(answers).toEqual([]);
    expect(sent).toEqual([]);
  });

  it("asks for a restart when Not now is refused for this window's lapsed login", async () => {
    const { fetcher } = recordingFetcher(() =>
      jsonResponse({ error: "Not authenticated" }, 401),
    );
    const { question, answers } = asked(fetcher);

    await question.decline();

    expect(question.error).toBe(
      "Imbue Studio needs to restart to reconnect this window.",
    );
    expect(answers).toEqual([]);
    expect(question.isAsking).toBe(true);
  });

  it("records nothing, and says so, on a platform with no computer to record Not now on", async () => {
    const { fetcher, sent } = recordingFetcher(() => jsonResponse({}));
    const { question, answers } = asked(fetcher, (inner) =>
      withoutComputer(platformOverFetch(inner)),
    );

    await question.decline();

    expect(sent).toEqual([]);
    expect(answers).toEqual([]);
    expect(question.error).toBe(
      "Couldn't save your answer. Try again. If this persists, report a bug.",
    );
  });
});
