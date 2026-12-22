# mngr VPS Provider

Base classes and shared infrastructure for running mngr agents on VPS instances.

This package is a library -- it provides abstract base classes that concrete VPS provider implementations (like `mngr_vultr`) build on. It does not register any provider backends itself.

## Placement: container vs. bare

How an agent sits on the VPS is a selectable axis, chosen by the `isolation` config knob and implemented by a `HostRealizer`:

- **`isolation=CONTAINER`** (default): the agent runs inside a Docker container, reached at `<vps_ip>:2222`. This is the original behavior; the architecture below describes it.
- **`isolation=NONE`** (bare): the agent runs directly on the VPS OS as root, reached at `<vps_ip>:22`. Supported only on providers with a machine stop/start lifecycle (aws/gcp/azure) -- a provider without one rejects `isolation=NONE` at create time (`BareIsolationNotSupportedError`), since the idle bare agent powers the machine off and would otherwise strand it.

The provider selects the realizer from `config.isolation` for newly-created hosts, and resolves an existing host's recorded placement (from its `mngr-isolation` instance marker or its record) for operations on it -- so a bare host stays reachable even under a default-container config, and vice versa. The Docker-specific code lives in `docker_realizer.py` and `container_setup.py`; the bare path in `bare_realizer.py`; the rest of the package (provisioning, instance lifecycle, host record, discovery) is shape-agnostic.

## Architecture (container shape)

In the container shape, each VPS runs exactly one Docker container (1:1 mapping). The VPS stays running at all times; stop/start operates on the container. Destroying the host destroys both the container and the VPS.

```
User Machine                              VPS
+------------------+                      +-----------------------------------------+
|                  |   SSH (port 22)      |  VPS OS (Debian/Ubuntu)                 |
|  mngr CLI        | ------------------>  |  (Docker commands over SSH)             |
|                  |                      |  Docker Engine (overlay2 on ext4 root)  |
|  ~/.mngr/        |   SSH (port 2222)    |  +-----------------------------------+  |
|    profile/      | ------------------>  |  | Container (sshd)                  |  |
|      providers/  |   direct to          |  |   /mngr -> /mngr-vol/host_dir     |  |
|        <backend>/|   VPS:2222           |  +-----------------------------------+  |
|          keys/   |                      |  Docker named volume                    |
+------------------+                      |  (mngr-host-vol-<host_id_hex>) is a     |
                                          |  bind-options local volume whose        |
                                          |  device= points at:                     |
                                          |    /mngr-btrfs/<host_id_hex>            |
                                          |  (per-host btrfs subvolume on a         |
                                          |   loop-mounted /var/lib/mngr-btrfs.img) |
                                          |    host_state.json                      |
                                          |    agents/<agent_id>.json               |
                                          |    host_dir/...                         |
                                          +-----------------------------------------+
```

### Key design decisions

- **Docker commands over SSH**: All Docker operations are executed via `ssh user@vps docker ...`, not via the Docker SDK's remote host feature.
- **Direct SSH to container**: The container's sshd port (default 2222) is exposed on the VPS's public IP. mngr connects directly to `<vps_ip>:2222` with key-based authentication.
- **SSH host keys via cloud-init**: Host keys are generated locally and injected into the VPS via cloud-init `user_data`, eliminating TOFU (trust-on-first-use).
- **Per-host docker volume on a btrfs subvolume**: Each VPS has exactly one mngr-managed Docker named volume (`mngr-host-vol-<host_id_hex>`), created with `--driver=local --opt type=none --opt device=/mngr-btrfs/<host_id_hex> --opt o=bind`. The `device=` path is a real btrfs subvolume on a loop-mounted btrfs filesystem (image file `/var/lib/mngr-btrfs.img`, mounted at `/mngr-btrfs` via `/etc/fstab`), which makes the per-host data eligible for `btrfs subvolume snapshot -r` for consistent snapshots. mngr reads and writes metadata (`host_state.json`, `agents/<agent_id>.json`, `host_dir/`) directly on the subvolume by extracting `Options.device` from `docker volume inspect`. Docker itself keeps default `data-root=/var/lib/docker` and `storage-driver=overlay2` (on the ext4 root); only this single volume's storage lives on btrfs.
- **Separate, per-host SSH keypairs**: The VPS root and the container each have their own client keypair, and both are minted per host (see "SSH key material" below), so the material that opens one host never opens another.
- **Outer host reachable by name**: Every container is created with `--add-host host.docker.internal:host-gateway`, so a service the VPS binds on its docker bridge address (the `mngr_latchkey` VPS-resident gateway) is reachable from inside the container as `host.docker.internal` without an address known at create time.

