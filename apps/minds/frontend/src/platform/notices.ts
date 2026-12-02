// What a platform itself has to tell whoever is at the page, whatever page
// that is: not the state of a workspace, which the stores hold, but something
// about the page's own standing, such as a newer build of it being served.

export interface PlatformNoticeAction {
  readonly label: string;
  run(): void;
}

export interface PlatformNotice {
  /** Names the notice, which tells one of a platform's notices from another. */
  readonly key: string;
  readonly variant: "info" | "warn" | "error";
  readonly message: string;
  /** What can be done about it from the notice; null when nothing can. */
  readonly action: PlatformNoticeAction | null;
}

export interface PlatformNotices {
  /** The notices that stand now, the most pressing first. */
  current(): readonly PlatformNotice[];
}

/** A platform with nothing of its own to say. */
export const NO_PLATFORM_NOTICES: PlatformNotices = { current: () => [] };
