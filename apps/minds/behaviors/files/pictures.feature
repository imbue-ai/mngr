Feature: Viewing pictures in Files
  A picture's view page draws the picture.

  @view-png
  Scenario: A PNG picture can be viewed
    Given a workspace that holds the PNG picture "picture.png"
    When that file's view page is opened in Files
    Then the page shows the picture

  @view-jpeg
  Scenario: A JPEG picture can be viewed under either of its extensions
    Given a workspace that holds the JPEG pictures "photo.jpg" and "photo.jpeg"
    When each file's view page is opened in Files
    Then each page shows its picture

  @view-gif
  Scenario: A GIF picture can be viewed
    Given a workspace that holds the GIF picture "animation.gif"
    When that file's view page is opened in Files
    Then the page shows the picture

  @view-webp
  Scenario: A WebP picture can be viewed
    Given a workspace that holds the WebP picture "picture.webp"
    When that file's view page is opened in Files
    Then the page shows the picture

  @view-avif
  Scenario: An AVIF picture can be viewed
    Given a workspace that holds the AVIF picture "picture.avif"
    When that file's view page is opened in Files
    Then the page shows the picture

  @view-bmp
  Scenario: A bitmap picture can be viewed
    Given a workspace that holds the bitmap picture "picture.bmp"
    When that file's view page is opened in Files
    Then the page shows the picture

  @view-ico
  Scenario: An icon file can be viewed
    Given a workspace that holds the icon file "icon.ico"
    When that file's view page is opened in Files
    Then the page shows the icon

  @view-svg
  Scenario: An SVG drawing can be viewed
    Given a workspace that holds the SVG drawing "drawing.svg"
    When that file's view page is opened in Files
    Then the page shows the drawing
