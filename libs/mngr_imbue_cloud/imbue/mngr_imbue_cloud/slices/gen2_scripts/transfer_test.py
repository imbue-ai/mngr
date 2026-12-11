import base64
import hashlib
import os
import re
import subprocess
from collections.abc import Mapping
from pathlib import Path

from inline_snapshot import snapshot

from imbue.imbue_common.model_update import to_update
from imbue.mngr_imbue_cloud.slices.gen2_scripts.guest import GEN2_CIDATA_FILE_NAMES
from imbue.mngr_imbue_cloud.slices.gen2_scripts.guest import Gen2SliceCidata
from imbue.mngr_imbue_cloud.slices.gen2_scripts.layout import GEN2_CONTAINER_SSH_PORT_PLACEHOLDER
from imbue.mngr_imbue_cloud.slices.gen2_scripts.layout import GEN2_NO_DISK_MARKER
from imbue.mngr_imbue_cloud.slices.gen2_scripts.layout import GEN2_NO_UNITS_MARKER
from imbue.mngr_imbue_cloud.slices.gen2_scripts.layout import GEN2_PUBLISHED_PORTS_ENV_KEY
from imbue.mngr_imbue_cloud.slices.gen2_scripts.layout import GEN2_PUBLISHED_PORTS_PLACEHOLDER
from imbue.mngr_imbue_cloud.slices.gen2_scripts.layout import GEN2_VM_SSH_PORT_PLACEHOLDER
from imbue.mngr_imbue_cloud.slices.gen2_scripts.layout import Gen2Reservation
from imbue.mngr_imbue_cloud.slices.gen2_scripts.layout import SlicePortDeclaration
from imbue.mngr_imbue_cloud.slices.gen2_scripts.layout import SlicePortProtocol
from imbue.mngr_imbue_cloud.slices.gen2_scripts.testing import assert_valid_bash
from imbue.mngr_imbue_cloud.slices.gen2_scripts.testing import make_transfer_script_sandbox
from imbue.mngr_imbue_cloud.slices.gen2_scripts.testing import read_run_log
from imbue.mngr_imbue_cloud.slices.gen2_scripts.testing import read_transfer_status
from imbue.mngr_imbue_cloud.slices.gen2_scripts.testing import requires_linux_box_tools
from imbue.mngr_imbue_cloud.slices.gen2_scripts.testing import run_transfer_script
from imbue.mngr_imbue_cloud.slices.gen2_scripts.testing import wait_for_shipped_log
from imbue.mngr_imbue_cloud.slices.gen2_scripts.transfer import GEN2_RESIZE_APPLIED_MARKER
from imbue.mngr_imbue_cloud.slices.gen2_scripts.transfer import RESTORE_NO_PORTS_MARKER
from imbue.mngr_imbue_cloud.slices.gen2_scripts.transfer import RESTORE_NO_SPACE_MARKER
from imbue.mngr_imbue_cloud.slices.gen2_scripts.transfer import RESTORE_RESERVED_MARKER
from imbue.mngr_imbue_cloud.slices.gen2_scripts.transfer import TRANSFER_DIR_ROOT
from imbue.mngr_imbue_cloud.slices.gen2_scripts.transfer import TransferEnv
from imbue.mngr_imbue_cloud.slices.gen2_scripts.transfer import build_is_transfer_alive_command
from imbue.mngr_imbue_cloud.slices.gen2_scripts.transfer import build_launch_detached_command
from imbue.mngr_imbue_cloud.slices.gen2_scripts.transfer import build_read_status_command
from imbue.mngr_imbue_cloud.slices.gen2_scripts.transfer import parse_gen2_resize_applied_line
from imbue.mngr_imbue_cloud.slices.gen2_scripts.transfer import parse_gen2_restore_reserved_line
from imbue.mngr_imbue_cloud.slices.gen2_scripts.transfer import parse_status_text
from imbue.mngr_imbue_cloud.slices.gen2_scripts.transfer import render_gen2_download_script
from imbue.mngr_imbue_cloud.slices.gen2_scripts.transfer import render_gen2_resize_in_place_script
from imbue.mngr_imbue_cloud.slices.gen2_scripts.transfer import render_gen2_restore_reserve_script
from imbue.mngr_imbue_cloud.slices.gen2_scripts.transfer import render_transfer_env
from imbue.mngr_imbue_cloud.slices.gen2_scripts.transfer import script_prelude
from imbue.mngr_imbue_cloud.slices.gen2_scripts.transfer import transfer_dir
from imbue.mngr_imbue_cloud.slices.gen2_scripts.transfer_diagnostics import DEFAULT_TRANSFER_DIAGNOSTICS_SETTINGS
from imbue.mngr_imbue_cloud.slices.gen2_scripts.transfer_diagnostics import STATUS_KEY_STALL_COUNT
from imbue.mngr_imbue_cloud.slices.gen2_scripts.transfer_diagnostics import STATUS_KEY_STALL_MAX_SECONDS

