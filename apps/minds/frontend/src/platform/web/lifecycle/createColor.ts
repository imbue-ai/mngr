// The colour the create form suggests for a new workspace. On the desktop
// the backend picks it (imbue/minds/desktop_client/workspace_color.py); the
// web has no backend, so the rule and the palette it walks are here too.

/** The workspace palette, in the order the suggestions walk it. */
export const WORKSPACE_PALETTE: readonly string[] = [
  "#492222",
  "#0b292b",
  "#3c3d06",
  "#9fbbd3",
  "#e8a7a8",
  "#cecd0c",
  "#cfc7b3",
  "#f5d6a0",
  "#e9ecd9",
  "#fcefd4",
];

/** The name of each palette entry, in the palette's order: what a screen
 * reader calls its swatch. */
export const WORKSPACE_PALETTE_NAMES: readonly string[] = [
  "courage",
  "confusion",
  "envy",
  "peace",
  "belonging",
  "energy",
  "strength",
  "comfort",
  "template",
  "clarity",
];

/** The palette as a workspace's settings offer it: each colour by its name. */
export function workspacePaletteByName(): Record<string, string> {
  return Object.fromEntries(
    WORKSPACE_PALETTE_NAMES.map((name, index) => [
      name,
      WORKSPACE_PALETTE[index],
    ]),
  );
}

/** The colour a workspace with none recorded is drawn in. */
export const DEFAULT_WORKSPACE_COLOR = "#0b292b";

/** The palette entry the fewest workspaces wear, the earlier one on a tie.
 * `workspaceColors` holds every active workspace's colour, repeats included;
 * a colour outside the palette counts for no entry. */
export function pickCreateColor(workspaceColors: readonly string[]): string {
  const worn = new Map<string, number>();
  for (const color of workspaceColors) {
    const key = color.toLowerCase();
    worn.set(key, (worn.get(key) ?? 0) + 1);
  }
  let picked = WORKSPACE_PALETTE[0];
  for (const entry of WORKSPACE_PALETTE)
    if ((worn.get(entry) ?? 0) < (worn.get(picked) ?? 0)) picked = entry;
  return picked;
}
