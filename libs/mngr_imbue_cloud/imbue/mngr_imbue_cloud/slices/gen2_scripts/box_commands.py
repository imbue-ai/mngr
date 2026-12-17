import shlex
from collections.abc import Sequence
from typing import Final

from pydantic import Field

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.imbue_common.pure import pure
from imbue.mngr_imbue_cloud.slices.gen2_scripts.errors import MalformedBoxOutputError
from imbue.mngr_imbue_cloud.slices.gen2_scripts.layout import GEN2_BUDGET_USAGE_MARKER
from imbue.mngr_imbue_cloud.slices.gen2_scripts.layout import GEN2_BY_ORDINAL_DIR
from imbue.mngr_imbue_cloud.slices.gen2_scripts.layout import GEN2_GATEWAY_IP_PLACEHOLDER
from imbue.mngr_imbue_cloud.slices.gen2_scripts.layout import GEN2_INSTANCES_DIR
from imbue.mngr_imbue_cloud.slices.gen2_scripts.layout import GEN2_MAC_PLACEHOLDER
from imbue.mngr_imbue_cloud.slices.gen2_scripts.layout import GEN2_NO_DISK_MARKER
from imbue.mngr_imbue_cloud.slices.gen2_scripts.layout import GEN2_NO_UNITS_MARKER
from imbue.mngr_imbue_cloud.slices.gen2_scripts.layout import GEN2_ORDINAL_PLACEHOLDER
from imbue.mngr_imbue_cloud.slices.gen2_scripts.layout import GEN2_PUBLISHED_PORTS_ENV_KEY
from imbue.mngr_imbue_cloud.slices.gen2_scripts.layout import GEN2_SLICE_SUBNET_BASE
from imbue.mngr_imbue_cloud.slices.gen2_scripts.layout import GEN2_VM_IP_PLACEHOLDER
from imbue.mngr_imbue_cloud.slices.gen2_scripts.layout import SlicePortDeclaration
from imbue.mngr_imbue_cloud.slices.gen2_scripts.layout import derive_slice_network
from imbue.mngr_imbue_cloud.slices.gen2_scripts.layout import distinct_guest_ports
from imbue.mngr_imbue_cloud.slices.gen2_scripts.layout import gen2_instance_dir
from imbue.mngr_imbue_cloud.slices.gen2_scripts.layout import published_port_placeholder
from imbue.mngr_imbue_cloud.slices.gen2_scripts.layout import slice_mac_address
from imbue.mngr_imbue_cloud.slices.gen2_scripts.layout import slice_tap_name
from imbue.mngr_imbue_cloud.slices.gen2_scripts.layout import slice_unix_user
from imbue.mngr_imbue_cloud.slices.gen2_scripts.sizing import DEFAULT_MACHINE_UNITS
from imbue.mngr_imbue_cloud.slices.gen2_scripts.sizing import GEN2_BOOT_DISK_GIB
from imbue.mngr_imbue_cloud.slices.gen2_scripts.sizing import PER_VM_RAM_OVERHEAD_MIB
from imbue.mngr_imbue_cloud.slices.gen2_scripts.sizing import compute_machine_data_disk_gib
from imbue.mngr_imbue_cloud.slices.gen2_scripts.sizing import compute_machine_guest_memory_mib


class SliceInstanceObservation(FrozenModel):
    """One slice VM instance as seen on its box: whether its unit is running and how long it has existed."""

    instance_name: str = Field(description="Slice VM instance name (also the VpsInstanceId)")
    is_active: bool = Field(description="Whether the instance's VM is running right now (its unit is active)")
    age_seconds: float = Field(
        ge=0, description="Seconds since the instance's on-box state was created, by the box's clock"
    )


class BoxBudgetUsage(FrozenModel):
    """What the slices on a box consume of its two budgets, summed the way the reserve sums them."""

    used_memory_mib: int = Field(
        ge=0, description="Memory budget in use: each slice's units x 1024 plus the per-VM overhead"
    )
    used_disk_gib: int = Field(
        ge=0, description="Disk budget in use: each slice's boot disk plus its recorded data disk"
    )


# Per-slice env file (consumed by the template unit and the root helper)


