// Whether an answer has the shape the front end reads it in. An answer is
// JSON a machine or the backend wrote, so it is checked once, where it comes
// in, and everything behind the machine client reads typed values.
//
// A shape names the members the front end reads. An answer may hold more: a
// newer doorway may say more, and what this build does not read it does not
// check.

import type {
  BrowserStateExportAnswer,
  BrowserStateImportAnswer,
  CredentialsCheckAnswer,
  CredentialsSignInAnswer,
  DeviceGrantsAnswer,
  DeviceGrantsWriteAnswer,
  MachineCatalog,
  MachineRequestResolveAnswer,
  MachineRequestsAnswer,
  MachineSnapshot,
  MachineUpdate,
  MaybeSnapshotAnswer,
  OperationError,
  RequestGetAnswer,
  RequestsListAnswer,
  ServicesRegisterAnswer,
  SnapshotAnswer,
} from "./operations";

/** Whether a value has one shape. `placeholder`, when given, is a value that
 * stands for any other: the cases a doorway and the backend share write a
 * value no implementation is held to that way. */
export type Shape<T> = (value: unknown, placeholder?: unknown) => value is T;

function isRecord(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function leaf<T>(test: (value: unknown) => boolean): Shape<T> {
  return (value, placeholder): value is T =>
    (placeholder !== undefined && value === placeholder) || test(value);
}

const text = leaf<string>((value) => typeof value === "string");
const flag = leaf<boolean>((value) => typeof value === "boolean");
const count = leaf<number>((value) => typeof value === "number");
const anyObject = leaf<Record<string, unknown>>(isRecord);

function nullable<T>(shape: Shape<T>): Shape<T | null> {
  return (value, placeholder): value is T | null =>
    value === null || shape(value, placeholder);
}

function optional<T>(shape: Shape<T>): Shape<T | undefined> {
  return (value, placeholder): value is T | undefined =>
    value === undefined || shape(value, placeholder);
}

function listOf<T>(shape: Shape<T>): Shape<readonly T[]> {
  return (value, placeholder): value is readonly T[] =>
    (placeholder !== undefined && value === placeholder) ||
    (Array.isArray(value) && value.every((item) => shape(item, placeholder)));
}

function objectOf<T>(members: { [K in keyof T]-?: Shape<T[K]> }): Shape<T> {
  const names = Object.keys(members) as (keyof T & string)[];
  return (value, placeholder): value is T =>
    (placeholder !== undefined && value === placeholder) ||
    (isRecord(value) &&
      names.every((name) => members[name](value[name], placeholder)));
}

const ownPermissions = listOf(
  objectOf({ name: text, is_granted: flag, is_defined: flag }),
);

const snapshot: Shape<MachineSnapshot> = objectOf<
  Omit<MachineSnapshot, "grants_before_split">
>({
  catalog_version: text,
  is_store_shared: flag,
  policy_format: text,
  accounts: listOf(
    objectOf({ service: text, account: text, credential_type: text }),
  ),
  grants: listOf(
    objectOf({ scope: text, account: text, permissions: listOf(text) }),
  ),
  limited_grants: optional(
    listOf(
      objectOf({
        scope: text,
        account: text,
        permissions: listOf(text),
        remaining_uses: count,
      }),
    ),
  ),
  own_permissions: ownPermissions,
  routes: listOf(objectOf({ service: text, route: listOf(text) })),
});

/** The computers a request was addressed to: every one, or the ones named. */
const addressedDevices: Shape<"*" | readonly string[]> = (
  value,
  placeholder,
): value is "*" | readonly string[] =>
  value === "*" || listOf(text)(value, placeholder);

const catalog: Shape<MachineCatalog> = objectOf<MachineCatalog>({
  version: text,
  services: listOf(
    objectOf({
      name: text,
      display_name: text,
      kind: text,
      scopes: listOf(
        objectOf({
          scope: text,
          display_name: text,
          description: nullable(text),
          permissions: listOf(
            objectOf({
              name: text,
              description: nullable(text),
              is_implicit: flag,
            }),
          ),
        }),
      ),
      sign_in: objectOf({
        is_browser_supported: flag,
        is_system_browser_supported: flag,
        credential_fields: listOf(text),
      }),
      registration: nullable(
        objectOf({
          origin: text,
          login: nullable(objectOf({ url: text, flow: text, flow_params: anyObject })),
          credential_header: nullable(text),
        }),
      ),
    }),
  ),
});

const permissionRequest = objectOf({
  request_id: text,
  workspace_id: text,
  workspace_name: text,
  workspace_accent: text,
  agent_id: text,
  kind: text,
  payload: anyObject,
  rationale: text,
  created_at: nullable(text),
  refusal_notice: nullable(
    objectOf({ message: text, detail: text, remedy: nullable(text) }),
  ),
  is_kept_on_machine: flag,
  devices: optional(nullable(addressedDevices)),
});

export const isMachineSnapshot = snapshot;
export const isMachineCatalog = catalog;

export const isSnapshotAnswer: Shape<SnapshotAnswer> = objectOf<SnapshotAnswer>({
  snapshot,
});

export const isMaybeSnapshotAnswer: Shape<MaybeSnapshotAnswer> =
  objectOf<MaybeSnapshotAnswer>({ snapshot: nullable(snapshot) });

export const isCredentialsCheckAnswer: Shape<CredentialsCheckAnswer> =
  objectOf<CredentialsCheckAnswer>({
    accounts: listOf(objectOf({ account: text, status: text })),
  });

export const isCredentialsSignInAnswer: Shape<CredentialsSignInAnswer> =
  objectOf<CredentialsSignInAnswer>({
    snapshot: nullable(snapshot),
    account: text,
  });

export const isServicesRegisterAnswer: Shape<ServicesRegisterAnswer> =
  objectOf<ServicesRegisterAnswer>({ snapshot, service: text });

export const isRequestsListAnswer: Shape<RequestsListAnswer> =
  objectOf<RequestsListAnswer>({ requests: listOf(permissionRequest) });

export const isRequestGetAnswer: Shape<RequestGetAnswer> =
  objectOf<RequestGetAnswer>({
    request: permissionRequest,
    detail: nullable(anyObject),
  });

export const isDeviceGrantsAnswer: Shape<DeviceGrantsAnswer> =
  objectOf<DeviceGrantsAnswer>({ own_permissions: nullable(ownPermissions) });

export const isDeviceGrantsWriteAnswer: Shape<DeviceGrantsWriteAnswer> =
  objectOf<DeviceGrantsWriteAnswer>({
    snapshot: nullable(snapshot),
    own_permissions: nullable(ownPermissions),
  });

export const isMachineRequestsAnswer: Shape<MachineRequestsAnswer> =
  objectOf<MachineRequestsAnswer>({
    pending: listOf(
      objectOf({
        request_id: text,
        agent_id: text,
        kind: text,
        payload: anyObject,
        rationale: text,
        created_at: text,
        devices: nullable(addressedDevices),
      }),
    ),
    resolved: listOf(
      objectOf({
        request_id: text,
        agent_id: text,
        kind: text,
        verdict: text,
        resolved_at: text,
      }),
    ),
  });

export const isMachineRequestResolveAnswer: Shape<MachineRequestResolveAnswer> =
  isSnapshotAnswer;

export const isBrowserStateExportAnswer: Shape<BrowserStateExportAnswer> =
  objectOf<BrowserStateExportAnswer>({
    choice: text,
    browser_state: nullable(text),
    is_trimmed: flag,
  });

export const isBrowserStateImportAnswer: Shape<BrowserStateImportAnswer> =
  objectOf<BrowserStateImportAnswer>({ snapshot, choice: text });

export const isMachineUpdate: Shape<MachineUpdate> = objectOf<MachineUpdate>({
  installed_version: text,
  activity: text,
  last_run: nullable(
    objectOf({
      target_version: text,
      from_version: text,
      channel: text,
      started_at: text,
      finished_at: nullable(text),
      outcome: nullable(text),
      reason: nullable(text),
      is_way_back_kept: flag,
      log_tail: text,
    }),
  ),
});

/** An answer that says only that the thing was done. */
export const isEmptyAnswer: Shape<Record<string, unknown>> = anyObject;

export const isOperationError: Shape<OperationError> = objectOf<OperationError>({
  code: text,
  error: text,
  detail: nullable(text),
});
