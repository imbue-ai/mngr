// Shared class-string constants for the component catalog, ported VERBATIM
// from the legacy templates.py catalog globals (BTN_BASE / BTN_SIZES /
// BTN_VARIANTS / INPUT_BASE) so the SPA components render pixel-identical
// markup to the JinjaX primitives they replace. One source of truth: to
// restyle every button, edit here.

// The design system's button: pressing nudges it 1px down, and its colors
// ease over 100ms.
export const BTN_BASE =
  "inline-flex items-center justify-center gap-1.5 leading-4 " +
  "transition-[color,background-color,border-color,opacity] duration-100 ease-in-out " +
  "disabled:opacity-40 disabled:cursor-not-allowed " +
  "cursor-pointer no-underline whitespace-nowrap not-disabled:active:translate-y-px " +
  "focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent";

export type ButtonSize = "xs" | "md" | "lg" | "icon";

// The design system's sizes, each a fixed height with the control's 12px
// corners (rounded-control) and the words-on-things-you-press role
// (type-control). `md` is its 34px button and `xs` its 28px small one, the
// compact size an error's own buttons sit at inside a notice, where a full-size
// row would outweigh the sentence it answers. `icon` is its 34px square. `lg`,
// which the design system does not have, is one step taller for a page's one
// large action.
export const BTN_SIZES: Record<ButtonSize, string> = {
  xs: "h-[28px] px-3 rounded-control type-control",
  md: "h-[34px] px-3.5 rounded-control type-control",
  lg: "h-10 px-4 rounded-control type-control",
  icon: "h-[34px] w-[34px] p-0 rounded-control type-control",
};

export type ButtonVariant =
  "primary" | "secondary" | "inverse" | "soft" | "danger" | "danger-soft" | "success" | "ghost";

// Variant recipes (Figma "Button" component, node 342-4059). Every variant
// carries a 1px border -- visible on secondary, transparent elsewhere -- so
// all variants share the exact same box height regardless of border. Solid
// variants dim via opacity on hover; the no-fill variants tint with the fill
// tokens on hover.
export const BTN_VARIANTS: Record<ButtonVariant, string> = {
  primary:
    "bg-surface-inverse text-inverse-primary border border-transparent hover:opacity-80",
  secondary:
    "bg-transparent text-primary border border-default hover:bg-fill-hover",
  // Filled in the text's own color, so black in light mode and white in dark,
  // with the inverse text on it: an action that leads without the accent.
  inverse:
    "bg-primary text-inverse-primary border border-transparent hover:opacity-80",
  // Neutral and filled: for an action that ranks under the solid ones beside
  // it and still has to read as a button at rest, which `ghost` does not.
  soft: "bg-fill-hover text-primary border border-transparent hover:bg-fill-active",
  danger: "bg-important text-white border border-transparent hover:opacity-90",
  // Destructive, but ranked under `danger` rather than beside it: for a
  // destructive action that is subordinate to another one in the same view.
  // Same fill and text pairing the error Notice uses, so the two read as one
  // idea at two sizes.
  "danger-soft":
    "bg-[var(--c-important-surface)] text-important border border-transparent hover:bg-important/15",
  success: "bg-success text-white border border-transparent hover:opacity-90",
  ghost:
    "bg-transparent text-primary border border-transparent hover:bg-fill-hover",
};

// The design system's text field, for every <input>, <select> and <textarea>
// that takes text (TextInput, Select and Textarea, and the few fields drawn by
// hand): 36px tall as an input or a select, a textarea growing with its rows
// from 6px of room, 12px in from each side, with the control's 12px corners.
// The edge darkens under the pointer while resting, gives way to a 2px accent
// ring on focus, and an invalid value keeps an important edge. The width is
// the caller's.
export const INPUT_BASE =
  "px-3 [&:is(input,select)]:h-9 [&:is(input,select)]:py-0 [&:is(textarea)]:py-1.5 " +
  "type-body text-primary placeholder:text-tertiary bg-surface-primary border border-default rounded-control " +
  "transition-[border-color] duration-100 " +
  "not-disabled:not-focus:not-aria-invalid:hover:border-stronger aria-invalid:border-important " +
  "focus-visible:border-transparent focus-visible:outline-2 focus-visible:outline-offset-0 focus-visible:outline-accent " +
  "disabled:opacity-50 disabled:cursor-not-allowed";

// Assemble a button's full class string.
export function buttonClass(
  variant: ButtonVariant,
  size: ButtonSize,
  block: boolean,
  extra: string,
): string {
  return (
    BTN_BASE +
    " " +
    BTN_SIZES[size] +
    " " +
    BTN_VARIANTS[variant] +
    (block ? " w-full" : "") +
    " " +
    extra
  );
}
