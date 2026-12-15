A workspace now recolors the moment its color is changed in Imbue Studio, in every window showing it, instead of on its next restart. The chrome sends the workspace a new embed contract message, `minds:workspace-color` (contract v23, `apps/minds/docs/embed-contract.md`): the workspace wears the color at once and then confirms it against its own `color` label, which has the last word.

- The chrome sends `{ hex }` (a `#rrggbb` color) whenever the workspace list it holds shows a new color for the mounted workspace, and once more right after the page announces `minds:workspace-ready`, so a page that loaded mid-change catches up.

- An older workspace ignores the message; a workspace facing an older chrome never hears it and picks the color up on its next restart.
