Feature: An account's profile in Settings
  The Account tab shows the display name and the picture of the window's account, and is where both are changed.
  A change is made at Imbue Cloud, so every device and every workspace the account is known to shows it afterwards.

  Background:
    Given Settings is open on the Account tab in a window for the signed-in account "alice@example.com"

  @profile-shown
  Scenario Outline: The Account tab shows the account's picture, name and email
    Given the account has <picture> and <name>
    Then the tab shows <face> beside a name field holding <field>
    And it shows "alice@example.com", which cannot be edited

    Examples:
      | picture    | name                     | face                           | field   |
      | a picture  | the display name "Alice" | that picture, round            | "Alice" |
      | no picture | the display name "Alice" | a monogram of "Alice"          | "Alice" |
      | no picture | no display name          | a monogram of the email        | nothing |

  @name-saved
  Scenario: Saving a changed name changes the account's display name
    Given the account's display name is "Alice"
    When the user types "Alice Chen" in the name field and chooses "Save"
    Then the account's display name is "Alice Chen"
    And every window of the account shows "Alice Chen" as its name on the Account tab

  @name-save-needs-a-change
  Scenario: Save is offered only for a name that differs from the saved one
    Given the account's display name is "Alice"
    Then "Save" is disabled
    When the user types "Alice Chen" in the name field
    Then "Save" is enabled
    When the user types "Alice" in the name field again
    Then "Save" is disabled

  @name-cleared
  Scenario: Saving an empty name clears the display name
    Given the account's display name is "Alice"
    When the user empties the name field and chooses "Save"
    Then the account has no display name

  @picture-cropped-and-set
  Scenario: A chosen image is cropped to a square before it becomes the picture
    When the user chooses "Change photo" and picks an image
    Then a dialog shows the image under a square selection that the user can move and resize
    When the user chooses "Use photo"
    Then the part of the image inside the selection becomes the account's picture
    And the dialog closes

  @picture-crop-cancelled
  Scenario: Cancelling the crop changes nothing
    Given the user chose "Change photo" and picked an image
    When the user chooses "Cancel" in the crop dialog
    Then the dialog closes and the account's picture is as it was

  @picture-not-an-image
  Scenario: A file that is not an image is refused
    When the user chooses "Change photo" and picks a file that cannot be shown as an image
    Then no crop dialog stays open
    And the tab says "Imbue Studio can't read that file as an image."
    And the account's picture is as it was

  @picture-removed
  Scenario: Remove photo is offered only for an account that has a picture
    Given the account has a picture
    When the user chooses "Remove photo"
    Then the account has no picture, and the tab shows a monogram in its place
    And "Remove photo" is no longer offered

  @change-refused
  Scenario: A change Imbue Cloud refuses is explained and leaves the profile as it was
    Given Imbue Cloud refuses the next change of the account's profile, saying why
    When the user saves a changed name
    Then the tab shows Imbue Cloud's reason under the profile
    And the account's display name is as it was

  @change-fails-while-signed-out-at-imbue-cloud
  Scenario: A change made while Imbue Cloud no longer accepts the sign-in offers to sign in
    Given Imbue Cloud no longer accepts the account's sign-in
    When the user saves a changed name
    Then the tab says the sign-in has expired and offers "Sign in"

  @edit-made-elsewhere-arrives
  Scenario: A profile changed on another device or on the web shows here without a restart
    Given the account's display name is changed to "Alice Chen" on another device
    Then within a quarter of an hour the Account tab in this window shows "Alice Chen"

  @picture-nowhere-else
  Rule: The account's picture is drawn on the Account tab and nowhere else in the app's own chrome
    The account switcher and the top bar name an account by its email, with an icon that is the same for every account.
    Rationale: a face in the switcher reads as a person to pick, and the switcher picks which account a window is for.