@pure
def build_qemu_slice_env_file(
    *,
    instance_name: str,
    # None renders the on-box *template*: every ordinal-derived value becomes
    # its placeholder token, substituted on the box under the reservation lock
    # (the ordinal is chosen there).
    ordinal: int | None,
    vcpus: int,
    units: int,
    total_units: int,
    data_disk_gib: int,
    vm_ssh_host_port: int | str,
    container_ssh_host_port: int | str,
    uplink_mbps: int | None,
    # The MNGR_SLICE_PUBLISHED_PORTS value: ``render_published_ports_env_value``
    # of the slice's entries, or a template form (``render_published_ports_env_template_value``
    # or ``GEN2_PUBLISHED_PORTS_PLACEHOLDER``) the box substitutes.
    published_ports_value: str,
) -> str:
    """The per-slice ``env`` file: every per-VM value the unit and helper need.

    ``units`` is the machine's size (1 unit = 1GiB guest RAM; the qemu ``-m``
    value is derived from it here so the two can never disagree) and
    ``total_units`` the box's sellable unit budget (the helper's fair-share
    denominator). ``data_disk_gib`` is recorded so the reserve scripts can sum
    the box's disk budget from the recorded env files. The two host ports and
    the published-ports value may be placeholder tokens (str) when the file is
    rendered as a template whose ports are substituted on the box under the
    reservation lock. An empty ``MNGR_SLICE_UPLINK_MBPS`` disables fair-share
    traffic shaping for this VM.
    """
    if ordinal is None:
        ordinal_text: str = GEN2_ORDINAL_PLACEHOLDER
        mac = GEN2_MAC_PLACEHOLDER
        tap = f"mslice{GEN2_ORDINAL_PLACEHOLDER}"
        unix_user = f"mngr-slice-{GEN2_ORDINAL_PLACEHOLDER}"
        vm_ip = GEN2_VM_IP_PLACEHOLDER
        gateway_ip = GEN2_GATEWAY_IP_PLACEHOLDER
    else:
        network = derive_slice_network(ordinal)
        ordinal_text = str(ordinal)
        mac = slice_mac_address(ordinal)
        tap = slice_tap_name(ordinal)
        unix_user = slice_unix_user(ordinal)
        vm_ip = network.vm_ip
        gateway_ip = network.gateway_ip
    lines = [
        f"MNGR_SLICE_INSTANCE={instance_name}",
        f"MNGR_SLICE_ORDINAL={ordinal_text}",
        f"MNGR_SLICE_VCPUS={vcpus}",
        f"MNGR_SLICE_UNITS={units}",
        f"MNGR_SLICE_TOTAL_UNITS={total_units}",
        f"MNGR_SLICE_MEMORY_MIB={compute_machine_guest_memory_mib(units)}",
        f"MNGR_SLICE_DATA_DISK_GIB={data_disk_gib}",
        f"MNGR_SLICE_MAC={mac}",
        f"MNGR_SLICE_TAP={tap}",
        f"MNGR_SLICE_USER={unix_user}",
        f"MNGR_SLICE_VM_IP={vm_ip}",
        f"MNGR_SLICE_GATEWAY_IP={gateway_ip}",
        "MNGR_SLICE_PREFIX_LENGTH=30",
        f"MNGR_SLICE_VM_SSH_HOST_PORT={vm_ssh_host_port}",
        f"MNGR_SLICE_CONTAINER_SSH_HOST_PORT={container_ssh_host_port}",
        f"MNGR_SLICE_UPLINK_MBPS={uplink_mbps if uplink_mbps is not None else ''}",
        f"{GEN2_PUBLISHED_PORTS_ENV_KEY}={published_ports_value}",
    ]
    return "\n".join(lines) + "\n"


# Bash blocks shared by the reserve and resize scripts


@pure
def _render_gen2_budget_sum_lines(
    # A bash line that skips one instance dir, or the empty string to sum every recorded env file.
    exclusion_line: str,
) -> str:
    """The bash loop that sums the recorded per-slice env files into ``$used_budget_mib`` and ``$used_disk_gib``.

    Memory is ``units x 1024`` plus the per-VM overhead; disk is the boot disk
    plus the recorded data-disk GiB. Env files predating the sizing columns
    fall back to the default machine size so a mixed box stays conservatively
    counted. Reads ``$INSTANCES_DIR``.
    """
    default_data_disk_gib = compute_machine_data_disk_gib(DEFAULT_MACHINE_UNITS)
    return f"""\
used_budget_mib=0
used_disk_gib=0
for env_file in "$INSTANCES_DIR"/*/env; do
    [ -e "$env_file" ] || continue
{exclusion_line}\
    inst_units=$(grep -s '^MNGR_SLICE_UNITS=' "$env_file" | cut -d= -f2 || true)
    case "$inst_units" in ''|*[!0-9]*) inst_units={DEFAULT_MACHINE_UNITS} ;; esac
    inst_disk=$(grep -s '^MNGR_SLICE_DATA_DISK_GIB=' "$env_file" | cut -d= -f2 || true)
    case "$inst_disk" in ''|*[!0-9]*) inst_disk={default_data_disk_gib} ;; esac
    used_budget_mib=$(( used_budget_mib + inst_units * 1024 + {PER_VM_RAM_OVERHEAD_MIB} ))
    used_disk_gib=$(( used_disk_gib + {GEN2_BOOT_DISK_GIB} + inst_disk ))
done
"""


