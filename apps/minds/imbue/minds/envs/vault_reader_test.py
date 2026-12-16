import json
import shlex
import stat
from pathlib import Path

import pytest

from imbue.minds.envs.primitives import VaultReadError
from imbue.minds.envs.primitives import VaultSecretNotFoundError
from imbue.minds.envs.vault_reader import VaultPath
from imbue.minds.envs.vault_reader import admin_key_from_supertokens_secret
from imbue.minds.envs.vault_reader import read_ssh_ca_public_key
from imbue.minds.envs.vault_reader import read_vault_kv
from imbue.minds.envs.vault_reader import read_vault_kv_leaf
from imbue.minds.envs.vault_reader import sign_ssh_public_key
from imbue.minds.envs.vault_reader import write_vault_kv


def _write_fake_vault(tmp_path: Path, body: str) -> Path:
    """Write an executable script masquerading as the ``vault`` CLI."""
    script = tmp_path / "vault"
    script.write_text("#!/usr/bin/env bash\n" + body)
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return script


def _make_split_vault_binary(
    tmp_path: Path, value_by_key: dict[str, str], *, deleted_keys: tuple[str, ...] = ()
) -> Path:
    """Fake ``vault`` for the split layout: ``kv list`` returns the keys, ``kv get`` returns each leaf's ``value``.

    Models the real two-call read path: a single ``kv list`` of the service
    directory followed by one ``kv get`` per child leaf, each holding a single
    ``value`` field. Keys in ``deleted_keys`` are soft-deleted: they still show
    up in the ``kv list`` output, but their ``kv get`` payload has ``data.data``
    null with only a metadata block (as the real CLI returns after ``vault kv
    delete``).
    """
    list_path = tmp_path / "_list.json"
    list_path.write_text(json.dumps(sorted([*value_by_key, *deleted_keys])))
    deleted_payload_path = tmp_path / "_deleted.json"
    deleted_payload_path.write_text(
        json.dumps({"data": {"data": None, "metadata": {"deletion_time": "2026-08-15T19:00:00Z", "destroyed": False}}})
    )
    lines = [
        'sub="$2"',
        'path="${@: -1}"',
        'key="${path##*/}"',
        f'if [ "$sub" = "list" ]; then cat {shlex.quote(str(list_path))}; exit 0; fi',
        'if [ "$sub" = "get" ]; then',
    ]
    for key, value in value_by_key.items():
        leaf_path = tmp_path / f"_get_{key}.json"
        leaf_path.write_text(json.dumps({"data": {"data": {"value": value}}}))
        lines.append(f'  if [ "$key" = {shlex.quote(key)} ]; then cat {shlex.quote(str(leaf_path))}; exit 0; fi')
    for key in deleted_keys:
        lines.append(
            f'  if [ "$key" = {shlex.quote(key)} ]; then cat {shlex.quote(str(deleted_payload_path))}; exit 0; fi'
        )
    lines.append('  echo "No value found" >&2; exit 2')
    lines.append("fi")
    lines.append('echo "unexpected vault invocation" >&2; exit 9')
    return _write_fake_vault(tmp_path, "\n".join(lines) + "\n")


def _make_branching_vault_binary(
    tmp_path: Path,
    *,
    list_stdout: str,
    list_exit: int = 0,
    list_stderr: str = "",
    get_stdout: str = "",
    get_exit: int = 0,
    get_stderr: str = "",
) -> Path:
    """Fake ``vault`` with independently-configurable ``kv list`` and ``kv get`` responses.

    Used by the error-path tests so we can, e.g., make ``kv list`` succeed but
    ``kv get`` return a malformed payload.
    """
    list_out = tmp_path / "_list_out.txt"
    list_err = tmp_path / "_list_err.txt"
    get_out = tmp_path / "_get_out.txt"
    get_err = tmp_path / "_get_err.txt"
    list_out.write_text(list_stdout)
    list_err.write_text(list_stderr)
    get_out.write_text(get_stdout)
    get_err.write_text(get_stderr)
    body = "\n".join(
        [
            'sub="$2"',
            f'if [ "$sub" = "list" ]; then cat {shlex.quote(str(list_out))}; '
            f"cat {shlex.quote(str(list_err))} >&2; exit {list_exit}; fi",
            f'if [ "$sub" = "get" ]; then cat {shlex.quote(str(get_out))}; '
            f"cat {shlex.quote(str(get_err))} >&2; exit {get_exit}; fi",
            'echo "unexpected vault invocation" >&2; exit 9',
        ]
    )
    return _write_fake_vault(tmp_path, body + "\n")


