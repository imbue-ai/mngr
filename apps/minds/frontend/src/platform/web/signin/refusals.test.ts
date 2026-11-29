import { describe, expect, it } from "vitest";
import {
  approvalSignInAction,
  machineFailure,
  shownSignInAction,
  signInAction,
} from "../../../machine/wording";
import { refusalCodeOf } from "../../machine/sender";
import {
  WEB_SIGN_IN_CODES,
  signInCancelled,
  signInFailed,
  webSignInRefusal,
} from "./refusals";

const ON_A_COMPUTER = "Imbue Studio on a computer";

/** The sentence a refusal reads as wherever a sign-in's failure is shown: in
 * the layer, in a request's dialog and from Add connection. */
function sentencesOf(refusal: ReturnType<typeof webSignInRefusal>): string[] {
  return [
    shownSignInAction("Slack", ""),
    approvalSignInAction("Slack", ""),
    signInAction("Slack", ""),
  ].map((action) => machineFailure(action, refusal, "RELOAD_PAGE").error.message);
}

describe("the web's own refusals of a sign-in", () => {
  it.each(WEB_SIGN_IN_CODES)(
    "%s reads as one sentence of the page's own wherever it is shown, never as the refusal's",
    (code) => {
      const refusal = webSignInRefusal(code, "what the connector said");
      const sentences = sentencesOf(refusal);

      expect(refusalCodeOf(refusal)).toBe(code);
      expect(new Set(sentences).size).toBe(1);
      expect(sentences[0]).not.toContain(
        (refusal.body as { error: string }).error,
      );
      expect(sentences[0]).not.toContain("what the connector said");
    },
  );

  it("say the service can be connected from a computer where no sign-in browser is to be had", () => {
    expect(sentencesOf(webSignInRefusal("SANDBOX_UNAVAILABLE"))[0]).toBe(
      "Imbue Studio couldn't start a sign-in browser just now. Try again in a moment, or connect this service from " +
        `${ON_A_COMPUTER}.`,
    );
    expect(sentencesOf(webSignInRefusal("SANDBOX_LIMIT"))[0]).toBe(
      "Your account has opened as many sign-in browsers as it can for now. Try again later, or connect this service " +
        `from ${ON_A_COMPUTER}.`,
    );
  });

  it("say to try again when the sandbox stopped answering, and to start over when its time ran out", () => {
    expect(sentencesOf(webSignInRefusal("SANDBOX_NOT_REACHED"))[0]).toBe(
      "The sign-in browser stopped answering. Try again.",
    );
    expect(sentencesOf(webSignInRefusal("SANDBOX_EXPIRED"))[0]).toBe(
      "The sign-in browser's time ran out before the sign-in finished, so nothing was stored. Start over to sign in.",
    );
  });

  it("offer a bug report only for what the person cannot mend", () => {
    const isReportable = (code: (typeof WEB_SIGN_IN_CODES)[number]): boolean =>
      machineFailure(shownSignInAction("Slack", ""), webSignInRefusal(code))
        .isReportable;

    expect(isReportable("SANDBOX_LIMIT")).toBe(false);
    expect(isReportable("SANDBOX_EXPIRED")).toBe(false);
    expect(isReportable("SANDBOX_UNAVAILABLE")).toBe(true);
    expect(isReportable("SANDBOX_NOT_REACHED")).toBe(true);
  });
});

describe("a sign-in that failed or was ended on the web", () => {
  it("is refused with the codes the desktop's sign-in answers, and latchkey's reason as the detail", () => {
    const failed = signInFailed("The login window was closed.");

    expect(refusalCodeOf(failed)).toBe("SIGN_IN_FAILED");
    expect(failed.body).toMatchObject({
      detail: "The login window was closed.",
    });
    expect(refusalCodeOf(signInCancelled())).toBe("SIGN_IN_CANCELLED");
  });
});
