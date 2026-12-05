import { describe, expect, it } from "vitest";
import { DEVICE_ACCOUNT_ID } from "../platform/deviceAccount";
import type { OwnProfile } from "../platform/account/profile";
import type { SentLine } from "../testing";
import {
  accountEntry,
  answeringInTurn,
  connectorPassthroughUrl,
  forwardedResponse,
  jsonResponse,
  ownProfile,
  platformOverConnector,
  settle,
} from "../testing";
import { AccountProfileModel } from "./accountProfile";

const ALICE = accountEntry({ display_name: "Alice", profile_picture_url: "" });
const PROFILE_URL = connectorPassthroughUrl(ALICE.user_id, "/accounts/api/profile");
const PICTURE_URL = connectorPassthroughUrl(ALICE.user_id, "/accounts/api/profile/picture");
const PICTURE = new Blob([new Uint8Array([0xff, 0xd8])], { type: "image/jpeg" });
const NEW_PICTURE_URL = "https://pictures.example/alice-0a1b.jpg";

function record(overrides: Partial<OwnProfile> = {}): OwnProfile {
  return ownProfile({ display_name: "Alice", ...overrides });
}

/** The model of `accountId`'s block over a desktop whose connector answers each change from `answer` (the
 * backend's identity refresh always lands), with what the connector was sent and how often the page was redrawn. */
function profileOver(answer: () => Response | Promise<Response>, accountId = ALICE.user_id) {
  const redraws = { count: 0 };
  const { platform, sentToConnector: sent } = platformOverConnector(answer);
  const profile = new AccountProfileModel(accountId, platform, () => {
    redraws.count += 1;
  });
  return { profile, sent, redraws };
}

function jsonOf(sent: SentLine): unknown {
  return JSON.parse(String(sent.body));
}

describe("what the profile block shows", () => {
  it("is the account's name and picture as the store holds them, and nothing for an account with neither", () => {
    const { profile } = profileOver(() => forwardedResponse(record()));

    expect(profile.shown({ display_name: "Alice", profile_picture_url: NEW_PICTURE_URL })).toEqual({
      displayName: "Alice",
      pictureUrl: NEW_PICTURE_URL,
    });
    expect(profile.shown({})).toEqual({ displayName: "", pictureUrl: "" });
  });

  it("holds the saved name in the field, and is unchanged, until something is typed", () => {
    const { profile } = profileOver(() => forwardedResponse(record()));

    expect(profile.nameFieldValue(ALICE)).toBe("Alice");
    expect(profile.isNameChanged(ALICE)).toBe(false);

    profile.nameDraft = "Alice Liddell";
    expect(profile.nameFieldValue(ALICE)).toBe("Alice Liddell");
    expect(profile.isNameChanged(ALICE)).toBe(true);
  });

  it("counts a field that differs from the saved name only by the space around it as unchanged", () => {
    const { profile } = profileOver(() => forwardedResponse(record()));

    profile.nameDraft = "  Alice ";
    // The field still holds what was typed.
    expect(profile.nameFieldValue(ALICE)).toBe("  Alice ");
    expect(profile.isNameChanged(ALICE)).toBe(false);

    // An emptied field is a change for an account with a name, and none for an account without one.
    profile.nameDraft = "";
    expect(profile.isNameChanged(ALICE)).toBe(true);
    expect(profile.isNameChanged(accountEntry())).toBe(false);
  });
});

