Fixed a test module that used `ImbueCloudAuthError` without importing it, which failed the lint, the type check and two tests of `auth_helper_test.py` on every run.
