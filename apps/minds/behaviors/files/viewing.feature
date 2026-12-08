Feature: Viewing files in Files
  A file opened in Files is shown on its view page.
  Each scenario names a file type and says what the view page shows of a file of that type.
  The feature says nothing about any other file type, nor about what else Files does with a file of a named one.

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
