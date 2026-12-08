Feature: Viewing documents in Files
  A document's view page shows what the document says.

  @view-pdf
  Scenario: A PDF file can be viewed
    Given a workspace that holds the PDF file "report.pdf"
    When that file's view page is opened in Files
    Then the page shows the pages of the document, with their text

  @view-markdown
  Scenario: A Markdown file can be viewed
    Given a workspace that holds the Markdown file "notes.md"
    When that file's view page is opened in Files
    Then the page shows the document formatted as its markup describes

  @view-plain-text
  Scenario: A plain text file can be viewed
    Given a workspace that holds the plain text file "notes.txt"
    When that file's view page is opened in Files
    Then the page shows the file's text
