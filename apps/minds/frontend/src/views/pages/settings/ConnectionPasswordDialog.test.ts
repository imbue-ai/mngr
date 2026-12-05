// @vitest-environment jsdom
//
// The master password dialog a connection's owner meets before its
// connection dialog, mounted over the desktop's adapter and worked as a
// person works it.

import m from "mithril";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  CONNECTION_PASSWORD_ENTER_SENTENCE,
  CONNECTION_PASSWORD_SET_SENTENCE,
  ConnectionPasswordModel,
  PASSWORDS_DIFFER_SENTENCE,
  SET_MASTER_PASSWORD_LABEL,
} from "../../../models/masterPassword";
import type { ConnectionPasswordNeed } from "../../../models/masterPassword";
import type { SentRequest } from "../../../testing";
import {
  MODAL_PUT_AWAYS,
  buttonLabelled,
  buttonLabels,
  clickModalBackdrop,
  jsonResponse,
  mountInBody,
  platformOverFetch,
  required,
  sentRequest,
  settleAndRedraw,
  typeInto,
  unmountBody,
} from "../../../testing";
import { dismissTopmostModal } from "../../components/Modal";
import { ConnectionPasswordDialog } from "./ConnectionPasswordDialog";

const ACCOUNT_ID = "user-alice";
const BASE_PATH = `/ui/api/accounts/${ACCOUNT_ID}/master-password`;

afterEach(() => {
  unmountBody();
  vi.restoreAllMocks();
});

/** The dialog mounted over a backend that answers each write from `answer`, asked for `need` when one is given. */
function mountDialog(
  need: ConnectionPasswordNeed | null,
  answer: () => Response | Promise<Response> = () => jsonResponse({ state: "SET", removal_blockers: [] }),
) {
  const sent: SentRequest[] = [];
  const model = new ConnectionPasswordModel(
    platformOverFetch((path, init) => {
      sent.push(sentRequest(path, init));
      return Promise.resolve(answer());
    }),
    () => m.redraw(),
  );
  const went = { count: 0 };
  const root = mountInBody(() => m(ConnectionPasswordDialog, { model }));
  if (need !== null) {
    model.ask(
      ACCOUNT_ID,
      need,
      () => {
        went.count += 1;
      },
      () => undefined,
    );
    m.redraw.sync();
  }
  return { root, model, sent, went };
}

function isOpen(root: ParentNode): boolean {
  return root.querySelector("#connection-password-dialog") !== null;
}

function valueOf(root: ParentNode, selector: string): string {
  return required(root.querySelector<HTMLInputElement>(selector) ?? undefined).value;
}

function submit(root: ParentNode): void {
  required(root.querySelector<HTMLFormElement>("#connection-password-form") ?? undefined).requestSubmit();
}