def test_read_vault_kv_happy_path(tmp_path: Path) -> None:
    fake = _make_split_vault_binary(tmp_path, {"CLOUDFLARE_API_TOKEN": "abc", "CLOUDFLARE_ACCOUNT_ID": "def"})
    result = read_vault_kv(VaultPath("secrets/minds/dev/cloudflare"), vault_binary=str(fake))
    assert result == {"CLOUDFLARE_API_TOKEN": "abc", "CLOUDFLARE_ACCOUNT_ID": "def"}


def test_read_vault_kv_rejects_bad_prefix(tmp_path: Path) -> None:
    fake = _make_branching_vault_binary(tmp_path, list_stdout="[]")
    with pytest.raises(VaultReadError, match="must start with"):
        read_vault_kv(VaultPath("not/the/right/prefix"), vault_binary=str(fake))


def test_read_vault_kv_propagates_cli_failure(tmp_path: Path) -> None:
    # exit 1 (not 2) -> a generic/transient failure, which must stay a plain
    # VaultReadError, NOT the not-found subclass (so callers don't treat a
    # connectivity/auth blip as "secret absent").
    fake = _make_branching_vault_binary(
        tmp_path, list_stdout="", list_exit=1, list_stderr="Error making API request: timeout"
    )
    with pytest.raises(VaultReadError) as exc_info:
        read_vault_kv(VaultPath("secrets/minds/dev/cloudflare"), vault_binary=str(fake))
    assert not isinstance(exc_info.value, VaultSecretNotFoundError)


def test_read_vault_kv_not_found_raises_secret_not_found(tmp_path: Path) -> None:
    """Vault CLI exit code 2 ("No value found") on the directory list -> VaultSecretNotFoundError.

    The distinct type lets deploy treat a genuinely-absent optional secret
    (e.g. a tier with no OVH entry) as empty without also swallowing transient
    failures.
    """
    fake = _make_branching_vault_binary(
        tmp_path, list_stdout="{}", list_exit=2, list_stderr="No value found at secrets/metadata/minds/dev/ovh"
    )
    with pytest.raises(VaultSecretNotFoundError):
        read_vault_kv(VaultPath("secrets/minds/dev/ovh"), vault_binary=str(fake))


def test_read_vault_kv_rejects_non_string_value_field(tmp_path: Path) -> None:
    fake = _make_branching_vault_binary(
        tmp_path,
        list_stdout='["CLOUDFLARE_API_TOKEN"]',
        get_stdout=json.dumps({"data": {"data": {"value": 42}}}),
    )
    with pytest.raises(VaultReadError, match="no string 'value' field"):
        read_vault_kv(VaultPath("secrets/minds/dev/cloudflare"), vault_binary=str(fake))


def test_read_vault_kv_rejects_nested_directory(tmp_path: Path) -> None:
    """A child with a trailing slash is a nested dir, not a flat ``value`` leaf -> error."""
    fake = _make_branching_vault_binary(tmp_path, list_stdout='["nested/"]')
    with pytest.raises(VaultReadError, match="nested directory"):
        read_vault_kv(VaultPath("secrets/minds/dev/cloudflare"), vault_binary=str(fake))


def test_read_vault_kv_missing_binary() -> None:
    """The reader surfaces a clear error when the configured CLI is absent."""
    # Use a name that won't exist on PATH and isn't an absolute path either.
    with pytest.raises(VaultReadError, match="not found on PATH"):
        read_vault_kv(VaultPath("secrets/minds/dev/cloudflare"), vault_binary="vault-does-not-exist")


def test_read_vault_kv_malformed_leaf_data_shape(tmp_path: Path) -> None:
    """The reader rejects leaf payloads that don't have a ``data.data`` dict."""
    fake = _make_branching_vault_binary(
        tmp_path, list_stdout='["CLOUDFLARE_API_TOKEN"]', get_stdout='{"data": "not a dict"}'
    )
    with pytest.raises(VaultReadError, match="no data.data dict"):
        read_vault_kv(VaultPath("secrets/minds/dev/cloudflare"), vault_binary=str(fake))


def test_read_vault_kv_skips_soft_deleted_leaves_and_keeps_the_live_ones(tmp_path: Path) -> None:
    """A soft-deleted leaf (still in LIST, no data on GET) is skipped, not fatal.

    This is the failure that gutted the staging ``sharing`` secret on
    2026-08-15: one lingering ``vault kv delete`` tombstone made the whole
    directory read raise, and the deploy shipped a placeholder secret.
    """
    fake = _make_split_vault_binary(
        tmp_path,
        {"FRPS_AUTH_SECRET": "s3cret", "SHARE_CONTENT_DOMAIN": "minds-staging.com"},
        deleted_keys=("SHARE_DEFAULT_REGION",),
    )

    result = read_vault_kv(VaultPath("secrets/minds/dev/sharing"), vault_binary=str(fake))

    assert result == {"FRPS_AUTH_SECRET": "s3cret", "SHARE_CONTENT_DOMAIN": "minds-staging.com"}


