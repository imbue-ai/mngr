Test-only (MIND-647): the `snapshot_and_shutdown` acceptance tests no longer fail when Modal is slow to start routing requests to a freshly deployed endpoint.

The tests' fixture used to send one warm-up request after the deploy and failed every test in the module when Modal answered it with `404 modal-http: invalid function call`. That included the two tests that never call the endpoint. A warm-up that got through also proved nothing about later requests, because Modal can stop routing to a new deployment after it has started. Now the fixture only deploys. Each request a test sends is sent again while Modal gives that answer, for up to 60 seconds. Modal gives it only when the request never reached the endpoint. Any other answer goes to the test to judge.

All seven tests in the module are now marked `@pytest.mark.flaky`. Two other Modal failures can still reach them: the function lookup right after a deploy failing (MIND-625), and Modal holding a request without answering (MIND-841).
