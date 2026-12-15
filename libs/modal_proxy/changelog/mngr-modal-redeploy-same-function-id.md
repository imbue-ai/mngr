`DirectModalInterface.deploy` raises `ModalProxyDeployFunctionNotFoundError`, which carries the function id, when Modal refuses a deploy because it cannot find a function id (`Function fu-<id> not found`). It used to raise `ModalProxyAppLockedError`; both are `ModalProxyDeployRetryableError`s.

`find_deploy_missing_function_id` replaces `is_deploy_function_vanished_error`, and returns the id instead of a bool.