def test_read_vault_kv_still_rejects_dataless_leaf_without_metadata(tmp_path: Path) -> None:
    """A leaf with no data AND no metadata block is corruption, not a soft delete."""
    fake = _make_branching_vault_binary(
        tmp_path, list_stdout='["CLOUDFLARE_API_TOKEN"]', get_stdout='{"data": {"data": null}}'
    )
    with pytest.raises(VaultReadError, match="no data.data dict"):
        read_vault_kv(VaultPath("secrets/minds/dev/cloudflare"), vault_binary=str(fake))


def test_admin_key_from_secret_prefers_new_field_over_deprecated() -> None:
    secret = {"MINDS_ADMIN_KEY": "new-key", "MINDS_PAID_ADMIN_KEY": "legacy-key"}
    assert admin_key_from_supertokens_secret(secret, "secret/minds/dev") == "new-key"


def test_admin_key_from_secret_falls_back_to_deprecated_field() -> None:
    secret = {"MINDS_ADMIN_KEY": "", "MINDS_PAID_ADMIN_KEY": "legacy-key"}
    assert admin_key_from_supertokens_secret(secret, "secret/minds/dev") == "legacy-key"


def test_admin_key_from_secret_raises_when_neither_field_set() -> None:
    with pytest.raises(VaultReadError, match="missing 'MINDS_ADMIN_KEY'"):
        admin_key_from_supertokens_secret({"MINDS_PAID_ADMIN_KEY": ""}, "secret/minds/dev")


def _make_ssh_vault_binary(tmp_path: Path, *, write_stdout: str, write_exit: int = 0, read_stdout: str = "") -> Path:
    """Fake ``vault`` answering ``write <mount>/sign/<role>`` and ``read <mount>/config/ca``; records the write argv."""
    write_out = tmp_path / "_write_out.json"
    write_out.write_text(write_stdout)
    read_out = tmp_path / "_read_out.json"
    read_out.write_text(read_stdout)
    argv_log = tmp_path / "_argv.txt"
    body = "\n".join(
        [
            'sub="$1"',
            f'if [ "$sub" = "write" ]; then printf "%s\\n" "$@" > {shlex.quote(str(argv_log))}; '
            f"cat {shlex.quote(str(write_out))}; exit {write_exit}; fi",
            f'if [ "$sub" = "read" ]; then cat {shlex.quote(str(read_out))}; exit 0; fi',
            'echo "unexpected vault invocation" >&2; exit 9',
        ]
    )
    return _write_fake_vault(tmp_path, body + "\n")


def test_sign_ssh_public_key_requests_the_role_principals_and_returns_the_certificate(tmp_path: Path) -> None:
    fake = _make_ssh_vault_binary(
        tmp_path, write_stdout=json.dumps({"data": {"signed_key": "ssh-ed25519-cert-v01@openssh.com AAAAcert\n"}})
    )
    public_key_path = tmp_path / "id.pub"
    public_key_path.write_text("ssh-ed25519 AAAAoperator\n")
    certificate = sign_ssh_public_key(
        mount="minds-dev-ssh",
        role="operator",
        public_key_path=public_key_path,
        ttl="12h",
        principals=("mngr-operator", "mngr-service"),
        vault_binary=str(fake),
    )
    assert certificate == "ssh-ed25519-cert-v01@openssh.com AAAAcert"
    argv = (tmp_path / "_argv.txt").read_text().splitlines()
    assert argv[:3] == ["write", "-format=json", "minds-dev-ssh/sign/operator"]
    assert f"public_key=@{public_key_path}" in argv
    assert "ttl=12h" in argv
    assert "valid_principals=mngr-operator,mngr-service" in argv


def test_sign_ssh_public_key_surfaces_a_refused_sign(tmp_path: Path) -> None:
    fake = _make_ssh_vault_binary(tmp_path, write_stdout="", write_exit=2)
    public_key_path = tmp_path / "id.pub"
    public_key_path.write_text("ssh-ed25519 AAAAoperator\n")
    with pytest.raises(VaultReadError, match="minds-dev-ssh/sign/operator"):
        sign_ssh_public_key(
            mount="minds-dev-ssh",
            role="operator",
            public_key_path=public_key_path,
            ttl="12h",
            principals=("mngr-operator",),
            vault_binary=str(fake),
        )


