// The account card's Referrals section: the link and its uses, the zero and
// used-up states, and asking for more.

import m from "mithril";
import { afterEach, describe, expect, it, vi } from "vitest";
import { AccountsDetailModel } from "../../../models/accountsDetail";
import {
  getReferralsModel,
  resetReferralsModelForTests,
} from "../../../models/referrals";
import type { MyReferrals } from "../../../platform/connector/referrals";
import {
  accountEntry,
  attrsOf,
  collectText,
  collectVnodes,
} from "../../../testing";
import { AccountCard } from "./AccountCard";

const ACCOUNT = accountEntry({ email: "person@example.com" });

const NO_REFERRALS: Partial<MyReferrals> = {
  link_url: null,
  remaining_referrals: 0,
  used_referrals: 0,
};

function referrals(overrides: Partial<MyReferrals> = {}): MyReferrals {
  return {
    link_url: "https://accounts.example.com/join/tok",
    remaining_referrals: 3,
    used_referrals: 2,
    has_unseen_referrals: false,
    requested_at: null,
    paused_message: null,
    ...overrides,
  };
}

/** The card as drawn with the account's referrals answered as `answer` (null: not read yet). */
function renderCard(answer: MyReferrals | null, isReadFailed = false): m.Vnode {
  const state = getReferralsModel().stateFor(ACCOUNT.user_id);
  state.referrals = answer;
  state.isReadFailed = isReadFailed;
  const instance = AccountCard() as unknown as m.Component;
  const model = new AccountsDetailModel(undefined, () => {});
  return (instance.view as unknown as (v: m.Vnode) => m.Vnode).call(
    instance,
    m(instance, { model, account: ACCOUNT } as m.Attributes) as m.Vnode,
  );
}

function referralsText(root: m.Vnode): string {
  const section = collectVnodes(root).find(
    (node) => attrsOf(node).id === `account-referrals-${ACCOUNT.user_id}`,
  );
  return section === undefined ? "" : collectText(section).join(" ");
}

afterEach(() => {
  resetReferralsModelForTests();
  vi.restoreAllMocks();
});

describe("AccountCard invites", () => {
  it("shows the link and how many invites are left", () => {
    const root = renderCard(referrals());

    expect(referralsText(root)).toContain("2 used, 3 left");
    expect(referralsText(root)).toContain(
      "Share this link to invite others to create their own Studios.",
    );
    const linkInput = collectVnodes(root).find(
      (node) => attrsOf(node).id === `account-referral-link-${ACCOUNT.user_id}`,
    );
    expect(attrsOf(linkInput!).value).toBe(
      "https://accounts.example.com/join/tok",
    );
    expect(referralsText(root)).not.toContain("Request Studio invites");
  });

  it("explains the request on hover", () => {
    const root = renderCard(referrals(NO_REFERRALS));

    const button = collectVnodes(root).find(
      (node) => attrsOf(node)["data-referral-request"] === ACCOUNT.user_id,
    );
    expect(attrsOf(button!).title).toContain(
      "Ask the Imbue team for invites to give to people you know.",
    );
  });

  it("offers a request once every invite has been used", () => {
    const root = renderCard(referrals({ remaining_referrals: 0 }));

    expect(referralsText(root)).toContain("All of your invites have been used.");
    expect(
      collectVnodes(root).some(
        (node) => attrsOf(node).id === `account-referral-link-${ACCOUNT.user_id}`,
      ),
    ).toBe(false);
    expect(referralsText(root)).toContain(
      "Request Studio invites to share with others",
    );
  });

  it("reads as all used once a link with signups is revoked or its unused invites are taken back", () => {
    const revoked = renderCard(
      referrals({ link_url: null, remaining_referrals: 0, used_referrals: 2 }),
    );
    const takenBack = renderCard(
      referrals({ remaining_referrals: 0, used_referrals: 2 }),
    );

    for (const root of [revoked, takenBack])
      expect(referralsText(root)).toContain(
        "All of your invites have been used.",
      );
  });

  it("reads as no invites once every invite of an unused link is taken back", () => {
    const root = renderCard(referrals({ remaining_referrals: 0, used_referrals: 0 }));

    expect(referralsText(root)).toContain("You don't have any invites yet.");
  });

  it("offers a request to an account with no invites yet", () => {
    const root = renderCard(
      referrals({ link_url: null, remaining_referrals: 0, used_referrals: 0 }),
    );

    expect(referralsText(root)).toContain("You don't have any invites yet.");
    expect(referralsText(root)).toContain(
      "Request Studio invites to share with others",
    );
  });

  it("says a request is open instead of offering another", () => {
    const root = renderCard(
      referrals({ ...NO_REFERRALS, requested_at: "2026-12-04T00:00:00Z" }),
    );

    expect(referralsText(root)).toContain("You've requested Studio invites.");
    expect(referralsText(root)).not.toContain(
      "Request Studio invites to share with others",
    );
  });

  it("opens a request form with an optional note instead of sending at once", () => {
    const requestMore = vi
      .spyOn(getReferralsModel(), "requestMore")
      .mockResolvedValue();
    const root = renderCard(referrals(NO_REFERRALS));

    const button = collectVnodes(root).find(
      (node) => attrsOf(node)["data-referral-request"] === ACCOUNT.user_id,
    );
    (attrsOf(button!).onclick as () => void)();
    const form = renderCard(referrals(NO_REFERRALS));

    expect(requestMore).not.toHaveBeenCalled();
    expect(referralsText(form)).toContain("Note (optional)");
    expect(referralsText(form)).toContain("How many invites?");
    const count = collectVnodes(form).find(
      (node) => attrsOf(node).id === `referral-request-count-${ACCOUNT.user_id}`,
    );
    expect(attrsOf(count!).value).toBe("5");
    expect(
      collectVnodes(form).some(
        (node) => attrsOf(node).id === `referral-request-note-${ACCOUNT.user_id}`,
      ),
    ).toBe(true);
  });

  it("sends the request through the model", () => {
    const requestMore = vi
      .spyOn(getReferralsModel(), "requestMore")
      .mockResolvedValue();
    getReferralsModel().startRequest(ACCOUNT.user_id);
    const root = renderCard(referrals(NO_REFERRALS));

    const send = collectVnodes(root).find(
      (node) => attrsOf(node)["data-referral-request-send"] === ACCOUNT.user_id,
    );
    (attrsOf(send!).onclick as () => void)();

    expect(requestMore).toHaveBeenCalledWith(ACCOUNT.user_id);
  });

  it("closes the request form on Cancel", () => {
    getReferralsModel().startRequest(ACCOUNT.user_id);
    const root = renderCard(referrals(NO_REFERRALS));

    const cancel = collectVnodes(root).find(
      (node) => attrsOf(node)["data-referral-request-cancel"] === ACCOUNT.user_id,
    );
    (attrsOf(cancel!).onclick as () => void)();

    expect(referralsText(renderCard(referrals(NO_REFERRALS)))).toContain(
      "Request Studio invites to share with others",
    );
  });

  it("shows only the paused line while invites are paused", () => {
    const root = renderCard(referrals({ paused_message: "Paused for now." }));

    expect(referralsText(root)).toContain("Paused for now.");
    expect(referralsText(root)).not.toContain("Copy link");
    expect(referralsText(root)).not.toContain("Request Studio invites");
  });

  it("words a failed read as one line with a way to try again", () => {
    const root = renderCard(null, true);

    expect(
      collectVnodes(root).some(
        (node) => attrsOf(node).message === "Couldn't load your invites.",
      ),
    ).toBe(true);
    expect(referralsText(root)).toContain("Try again");
  });
});
