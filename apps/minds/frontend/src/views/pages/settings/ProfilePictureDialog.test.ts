// @vitest-environment jsdom
//
// The crop dialog, mounted over a cropper the test stands in for: jsdom loads
// no image and has no canvas encoder, so a crop made by Cropper.js cannot be
// read here, and what the dialog does with a crop does not depend on who drew
// it. The app's own cropper is run for what it does before a crop is read.

import m from "mithril";
import { afterEach, describe, expect, it, vi } from "vitest";
import { PICTURE_TOO_LARGE_SENTENCE, UNREADABLE_PICTURE_SENTENCE } from "../../../models/profilePicture";
import { MAX_PROFILE_PICTURE_BYTES } from "../../../platform/connector/profile";
import {
  MODAL_PUT_AWAYS,
  buttonLabelled,
  clickModalBackdrop,
  mountInBody,
  required,
  settleAndRedraw,
  unmountBody,
} from "../../../testing";
import { dismissTopmostModal } from "../../components/Modal";
import { ProfilePictureDialog, cropWithCropperJs } from "./ProfilePictureDialog";
import type { PictureCrop, PictureCropper } from "./ProfilePictureDialog";

afterEach(() => {
  unmountBody();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

const CHOSEN = new File(["png bytes"], "photo.png", { type: "image/png" });

function jpegOf(byteCount: number): Blob {
  return new Blob([new Uint8Array(byteCount)], { type: "image/jpeg" });
}

interface EncodeCall {
  type: string | undefined;
  quality: number | undefined;
}

/** A crop whose canvas encodes to `encodingAt(quality)`, with the sides it was asked for a canvas at, each
 * encoding it was asked for, and whether it was destroyed. */
function fakeCrop(encodingAt: (quality: number) => Blob | null = () => jpegOf(1000)) {
  const sides: number[] = [];
  const encodes: EncodeCall[] = [];
  const destroyed = { count: 0 };
  const canvas = {
    toBlob: (callback: (blob: Blob | null) => void, type?: string, quality?: number) => {
      encodes.push({ type, quality });
      callback(encodingAt(quality ?? 1));
    },
  } as unknown as HTMLCanvasElement;
  const crop: PictureCrop = {
    toCanvas: (side) => {
      sides.push(side);
      return Promise.resolve(canvas);
    },
    destroy: () => {
      destroyed.count += 1;
    },
  };
  return { crop, sides, encodes, destroyed };
}

/** A cropper the test settles by hand, with what it was asked to show and where. */
function heldCropper() {
  const calls: { file: Blob; container: HTMLElement }[] = [];
  let resolve: (crop: PictureCrop) => void = () => undefined;
  let reject: (error: unknown) => void = () => undefined;
  const cropper: PictureCropper = (file, container) => {
    calls.push({ file, container });
    return new Promise<PictureCrop>((resolveCrop, rejectCrop) => {
      resolve = resolveCrop;
      reject = rejectCrop;
    });
  };
  return { cropper, calls, ready: (crop: PictureCrop) => resolve(crop), fail: (error: unknown) => reject(error) };
}

/** The dialog mounted as the account card mounts it: every answer puts the chosen file away, which closes it.
 * With no `cropper` it crops with the app's own. */
function mountDialog(cropper?: PictureCropper, file: Blob | null = CHOSEN) {
  const state = { file };
  const used: Blob[] = [];
  const refused: string[] = [];
  const cancelled = { count: 0 };
  const root = mountInBody(() =>
    m(ProfilePictureDialog, {
      file: state.file,
      cropper,
      onUse: (picture) => {
        used.push(picture);
        state.file = null;
      },
      onCancel: () => {
        cancelled.count += 1;
        state.file = null;
      },
      onRefused: (sentence) => {
        refused.push(sentence);
        state.file = null;
      },
    }),
  );
  return { root, state, used, refused, cancelled };
}

function isOpen(root: ParentNode): boolean {
  return root.querySelector("#profile-picture-dialog") !== null;
}

function useButton(root: ParentNode): HTMLButtonElement {
  const button = root.querySelector<HTMLButtonElement>("#profile-picture-use");
  if (button === null) throw new Error("no Use photo button");
  return button;
}

/** The dialog open on a crop that is ready to be used. */
async function mountReady(encodingAt?: (quality: number) => Blob | null) {
  const fake = fakeCrop(encodingAt);
  const mounted = mountDialog(() => Promise.resolve(fake.crop));
  await settleAndRedraw();
  return { ...mounted, ...fake };
}

describe("the crop dialog", () => {
  it("is closed, and shows nothing to a cropper, while no image is chosen", async () => {
    const held = heldCropper();
    const { root } = mountDialog(held.cropper, null);
    await settleAndRedraw();

    expect(isOpen(root)).toBe(false);
    expect(held.calls).toEqual([]);
  });

  it("opens over the chosen image, handing the cropper the file and the element to draw in", () => {
    const held = heldCropper();
    const { root } = mountDialog(held.cropper);

    expect(isOpen(root)).toBe(true);
    expect(root.querySelector("h2")?.textContent).toBe("Crop your photo");
    expect(held.calls).toHaveLength(1);
    expect(held.calls[0].file).toBe(CHOSEN);
    expect(held.calls[0].container).toBe(root.querySelector("#profile-picture-cropper"));
  });

  it("holds Use photo until the cropper has the image ready", async () => {
    const held = heldCropper();
    const { root } = mountDialog(held.cropper);
    await settleAndRedraw();

    expect(useButton(root).disabled).toBe(true);
    expect(useButton(root).textContent).toBe("Use photo");
    expect(buttonLabelled(root, "Cancel").disabled).toBe(false);

    held.ready(fakeCrop().crop);
    await settleAndRedraw();

    expect(useButton(root).disabled).toBe(false);
  });

  it("does not ask the cropper again for a redraw of the same open dialog", async () => {
    const held = heldCropper();
    mountDialog(held.cropper);

    m.redraw.sync();
    await settleAndRedraw();

    expect(held.calls).toHaveLength(1);
  });

  it("hands back the selection as a 512px JPEG at the best quality, and closes", async () => {
    const encoding = jpegOf(40_000);
    const { root, used, refused, cancelled, sides, encodes, destroyed } = await mountReady(() => encoding);

    useButton(root).click();
    await settleAndRedraw();

    expect(sides).toEqual([512]);
    expect(encodes).toEqual([{ type: "image/jpeg", quality: 0.9 }]);
    expect(used).toEqual([encoding]);
    expect(used[0]).toBe(encoding);
    expect(refused).toEqual([]);
    expect(cancelled.count).toBe(0);
    expect(isOpen(root)).toBe(false);
    expect(destroyed.count).toBe(1);
  });

  it("hands back the first encoding the connector would take when the best one is too large", async () => {
    const tooLarge = jpegOf(MAX_PROFILE_PICTURE_BYTES + 1);
    const small = jpegOf(MAX_PROFILE_PICTURE_BYTES);
    const { root, used, encodes } = await mountReady((quality) => (quality > 0.8 ? tooLarge : small));

    useButton(root).click();
    await settleAndRedraw();

    expect(encodes.map((call) => call.quality)).toEqual([0.9, 0.75]);
    expect(used).toEqual([small]);
  });

  it("refuses an image that stays over the limit at every quality, and closes", async () => {
    const { root, used, refused, encodes } = await mountReady(() => jpegOf(MAX_PROFILE_PICTURE_BYTES + 1));

    useButton(root).click();
    await settleAndRedraw();

    expect(encodes.map((call) => call.quality)).toEqual([0.9, 0.75, 0.6]);
    expect(used).toEqual([]);
    expect(refused).toEqual([PICTURE_TOO_LARGE_SENTENCE]);
    expect(isOpen(root)).toBe(false);
  });

  it("refuses an image the canvas could not encode at all", async () => {
    const { root, used, refused } = await mountReady(() => null);

    useButton(root).click();
    await settleAndRedraw();

    expect(used).toEqual([]);
    expect(refused).toEqual([PICTURE_TOO_LARGE_SENTENCE]);
  });

  it("refuses an image whose crop fails after it loaded, and closes", async () => {
    vi.spyOn(console, "error").mockImplementation(() => undefined);
    const failing: PictureCrop = {
      ...fakeCrop().crop,
      toCanvas: () => Promise.reject(new Error("the selection has no image")),
    };
    const { root, used, refused } = mountDialog(() => Promise.resolve(failing));
    await settleAndRedraw();

    useButton(root).click();
    await settleAndRedraw();

    expect(used).toEqual([]);
    expect(refused).toEqual([UNREADABLE_PICTURE_SENTENCE]);
    expect(isOpen(root)).toBe(false);
  });

  it("holds both buttons, and is not put away, while the picture is being encoded", async () => {
    let finish: (canvas: HTMLCanvasElement) => void = () => undefined;
    const asked = { count: 0 };
    const fake = fakeCrop();
    const slow: PictureCrop = {
      ...fake.crop,
      toCanvas: () => {
        asked.count += 1;
        return new Promise<HTMLCanvasElement>((resolve) => {
          finish = resolve;
        });
      },
    };
    const { root, used, cancelled } = mountDialog(() => Promise.resolve(slow));
    await settleAndRedraw();

    useButton(root).click();
    useButton(root).click();
    await settleAndRedraw();

    // The second press, made while the first was being encoded, started nothing.
    expect(asked.count).toBe(1);
    expect(useButton(root).disabled).toBe(true);
    expect(useButton(root).textContent).toBe("Working…");
    expect(buttonLabelled(root, "Cancel").disabled).toBe(true);
    root.querySelector<HTMLButtonElement>('button[aria-label="Close"]')?.click();
    dismissTopmostModal();
    await settleAndRedraw();
    expect(cancelled.count).toBe(0);
    expect(isOpen(root)).toBe(true);

    finish({ toBlob: (callback: (blob: Blob | null) => void) => callback(jpegOf(10)) } as unknown as HTMLCanvasElement);
    await settleAndRedraw();

    expect(used).toHaveLength(1);
  });

  it("refuses a file the cropper cannot show as an image, with nothing left to use", async () => {
    const logged = vi.spyOn(console, "error").mockImplementation(() => undefined);
    const held = heldCropper();
    const { root, used, refused } = mountDialog(held.cropper);

    held.fail(new Error("The source image cannot be decoded."));
    await settleAndRedraw();

    expect(refused).toEqual([UNREADABLE_PICTURE_SENTENCE]);
    expect(used).toEqual([]);
    expect(isOpen(root)).toBe(false);
    expect(logged).toHaveBeenCalledTimes(1);
  });

  it.each(MODAL_PUT_AWAYS)("is put away by %s, which uses nothing and lets the crop go", async (_, putAway) => {
    const { root, used, refused, cancelled, destroyed, sides } = await mountReady();

    putAway(root);
    await settleAndRedraw();

    expect(cancelled.count).toBe(1);
    expect(used).toEqual([]);
    expect(refused).toEqual([]);
    expect(sides).toEqual([]);
    expect(isOpen(root)).toBe(false);
    expect(destroyed.count).toBe(1);
  });

  it("stays open on a click on the dimmed window, which would lose a crop in progress", async () => {
    const { root, cancelled } = await mountReady();

    clickModalBackdrop(root);
    await settleAndRedraw();

    expect(cancelled.count).toBe(0);
    expect(isOpen(root)).toBe(true);
  });

  it("lets go at once of a crop that is ready only after the dialog was put away", async () => {
    const held = heldCropper();
    const { root, used, refused } = mountDialog(held.cropper);
    buttonLabelled(root, "Cancel").click();
    await settleAndRedraw();
    const late = fakeCrop();

    held.ready(late.crop);
    await settleAndRedraw();

    expect(late.destroyed.count).toBe(1);
    expect(used).toEqual([]);
    expect(refused).toEqual([]);
  });

  it("refuses nothing for a file that turns out unreadable only after the dialog was put away", async () => {
    vi.spyOn(console, "error").mockImplementation(() => undefined);
    const held = heldCropper();
    const { root, refused } = mountDialog(held.cropper);
    buttonLabelled(root, "Cancel").click();
    await settleAndRedraw();

    held.fail(new Error("The source image cannot be decoded."));
    await settleAndRedraw();

    expect(refused).toEqual([]);
  });

  it("crops the next image chosen afresh, with the last one's crop let go", async () => {
    const first = fakeCrop();
    const second = fakeCrop(() => jpegOf(2000));
    const crops = [first.crop, second.crop];
    const shown: Blob[] = [];
    const { root, state, used } = mountDialog((file) => {
      shown.push(file);
      return Promise.resolve(required(crops.shift()));
    });
    await settleAndRedraw();
    buttonLabelled(root, "Cancel").click();
    await settleAndRedraw();
    const next = new File(["jpeg bytes"], "other.jpg", { type: "image/jpeg" });

    state.file = next;
    await settleAndRedraw();
    await settleAndRedraw();

    expect(shown).toEqual([CHOSEN, next]);
    expect(first.destroyed.count).toBe(1);
    expect(useButton(root).disabled).toBe(false);
    useButton(root).click();
    await settleAndRedraw();
    expect(second.sides).toEqual([512]);
    expect(first.sides).toEqual([]);
    expect(used).toHaveLength(1);
  });
});

describe("the app's own cropper", () => {
  const PICTURE_URL = "blob:chosen-picture";

  /** What jsdom lacks of a browser for a chosen file to be shown: an address for its bytes, and an image decoded
   * from them, which settles as `decode` does. Answers the spies on the address being made and let go. */
  function standInForTheBrowsersImage(decode: () => Promise<void>) {
    vi.stubGlobal("Image", function ImageThatDecodes() {
      return Object.assign(document.createElement("img"), { decode });
    });
    return {
      made: vi.spyOn(URL, "createObjectURL").mockReturnValue(PICTURE_URL),
      revoked: vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => undefined),
    };
  }

  function containerInBody(): HTMLElement {
    const container = document.createElement("div");
    document.body.appendChild(container);
    return container;
  }

  function drawn(under: ParentNode, selector: string): HTMLElement {
    const element = under.querySelector<HTMLElement>(selector);
    if (element === null) throw new Error(`no ${selector} was drawn`);
    return element;
  }

  it("draws the file in the container under a square selection that can be moved and resized", async () => {
    const { made, revoked } = standInForTheBrowsersImage(() => Promise.resolve());
    const container = containerInBody();

    await cropWithCropperJs(CHOSEN, container);

    expect(made.mock.calls).toEqual([[CHOSEN]]);
    expect(drawn(container, "cropper-canvas").style.height).toBe("320px");
    expect(drawn(container, "cropper-image").getAttribute("src")).toBe(PICTURE_URL);
    const selection = drawn(container, "cropper-canvas > cropper-selection");
    expect(selection.getAttribute("aspect-ratio")).toBe("1");
    expect(selection.hasAttribute("movable")).toBe(true);
    expect(selection.hasAttribute("resizable")).toBe(true);
    // The image is read from its address for as long as the crop is shown.
    expect(revoked).not.toHaveBeenCalled();
  });

  it("takes away what it drew, and lets the file's address go, when the crop is destroyed", async () => {
    const { revoked } = standInForTheBrowsersImage(() => Promise.resolve());
    const container = containerInBody();
    const crop = await cropWithCropperJs(CHOSEN, container);

    crop.destroy();

    expect(container.children).toHaveLength(0);
    expect(revoked.mock.calls).toEqual([[PICTURE_URL]]);
  });

  it("rejects for a file that is no image, drawing nothing and letting its address go", async () => {
    const undecodable = new Error("The source image cannot be decoded.");
    const { revoked } = standInForTheBrowsersImage(() => Promise.reject(undecodable));
    const container = containerInBody();

    await expect(cropWithCropperJs(CHOSEN, container)).rejects.toBe(undecodable);

    expect(container.children).toHaveLength(0);
    expect(revoked.mock.calls).toEqual([[PICTURE_URL]]);
  });

  it("is what the dialog crops with when it is handed no other", async () => {
    standInForTheBrowsersImage(() => Promise.resolve());
    const { root } = mountDialog();

    await vi.waitFor(() => expect(useButton(root).disabled).toBe(false));

    expect(drawn(root, "#profile-picture-cropper cropper-image").getAttribute("src")).toBe(PICTURE_URL);
  });
});
