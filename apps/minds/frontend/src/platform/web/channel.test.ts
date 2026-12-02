// The channel cookie as it is read: what the request that creates a workspace carries for a
// given `document.cookie`, including the values a hand-edited or stale cookie
// can hold. And the cookie as it is written, when the browser's choice is made.

import { afterEach, describe, expect, it, vi } from "vitest";
import {
  normalizeWebChannel,
  parseWebChannelCookie,
  readWebChannel,
  writeWebChannel,
} from "./channel";

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("normalizeWebChannel", () => {
  it("accepts every known channel, trimmed and case-insensitively", () => {
    expect(normalizeWebChannel("alpha")).toBe("alpha");
    expect(normalizeWebChannel(" Beta ")).toBe("beta");
    expect(normalizeWebChannel("STABLE")).toBe("stable");
  });

  it("reads anything unknown or missing as stable", () => {
    expect(normalizeWebChannel("nightly")).toBe("stable");
    expect(normalizeWebChannel("")).toBe("stable");
    expect(normalizeWebChannel(null)).toBe("stable");
    expect(normalizeWebChannel(undefined)).toBe("stable");
  });
});

describe("parseWebChannelCookie", () => {
  it("finds the channel cookie among other cookies", () => {
    expect(
      parseWebChannelCookie(
        "sAccessToken=abc; minds_web_channel=alpha; other=1",
      ),
    ).toBe("alpha");
  });

  it("is stable when the cookie is absent", () => {
    expect(parseWebChannelCookie("")).toBe("stable");
    expect(parseWebChannelCookie("sAccessToken=abc")).toBe("stable");
  });

  it("ignores a cookie whose name merely ends in the channel cookie's name", () => {
    expect(parseWebChannelCookie("x_minds_web_channel=alpha")).toBe("stable");
  });

  it("decodes a percent-encoded value and still refuses unknown channels", () => {
    expect(parseWebChannelCookie("minds_web_channel=beta%20")).toBe("beta");
    expect(parseWebChannelCookie("minds_web_channel=%3Cscript%3E")).toBe(
      "stable",
    );
  });

  it("reads a malformed percent sequence as stable instead of throwing", () => {
    expect(parseWebChannelCookie("minds_web_channel=%E0%A4%A")).toBe("stable");
    expect(parseWebChannelCookie("minds_web_channel=%")).toBe("stable");
  });
});

describe("the browser's choice of channel", () => {
  /** A `document` whose `cookie` keeps each cookie assigned to it by name,
   * as a browser's does, beside a session cookie that was there already;
   * `assigned` holds each assignment as it was made. */
  function standInDocument(): { assigned: string[] } {
    const assigned: string[] = [];
    const jar = new Map<string, string>([["sAccessToken", "abc"]]);
    vi.stubGlobal("document", {
      get cookie(): string {
        return [...jar].map(([name, value]) => `${name}=${value}`).join("; ");
      },
      set cookie(assignment: string) {
        assigned.push(assignment);
        const pair = assignment.split(";")[0];
        const separatorIndex = pair.indexOf("=");
        jar.set(pair.slice(0, separatorIndex), pair.slice(separatorIndex + 1));
      },
    });
    return { assigned };
  }

  it("is read back as it was written, and a later choice replaces it", () => {
    standInDocument();
    expect(readWebChannel()).toBe("stable");

    writeWebChannel("alpha");
    expect(readWebChannel()).toBe("alpha");

    writeWebChannel("beta");
    expect(readWebChannel()).toBe("beta");
  });

  it("is kept for a year, for every page of the origin, and sent over https alone", () => {
    const { assigned } = standInDocument();

    writeWebChannel("beta");

    expect(assigned).toHaveLength(1);
    const [pair, ...attributes] = assigned[0]
      .split(";")
      .map((part) => part.trim());
    expect(pair).toBe("minds_web_channel=beta");
    expect([...attributes].sort()).toEqual([
      `Max-Age=${365 * 24 * 60 * 60}`,
      "Path=/",
      "SameSite=Lax",
      "Secure",
    ]);
  });
});
