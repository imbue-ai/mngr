// What the backend answers in every scenario unless the scenario says
// otherwise: the ordinary, everything-is-fine answers. Each surface's module
// adds the answers its own pages read.

import type { RouteTable } from "./fakeBackend";
import type { MyReferrals } from "../connector/referrals";
import { LANDING_EXTRAS, SETTINGS_OVERVIEW } from "./fixtures";
import { SURFACE_ANSWERS } from "./scenarios";

const CORE_ANSWERS: RouteTable = {
  "GET /ui/api/settings": { body: SETTINGS_OVERVIEW },
  "GET /ui/api/create/landing-extras": { body: LANDING_EXTRAS },
  // The account's referrals, which the menu bar announces when new ones are granted: none.
  "GET /ui/api/passthrough/connector/*/accounts/me/referrals": {
    body: { has_unseen_referrals: false, remaining_referrals: 0, used_referrals: 0 } satisfies MyReferrals,
  },
};

export function defaultAnswers(): RouteTable {
  return Object.assign({}, CORE_ANSWERS, ...SURFACE_ANSWERS);
}
