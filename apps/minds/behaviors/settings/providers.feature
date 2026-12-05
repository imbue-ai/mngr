Feature: Providers in Settings
  The desktop app configures where workspaces can run in Settings, and nowhere on the home page.
  What an account owns is on its Account tab; what belongs to this computer is under the Studio tab's "This computer", the same in every window.

  @account-providers
  Scenario: The Account tab lists the providers the window's account owns
    Given a window for the signed-in account "alice@example.com", which owns the AWS connection "work-aws"
    And the local account owns the connection "home-gcp", and "bob@example.com" is signed in and owns the connection "bob-azure"
    When the user opens Settings on the Account tab
    Then under "Providers" the tab lists Alice's Imbue Cloud and "work-aws", each with its status
    And it lists neither "home-gcp" nor "bob-azure"
    And it says this computer's own providers are under Studio's "This computer", with a link that opens that section

  @computer-providers
  Scenario Outline: This computer lists the same providers in every window
    Given the local account owns the connection "home-gcp"
    When the user opens Settings on the Studio tab's "This computer" in a window for <account>
    Then under "Providers" it lists each provider that belongs to this computer, with its status and no controls
    And under "Connections on this computer only" it lists "home-gcp" with "Edit" and "Remove", and offers "Add connection"

    Examples:
      | account                                 |
      | the local account                       |
      | the signed-in account "alice@example.com" |

  @provider-problem-shown-on-its-row
  Scenario: A provider whose check failed says why on its own row
    Given the last check of the connection "work-aws" failed
    When the user opens the section of Settings that lists "work-aws"
    Then its row is marked "Error" and says the provider's reason and what would fix it, with the raw error behind "See details"
    And the row offers "Check again"

  @home-page-has-no-providers
  Scenario: The home page says nothing about providers
    Given a provider's last check failed
    When the user visits a home page
    Then the page lists no provider, counts none, and links to none

  @add-connection-to-an-account
  Scenario: Add connection on the Account tab adds a connection the account owns
    Given a window for the signed-in account "alice@example.com", which has a master password entered on this computer
    When the user chooses "Add connection" on the Account tab
    Then the add-connection dialog opens with Alice as its owner and no choice of another
    When the user completes it
    Then the new connection is listed on Alice's Account tab

  @add-connection-on-this-computer
  Scenario: Add connection under This computer adds a connection the local account owns
    When the user chooses "Add connection" under "Connections on this computer only"
    Then the add-connection dialog opens with the local account as its owner and no choice of another
    When the user completes it
    Then the new connection is listed under "Connections on this computer only" in every window

  @add-connection-needs-a-master-password
  Scenario: Adding a connection to an account with no master password asks for one first
    Given a window for the signed-in account "alice@example.com", which has no master password
    Then the Account tab offers "Add connection"
    When the user chooses it
    Then a dialog says a connection's keys sync encrypted under a master password, and asks for a new one, typed twice
    And it says a connection can be kept on this computer alone instead, under Studio's "This computer"
    When the user sets a master password in the dialog
    Then the add-connection dialog opens with Alice as its owner

  @add-connection-needs-the-master-password-entered
  Scenario: Adding a connection to an account whose master password was not entered here asks for it first
    Given a window for the signed-in account "alice@example.com", whose master password has not been entered on this computer
    When the user chooses "Add connection" on the Account tab
    Then a dialog asks for the account's master password
    When the user enters it
    Then the add-connection dialog opens with Alice as its owner

  @master-password-dialog-put-away
  Scenario: Putting the master password dialog away adds nothing
    Given the master password dialog is open after the user chose "Add connection"
    When the user chooses "Cancel"
    Then no add-connection dialog opens, and the account's master password is as it was

  @edit-locked-connection
  Scenario: Editing a connection of an account whose master password was not entered here asks for it first
    Given a window for the signed-in account "alice@example.com", whose master password has not been entered on this computer, and which owns the connection "work-aws"
    Then the row of "work-aws" is marked "Locked" and offers "Edit"
    When the user chooses "Edit" and enters the master password in the dialog that asks for it
    Then the dialog that replaces the credentials of "work-aws" opens

  @remove-connection-in-use
  Scenario: A connection that workspaces still use cannot be removed
    Given the connection "work-aws" is used by one workspace
    Then its "Remove" is disabled, and says the workspace has to be removed first

  @dialogs-leave-settings-open
  Scenario: Closing a providers dialog with Escape leaves Settings open
    Given the add-connection dialog is open over Settings
    When the user presses Escape
    Then the dialog closes and Settings is still open on the place it was

  @no-providers-on-the-web
  Scenario: A page the connector serves shows no providers
    Given the web app, signed in as "alice@example.com"
    When the user opens Settings on the Account tab
    Then the tab shows no "Providers" section
