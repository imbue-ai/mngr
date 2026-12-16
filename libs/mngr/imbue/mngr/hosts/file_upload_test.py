"""Unit tests for the bulk file-upload helper.

The remote (rsync) branch is covered end-to-end by the Modal acceptance test
``test_upload_deploy_files_handles_large_set_on_modal`` (and rsync's no-delete
behavior by ``test_rsync_does_not_delete_existing_files_by_default`` in test_host.py).
These unit tests cover the branch-agnostic logic and the local branch.
"""

import os
import stat
from pathlib import Path
from typing import Any

import pytest
from pydantic import Field

from imbue.mngr.api.testing import FakeHost
from imbue.mngr.errors import MngrError
from imbue.mngr.hosts.file_upload import resolve_remote_path
from imbue.mngr.hosts.file_upload import upload_file_specs
from imbue.mngr.hosts.file_upload import upload_files_in_bulk
from imbue.mngr.hosts.file_upload import upload_harness_files
from imbue.mngr.interfaces.data_types import HarnessFileSpec
from imbue.mngr.interfaces.host import UploadFileSpec


def _local_host() -> Any:
    return FakeHost(host_dir=Path("/tmp/mngr-test/host"), is_local=True)


def test_resolve_remote_path_bare_tilde() -> None:
    assert resolve_remote_path(Path("~"), "/home/u") == Path("/home/u")


def test_resolve_remote_path_tilde_prefix() -> None:
    assert resolve_remote_path(Path("~/.mngr/config.toml"), "/home/u") == Path("/home/u/.mngr/config.toml")


def test_resolve_remote_path_relative_resolves_under_home() -> None:
    assert resolve_remote_path(Path(".claude/settings.json"), "/home/u") == Path("/home/u/.claude/settings.json")


def test_resolve_remote_path_absolute_unchanged() -> None:
    assert resolve_remote_path(Path("/etc/thing"), "/home/u") == Path("/etc/thing")


def test_local_upload_writes_each_source_type(tmp_path: Path) -> None:
    dest_dir = tmp_path / "dest"
    src = tmp_path / "src.txt"
    src.write_text("from-path")
    files: dict[Path, bytes | str | Path] = {
        dest_dir / "a.txt": src,
        dest_dir / "b.txt": "from-str",
        dest_dir / "sub" / "c.bin": b"from-bytes",
    }

    count = upload_files_in_bulk(_local_host(), files, "", skip_missing=False)

    assert count == 3
    assert (dest_dir / "a.txt").read_text() == "from-path"
    assert (dest_dir / "b.txt").read_text() == "from-str"
    assert (dest_dir / "sub" / "c.bin").read_bytes() == b"from-bytes"


def test_local_upload_source_equals_dest_is_noop(tmp_path: Path) -> None:
    """A local Path source that already IS the destination must not error (no-op).

    On a local host an agent file transfer can target a file already present in the
    work_dir, so source == dest. The helper must treat this as a no-op (shutil.copyfile
    would otherwise raise SameFileError).
    """
    dest = tmp_path / "work" / ".claude" / "settings.local.json"
    dest.parent.mkdir(parents=True)
    dest.write_text("keep")
    files: dict[Path, bytes | str | Path] = {dest: dest}

    count = upload_files_in_bulk(_local_host(), files, "", skip_missing=False)

    assert count == 1
    assert dest.read_text() == "keep"


def test_local_upload_does_not_delete_existing_files(tmp_path: Path) -> None:
    """Uploading into a dir with unrelated pre-existing files must not remove them.

    (The remote/rsync branch's no-delete behavior is covered by
    test_rsync_does_not_delete_existing_files_by_default in test_host.py.)
    """
    dest_dir = tmp_path / "dest"
    dest_dir.mkdir()
    (dest_dir / "preexisting.txt").write_text("keep me")

    files: dict[Path, bytes | str | Path] = {dest_dir / "new.txt": "new"}
    upload_files_in_bulk(_local_host(), files, "", skip_missing=False)

    assert (dest_dir / "new.txt").read_text() == "new"
    assert (dest_dir / "preexisting.txt").read_text() == "keep me"


def test_missing_source_raises_when_skip_missing_false(tmp_path: Path) -> None:
    files: dict[Path, bytes | str | Path] = {tmp_path / "dest" / "a.txt": tmp_path / "missing.txt"}

    with pytest.raises(MngrError, match="do not exist locally"):
        upload_files_in_bulk(_local_host(), files, "", skip_missing=False)


