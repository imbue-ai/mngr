Feature: Settings and its three tabs
  Settings opens on the place that fits what the window shows, and its three tabs hold the app's settings, the window's account, and the pick's pages.

  @settings-opens-on
  Scenario Outline: The bar's Settings button opens on what the window shows
    Given a main window showing <content>
    When the user chooses Settings in the bar
    Then Settings opens on <place>

    Examples:
      | content                                                                         | place                                                           |
      | the account's home page                                                         | the Studio tab                                                  |
      | one of the account's own workspaces                                             | the Workspace & apps tab, on that workspace's General page      |
      | one of the account's own workspaces, whose agents wait on a permission request  | the Workspace & apps tab, on that workspace's Permissions       |
      | a workspace another person shared with the account                              | the Workspace & apps tab, on that workspace's About page        |

  @three-tabs
  Scenario: Settings has three tabs
    Given a window for an account that owns a workspace
    When the user opens Settings
    Then under the title "Settings" a row of tabs offers "Studio", "Account", and "Workspace & apps"
    And the Studio tab holds the app's own sections
    And the Account tab holds the window's account
    And the Workspace & apps tab holds the pick's pages under the picker

  @workspace-tab-needs-a-pick
  Scenario: The Workspace & apps tab is offered only while there is something to pick
    Given a window for an account with nothing the picker could offer
    When the user opens Settings
    Then the row of tabs offers "Studio" and "Account" only
    And an address that names the Workspace & apps tab shows the Studio tab

  @tabs-keep-their-place
  Scenario: A tab comes back to the entry it was left on
    Given Settings is open on the Studio tab's "Updates" section
    When the user chooses the Account tab and then the Studio tab again
    Then the Studio tab shows "Updates"

  @address-carries-the-place
  Scenario: A reload comes back to the same place in Settings
    Given Settings is open on the Sharing page of an app of one of the account's workspaces
    When the window is reloaded
    Then Settings is open on that app's Sharing page of that workspace

  @moving-adds-no-history
  Scenario: Moving around inside Settings adds nothing to the window's history
    Given the user opened Settings from a workspace, and then changed its tab, its entry, and its pick
    When the user steps back once in the window's history
    Then the window shows the workspace, with Settings closed

  @account-tab
  Scenario: The Account tab shows the window's account and no other
    Given the accounts "alice@example.com" and "bob@example.com" are signed in
    When the user opens Settings on the Account tab in a window for Alice
    Then the tab shows Alice's account: her picture, name and email, her plan and usage, her notification email, her master password, and "Log out"
    And the tab has no rail, and nothing on it names Bob
    And nothing about Bob's plan or settings is read

  @account-tab-follows-the-window
  Scenario: Moving the window to another account shows that account
    Given Settings is open on the Account tab in a window for Alice, and Bob is signed in too
    When the user moves the window to Bob with the account switcher and opens Settings on the Account tab
    Then the tab shows Bob's account

  @account-tab-on-the-local-account
  Scenario: In a window on the local account the Account tab says what that account is
    Given a window for the local account
    When the user opens Settings on the Account tab
    Then the tab is headed "Local account" and says its workspaces stay on this computer
    And it offers "Add account", which starts the browser sign-in
    And it says the local account's cloud connections are under Studio's "This computer", with a link that opens that section

  @add-account-moves-the-window
  Scenario: Signing in from "Add account" moves the window to the account that signed in
    Given Settings is open on the Account tab in a window for the local account
    And the account "alice@example.com" is not signed in and has no workspace on this installation
    When the user chooses "Add account" and signs in as Alice in the browser
    Then Settings closes and the window shows Alice's home page

  @account-tab-signed-out
  Scenario: In a window on a signed-out account the Account tab offers to sign in
    Given a window for the account "carol@example.com", which is signed out but has workspaces on this installation
    When the user opens Settings on the Account tab
    Then the tab is headed "carol@example.com" and says the account is signed out on this computer
    And it offers "Sign in", which starts the browser sign-in naming Carol
    And it shows no plan, no settings and no providers

  @home-card-opens-workspace-settings
  Scenario: A home page card opens its workspace's settings without opening the workspace
    Given the account's home page lists the workspace "garden"
    When the user chooses "Workspace settings" in the menu of "garden"'s card
    Then Settings opens on the Workspace & apps tab, on "garden"'s General page
    And the window still shows the home page behind Settings

  @studio-settings-crumb
  Scenario: The home page's "Studio settings" opens the Studio tab
    Given the account's home page
    When the user chooses "Studio settings"
    Then Settings opens on the Studio tab
