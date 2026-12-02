import { isJsonArray, isJsonObject, isStringArray, memberOf, type JsonValue } from '../policy/json.js';
import { readDataFile, ServiceCatalogError } from '../policy/servicesCatalog.js';

/**
 * The verbs of the Studio API's routes over other workspaces, which a
 * `workspace` request asks for by name. They are read from the file the
 * gateway's extension and the desktop's backend read them from, so the three
 * cannot name different verbs.
 */

const WORKSPACE_PERMISSIONS_FILENAME = 'workspace_permissions.json';

export interface WorkspaceVerb {
  readonly method: string | readonly string[];
  /** `tree` for every path under the workspaces, `collection` for their root, `targeted` for one workspace's. */
  readonly kind: string;
  /** What follows a workspace's id in the path of a targeted verb, as a pattern. */
  readonly suffix: string | null;
}

export interface WorkspaceVerbs {
  /** The path every verb's route starts with. */
  readonly pathPrefix: string;
  readonly verbByName: ReadonlyMap<string, WorkspaceVerb>;
}

let loadedVerbs: WorkspaceVerbs | null = null;

function readVerb(value: JsonValue): readonly [string, WorkspaceVerb] {
  const name = isJsonObject(value) ? memberOf(value, 'permission') : undefined;
  const method = isJsonObject(value) ? memberOf(value, 'method') : undefined;
  const path = isJsonObject(value) ? memberOf(value, 'path') : undefined;
  const kind = isJsonObject(path) ? memberOf(path, 'kind') : undefined;
  const suffix = isJsonObject(path) ? memberOf(path, 'suffix') : undefined;
  const isMethodGiven = typeof method === 'string' ? method !== '' : isStringArray(method) && method.length > 0;
  if (
    typeof name !== 'string' ||
    typeof kind !== 'string' ||
    !isMethodGiven ||
    (typeof method !== 'string' && !isStringArray(method)) ||
    (kind === 'targeted' && typeof suffix !== 'string')
  ) {
    throw new ServiceCatalogError('A verb of the workspace permissions has no name, no method or no path.');
  }
  return [name, { method, kind, suffix: typeof suffix === 'string' ? suffix : null }];
}

export function loadWorkspaceVerbs(): WorkspaceVerbs {
  if (loadedVerbs === null) {
    const file = readDataFile(WORKSPACE_PERMISSIONS_FILENAME);
    const pathPrefix = isJsonObject(file) ? memberOf(file, 'path_prefix') : undefined;
    const verbs = isJsonObject(file) ? memberOf(file, 'verbs') : undefined;
    if (typeof pathPrefix !== 'string' || pathPrefix === '' || !isJsonArray(verbs) || verbs.length === 0) {
      throw new ServiceCatalogError('The workspace permissions name no path prefix or no verb.');
    }
    loadedVerbs = { pathPrefix, verbByName: new Map(verbs.map(readVerb)) };
  }
  return loadedVerbs;
}

export function isWorkspaceVerb(name: string): boolean {
  return loadWorkspaceVerbs().verbByName.has(name);
}