def test_skip_missing_true_skips_missing_sources(tmp_path: Path) -> None:
    dest_dir = tmp_path / "dest"
    present = tmp_path / "present.txt"
    present.write_text("here")
    files: dict[Path, bytes | str | Path] = {
        dest_dir / "a.txt": present,
        dest_dir / "b.txt": tmp_path / "missing.txt",
    }

    count = upload_files_in_bulk(_local_host(), files, "", skip_missing=True)

    assert count == 1
    assert (dest_dir / "a.txt").read_text() == "here"
    assert not (dest_dir / "b.txt").exists()


class _RemoteHostRecordingStagedModes(FakeHost):
    """A host that is not local, which records the mode each staged file is handed to the transfer with.

    The real transfer is ``rsync -p``, which carries a file's permissions over, so the staged mode is the mode
    the file has on the host.
    """

    staged_modes: dict[str, int] = Field(default_factory=dict)
    transfer_targets: list[Path] = Field(default_factory=list)

    def copy_local_directory(self, source_path: Path, target_path: Path, extra_args: str | None = None) -> None:
        self.transfer_targets.append(Path(target_path))
        for staged in Path(source_path).rglob("*"):
            if staged.is_file():
                self.staged_modes[str(target_path / staged.relative_to(source_path))] = stat.S_IMODE(
                    staged.stat().st_mode
                )
        super().copy_local_directory(source_path, target_path, extra_args)


def test_upload_file_specs_writes_a_file_that_names_a_mode_with_that_mode_and_the_rest_as_before(
    tmp_path: Path,
) -> None:
    secret = tmp_path / "secret.json"
    secret.write_text("credentials")
    plain = tmp_path / "plain.txt"
    plain.write_text("plain")
    dest_dir = tmp_path / "dest"
    # A file already at the destination with a looser mode ends with the mode the upload names.
    dest_dir.mkdir()
    (dest_dir / "secret.json").write_text("older")
    (dest_dir / "secret.json").chmod(0o644)
    specs = (
        UploadFileSpec(local_path=secret, remote_path=dest_dir / "secret.json", mode="0600"),
        UploadFileSpec(local_path=plain, remote_path=dest_dir / "sub" / "plain.txt"),
    )

    count = upload_file_specs(_local_host(), specs, "")

    assert count == 2
    assert (dest_dir / "secret.json").read_text() == "credentials"
    assert stat.S_IMODE((dest_dir / "secret.json").stat().st_mode) == 0o600
    assert (dest_dir / "sub" / "plain.txt").read_text() == "plain"


def test_upload_file_specs_stages_files_of_one_directory_for_a_remote_host_with_their_modes_in_one_transfer(
    tmp_path: Path,
) -> None:
    secret = tmp_path / "secret.json"
    secret.write_text("credentials")
    secret.chmod(0o644)
    plain = tmp_path / "plain.txt"
    plain.write_text("plain")
    plain.chmod(0o644)
    # An upload that names no mode is staged as any new file is, whatever the umask leaves of that.
    probe = tmp_path / "probe"
    probe.write_text("")
    mode_of_a_new_file = stat.S_IMODE(probe.stat().st_mode)
    remote_home = tmp_path / "remote-home"
    host = _RemoteHostRecordingStagedModes(host_dir=Path("/tmp/mngr-test/host"), is_local=False)
    specs = (
        UploadFileSpec(local_path=secret, remote_path=Path("~/.mngr/secret.json"), mode="0600"),
        UploadFileSpec(local_path=plain, remote_path=Path("~/.mngr/plain.txt")),
    )

    # A FakeHost stands in for the host interface structurally, as ``_local_host`` does.
    target_host: Any = host
    upload_file_specs(target_host, specs, str(remote_home))

    assert (remote_home / ".mngr" / "secret.json").read_text() == "credentials"
    assert host.staged_modes[str(remote_home / ".mngr" / "secret.json")] == 0o600
    assert host.staged_modes[str(remote_home / ".mngr" / "plain.txt")] == mode_of_a_new_file
    assert host.transfer_targets == [remote_home / ".mngr"]


def test_upload_file_specs_makes_no_transfer_into_a_directory_above_the_ones_its_files_land_in(
    tmp_path: Path,
) -> None:
    """A transfer gives the directory it is made into the staging directory's permissions, so two files
    under unrelated directories are never sent in one transfer into what they share, which may be ``/``."""
    first = tmp_path / "first.json"
    first.write_text("first")
    second = tmp_path / "second.token"
    second.write_text("second")
    remote_root = tmp_path / "remote-root"
    host = _RemoteHostRecordingStagedModes(host_dir=Path("/tmp/mngr-test/host"), is_local=False)
    specs = (
        UploadFileSpec(local_path=first, remote_path=remote_root / "home" / "user" / "first.json", mode="0600"),
        UploadFileSpec(local_path=second, remote_path=remote_root / "run" / "secrets" / "second.token", mode="0600"),
    )

    target_host: Any = host
    count = upload_file_specs(target_host, specs, str(tmp_path / "remote-home"))

    assert count == 2
    assert host.transfer_targets == [remote_root / "home" / "user", remote_root / "run" / "secrets"]
    assert (remote_root / "home" / "user" / "first.json").read_text() == "first"
    assert (remote_root / "run" / "secrets" / "second.token").read_text() == "second"


