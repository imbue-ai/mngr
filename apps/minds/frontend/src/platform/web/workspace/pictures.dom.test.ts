// @vitest-environment jsdom

// A workspace's apps and pictures as the web's page reads and draws them:
// each over a workspace that serves the two routes.

import { describe, expect, it } from "vitest";
import { forwardedResponse } from "../../../testing";
import { createWorkspaceRoutes } from "../../workspace/routes";
import {
  acceptedIconMarkup,
  createWorkspacePictures,
  iconDocumentOf,
  MAX_WALLPAPER_BYTES,
} from "./pictures";

const ID = "agent-1";
const GOOD_ICON = '<svg viewBox="0 0 24 24"><path d="M2 2h20"/></svg>';
const PNG = Uint8Array.from([137, 80, 78, 71, 13, 10, 26, 10]);

function app(name: string, overrides: Record<string, unknown> = {}) {
  return {
    name,
    label: `${name}-r4nd`,
    display_name: name.toUpperCase(),
    is_system: false,
    icon: "",
    ...overrides,
  };
}

/** A workspace that serves its apps and its wallpaper, and the pictures the
 * page keeps of it. */
function world(operations = ["apps.read", "wallpaper.read"]) {
  const shell = {
    apps: [] as unknown[],
    wallpaper: null as { bytes: Uint8Array; contentType: string } | null,
    isUp: true,
    /** Whether the wallpaper's body fails while it is read. */
    isWallpaperCutShort: false,
    lines: [] as string[],
  };
  const fetcher = (path: string, init?: RequestInit): Promise<Response> => {
    shell.lines.push(`${init?.method ?? "GET"} ${path}`);
    if (!shell.isUp) return Promise.reject(new TypeError("Failed to fetch"));
    if (path === "/api/workspace/status")
      return Promise.resolve(
        forwardedResponse({
          schema: 1,
          template_ref: "minds-v1.2.3",
          operations,
          compatibility: 1,
        }),
      );
    if (path === "/api/workspace/apps")
      return Promise.resolve(forwardedResponse({ apps: shell.apps }));
    if (path === "/api/workspace/wallpaper" && shell.isWallpaperCutShort)
      return Promise.resolve(
        new Response(
          new ReadableStream({
            start: (controller) =>
              controller.error(new TypeError("network error")),
          }),
          { status: 200, headers: { "Content-Type": "image/png" } },
        ),
      );
    if (path === "/api/workspace/wallpaper")
      return Promise.resolve(
        shell.wallpaper === null
          ? new Response(null, { status: 204 })
          : new Response(shell.wallpaper.bytes as unknown as BodyInit, {
              status: 200,
              headers: { "Content-Type": shell.wallpaper.contentType },
            }),
      );
    return Promise.resolve(forwardedResponse({ detail: "no route" }, 404));
  };
  const held = new Map<string, Blob>();
  let changeCount = 0;
  let made = 0;
  const pictures = createWorkspacePictures({
    routes: createWorkspaceRoutes(
      () => fetcher,
      () => null,
      "RELOAD_PAGE",
    ),
    shellFetcher: () => fetcher,
    createObjectUrl: (image) => {
      made += 1;
      held.set(`blob:test/${made}`, image);
      return `blob:test/${made}`;
    },
    revokeObjectUrl: (address) => {
      held.delete(address);
    },
    onChanged: () => {
      changeCount += 1;
    },
  });
  return { shell, pictures, held, changeCount: () => changeCount };
}

describe("an app's icon", () => {
  it("is accepted by the rule the desktop's backend serves icons by", () => {
    // The cases of `test_accepted_service_icon_refuses_anything_executable`.
    expect(acceptedIconMarkup(GOOD_ICON)).toBe(GOOD_ICON);
    expect(acceptedIconMarkup(`  ${GOOD_ICON}  `)).toBe(GOOD_ICON);
    for (const refused of [
      "",
      "not an svg",
      '<div><svg viewBox="0 0 24 24"></svg></div>',
      '<svg onload="x()"></svg>',
      "<svg><script>1</script></svg>",
      '<svg><a href="javascript:alert(1)">x</a></svg>',
      "<svg><style>svg{}</style></svg>",
      "<svg><foreignObject/></svg>",
      `<svg>${"a".repeat(16400)}</svg>`,
    ])
      expect(acceptedIconMarkup(refused)).toBe("");
  });

  it("is a standalone SVG document, cleaned by the browser's own parser", () => {
    const document = iconDocumentOf(
      '<svg viewBox="0 0 24 24"><path d="M2 2h20"/><image href="https://elsewhere.example/x.png"/></svg>',
    );

    expect(document.startsWith("<svg")).toBe(true);
    expect(document).toContain('xmlns="http://www.w3.org/2000/svg"');
    expect(document).toContain("<path");
    expect(document).not.toContain("elsewhere.example");
    expect(iconDocumentOf("not an svg")).toBe("");
  });
});

