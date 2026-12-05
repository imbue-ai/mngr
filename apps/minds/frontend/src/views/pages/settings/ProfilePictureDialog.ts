// The crop of a new profile picture (specs/account-settings-and-providers,
// 4.4): the chosen image under a square selection the user moves and resizes,
// drawn by Cropper.js. "Use photo" hands back the selection as the JPEG the
// connector takes.

import m from "mithril";
import {
  PICTURE_TOO_LARGE_SENTENCE,
  PROFILE_PICTURE_MEDIA_TYPE,
  PROFILE_PICTURE_SIDE,
  UNREADABLE_PICTURE_SENTENCE,
  encodeWithinLimit,
} from "../../../models/profilePicture";
import { Button } from "../../components/Button";
import { DialogCloseButton, Modal } from "../../components/Modal";
import { Spinner } from "../../components/Spinner";

// Cropper.js's own template, with the selection held square and the drag
// outside it moving the image rather than starting a selection of another shape.
const CROPPER_TEMPLATE =
  "<cropper-canvas background>" +
  "<cropper-image scalable translatable></cropper-image>" +
  "<cropper-shade hidden></cropper-shade>" +
  '<cropper-handle action="move" plain></cropper-handle>' +
  '<cropper-selection initial-coverage="0.8" aspect-ratio="1" movable resizable>' +
  '<cropper-grid role="grid" bordered covered></cropper-grid>' +
  '<cropper-handle action="move" theme-color="rgba(255, 255, 255, 0.35)"></cropper-handle>' +
  '<cropper-handle action="ne-resize"></cropper-handle>' +
  '<cropper-handle action="nw-resize"></cropper-handle>' +
  '<cropper-handle action="se-resize"></cropper-handle>' +
  '<cropper-handle action="sw-resize"></cropper-handle>' +
  "</cropper-selection>" +
  "</cropper-canvas>";

const CROPPER_HEIGHT = "320px";

/** A picture being cropped: what "Use photo" reads the selection from. */
export interface PictureCrop {
  /** The selection as a square canvas `side` pixels a side, over white. */
  toCanvas(side: number): Promise<HTMLCanvasElement>;
  destroy(): void;
}

/** Shows `file` in `container` for cropping; rejects for a file that is no image the browser can show. */
export type PictureCropper = (file: Blob, container: HTMLElement) => Promise<PictureCrop>;

/** The cropper the app uses: Cropper.js over an object URL of the file. The library is loaded when a picture is
 * first cropped: it defines its elements as it loads, which only a page with a document can do, and no page needs
 * it before then. */
export const cropWithCropperJs: PictureCropper = async (file, container) => {
  const { default: Cropper } = await import("cropperjs");
  const url = URL.createObjectURL(file);
  const image = new Image();
  image.src = url;
  try {
    await image.decode();
  } catch (error) {
    URL.revokeObjectURL(url);
    throw error;
  }
  const cropper = new Cropper(image, { container, template: CROPPER_TEMPLATE });
  cropper.getCropperCanvas()?.style.setProperty("height", CROPPER_HEIGHT);
  return {
    async toCanvas(side) {
      const selection = cropper.getCropperSelection();
      if (selection === null) throw new Error("The cropper has no selection");
      return selection.$toCanvas({
        width: side,
        height: side,
        // JPEG holds no transparency, which would otherwise come out black.
        beforeDraw: (context, canvas) => {
          context.fillStyle = "#ffffff";
          context.fillRect(0, 0, canvas.width, canvas.height);
        },
      });
    },
    destroy() {
      cropper.destroy();
      URL.revokeObjectURL(url);
    },
  };
};

export interface ProfilePictureDialogAttrs {
  /** The image to crop; null while the dialog is closed. */
  file: Blob | null;
  /** Called with the cropped picture, encoded as the connector takes it. */
  onUse(picture: Blob): void;
  onCancel(): void;
  /** Called with a sentence for a file that cannot be used, after which the dialog is closed. */
  onRefused(sentence: string): void;
  cropper?: PictureCropper;
}

export function ProfilePictureDialog(): m.Component<ProfilePictureDialogAttrs> {
  let crop: PictureCrop | null = null;
  let isEncoding = false;
  // Which mount of the cropper's host is current: the cropper is built once the image has loaded, which the host
  // may not outlive.
  let mountCount = 0;

  function mount(dom: HTMLElement, attrs: ProfilePictureDialogAttrs): void {
    const file = attrs.file;
    if (file === null) return;
    mountCount += 1;
    const mounted = mountCount;
    void (attrs.cropper ?? cropWithCropperJs)(file, dom).then(
      (built) => {
        if (mounted !== mountCount) {
          built.destroy();
          return;
        }
        crop = built;
        m.redraw();
      },
      (error: unknown) => {
        console.error("Failed to load the chosen profile picture", error);
        if (mounted === mountCount) attrs.onRefused(UNREADABLE_PICTURE_SENTENCE);
        m.redraw();
      },
    );
  }

  function unmount(): void {
    mountCount += 1;
    crop?.destroy();
    crop = null;
  }

  async function use(attrs: ProfilePictureDialogAttrs): Promise<void> {
    if (crop === null || isEncoding) return;
    isEncoding = true;
    m.redraw();
    try {
      const canvas = await crop.toCanvas(PROFILE_PICTURE_SIDE);
      const picture = await encodeWithinLimit(
        (quality) => new Promise((resolve) => canvas.toBlob(resolve, PROFILE_PICTURE_MEDIA_TYPE, quality)),
      );
      if (picture === null) attrs.onRefused(PICTURE_TOO_LARGE_SENTENCE);
      else attrs.onUse(picture);
    } catch (error) {
      console.error("Failed to crop the chosen profile picture", error);
      attrs.onRefused(UNREADABLE_PICTURE_SENTENCE);
    } finally {
      isEncoding = false;
      m.redraw();
    }
  }

  return {
    view(vnode) {
      const attrs = vnode.attrs;
      const cancel = (): void => {
        if (!isEncoding) attrs.onCancel();
      };
      return m(
        Modal,
        {
          id: "profile-picture-dialog",
          isOpen: attrs.file !== null,
          size: "lg",
          cardExtra: "relative",
          // The dialog holds a crop in progress: a stray click does not put it away.
          isBackdropDismissable: false,
          onClose: cancel,
        },
        attrs.file === null
          ? []
          : [
              m(DialogCloseButton, { onClose: cancel }),
              m("h2", { class: "type-heading pr-8 mb-1" }, "Crop your photo"),
              m(
                "p",
                { class: "type-helper text-tertiary mb-3" },
                "Drag the square, or its corners, over the part to keep. Scroll to zoom the image.",
              ),
              m("div#profile-picture-cropper", {
                class: "rounded-md overflow-hidden bg-fill-subtle",
                oncreate: (host: m.VnodeDOM) => mount(host.dom as HTMLElement, attrs),
                onremove: unmount,
              }),
              m("div", { class: "mt-4 flex items-center justify-end gap-2" }, [
                m(
                  Button,
                  { id: "profile-picture-cancel", variant: "secondary", disabled: isEncoding, onclick: cancel },
                  "Cancel",
                ),
                m(
                  Button,
                  {
                    id: "profile-picture-use",
                    variant: "primary",
                    disabled: crop === null || isEncoding,
                    onclick: () => void use(attrs),
                  },
                  isEncoding ? [m(Spinner, { size: "sm" }), "Working…"] : "Use photo",
                ),
              ]),
            ],
      );
    },
  };
}
