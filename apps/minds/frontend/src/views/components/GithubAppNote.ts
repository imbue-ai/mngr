// What signing in to GitHub through the Imbue Studio GitHub app means, in the
// words every place that offers it uses.

import m from "mithril";
import { GITHUB_APP_INSTALL_LABEL, GITHUB_APP_INSTALL_URL } from "../../machine/githubApp";
import { Link } from "./Link";

export function renderGithubAppNote(attrs: { id?: string; extra?: string } = {}): m.Children {
  return m(
    "p",
    {
      ...(attrs.id === undefined ? {} : { id: attrs.id }),
      class: `type-helper text-secondary ${attrs.extra ?? ""}`.trimEnd(),
    },
    [
      "Instead of a token with broad access being created for you, you authorize the app. " +
        "It reaches only the accounts, organizations and repositories you install it on, at ",
      m(Link, { href: GITHUB_APP_INSTALL_URL, target: "_blank", rel: "noopener" }, GITHUB_APP_INSTALL_LABEL),
      ".",
    ],
  );
}
