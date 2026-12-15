import gzip
import json
import secrets
import subprocess
import tarfile
from pathlib import Path
from typing import Final
from uuid import uuid4

import pytest

from imbue.mngr.utils.testing import NON_GITHUB_ORIGIN_URLS
from imbue.mngr.utils.testing import ORIGIN_URL_CREDENTIAL
from imbue.mngr.utils.testing import PACKAGED_URL_BY_GITHUB_ORIGIN_URL
from imbue.mngr.utils.testing import commit_file
from imbue.mngr.utils.testing import git_output
from imbue.mngr.utils.testing import init_git_repo
from imbue.mngr.utils.testing import run_git_command

_SCRIPT: Final[Path] = Path(__file__).parent / "make_tar_of_repo.sh"
_DOCKERFILE: Final[Path] = Path(__file__).parent / "Dockerfile"
_MANIFEST: Final[str] = "apps/minds/scripts/git-manifest.json"
_GITHUB_ORIGIN_URL: Final[str] = "git@github.com:imbue-ai/example.git"


def _run_make_tar_of_repo(cwd: Path, commit: str, dest: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["bash", str(_SCRIPT), commit, dest], cwd=cwd, capture_output=True, text=True, timeout=60)


def _init_repo_with_origin(repo: Path, origin_url: str) -> str:
    """Create a one-commit repo with ``origin_url`` as its origin; returns that commit."""
    init_git_repo(repo)
    run_git_command(repo, "remote", "add", "origin", origin_url)
    return git_output(repo, "rev-parse", "HEAD")


def _extract_tarball(tarball: Path, dest: Path) -> Path:
    with tarfile.open(tarball) as tf:
        tf.extractall(dest, filter="data")
    return dest


def _remote_urls(repo: Path) -> list[str]:
    return [git_output(repo, "remote", "get-url", remote) for remote in git_output(repo, "remote").split()]


def _dockerfile_context_copy_sources() -> list[str]:
    """Build-context paths the Dockerfile COPYs, other than the whole context (`COPY . ...`)."""
    sources: list[str] = []
    for line in _DOCKERFILE.read_text().splitlines():
        words = line.split()
        if words[:1] == ["COPY"] and not any(word.startswith("--from=") for word in words):
            sources.extend(word for word in words[1:-1] if not word.startswith("--") and word != ".")
    return sources