describe("a workspace's apps", () => {
  it("are its own apps in the registry's order, each with a version of its icon, and never the system's", async () => {
    const { shell, pictures } = world();
    shell.apps = [
      app("notes", { icon: GOOD_ICON }),
      app("terminal", { is_system: true }),
      app("web"),
      app("bad", { icon: "<svg><script>1</script></svg>" }),
    ];

    await pictures.read(ID);

    expect(pictures.appsOf(ID)).toEqual([
      {
        name: "notes",
        display_name: "NOTES",
        label: "notes-r4nd",
        icon_version: expect.stringMatching(/^[0-9a-f]{12}$/) as unknown,
      },
      { name: "web", display_name: "WEB", label: "web-r4nd", icon_version: "" },
      { name: "bad", display_name: "BAD", label: "bad-r4nd", icon_version: "" },
    ]);
  });

  it("draws an icon from an address that holds its markup, and has none for an app with no usable icon", async () => {
    const { shell, pictures } = world();
    shell.apps = [app("notes", { icon: GOOD_ICON }), app("web")];
    await pictures.read(ID);

    const address = pictures.images.appIconUrl(ID, "notes", "any");

    expect(address.startsWith("data:image/svg+xml;charset=utf-8,")).toBe(true);
    expect(decodeURIComponent(address.split(",")[1])).toBe(
      iconDocumentOf(GOOD_ICON),
    );
    expect(pictures.images.appIconUrl(ID, "web", "any")).toBe("");
    expect(pictures.images.appIconUrl(ID, "unknown", "any")).toBe("");
  });

  it("keep what was read through a read the workspace does not answer", async () => {
    const { shell, pictures } = world();
    shell.apps = [app("web")];
    await pictures.read(ID);
    shell.isUp = false;

    await pictures.read(ID);

    expect(pictures.appsOf(ID)).toHaveLength(1);
  });
});

describe("the icons of a workspace's apps", () => {
  it("are the markup of every app that has a usable one, the system's own among them", async () => {
    const { shell, pictures } = world();
    shell.apps = [
      app("notes", { icon: `  ${GOOD_ICON}\n` }),
      app("terminal", { is_system: true, icon: GOOD_ICON }),
      app("web"),
      app("bad", { icon: "<svg><script>1</script></svg>" }),
    ];
    await pictures.read(ID);

    expect(await pictures.iconsOf(ID)).toEqual({
      notes: GOOD_ICON,
      terminal: GOOD_ICON,
    });
  });

  it("ask a workspace that has not answered its apps yet, once however many ask, and say what that read changed", async () => {
    const { shell, pictures, changeCount } = world();
    shell.apps = [app("notes", { icon: GOOD_ICON })];

    const [first, second] = await Promise.all([
      pictures.iconsOf(ID),
      pictures.iconsOf(ID),
    ]);

    expect(first).toEqual({ notes: GOOD_ICON });
    expect(second).toEqual(first);
    expect(
      shell.lines.filter((line) => line === "GET /api/workspace/apps"),
    ).toHaveLength(1);
    expect(shell.lines).not.toContain("GET /api/workspace/wallpaper");
    expect(pictures.appsOf(ID)).toHaveLength(1);
    expect(changeCount()).toBe(1);

    await pictures.iconsOf(ID);
    expect(
      shell.lines.filter((line) => line === "GET /api/workspace/apps"),
    ).toHaveLength(1);
  });

  it("are none for a workspace that does not answer, which is asked again the next time", async () => {
    const { shell, pictures } = world();
    shell.apps = [app("notes", { icon: GOOD_ICON })];
    shell.isUp = false;

    expect(await pictures.iconsOf(ID)).toEqual({});

    shell.isUp = true;
    expect(await pictures.iconsOf(ID)).toEqual({ notes: GOOD_ICON });
  });

  it("are forgotten with the workspace", async () => {
    const { shell, pictures } = world();
    shell.apps = [app("notes", { icon: GOOD_ICON })];
    await pictures.read(ID);
    shell.apps = [];

    pictures.forget(ID);

    expect(await pictures.iconsOf(ID)).toEqual({});
  });
});