_INSTANCE = "mngr-slice-test-" + "a" * 32
_SCREEN_DECLARATIONS = (
    SlicePortDeclaration(guest_port=59000, protocol=SlicePortProtocol.UDP),
    SlicePortDeclaration(guest_port=59000, protocol=SlicePortProtocol.TCP),
)
_PLACEHOLDER_SHA_BY_NAME: Mapping[str, str] = {"DISK": "aa11", "DATADISK": "bb22", "META": "cc33"}


def _render_reserve_script(
    cidata: Gen2SliceCidata | None = None,
    published_port_declarations: tuple[SlicePortDeclaration, ...] = (),
) -> str:
    payload = base64.b64encode(b"payload").decode()
    return render_gen2_restore_reserve_script(
        instance_name=_INSTANCE,
        units=8,
        data_disk_gib=28,
        unit_budget_mib=120 * 1024,
        disk_budget_gib=400,
        required_free_bytes=100 * 1024**3,
        expected_meta_sha="cc33",
        env_template_b64=payload,
        cidata=cidata,
        published_port_declarations=published_port_declarations,
    )


def _render_download_script(
    expected_sha_by_name: Mapping[str, str] = _PLACEHOLDER_SHA_BY_NAME,
    grow_data_disk_gib: int | None = None,
) -> str:
    return render_gen2_download_script(
        instance_name=_INSTANCE,
        ordinal=3,
        expected_sha_by_name=expected_sha_by_name,
        vm_ssh_port=23000,
        container_ssh_port=23001,
        grow_data_disk_gib=grow_data_disk_gib,
        diagnostics_settings=DEFAULT_TRANSFER_DIAGNOSTICS_SETTINGS,
    )


def test_transfer_env_quotes_every_value_and_omits_an_empty_identity() -> None:
    env = TransferEnv(
        s3_endpoint="https://s3.example",
        s3_region="auto",
        access_key_id="AKIA",
        secret_access_key="se'cret",
        bucket="bucket",
        key_prefix="host-abc/gen-2",
        instance_name=_INSTANCE,
        age_recipient="age1recipient",
    )
    rendered = render_transfer_env(env)
    assert "export AWS_SECRET_ACCESS_KEY='se'\"'\"'cret'\n" in rendered
    assert "export WS_KEY_PREFIX=host-abc/gen-2\n" in rendered
    assert "WS_AGE_IDENTITY" not in rendered
    with_identity = render_transfer_env(
        env.model_copy_update(to_update(env.field_ref().age_identity, "AGE-SECRET-KEY-1"))
    )
    assert "export WS_AGE_IDENTITY=AGE-SECRET-KEY-1\n" in with_identity


def test_script_prelude_sources_the_env_and_publishes_status_atomically() -> None:
    prelude = script_prelude(_INSTANCE)
    assert_valid_bash(prelude)
    assert f'TD="$HOME/{TRANSFER_DIR_ROOT}/{_INSTANCE}"' in prelude
    assert '. "$TD/env"' in prelude
    assert 'mv "$STATUS.tmp" "$STATUS"' in prelude
    assert "trap 'fail \"command failed: $BASH_COMMAND\"' ERR" in prelude


