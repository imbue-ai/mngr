Feature: Playing audio in Files
  An audio file's view page offers a player for the recording.

  @view-mp3
  Scenario: An MP3 recording can be played
    Given a workspace that holds the MP3 recording "tone.mp3"
    When that file's view page is opened in Files
    Then the page shows a player for the recording, ready to play it

  @view-wav
  Scenario: A WAV recording can be played
    Given a workspace that holds the WAV recording "tone.wav"
    When that file's view page is opened in Files
    Then the page shows a player for the recording, ready to play it

  @view-ogg
  Scenario: An Ogg recording can be played
    Given a workspace that holds the Ogg recording "tone.ogg"
    When that file's view page is opened in Files
    Then the page shows a player for the recording, ready to play it

  @view-m4a
  Scenario: An MPEG-4 audio recording can be played
    Given a workspace that holds the MPEG-4 audio recording "tone.m4a"
    When that file's view page is opened in Files
    Then the page shows a player for the recording, ready to play it

  @view-aac
  Scenario: An AAC recording can be played
    Given a workspace that holds the AAC recording "tone.aac"
    When that file's view page is opened in Files
    Then the page shows a player for the recording, ready to play it

  @view-opus
  Scenario: An Opus recording can be played
    Given a workspace that holds the Opus recording "tone.opus"
    When that file's view page is opened in Files
    Then the page shows a player for the recording, ready to play it

  @view-flac
  Scenario: A FLAC recording can be played
    Given a workspace that holds the FLAC recording "tone.flac"
    When that file's view page is opened in Files
    Then the page shows a player for the recording, ready to play it
