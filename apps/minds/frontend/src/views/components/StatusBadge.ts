import m from "mithril";
import { splitAttrs } from "./attrs";

export type StatusBadgeVariant =
  "neutral" | "success" | "error" | "warn" | "info";

// The design system's badge: a tinted fill with no edge, the tone being the
// fill, in 12px text with 6px corners. Exported for HomeBadge, which lays the
// same badge over a surface of its own.
export const BADGE_BASE =
  "inline-flex items-center gap-1 shrink-0 rounded-md px-2 py-0.5 text-xs font-normal leading-4 tracking-[0.005em] whitespace-nowrap";

const VARIANTS: Record<StatusBadgeVariant, string> = {
  neutral: "bg-fill-subtle text-secondary",
  success: "bg-[var(--c-success-surface)] text-success",
  error: "bg-[var(--c-important-surface)] text-important",
  warn: "bg-[var(--c-warning-surface)] text-warning",
  info: "bg-[var(--c-info-surface)] text-info",
};

export function statusBadgeClass(variant: StatusBadgeVariant, extra: string): string {
  return BADGE_BASE + " " + VARIANTS[variant] + " " + extra;
}

interface StatusBadgeAttrs extends m.Attributes {
  variant?: StatusBadgeVariant;
  extra?: string;
  title?: string;
}

/** A status, as the design system's badge (StatusBadge.jinja). */
export function StatusBadge(): m.Component<StatusBadgeAttrs> {
  return {
    view(vnode) {
      const {
        variant = "neutral",
        extra = "",
        title,
      } = vnode.attrs;
      return m(
        "span",
        {
          class: statusBadgeClass(variant, extra),
          ...(title ? { title } : {}),
          ...splitAttrs(vnode.attrs, ["variant", "extra", "title"]),
        },
        vnode.children,
      );
    },
  };
}