def test_detached_launch_fences_the_transfer_to_its_token_before_backgrounding() -> None:
    command = build_launch_detached_command(_INSTANCE, "upload.sh", "token-a")
    assert_valid_bash(command)
    # Kill a transfer another token left running, reset every earlier run's
    # file, record the token, and only then background the script.
    kill_at = command.index("kill -TERM")
    reset_at = command.index("rm -f status status.tmp pid token *.sha *.bytes")
    token_at = command.index("printf '%s' token-a > token")
    launch_at = command.index("setsid nohup bash upload.sh")
    assert kill_at < reset_at < token_at < launch_at
    # The kill is guarded on the pid belonging to a transfer script under another token.
    assert '[ "$(cat token 2>/dev/null)" != token-a ]' in command
    assert 'grep -q -- "bash upload.sh"' in command
    assert f'echo $! > "{transfer_dir(_INSTANCE)}/pid"' in command
    alive = build_is_transfer_alive_command(_INSTANCE, "token-a")
    assert_valid_bash(alive)
    assert f'[ "$(cat "{transfer_dir(_INSTANCE)}/token" 2>/dev/null)" = token-a ]' in alive
    assert build_read_status_command(_INSTANCE).endswith("|| true")


def test_parse_status_text_reads_the_flat_key_value_file() -> None:
    assert parse_status_text("STAGE=uploaded\n\nFINISHED=1\nSHA_DISK=abc=def\nnoise\n") == {
        "STAGE": "uploaded",
        "FINISHED": "1",
        "SHA_DISK": "abc=def",
    }


def test_gen2_restore_reserve_claims_budgets_ports_and_ordinal_without_enabling() -> None:
    script = _render_reserve_script()
    assert_valid_bash(script)
    # The two-budget capacity accounting replaced the slot-count guard.
    assert GEN2_NO_UNITS_MARKER in script
    assert GEN2_NO_DISK_MARKER in script
    assert "MNGR_RESTORE_BOX_FULL" not in script
    assert RESTORE_NO_PORTS_MARKER in script
    assert RESTORE_NO_SPACE_MARKER in script
    assert RESTORE_RESERVED_MARKER in script
    # The artifact's own three cidata files are copied verbatim (the
    # user-data carries the VM's pinned host key, the meta-data its stable
    # instance-id, the network-config is DHCP): nothing is rendered for the
    # new placement, so cloud-init never reruns there.
    for name in GEN2_CIDATA_FILE_NAMES:
        assert f'[ -f "$TD/meta/$WS_INSTANCE/{name}" ] || fail' in script
        assert f'cp "$TD/meta/$WS_INSTANCE/{name}" "$slice_dir/{name}"' in script
    assert "genisoimage" in script
    assert 'meta-data" | base64 -d' not in script
    assert 'substitute_ordinal_tokens > "$slice_dir/meta-data"' not in script
    assert 'substitute_ordinal_tokens > "$slice_dir/network-config"' not in script
    # The unit must NOT be enabled at reserve time: a box reboot must never
    # boot a half-restored VM (the download script enables after the disks land).
    assert "systemctl enable" not in script
    # Ports and the ordinal-derived values are substituted into the single env
    # template under the lock.
    assert GEN2_VM_SSH_PORT_PLACEHOLDER in script
    assert GEN2_CONTAINER_SSH_PORT_PLACEHOLDER in script
    assert "substitute_ordinal_tokens" in script
    # No declarations: only the two sshd ports are picked and printed.
    assert "published_port_0" not in script
    assert f'echo "{RESTORE_RESERVED_MARKER} $vm_port $container_port $ordinal$published_ports_suffix"' in script


