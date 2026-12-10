The release runbook (`apps/minds/docs/deploy/ops/app-release.md`) makes the template's own tests a gate of a cut: default-workspace-template's last `main` CI run is green before the bump, and `test` and `test-offload` are green on the template code that is tagged. A pin refresh is not held to either.

The services runbook (`apps/minds/docs/deploy/ops/services.md`) has an operator confirm a redeployed share relay with `just verify-share-relays` instead of reading the relay's files and journal by hand.

A new runbook, `apps/minds/docs/deploy/ops/frps-secret-rotation.md`, rotates the secret a tier's share relays present to its connector with no tunnel downtime, checked at each step with `just verify-share-relays`; it records its first run, on staging on 2026-12-10.