def test_upload_file_specs_transfers_nothing_when_one_of_several_sources_does_not_exist(tmp_path: Path) -> None:
    present = tmp_path / "present.json"
    present.write_text("present")
    remote_root = tmp_path / "remote-root"
    host = _RemoteHostRecordingStagedModes(host_dir=Path("/tmp/mngr-test/host"), is_local=False)
    specs = (
        UploadFileSpec(local_path=present, remote_path=remote_root / "a" / "present.json"),
        UploadFileSpec(local_path=tmp_path / "missing.json", remote_path=remote_root / "b" / "missing.json"),
    )

    target_host: Any = host
    with pytest.raises(MngrError, match="do not exist locally"):
        upload_file_specs(target_host, specs, str(tmp_path / "remote-home"))

    assert host.transfer_targets == []


@pytest.mark.parametrize("mode", [None, "0600"])
def test_upload_file_specs_raises_for_a_source_that_does_not_exist(tmp_path: Path, mode: str | None) -> None:
    spec = UploadFileSpec(local_path=tmp_path / "missing.json", remote_path=tmp_path / "dest.json", mode=mode)

    with pytest.raises(MngrError, match="do not exist locally"):
        upload_file_specs(_local_host(), (spec,), "")

    assert not (tmp_path / "dest.json").exists()


def test_upload_harness_files_writes_each_file_under_the_state_dir_with_its_mode(tmp_path: Path) -> None:
    state_dir = tmp_path / "agents" / "agent-61732"
    writer_path = Path("commands") / "writer-61732.sh"
    plugin_path = Path("plugin") / "writer-61732.ts"
    # A file already there with another mode ends with the mode its spec names.
    (state_dir / writer_path).parent.mkdir(parents=True)
    (state_dir / writer_path).write_text("echo old-61732\n")
    (state_dir / writer_path).chmod(0o644)

    upload_harness_files(
        _local_host(),
        state_dir,
        {
            writer_path: HarnessFileSpec(content="echo new-61732\n", mode="0755"),
            plugin_path: HarnessFileSpec(content="export {}\n", mode="0644"),
        },
    )

    assert (state_dir / writer_path).read_text() == "echo new-61732\n"
    assert stat.S_IMODE((state_dir / writer_path).stat().st_mode) == 0o755
    assert (state_dir / plugin_path).read_text() == "export {}\n"
    assert stat.S_IMODE((state_dir / plugin_path).stat().st_mode) == 0o644


def test_upload_harness_files_replaces_a_local_file_whole_rather_than_writing_through_it(tmp_path: Path) -> None:
    state_dir = tmp_path / "agents" / "agent-61732"
    writer_path = Path("commands") / "writer-61732.sh"
    (state_dir / writer_path).parent.mkdir(parents=True)
    (state_dir / writer_path).write_text("echo old-61732\n")
    # A second name for the old file, as a reader that opened it before the write holds it.
    held_path = tmp_path / "held-writer-61732.sh"
    os.link(state_dir / writer_path, held_path)

    upload_harness_files(
        _local_host(), state_dir, {writer_path: HarnessFileSpec(content="echo new-61732\n", mode="0755")}
    )

    assert (state_dir / writer_path).read_text() == "echo new-61732\n"
    assert held_path.read_text() == "echo old-61732\n"
    assert [path.name for path in (state_dir / "commands").iterdir()] == ["writer-61732.sh"]


def test_upload_harness_files_sends_a_remote_host_one_transfer_with_each_files_mode(tmp_path: Path) -> None:
    state_dir = tmp_path / "agents" / "agent-61732"
    host = _RemoteHostRecordingStagedModes(host_dir=Path("/tmp/mngr-test/host"), is_local=False)

    target_host: Any = host
    upload_harness_files(
        target_host,
        state_dir,
        {
            Path("commands") / "writer-61732.sh": HarnessFileSpec(content="echo 61732\n", mode="0755"),
            Path("commands") / "writer-61732.py": HarnessFileSpec(content="print(61732)\n", mode="0644"),
        },
    )

    assert host.transfer_targets == [state_dir / "commands"]
    assert host.staged_modes == {
        str(state_dir / "commands" / "writer-61732.sh"): 0o755,
        str(state_dir / "commands" / "writer-61732.py"): 0o644,
    }
    assert (state_dir / "commands" / "writer-61732.sh").read_text() == "echo 61732\n"