@pytest.mark.usefixtures("setup_git_config")
def test_make_tar_of_repo_stages_the_working_tree_manifest_that_the_keyframe_lacks(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    keyframe = _init_repo_with_origin(repo, _GITHUB_ORIGIN_URL)
    commit_file(repo, _MANIFEST, json.dumps({"committed": uuid4().hex}), "Add manifest")
    (repo / _MANIFEST).write_text(json.dumps({"working_tree": uuid4().hex}))

    result = _run_make_tar_of_repo(repo, keyframe, ".mngr/dev/build")

    assert result.returncode == 0, result.stderr
    assert (repo / ".mngr/dev/build" / _MANIFEST).read_bytes() == (repo / _MANIFEST).read_bytes()


@pytest.mark.usefixtures("setup_git_config")
def test_make_tar_of_repo_without_a_manifest_stages_only_the_keyframe(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    keyframe = _init_repo_with_origin(repo, _GITHUB_ORIGIN_URL)
    dest = tmp_path / "build"
    (dest / _MANIFEST).parent.mkdir(parents=True)
    (dest / _MANIFEST).write_text(json.dumps({"stale": uuid4().hex}))

    result = _run_make_tar_of_repo(repo, keyframe, str(dest))

    assert result.returncode == 0, result.stderr
    staged_files = sorted(str(path.relative_to(dest)) for path in dest.rglob("*") if path.is_file())
    assert staged_files == sorted(["current.tar.gz", f"{keyframe}.checkpoint"])


@pytest.mark.usefixtures("setup_git_config")
@pytest.mark.parametrize("is_keyframe_checkpoint_present", [False, True])
def test_make_tar_of_repo_rebuilds_the_keyframe_unless_its_checkpoint_is_the_only_one(
    tmp_path: Path, is_keyframe_checkpoint_present: bool
) -> None:
    repo = tmp_path / "repo"
    keyframe = _init_repo_with_origin(repo, _GITHUB_ORIGIN_URL)
    dest = tmp_path / "build"
    dest.mkdir()
    if is_keyframe_checkpoint_present:
        first_result = _run_make_tar_of_repo(repo, keyframe, str(dest))
        assert first_result.returncode == 0, first_result.stderr
    (dest / f"{uuid4().hex}.checkpoint").touch()
    (dest / "current.tar.gz").write_text("stale")

    result = _run_make_tar_of_repo(repo, keyframe, str(dest))

    assert result.returncode == 0, result.stderr
    assert sorted(entry.name for entry in dest.glob("*.checkpoint")) == [f"{keyframe}.checkpoint"]
    with tarfile.open(dest / "current.tar.gz") as tarball:
        assert "./README.md" in tarball.getnames()


@pytest.mark.usefixtures("setup_git_config")
def test_make_tar_of_repo_packages_only_the_objects_its_refs_reach(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    keyframe = _init_repo_with_origin(repo, _GITHUB_ORIGIN_URL)
    loose_file = tmp_path / "loose.txt"
    loose_file.write_text(uuid4().hex)
    unreachable_blob = git_output(repo, "hash-object", "-w", str(loose_file))
    dest = tmp_path / "build"

    result = _run_make_tar_of_repo(repo, keyframe, str(dest))

    assert result.returncode == 0, result.stderr
    packaged = _extract_tarball(dest / "current.tar.gz", tmp_path / "packaged")
    assert git_output(packaged, "rev-parse", "HEAD") == keyframe
    lookup = subprocess.run(["git", "cat-file", "-e", unreachable_blob], cwd=packaged, capture_output=True)
    assert lookup.returncode != 0


@pytest.mark.usefixtures("setup_git_config")
@pytest.mark.parametrize(
    ("ref_to_commit", "is_head_left_on_commit", "protocol_version", "is_hash_abbreviated"),
    [
        pytest.param(None, True, "2", False, id="detached-head"),
        pytest.param("refs/remotes/origin/feature", False, "2", False, id="remote-tracking-ref-only"),
        pytest.param(None, False, "2", False, id="no-ref"),
        pytest.param(None, False, "0", False, id="no-ref-protocol-v0"),
        pytest.param(None, False, "2", True, id="no-ref-abbreviated-hash"),
    ],
)
def test_make_tar_of_repo_packages_a_commit_no_branch_or_tag_reaches(
    tmp_path: Path,
    ref_to_commit: str | None,
    is_head_left_on_commit: bool,
    protocol_version: str,
    is_hash_abbreviated: bool,
) -> None:
    repo = tmp_path / "repo"
    _init_repo_with_origin(repo, _GITHUB_ORIGIN_URL)
    run_git_command(repo, "config", "--global", "protocol.version", protocol_version)
    run_git_command(repo, "checkout", "-q", "--detach")
    content = uuid4().hex
    commit = commit_file(repo, "feature.txt", content, "Commit on no branch")
    if ref_to_commit is not None:
        run_git_command(repo, "update-ref", ref_to_commit, commit)
    if not is_head_left_on_commit:
        run_git_command(repo, "checkout", "-q", "main")
    requested = git_output(repo, "rev-parse", "--short=12", commit) if is_hash_abbreviated else commit
    dest = tmp_path / "build"

    result = _run_make_tar_of_repo(repo, requested, str(dest))

    assert result.returncode == 0, result.stderr
    packaged = _extract_tarball(dest / "current.tar.gz", tmp_path / "packaged")
    assert git_output(packaged, "rev-parse", "HEAD") == commit
    assert git_output(packaged, "log", "--format=%H") == git_output(repo, "log", "--format=%H", commit)
    assert (packaged / "feature.txt").read_text() == content


@pytest.mark.usefixtures("setup_git_config")
def test_make_tar_of_repo_fails_as_resolving_the_commit_does_when_the_source_lacks_it(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo_with_origin(repo, _GITHUB_ORIGIN_URL)
    missing = secrets.token_hex(20)
    resolution = subprocess.run(
        ["git", "rev-parse", "--verify", f"{missing}^{{commit}}"], cwd=repo, capture_output=True, text=True
    )
    dest = tmp_path / "build"

    result = _run_make_tar_of_repo(repo, missing, str(dest))

    assert resolution.returncode != 0
    assert (result.returncode, result.stdout, result.stderr) == (resolution.returncode, "", resolution.stderr)
    assert list(dest.iterdir()) == []


@pytest.mark.usefixtures("setup_git_config")
def test_make_tar_of_repo_packages_a_partial_clone(tmp_path: Path) -> None:
    upstream = tmp_path / "upstream"
    init_git_repo(upstream)
    run_git_command(upstream, "config", "uploadpack.allowFilter", "true")
    commit_file(upstream, "feature.txt", uuid4().hex, "Superseded content")
    content = uuid4().hex
    commit = commit_file(upstream, "feature.txt", content, "Current content")
    repo = tmp_path / "repo"
    run_git_command(tmp_path, "clone", "-q", "--filter=blob:none", f"file://{upstream}", str(repo))
    objects = git_output(repo, "rev-list", "--objects", "--all", "--missing=print").splitlines()
    assert any(line.startswith("?") for line in objects)
    dest = tmp_path / "build"

    result = _run_make_tar_of_repo(repo, commit, str(dest))

    assert result.returncode == 0, result.stderr
    packaged = _extract_tarball(dest / "current.tar.gz", tmp_path / "packaged")
    assert git_output(packaged, "rev-parse", "HEAD") == commit
    assert (packaged / "feature.txt").read_text() == content


@pytest.mark.usefixtures("setup_git_config")
def test_make_tar_of_repo_writes_the_keyframe_tarball_without_extended_attributes(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    keyframe = _init_repo_with_origin(repo, _GITHUB_ORIGIN_URL)
    dest = tmp_path / "build"

    result = _run_make_tar_of_repo(repo, keyframe, str(dest))

    assert result.returncode == 0, result.stderr
    with tarfile.open(dest / "current.tar.gz") as tarball:
        header_keys = {key for member in tarball.getmembers() for key in member.pax_headers}
    assert [key for key in header_keys if "xattr" in key] == []


def test_make_tar_of_repo_refreshes_every_file_the_dockerfile_copies_when_the_keyframe_is_already_built(
    tmp_path: Path,
) -> None:
    sources = _dockerfile_context_copy_sources()
    checkout = tmp_path / "checkout"
    dest = tmp_path / "build"
    for root, label in ((checkout, "current"), (dest, "stale")):
        for source in sources:
            (root / source).parent.mkdir(parents=True, exist_ok=True)
            (root / source).write_text(json.dumps({label: uuid4().hex}))
    keyframe = uuid4().hex
    dest.mkdir(exist_ok=True)
    (dest / f"{keyframe}.checkpoint").write_text("origin=")
    built_content = uuid4().hex
    (dest / "current.tar.gz").write_text(built_content)

    result = _run_make_tar_of_repo(checkout, keyframe, str(dest))

    assert result.returncode == 0, result.stderr
    assert _MANIFEST in sources
    assert [(dest / source).read_bytes() for source in sources] == [
        (checkout / source).read_bytes() for source in sources
    ]
    assert (dest / "current.tar.gz").read_text() == built_content


def test_make_tar_of_repo_packages_a_repository_without_an_origin(temp_git_repo: Path, tmp_path: Path) -> None:
    commit = git_output(temp_git_repo, "rev-parse", "HEAD")
    dest = tmp_path / "build"

    result = _run_make_tar_of_repo(temp_git_repo, commit, str(dest))

    assert result.returncode == 0, result.stderr
    packaged = _extract_tarball(dest / "current.tar.gz", tmp_path / "packaged")
    assert git_output(packaged, "rev-parse", "HEAD") == commit
    assert _remote_urls(packaged) == []


@pytest.mark.usefixtures("setup_git_config")
@pytest.mark.parametrize(("origin_url", "packaged_url"), PACKAGED_URL_BY_GITHUB_ORIGIN_URL.items())
def test_make_tar_of_repo_packages_a_github_origin_as_its_credential_free_https_url(
    tmp_path: Path, origin_url: str, packaged_url: str
) -> None:
    repo = tmp_path / "repo"
    commit = _init_repo_with_origin(repo, origin_url)
    dest = tmp_path / "build"

    result = _run_make_tar_of_repo(repo, commit, str(dest))

    assert result.returncode == 0, result.stderr
    packaged = _extract_tarball(dest / "current.tar.gz", tmp_path / "packaged")
    assert _remote_urls(packaged) == [packaged_url]
    assert ORIGIN_URL_CREDENTIAL.encode() not in gzip.decompress((dest / "current.tar.gz").read_bytes())


@pytest.mark.usefixtures("setup_git_config")
@pytest.mark.parametrize("origin_url", NON_GITHUB_ORIGIN_URLS)
def test_make_tar_of_repo_drops_an_origin_off_github_with_any_credential_it_carries(
    tmp_path: Path, origin_url: str
) -> None:
    repo = tmp_path / "repo"
    commit = _init_repo_with_origin(repo, origin_url)
    dest = tmp_path / "build"

    result = _run_make_tar_of_repo(repo, commit, str(dest))

    assert result.returncode == 0, result.stderr
    packaged = _extract_tarball(dest / "current.tar.gz", tmp_path / "packaged")
    assert git_output(packaged, "rev-parse", "HEAD") == commit
    assert _remote_urls(packaged) == []
    assert ORIGIN_URL_CREDENTIAL.encode() not in gzip.decompress((dest / "current.tar.gz").read_bytes())


@pytest.mark.parametrize(
    ("first_origin_url", "second_origin_url", "packaged_urls"),
    [
        pytest.param(None, "git@github.com:someone/proj.git", ["https://github.com/someone/proj.git"], id="added"),
        pytest.param("git@github.com:someone/proj.git", None, [], id="removed"),
        pytest.param(
            "git@github.com:someone/proj.git",
            "git@github.com:someone/other.git",
            ["https://github.com/someone/other.git"],
            id="repointed",
        ),
    ],
)
def test_make_tar_of_repo_repackages_the_same_commit_when_the_origin_changes(
    temp_git_repo: Path,
    tmp_path: Path,
    first_origin_url: str | None,
    second_origin_url: str | None,
    packaged_urls: list[str],
) -> None:
    commit = git_output(temp_git_repo, "rev-parse", "HEAD")
    if first_origin_url is not None:
        run_git_command(temp_git_repo, "remote", "add", "origin", first_origin_url)
    dest = tmp_path / "build"
    first_result = _run_make_tar_of_repo(temp_git_repo, commit, str(dest))
    assert first_result.returncode == 0, first_result.stderr
    if first_origin_url is not None:
        run_git_command(temp_git_repo, "remote", "remove", "origin")
    if second_origin_url is not None:
        run_git_command(temp_git_repo, "remote", "add", "origin", second_origin_url)

    result = _run_make_tar_of_repo(temp_git_repo, commit, str(dest))

    assert result.returncode == 0, result.stderr
    packaged = _extract_tarball(dest / "current.tar.gz", tmp_path / "packaged")
    assert git_output(packaged, "rev-parse", "HEAD") == commit
    assert _remote_urls(packaged) == packaged_urls


@pytest.mark.parametrize("origin_url", [None, f"https://oauth2:{ORIGIN_URL_CREDENTIAL}@gitlab.com/someone/proj.git"])
def test_make_tar_of_repo_repackages_over_an_empty_checkpoint_of_the_same_commit(
    temp_git_repo: Path, tmp_path: Path, origin_url: str | None
) -> None:
    commit = git_output(temp_git_repo, "rev-parse", "HEAD")
    if origin_url is not None:
        run_git_command(temp_git_repo, "remote", "add", "origin", origin_url)
    dest = tmp_path / "build"
    dest.mkdir()
    (dest / f"{commit}.checkpoint").touch()
    (dest / "current.tar.gz").write_text("stale")

    result = _run_make_tar_of_repo(temp_git_repo, commit, str(dest))

    assert result.returncode == 0, result.stderr
    packaged = _extract_tarball(dest / "current.tar.gz", tmp_path / "packaged")
    assert git_output(packaged, "rev-parse", "HEAD") == commit
    assert _remote_urls(packaged) == []
    assert ORIGIN_URL_CREDENTIAL.encode() not in gzip.decompress((dest / "current.tar.gz").read_bytes())


@pytest.mark.parametrize("origin_url", [None, "git@github.com:someone/proj.git"])
def test_make_tar_of_repo_reuses_the_package_of_the_same_commit_and_origin(
    temp_git_repo: Path, tmp_path: Path, origin_url: str | None
) -> None:
    commit = git_output(temp_git_repo, "rev-parse", "HEAD")
    if origin_url is not None:
        run_git_command(temp_git_repo, "remote", "add", "origin", origin_url)
    dest = tmp_path / "build"
    first_result = _run_make_tar_of_repo(temp_git_repo, commit, str(dest))
    assert first_result.returncode == 0, first_result.stderr
    reused_content = uuid4().hex
    (dest / "current.tar.gz").write_text(reused_content)

    result = _run_make_tar_of_repo(temp_git_repo, commit, str(dest))

    assert result.returncode == 0, result.stderr
    assert (dest / "current.tar.gz").read_text() == reused_content


def test_make_tar_of_repo_packages_the_commit_over_a_directory_left_under_its_name(
    temp_git_repo: Path, tmp_path: Path
) -> None:
    commit = git_output(temp_git_repo, "rev-parse", "HEAD")
    dest = tmp_path / "build"
    (dest / commit).mkdir(parents=True)
    (dest / commit / "leftover.txt").write_text("leftover")

    result = _run_make_tar_of_repo(temp_git_repo, commit, str(dest))

    assert result.returncode == 0, result.stderr
    packaged = _extract_tarball(dest / "current.tar.gz", tmp_path / "packaged")
    assert git_output(packaged, "rev-parse", "HEAD") == commit
    assert not (packaged / "leftover.txt").exists()


def test_make_tar_of_repo_repackages_when_the_checkpointed_tarball_is_missing(
    temp_git_repo: Path, tmp_path: Path
) -> None:
    commit = git_output(temp_git_repo, "rev-parse", "HEAD")
    dest = tmp_path / "build"
    first_result = _run_make_tar_of_repo(temp_git_repo, commit, str(dest))
    assert first_result.returncode == 0, first_result.stderr
    (dest / "current.tar.gz").unlink()

    result = _run_make_tar_of_repo(temp_git_repo, commit, str(dest))

    assert result.returncode == 0, result.stderr
    packaged = _extract_tarball(dest / "current.tar.gz", tmp_path / "packaged")
    assert git_output(packaged, "rev-parse", "HEAD") == commit


@pytest.mark.parametrize("origin_url", [None, _GITHUB_ORIGIN_URL])
def test_make_tar_of_repo_packages_when_git_names_a_clone_remote_other_than_origin(
    temp_git_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, origin_url: str | None
) -> None:
    commit = git_output(temp_git_repo, "rev-parse", "HEAD")
    if origin_url is not None:
        run_git_command(temp_git_repo, "remote", "add", "origin", origin_url)
    dest = tmp_path / "build"
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "clone.defaultRemoteName")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "upstream")

    result = _run_make_tar_of_repo(temp_git_repo, commit, str(dest))

    assert result.returncode == 0, result.stderr
    packaged = _extract_tarball(dest / "current.tar.gz", tmp_path / "packaged")
    assert git_output(packaged, "remote").split() == ([] if origin_url is None else ["origin"])
