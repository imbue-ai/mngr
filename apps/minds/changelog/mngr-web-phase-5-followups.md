- A workspace's Updates page has a "Release channel" select, in the desktop app and on the web: Stable, Beta or Alpha. The workspace holds the channel in its own update settings and updates to the newest release on it. A workspace moved to a channel whose newest release is older than its own version stays as it is until that channel catches up; nothing downgrades it. Opening a workspace in a client on another channel does not move it back.

- The web's Settings has "Channel for new workspaces", under the account: the release channel a workspace created from that browser starts on. Without a choice it is Stable. The desktop app shows no such setting, since a workspace it creates starts on the channel of the app's own build.

- The desktop's fetch of the template's release tags into a workspace that names no version is marked for removal: a workspace that arms its own updates now fetches them itself.

- A workspace created on the web shows its progress: the bar on the creating page moves on an estimate of how long each step usually takes, where it used to stand still until the workspace was ready.

- Imbue Studio in a browser tells a workspace that it relays no AI provider sign-in (`declinesProviderRelay`, embed contract version 20). The workspace's sign-in chooser then opens the provider's page in a new tab by itself and goes straight to the step that takes the code. The desktop app relays sign-ins as before.

- Imbue Studio in a browser has the account menu in its bar, as the desktop app does: it names the account the browser is signed in to and offers "Switch account...", which goes to the sign-in page's "Choose an account" and comes back as the account chosen there. A browser shows one account at a time, in every tab.

- On the web, a workspace's Sharing page draws each app with its own icon, where it drew a letter for every app.

- On the web, the arrow on a workspace's card on the home page is a link that opens the workspace in a new tab, at Imbue Studio's own page for it. It opened the workspace's bare address, without Imbue Studio's bar around it, and still does in a browser the page reports as unsupported, where that address is the one way to see the workspace. Outside the desktop app, the arrow and the same entry in the card's menu are both named "Open in new tab".
