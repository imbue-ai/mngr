// Every account a browser signs in to here shares one partition for the
// session cookie a workspace's frame is signed in with, so that cookie says
// nothing about which account this page now shows: after a switch it still
// holds the account before. Every address the page loads in a frame of a
// workspace therefore names the page's account, and the workspace's share
// gateway signs the frame in again, through the connector, when its session
// is anyone else's (share_gateway/web_client.py in the template, where the
// parameter's name is held as well).

/** The query parameter the share gateway reads the page's account from. */
export const EXPECTED_USER_ID_PARAMETER = "imbue_expected_user_id";

/** `address` naming `userId` as the account the page shows. An address that is
 * no workspace's (not https), or a page with no account, is left as it is.
 * The rest of the address is kept as it was written. */
export function withExpectedUserId(address: string, userId: string): string {
  if (userId === "" || !address.startsWith("https://")) return address;
  const fragmentAt = address.indexOf("#");
  const beforeFragment =
    fragmentAt === -1 ? address : address.slice(0, fragmentAt);
  const fragment = fragmentAt === -1 ? "" : address.slice(fragmentAt);
  const separator = beforeFragment.includes("?") ? "&" : "?";
  return `${beforeFragment}${separator}${EXPECTED_USER_ID_PARAMETER}=${encodeURIComponent(userId)}${fragment}`;
}
