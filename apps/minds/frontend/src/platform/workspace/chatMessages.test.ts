import { describe, expect, it } from "vitest";
import { forwardedResponse, platformOverFetch } from "../../testing";
import { PASSTHROUGH_HEADER } from "../desktop/transport";
import { createRouteChatMessages } from "./chatMessages";
import { createWorkspaceRoutes } from "./routes";

const WORKSPACE = "agent-" + "a".repeat(32);
const CHAT = "agent-" + "b".repeat(32);
const NOTICE = "Your permission request for Slack was granted. (resolution: granted, request_id: req-1)";
const MESSAGE = { text: NOTICE, messageId: "permission-req-1-granted" };

interface Sent {
  path: string;
  method: string;
  body: unknown;
  isPassthrough: boolean;
}

function desktop(answer: () => Response | Promise<Response>) {
  const sent: Sent[] = [];
  const platform = platformOverFetch(async (path, init) => {
    sent.push({
      path,
      method: init?.method ?? "GET",
      body: typeof init?.body === "string" ? (JSON.parse(init.body) as unknown) : null,
      isPassthrough: new Headers(init?.headers).get(PASSTHROUGH_HEADER) === "1",
    });
    return answer();
  });
  return { chatMessages: platform.workspace.chatMessages, sent };
}

describe("a message sent to one of a workspace's chats", () => {
  it("is posted to the chat app's send route, under the chat's id, with the id that names the send", async () => {
    const { chatMessages, sent } = desktop(() => forwardedResponse({ status: "ok" }));

    const result = await chatMessages.send(WORKSPACE, CHAT, MESSAGE);

    expect(result).toEqual({ ok: true, status: 200, body: { status: "ok" } });
    expect(sent).toEqual([
      {
        path: `/ui/api/passthrough/workspace/${WORKSPACE}/chat/api/chats/${CHAT}/message`,
        method: "POST",
        body: { message: NOTICE, message_id: "permission-req-1-granted" },
        isPassthrough: true,
      },
    ]);
  });

  it("escapes a chat id that is no single path segment", async () => {
    const { chatMessages, sent } = desktop(() => forwardedResponse({ status: "ok" }));

    await chatMessages.send(WORKSPACE, "../settings", MESSAGE);

    expect(sent[0].path).toBe(`/ui/api/passthrough/workspace/${WORKSPACE}/chat/api/chats/..%2Fsettings/message`);
  });

  it("counts a send the chat app holds for a chat between agents as sent", async () => {
    const { chatMessages } = desktop(() => forwardedResponse({ status: "held", phase: null }, 202));

    const result = await chatMessages.send(WORKSPACE, CHAT, MESSAGE);

    expect(result.ok).toBe(true);
  });

  it("answers the chat app's refusal, and a workspace that was not reached, as failures after one request", async () => {
    const refused = desktop(() => forwardedResponse({ detail: "No chat by that id." }, 404));
    const unreached = desktop(() => Promise.reject(new TypeError("Failed to fetch")));

    const notFound = await refused.chatMessages.send(WORKSPACE, CHAT, MESSAGE);
    const unanswered = await unreached.chatMessages.send(WORKSPACE, CHAT, MESSAGE);

    expect([notFound.ok, notFound.status]).toEqual([false, 404]);
    expect([unanswered.ok, unanswered.status]).toEqual([false, 0]);
    expect(refused.sent).toHaveLength(1);
    expect(unreached.sent).toHaveLength(1);
  });
});

/** The message route over a workspace's own routes, as a page a server
 * serves sends through it: `operations` are the ones the workspace's status
 * names, and `answer` is what its shell answers the route. */
function served(operations: string[], answer: () => Response | Promise<Response>) {
  const sent: { path: string; method: string; body: unknown; contentType: string | null }[] = [];
  const routes = createWorkspaceRoutes(
    () => async (path, init) => {
      if (path === "/api/workspace/status")
        return new Response(JSON.stringify({ schema: 1, operations }), { status: 200 });
      sent.push({
        path,
        method: init?.method ?? "GET",
        body: typeof init?.body === "string" ? (JSON.parse(init.body) as unknown) : null,
        contentType: new Headers(init?.headers).get("Content-Type"),
      });
      return answer();
    },
    () => null,
    "RELOAD_PAGE",
  );
  return { chatMessages: createRouteChatMessages(routes), sent };
}

const NAMED = ["chats.message.send"];

function shellAnswer(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
}

describe("a message sent to a chat through the workspace's own routes", () => {
  it("is posted to the shell's route for the chat, with the message and the id that names the send, and nothing else", async () => {
    const { chatMessages, sent } = served(NAMED, () => shellAnswer({ status: "queued" }));

    const result = await chatMessages.send(WORKSPACE, CHAT, MESSAGE);

    expect(result).toEqual({ ok: true, status: 200, body: { status: "queued" } });
    expect(sent).toEqual([
      {
        path: `/api/workspace/chats/${CHAT}/message`,
        method: "POST",
        body: { message: NOTICE, message_id: "permission-req-1-granted" },
        contentType: "application/json",
      },
    ]);
  });

  it("escapes a chat id that is no single path segment", async () => {
    const { chatMessages, sent } = served(NAMED, () => shellAnswer({ status: "queued" }));

    await chatMessages.send(WORKSPACE, "../settings", MESSAGE);

    expect(sent[0].path).toBe("/api/workspace/chats/..%2Fsettings/message");
  });

  it("counts a send the chat app holds for a chat between agents as sent", async () => {
    const { chatMessages } = served(NAMED, () => shellAnswer({ status: "held", phase: null }, 202));

    expect(await chatMessages.send(WORKSPACE, CHAT, MESSAGE)).toMatchObject({ ok: true, status: 202 });
  });

  it("sends nothing to a workspace whose template is from before the route, and answers that it was not sent", async () => {
    const { chatMessages, sent } = served(["suggestions.read"], () => shellAnswer({ status: "queued" }));

    const result = await chatMessages.send(WORKSPACE, CHAT, MESSAGE);

    expect(result).toMatchObject({ ok: false, status: 404 });
    expect(sent).toEqual([]);
  });

  it.each([
    { name: "the chat app refused it", status: 409, body: { detail: "the chat is closed", kind: "CLOSED" } },
    { name: "whoever asked is not the owner", status: 403, body: { detail: "owner only", code: "OWNER_ONLY" } },
    { name: "the chat app is not running", status: 503, body: { detail: "no chat app", code: "CHAT_UNAVAILABLE" } },
    { name: "the chat app failed", status: 500, body: { detail: "boom" } },
    // A workspace's routes answer 404 where they have no such route, so the status is read again before this
    // one is believed: the workspace still names the operation.
    { name: "the chat app knows no such chat", status: 404, body: { detail: "Chat not found: chat-1" } },
  ])("answers a failure when $name", async ({ status, body }) => {
    const { chatMessages } = served(NAMED, () => shellAnswer(body, status));

    const result = await chatMessages.send(WORKSPACE, CHAT, MESSAGE);

    expect(result).toMatchObject({ ok: false, status });
  });

  it("answers what a request nobody answered does for a workspace that was not reached", async () => {
    const { chatMessages } = served(NAMED, () => Promise.reject(new Error("The workspace is not answering.")));

    expect(await chatMessages.send(WORKSPACE, CHAT, MESSAGE)).toEqual({
      ok: false,
      status: 0,
      body: null,
      answeredBy: "nobody",
    });
  });
});
