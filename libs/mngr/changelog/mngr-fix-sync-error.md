The generated `mngr pair` command reference now says that a pairing with a remote host starts unison again once the host answers after a lost connection. The behaviour itself is in `libs/mngr_pair`.

The test image (`libs/mngr/imbue/mngr/resources/Dockerfile`) now carries unison 2.54.0 and `unison-fsmonitor` instead of Debian's 2.53 package, which has no fsmonitor and is below the floor `mngr pair` now enforces: on x86_64 the upstream static release that `mngr pair` also installs on remote hosts, on other architectures the same release built from source.