describe("whether a workspace has been read", () => {
  it("is not so after a read it did not answer, so that it is asked again, and is so once it has answered", async () => {
    const { shell, pictures } = world();
    shell.apps = [app("web")];
    shell.isUp = false;

    await pictures.read(ID);
    expect(pictures.hasRead(ID)).toBe(false);

    shell.isUp = true;
    const reading = pictures.read(ID);
    // A read under way is not begun a second time.
    expect(pictures.hasRead(ID)).toBe(true);
    await reading;
    expect(pictures.hasRead(ID)).toBe(true);
    expect(pictures.appsOf(ID)).toHaveLength(1);
  });

  it("is not so after its icons alone were asked for, so that its wallpaper is still read", async () => {
    const { shell, pictures } = world();
    shell.apps = [app("notes", { icon: GOOD_ICON })];
    shell.wallpaper = { bytes: PNG, contentType: "image/png" };

    await pictures.iconsOf(ID);
    expect(pictures.hasRead(ID)).toBe(false);

    await pictures.read(ID);
    expect(pictures.hasRead(ID)).toBe(true);
    expect(pictures.wallpaperVersionOf(ID)).not.toBe("");
  });

  it("is so after a read that joined an ask for its icons already under way", async () => {
    const { shell, pictures } = world();
    shell.apps = [app("notes", { icon: GOOD_ICON })];

    await Promise.all([pictures.iconsOf(ID), pictures.read(ID)]);

    expect(pictures.hasRead(ID)).toBe(true);
    expect(
      shell.lines.filter((line) => line === "GET /api/workspace/apps"),
    ).toHaveLength(1);
  });

  it("is so for a workspace that answered that it serves neither route", async () => {
    const { pictures } = world([]);

    await pictures.read(ID);

    expect(pictures.hasRead(ID)).toBe(true);
  });
});

describe("whether a workspace has said what its apps are", () => {
  it("is not so while it is being read or after a read it did not answer, and is so once it has answered that it has none", async () => {
    const { shell, pictures } = world();
    shell.isUp = false;
    await pictures.read(ID);
    expect(pictures.hasReadApps(ID)).toBe(false);

    shell.isUp = true;
    const reading = pictures.read(ID);
    expect(pictures.hasReadApps(ID)).toBe(false);
    await reading;

    expect(pictures.hasReadApps(ID)).toBe(true);
    expect(pictures.appsOf(ID)).toEqual([]);
  });

  it("is so after its icons alone were asked for, and for a workspace that serves no such route", async () => {
    const withIcons = world();
    withIcons.shell.apps = [app("notes", { icon: GOOD_ICON })];
    await withIcons.pictures.iconsOf(ID);
    const withoutRoutes = world([]);
    await withoutRoutes.pictures.read(ID);

    expect(withIcons.pictures.hasReadApps(ID)).toBe(true);
    expect(withoutRoutes.pictures.hasReadApps(ID)).toBe(true);
  });

  it("is not so once the workspace is forgotten", async () => {
    const { pictures } = world();
    await pictures.read(ID);

    pictures.forget(ID);

    expect(pictures.hasReadApps(ID)).toBe(false);
  });
});

