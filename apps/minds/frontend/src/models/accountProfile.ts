// The profile block of an account's card in Settings: its display name and
// profile picture, changed at the connector through `platform.account.profile`
// (specs/account-settings-and-providers, 4.4). What the block shows comes from
// the accounts store, so every window of the account follows a change; the
// record a change answered stands in until the store has caught up.

import m from "mithril";
import type { UiAccountEntry } from "../platform/feed/messages";
import type { PlatformAdapter } from "../platform/adapter";
import type { OwnProfile } from "../platform/account/profile";
import { connectorFailureOf, connectorReadFailureKindOf } from "../platform/connector/failure";
import type { ConnectorReadFailureKind } from "../platform/connector/failure";
import { getPlatform } from "../platform/current";
import type { ClientResult } from "../platform/result";
import type { RequestOutcome, UserFacingError } from "./errors";
import { WINDOW_LOGIN_LAPSED_SENTENCE, fallbackErrorSentence, responseDetails } from "./errors";
import { isReconnectNeeded } from "./reconnect";

/** A change the profile block makes. */
export type ProfileChange = "NAME" | "PICTURE" | "REMOVE_PICTURE";

/** Why a change was not made, by what the user can do about it. REFUSED is the
 * connector saying what is wrong with the name or the picture itself. */
export type ProfileFailureKind = ConnectorReadFailureKind | "WINDOW_LOGIN_LAPSED" | "REFUSED";

export interface ProfileFailure {
  change: ProfileChange;
  kind: ProfileFailureKind;
  error: UserFacingError;
}

const WHAT_FAILED: Record<ProfileChange, string> = {
  NAME: "Couldn't save your name",
  PICTURE: "Couldn't update your photo",
  REMOVE_PICTURE: "Couldn't remove your photo",
};

const HTTP_BAD_REQUEST = 400;

/** What the block shows of an account: its name ("" for none) and its picture's address ("" for none). */
interface ShownProfile {
  displayName: string;
  pictureUrl: string;
}

function shownProfileOf(account: Pick<UiAccountEntry, "display_name" | "profile_picture_url">): ShownProfile {
  return { displayName: account.display_name ?? "", pictureUrl: account.profile_picture_url ?? "" };
}

function failureOf(change: ProfileChange, outcome: RequestOutcome): ProfileFailure {
  const whatFailed = WHAT_FAILED[change];
  const details = responseDetails(outcome);
  if (isReconnectNeeded(outcome)) {
    return { change, kind: "WINDOW_LOGIN_LAPSED", error: { message: WINDOW_LOGIN_LAPSED_SENTENCE, details } };
  }
  const stated = connectorFailureOf(outcome).message;
  if (outcome.answeredBy === "upstream" && outcome.status === HTTP_BAD_REQUEST && stated !== "") {
    return { change, kind: "REFUSED", error: { message: stated, details } };
  }
  const kind = connectorReadFailureKindOf(outcome);
  switch (kind) {
    case "SESSION_REJECTED":
      return {
        change,
        kind,
        error: { message: "Your Imbue Cloud sign-in has expired. *Sign in again*, then try again.", details },
      };
    case "CLIENT_TOO_OLD":
      return {
        change,
        kind,
        error: {
          message: "This version of Imbue Studio is too old to change your profile. *Update Imbue Studio.*",
          details,
        },
      };
    case "EMAIL_NOT_VERIFIED":
    case "NOT_CONFIGURED":
    case "NOT_SIGNED_IN":
    case "FAILED":
      return { change, kind, error: { message: fallbackErrorSentence(whatFailed), details } };
  }
}

export class AccountProfileModel {
  /** The name as typed; null while the field shows the saved one. */
  nameDraft: string | null = null;
  /** The change in flight; null while none is. */
  busy: ProfileChange | null = null;
  failure: ProfileFailure | null = null;
  /** Repeats the change behind `failure`. */
  retry: (() => void) | null = null;
  /** A sentence about a chosen file that could not be used as a picture. */
  pictureProblem = "";

  private readonly accountId: string;
  private readonly platform: PlatformAdapter;
  private readonly redraw: () => void;
  // The record the last change answered, and what the store held when it did:
  // the answer is shown until the store moves on from that.
  private answered: { profile: ShownProfile; storeThen: ShownProfile } | null = null;

  constructor(accountId: string, platform: PlatformAdapter = getPlatform(), redraw: () => void = m.redraw) {
    this.accountId = accountId;
    this.platform = platform;
    this.redraw = redraw;
  }

  /** The name and picture to show for the account as the store holds it. */
  shown(account: Pick<UiAccountEntry, "display_name" | "profile_picture_url">): ShownProfile {
    const stored = shownProfileOf(account);
    if (this.answered === null) return stored;
    const { profile, storeThen } = this.answered;
    const isStoreUnmoved =
      stored.displayName === storeThen.displayName && stored.pictureUrl === storeThen.pictureUrl;
    if (isStoreUnmoved) return profile;
    this.answered = null;
    return stored;
  }

  nameFieldValue(account: Pick<UiAccountEntry, "display_name" | "profile_picture_url">): string {
    return this.nameDraft ?? this.shown(account).displayName;
  }

  isNameChanged(account: Pick<UiAccountEntry, "display_name" | "profile_picture_url">): boolean {
    return this.nameDraft !== null && this.nameDraft.trim() !== this.shown(account).displayName;
  }

  async saveName(account: UiAccountEntry): Promise<void> {
    if (!this.isNameChanged(account)) return;
    const name = (this.nameDraft ?? "").trim();
    const isSaved = await this.change(
      "NAME",
      account,
      () => this.platform.account.profile.setDisplayName(this.accountId, name === "" ? null : name),
      () => void this.saveName(account),
    );
    if (isSaved) this.nameDraft = null;
    this.redraw();
  }

  async setPicture(account: UiAccountEntry, picture: Blob): Promise<void> {
    await this.change(
      "PICTURE",
      account,
      () => this.platform.account.profile.setPicture(this.accountId, picture),
      () => void this.setPicture(account, picture),
    );
  }

  async removePicture(account: UiAccountEntry): Promise<void> {
    await this.change(
      "REMOVE_PICTURE",
      account,
      () => this.platform.account.profile.removePicture(this.accountId),
      () => void this.removePicture(account),
    );
  }

  /** Say why a chosen file was not used; "" clears it. */
  refusePicture(sentence: string): void {
    this.pictureProblem = sentence;
    this.redraw();
  }

  private async change(
    change: ProfileChange,
    account: UiAccountEntry,
    send: () => Promise<ClientResult<OwnProfile>>,
    retry: () => void,
  ): Promise<boolean> {
    if (this.busy !== null) return false;
    this.busy = change;
    this.failure = null;
    this.retry = null;
    this.pictureProblem = "";
    this.redraw();
    const result = await send();
    this.busy = null;
    if (result.ok) {
      this.answered = {
        profile: {
          displayName: result.body.display_name ?? "",
          pictureUrl: result.body.profile_picture_url ?? "",
        },
        storeThen: shownProfileOf(account),
      };
    } else {
      this.failure = failureOf(change, result);
      // What the connector refused about the name or the picture itself, no second try changes.
      this.retry = this.failure.kind === "REFUSED" ? null : retry;
    }
    this.redraw();
    return result.ok;
  }
}