## SSH key material (per-host layout contract)

Every keypair that grants access to a host is minted at `mngr create` under that host's own directory in the provider instance's key dir, `<profile>/providers/<backend>/<instance>/keys/host_keys/<host-uuid-hex>/`:

| File | Purpose |
|---|---|
| `vps_ssh_key` / `vps_ssh_key.pub` | Client key for the VPS root (`root@vps:22`). The public half is uploaded to the cloud under the per-host name `mngr-<provider>-<host_id>` and authorized on root by the first-boot bootstrap. Under bare placement this is also the agent key. |
| `container_ssh_key` / `container_ssh_key.pub` | Client key for the agent container's sshd (`vps:2222`). Container placement only. |
| `host_key` / `host_key.pub` | The VPS sshd's host keypair, injected at first boot so strict host-key checking works on the first connection. |
| `container_host_key` / `container_host_key.pub` | The container sshd's host keypair, likewise injected. |
| `known_hosts` (symlink) | Convenience for consumers handed only the agent key path, which derive the pinned-host-keys file as its sibling. Points at whichever provider-wide store that key's endpoint is pinned in (`container_known_hosts` for container placement, `vps_known_hosts` for bare). |

The host-key *pins* stay in the two provider-wide files, `keys/vps_known_hosts` and `keys/container_known_hosts`, whose `.pins.json` sidecar attributes every pin to its host. A host's pins are its records there, read with `load_host_key_record(known_hosts_path, host_id)`; every pin `mngr_vps` writes for a host is attributed, so nothing outside the per-host directory plus those two records is needed to reach a host. Destroy removes the per-host directory and both records once the VPS is gone, so a recycled host id can never inherit stale material; when the cloud destroy itself fails, the material is kept (with a warning) so the surviving instance stays reachable and destroyable from this machine.

This directory is the complete set of material that grants access to one host. A consumer that carries a host's access to another machine collects exactly this directory (plus the host's two pin records) and nothing provider-wide; the layout is published as `VPS_HOST_ACCESS_MANIFEST` (`primitives.py`, a `HostAccessManifest` from mngr core), which the provider's own key paths resolve through, so such a consumer reads the file and store names from here rather than restating them. The published layout is the container-placement one (its per-host `known_hosts` link names `container_known_hosts`; bare placement links `vps_known_hosts` instead, and the manifest does not describe that variant), and minds materializes container placement only. Read paths never mint the VPS-root key: an operation on a host whose per-host `vps_ssh_key` is absent fails with `VpsHostKeyMissingError` before any SSH attempt (the container client key keeps resolve-or-mint semantics, per `specs/provider-shape.md` section 3.9).

### Compatibility with hosts created before per-host VPS-root keys

Hosts created by earlier releases only authorize the provider-wide `keys/vps_ssh_key`. That file is no longer created, but it is still read as a fallback when a host has no per-host `vps_ssh_key`, so such hosts stay reachable, listable, and destroyable from the machine that created them. They are not covered by the per-host layout contract above (their access material is provider-wide), and a machine without that legacy key cannot reach them.

## Modules

- `vps_client.py` -- Abstract `VpsClientInterface` that concrete providers implement (create/destroy instances, SSH key management)
- `vps_keys.py` -- Minting (create path) and strict resolution (read paths) of the per-host VPS-root client key
- `instance.py` -- `VpsProvider` implementation with full lifecycle (create, stop, start, destroy, snapshots, discovery)
- `host_store.py` -- `VpsHostStore` for reading/writing host records on the unified per-host volume; constructed via `open_host_store(outer, volume_name)`
- `cloud_init.py` -- Cloud-init user_data generation for VPS provisioning
- `config.py` -- `VpsProviderConfig` base configuration
- `errors.py` -- Error hierarchy (`VpsError`, `VpsProvisioningError`, etc.)
- `primitives.py` -- VPS-specific types (`VpsInstanceId`, `VpsInstanceStatus`, etc.)