@pure
def build_read_gen2_budget_usage_command(
    # The directory holding one sub-directory per slice instance (``GEN2_INSTANCES_DIR`` on a box).
    instances_dir: str,
) -> str:
    """The box command that reports what its slices consume of the two budgets, summed as the reserve sums them.

    Unlocked, so the figures can be a moment stale: they serve the bake's
    pre-check, and the reserve's own guard, under the lock, stays the authority.
    """
    return (
        f"INSTANCES_DIR={shlex.quote(instances_dir)}\n"
        f"{_render_gen2_budget_sum_lines('')}"
        f'echo "{GEN2_BUDGET_USAGE_MARKER} used_mib=$used_budget_mib used_gib=$used_disk_gib"\n'
    )


@pure
def parse_gen2_budget_usage_output(output: str) -> BoxBudgetUsage:
    """Parse :func:`build_read_gen2_budget_usage_command` output.

    Raises :class:`MalformedBoxOutputError` when the marker line is missing or
    malformed: the command is ours, so that means the box did not run it whole.
    """
    for raw_line in output.splitlines():
        parts = raw_line.strip().split()
        if not parts or parts[0] != GEN2_BUDGET_USAGE_MARKER:
            continue
        tokens = dict(part.split("=", 1) for part in parts[1:] if "=" in part)
        used_mib = tokens.get("used_mib", "")
        used_gib = tokens.get("used_gib", "")
        if not used_mib.isdigit() or not used_gib.isdigit():
            raise MalformedBoxOutputError(f"unparseable budget usage line: {raw_line!r}")
        return BoxBudgetUsage(used_memory_mib=int(used_mib), used_disk_gib=int(used_gib))
    raise MalformedBoxOutputError(f"no {GEN2_BUDGET_USAGE_MARKER} line in the budget usage output")


@pure
def render_gen2_budget_guard_lines(
    *,
    # The new machine's size in units and data-disk GiB.
    units: int,
    data_disk_gib: int,
    # The box's two budgets: memory (MiB, see ``compute_box_unit_budget_mib``)
    # and disk (GiB, see ``compute_gen2_disk_budget_gib``).
    unit_budget_mib: int,
    disk_budget_gib: int,
    # Bash arithmetic excluding one instance dir from the sums (the in-place
    # resize re-checks capacity for a machine that already holds a slot);
    # empty string sums every recorded env file.
    excluded_instance_name: str,
) -> str:
    """The bash block that enforces the two-budget capacity accounting under the lock.

    Sums the recorded per-slice env files (memory: ``units x 1024`` plus the
    per-VM overhead; disk: the boot disk plus the recorded data-disk GiB) and
    refuses with the ``NO_UNITS`` / ``NO_DISK`` markers when the new machine
    does not fit. Env files predating the sizing columns fall back to the
    default machine size so a mixed box stays conservatively counted.
    """
    new_footprint_mib = units * 1024 + PER_VM_RAM_OVERHEAD_MIB
    exclusion_line = (
        f'    [ "$(basename "$(dirname "$env_file")")" = {shlex.quote(excluded_instance_name)} ] && continue\n'
        if excluded_instance_name
        else ""
    )
    return f"""\
{_render_gen2_budget_sum_lines(exclusion_line)}\
if [ $(( used_budget_mib + {new_footprint_mib} )) -gt {unit_budget_mib} ]; then
    echo "{GEN2_NO_UNITS_MARKER} used_mib=$used_budget_mib requested_mib={new_footprint_mib} budget_mib={unit_budget_mib}" >&2
    exit 4
fi
if [ $(( used_disk_gib + {GEN2_BOOT_DISK_GIB} + {data_disk_gib} )) -gt {disk_budget_gib} ]; then
    echo "{GEN2_NO_DISK_MARKER} used_gib=$used_disk_gib requested_gib={GEN2_BOOT_DISK_GIB + data_disk_gib} budget_gib={disk_budget_gib}" >&2
    exit 8
fi
"""


