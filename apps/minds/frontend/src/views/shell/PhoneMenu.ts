// The phone bar's More menu: what the wide bar spreads along its right-hand
// side (Notifications, Report a bug, Settings, Share) and the way to another
// account, as one list hung under the bar. Rendered by the Shell while open;
// the button that opens it is the bar's (Titlebar.ts).

import m from "mithril";
import { Badge } from "../components/Badge";
import { Icon16 } from "../components/Icon";
import type { IconName } from "../components/icons";
import { getPlatform } from "../../platform/current";
import { MENU_CLASS, MENU_ROW_CLASS, MenuHighlight, menuDivider, phoneMenuStyle } from "./menu-kit";
import type { ShellState } from "./shell-state";
import { accountButtonLabel, barStatusWorkspaceAgentId, isShareOffered } from "./trail";

export const PHONE_MENU_BUTTON_ID = "phone-menu-btn";

/** A row tall enough for a thumb. */
const PHONE_ROW_CLASS = MENU_ROW_CLASS + " !min-h-11 !px-3 no-underline";

export interface PhoneMenuAttrs {
  shell: ShellState;
  routePath: string;
}

export function PhoneMenu(): m.Component<PhoneMenuAttrs> {
  const highlight = new MenuHighlight();

  function row(options: {
    id: string;
    icon: IconName;
    label: string;
    trailing?: m.Children;
    onclick: () => void;
  }): m.Children {
    return m(
      "button",
      {
        type: "button",
        role: "menuitem",
        id: options.id,
        ...highlight.rowAttrs(options.id),
        class: highlight.rowClass(PHONE_ROW_CLASS, options.id),
        onclick: options.onclick,
      },
      [
        m(Icon16, { name: options.icon, extra: "shrink-0 text-secondary" }),
        m("span", { class: "flex-1 truncate" }, options.label),
        options.trailing ?? null,
      ],
    );
  }

  /** The row for the window's account, which leads to another one. Where the account is chosen on a page of its
   * own it is a plain link to that page; where several accounts are signed in at once it opens their menu. */
  function accountRow(shell: ShellState): m.Children {
    const { capabilities, account } = getPlatform();
    if (!capabilities.hasAccountChoicePage && !capabilities.hasMultipleAccounts) return null;
    const id = "phone-menu-account";
    const content = [
      m(Icon16, { name: "user", extra: "shrink-0 text-secondary" }),
      m("span", { class: "flex-1 truncate" }, accountButtonLabel(shell).name),
      m("span", { class: "shrink-0 type-helper text-tertiary" }, "Switch account"),
      m(Icon16, { name: "chevron-right", extra: "shrink-0 text-tertiary" }),
    ];
    const attrs = {
      role: "menuitem",
      id,
      ...highlight.rowAttrs(id),
      class: highlight.rowClass(PHONE_ROW_CLASS, id),
    };
    return [
      menuDivider(),
      capabilities.hasAccountChoicePage
        ? m("a", { ...attrs, href: account.sessions.chooseAccountUrl(), onclick: () => shell.closePhoneMenu() }, content)
        : m("button", { ...attrs, type: "button", onclick: () => shell.openAccountSwitcher() }, content),
    ];
  }

  return {
    view(vnode) {
      const { shell, routePath } = vnode.attrs;
      if (!shell.isPhoneMenuOpen) {
        highlight.key = null;
        return null;
      }
      const { capabilities } = getPlatform();
      const close = () => shell.closePhoneMenu();
      const unresolvedCount = shell.stores.notifications.unresolvedCount;
      const hasWorkspaceRequest =
        capabilities.hasMachinePermissions &&
        shell.stores.requests.hasPendingForWorkspace(barStatusWorkspaceAgentId(shell));
      return m(
        "div#phone-menu-backdrop",
        {
          class: "fixed inset-0 z-[200] bg-black/20",
          onclick: (event: MouseEvent) => {
            if (event.target === event.currentTarget) close();
          },
        },
        m(
          "div#phone-menu",
          {
            role: "menu",
            "aria-label": "More",
            tabindex: -1,
            style: phoneMenuStyle(PHONE_MENU_BUTTON_ID),
            class: MENU_CLASS + " !rounded-tl-lg",
            oncreate: ({ dom }: m.VnodeDOM) => (dom as HTMLElement).focus(),
            onkeydown: (event: KeyboardEvent & { redraw?: boolean }) => {
              if (!highlight.handleKey(event, event.currentTarget as Element)) event.redraw = false;
            },
          },
          [
            // The feed's entries are what the app keeps on the user's computer, and the requests a workspace's
            // agents wait on: the bar's own rule for its bell.
            capabilities.hasComputer || capabilities.hasMachinePermissions
              ? row({
                  id: "phone-menu-notifications",
                  icon: "bell",
                  label: "Notifications",
                  trailing:
                    unresolvedCount > 0 ? m(Badge, { id: "phone-menu-notifications-badge", count: unresolvedCount }) : null,
                  onclick: () => {
                    close();
                    shell.switchToNotifications();
                  },
                })
              : null,
            capabilities.hasBugReports
              ? row({
                  id: "phone-menu-help",
                  icon: "bug",
                  label: "Report a bug",
                  onclick: () => {
                    close();
                    shell.openHelp();
                  },
                })
              : null,
            row({
              id: "phone-menu-settings",
              icon: "settings",
              label: "Settings",
              trailing: hasWorkspaceRequest ? m(Badge, { id: "phone-menu-permissions-badge" }) : null,
              onclick: () => {
                close();
                shell.openSettingsFromBar();
              },
            }),
            isShareOffered(shell, routePath)
              ? row({
                  id: "phone-menu-share",
                  icon: "share",
                  label: "Share",
                  onclick: () => {
                    close();
                    shell.pressShare();
                  },
                })
              : null,
            accountRow(shell),
          ],
        ),
      );
    },
  };
}
