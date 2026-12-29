Fixed a flaky test of abandoning an in-flight SSH connect at shutdown: it now waits for the SSH session it interrupts to start. No behavior change.
