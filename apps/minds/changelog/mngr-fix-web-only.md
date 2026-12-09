The web client keeps an existing account out until one of its desktops has been seen on a current release, and follows the connector's new host layout (`specs/web-hosts-and-desktop-gate/spec.md`).

- The web's gate has a new page, "Open Imbue Studio on your computer first.", for an account created before the web was open that no desktop at the minimum version has been seen of. Such an account was let through while its older desktop had not run since the connector's last deploy.

- A tab that was open before a desktop was seen starts over at the gate when the connector refuses one of its requests with `desktop_update_required`.

- A page opened at `/web/signed-out` with no session forgets the keys it keeps and goes on to the path its `next` names, or to the sign-in page, which is where a sign-out on the accounts pages now sends the browser. A page still signed in there shows the account's home page.

- The smoke probes check that the web client's page and the sign-in pages each answer on one host, and that the others redirect.
