// The styleguide (/_dev/styleguide): every token and component of the outer app on one page, reached here from the
// picker instead of by its address in a browser or a console call in the desktop app.

import type { Surface } from "../scenario";

export const STYLEGUIDE_SURFACE: Surface = {
  answers: {},
  scenarios: [
    {
      id: "styleguide",
      group: "Styleguide",
      label: "Every token and component",
      note: "The styleguide page: type, colors, borders, surfaces, radii, elevation, icons, then each component in its states.",
      route: "/_dev/styleguide",
    },
  ],
};
