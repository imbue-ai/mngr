// The brand marks of the services a workspace can be connected to, bundled
// from the one directory the backend also serves to workspaces
// (desktop_client/static/service_icons): there is a single copy of each mark.

const MARK_URL_BY_PATH = import.meta.glob<string>(
  "../../imbue/minds/desktop_client/static/service_icons/*.svg",
  { query: "?url", import: "default", eager: true },
);

const MARK_FILE_SUFFIX = ".svg";

const MARK_URL_BY_FILE_NAME: ReadonlyMap<string, string> = new Map(
  Object.entries(MARK_URL_BY_PATH).map(([path, url]) => [
    path.slice(path.lastIndexOf("/") + 1, -MARK_FILE_SUFFIX.length),
    url,
  ]),
);

/** Where the mark file of that name is served, or null when there is none. */
export function serviceMarkUrl(fileName: string): string | null {
  return MARK_URL_BY_FILE_NAME.get(fileName) ?? null;
}
