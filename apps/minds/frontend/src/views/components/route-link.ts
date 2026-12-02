import m from "mithril";
import { getPlatform } from "../../platform/current";

// Anchor attrs for INTERNAL navigation: keep the real href (hover preview,
// copy-link, middle-click) but intercept the click so the router handles it
// -- with a path prefix a bare href would otherwise trigger a full document
// reload (or, for "#!/...", nothing at all). The href carries the prefix the
// router's routes are under, so a copied or middle-clicked link is the page's
// real address. Server-owned routes like /auth/login must NOT use this; they
// are real navigations.
export function routeLinkAttrs(target: string): m.Attributes {
  return {
    href: getPlatform().routePrefix + target,
    onclick: (event: MouseEvent) => {
      event.preventDefault();
      m.route.set(target);
    },
  };
}