describe("a profile change that was saved", () => {
  it("sends the trimmed name, shows the record the connector answered at once, and empties the draft", async () => {
    const { profile, sent } = profileOver(() => forwardedResponse(record({ display_name: "Alice Liddell" })));
    profile.nameDraft = " Alice Liddell ";

    await profile.saveName(ALICE);

    expect(sent.map((request) => request.line)).toEqual([`PUT ${PROFILE_URL}`]);
    expect(jsonOf(sent[0])).toEqual({ display_name: "Alice Liddell" });
    // The store still holds the old name: the accounts frame has not followed yet.
    expect(profile.shown(ALICE).displayName).toBe("Alice Liddell");
    expect(profile.nameDraft).toBeNull();
    expect(profile.nameFieldValue(ALICE)).toBe("Alice Liddell");
    expect(profile.isNameChanged(ALICE)).toBe(false);
    expect(profile.busy).toBeNull();
    expect(profile.failure).toBeNull();
    expect(profile.retry).toBeNull();
  });

  it("clears the name by sending null for a field that was emptied", async () => {
    const { profile, sent } = profileOver(() => forwardedResponse(record({ display_name: null })));
    profile.nameDraft = "   ";

    await profile.saveName(ALICE);

    expect(jsonOf(sent[0])).toEqual({ display_name: null });
    expect(profile.shown(ALICE).displayName).toBe("");
  });

  it("sends nothing for a name that is not changed", async () => {
    const { profile, sent } = profileOver(() => forwardedResponse(record()));

    await profile.saveName(ALICE);
    profile.nameDraft = "Alice";
    await profile.saveName(ALICE);

    expect(sent).toEqual([]);
  });

  it("shows the answered record until the store's own values move on, and then the store's", async () => {
    const { profile } = profileOver(() => forwardedResponse(record({ display_name: "Alice Liddell" })));
    profile.nameDraft = "Alice Liddell";
    await profile.saveName(ALICE);
    expect(profile.shown(ALICE).displayName).toBe("Alice Liddell");

    // The accounts frame follows, with a name another device saved since.
    const moved = { ...ALICE, display_name: "Alice L." };
    expect(profile.shown(moved).displayName).toBe("Alice L.");
    // And the answer does not come back if the store ever holds the old values again.
    expect(profile.shown(ALICE).displayName).toBe("Alice");
  });

  it("sends a new picture's bytes and shows the address the connector answered for it", async () => {
    const { profile, sent } = profileOver(() => forwardedResponse(record({ profile_picture_url: NEW_PICTURE_URL })));

    await profile.setPicture(ALICE, PICTURE);

    expect(sent.map((request) => request.line)).toEqual([`PUT ${PICTURE_URL}`]);
    expect(sent[0].body).toBe(PICTURE);
    expect(profile.shown(ALICE)).toEqual({ displayName: "Alice", pictureUrl: NEW_PICTURE_URL });
  });

  it("removes the picture and shows the monogram's turn at once", async () => {
    const withPicture = { ...ALICE, profile_picture_url: NEW_PICTURE_URL };
    const { profile, sent } = profileOver(() => forwardedResponse(record({ profile_picture_url: null })));

    await profile.removePicture(withPicture);

    expect(sent.map((request) => request.line)).toEqual([`DELETE ${PICTURE_URL}`]);
    expect(profile.shown(withPicture).pictureUrl).toBe("");
  });

  it("keeps a name being typed while a picture is saved", async () => {
    const { profile } = profileOver(() => forwardedResponse(record({ profile_picture_url: NEW_PICTURE_URL })));
    profile.nameDraft = "Alice Lid";

    await profile.setPicture(ALICE, PICTURE);

    expect(profile.nameDraft).toBe("Alice Lid");
  });
});

describe("a profile change in flight", () => {
  it("names which change is busy, and ignores a second change until it has ended", async () => {
    let release: (response: Response) => void = () => undefined;
    const { profile, sent, redraws } = profileOver(
      () =>
        new Promise<Response>((resolve) => {
          release = resolve;
        }),
    );
    profile.nameDraft = "Alice Liddell";

    const saving = profile.saveName(ALICE);
    await settle();

    expect(profile.busy).toBe("NAME");
    expect(redraws.count).toBeGreaterThan(0);
    await profile.setPicture(ALICE, PICTURE);
    await profile.removePicture(ALICE);
    await profile.saveName(ALICE);
    expect(sent.map((request) => request.line)).toEqual([`PUT ${PROFILE_URL}`]);
    expect(profile.busy).toBe("NAME");
    // The change that was ignored neither failed nor emptied the field.
    expect(profile.failure).toBeNull();
    expect(profile.nameDraft).toBe("Alice Liddell");

    release(forwardedResponse(record({ display_name: "Alice Liddell" })));
    await saving;

    expect(profile.busy).toBeNull();
    expect(profile.shown(ALICE).displayName).toBe("Alice Liddell");
  });

  it.each([
    ["PICTURE", (profile: AccountProfileModel) => profile.setPicture(ALICE, PICTURE)],
    ["REMOVE_PICTURE", (profile: AccountProfileModel) => profile.removePicture(ALICE)],
  ] as const)("is %s while that request is on its way", async (change, start) => {
    const { profile } = profileOver(() => new Promise<Response>(() => undefined));

    void start(profile);
    await settle();

    expect(profile.busy).toBe(change);
  });
});

