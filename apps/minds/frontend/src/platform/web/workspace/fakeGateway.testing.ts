// A workspace's share gateway for the web adapter's own tests: what
// `/_health` answers this browser, what a frame that runs the sign-in handoff
// does, and what the shell and the machine behind the gateway answer a
// request the gateway lets through.

import { jsonResponse } from "../../../testing";
import {
  OWNER_USER_ID,
  SHELL_LABEL,
  WORKSPACE_DOMAIN,
} from "../fakeConnector.testing";
import { EXPECTED_USER_ID_PARAMETER } from "./expectedUser";

/** Who the gateway takes this browser for. */
export type GatewaySession = "NONE" | "OWNER" | "VISITOR";

/** The account a `VISITOR` session is: another account this browser was
 * signed in to, which does not own the workspace. */
export const VISITOR_USER_ID = "user-visitor-8842";

export interface WorkspaceRequest {
  readonly method: string;
  readonly url: string;
  readonly init: RequestInit;
}

export const SHELL_ORIGIN = `https://${SHELL_LABEL}.${WORKSPACE_DOMAIN}`;
/** The label the workspace's shell is registered under, where it differs
 * from the one a visitor enters through. */
export const SERVICE_LABELS = {
  system_interface: SHELL_LABEL,
  chat: "chat-51b2",
};

/** The label the machine origin answers under, at a gateway that names one. */
export const MACHINE_LABEL = "machine-9c1d";
export const MACHINE_ORIGIN = `https://${MACHINE_LABEL}.${WORKSPACE_DOMAIN}`;

/** The label the gateway's own routes answer under. */
export const AUTH_LABEL = "auth-77aa";
export const GATEWAY_ORIGIN = `https://${AUTH_LABEL}.${WORKSPACE_DOMAIN}`;

export class FakeGateway {
  session: GatewaySession = "NONE";
  /** Whether anything answers at the workspace's address. */
  isUp = true;
  /** What loading an address in a frame does to the session: the handoff. */
  onFrame: () => void = () => {
    this.session = "OWNER";
  };
  /** What the shell answers a request the gateway lets through. */
  shellAnswer: (request: WorkspaceRequest) => Response | Promise<Response> =
    () =>
      jsonResponse({ schema: 1, template_ref: "minds-v9.9.9", operations: [] });
  /** What the gateway answers a request to its own routes. */
  gatewayAnswer: (request: WorkspaceRequest) => Response | Promise<Response> =
    () => jsonResponse({ error: "no such route" }, 404);
  /** What the machine origin answers a request the gateway lets through.
   * With no machine behind it, the gateway's proxy answers its own page. */
  machineAnswer: (request: WorkspaceRequest) => Response | Promise<Response> =
    () =>
      new Response("<html>bad gateway</html>", {
        status: 502,
        headers: { "Content-Type": "text/html" },
      });
  /** Whether the gateway names the label of its own routes to the owner. */
  isAuthLabelNamed = true;
  /** Whether the gateway is one that reads the account a frame names, and
   * so says whose a session is; an older one does neither. */
  isUserIdNamed = true;
  /** The labels the gateway names its services by, and its own routes by. */
  serviceLabels: Record<string, string> = SERVICE_LABELS;
  authLabel = AUTH_LABEL;
  readonly sent: WorkspaceRequest[] = [];
  readonly framesOpened: string[] = [];
  closedFrameCount = 0;

  lines(): string[] {
    return this.sent.map((request) => `${request.method} ${request.url}`);
  }

  healthAskCount(): number {
    return this.lines().filter((line) => line.endsWith("/_health")).length;
  }

  readonly fetchWorkspace = async (
    url: string,
    init: RequestInit,
  ): Promise<Response> => {
    const request = { method: init.method ?? "GET", url, init };
    this.sent.push(request);
    if (!this.isUp) throw new TypeError("Failed to fetch");
    if (new URL(url).pathname === "/_health") {
      if (this.session === "NONE") return new Response(null, { status: 204 });
      const isOwner = this.session === "OWNER";
      return jsonResponse({
        gateway: "ok",
        backend: "ok",
        owner: isOwner,
        ...(this.isUserIdNamed ? { user_id: this.sessionUserId() } : {}),
        ...(isOwner ? { services: this.serviceLabels } : {}),
        ...(isOwner && this.isAuthLabelNamed
          ? { auth_label: this.authLabel }
          : {}),
      });
    }
    if (this.session === "NONE")
      return new Response("authentication required", {
        status: 401,
        headers: { "Content-Type": "text/plain" },
      });
    const origin = new URL(url).origin;
    // The machine origin is admitted for the owner alone.
    if (origin === MACHINE_ORIGIN)
      return this.session === "OWNER"
        ? this.machineAnswer(request)
        : new Response("forbidden", {
            status: 403,
            headers: { "Content-Type": "text/html" },
          });
    return origin === GATEWAY_ORIGIN
      ? this.gatewayAnswer(request)
      : this.shellAnswer(request);
  };

  /** Name a machine origin among the services, and put `answer` behind it. */
  serveMachine(
    answer: (request: WorkspaceRequest) => Response | Promise<Response>,
  ): void {
    this.serviceLabels = { ...this.serviceLabels, machine: MACHINE_LABEL };
    this.machineAnswer = answer;
  }

  /** The account whose session the gateway holds, or null with none. */
  sessionUserId(): string | null {
    if (this.session === "NONE") return null;
    return this.session === "OWNER" ? OWNER_USER_ID : VISITOR_USER_ID;
  }

  readonly openHiddenFrame = (url: string): (() => void) => {
    this.framesOpened.push(url);
    // As the real gateway does: a frame is signed in when the browser holds
    // no session, or, at a gateway that reads it, when its address names an
    // account whose session the browser does not hold; any other frame just
    // loads.
    const named = this.isUserIdNamed
      ? new URL(url).searchParams.get(EXPECTED_USER_ID_PARAMETER)
      : null;
    const sessionUserId = this.sessionUserId();
    if (sessionUserId === null || (named !== null && named !== sessionUserId))
      this.onFrame();
    return () => {
      this.closedFrameCount += 1;
    };
  };
}
