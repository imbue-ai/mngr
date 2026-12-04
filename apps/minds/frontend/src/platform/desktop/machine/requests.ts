import { jsonPost, readAnswer } from "../../machine/sender";
import type { KeptMachineRequests, MachineRequests } from "../../machine/requests";
import {
  isEmptyAnswer,
  isRequestGetAnswer,
  isRequestsListAnswer,
} from "../../machine/shapes";
import { segment } from "../paths";
import type { DesktopTransport } from "../transport";
import { machineRoutePrefix } from "./backendSender";

export function createDesktopRequests(
  transport: DesktopTransport,
): Omit<MachineRequests, keyof KeptMachineRequests> {
  const requestPath = (workspaceId: string, requestId: string): string =>
    `${machineRoutePrefix(workspaceId)}/requests/${segment(requestId)}`;
  return {
    list: async () =>
      readAnswer(
        await transport.request("/ui/api/requests", {
          credentials: "same-origin",
        }),
        isRequestsListAnswer,
      ),
    // The backend answers `list` itself, with every request there is.
    hasReadPending: () => true,
    get: async (workspaceId, requestId) =>
      readAnswer(
        await transport.json(requestPath(workspaceId, requestId)),
        isRequestGetAnswer,
      ),
    // CLEANUP: delete `resolve` with the backend's requests/<id>/resolve route, in phase 14 of
    // specs/web-desktop-consolidation/spec.md, once every machine keeps and answers its own requests.
    resolve: async (workspaceId, requestId, verdict) =>
      readAnswer(
        await transport.json(`${requestPath(workspaceId, requestId)}/resolve`, {
          ...jsonPost(verdict),
          keepalive: verdict.verdict === "DENIED",
        }),
        isEmptyAnswer,
      ),
    resolutions: (workspaceId) =>
      transport.request(
        `/ui/api/inbox/resolutions?workspace=${encodeURIComponent(workspaceId)}`,
        { credentials: "same-origin" },
      ),
    grant: (requestId, choices) =>
      transport.request(`/requests/${segment(requestId)}/grant`, {
        credentials: "same-origin",
        method: "POST",
        body: choices,
      }),
    deny: (requestId) =>
      transport.request(`/requests/${segment(requestId)}/deny`, {
        credentials: "same-origin",
        method: "POST",
        keepalive: true,
      }),
  };
}
