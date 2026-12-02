import { afterEach, describe, expect, it, vi } from "vitest";
import {
  connectorPassthroughUrl,
  forwardedResponse,
  jsonResponse,
  platformOverFetch,
} from "../testing";
import type { AiKeysContext } from "./aiKeys";
import { AiKeysMintModel, workspaceCredentialsText } from "./aiKeys";

const CONTEXT: AiKeysContext = {
  workspace_id: "agent-1",
  workspace_display_name: "Research",
  account_id: "user-1",
  account_email: "person@example.com",
  error_message: "",
};

const MINT_FAILED_SENTENCE =
  "Couldn't create a key for this workspace. Try again. If this persists, report a bug.";

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("AiKeysMintModel.load", () => {
  it("offers a re-read after a failed load, and the re-read can succeed", async () => {
    let isFailing = true;
    const urls: string[] = [];
    const model = new AiKeysMintModel(platformOverFetch(async (input) => {
      urls.push(String(input));
      return isFailing
        ? new Response("Internal Server Error", { status: 500 })
        : jsonResponse(CONTEXT);
    }), () => {});

    await model.load("agent-1");
    const failed = model.loadError;
    isFailing = false;
    await model.load("agent-1");

    expect(failed).toEqual({
      message:
        "Couldn't load this page. Try again. If this persists, report a bug.",
      details: "HTTP 500\nInternal Server Error",
    });
    expect(model.isWindowLoginLapsed).toBe(false);
    expect(model.loadError).toBeNull();
    expect(model.context).toEqual(CONTEXT);
    expect(urls).toEqual([
      "/ui/api/ai-keys?workspace=agent-1",
      "/ui/api/ai-keys?workspace=agent-1",
    ]);
  });

  it("asks for a restart when the read is refused for this window's lapsed login", async () => {
    const model = new AiKeysMintModel(
      platformOverFetch(async () => jsonResponse({ error: "Not authenticated" }, 401)),
      () => {},
    );

    await model.load("agent-1");

    expect(model.isWindowLoginLapsed).toBe(true);
    expect(model.loadError?.message).toBe(
      "Imbue Studio needs to restart to reconnect this window.",
    );
  });
});

describe("workspaceCredentialsText", () => {
  it("writes the proxy's address and the key as the two lines the workspace's dialog reads", () => {
    expect(
      workspaceCredentialsText({
        key: "sk-x",
        base_url: "https://litellm.example.com/",
      }),
    ).toBe(
      "ANTHROPIC_BASE_URL=https://litellm.example.com/\nANTHROPIC_API_KEY=sk-x\n",
    );
  });
});