describe("the master password dialog of a connection's owner", () => {
  it("is not drawn while nothing is asked", () => {
    const { root } = mountDialog(null);

    expect(isOpen(root)).toBe(false);
  });

  it("says why an account with no master password needs one, and takes a new one typed twice", () => {
    const { root } = mountDialog("SET_MASTER_PASSWORD");

    expect(root.querySelector("h2")?.textContent).toBe("Set a master password to add a connection");
    const sentence = required(root.querySelector("#connection-password-sentence") ?? undefined).textContent ?? "";
    expect(sentence).toBe(CONNECTION_PASSWORD_SET_SENTENCE);
    expect(sentence).toContain(
      "A connection's cloud keys sync to your other devices. Your master password encrypts them, so that nobody " +
        "else, Imbue included, can read them. To keep a connection on this computer alone instead, add it under ",
    );
    const fields = [...root.querySelectorAll<HTMLInputElement>("#connection-password-form input")];
    expect(fields.map((field) => [field.id, field.type, field.autocomplete, field.required])).toEqual([
      ["connection-password-new", "password", "new-password", true],
      ["connection-password-confirm", "password", "new-password", true],
    ]);
    expect([...root.querySelectorAll("label")].map((label) => label.textContent)).toEqual([
      "Master password",
      "Type it again",
    ]);
    expect(buttonLabels(required(root.querySelector("#connection-password-form") ?? undefined))).toEqual([
      "Cancel",
      SET_MASTER_PASSWORD_LABEL,
    ]);
  });

  it("says a locked account's connections are encrypted with its master password, and takes that one", () => {
    const { root } = mountDialog("ENTER_MASTER_PASSWORD");

    expect(root.querySelector("h2")?.textContent).toBe("Enter your master password");
    expect(root.querySelector("#connection-password-sentence")?.textContent).toBe(
      "This account's connections are encrypted with your master password. Enter it to add or change one on " +
        "this computer.",
    );
    expect(root.querySelector("#connection-password-sentence")?.textContent).toBe(CONNECTION_PASSWORD_ENTER_SENTENCE);
    const fields = [...root.querySelectorAll<HTMLInputElement>("#connection-password-form input")];
    expect(fields.map((field) => [field.id, field.type, field.autocomplete])).toEqual([
      ["connection-password-current", "password", "current-password"],
    ]);
    expect(buttonLabels(required(root.querySelector("#connection-password-form") ?? undefined))).toEqual([
      "Cancel",
      "Continue",
    ]);
  });

  it("sets the password typed twice from the form, closes, and lets whoever asked go on", async () => {
    const { root, sent, went } = mountDialog("SET_MASTER_PASSWORD");
    typeInto(root, "#connection-password-new", "correct horse");
    typeInto(root, "#connection-password-confirm", "correct horse");

    submit(root);
    await settleAndRedraw();

    expect(sent).toEqual([{ method: "POST", url: `${BASE_PATH}/set`, body: { password: "correct horse" } }]);
    expect(isOpen(root)).toBe(false);
    expect(went.count).toBe(1);
  });

  it("enters the password from the form, closes, and lets whoever asked go on", async () => {
    const { root, sent, went } = mountDialog("ENTER_MASTER_PASSWORD");
    typeInto(root, "#connection-password-current", "correct horse");

    submit(root);
    await settleAndRedraw();

    expect(sent).toEqual([{ method: "POST", url: `${BASE_PATH}/unlock`, body: { password: "correct horse" } }]);
    expect(isOpen(root)).toBe(false);
    expect(went.count).toBe(1);
  });

  it("says that the two fields differ, sending nothing and keeping both", async () => {
    const { root, sent, went } = mountDialog("SET_MASTER_PASSWORD");
    typeInto(root, "#connection-password-new", "correct horse");
    typeInto(root, "#connection-password-confirm", "correct hoarse");

    submit(root);
    await settleAndRedraw();

    expect(root.querySelector("#connection-password-error")?.textContent).toContain(PASSWORDS_DIFFER_SENTENCE);
    expect(root.querySelector("#connection-password-error")?.getAttribute("role")).toBe("alert");
    expect(valueOf(root, "#connection-password-new")).toBe("correct horse");
    expect(valueOf(root, "#connection-password-confirm")).toBe("correct hoarse");
    expect(sent).toEqual([]);
    expect(went.count).toBe(0);
  });

  it("shows a refusal in the dialog, with what was typed kept, and lets nobody go on", async () => {
    const { root, went } = mountDialog("ENTER_MASTER_PASSWORD", () =>
      jsonResponse({ refusal: "WRONG_PASSWORD", error: "That is not it.", removal_blockers: [] }, 403),
    );
    typeInto(root, "#connection-password-current", "wrong horse");

    submit(root);
    await settleAndRedraw();

    expect(isOpen(root)).toBe(true);
    expect(root.querySelector("#connection-password-error")?.textContent).toContain("That is not it.");
    expect(valueOf(root, "#connection-password-current")).toBe("wrong horse");
    expect(buttonLabelled(root, "Continue").disabled).toBe(false);
    expect(went.count).toBe(0);
  });

  it("turns to asking for the password the account has when a new one is refused as already set", async () => {
    const { root, went } = mountDialog("SET_MASTER_PASSWORD", () =>
      jsonResponse(
        { refusal: "ALREADY_SET", error: "This account already has a master password", removal_blockers: [] },
        409,
      ),
    );
    typeInto(root, "#connection-password-new", "a new horse");
    typeInto(root, "#connection-password-confirm", "a new horse");

    submit(root);
    await settleAndRedraw();

    expect(isOpen(root)).toBe(true);
    expect(root.querySelector("h2")?.textContent).toBe("Enter your master password");
    expect(root.querySelector("#connection-password-error")?.textContent).toContain(
      "This account already has a master password",
    );
    const fields = [...root.querySelectorAll<HTMLInputElement>("#connection-password-form input")];
    expect(fields.map((field) => [field.id, field.value])).toEqual([["connection-password-current", ""]]);
    expect(buttonLabelled(root, "Continue").disabled).toBe(false);
    expect(went.count).toBe(0);
  });

  it("holds its fields and both buttons, and is not put away, while the password is on its way", async () => {
    let release: (response: Response) => void = () => undefined;
    const { root, went } = mountDialog(
      "ENTER_MASTER_PASSWORD",
      () =>
        new Promise<Response>((resolve) => {
          release = resolve;
        }),
    );
    typeInto(root, "#connection-password-current", "correct horse");

    submit(root);
    await settleAndRedraw();

    expect(required(root.querySelector<HTMLInputElement>("#connection-password-current") ?? undefined).disabled).toBe(
      true,
    );
    expect(buttonLabelled(root, "Cancel").disabled).toBe(true);
    const working = required(root.querySelector<HTMLButtonElement>("#connection-password-submit") ?? undefined);
    expect(working.disabled).toBe(true);
    expect(working.textContent).toBe("Working…");
    dismissTopmostModal();
    await settleAndRedraw();
    expect(isOpen(root)).toBe(true);

    release(jsonResponse({ state: "SET", removal_blockers: [] }));
    await settleAndRedraw();

    expect(isOpen(root)).toBe(false);
    expect(went.count).toBe(1);
  });

  it.each(MODAL_PUT_AWAYS)("is put away by %s, which sends nothing and lets nobody go on", async (_, putAway) => {
    const { root, sent, went } = mountDialog("SET_MASTER_PASSWORD");
    typeInto(root, "#connection-password-new", "correct horse");
    typeInto(root, "#connection-password-confirm", "correct horse");

    putAway(root);
    await settleAndRedraw();

    expect(isOpen(root)).toBe(false);
    expect(sent).toEqual([]);
    expect(went.count).toBe(0);
  });

  it("stays open on a click on the dimmed window, which would lose a typed password", async () => {
    const { root } = mountDialog("ENTER_MASTER_PASSWORD");
    typeInto(root, "#connection-password-current", "correct horse");

    clickModalBackdrop(root);
    await settleAndRedraw();

    expect(isOpen(root)).toBe(true);
    expect(valueOf(root, "#connection-password-current")).toBe("correct horse");
  });

  it("opens with empty fields and no refusal when it is asked again", async () => {
    const { root, model } = mountDialog("ENTER_MASTER_PASSWORD", () =>
      jsonResponse({ refusal: "WRONG_PASSWORD", error: "That is not it.", removal_blockers: [] }, 403),
    );
    typeInto(root, "#connection-password-current", "wrong horse");
    submit(root);
    await settleAndRedraw();
    buttonLabelled(root, "Cancel").click();
    await settleAndRedraw();

    model.ask(
      ACCOUNT_ID,
      "ENTER_MASTER_PASSWORD",
      () => undefined,
      () => undefined,
    );
    m.redraw.sync();

    expect(valueOf(root, "#connection-password-current")).toBe("");
    expect(root.querySelector("#connection-password-error")).toBeNull();
  });
});
