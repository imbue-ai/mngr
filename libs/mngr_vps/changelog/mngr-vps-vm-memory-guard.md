- Changed: on aws, gcp and azure the agent container's memory cap holds back one sixteenth of the VM's RAM for the VM itself, never less than the previous fixed 1 GiB. A 32 GiB VM now keeps back 2 GiB; VMs of 16 GiB and under are unchanged, and so are Vultr, OVH and imbue_cloud hosts. Under the fixed reserve, a runaway in a 32 GiB container ran the VM itself out of memory before the container's cap was reached.

- Changed: on those three providers host setup sets `vm.oom_dump_tasks = 0`, so the kernel kills a container at its cap within a second of deciding to. Printing the per-task dump first delayed the kill by about a minute on a sandbox of thousands of processes. The line naming the killed process is still logged.

- Added: `mngr start` re-applies the host setup on those three providers and re-runs the memory cap, so a VM created by an older mngr gets host-setup changes on its next start. A failure is logged as a warning and does not fail the start.

- Changed: `build_host_setup_steps`, `apply_host_setup_on_outer` and `generate_cloud_init_user_data` take a `memory_guard` (`VmMemoryGuard`), which defaults to the fixed reserve with the dump left on. `expected_container_memory_cap_bytes` and `render_container_memory_reconcile_script` take the reserve policy.
