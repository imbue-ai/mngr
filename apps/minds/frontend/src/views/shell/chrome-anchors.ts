// The chrome's own controls a workspace's tour can name (the embed contract's CHROME_ANCHORS): the control each
// anchor names, the ring the tour asks for around it (minds:highlight-chrome), and where it is drawn, which the tour
// asks so that a card can point at it (minds:locate-chrome-anchor).

import type { ChromeAnchor, ShellState } from "./shell-state";
import { HELP_BUTTON_ID, SETTINGS_BUTTON_ID, SHARE_BUTTON_ID, readAnchorRect } from "./RaisedTitlebarIcons";
import { WORKSPACE_BUTTON_ID } from "./trail";

/** The id of the control each anchor names. A workspace's permissions live in Settings, so `permissions` names the
 * gear too. */
const CONTROL_IDS: Readonly<Record<ChromeAnchor, string>> = {
  "workspace-switcher": WORKSPACE_BUTTON_ID,
  permissions: SETTINGS_BUTTON_ID,
  settings: SETTINGS_BUTTON_ID,
  share: SHARE_BUTTON_ID,
  help: HELP_BUTTON_ID,
};

/** The ring a workspace's tour asks for, as an extra class for the control with this id: there when the anchor the
 * tour names is this control's. */
export function chromeAnchorRingClass(shell: ShellState, controlId: string): string {
  const anchor = shell.highlightedChromeAnchor;
  return anchor !== null && CONTROL_IDS[anchor] === controlId ? " chrome-anchor-ring" : "";
}

/** A control's box, in CSS px of the workspace frame's own viewport. */
export interface ChromeAnchorBox {
  left: number;
  top: number;
  width: number;
  height: number;
}

/** Where the control an anchor names is drawn, in the viewport of the workspace's frame (a control of the bar above
 * the frame has a negative top); null when the chrome does not show that control. */
export function chromeAnchorBox(anchor: ChromeAnchor, frame: HTMLIFrameElement): ChromeAnchorBox | null {
  const rect = readAnchorRect(CONTROL_IDS[anchor]);
  if (rect === null) return null;
  const frameRect = frame.getBoundingClientRect();
  return {
    left: rect.x - frameRect.left - frame.clientLeft,
    top: rect.y - frameRect.top - frame.clientTop,
    width: rect.width,
    height: rect.height,
  };
}
