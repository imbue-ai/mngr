// Key presses and a focused frame.
//
// A browser hands the key presses of a focused frame to that frame alone. An
// overlay opened by a message from the workspace's frame (a request card's
// button, the workspace asking for Settings) is drawn while the frame still
// holds focus, so the page would never hear the Escape that puts it away.

/** Take focus from the frame that holds it, so the page hears key presses
 * again. Answers how to give focus back once `closing`, what was opened over
 * the frame, is put away, or null when no frame held it. */
export function takeFocusFromFrame(
  page: Document,
): ((closing: Node | null) => void) | null {
  const frame = page.activeElement;
  if (!(frame instanceof HTMLIFrameElement)) return null;
  frame.blur();
  return (closing) => {
    // Whatever was focused since keeps it, unless it is leaving with what
    // closes: that would drop focus on the page's body.
    const focused = page.activeElement;
    const isFocusFree =
      focused === page.body || (closing?.contains(focused) ?? false);
    if (frame.isConnected && isFocusFree) frame.focus();
  };
}