## Configuration

The base config (`VpsProviderConfig`) provides these settings:

<!-- BEGIN GENERATED CONFIG TABLE (scripts/make_cli_docs.py) -->
| Field | Default | Description |
|---|---|---|
| `isolation` | `CONTAINER` | How the agent is isolated on its VPS. CONTAINER (the default) runs the agent in a Docker container; NONE runs it directly on the VPS OS. Selects the realizer the provider uses; the default preserves the original container behavior. |
| `host_dir` | `/mngr` | Base directory for mngr data on the agent host. With container isolation this is the path inside the container; with bare isolation it is the path on the VM's OS. |
| `volume_home_path` | `None` | Container path (e.g. /home/user) symlinked onto the unified host volume's home/ subdirectory, so the whole tree persists on the volume while mngr data lives in a subdirectory (host_dir must then be a path strictly inside it, e.g. /home/user/.mngr). When unset, host_dir symlinks to the volume's host_dir/ subdirectory exactly as before. Only used by the container (docker) isolation mode. |
| `default_image` | `debian:bookworm-slim` | Default Docker image |
| `default_idle_timeout` | `800` | Idle timeout in seconds |
| `default_idle_mode` | `IO` | Idle detection mode |
| `default_activity_sources` | (all sources) | Default activity sources |
| `ssh_connect_timeout` | `60.0` | SSH connection timeout in seconds |
| `instance_boot_timeout` | `300.0` | Timeout for the cloud instance to become reachable, in seconds |
| `docker_install_timeout` | `300.0` | Docker installation timeout in seconds |
| `container_ssh_port` | `2222` | Container sshd port exposed on VPS |
| `default_region` | `ewr` | Default cloud region (provider subclasses override the default) |
| `default_start_args` | `()` | Default `docker run` arguments |
| `auto_shutdown_seconds` | `None` | When set, the host OS halts itself after about this many seconds (rounded up to whole minutes, the granularity `shutdown` accepts) -- a hard max-lifetime cap, distinct from the activity-based default_idle_timeout. Whether the halt stops, terminates, or deletes the instance is provider-specific (see the provider's README). |
| `docker_runtime` | `None` | Container runtime to pass to `docker run --runtime` (e.g. 'runsc' for gVisor). When None (the default), no `--runtime` flag is added and the VPS Docker daemon uses its configured default. The named runtime must be installed and registered on the VPS (see `install_gvisor_runtime`), otherwise container creation fails with Docker's native 'unknown runtime' error. Override via MNGR__PROVIDERS__<NAME>__DOCKER_RUNTIME. |
| `install_gvisor_runtime` | `false` | When True, VPS provisioning installs and registers the gVisor `runsc` runtime with the Docker daemon (idempotent; a no-op when runsc is already present, e.g. baked into the image). This only installs the runtime -- set `docker_runtime='runsc'` to actually run containers under it. |
| `builder` | `DOCKER` | Image builder used on the VPS. DOCKER (default) runs native `docker build` over SSH. DEPOT runs `depot build --load` over SSH, auto-installs the depot CLI on the VPS the first time, and requires DEPOT_TOKEN in the agent's environment (DEPOT_PROJECT_ID optional, only forwarded when set). |
| `btrfs_mount_path` | `/mngr-btrfs` | Path on the outer where the loop-mounted btrfs filesystem holding the per-host unified docker volume is mounted. The per-host subvolume lives at ``<btrfs_mount_path>/<host_id_hex>`` and is bound into the agent container via ``docker volume create --opt device=...``. |
| `btrfs_loop_file_path` | `/var/lib/mngr-btrfs.img` | Path on the outer's root filesystem where the loop-backed btrfs image file is stored. Allocated with ``fallocate`` and mounted via an ``/etc/fstab`` entry so it survives VPS reboots. |
| `outer_disk_reserved_gb` | `20` | Gigabytes of free space on the outer's root filesystem to hold back from the btrfs loop file at provisioning time. Loop file size is computed as ``free_gb - outer_disk_reserved_gb``; ``VpsProvisioningError`` is raised when the result is not positive. |
<!-- END GENERATED CONFIG TABLE -->

## Build and start args

Build args (`-b`) serve two purposes: VPS provisioning and Docker image building.

**Provider-specific args** use a per-provider prefix (`--aws-`, `--vultr-`, `--ovh-`) and are consumed by the provider. Example shape for the common knobs:

```
--<provider>-region=REGION       # Cloud region (aws / vultr / ovh)
--<provider>-instance-type=TYPE  # AWS only — EC2 instance type
--<provider>-plan=PLAN           # Vultr / OVH plan
--ovh-datacenter=DC              # OVH-specific alias for --ovh-region=
--git-depth=N                    # Shared — git clone depth (about the *local* mngr build context)
```

The old shared `--vps-*` prefix is no longer accepted. Migration: rename `--vps-region=` to `--aws-region=` / `--vultr-region=` / `--ovh-region=` for the relevant provider; rename `--vps-plan=` to `--aws-instance-type=` (AWS) / `--vultr-plan=` / `--ovh-plan=`.

**All other build args** are passed through to `docker build` on the VPS:
```
--file=Dockerfile     # Use a specific Dockerfile
.                     # Build context (local directory, uploaded to VPS)
```

Provider implementations must not use flags that conflict with Docker build flags. All provider-specific flags must use their provider prefix.

**Example**: Create a host with a custom Dockerfile on a specific Vultr plan:
```bash
mngr create my-agent --provider vultr -b --vultr-plan=vc2-2c-4gb -b --file=Dockerfile -b .
```

**Start args** (`-s`) are passed to `docker run`:
```
--cpus=2              # CPU limit for container
--memory=4g           # Memory limit
```

## Published ports

`mngr create --publish <port>[/<protocol>]` (or the create template key `publish`) publishes a guest port the agent's workload listens on.
In the container shape the realizer adds `-p 0.0.0.0:<port>:<port>/<protocol>` beside the sshd mapping, so the port is reachable at the VM's public address at the same number; in the bare shape the workload binds the VM port itself.
The endpoints (`host` is the VM's public IP, `host_port` equals the guest port) are recorded on the host and reported by `mngr list --format json` under `host.published_endpoints` for running and stopped hosts alike.
Declaring port 22 is refused, since it is the container's sshd.

Providers with a managed firewall (aws, gcp, azure) open published ports from every source in the rule their `prepare` command creates, from the config's `firewall_published_ports` list (or the `--publish` flags of `prepare`); a create that declares a port not in that list fails before any resource is created.
OVH and Vultr manage no firewall, so every declared port is published as it is.

## Host lifecycle (container shape)

| Operation | What happens |
|-----------|-------------|
| `create` | Provision VPS, install Docker via cloud-init, prepare the btrfs loop filesystem on the outer (install `btrfs-progs`, `fallocate` + `mkfs.btrfs` the loop file, loop-mount it, persist via `/etc/fstab`, `btrfs subvolume create` the per-host subvolume), create the bind-options unified `mngr-host-vol-<hex>` volume pointing at that subvolume (seeded with empty `host_dir/` and `agents/`), run container, set up SSH, write `host_state.json` |
| `stop` | `docker stop` the container. VPS keeps running. |
| `start` | `docker start` the container. Wait for SSH. |
| `destroy` | Remove container, best-effort `btrfs subvolume delete` of the per-host subvolume (drops `host_state.json`, `agents/`, and `host_dir/` together), remove the docker named volume entry, destroy VPS (which also takes the loop file with it), clean up SSH keys |
| idle timeout | `docker stop` the container. VPS keeps running. |

On the offline-capable providers (aws/gcp/azure), a VM the cloud lists as up but that does not answer over SSH is listed as `UNKNOWN` with its agents from the state store, and `mngr stop --stop-host` stops it through the cloud API alone, so `mngr stop --stop-host` followed by `mngr start` power-cycles it.

In the bare shape (`isolation=NONE`) there is no container, volume, or btrfs: `create` installs host packages and the `host_dir` layout under a fixed root-disk directory (`/var/lib/mngr-host`) with the agent running as the VM's root sshd; `stop`/`start`/idle stop and restart the whole machine (the substrate's job); `destroy` destroys the VPS. Because the machine is unreachable while stopped, offline-capable providers (aws/azure/gcp) mirror the host record to a `HostStateStore` (object-storage bucket or GCP metadata) so `mngr list`/`start` still work; this mirror also serves stopped container hosts on those providers.

## Host and container hardening

Every provider built on `VpsProvider` gets the same hardening, applied by the shared host setup (`host_setup.py`, run by cloud-init, the GCE startup script, or over SSH) and by the start-arg composition. Nothing needs configuring; the details are in `specs/vps-container-parity.md`.

- **Container memory cap.** Unless your `default_start_args` or `-s` set an explicit `--memory` (which is honored as given), the agent container is capped at the VM's RAM minus a reserve for the VM's own daemons (`--memory-swap` equal to `--memory`, so the container is shed under pressure instead of thrashing). The reserve is 1 GiB on Vultr and OVH. On aws, gcp and azure it is one sixteenth of the VM's RAM and never less than 1 GiB: 2 GiB of a 32 GiB VM, and still 1 GiB at 16 GiB and under. The every-boot `mngr-vps-container-memory.service` re-applies the cap from `MemTotal`, so a resized VM re-caps on its next boot; `create` runs it once right after the container starts and fails if the cap did not apply. A VM too small to leave any room after the reserve is left uncapped. `MinimalVpsProvider` (an externally provisioned VPS) skips the create-time run and verification; the unit, if installed, still caps at boot.
- **No task dump on an out-of-memory kill** (aws, gcp, azure). Host setup sets `vm.oom_dump_tasks = 0` (`/etc/sysctl.d/90-mngr-oom.conf`). With the dump on, the kernel prints one line per task to the console before it kills anything, which on a sandbox of thousands of processes delayed the kill by about a minute; with it off the kill follows the decision within a second. The line naming the killed process is still logged.
- **Host setup is re-applied on `mngr start`** (aws, gcp, azure). A VM gets the host setup when it is created, so each resume runs it again to bring a VM created by an older mngr up to date, then re-runs the memory cap. aws and azure run the steps over SSH; gcp rewrites the instance's `startup-script` before the boot, when it differs, and waits for that boot's run. A failure is logged as a warning and the host starts with the setup it had.
- **tmpfs under gVisor.** When `docker_runtime = "runsc"`, `/run` is mounted as tmpfs (runsc with `--overlay2=none` leaves the rootfs on a filesystem that refuses to hard-link a unix socket, which is how supervisord installs its control socket) and `/tmp` as an executable tmpfs capped at one eighth of the VM's RAM (512 MiB on a 4 GB VM, about 1 GiB on 8 GB, never below 256 MiB): a tmpfs is memory the container's own limit counts, so the cap turns a runaway write into "No space left on device" instead of an OOM kill of the whole sandbox. Mounts you already pass in `default_start_args` or `-s` are not repeated.
- **VM /tmp on disk.** Debian 13 would mount the VM's `/tmp` as a RAM-backed tmpfs; host setup overrides `tmp.mount` with a bind of `/var/lib/mngr-tmp` so it stays on the root disk, and build contexts are staged under docker's data root rather than `/tmp`.
- **VM sshd.** `/etc/ssh/sshd_config.d/60-mngr.conf` sets `MaxSessions 100`, `MaxStartups 100:30:200`, `PermitRootLogin prohibit-password`, `PasswordAuthentication no`, `KbdInteractiveAuthentication no`, and `PerSourcePenalties no` where sshd supports it. Re-runs restart sshd only when the file's content changed.
- **Container restart policy.** Every container runs with `--restart=unless-stopped` unless your `default_start_args` or `-s` already set a policy, so an OOM kill, a daemon restart, or a VM reboot brings a running container back on its own, while `mngr stop --stop-host` and the idle stop leave it stopped. On such a restart the entrypoint relaunches sshd and then runs the image's start hook, `/usr/local/bin/mngr-container-start-hook`, when the image installs one (detached, so a slow hook never holds up the container): that is where an image relaunches whatever else it needs, since mngr itself starts nothing but sshd. A container that did stop behind mngr's back still lists its agents and shows the host as `STOPPED`, and `mngr start` revives it.
- **Memory headroom for the container.** The VM runs `mngr-vps-container-meminfo.service`, which publishes each agent container's cgroup limit and headroom into the container's volume as `/mngr-vol/.host-meminfo` (the gen-2 slice VMs' format), four times a second. Under gVisor the sandbox's own `/proc/meminfo` cannot see the memory the runtime is charged against the cap, so an in-container memory guard such as earlyoom reads this file to act before the cgroup is at its limit. An uncapped container gets no file.
- **Locked memory under runsc.** A runsc container gets `--ulimit memlock=64 MiB` (unless your start args set one): gVisor's default is 64 KiB and it measures `mlockall` against the whole mapped address space, so no small daemon inside could lock itself in.
- **Docker daemon and journal bounds.** Container logs rotate (`json-file`, `max-size 50m`, `max-file 3`), the build cache is bounded (`defaultKeepStorage 1GB`), and the journal is capped at 512 MiB. The `daemon.json` is merged with jq so the gVisor runtime entry survives, and docker is restarted only when it is already running and the canonical content changed.

## Sizing

A host's size is its cloud instance shape, chosen at create through the provider's build args (`--aws-instance-type=`, `--gcp-machine-type=`, `--azure-vm-size=`, `--vultr-plan=`, `--ovh-plan=`) and fixed for the life of the host (see `libs/mngr/docs/concepts/hosts.md`, "Sizing"). Right after the instance exists, `create` asks the cloud what that shape is (`VpsClientInterface.get_instance_shape`: vCPUs, RAM, and the root disk) and records it on the host record (`VpsHostConfig.shape`), so `mngr list` reports `host.resource` from the record alone, for a stopped host as much as a running one. A describe that fails is logged and the host lists with an unknown size rather than failing the create.

The three cloud providers with a configurable root disk share one knob, `root_disk_size_gb` on `OfflineCapableVpsProviderConfig` (default 30 GB). Their former per-cloud names (`root_volume_size_gb` on AWS, `boot_disk_size_gb` on GCP, `os_disk_size_gb` on Azure) are still accepted as deprecated aliases and fold into the unified field; setting both to different values is a config error. Vultr and OVH bundle the disk with the plan and have no knob.

The reported size is the VM's: with container isolation the agent container is capped at the VM's RAM minus a reserve (see "Host and container hardening"), and its data lives on a loop file carved from the root disk minus `outer_disk_reserved_gb`.

A host record written before shapes were recorded has none; the provider then answers from a small static table of the plans in use at the time (the provider default plus the sizes the Imbue Studio create form offers, with the configured root disk as the best estimate of the disk) and otherwise lists the size as unknown.

## Implementing a new VPS provider

To add support for a new VPS provider (e.g., DigitalOcean, Hetzner):

1. Create a new package (e.g., `mngr_digitalocean`)
2. Implement `VpsClientInterface` with the provider's API
3. Subclass `VpsProvider` and override the two discovery extension points:
   - `_list_provider_vps_entries()` — return one `VpsListingEntry` (SSH-reachable hostname -- a public IPv4 or a provider DNS name like OVH's `serviceName` -- plus the host id from the instance's `mngr-host-id` tag) per VPS tagged with `mngr-provider=<self.name>`; `listing_entry_from_host_id_marker` does the parsing and skips rows without a usable host id
   - `_credentials_configured()` — return whether the provider's API credentials are resolvable
   The shared discovery flow (SSH-into-each-VPS with that host's own key, read state container, fall back to cache on failure)
   lives on `VpsProvider` itself; subclasses only need to wire up these two hooks.
4. Override `_supports_bare_isolation` to return True only if the provider's substrate can stop and later restart a machine (required for `isolation=NONE`; the default is False)
5. Create a `ProviderBackendInterface` implementation and register via pluggy entry points

The btrfs loop-file setup is provided by the container realizer (`DockerRealizer`, in its `realize_placement`); new providers do not need to install `btrfs-progs` or wire up the loop mount themselves as long as the outer host is a Debian-family Linux with `apt-get` available.

## Compatibility

This release moves the per-host unified docker volume onto a loop-mounted btrfs filesystem (the volume itself becomes a bind-options local volume backed by `<btrfs_mount_path>/<host_id_hex>`). Existing vultr / ovh hosts created on the prior plain-`docker-volume-create` layout cannot be discovered or managed after upgrade. Destroy and recreate them. This is the same breaking-change shape as the earlier "two-volume consolidation" change.
