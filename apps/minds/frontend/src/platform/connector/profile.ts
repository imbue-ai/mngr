import type { components } from "../../generated/connector";
import { requestJson } from "../result";
import type { ClientResult, Fetcher } from "../result";
import { connectorResult } from "./api";
import type { ConnectorApi } from "./api";

/** The account's own identity record, as every write of its profile answers it. */
export type OwnProfile = components["schemas"]["IdentityRecord"];

/** The longest display name the connector takes (its `MAX_DISPLAY_NAME_CHARS`). */
export const MAX_DISPLAY_NAME_LENGTH = 80;
/** The largest profile picture the connector takes (its `MAX_PROFILE_PICTURE_BYTES`). */
export const MAX_PROFILE_PICTURE_BYTES = 256 * 1024;

const PICTURE_PATH = "/accounts/api/profile/picture";

/** The account's own display name and profile picture. */
export interface ConnectorProfile {
  /** Set the display name; null clears it. */
  setDisplayName(displayName: string | null): Promise<ClientResult<OwnProfile>>;
  /** Replace the picture with these bytes, whose type names the image's media type. */
  setPicture(picture: Blob): Promise<ClientResult<OwnProfile>>;
  removePicture(): Promise<ClientResult<OwnProfile>>;
}

/** `fetcher` reaches the same connector as `api`: the typed API sends every
 * body as text, which an image does not survive, so the picture's bytes go
 * through the fetcher as they are. */
export function createProfile(api: ConnectorApi, fetcher: Fetcher): ConnectorProfile {
  return {
    setDisplayName: (displayName) =>
      connectorResult(api.PUT("/accounts/api/profile", { body: { display_name: displayName } })),
    setPicture: async (picture) =>
      (await requestJson(fetcher, PICTURE_PATH, {
        method: "PUT",
        headers: { "Content-Type": picture.type },
        body: picture,
      })) as ClientResult<OwnProfile>,
    removePicture: () => connectorResult(api.DELETE("/accounts/api/profile/picture")),
  };
}