describe("a workspace's wallpaper", () => {
  it("is drawn from a local address made of the bytes the workspace answered", async () => {
    const { shell, pictures, held, changeCount } = world();
    shell.wallpaper = { bytes: PNG, contentType: "image/png" };

    await pictures.read(ID);

    const version = pictures.wallpaperVersionOf(ID);
    expect(version).toMatch(/^[0-9a-f]{12}$/);
    const address = pictures.images.wallpaperUrl(ID, version);
    expect(address).toBe("blob:test/1");
    expect(held.get(address)?.type).toBe("image/png");
    expect(held.get(address)?.size).toBe(PNG.length);
    expect(changeCount()).toBe(1);
  });

  it("keeps its address when a later read answers the same image, and replaces it when the image changed", async () => {
    const { shell, pictures, held, changeCount } = world();
    shell.wallpaper = { bytes: PNG, contentType: "image/png" };
    await pictures.read(ID);
    const first = pictures.wallpaperVersionOf(ID);

    await pictures.read(ID);
    expect(pictures.images.wallpaperUrl(ID, first)).toBe("blob:test/1");
    expect(changeCount()).toBe(1);

    shell.wallpaper = {
      bytes: Uint8Array.from([1, 2, 3]),
      contentType: "image/jpeg",
    };
    await pictures.read(ID);

    expect(pictures.wallpaperVersionOf(ID)).not.toBe(first);
    expect([...held.keys()]).toEqual(["blob:test/2"]);
    expect(changeCount()).toBe(2);
  });

  it("is none for a first desktop that wears its theme's default, and the address held before is given up", async () => {
    const { shell, pictures, held } = world();
    shell.wallpaper = { bytes: PNG, contentType: "image/png" };
    await pictures.read(ID);
    shell.wallpaper = null;

    expect(await pictures.images.refreshWallpaper(ID)).toMatchObject({
      ok: true,
    });

    expect(pictures.wallpaperVersionOf(ID)).toBe("");
    expect(pictures.images.wallpaperUrl(ID, "")).toBe("");
    expect(held.size).toBe(0);
  });

  it("keeps the picture it had when an image stops arriving partway, and the read still ends", async () => {
    const { shell, pictures, held } = world();
    shell.wallpaper = { bytes: PNG, contentType: "image/png" };
    await pictures.read(ID);
    const version = pictures.wallpaperVersionOf(ID);
    const before = pictures.images.wallpaperUrl(ID, version);
    shell.isWallpaperCutShort = true;

    expect(await pictures.images.refreshWallpaper(ID)).toMatchObject({
      ok: true,
    });

    expect(pictures.wallpaperVersionOf(ID)).toBe(version);
    expect(pictures.images.wallpaperUrl(ID, version)).toBe(before);
    expect([...held.keys()]).toEqual([before]);
  });

  it.each(["text/html", "image/svg+xml", "image/gif", ""])(
    "is not taken from an answer of a type the desktop would not take either (%s)",
    async (contentType) => {
      const { shell, pictures, held } = world();
      shell.wallpaper = { bytes: PNG, contentType };

      await pictures.read(ID);

      expect(pictures.wallpaperVersionOf(ID)).toBe("");
      expect(held.size).toBe(0);
    },
  );

  it("is taken whatever the case and the parameters of its type, and kept under the type alone", async () => {
    const { shell, pictures, held } = world();
    shell.wallpaper = { bytes: PNG, contentType: "Image/WebP; q=1" };

    await pictures.read(ID);

    expect(held.get("blob:test/1")?.type).toBe("image/webp");
  });

  it("is not taken when it is larger than the desktop would take, and what was kept stands", async () => {
    const { shell, pictures, held } = world();
    shell.wallpaper = { bytes: PNG, contentType: "image/png" };
    await pictures.read(ID);
    const version = pictures.wallpaperVersionOf(ID);
    shell.wallpaper = {
      bytes: new Uint8Array(MAX_WALLPAPER_BYTES + 1),
      contentType: "image/png",
    };

    await pictures.read(ID);

    expect(pictures.wallpaperVersionOf(ID)).toBe(version);
    expect([...held.keys()]).toEqual(["blob:test/1"]);

    shell.wallpaper = {
      bytes: new Uint8Array(MAX_WALLPAPER_BYTES),
      contentType: "image/png",
    };
    await pictures.read(ID);
    expect(pictures.wallpaperVersionOf(ID)).not.toBe(version);
  });

  it("is not asked of a workspace whose status names no such route", async () => {
    const { shell, pictures } = world([]);

    await pictures.read(ID);

    expect(new Set(shell.lines)).toEqual(
      new Set(["GET /api/workspace/status"]),
    );
    expect(pictures.hasRead(ID)).toBe(true);
  });
});
