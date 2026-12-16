// What a report says of a thrown value, for every kind of value a page can
// throw or reject with.

import { describe, expect, it } from "vitest";
import {
  CAUSE_LIMIT,
  TEXT_LIMIT,
  TYPE_LIMIT,
  fingerprintOf,
  readThrown,
} from "./thrown";

class RouteRefusedError extends Error {
  constructor(message: string, options?: ErrorOptions) {
    super(message, options);
    this.name = "RouteRefusedError";
  }
}

describe("readThrown", () => {
  it("reads an error's type, text and stack", () => {
    const error = new RouteRefusedError("The route answered 500");

    const failure = readThrown(error, "onerror");

    expect(failure.origin).toBe("onerror");
    expect(failure.type).toBe("RouteRefusedError");
    expect(failure.text).toBe("The route answered 500");
    expect(failure.stack).toBe(error.stack);
    expect(failure.causes).toEqual([]);
  });

  it("names an error with no name of its own by its class", () => {
    const error = new RouteRefusedError("refused");
    error.name = "";

    expect(readThrown(error, "onerror").type).toBe("RouteRefusedError");
  });

  it("cuts a long text", () => {
    const failure = readThrown(
      new Error("x".repeat(TEXT_LIMIT + 200)),
      "onerror",
    );

    expect(failure.text).toHaveLength(TEXT_LIMIT);
  });

  it("cuts a long type", () => {
    const error = new Error("refused");
    error.name = "N".repeat(TYPE_LIMIT + 200);

    expect(readThrown(error, "onerror").type).toHaveLength(TYPE_LIMIT);
  });

  it("follows the causes an error names, nearest first", () => {
    const root = new TypeError("root");
    const middle = new RouteRefusedError("middle", { cause: root });
    const outer = new Error("outer", { cause: middle });

    const failure = readThrown(outer, "onunhandledrejection");

    expect(failure.causes.map((cause) => [cause.type, cause.text])).toEqual([
      ["RouteRefusedError", "middle"],
      ["TypeError", "root"],
    ]);
    expect(failure.causes[1].stack).toBe(root.stack);
  });

  it("stops at a cause that is no error, and at the limit", () => {
    const withBody = new Error("outer", {
      cause: { body: "the answer's body" },
    });
    expect(readThrown(withBody, "onerror").causes).toEqual([]);

    let chain = new Error("cause 0");
    for (let depth = 1; depth <= CAUSE_LIMIT + 3; depth++)
      chain = new Error(`cause ${depth}`, { cause: chain });
    expect(readThrown(chain, "onerror").causes).toHaveLength(CAUSE_LIMIT);
  });

  it("stops at an error that names itself as its cause", () => {
    const error = new Error("loop");
    error.cause = error;

    expect(readThrown(error, "onerror").causes).toEqual([]);
  });

  it("reports a string as the text", () => {
    expect(
      readThrown("the request failed", "onunhandledrejection"),
    ).toMatchObject({
      type: "UnhandledRejection",
      text: "the request failed",
      stack: "",
    });
    expect(readThrown("thrown text", "onerror").type).toBe("Error");
  });

  it("reports a value that is no error by its kind alone", () => {
    const answer = {
      ok: false,
      status: 500,
      body: { secret_field: "hunter2" },
    };

    const failure = readThrown(answer, "onunhandledrejection");

    expect(failure.type).toBe("UnhandledRejection");
    expect(failure.text).toBe(
      "A value that is no error was rejected with: Object",
    );
    expect(JSON.stringify(failure)).not.toContain("hunter2");
    expect(JSON.stringify(failure)).not.toContain("secret_field");
    expect(JSON.stringify(failure)).not.toContain("500");
  });

  it("names the kind of each value that is no error", () => {
    const kindOf = (value: unknown): string =>
      readThrown(value, "onerror").text.replace(
        "A value that is no error was thrown: ",
        "",
      );

    expect(kindOf(null)).toBe("null");
    expect(kindOf(undefined)).toBe("undefined");
    expect(kindOf(42)).toBe("number");
    expect(kindOf(false)).toBe("boolean");
    expect(kindOf(Symbol("hidden"))).toBe("symbol");
    expect(kindOf(new Map([["key", "value"]]))).toBe("Map");
    expect(kindOf(Object.create(null))).toBe("object");
    expect(kindOf(() => "body")).toBe("function");
  });

  it("reports an error event that carries no error from its message and position", () => {
    const failure = readThrown(undefined, "onerror", {
      message: "Uncaught ReferenceError: missing is not defined",
      filename: "https://studio.example/web/assets/index.web-abc.js",
      line: 3,
      column: 14,
    });

    expect(failure.type).toBe("Error");
    expect(failure.text).toBe(
      "Uncaught ReferenceError: missing is not defined",
    );
    expect(failure.stack).toContain(
      "https://studio.example/web/assets/index.web-abc.js:3:14",
    );
    // A browser hands a script error of another origin a null error.
    expect(
      readThrown(null, "onerror", {
        message: "Script error.",
        filename: "",
        line: 0,
        column: 0,
      }).text,
    ).toBe("Script error.");
  });

  it("never throws for a value whose members throw when read", () => {
    const hostile = new Proxy(new Error("hidden"), {
      get() {
        throw new Error("no reading");
      },
      getPrototypeOf() {
        throw new Error("no prototype");
      },
    });

    const failure = readThrown(hostile, "onerror");

    expect(failure.type).toBe("Error");
    expect(failure.text).toBe("A thrown value could not be read");
  });
});

describe("fingerprintOf", () => {
  it("is the same for the same failure raised twice, and differs by text and by stack", () => {
    const raise = (text: string): Error => new Error(text);
    const first = raise("same");
    const second = first;
    const other = raise("other");

    expect(fingerprintOf(readThrown(first, "onerror"))).toBe(
      fingerprintOf(readThrown(second, "onerror")),
    );
    expect(fingerprintOf(readThrown(first, "onerror"))).not.toBe(
      fingerprintOf(readThrown(other, "onerror")),
    );
    const moved = new Error("same");
    expect(fingerprintOf(readThrown(first, "onerror"))).not.toBe(
      fingerprintOf(readThrown(moved, "onerror")),
    );
  });
});