@pure
def render_gen2_port_pick_lines(
    *,
    port_range_start: int,
    port_range_end: int,
    # The marker the script prints on stderr (before ``exit 3``) when the
    # range holds no free port.
    no_ports_marker: str,
    published_port_declarations: Sequence[SlicePortDeclaration],
) -> str:
    """The bash block that picks the slice's box ports under the lock: the two sshd ports, then one per distinct guest port.

    A port counts as used when a TCP or UDP listener holds it (``ss`` over
    both: one box port serves both protocols of a guest port, so neither
    family may already own it) or when any recorded env file claims it (an
    sshd port or a published ``host_port``). The picked ports land in
    ``$vm_port``, ``$container_port`` and ``$published_port_<i>``; the block
    also defines ``substitute_published_port_tokens`` (the ``sed`` that
    replaces each ``published_port_placeholder(i)`` token in the env
    template) and ``$published_ports_suffix`` (the picked published ports,
    space-prefixed, for the marker line).
    """
    guest_ports = distinct_guest_ports(published_port_declarations)
    pick_lines = "".join(
        f'published_port_{index}=$(pick_port) || {{ echo "{no_ports_marker}" >&2; exit 3; }}\n'
        f'echo "$published_port_{index}" >> "$used_ports_file"\n'
        f'published_ports_suffix="$published_ports_suffix $published_port_{index}"\n'
        for index in range(len(guest_ports))
    )
    sed_expressions = " ".join(
        f'-e "s/{published_port_placeholder(index)}/$published_port_{index}/g"' for index in range(len(guest_ports))
    )
    substitute_body = f"    sed {sed_expressions}" if guest_ports else "    cat"
    return f"""\
# Free host ports: bound TCP + UDP ports, plus every recorded env file's
# sshd and published ports.
used_ports_file=$(mktemp)
trap 'rm -f "$used_ports_file"' EXIT
ss -Htln 2>/dev/null | awk '{{print $4}}' | sed 's/.*://' | grep -E '^[0-9]+$' >> "$used_ports_file" || true
ss -Hlun 2>/dev/null | awk '{{print $4}}' | sed 's/.*://' | grep -E '^[0-9]+$' >> "$used_ports_file" || true
grep -sh '_SSH_HOST_PORT=' "$INSTANCES_DIR"/*/env 2>/dev/null | cut -d= -f2 \\
    | grep -E '^[0-9]+$' >> "$used_ports_file" || true
grep -sh '^{GEN2_PUBLISHED_PORTS_ENV_KEY}=' "$INSTANCES_DIR"/*/env 2>/dev/null \\
    | grep -oE '"host_port":[0-9]+' | cut -d: -f2 >> "$used_ports_file" || true
pick_port() {{
    local p
    for ((p={port_range_start}; p<{port_range_end}; p++)); do
        if ! grep -qx "$p" "$used_ports_file"; then
            echo "$p"
            return 0
        fi
    done
    return 1
}}
vm_port=$(pick_port) || {{ echo "{no_ports_marker}" >&2; exit 3; }}
echo "$vm_port" >> "$used_ports_file"
container_port=$(pick_port) || {{ echo "{no_ports_marker}" >&2; exit 3; }}
echo "$container_port" >> "$used_ports_file"
published_ports_suffix=""
{pick_lines}\
substitute_published_port_tokens() {{
{substitute_body}
}}
"""


@pure
def render_gen2_ordinal_derivation_lines() -> str:
    """The bash block deriving a chosen ``$ordinal``'s MAC and /30 addresses.

    The shell-arithmetic twin of :func:`slice_mac_address` and
    :func:`derive_slice_network`, so ONE env-file template (with placeholder
    tokens) ships to the box instead of a per-candidate-ordinal payload table.
    """
    subnet_first_two_octets = ".".join(GEN2_SLICE_SUBNET_BASE.split(".")[:2])
    return f"""\
mac=$(printf '52:54:00:6d:%02x:%02x' $(( ordinal >> 8 )) $(( ordinal & 255 )))
address_offset=$(( 4 * ordinal ))
vm_ip="{subnet_first_two_octets}.$(( address_offset >> 8 )).$(( (address_offset & 255) + 2 ))"
gateway_ip="{subnet_first_two_octets}.$(( address_offset >> 8 )).$(( (address_offset & 255) + 1 ))"
substitute_ordinal_tokens() {{
    sed -e "s/{GEN2_ORDINAL_PLACEHOLDER}/$ordinal/g" \\
        -e "s/{GEN2_MAC_PLACEHOLDER}/$mac/g" \\
        -e "s/{GEN2_VM_IP_PLACEHOLDER}/$vm_ip/g" \\
        -e "s/{GEN2_GATEWAY_IP_PLACEHOLDER}/$gateway_ip/g"
}}
"""


