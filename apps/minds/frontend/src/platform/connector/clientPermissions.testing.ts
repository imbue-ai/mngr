// The connector as it keeps an account's client-permission documents, for a
// test of the account's decisions about what each workspace may use.

import { forwardedResponse } from "../../testing";
import type { PlatformAdapter } from "../adapter";
import type { Fetcher } from "../result";
import type { ConnectorClient } from "./client";
import type { ConnectorClientPermissions } from "./clientPermissions";

const DOCUMENTS_PATH = "/sync/documents/client_permissions";

/** The write of the account's document for the workspace `workspaceId`. */
export function decisionsWrite(workspaceId: string): string {
  return `PUT ${DOCUMENTS_PATH}/${workspaceId}`;
}

/** One of the account's documents as the connector stores it. */
export interface StoredPermissionsDocument {
  kind: string;
  doc_id: string;
  metadata: unknown;
  state: string;
  revision: number;
  document_format: number;
  [field: string]: unknown;
}

/** A connector that keeps the account's client-permission documents by the
 * real one's rules: a write lands only at the revision after the stored one,
 * and never below the stored document's format. */
export class FakeClientPermissionsConnector {
  readonly sent: { line: string; body: unknown }[] = [];
  readonly documents = new Map<string, StoredPermissionsDocument>();

  readonly fetcher: Fetcher = (path, init) => {
    const method = init?.method ?? "GET";
    const body =
      typeof init?.body === "string" && init.body !== ""
        ? (JSON.parse(init.body) as unknown)
        : null;
    this.sent.push({ line: `${method} ${path}`, body });
    if (method === "GET" && path === DOCUMENTS_PATH)
      return Promise.resolve(
        forwardedResponse({ documents: [...this.documents.values()] }),
      );
    if (path.startsWith(`${DOCUMENTS_PATH}/`) && body !== null)
      return Promise.resolve(this.put(body as StoredPermissionsDocument));
    return Promise.resolve(forwardedResponse({ detail: "Not Found" }, 404));
  };

  lines(): string[] {
    return this.sent.map((each) => each.line);
  }

  /** A document as another client of the account stored it. */
  store(
    workspaceId: string,
    metadata: unknown,
    fields: Partial<StoredPermissionsDocument> = {},
  ): void {
    const stored = this.documents.get(workspaceId);
    this.documents.set(workspaceId, {
      kind: "client_permissions",
      doc_id: workspaceId,
      metadata,
      encrypted_payload: null,
      state: "active",
      revision: (stored?.revision ?? 0) + 1,
      document_format: 1,
      created_at: "2026-12-01T00:00:00+00:00",
      updated_at: "2026-12-01T00:00:00+00:00",
      deleted_at: null,
      ...fields,
    });
  }

  private put(pushed: StoredPermissionsDocument): Response {
    const stored = this.documents.get(pushed.doc_id) ?? null;
    const refusal = (code: string): Response =>
      forwardedResponse({ detail: { code, message: code, stored } }, 409);
    if (stored !== null && pushed.document_format < stored.document_format)
      return refusal("document_format_too_new");
    if (pushed.revision !== (stored?.revision ?? 0) + 1)
      return refusal("revision_conflict");
    const written = { ...stored, ...pushed };
    this.documents.set(pushed.doc_id, written);
    return forwardedResponse(written);
  }
}

/** `platform` with every account's connector keeping its client permissions
 * in `permissions`, as the web's connectors keep them. */
export function keepingClientPermissionsIn(
  platform: PlatformAdapter,
  permissions: ConnectorClientPermissions,
): PlatformAdapter {
  const connector = (accountId: string): ConnectorClient | null => {
    const client = platform.connector(accountId);
    return client === null
      ? null
      : { ...client, clientPermissions: permissions };
  };
  return Object.create(platform, {
    connector: { value: connector },
  }) as PlatformAdapter;
}