def test_gen2_restore_reserve_repicks_one_box_port_per_declared_guest_port() -> None:
    script = _render_reserve_script(published_port_declarations=_SCREEN_DECLARATIONS)
    assert_valid_bash(script)
    # Like the carve: TCP and UDP listeners and every recorded port count as used.
    assert "ss -Htln" in script
    assert "ss -Hlun" in script
    assert "grep -oE '\"host_port\":[0-9]+'" in script
    assert "published_port_0=$(pick_port)" in script
    assert "published_port_1=$(pick_port)" not in script
    assert "| substitute_published_port_tokens" in script
    assert f'{RESTORE_NO_PORTS_MARKER}" >&2; exit 3' in script


def test_gen2_restore_reserve_default_path_is_byte_identical_to_the_pinned_renderer() -> None:
    # The connector's restore depends on this exact script; the migrate's
    # opt-in parameter (a supplied cidata) must leave the default rendering
    # untouched.
    digest = hashlib.sha256(_render_reserve_script().encode()).hexdigest()
    assert digest == snapshot("dc784cf2b3b27db4f3dfbf3b671d4d1d48fe5c966d4da67affcc19bda18bce37")


def test_gen2_restore_reserve_with_supplied_cidata_skips_the_meta_tar() -> None:
    cidata = Gen2SliceCidata(
        user_data="#cloud-config\nusers: []\n",
        meta_data="instance-id: mngr-slice-x\nlocal-hostname: mngr-slice-x\n",
        network_config="version: 2\n",
    )
    script = _render_reserve_script(cidata=cidata)
    assert_valid_bash(script)
    # The supplied files are written directly; nothing is fetched from S3.
    for name, content in cidata.content_by_file_name().items():
        encoded = base64.b64encode(content.encode()).decode()
        assert f'echo {encoded} | base64 -d > "$slice_dir/{name}"' in script
    assert "s5cmd" not in script
    assert "meta.enc" not in script
    assert "cc33" not in script
    assert 'rm -rf "$TD/meta"' not in script
    assert '"$TD/meta/$WS_INSTANCE/' not in script
    # The rest of the materialization (env template, cidata ISO, ordinal link) is unchanged.
    assert "substitute_ordinal_tokens" in script
    assert "genisoimage" in script
    assert 'ln -sfn "$slice_dir" "$BY_ORDINAL_DIR/$ordinal"' in script


def test_gen2_restore_reserve_reclaims_a_leftover_dir_before_the_capacity_guard() -> None:
    # A re-driven caller re-runs the reserve for the SAME instance name; a
    # leftover dir from the crashed attempt must be reclaimed (idempotent
    # unit stop/disable + ordinal-link and dir removal) under the lock BEFORE
    # the capacity guard, or the re-drive wedges on the mkdir and the stale
    # dir permanently eats the machine's budget share.
    script = _render_reserve_script()
    assert 'sudo /usr/bin/systemctl stop "mngr-slice@$stale_ordinal"' in script
    assert 'sudo /usr/bin/systemctl disable "mngr-slice@$stale_ordinal"' in script
    assert 'rm -rf "$slice_dir"' in script
    assert script.index('rm -rf "$slice_dir"') < script.index("# Two-budget capacity guard")


def test_gen2_download_script_verifies_shas_enables_and_waits() -> None:
    script = _render_download_script()
    assert_valid_bash(script)
    assert "DISK aa11" in script
    assert "DATADISK bb22" in script
    assert 'sudo /usr/bin/systemctl enable "mngr-slice@3"' in script
    assert 'sudo /usr/bin/systemctl start "mngr-slice@3"' in script
    assert "wait_ssh 23000" in script
    assert "wait_ssh 23001" in script
    assert "flock 8" in script
    assert "qemu-img resize" not in script


def test_gen2_download_script_grows_the_data_disk_before_the_boot() -> None:
    script = _render_download_script(grow_data_disk_gib=56)
    assert_valid_bash(script)
    grow_line = 'qemu-img resize -q "$SLICE_DIR/datadisk.qcow2" 56G'
    assert grow_line in script
    # The grow happens after the download lands and before the unit boots.
    assert script.index("DATADISK bb22") < script.index(grow_line) < script.index("systemctl start")


