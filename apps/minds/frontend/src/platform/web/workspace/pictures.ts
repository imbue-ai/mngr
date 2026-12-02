// A workspace's apps and pictures on the web: the apps the home page lists,
// each app's icon, and the wallpaper a workspace's card is painted with.
// The Sharing page draws an icon beside each app it lists, the system's own
// among them, from the same read.
//
// The desktop's backend reads all three from the workspace and serves the
// pictures to the page. The web has no backend, and a workspace refuses an
// image that a page of another site asks for, so the page's own code reads
// them through two workspace routes, with the workspace's session, and draws
// from what it read: an icon as an image whose address holds the markup (a
// `data:` address, so nothing in the markup runs), and the wallpaper from a
// local address made of the bytes (a `blob:` address).

import DOMPurify from "dompurify";
import type { UiWorkspaceApp } from "../../../generated/ui";
import type { Fetcher, RequestResult } from "../../result";
import type { WorkspaceImages } from "../../workspace/images";
import type { WorkspaceRoutes } from "../../workspace/routes";

const APPS_PATH = "/api/workspace/apps";
const WALLPAPER_PATH = "/api/workspace/wallpaper";
const HTTP_OK = 200;
const HTTP_NO_CONTENT = 204;
// What a shell may answer for a wallpaper, as the desktop's backend takes it
// (`ACCEPTED_WALLPAPER_CONTENT_TYPES` and `MAX_WALLPAPER_BYTES` in
// `wallpaper_cache.py`): anything else is not drawn.
export const ACCEPTED_WALLPAPER_CONTENT_TYPES: readonly string[] = [
  "image/png",
  "image/jpeg",
  "image/webp",
];
export const MAX_WALLPAPER_BYTES = 8 * 1024 * 1024;

/** The length of the digest a picture's version is, as the desktop's rows
 * carry one (`content_version` in the backend's wallpaper cache). */
const VERSION_DIGEST_LENGTH = 12;

// The backend's rule for an icon it serves (`accepted_service_icon` in
// imbue/minds/desktop_client/ui_api_options.py), so both clients show an
// icon for the same markup.
const MAX_ICON_LENGTH = 16384;
const FORBIDDEN_ICON_SUBSTRINGS: readonly string[] = [
  "<script",
  "<style",
  "<foreignobject",
  "javascript:",
  "<!",
  "<?",
];
const ICON_EVENT_HANDLER_PATTERN = /<[^>]*\son[a-z]+\s*=/i;
// What an icon has no use for and could reach off the page with.
const FORBIDDEN_ICON_TAGS: readonly string[] = [
  "script",
  "style",
  "a",
  "image",
  "iframe",
  "foreignObject",
];
const SVG_NAMESPACE = "http://www.w3.org/2000/svg";

/** `rawIcon` when the desktop's backend would serve it as an app's icon,
 * else "". */
export function acceptedIconMarkup(rawIcon: string): string {
  const icon = rawIcon.trim();
  if (icon === "" || icon.length > MAX_ICON_LENGTH) return "";
  if (!icon.startsWith("<svg") || !icon.endsWith(">")) return "";
  const lowered = icon.toLowerCase();
  if (FORBIDDEN_ICON_SUBSTRINGS.some((each) => lowered.includes(each)))
    return "";
  if (ICON_EVENT_HANDLER_PATTERN.test(icon)) return "";
  return icon;
}

/** An app's icon as a standalone SVG document the page may draw as an image,
 * or "" for markup that is not a usable icon. The markup is untrusted
 * workspace content: it passes the backend's rule, and is then parsed and
 * cleaned by the browser's own parser. A page with no parser draws none. */
export function iconDocumentOf(rawIcon: string): string {
  const accepted = acceptedIconMarkup(rawIcon);
  if (accepted === "" || !DOMPurify.isSupported) return "";
  const fragment = DOMPurify.sanitize(accepted, {
    USE_PROFILES: { svg: true, svgFilters: true },
    FORBID_TAGS: [...FORBIDDEN_ICON_TAGS],
    RETURN_DOM_FRAGMENT: true,
  });
  const root = fragment.firstElementChild;
  if (
    root === null ||
    fragment.childElementCount !== 1 ||
    root.namespaceURI !== SVG_NAMESPACE ||
    root.tagName.toLowerCase() !== "svg"
  )
    return "";
  return new XMLSerializer().serializeToString(root);
}

async function versionOf(content: BufferSource): Promise<string> {
  const digest = await crypto.subtle.digest("SHA-256", content);
  return [...new Uint8Array(digest)]
    .map((byte) => byte.toString(16).padStart(2, "0"))
    .join("")
    .slice(0, VERSION_DIGEST_LENGTH);
}