describe("a profile change that was not made", () => {
  const TOO_LONG = "Display name must be at most 80 characters";

  it("shows the connector's own sentence for a name or a picture it refused, with nothing to try again", async () => {
    const { profile } = profileOver(() => forwardedResponse({ detail: TOO_LONG }, 400));
    profile.nameDraft = "x".repeat(81);

    await profile.saveName(ALICE);

    expect(profile.failure).toMatchObject({ change: "NAME", kind: "REFUSED", error: { message: TOO_LONG } });
    expect(profile.failure?.error.details).toContain("HTTP 400");
    expect(profile.retry).toBeNull();
    // What was typed is kept, to be corrected, and nothing but the store's name is shown as saved.
    expect(profile.nameDraft).toBe("x".repeat(81));
    expect(profile.shown(ALICE).displayName).toBe("Alice");
    expect(profile.busy).toBeNull();

    // The connector refuses a picture with a code beside its sentence, where it refuses a name with the sentence alone.
    const tooLarge = "profile picture must be at most 262144 bytes, got 300000";
    const picture = profileOver(() =>
      forwardedResponse({ detail: { code: "invalid_profile_picture", message: tooLarge } }, 400),
    );
    await picture.profile.setPicture(ALICE, PICTURE);
    expect(picture.profile.failure).toMatchObject({
      change: "PICTURE",
      kind: "REFUSED",
      error: { message: tooLarge },
    });
    expect(picture.profile.retry).toBeNull();
  });

  it("does not take a 400 that names no reason, or one of the backend's own, for the connector's refusal", async () => {
    const unexplained = profileOver(() => forwardedResponse({}, 400));
    unexplained.profile.nameDraft = "Alice Liddell";
    await unexplained.profile.saveName(ALICE);
    expect(unexplained.profile.failure?.kind).toBe("FAILED");

    const backends = profileOver(() => jsonResponse({ error: "The pass-through could not read the request." }, 400));
    backends.profile.nameDraft = "Alice Liddell";
    await backends.profile.saveName(ALICE);
    expect(backends.profile.failure?.kind).toBe("FAILED");
    expect(backends.profile.failure?.error.message).toBe(
      "Couldn't save your name. Try again. If this persists, report a bug.",
    );
  });

  it.each([401, 403])("says the account's sign-in has expired when the connector answers %i", async (status) => {
    const { profile } = profileOver(() => forwardedResponse({ detail: "unauthorised" }, status));
    profile.nameDraft = "Alice Liddell";

    await profile.saveName(ALICE);

    expect(profile.failure).toMatchObject({
      change: "NAME",
      kind: "SESSION_REJECTED",
      error: { message: "Your Imbue Cloud sign-in has expired. *Sign in again*, then try again." },
    });
    expect(profile.retry).not.toBeNull();
  });

  it("asks for a restart when it is this window's own login with the app that lapsed", async () => {
    // A 401 the pass-through itself answers, which carries no mark of the connector's.
    const { profile } = profileOver(() => jsonResponse({ error: "Not authenticated" }, 401));

    await profile.setPicture(ALICE, PICTURE);

    expect(profile.failure).toMatchObject({
      change: "PICTURE",
      kind: "WINDOW_LOGIN_LAPSED",
      error: { message: "Imbue Studio needs to restart to reconnect this window." },
    });
    expect(profile.failure?.error.details).toContain("HTTP 401");
  });

  it("says to update Imbue Studio when the connector no longer serves this version", async () => {
    const { profile } = profileOver(() => forwardedResponse({ detail: "Upgrade required" }, 426));

    await profile.removePicture(ALICE);

    expect(profile.failure).toMatchObject({
      change: "REMOVE_PICTURE",
      kind: "CLIENT_TOO_OLD",
      error: { message: "This version of Imbue Studio is too old to change your profile. *Update Imbue Studio.*" },
    });
  });

  it("answers an account with no session with the connector as not signed in, having sent nothing", async () => {
    const { profile, sent } = profileOver(() => forwardedResponse(record()), DEVICE_ACCOUNT_ID);
    const local = accountEntry({ user_id: DEVICE_ACCOUNT_ID, email: "" });
    profile.nameDraft = "Local";

    await profile.saveName(local);

    expect(sent).toEqual([]);
    expect(profile.failure?.kind).toBe("NOT_SIGNED_IN");
    expect(profile.failure?.error.message).toBe("Couldn't save your name. Try again. If this persists, report a bug.");
  });

  it.each([
    ["NAME", "Couldn't save your name", (profile: AccountProfileModel) => profile.saveName(ALICE)],
    ["PICTURE", "Couldn't update your photo", (profile: AccountProfileModel) => profile.setPicture(ALICE, PICTURE)],
    [
      "REMOVE_PICTURE",
      "Couldn't remove your photo",
      (profile: AccountProfileModel) => profile.removePicture(ALICE),
    ],
  ] as const)("names the %s change that failed for any other answer, with the response behind See details", async (change, whatFailed, start) => {
    const { profile } = profileOver(() => forwardedResponse({ detail: "Imbue Cloud is not answering" }, 502));
    profile.nameDraft = "Alice Liddell";

    await start(profile);

    expect(profile.failure).toMatchObject({
      change,
      kind: "FAILED",
      error: { message: `${whatFailed}. Try again. If this persists, report a bug.` },
    });
    expect(profile.failure?.error.details).toContain("HTTP 502");
    expect(profile.failure?.error.details).toContain("Imbue Cloud is not answering");
    expect(profile.retry).not.toBeNull();
  });

  it("names the change that failed when no answer came at all", async () => {
    const { profile } = profileOver(() => Promise.reject(new TypeError("Failed to fetch")));

    await profile.setPicture(ALICE, PICTURE);

    expect(profile.failure?.kind).toBe("FAILED");
    expect(profile.failure?.error.message).toBe(
      "Couldn't update your photo. Try again. If this persists, report a bug.",
    );
    expect(profile.retry).not.toBeNull();
  });

  it("repeats the same change from Try again, and clears the failure once it lands", async () => {
    const { profile, sent } = profileOver(
      answeringInTurn(
        () => forwardedResponse({ detail: "Imbue Cloud is not answering" }, 502),
        () => forwardedResponse(record({ display_name: "Alice Liddell" })),
      ),
    );
    profile.nameDraft = "Alice Liddell";
    await profile.saveName(ALICE);
    expect(profile.failure?.kind).toBe("FAILED");
    expect(profile.nameDraft).toBe("Alice Liddell");

    profile.retry?.();
    await settle();

    expect(sent.map((request) => request.line)).toEqual([`PUT ${PROFILE_URL}`, `PUT ${PROFILE_URL}`]);
    expect(sent.map(jsonOf)).toEqual([{ display_name: "Alice Liddell" }, { display_name: "Alice Liddell" }]);
    expect(profile.failure).toBeNull();
    expect(profile.retry).toBeNull();
    expect(profile.shown(ALICE).displayName).toBe("Alice Liddell");
    expect(profile.nameDraft).toBeNull();
  });

  it("sends the same picture again from Try again", async () => {
    const { profile, sent } = profileOver(
      answeringInTurn(
        () => forwardedResponse({ detail: "Imbue Cloud is not answering" }, 502),
        () => forwardedResponse(record({ profile_picture_url: NEW_PICTURE_URL })),
      ),
    );
    await profile.setPicture(ALICE, PICTURE);

    profile.retry?.();
    await settle();

    expect(sent.map((request) => request.body)).toEqual([PICTURE, PICTURE]);
    expect(profile.shown(ALICE).pictureUrl).toBe(NEW_PICTURE_URL);
  });

  it("drops an earlier failure as soon as another change is started", async () => {
    const { profile } = profileOver(
      answeringInTurn<Response | Promise<Response>>(
        () => forwardedResponse({ detail: "Imbue Cloud is not answering" }, 502),
        () => new Promise<Response>(() => undefined),
      ),
    );
    await profile.removePicture(ALICE);
    expect(profile.failure).not.toBeNull();

    void profile.setPicture(ALICE, PICTURE);
    await settle();

    expect(profile.failure).toBeNull();
    expect(profile.retry).toBeNull();
  });
});

describe("a chosen file that could not be used as a picture", () => {
  it("is said with the sentence it was refused with, until it is cleared or a change is started", async () => {
    const { profile, redraws } = profileOver(() => forwardedResponse(record()));

    profile.refusePicture("Imbue Studio can't read that file as an image.");
    expect(profile.pictureProblem).toBe("Imbue Studio can't read that file as an image.");
    expect(redraws.count).toBe(1);

    profile.refusePicture("");
    expect(profile.pictureProblem).toBe("");

    profile.refusePicture("Imbue Studio couldn't make that image small enough. Try another one.");
    await profile.setPicture(ALICE, PICTURE);
    expect(profile.pictureProblem).toBe("");
  });
});