def test_gen2_download_script_keeps_the_identity_cleanup_beside_the_diagnostics_exit_handler() -> None:
    script = _render_download_script()
    # The script's own EXIT trap replaces the diagnostics block's: it must
    # still delete the staged age identity, and do so first.
    assert 'trap \'exit_status=$?; rm -f "$IDF"; transfer_diagnostics_on_exit "$exit_status"\' EXIT' in script
    # s5cmd prints its debug and stat lines on stdout, which a download pipes
    # into the decryption: only the upload may raise its log level.
    assert 's5cmd --endpoint-url "$WS_S3_ENDPOINT" cat ' in script
    assert "s5cmd --log" not in script


@requires_linux_box_tools
def test_gen2_download_stage_restores_verified_disks_with_the_diagnostics_running(tmp_path: Path) -> None:
    transition_id = "c41d7a02-9b3e-4f68-8d15-6e0a2b7f9c33"
    sandbox = make_transfer_script_sandbox(tmp_path, _INSTANCE, transition_id)
    content_by_object = {
        "disk.zst.age": b"boot disk bytes 5b1f\n" * 400,
        "datadisk.zst.age": b"data disk bytes e7a0\n" * 900,
    }
    for object_name, content in content_by_object.items():
        (sandbox.store_dir / object_name).write_bytes(content)
    script = _render_download_script(
        expected_sha_by_name={
            "DISK": hashlib.sha256(content_by_object["disk.zst.age"]).hexdigest(),
            "DATADISK": hashlib.sha256(content_by_object["datadisk.zst.age"]).hexdigest(),
        }
    )
    # Only the download stage runs here: there is no VM to boot.
    download_stage, boot_marker, _boot_stage = script.partition("status_kv STAGE booting\n")
    assert boot_marker

    process = run_transfer_script(sandbox, download_stage + "status_flush\n")

    assert process.wait(timeout=9) == 0
    assert (sandbox.slice_dir / "disk.qcow2").read_bytes() == content_by_object["disk.zst.age"]
    assert (sandbox.slice_dir / "datadisk.qcow2").read_bytes() == content_by_object["datadisk.zst.age"]
    assert read_transfer_status(sandbox) == {
        "STAGE": "downloading",
        "FINISHED": "0",
        STATUS_KEY_STALL_COUNT: "0",
        STATUS_KEY_STALL_MAX_SECONDS: "0",
    }
    assert "object_done object=DATADISK elapsed_s=" in read_run_log(sandbox)
    shipped = wait_for_shipped_log(sandbox, "transfer_exit status=0")
    assert f"kind=download instance={_INSTANCE} transition={transition_id} object_start object=DISK" in shipped
    # The staged identity is gone and never reached the log.
    assert not (sandbox.transfer_dir / "identity").exists()
    assert "AGE-SECRET-KEY" not in shipped


def test_gen2_resize_in_place_rechecks_budgets_and_grows_the_disk() -> None:
    script = render_gen2_resize_in_place_script(
        instance_name=_INSTANCE,
        units=16,
        vcpus=4,
        data_disk_gib=56,
        total_units=120,
        unit_budget_mib=120 * 1024,
        disk_budget_gib=400,
        uplink_mbps=1000,
    )
    assert_valid_bash(script)
    # The budget re-check excludes this machine's own current footprint.
    assert f'[ "$(basename "$(dirname "$env_file")")" = {_INSTANCE} ] && continue' in script
    assert GEN2_NO_UNITS_MARKER in script
    assert GEN2_NO_DISK_MARKER in script
    # The env rewrite preserves the recorded placement + ports and is atomic.
    assert "substitute_ordinal_tokens" in script
    assert 'mv "$slice_dir/env.tmp" "$slice_dir/env"' in script
    # The published ports are carried over verbatim from the recorded env (a
    # resize never re-picks them), through a whole-value placeholder.
    assert (
        f"published_ports=$(grep -s '^{GEN2_PUBLISHED_PORTS_ENV_KEY}=' \"$slice_dir/env\" | cut -d= -f2- || true)"
        in script
    )
    assert f'sed "s|{GEN2_PUBLISHED_PORTS_PLACEHOLDER}|$published_ports|g"' in script
    env_template_match = re.search(r"echo '?([A-Za-z0-9+/=]+)'? \| base64 -d", script)
    assert env_template_match is not None
    env_template = base64.b64decode(env_template_match.group(1)).decode()
    assert f"{GEN2_PUBLISHED_PORTS_ENV_KEY}={GEN2_PUBLISHED_PORTS_PLACEHOLDER}\n" in env_template
    # Grow-only: the qcow2 is resized only when the target exceeds its
    # current virtual size.
    assert 'qemu-img resize -q "$slice_dir/datadisk.qcow2" 56G' in script
    assert f"if [ {56 * 1024**3} -gt " in script
    assert GEN2_RESIZE_APPLIED_MARKER in script