describe("AiKeysMintModel.mint", () => {
  interface Sent {
    url: string;
    method: string;
    body: unknown;
  }

  /** A model whose context read answered `context`, with every later request
   * recorded and answered by `mintAnswer`. */
  async function loadedModel(
    mintAnswer: () => Promise<Response>,
    context: AiKeysContext = CONTEXT,
  ): Promise<{ model: AiKeysMintModel; sent: Sent[] }> {
    const sent: Sent[] = [];
    const model = new AiKeysMintModel(
      platformOverFetch(async (input, init) => {
        if (String(input).startsWith("/ui/api/ai-keys"))
          return jsonResponse(context);
        sent.push({
          url: String(input),
          method: init?.method ?? "GET",
          body:
            typeof init?.body === "string"
              ? (JSON.parse(init.body) as unknown)
              : null,
        });
        return mintAnswer();
      }),
      () => {},
    );
    await model.load(context.workspace_id);
    return { model, sent };
  }

  it("creates the key on the connector under the workspace's account, and shows the credentials it writes from it", async () => {
    const copied: string[] = [];
    vi.stubGlobal("navigator", {
      clipboard: { writeText: async (text: string) => void copied.push(text) },
    });
    const { model, sent } = await loadedModel(async () =>
      forwardedResponse({
        key: "sk-fake-litellm-key",
        base_url: "https://litellm.example.com/",
      }),
    );

    await model.mint();

    expect(sent).toEqual([
      {
        url: connectorPassthroughUrl("user-1", "/keys/workspace-mint"),
        method: "POST",
        body: { workspace_id: "agent-1" },
      },
    ]);
    const credentials =
      "ANTHROPIC_BASE_URL=https://litellm.example.com/\nANTHROPIC_API_KEY=sk-fake-litellm-key\n";
    expect(model.credentialBlob).toBe(credentials);
    expect(copied).toEqual([credentials]);
    expect(model.mintError).toBeNull();
    expect(model.hasMintedOnce).toBe(true);
    expect(model.statusMessage).toBe(
      "Credentials copied to your clipboard. Paste them into the workspace sign-in dialog.",
    );
    expect(model.isMinting).toBe(false);
  });

  it("still shows the credentials when the clipboard refuses them", async () => {
    vi.stubGlobal("navigator", {
      clipboard: {
        writeText: () => Promise.reject(new Error("NotAllowedError")),
      },
    });
    const { model } = await loadedModel(async () =>
      forwardedResponse({ key: "sk-x", base_url: "https://llm.example/" }),
    );

    await model.mint();

    expect(model.credentialBlob).toBe(
      "ANTHROPIC_BASE_URL=https://llm.example/\nANTHROPIC_API_KEY=sk-x\n",
    );
    expect(model.statusMessage).toBe(
      "Key created. Copy the credentials below and paste them into the workspace sign-in dialog.",
    );
  });

  it("says the workspace isn't known to Imbue Cloud yet when the connector holds no record of it", async () => {
    const { model } = await loadedModel(async () =>
      forwardedResponse(
        { detail: "No active workspace record for this workspace" },
        403,
      ),
    );

    await model.mint();

    expect(model.mintError).toEqual({
      message:
        "This workspace isn't known to Imbue Cloud yet. Try again in a moment.",
      details: "HTTP 403\nNo active workspace record for this workspace",
    });
    expect(model.isWindowLoginLapsed).toBe(false);
    expect(model.statusMessage).toBe("");
    expect(model.isMinting).toBe(false);
  });

  it.each([
    {
      name: "a failure the connector words",
      answer: () =>
        forwardedResponse({ detail: "LiteLLM key generation failed" }, 502),
      details: "HTTP 502\nLiteLLM key generation failed",
    },
    {
      name: "a refusal the connector gives a code",
      answer: () =>
        forwardedResponse(
          {
            detail: {
              code: "quota_exceeded",
              message: "Your plan includes no AI spend.",
            },
          },
          403,
        ),
      details:
        'HTTP 403\n{"detail":{"code":"quota_exceeded","message":"Your plan includes no AI spend."}}',
    },
    {
      name: "the connector refusing the account's session",
      answer: () => forwardedResponse({ detail: "Invalid token" }, 401),
      details: "HTTP 401\nInvalid token",
    },
    {
      name: "the app-wide 500's plain text",
      answer: () =>
        new Response("Internal Server Error: KeyError('litellm')", {
          status: 500,
        }),
      details: "HTTP 500\nInternal Server Error: KeyError('litellm')",
    },
    {
      name: "an install with no Imbue Cloud set up",
      answer: () =>
        jsonResponse(
          {
            error: "Imbue Cloud is not configured on this app",
            code: "NOT_CONFIGURED",
          },
          503,
        ),
      details:
        'HTTP 503\nImbue Cloud is not configured on this app\n{"code":"NOT_CONFIGURED"}',
    },
    {
      name: "a connector that could not be reached",
      answer: () =>
        jsonResponse(
          {
            error: "Couldn't reach Imbue Cloud. Check your connection, then try again.",
            detail: "ConnectError: connection refused",
            code: "UPSTREAM_UNREACHABLE",
          },
          502,
        ),
      details:
        "HTTP 502\nCouldn't reach Imbue Cloud. Check your connection, then try again.\nConnectError: connection refused\n" +
        '{"code":"UPSTREAM_UNREACHABLE"}',
    },
  ])(
    "names the failed mint, never the answer's own text, for $name",
    async ({ answer, details }) => {
      const { model } = await loadedModel(async () => answer());

      await model.mint();

      expect(model.mintError).toEqual({
        message: MINT_FAILED_SENTENCE,
        details,
      });
      expect(model.isWindowLoginLapsed).toBe(false);
      expect(model.statusMessage).toBe("");
      expect(model.isMinting).toBe(false);
    },
  );

  it("names the failed mint for an answer that carries no key, and keeps the answer out of See details", async () => {
    const { model } = await loadedModel(async () =>
      forwardedResponse({ key: "sk-half-a-key" }),
    );

    await model.mint();

    expect(model.mintError).toEqual({
      message: MINT_FAILED_SENTENCE,
      details: "HTTP 200",
    });
    expect(model.credentialBlob).toBe("");
  });

  it("asks for a restart when the mint is refused for this window's lapsed login", async () => {
    const { model } = await loadedModel(async () =>
      jsonResponse(
        { error: "Not authenticated", code: "NOT_AUTHENTICATED" },
        401,
      ),
    );

    await model.mint();

    expect(model.isWindowLoginLapsed).toBe(true);
    expect(model.mintError).toEqual({
      message: "Imbue Studio needs to restart to reconnect this window.",
      details: 'HTTP 401\nNot authenticated\n{"code":"NOT_AUTHENTICATED"}',
    });
  });

  it("says Imbue Studio didn't respond, with no server named, when the mint gets no answer", async () => {
    const { model } = await loadedModel(async () => {
      throw new TypeError("Failed to fetch");
    });

    await model.mint();

    expect(model.mintError).toEqual({
      message:
        "Imbue Studio didn't respond. Select Create key again in a moment.",
      details: "No response.",
    });
    expect(model.isMinting).toBe(false);
  });

  it("asks nobody for a key when no account signed in here owns the workspace", async () => {
    const { model, sent } = await loadedModel(
      async () => forwardedResponse({ key: "sk-x", base_url: "https://llm/" }),
      {
        ...CONTEXT,
        account_id: "",
        account_email: "",
        error_message:
          "This workspace has no associated Imbue account. Associate an account on the workspace's settings page, then come back here.",
      },
    );

    await model.mint();

    expect(sent).toEqual([]);
    expect(model.mintError).toEqual({
      message:
        "This workspace has no associated Imbue account. Associate one on the workspace's settings page first.",
      details: "",
    });
    expect(model.credentialBlob).toBe("");
    expect(model.isMinting).toBe(false);
  });
});