def test_read_ssh_ca_public_key_returns_the_configured_ca(tmp_path: Path) -> None:
    fake = _make_ssh_vault_binary(
        tmp_path, write_stdout="", read_stdout=json.dumps({"data": {"public_key": "ssh-ed25519 AAAAca minds-dev\n"}})
    )
    assert read_ssh_ca_public_key("minds-dev-ssh", vault_binary=str(fake)) == "ssh-ed25519 AAAAca minds-dev"
    (tmp_path / "empty").mkdir()
    empty = _make_ssh_vault_binary(tmp_path / "empty", write_stdout="", read_stdout=json.dumps({"data": {}}))
    with pytest.raises(VaultReadError, match="no data.public_key"):
        read_ssh_ca_public_key("minds-dev-ssh", vault_binary=str(empty))


def test_write_vault_kv_keeps_the_value_off_argv_and_on_stdin(tmp_path: Path) -> None:
    argv_path = tmp_path / "_put_argv.txt"
    stdin_path = tmp_path / "_put_stdin.txt"
    fake = _write_fake_vault(
        tmp_path,
        f'printf "%s\\n" "$@" > {shlex.quote(str(argv_path))}\n'
        f"cat > {shlex.quote(str(stdin_path))}\n"
        "echo '{\"data\": {}}'\n",
    )
    secret = "@starts-with-the-file-sigil-and-stays-secret"

    write_vault_kv(VaultPath("secrets/minds/dev/smoke"), {"SMOKE_ACCOUNT_PASSWORD": secret}, vault_binary=str(fake))

    argv = argv_path.read_text().splitlines()
    assert argv[:3] == ["kv", "put", "-format=json"]
    assert "minds/dev/smoke/SMOKE_ACCOUNT_PASSWORD" in argv
    assert "value=-" in argv
    assert all(secret not in argument for argument in argv)
    assert stdin_path.read_text() == secret


def test_read_vault_kv_leaf_reads_directly_without_listing(tmp_path: Path) -> None:
    # Make `kv list` fail with a nested-directory error to prove read_vault_kv_leaf never calls it.
    fake = _make_branching_vault_binary(
        tmp_path,
        list_stdout='["nested/"]',
        get_stdout=json.dumps({"data": {"data": {"value": "sk-direct"}}}),
    )

    result = read_vault_kv_leaf(VaultPath("secrets/mngr/ci"), "ANTHROPIC_API_KEY", vault_binary=str(fake))

    assert result == "sk-direct"


def test_read_vault_kv_leaf_not_found_raises_secret_not_found(tmp_path: Path) -> None:
    fake = _make_branching_vault_binary(
        tmp_path,
        list_stdout="[]",
        get_stdout="{}",
        get_exit=2,
        get_stderr="No value found at secrets/data/mngr/ci/MISSING_KEY",
    )

    with pytest.raises(VaultSecretNotFoundError):
        read_vault_kv_leaf(VaultPath("secrets/mngr/ci"), "MISSING_KEY", vault_binary=str(fake))


def test_read_vault_kv_leaf_soft_deleted_raises_secret_not_found(tmp_path: Path) -> None:
    fake = _make_split_vault_binary(tmp_path, {}, deleted_keys=("GEMINI_API_KEY",))

    with pytest.raises(VaultSecretNotFoundError, match="soft-deleted"):
        read_vault_kv_leaf(VaultPath("secrets/mngr/ci"), "GEMINI_API_KEY", vault_binary=str(fake))


def test_read_vault_kv_leaf_propagates_non_not_found_cli_failure(tmp_path: Path) -> None:
    fake = _make_branching_vault_binary(
        tmp_path,
        list_stdout="[]",
        get_stdout="",
        get_exit=1,
        get_stderr="permission denied",
    )

    with pytest.raises(VaultReadError) as exc_info:
        read_vault_kv_leaf(VaultPath("secrets/mngr/ci"), "ANTHROPIC_API_KEY", vault_binary=str(fake))
    assert not isinstance(exc_info.value, VaultSecretNotFoundError)


@pytest.mark.parametrize("bad_key", ["", "nested/key"])
def test_read_vault_kv_leaf_rejects_invalid_key_segment(tmp_path: Path, bad_key: str) -> None:
    fake = _make_branching_vault_binary(tmp_path, list_stdout="[]")

    with pytest.raises(VaultReadError, match="single non-empty segment"):
        read_vault_kv_leaf(VaultPath("secrets/mngr/ci"), bad_key, vault_binary=str(fake))
