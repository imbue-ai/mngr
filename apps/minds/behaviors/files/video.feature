Feature: Playing video in Files
  A video file's view page offers a player for the video.

  @view-mp4
  Scenario: An MP4 video can be played
    Given a workspace that holds the MP4 video "clip.mp4"
    When that file's view page is opened in Files
    Then the page shows a player for the video, ready to play it

  @view-m4v
  Scenario: An M4V video can be played
    Given a workspace that holds the M4V video "clip.m4v"
    When that file's view page is opened in Files
    Then the page shows a player for the video, ready to play it

  @view-mov
  Scenario: A QuickTime movie can be played
    Given a workspace that holds the QuickTime movie "clip.mov"
    When that file's view page is opened in Files
    Then the page shows a player for the video, ready to play it

  @view-webm
  Scenario: A WebM video can be played
    Given a workspace that holds the WebM video "clip.webm"
    When that file's view page is opened in Files
    Then the page shows a player for the video, ready to play it

  @view-mkv
  Scenario: A Matroska video can be played
    Given a workspace that holds the Matroska video "clip.mkv"
    When that file's view page is opened in Files
    Then the page shows a player for the video, ready to play it