def test_gen2_virtual_size_parse_reads_the_top_level_key_only(tmp_path: Path) -> None:
    # qemu 10's info JSON nests child (file protocol) nodes that carry their
    # own virtual-size (the FILE's byte length); a whole-document capture
    # yields several numbers, which makes an integer guard silently false.
    # Execute the rendered parse against a realistic stub to pin it.
    qemu_10_style_json = (
        '{"children": [{"name": "file", "info": {"virtual-size": 197120, "filename": "d.qcow2"}}], '
        '"virtual-size": 30064771072, "filename": "d.qcow2", "format": "qcow2"}'
    )
    stub = tmp_path / "qemu-img"
    stub.write_text(f"#!/bin/bash\ncat <<'EOF'\n{qemu_10_style_json}\nEOF\n")
    stub.chmod(0o755)
    script = render_gen2_resize_in_place_script(
        instance_name=_INSTANCE,
        units=16,
        vcpus=4,
        data_disk_gib=56,
        total_units=120,
        unit_budget_mib=122880,
        disk_budget_gib=765,
        uplink_mbps=1000,
    )
    parse_lines = [line for line in script.splitlines() if line.startswith("current_bytes=")]
    assert len(parse_lines) == 1
    probe = f'{parse_lines[0]}\necho "$current_bytes"\n'
    # The stub dir rides in front of the inherited PATH (the parse also needs
    # a resolvable python3, whose location varies across test environments).
    result = subprocess.run(
        ["bash", "-c", probe],
        capture_output=True,
        text=True,
        env={"PATH": f"{tmp_path}{os.pathsep}{os.environ.get('PATH', '')}", "slice_dir": str(tmp_path)},
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "30064771072"


def test_parse_gen2_resize_applied_line_extracts_ports_and_ordinal() -> None:
    assert parse_gen2_resize_applied_line("noise\nMNGR_RESIZE_APPLIED 23000 23001 5\n") == Gen2Reservation(
        vm_ssh_host_port=23000, container_ssh_host_port=23001, ordinal=5
    )
    assert parse_gen2_resize_applied_line("MNGR_RESIZE_APPLIED 23000") is None
    assert parse_gen2_resize_applied_line("") is None


def test_parse_gen2_restore_reserved_line_extracts_ports_ordinal_and_published_ports() -> None:
    assert parse_gen2_restore_reserved_line("noise\nMNGR_RESTORE_RESERVED 23000 23001 5\n") == Gen2Reservation(
        vm_ssh_host_port=23000, container_ssh_host_port=23001, ordinal=5
    )
    assert parse_gen2_restore_reserved_line("MNGR_RESTORE_RESERVED 23000 23001 5 23002 23003\n") == Gen2Reservation(
        vm_ssh_host_port=23000, container_ssh_host_port=23001, ordinal=5, published_host_ports=(23002, 23003)
    )
    assert parse_gen2_restore_reserved_line("MNGR_RESTORE_RESERVED 23000 23001") is None
    assert parse_gen2_restore_reserved_line("") is None
