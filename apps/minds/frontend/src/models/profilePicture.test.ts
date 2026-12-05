import { describe, expect, it } from "vitest";
import { MAX_PROFILE_PICTURE_BYTES } from "../platform/connector/profile";
import { PROFILE_PICTURE_MEDIA_TYPE, encodeWithinLimit } from "./profilePicture";

function blobOf(byteCount: number): Blob {
  return new Blob([new Uint8Array(byteCount)], { type: PROFILE_PICTURE_MEDIA_TYPE });
}

/** An encoder whose encoding at each quality is `sizes[quality]` bytes long (null for one it cannot make), with
 * the qualities it was asked for, in order. */
function encoderOf(sizes: Record<string, number | null>) {
  const asked: number[] = [];
  const encode = (quality: number): Promise<Blob | null> => {
    asked.push(quality);
    const size = sizes[String(quality)];
    return Promise.resolve(size === null || size === undefined ? null : blobOf(size));
  };
  return { encode, asked };
}

describe("encodeWithinLimit", () => {
  it("sends the best encoding when it fits, and asks for no other", async () => {
    const { encode, asked } = encoderOf({ "0.9": 100, "0.75": 50, "0.6": 10 });

    const picked = await encodeWithinLimit(encode, 100);

    expect(picked?.size).toBe(100);
    expect(asked).toEqual([0.9]);
  });

  it("tries the lower qualities in order, and sends the first that fits", async () => {
    const { encode, asked } = encoderOf({ "0.9": 300, "0.75": 200, "0.6": 90 });

    expect((await encodeWithinLimit(encode, 250))?.size).toBe(200);
    expect(asked).toEqual([0.9, 0.75]);

    const lowest = encoderOf({ "0.9": 300, "0.75": 200, "0.6": 90 });
    expect((await encodeWithinLimit(lowest.encode, 100))?.size).toBe(90);
    expect(lowest.asked).toEqual([0.9, 0.75, 0.6]);
  });

  it("answers null when even the lowest quality is over the limit", async () => {
    const { encode, asked } = encoderOf({ "0.9": 300, "0.75": 200, "0.6": 101 });

    expect(await encodeWithinLimit(encode, 100)).toBeNull();
    expect(asked).toEqual([0.9, 0.75, 0.6]);
  });

  it("answers null when the encoder makes nothing at any quality", async () => {
    const { encode, asked } = encoderOf({ "0.9": null, "0.75": null, "0.6": null });

    expect(await encodeWithinLimit(encode, 100)).toBeNull();
    expect(asked).toEqual([0.9, 0.75, 0.6]);
  });

  it("passes over a quality the encoder could not make for the next one that fits", async () => {
    const { encode } = encoderOf({ "0.9": null, "0.75": 80, "0.6": 10 });

    expect((await encodeWithinLimit(encode, 100))?.size).toBe(80);
  });

  it("holds a picture to the connector's limit unless told another, taking one exactly at it", async () => {
    const atLimit = encoderOf({ "0.9": MAX_PROFILE_PICTURE_BYTES });
    expect((await encodeWithinLimit(atLimit.encode))?.size).toBe(MAX_PROFILE_PICTURE_BYTES);

    const over = MAX_PROFILE_PICTURE_BYTES + 1;
    const overLimit = encoderOf({ "0.9": over, "0.75": over, "0.6": over });
    expect(await encodeWithinLimit(overLimit.encode)).toBeNull();
  });
});
