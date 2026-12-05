import { describe, expect, it } from "vitest";
import { forwardedResponse, ownProfile } from "../../testing";
import { createConnectorApi } from "./api";
import { createProfile } from "./profile";

interface Sent {
  path: string;
  method: string;
  body: BodyInit | null | undefined;
  headers: Headers;
}

const RECORD = ownProfile({
  display_name: "Alice Liddell",
  profile_picture_url: "https://pictures.example/alice-0a1b.jpg",
});

/** The profile group over one fetcher, which is both the typed API's and the one the picture's bytes go through,
 * with every request it was handed recorded. */
function harness(answer: () => Response | Promise<Response> = () => forwardedResponse(RECORD)) {
  const sent: Sent[] = [];
  const fetcher = async (path: string, init?: RequestInit): Promise<Response> => {
    sent.push({ path, method: init?.method ?? "GET", body: init?.body, headers: new Headers(init?.headers) });
    return answer();
  };
  return { profile: createProfile(createConnectorApi(fetcher), fetcher), sent };
}

describe("the connector's profile group", () => {
  it("sets a display name as the profile route's JSON body, and answers the record as it then stands", async () => {
    const { profile, sent } = harness();

    const result = await profile.setDisplayName("Alice Liddell");

    expect(sent.map((request) => `${request.method} ${request.path}`)).toEqual(["PUT /accounts/api/profile"]);
    expect(JSON.parse(String(sent[0].body))).toEqual({ display_name: "Alice Liddell" });
    expect(sent[0].headers.get("Content-Type")).toBe("application/json");
    expect(result).toEqual({ ok: true, status: 200, body: RECORD });
  });

  it("clears the display name by sending it as null, not by leaving it out", async () => {
    const { profile, sent } = harness(() => forwardedResponse({ ...RECORD, display_name: null }));

    const result = await profile.setDisplayName(null);

    expect(String(sent[0].body)).toBe('{"display_name":null}');
    expect(result.ok && result.body.display_name).toBeNull();
  });

  it("sends a picture's own bytes, untouched, under the media type the blob names", async () => {
    const { profile, sent } = harness();
    // Bytes that are no valid UTF-8, which a body read as text would not survive.
    const picture = new Blob([new Uint8Array([0xff, 0xd8, 0xff, 0xe0, 0x00, 0x80])], { type: "image/jpeg" });

    const result = await profile.setPicture(picture);

    expect(sent.map((request) => `${request.method} ${request.path}`)).toEqual([
      "PUT /accounts/api/profile/picture",
    ]);
    expect(sent[0].body).toBe(picture);
    expect(sent[0].headers.get("Content-Type")).toBe("image/jpeg");
    expect(result).toEqual({ ok: true, status: 200, body: RECORD });
  });

  it("names a PNG as a PNG", async () => {
    const { profile, sent } = harness();

    await profile.setPicture(new Blob([new Uint8Array([0x89, 0x50])], { type: "image/png" }));

    expect(sent[0].headers.get("Content-Type")).toBe("image/png");
  });

  it("removes the picture with a bodiless DELETE of the picture route", async () => {
    const { profile, sent } = harness(() => forwardedResponse({ ...RECORD, profile_picture_url: null }));

    const result = await profile.removePicture();

    expect(sent.map((request) => `${request.method} ${request.path}`)).toEqual([
      "DELETE /accounts/api/profile/picture",
    ]);
    expect(result.ok && result.body.profile_picture_url).toBeNull();
  });

  it("answers the connector's refusal of a picture as a failure that carries its reason", async () => {
    const { profile } = harness(() => forwardedResponse({ detail: "Profile picture must be at most 256 KB" }, 400));

    const result = await profile.setPicture(new Blob(["x"], { type: "image/jpeg" }));

    expect(result).toEqual({
      ok: false,
      status: 400,
      body: { detail: "Profile picture must be at most 256 KB" },
      answeredBy: "upstream",
    });
  });

  it("answers a picture that got no response as a failure, and never rejects", async () => {
    const { profile } = harness(() => Promise.reject(new TypeError("Failed to fetch")));

    expect(await profile.setPicture(new Blob(["x"], { type: "image/jpeg" }))).toEqual({
      ok: false,
      status: 0,
      body: null,
      answeredBy: "nobody",
    });
  });
});
