- Changed: a GCE VM's agent container cap holds back one sixteenth of the VM's RAM, never less than 1 GiB, and the VM's kernel no longer prints a per-task dump before an out-of-memory kill (see the `mngr_vps` entry).

- Added: `mngr start` rewrites the instance's `startup-script` metadata before booting it when the stored script is not the one this mngr renders, then waits for that boot's run, so a VM created by an older mngr gets host-setup changes on its next start and keeps them on later boots. The script is left alone when this machine does not hold the VM's sshd host key.