interface KeptApp {
  readonly app: UiWorkspaceApp;
  /** The icon's document; "" when the app has no usable icon. */
  readonly iconDocument: string;
}

interface KeptWallpaper {
  readonly version: string;
  /** The local address the page draws the image from. */
  readonly address: string;
}

interface AppsRead {
  /** Whether the workspace answered, whether or not it serves the route. */
  readonly isAnswered: boolean;
  /** Whether what is kept of the workspace's apps changed. */
  readonly isChanged: boolean;
}

export interface WorkspacePicturesDeps {
  readonly routes: Pick<WorkspaceRoutes, "call" | "pathFor">;
  /** How a request reaches a workspace's shell, with its session. */
  readonly shellFetcher: (workspaceId: string) => Fetcher;
  /** Makes a local address of an image's bytes, and gives one up. The
   * running page's are the browser's own. */
  readonly createObjectUrl?: (image: Blob) => string;
  readonly revokeObjectUrl?: (address: string) => void;
  /** Called when what is kept of a workspace changed. */
  readonly onChanged?: () => void;
}

export interface WorkspacePictures {
  /** Read the workspace's apps and its wallpaper, and keep what it
   * answered. A read that is not answered leaves what was kept. */
  read(workspaceId: string): Promise<void>;
  /** Whether the workspace has answered a read since the tab opened, or is
   * being read now. One that was asked and did not answer has not. */
  hasRead(workspaceId: string): boolean;
  /** Whether the workspace has said what its apps are since the tab opened,
   * whether or not it serves the route. One being read now has not. */
  hasReadApps(workspaceId: string): boolean;
  /** The workspace's own apps as last read, in the registry's order. */
  appsOf(workspaceId: string): readonly UiWorkspaceApp[];
  /** The icon markup of each app the workspace lists, by the app's name,
   * the system's own apps among them: what the desktop's backend would serve
   * as the app's icon, for a page that cleans it before drawing it. A
   * workspace that has not answered its apps yet is asked first; one that
   * does not answer has none. */
  iconsOf(workspaceId: string): Promise<Readonly<Record<string, string>>>;
  /** The version of the workspace's wallpaper as last read; "" for none. */
  wallpaperVersionOf(workspaceId: string): string;
  /** Drop what is kept of a workspace that was destroyed, and give up the
   * local address of its wallpaper, which holds the image until then. */
  forget(workspaceId: string): void;
  readonly images: WorkspaceImages;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

export function createWorkspacePictures(
  deps: WorkspacePicturesDeps,
): WorkspacePictures {
  const createObjectUrl =
    deps.createObjectUrl ?? ((image: Blob) => URL.createObjectURL(image));
  const revokeObjectUrl =
    deps.revokeObjectUrl ?? ((address: string) => URL.revokeObjectURL(address));
  const apps = new Map<string, readonly KeptApp[]>();
  const icons = new Map<string, Readonly<Record<string, string>>>();
  const wallpapers = new Map<string, KeptWallpaper>();
  const reads = new Map<string, Promise<void>>();
  const appReads = new Map<string, Promise<AppsRead>>();
  // The workspaces that have answered a read, whether or not they serve the
  // routes. An ask for a workspace's icons alone is not one: its wallpaper
  // is still to be read.
  const answeredIds = new Set<string>();

  async function readApps(workspaceId: string): Promise<AppsRead> {
    const call = await deps.routes.call<{ apps?: unknown }>(workspaceId, {
      operation: "apps.read",
      method: "GET",
      path: APPS_PATH,
    });
    const isAnswered = call.reach !== "NOT_REACHED";
    const listed = call.answer?.apps;
    if (call.reach !== "SERVED" || !Array.isArray(listed))
      return { isAnswered, isChanged: false };
    const kept: KeptApp[] = [];
    const markups: Record<string, string> = {};
    for (const each of listed) {
      if (!isRecord(each)) continue;
      const { name, label, display_name, is_system, icon } = each;
      if (typeof name !== "string" || name === "") continue;
      const markup = typeof icon === "string" ? acceptedIconMarkup(icon) : "";
      if (markup !== "") markups[name] = markup;
      // The system's own apps are part of the workspace, not apps built on it.
      if (is_system !== false) continue;
      const iconDocument = typeof icon === "string" ? iconDocumentOf(icon) : "";
      kept.push({
        app: {
          name,
          display_name:
            typeof display_name === "string" && display_name !== ""
              ? display_name
              : name,
          label: typeof label === "string" ? label : "",
          icon_version:
            iconDocument === ""
              ? ""
              : await versionOf(new TextEncoder().encode(iconDocument)),
        },
        iconDocument,
      });
    }
    const isChanged =
      JSON.stringify(kept) !== JSON.stringify(apps.get(workspaceId) ?? []);
    apps.set(workspaceId, kept);
    icons.set(workspaceId, markups);
    return { isAnswered, isChanged };
  }

  /** One read of the workspace's apps at a time, whoever asks for it.
   * Whether it changed what is kept is answered to the caller that started
   * it alone, so a change is told once. */
  function readAppsOnce(workspaceId: string): Promise<AppsRead> {
    const underWay = appReads.get(workspaceId);
    if (underWay !== undefined)
      return underWay.then((found) => ({ ...found, isChanged: false }));
    const started = readApps(workspaceId).finally(() =>
      appReads.delete(workspaceId),
    );
    appReads.set(workspaceId, started);
    return started;
  }

  function dropWallpaper(workspaceId: string): boolean {
    const kept = wallpapers.get(workspaceId);
    if (kept === undefined) return false;
    revokeObjectUrl(kept.address);
    wallpapers.delete(workspaceId);
    return true;
  }

  async function readWallpaper(workspaceId: string): Promise<boolean> {
    const way = await deps.routes.pathFor(workspaceId, "wallpaper.read");
    if (way.path !== "ROUTE") return false;
    let response: Response;
    try {
      response = await deps.shellFetcher(workspaceId)(WALLPAPER_PATH, {
        method: "GET",
      });
    } catch {
      return false;
    }
    // The first desktop wears its theme's default: there is no image.
    if (response.status === HTTP_NO_CONTENT) return dropWallpaper(workspaceId);
    if (response.status !== HTTP_OK) return false;
    const contentType = (response.headers.get("Content-Type") ?? "")
      .split(";", 1)[0]
      .trim()
      .toLowerCase();
    if (!ACCEPTED_WALLPAPER_CONTENT_TYPES.includes(contentType)) return false;
    // A length the answer does not name reads as 0 here, and the body's own
    // length is checked below.
    const declaredLength = Number(response.headers.get("Content-Length") ?? "");
    if (declaredLength > MAX_WALLPAPER_BYTES) return false;
    let bytes: ArrayBuffer;
    try {
      bytes = await response.arrayBuffer();
    } catch {
      // The image stopped arriving partway: what was kept stands.
      return false;
    }
    if (bytes.byteLength > MAX_WALLPAPER_BYTES) return false;
    const version = await versionOf(bytes);
    if (wallpapers.get(workspaceId)?.version === version) return false;
    dropWallpaper(workspaceId);
    wallpapers.set(workspaceId, {
      version,
      address: createObjectUrl(new Blob([bytes], { type: contentType })),
    });
    return true;
  }

  function read(workspaceId: string): Promise<void> {
    const underWay = reads.get(workspaceId);
    if (underWay !== undefined) return underWay;
    const started = Promise.all([
      readAppsOnce(workspaceId),
      readWallpaper(workspaceId),
    ])
      .then(([appsRead, isWallpaperChanged]) => {
        if (appsRead.isAnswered) answeredIds.add(workspaceId);
        if (appsRead.isChanged || isWallpaperChanged) deps.onChanged?.();
      })
      .finally(() => reads.delete(workspaceId));
    reads.set(workspaceId, started);
    return started;
  }

  return {
    read,
    hasRead: (workspaceId) =>
      answeredIds.has(workspaceId) || reads.has(workspaceId),
    hasReadApps: (workspaceId) =>
      answeredIds.has(workspaceId) || apps.has(workspaceId),
    appsOf: (workspaceId) =>
      (apps.get(workspaceId) ?? []).map((kept) => kept.app),
    async iconsOf(workspaceId) {
      if (
        !icons.has(workspaceId) &&
        (await readAppsOnce(workspaceId)).isChanged
      )
        deps.onChanged?.();
      return icons.get(workspaceId) ?? {};
    },
    wallpaperVersionOf: (workspaceId) =>
      wallpapers.get(workspaceId)?.version ?? "",
    forget(workspaceId) {
      dropWallpaper(workspaceId);
      apps.delete(workspaceId);
      icons.delete(workspaceId);
      answeredIds.delete(workspaceId);
    },
    images: {
      appIconUrl(workspaceId, appName) {
        const kept = (apps.get(workspaceId) ?? []).find(
          (each) => each.app.name === appName,
        );
        return kept === undefined || kept.iconDocument === ""
          ? ""
          : `data:image/svg+xml;charset=utf-8,${encodeURIComponent(kept.iconDocument)}`;
      },
      wallpaperUrl: (workspaceId) => wallpapers.get(workspaceId)?.address ?? "",
      async refreshWallpaper(workspaceId): Promise<RequestResult> {
        await read(workspaceId);
        return { ok: true, status: 200, body: { agent_id: workspaceId } };
      },
    },
  };
}