# Box commands (destroy / listing)


@pure
def build_qemu_destroy_script(instance_name: str) -> str:
    """The box command sequence that tears down a gen-2 slice and frees its slot.

    Idempotent: tolerates the instance dir, unit, or ordinal link already being
    gone (a carve can fail between steps), so a re-run after a partial teardown
    converges. The unit's ``ExecStopPost`` removes the tap and rules; this
    removes the systemd registration and the on-disk state.
    """
    quoted_dir = shlex.quote(gen2_instance_dir(instance_name))
    return f"""\
set -u
slice_dir={quoted_dir}
ordinal=$(grep -s '^MNGR_SLICE_ORDINAL=' "$slice_dir/env" 2>/dev/null | cut -d= -f2 || true)
if [ -n "$ordinal" ]; then
    sudo /usr/bin/systemctl stop "mngr-slice@$ordinal" || true
    sudo /usr/bin/systemctl disable "mngr-slice@$ordinal" || true
    sudo /usr/bin/systemctl reset-failed "mngr-slice@$ordinal" 2>/dev/null || true
    rm -f "{GEN2_BY_ORDINAL_DIR}/$ordinal"
fi
rm -rf "$slice_dir"
"""


@pure
def build_qemu_list_instances_command() -> str:
    """The box command listing every gen-2 slice instance name (one per line)."""
    return f"ls -1 {GEN2_INSTANCES_DIR} 2>/dev/null || true"


GEN2_OBSERVATION_NOW_MARKER: Final[str] = "MNGR_SLICE_NOW"


@pure
def build_qemu_list_instance_observations_command() -> str:
    """The box command reporting every gen-2 instance's unit state and creation time in one round-trip.

    Prints ``MNGR_SLICE_NOW <epoch>`` (the box's clock, so the caller's clock skew
    cannot mislead an age check) and then one ``<instance> <unit-state> <mtime-epoch>``
    line per instance dir; the unit state is ``systemctl is-active``'s word
    (``active`` for a running VM) or ``unknown`` when the dir has no ordinal yet
    (a carve between its ``mkdir`` and its env-file write).
    """
    return (
        f'echo "{GEN2_OBSERVATION_NOW_MARKER} $(date +%s)"; '
        f"for d in {GEN2_INSTANCES_DIR}/*/; do "
        '[ -d "$d" ] || continue; '
        'name=$(basename "$d"); '
        "ordinal=$(grep -s '^MNGR_SLICE_ORDINAL=' \"$d/env\" | cut -d= -f2); "
        'if [ -n "$ordinal" ]; then state=$(systemctl is-active "mngr-slice@$ordinal" 2>/dev/null || true); '
        "else state=unknown; fi; "
        'echo "$name ${state:-unknown} $(stat -c %Y "$d")"; '
        "done; true"
    )


@pure
def parse_slice_instance_observations(output: str) -> tuple[SliceInstanceObservation, ...]:
    """Parse :func:`build_qemu_list_instance_observations_command` output.

    Raises :class:`MalformedBoxOutputError` on a malformed line: the command is
    ours, so anything unparseable means the box is not in the state this code
    assumes.
    """
    now_epoch: float | None = None
    observations: list[SliceInstanceObservation] = []
    for raw_line in output.splitlines():
        parts = raw_line.strip().split()
        if not parts:
            continue
        if parts[0] == GEN2_OBSERVATION_NOW_MARKER and len(parts) == 2:
            now_epoch = float(parts[1])
            continue
        if len(parts) != 3 or now_epoch is None:
            raise MalformedBoxOutputError(f"unparseable slice observation line: {raw_line!r}")
        name, state, mtime_text = parts
        try:
            mtime_epoch = float(mtime_text)
        except ValueError:
            raise MalformedBoxOutputError(f"non-numeric mtime in slice observation: {raw_line!r}") from None
        observations.append(
            SliceInstanceObservation(
                instance_name=name, is_active=(state == "active"), age_seconds=max(0.0, now_epoch - mtime_epoch)
            )
        )
    return tuple(observations)
