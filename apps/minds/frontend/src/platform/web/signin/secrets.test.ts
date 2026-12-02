import { describe, expect, it } from "vitest";
import { base64ToBytes } from "../account/secretbox";
import { bytesToBase64Url, makeSignInSecrets, tokenSha256 } from "./secrets";

describe("the secrets of one sign-in", () => {
  it("are a latchkey key and two tokens, each from 32 bytes, with the digest of each token", async () => {
    const secrets = await makeSignInSecrets();

    expect(base64ToBytes(secrets.key)).toHaveLength(32);
    for (const token of [secrets.controlToken, secrets.screenToken])
      expect(token).toMatch(/^[A-Za-z0-9_-]{43}$/);
    expect(secrets.controlTokenSha256).toBe(
      await tokenSha256(secrets.controlToken),
    );
    expect(secrets.screenTokenSha256).toBe(
      await tokenSha256(secrets.screenToken),
    );
    expect(
      new Set([secrets.key, secrets.controlToken, secrets.screenToken]).size,
    ).toBe(3);
  });

  it("are made anew for each sign-in", async () => {
    const first = await makeSignInSecrets();
    const second = await makeSignInSecrets();

    expect(second.key).not.toBe(first.key);
    expect(second.controlToken).not.toBe(first.controlToken);
    expect(second.screenToken).not.toBe(first.screenToken);
  });
});

describe("a token's digest", () => {
  it("is the lower-case hex SHA-256 of the token's text, as a sandbox takes it of the token a request carries", async () => {
    // SHA-256("abc"), from FIPS 180-2.
    expect(await tokenSha256("abc")).toBe(
      "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
    );
  });
});

describe("URL-safe base64", () => {
  it("writes the two characters a URL would escape another way, and leaves the padding out", () => {
    expect(bytesToBase64Url(new Uint8Array([0xfb, 0xff, 0xfe]))).toBe("-__-");
    expect(bytesToBase64Url(new Uint8Array([0xff]))).toBe("_w");
  });
});
