`ModalInterface.deploy` returns what `modal deploy` printed, where it used to return nothing, so a caller can explain a deploy that reported success and left nothing to look up.

`ModalInterface` gains `app_list_json`, which returns the JSON `modal app list --json` prints for an environment.
