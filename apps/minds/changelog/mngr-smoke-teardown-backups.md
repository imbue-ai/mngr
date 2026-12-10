The smoke suite's teardown deletes every backup repository a smoke account holds and removes its destroyed workspace records. A destroyed workspace's backup is kept thirty days and holds one of the plan's repository slots, so the persistent account had reached its cap of twenty on staging and production, and every create after that went through the app's quota eviction.

A smoke test that launched the app keeps the app's logs under `.test_output/smoke/<test name>/app-logs/` when it passes as well as when it fails.

The minds-v0.11.3 deploy record says what the two timing anomalies of its production smoke runs were. The testing overview names the one-host redirect probe among the twelve probes that skip on a dev env, the box-ordering guide says `pool create` checks a bake's region label, and the release runbook places the early release-tier dispatch before the changelog consolidation.
