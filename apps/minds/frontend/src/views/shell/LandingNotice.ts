// The page drawn in place of the app at an address that asks for none of it
// (`PlatformAdapter.landingNotice`): one sentence, and nothing to do.

import m from "mithril";
import { PageNarrowContainer } from "../components/Layout";

export interface LandingNoticeAttrs {
  sentence: string;
}

export function LandingNotice(): m.Component<LandingNoticeAttrs> {
  return {
    view(vnode) {
      return m(
        PageNarrowContainer,
        m("p", { id: "landing-notice", class: "type-body text-primary" }, vnode.attrs.sentence),
      );
    },
  };
}
