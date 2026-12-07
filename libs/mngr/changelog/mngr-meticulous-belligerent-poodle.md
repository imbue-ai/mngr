The test helper `isolate_home` also clears `MNGR_AGY_USER_HOME`, so tests run from inside an Antigravity agent resolve agy's settings under the temporary home, not the user's real one.
