import m from "mithril";
import { Spinner } from "./Spinner";
import { joinClasses, splitAttrs } from "./attrs";
import { BADGE_BASE } from "./StatusBadge";

/** A home badge's tone, one meaning each (specs/home-screen-redesign, 4.13):
 * alarm is broken and unusable now, warn is something for the user to do,
 * neutral is information or a state in progress. */
export type BadgeTone = "neutral" | "warn" | "alarm";

interface HomeBadgeAttrs extends m.Attributes {
  tone: BadgeTone;
  /** In progress: the one badge decoration, a small spinner before the words. */
  isSpinning?: boolean;
  extra?: string;
}

const OWN_KEYS = ["tone", "isSpinning", "extra"] as const;

export function homeBadgeClass(tone: BadgeTone, extra: string): string {
  return joinClasses(
    BADGE_BASE,
    "titlebar-surface badge-chip",
    tone === "alarm" && "badge-chip--alarm",
    tone === "warn" && "badge-chip--warn",
    tone === "neutral" && "text-secondary",
    extra,
  );
}

/** One status on a card: the design system's badge, laid over the theme's own surface so it reads on any card
 * color or wallpaper. */
export function HomeBadge(): m.Component<HomeBadgeAttrs> {
  return {
    view(vnode) {
      const { tone, isSpinning = false, extra = "" } = vnode.attrs;
      return m(
        "span",
        { class: homeBadgeClass(tone, extra), "data-badge-tone": tone, ...splitAttrs(vnode.attrs, OWN_KEYS) },
        [isSpinning ? m(Spinner, { size: "sm" }) : null, vnode.children],
      );
    },
  };
}
