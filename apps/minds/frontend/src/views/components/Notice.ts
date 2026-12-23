import m from "mithril";
import { splitAttrs } from "./attrs";
import { emIcon } from "./errorDesign";
import type { IconName } from "./icons";

export type NoticeVariant = "info" | "warn" | "success" | "error";

/** The tint behind each variant; the text on it is black, as the brand sets text on a light ground, and the
 * variant's color is carried by the mark alone. */
const NOTICE_SURFACES: Record<NoticeVariant, string> = {
  info: "bg-[var(--c-info-surface)]",
  warn: "bg-[var(--c-warning-surface)]",
  success: "bg-[var(--c-success-surface)]",
  error: "bg-[var(--c-important-surface)]",
};

/** The mark that leads each variant, in the variant's color. */
const NOTICE_MARKS: Record<NoticeVariant, { icon: IconName; color: string }> = {
  info: { icon: "info", color: "text-info" },
  warn: { icon: "triangle-alert", color: "text-warning" },
  success: { icon: "badge-check-filled", color: "text-success" },
  error: { icon: "alert-filled", color: "text-important" },
};

export function noticeClass(variant: NoticeVariant): string {
  // wrap-anywhere, because what lands in a notice is usually an error verbatim
  // from somewhere else: URLs, socket paths, command lines. Such a token has no
  // break opportunity in it, so without this it sizes the box past its
  // container and spills out of the colored surface.
  return "flex gap-2.5 px-4 py-3 rounded-xl type-body text-primary my-2 wrap-anywhere " + NOTICE_SURFACES[variant];
}

interface NoticeAttrs extends m.Attributes {
  variant?: NoticeVariant;
  /** Centers the mark on the content, for a notice whose sentence shares a row with its buttons. */
  isCentered?: boolean;
  extra?: string;
}

/**
 * Info / warn / success / error notice box (Notice.jinja), as Imbue's error notices are drawn: the variant's mark,
 * then the content in black, on the variant's tint.
 */
export function Notice(): m.Component<NoticeAttrs> {
  return {
    view(vnode) {
      const { variant = "info", isCentered = false, extra = "" } = vnode.attrs;
      const mark = NOTICE_MARKS[variant];
      return m(
        "div",
        {
          class: noticeClass(variant) + (isCentered ? " items-center" : " items-start") + (extra ? " " + extra : ""),
          ...splitAttrs(vnode.attrs, ["variant", "isCentered", "extra"]),
        },
        [
          // As tall as the first line, so the mark sits on it whatever follows.
          m("span", { class: `flex shrink-0 items-center ${isCentered ? "" : "h-[1.5em]"} ${mark.color}` }, emIcon(mark.icon, "size-[1.15em]")),
          m("div", { class: "min-w-0 flex-1" }, vnode.children),
        ],
      );
    },
  };
}
