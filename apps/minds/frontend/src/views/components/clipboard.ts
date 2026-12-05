// The clipboard write behind the copy buttons that confirm the copy for a
// moment, and how long they do.

/** How long a copy button reads "Copied" after a copy. */
export const COPY_FLASH_MS = 1200;

/** Write `text` to the clipboard; whether it got there. False when the page
 * has no clipboard, or the clipboard refuses: the text a copy button copies
 * is on screen and selectable either way, so a refusal costs the confirmation
 * and nothing else. */
export async function writeToClipboard(text: string): Promise<boolean> {
  const clipboard = navigator.clipboard;
  if (!clipboard) return false;
  try {
    await clipboard.writeText(text);
  } catch {
    return false;
  }
  return true;
}
