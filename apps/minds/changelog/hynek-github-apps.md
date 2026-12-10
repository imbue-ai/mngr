- A request for GitHub can be answered by signing in through the Imbue Studio GitHub app instead of having a personal access token created for you. Its dialog ends on an "Advanced" section, closed until you open it, with one switch: "Sign in with the Imbue Studio GitHub app". With it on, Approve has you authorize the app, in your own browser in the desktop app. Signing in is otherwise unchanged.

- The app reaches only the accounts, organizations and repositories it is installed on (https://github.com/apps/imbue-studio), which is how you choose what a connection can reach. A sign-in does not check for an installation.

- In a workspace's Permissions, Add connection has a small arrow beside the Connect or Add account button of a service that signs in through a browser and also takes a token. It opens "Advanced: connect with a token", and for GitHub "Advanced: connect with the Imbue Studio GitHub app" ahead of it. The button itself still signs in, and another account of a service asks for an account name with its token.

- A GitHub account connected through the app is signed in to through the app again when it needs it, unless you turn the dialog's switch off.

- The GitHub app is offered in the web client too, where it is authorized in the sign-in's remote browser. It needs a workspace whose sign-in browser is recent enough; an older one refuses the sign-in and says so, instead of creating a token.

- The bundled latchkey moves to 3.32.0, which supports streamed responses, uses less memory per request, and checks the state of every OAuth sign-in.
