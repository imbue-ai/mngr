Feature: Delivery while a subagent's conversation is on screen
  A Claude agent's terminal can show the conversation of one of its subagents in place of the agent's own.
  Claude Code sends whatever is entered there to the conversation on screen, so a message delivered in that state would reach the subagent instead of the agent.

  Background:
    Given a running Claude agent with a subagent

  @subagent-view-blocks
  Scenario: A subagent's conversation on screen blocks delivery by design
    The view on screen is the human's choice, and mngr never switches it.
    Blocking delivery in that state is intended: mngr refuses rather than switch the view back itself, and it says so plainly instead of reporting the message as delivered.

    Given the agent's terminal shows the subagent's conversation
    When a client delivers a message
    Then the message is refused with an actionable error
    And the message does not reach the subagent's conversation
    And delivery to the agent's conversation succeeds again once its conversation is back on screen
