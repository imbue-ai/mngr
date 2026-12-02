// The browser's release channel: which channel's published template version
// the connector creates a workspace at when this browser asks for one. It is
// this browser's own choice, kept in a cookie on the connector's origin and
// sent in the body of the request that creates a workspace: the connector
// never reads the cookie. Anything unknown reads as stable, which is the rule
// the connector applies too.

import { RELEASE_CHANNEL_NAMES } from "../workspace/releaseChannel";
import type { ReleaseChannelName } from "../workspace/releaseChannel";

export const WEB_CHANNELS = RELEASE_CHANNEL_NAMES;
export type WebChannel = ReleaseChannelName;
export const DEFAULT_WEB_CHANNEL: WebChannel = "stable";

const CHANNEL_COOKIE_NAME = "minds_web_channel";
const CHANNEL_COOKIE_MAX_AGE_SECONDS = 365 * 24 * 60 * 60;

export function normalizeWebChannel(
  value: string | null | undefined,
): WebChannel {
  const candidate = (value ?? "").trim().toLowerCase();
  return (WEB_CHANNELS as readonly string[]).includes(candidate)
    ? (candidate as WebChannel)
    : DEFAULT_WEB_CHANNEL;
}

// A hand-edited cookie can hold a malformed percent sequence, which
// decodeURIComponent refuses with a URIError. Such a value is one more
// unknown channel, so it is handed on undecoded.
function decodeCookieValue(value: string): string {
  try {
    return decodeURIComponent(value);
  } catch (error) {
    if (error instanceof URIError) return value;
    throw error;
  }
}

/** The channel a `document.cookie` string names. */
export function parseWebChannelCookie(cookieHeader: string): WebChannel {
  for (const pair of cookieHeader.split(";")) {
    const separatorIndex = pair.indexOf("=");
    if (separatorIndex === -1) continue;
    if (pair.slice(0, separatorIndex).trim() !== CHANNEL_COOKIE_NAME) continue;
    return normalizeWebChannel(
      decodeCookieValue(pair.slice(separatorIndex + 1).trim()),
    );
  }
  return DEFAULT_WEB_CHANNEL;
}

export function readWebChannel(): WebChannel {
  return parseWebChannelCookie(document.cookie);
}

export function writeWebChannel(channel: WebChannel): void {
  document.cookie =
    `${CHANNEL_COOKIE_NAME}=${encodeURIComponent(channel)}; Path=/; ` +
    `Max-Age=${CHANNEL_COOKIE_MAX_AGE_SECONDS}; SameSite=Lax; Secure`;
}
