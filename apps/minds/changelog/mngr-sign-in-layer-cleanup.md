The web client's sign-in layer, the one that shows a service's login in a streamed browser, is simpler and fits a phone.

- Its header is the title, "Sign in to <service> via remote desktop", with an info button that explains the remote desktop and a close button in the corner in place of Cancel; the countdown with "Open in new tab" after it; and a "Save login" checkbox with its own info button. On a phone the countdown and the checkbox are rows of their own; on a wide window they share one line, the checkbox at its right end. The sentence about the browser running on Modal and the sentence under the checkbox are gone, said instead in the two help dialogs. The remote desktop's help names the text field as the way to type or paste credentials, the streamed browser's phone bar having no Paste button.

- On a phone the browser's picture takes the rest of the screen under the header instead of a short landscape box. On a wide window the card is the picture's width.

- A finished sign-in closes at once. The sentence that said the browser was not remembered, or was too large, or could not be forgotten, is no longer shown; the failure is logged in the browser's console instead.

Escape no longer cancels a sign-in, so a stray Escape meant for the remote browser never ends it; with one of the help dialogs open, it closes that dialog alone.
