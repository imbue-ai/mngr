// A profile picture as it is sent to the connector, which takes a small image
// and does not resize one (specs/account-settings-and-providers, 4.4): the
// square the user cropped, encoded as a JPEG small enough to be taken.

import { MAX_PROFILE_PICTURE_BYTES } from "../platform/connector/profile";

/** The side of the square a picture is sent as, in pixels. */
export const PROFILE_PICTURE_SIDE = 512;
export const PROFILE_PICTURE_MEDIA_TYPE = "image/jpeg";

// Best first: a photograph at this size is far under the limit at the first.
const QUALITIES: readonly number[] = [0.9, 0.75, 0.6];

export const UNREADABLE_PICTURE_SENTENCE = "Imbue Studio can't read that file as an image.";
export const PICTURE_TOO_LARGE_SENTENCE = "Imbue Studio couldn't make that image small enough. Try another one.";

/** Encodes the cropped picture at a quality between 0 and 1; null when it could not be encoded. */
export type PictureEncoder = (quality: number) => Promise<Blob | null>;

/** The best encoding the connector takes, or null when none is small enough. */
export async function encodeWithinLimit(
  encode: PictureEncoder,
  maxBytes: number = MAX_PROFILE_PICTURE_BYTES,
): Promise<Blob | null> {
  for (const quality of QUALITIES) {
    const encoded = await encode(quality);
    if (encoded !== null && encoded.size <= maxBytes) return encoded;
  }
  return null;
}
