"""Tests for the bundling contract that ``apps/minds/scripts/build.js`` relies on.

The build script calls ``uv build --package <name> --wheel`` for each workspace
package it ships. Two properties are load-bearing:

- Every bundled wheel must be pure Python (``py3-none-any``), because the
  build is single-platform and the wheel is shipped to all platforms as-is.
- Every bundled wheel must exclude test files, because the packaged app has
  no use for them and shipping them bloats the bundle / exposes test-only
  imports to the runtime.

``test_workspace_wheel_is_pure_python`` and
``test_workspace_wheel_excludes_test_files`` run ``uv build`` for each
workspace package listed in ``WORKSPACE_PACKAGES`` and assert both
properties. Because they exercise the real build toolchain and build every
wheel, they are marked ``@pytest.mark.acceptance``.

``test_workspace_package_lists_are_consistent`` is a fast, pure file-parsing
drift guard (no toolchain, no network) and stays an unmarked integration
test so it runs on every branch.

``test_ui_schema_generator_is_scoped_to_the_minds_package`` is a second such
guard, over the other half of the minds wheel build: the frontend hook shells
out to a schema generator that must resolve its own Python environment.
"""

import json
import os
import plistlib
import re
import shlex
import shutil
import subprocess
import zipfile
from collections.abc import Mapping
from pathlib import Path
from pathlib import PurePosixPath
from typing import Final

import pytest

from imbue.minds.cli.latchkey_bundle_diagnostics import check_latchkey_bundle_integrity
from imbue.mngr_latchkey.remote.provisioning import CURL_SHIMS_SHA256_BY_TRIPLE as GATEWAY_CURL_SHIMS_SHA256_BY_TRIPLE
from imbue.mngr_latchkey.remote.provisioning import CURL_SHIMS_VERSION as GATEWAY_CURL_SHIMS_VERSION
from imbue.mngr_pair.remote import REMOTE_UNISON_SHA256
from imbue.mngr_pair.remote import REMOTE_UNISON_VERSION
from imbue.mngr_vps.host_setup import PINNED_GVISOR_RELEASE

# The full set of workspace packages bundled into the standalone app. This
# same set is hand-maintained in three other places:
#   - apps/minds/scripts/build.js          (WORKSPACE_PACKAGES object)
#   - apps/minds/electron/env-setup.js     (WORKSPACE_PACKAGES array)
#   - apps/minds/electron/pyproject/pyproject.toml ([project.dependencies]
#                                           and [tool.uv.sources])
# test_workspace_package_lists_are_consistent below is the drift guard that
# keeps all four in sync -- two production regressions (0.2.13, 0.2.25) came
# from exactly this list drifting, so the guard is load-bearing.
WORKSPACE_PACKAGES = [
    "minds",
    "imbue-mngr",
    "imbue-mngr-autocompact",
    "imbue-mngr-aws",
    "imbue-mngr-azure",
    "imbue-mngr-claude",
    "imbue-mngr-gcp",
    "imbue-mngr-codex",
    "imbue-mngr-docker",
    "imbue-mngr-forward",
    "imbue-mngr-imbue-cloud",
    "imbue-mngr-latchkey",
    "imbue-mngr-lima",
    "imbue-mngr-modal",
    "imbue-mngr-ovh",
    "imbue-mngr-pair",
    "imbue-mngr-pi-coding",
    "imbue-mngr-opencode",
    "imbue-mngr-antigravity",
    "imbue-mngr-grok",
    "imbue-mngr-vps",
    "imbue-common",
    "concurrency-group",
    "resource-guards",
    "modal-proxy",
    "imbue-overlay",
]

APP_ROOT = Path(__file__).resolve().parents[1]
MONOREPO_ROOT = Path(__file__).resolve().parents[3]
TEST_PATTERN = re.compile(r"(^|/)(test_[^/]*\.py|[^/]+_test\.py|conftest\.py)$")
TEST_ONLY_HELPER_PATTERN = re.compile(r"(^|/)([^/]*_)?testing\.py$")
_DOWNLOAD_BINARIES_PATH: Final[Path] = APP_ROOT / "scripts" / "download-binaries.js"
_BUNDLE_MANIFEST_PATH: Final[Path] = APP_ROOT / "scripts" / "bundle-manifest.js"
_DOORWAY_DEPENDENCIES_PATH: Final[Path] = APP_ROOT / "scripts" / "doorway-dependencies.js"
_DOORWAY_PROJECT_DIR: Final[Path] = MONOREPO_ROOT / "libs" / "doorway"
_ENSURE_BINARIES_PATH: Final[Path] = APP_ROOT / "scripts" / "ensure-binaries.js"
_INSTALL_LINUX_PATH: Final[Path] = APP_ROOT / "scripts" / "install-linux.sh"
_ELECTRON_SANDBOX_PATH: Final[Path] = APP_ROOT / "scripts" / "electron-sandbox.sh"
_START_DESKTOP_PATH: Final[Path] = APP_ROOT / "scripts" / "start-desktop.sh"
_VERIFY_LINUX_ARTIFACTS_PATH: Final[Path] = APP_ROOT / "scripts" / "verify-linux-artifacts.sh"
_GENERATE_TYPES_PATH: Final[Path] = APP_ROOT / "frontend" / "scripts" / "generate-types.mjs"
_GENERATE_UI_SCHEMA_PATH: Final[Path] = APP_ROOT / "scripts" / "generate_ui_schema.py"
_UV_SCHEMA_ARGV_PATTERN: Final[re.Pattern[str]] = re.compile(r'execFileSync\("uv",\s*\[(?P<args>[^\]]*)\]')


@pytest.fixture(scope="module")
def built_wheels(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    """Build every workspace package wheel once, share across tests in the module."""
    out_dir = tmp_path_factory.mktemp("wheels")
    wheels: dict[str, Path] = {}
    for name in WORKSPACE_PACKAGES:
        before = set(out_dir.iterdir())
        # These tests assert packaging metadata (purity, test-file exclusion),
        # not bundle contents; skip the SPA build so they run in sandboxes
        # without node/pnpm.
        build_env = dict(os.environ)
        build_env["MINDS_SKIP_FRONTEND_BUNDLE"] = "1"
        subprocess.run(
            ["uv", "build", "--package", name, "--wheel", "--out-dir", str(out_dir)],
            cwd=MONOREPO_ROOT,
            check=True,
            capture_output=True,
            env=build_env,
        )
        produced = [p for p in out_dir.iterdir() if p not in before and p.suffix == ".whl"]
        assert len(produced) == 1, f"Expected exactly one wheel for {name}, got {produced}"
        wheels[name] = produced[0]
    return wheels


@pytest.mark.acceptance
@pytest.mark.parametrize("package_name", WORKSPACE_PACKAGES)
def test_workspace_wheel_is_pure_python(built_wheels: dict[str, Path], package_name: str) -> None:
    """Every workspace wheel must be tagged py3-none-any.

    If this ever fails, a workspace package has picked up a C extension or a
    Python-version-specific dependency. The wheel-bundling strategy assumes
    pure Python so one build ships to all platforms. Adding native code
    requires per-platform wheel builds (see build.js).
    """
    whl = built_wheels[package_name]
    # Wheel filename convention: {distribution}-{version}-{python tag}-{abi tag}-{platform tag}.whl
    parts = whl.stem.split("-")
    assert parts[-3:] == ["py3", "none", "any"], (
        f"{whl.name} is not pure Python. Expected tags py3-none-any, got {parts[-3:]}. "
        "Workspace packages must be pure Python for the current bundling strategy."
    )


@pytest.mark.acceptance
@pytest.mark.parametrize("package_name", WORKSPACE_PACKAGES)
def test_workspace_wheel_excludes_test_files(built_wheels: dict[str, Path], package_name: str) -> None:
    """Wheels must not contain test files.

    If this fails, the package's ``pyproject.toml`` is missing or has wrong
    `exclude` rules under `[tool.hatch.build.targets.wheel]`. See e.g.
    ``libs/imbue_common/pyproject.toml`` for the expected pattern.
    """
    leaks = _wheel_paths_matching(built_wheels[package_name], TEST_PATTERN)
    assert leaks == [], (
        f"{built_wheels[package_name].name} contains test files that should be excluded: {leaks}. "
        'Add `exclude = ["*_test.py", "test_*.py", "**/conftest.py"]` to '
        "[tool.hatch.build.targets.wheel] in the package's pyproject.toml."
    )


@pytest.mark.acceptance
def test_minds_wheel_excludes_test_only_helper_modules(built_wheels: dict[str, Path]) -> None:
    """The minds wheel must not contain test-only helper modules.

    Same contract as ``test_workspace_wheel_excludes_test_files``, over the
    files that name themselves test-only rather than test files.
    """
    leaks = _wheel_paths_matching(built_wheels["minds"], TEST_ONLY_HELPER_PATTERN)
    assert leaks == [], (
        f"{built_wheels['minds'].name} contains test-only helper modules that should be excluded: "
        f"{leaks}. Name each one in the `exclude` list under [tool.hatch.build.targets.wheel] in "
        "apps/minds/pyproject.toml -- the shared `**/testing.py` entry matches only that bare filename."
    )


def _wheel_paths_matching(wheel: Path, pattern: re.Pattern[str]) -> list[str]:
    """The paths inside ``wheel`` that ``pattern`` matches."""
    with zipfile.ZipFile(wheel) as zf:
        return [name for name in zf.namelist() if pattern.search(name)]


# Two network-bound installs into a fresh venv: a slow package fetch on a
# loaded runner overruns the default 10-second budget.
@pytest.mark.acceptance
@pytest.mark.timeout(90)
@pytest.mark.flaky
def test_imbue_common_testing_extra_installs_its_test_library(built_wheels: dict[str, Path], tmp_path: Path) -> None:
    """A downstream suite installing ``imbue-common[testing]`` from the wheel can import the test
    library the wheel ships, and installing the wheel alone pulls in no pytest.
    """
    wheel = built_wheels["imbue-common"]
    venv = tmp_path / "venv"
    # The test environment pins uv offline and frozen; a fresh venv has to fetch the extra's packages.
    env = {key: value for key, value in os.environ.items() if key not in ("UV_OFFLINE", "UV_FROZEN")}
    subprocess.run(["uv", "venv", "-q", str(venv)], check=True, capture_output=True, env=env)
    python = venv / "bin" / "python"

    subprocess.run(
        ["uv", "pip", "install", "-q", "--python", str(python), str(wheel)], check=True, capture_output=True, env=env
    )
    runtime_only = subprocess.run([str(python), "-c", "import pytest"], capture_output=True, text=True)
    assert runtime_only.returncode != 0, "the runtime install must not pull in pytest"

    subprocess.run(
        ["uv", "pip", "install", "-q", "--python", str(python), f"{wheel}[testing]"],
        check=True,
        capture_output=True,
        env=env,
    )
    test_library = [
        "imbue.imbue_common.pytest_utils",
        "imbue.imbue_common.ratchet_testing.common_ratchets",
        "imbue.imbue_common.ratchet_testing.core",
        "imbue.imbue_common.ratchet_testing.ratchets",
        "imbue.imbue_common.ratchet_testing.standard_ratchet_checks",
    ]
    subprocess.run([str(python), "-c", "import " + ", ".join(test_library)], check=True, capture_output=True)


def _uv_schema_argv() -> list[str]:
    """The uv command generate-types.mjs runs to dump the wire schema.

    Read out of the .mjs rather than restated here, so the test exercises the
    invocation the frontend build actually performs.
    """
    match = _UV_SCHEMA_ARGV_PATTERN.search(_GENERATE_TYPES_PATH.read_text())
    assert match is not None, f'no `execFileSync("uv", [...])` call found in {_GENERATE_TYPES_PATH}'
    argv = ["uv"]
    for token in (t.strip() for t in match.group("args").split(",")):
        if token == "schemaScript":
            argv.append(str(_GENERATE_UI_SCHEMA_PATH))
        else:
            assert token.startswith('"') and token.endswith('"'), (
                f"{_GENERATE_TYPES_PATH} passes a non-literal uv argument {token!r}; "
                "this test can only reconstruct string literals and `schemaScript`."
            )
            argv.append(token[1:-1])
    return argv


def test_ui_schema_generator_is_scoped_to_the_minds_package() -> None:
    """The schema dump must name the workspace package whose models it imports.

    The minds wheel's frontend hook runs this command from inside hatchling's
    isolated build environment, on checkouts nobody synced first (the
    launch-to-msg mac runner git-cleans before every build). The workspace root
    project does not depend on minds, so an unscoped `uv run` creates an
    environment without ``imbue.minds`` and the wheel build dies partway
    through on a ModuleNotFoundError.
    """
    argv = _uv_schema_argv()
    assert argv[:2] == ["uv", "run"], f"expected {_GENERATE_TYPES_PATH} to shell out to `uv run`, got {argv}"
    assert "python" in argv, f"expected {_GENERATE_TYPES_PATH} to run the generator under `python`, got {argv}"
    # `uv run` is trailing_var_arg: everything from the command word on is handed
    # to the command, so a --package sitting after `python` reaches the generator
    # script's own argv and leaves the run unscoped.
    uv_flags = argv[2 : argv.index("python")]
    assert any(uv_flags[i : i + 2] == ["--package", "minds"] for i in range(len(uv_flags))), (
        f"{_GENERATE_TYPES_PATH} must run the schema generator as `uv run --package minds`, got {argv}. "
        "Without the scope, uv resolves the workspace root project, which does not depend on minds, "
        "so imbue.minds is not importable in an unsynced checkout."
    )


def _parse_build_js_packages() -> set[str]:
    """Extract the WORKSPACE_PACKAGES object keys from scripts/build.js.

    The object literal looks like ``const WORKSPACE_PACKAGES = { 'name': 'path', ... };``
    -- we slice out that block and pull every quoted key.
    """
    text = (APP_ROOT / "scripts" / "build.js").read_text()
    match = re.search(r"const WORKSPACE_PACKAGES\s*=\s*\{(.*?)\};", text, re.DOTALL)
    assert match is not None, "Could not locate WORKSPACE_PACKAGES object in build.js"
    return set(re.findall(r"""['"]([^'"]+)['"]\s*:""", match.group(1)))


def _parse_env_setup_js_packages() -> set[str]:
    """Extract the WORKSPACE_PACKAGES array entries from electron/env-setup.js.

    The array literal looks like ``const WORKSPACE_PACKAGES = [ 'name', ... ];``.
    """
    text = (APP_ROOT / "electron" / "env-setup.js").read_text()
    match = re.search(r"const WORKSPACE_PACKAGES\s*=\s*\[(.*?)\];", text, re.DOTALL)
    assert match is not None, "Could not locate WORKSPACE_PACKAGES array in env-setup.js"
    return set(re.findall(r"""['"]([^'"]+)['"]""", match.group(1)))


def _parse_pyproject_packages() -> tuple[set[str], set[str]]:
    """Extract package names from electron/pyproject/pyproject.toml.

    Returns ``(dependency_names, source_names)`` -- the names listed under
    ``[project] dependencies`` (with version specifiers stripped) and the
    keys under ``[tool.uv.sources]``. Both must mirror WORKSPACE_PACKAGES.
    """
    text = (APP_ROOT / "electron" / "pyproject" / "pyproject.toml").read_text()

    deps_match = re.search(r"^dependencies\s*=\s*\[(.*?)\]", text, re.DOTALL | re.MULTILINE)
    assert deps_match is not None, "Could not locate [project] dependencies in pyproject.toml"
    # Strip PEP 508 version specifiers (>=, ==, etc.) to get the bare name.
    dependency_names = {re.split(r"[><=!~ ]", entry)[0] for entry in re.findall(r'"([^"]+)"', deps_match.group(1))}

    sources_match = re.search(r"^\[tool\.uv\.sources\]\n(.*?)(?=^\[|\Z)", text, re.DOTALL | re.MULTILINE)
    assert sources_match is not None, "Could not locate [tool.uv.sources] in pyproject.toml"
    source_names = set(re.findall(r"^([A-Za-z0-9_.-]+)\s*=", sources_match.group(1), re.MULTILINE))

    return dependency_names, source_names


def test_workspace_package_lists_are_consistent() -> None:
    """Bidirectional drift guard across every place the bundled-package list lives.

    The set of workspace packages shipped in the standalone app is hand-maintained
    in four files: this test, scripts/build.js, electron/env-setup.js, and
    electron/pyproject/pyproject.toml (both [project] dependencies and
    [tool.uv.sources]). They MUST all agree -- two production regressions
    (0.2.13, 0.2.25) were caused by this list drifting. Any package added to or
    removed from one file but not the others fails here, naming the offender.
    """
    expected = set(WORKSPACE_PACKAGES)
    dependency_names, source_names = _parse_pyproject_packages()
    actual_by_source = {
        "scripts/build.js": _parse_build_js_packages(),
        "electron/env-setup.js": _parse_env_setup_js_packages(),
        "electron/pyproject/pyproject.toml [project.dependencies]": dependency_names,
        "electron/pyproject/pyproject.toml [tool.uv.sources]": source_names,
    }
    mismatches = {
        source: sorted(found.symmetric_difference(expected))
        for source, found in actual_by_source.items()
        if found != expected
    }
    assert not mismatches, (
        "Bundled workspace-package lists have drifted out of sync. "
        f"build_test.py WORKSPACE_PACKAGES = {sorted(expected)}. "
        f"Differences (symmetric difference vs the test's list) by file: {mismatches}. "
        "Update every file so the package sets match exactly."
    )


_NODE_BINARY: Final[str | None] = shutil.which("node")

pytestmark = pytest.mark.skipif(
    _NODE_BINARY is None,
    reason="evaluating apps/minds/todesktop.js requires a node binary on PATH",
)


def _load_todesktop_config() -> dict:
    """Evaluate ``apps/minds/todesktop.js`` and return its exported config."""
    assert _NODE_BINARY is not None
    result = subprocess.run(
        [_NODE_BINARY, "-e", "console.log(JSON.stringify(require('./todesktop.js')))"],
        cwd=APP_ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(result.stdout)


def test_bundled_limactl_is_signed_with_virtualization_entitlement() -> None:
    """Guard: the ToDesktop entitlements plist must grant virtualization.

    limactl needs ``com.apple.security.virtualization`` to use Apple's
    Virtualization.framework. ToDesktop deep-signs every Mach-O under
    ``Contents/Resources`` with the app's ``mac.entitlements`` plist; if that
    plist omits the entitlement, the re-signed limactl cannot start Lima VMs
    (VZ exits instantly with empty errors) and agent creation fails.
    """
    todesktop = _load_todesktop_config()
    entitlements_rel = todesktop.get("mac", {}).get("entitlements")
    assert entitlements_rel, "todesktop.js must set mac.entitlements"
    entitlements = plistlib.loads((APP_ROOT / entitlements_rel).read_bytes())
    assert entitlements.get("com.apple.security.virtualization") is True, (
        f"{entitlements_rel} must grant com.apple.security.virtualization -- "
        "without it the bundled limactl cannot start Lima VMs."
    )


def test_todesktop_config_declares_no_signing_list() -> None:
    """Guard: ``mac.additionalBinariesToSign`` must stay absent.

    ToDesktop deep-signs every Mach-O under ``Contents/Resources`` with
    ``mac.entitlements`` whether or not it is listed.

    The list is not merely redundant. Every path in it must exist in the
    uploaded app-files tree or the builder's signing preflight fails, which
    is what forced ``appFiles`` to enumerate its exclusions instead of
    excluding ``resources/`` wholesale -- and that enumeration is what put a
    duplicate copy of the listed subtrees into ``app.asar``.
    """
    todesktop = _load_todesktop_config()
    additional = todesktop.get("mac", {}).get("additionalBinariesToSign")
    assert not additional, (
        "todesktop.js must not set mac.additionalBinariesToSign; ToDesktop signs "
        "Contents/Resources regardless, and each entry forces its subtree back "
        f"into the appFiles upload and thus into app.asar. Got {additional}."
    )


def test_todesktop_before_install_hook_is_not_wired() -> None:
    """Guard: ``todesktop:beforeInstall`` must stay out of package.json.

    ToDesktop runs that hook against ``app-wrapper/app/``, so whatever it
    downloads is folded into ``app.asar`` -- which nothing reads, since
    ``paths.getResourcesDir()`` resolves ``process.resourcesPath``. Worse, the
    hook runs on ToDesktop's x86_64 mac agent, so its copies are Intel
    binaries inside an arm64 app -- unreachable and unrunnable both.
    """
    scripts = json.loads((APP_ROOT / "package.json").read_text()).get("scripts", {})
    assert "todesktop:beforeInstall" not in scripts, (
        "package.json must not wire todesktop:beforeInstall -- its output lands in "
        "app.asar, is never read, and is built for the wrong architecture."
    )


def test_build_js_stages_every_runtime_binary() -> None:
    """Guard: build.js's main() must stage every binary the packaged app resolves
    under ``resources/``.

    ``build.js`` is the only stage whose output reaches the app: ToDesktop maps the
    uploaded ``resources/`` into ``Contents/Resources`` via ``extraResources``, which
    is what ``paths.getResourcesDir()`` reads.

    A binary that build.js does not stage therefore ships dead, and that happened
    twice while the staging list was written out by hand here: ``desync``, then the
    latchkey ``curl``. Both were fetched only by the ToDesktop ``beforeInstall``
    hook, whose output lands in ``app.asar`` where nothing reads it. Staging is now
    driven by the BINARIES table instead, and this guard keeps it that way.
    """
    text = (APP_ROOT / "scripts" / "build.js").read_text()
    match = re.search(r"async function main\(\) \{(.*?)\n\}\n", text, re.DOTALL)
    assert match is not None, "Could not locate main() in build.js"
    body = match.group(1)

    assert "for (const target of SHIPPED_TARGETS)" in body, (
        "build.js main() must stage binaries once per entry of download-binaries.js's "
        "SHIPPED_TARGETS. Staging only the build host's own architecture is what shipped "
        "a Linux AppImage full of arm64 Mach-O tools (issue #940)."
    )
    assert "downloadBinaries(targetDir, target)" in body, (
        "build.js main() must stage binaries via downloadBinaries(targetDir, target), which "
        "iterates download-binaries.js's BINARIES table. Naming individual downloaders "
        "here is what let desync -- and later the latchkey curl -- ship staged by "
        "nothing that reaches the app, landing in app.asar where nothing reads them."
    )
    assert "copySharedPayloadInto(targetDir)" in body, (
        "build.js must copy the shared payload (wheels, pyproject, latchkey) into every target "
        "tree; todesktop.js uploads only the target trees"
    )
    assert "assertStagedExecutablesMatchTarget(targetDir, target)" in body, (
        "build.js main() must check every staged target's executables against the "
        "target's format, so a downloader that fetched the wrong architecture fails the "
        "build instead of shipping."
    )


def test_todesktop_config_stages_every_shipped_target_for_its_platform() -> None:
    """Drift guard: each SHIPPED_TARGETS directory must be delivered to its platform.

    ToDesktop packages every platform from the one upload, choosing each
    target's resources from ``targetOverrides.<platform>.<arch>.extraResources``.
    A target staged by build.js but listed for no target ships nowhere; one
    listed for the wrong target ships tools that cannot run there.
    """
    config = _load_todesktop_config()
    shipped = _run_download_binaries_function("console.log(JSON.stringify(db.SHIPPED_TARGETS));")
    assert shipped.returncode == 0, shipped.stderr
    targets = json.loads(shipped.stdout)
    assert {target["platform"] for target in targets} == {"darwin", "linux"}

    lists_by_platform = {
        "darwin": config["targetOverrides"]["mac"]["arm64"]["extraResources"],
        "linux": config["targetOverrides"]["linux"]["x64"]["extraResources"],
    }
    assert "extraResources" not in config and "platformOverrides" not in config, (
        "a base or platform list beside the target lists is what ToDesktop shipped to Linux "
        "instead of the Linux tree; keep every entry under targetOverrides"
    )
    staged = _run_download_binaries_function(
        "console.log(JSON.stringify(db.SHIPPED_TARGETS.map((target) => db.stagedTargetPath(target))));"
    )
    assert staged.returncode == 0, staged.stderr
    staged_path_by_dir_name = dict(
        zip((target["dirName"] for target in targets), json.loads(staged.stdout), strict=True)
    )
    for target in targets:
        sources = [entry["from"] for entry in lists_by_platform[target["platform"]]]
        expected_source = staged_path_by_dir_name[target["dirName"]] + "/"
        assert expected_source in sources, (
            f"todesktop.js does not deliver {expected_source} to {target['platform']} builds; its list is {sources}"
        )
        for entry in lists_by_platform[target["platform"]]:
            assert entry["to"] == ".", (
                "every extraResources entry must land at the resources root, which is what "
                "electron/paths.js resolves against"
            )
        # Exactly the target's tree: build.js copies the shared payload into it,
        # so a second entry would be a directory build.js does not stage.
        assert len(lists_by_platform[target["platform"]]) == 1, (
            f"{target['platform']} builds list more than the target's own tree: {sources}"
        )


def test_todesktop_config_names_every_targets_source_the_same() -> None:
    """ToDesktop pairs the per-target lists by `to` plus source directory name.

    Its documentation requires corresponding entries to "use the same `to`
    value and source file or directory name"; the builds whose sources were
    named darwin-arm64/ and linux-x64/ produced Linux packages with wheels or
    nothing at all, and no tools. So every list's source must be a directory
    of the same name, differing only in its parent (ToDesktop's own example:
    dist/bin/<arch>/helper).
    """
    config = _load_todesktop_config()
    lists = [
        by_arch["extraResources"]
        for by_platform in config["targetOverrides"].values()
        for by_arch in by_platform.values()
    ]
    names_by_list = [{PurePosixPath(entry["from"].rstrip("/")).name for entry in entries} for entries in lists]
    assert all(names == names_by_list[0] for names in names_by_list), (
        f"every platform's extraResources sources must share their directory names; got {names_by_list}"
    )
    parents = {PurePosixPath(entry["from"].rstrip("/")).parent for entries in lists for entry in entries}
    assert len(parents) == len(lists), "each platform's source must live under its own target directory"


def test_todesktop_config_pins_the_linux_sandbox_probe() -> None:
    """Drift guard: the AppImage must keep Chromium's sandbox wherever it can run.

    ``linux.noSandbox: "probe"`` passes ``--no-sandbox`` only on hosts without
    unprivileged user namespaces (Ubuntu 24.04's AppArmor default). For AppImage
    targets ToDesktop honors it only under app-builder-lib 26.9.0 or later, so
    the pin and the probe travel together.
    """
    config = _load_todesktop_config()
    assert config["linux"]["noSandbox"] == "probe", (
        "todesktop.js linux.noSandbox must be 'probe': `true` drops Chromium's sandbox on "
        "every distro, and unset leaves Ubuntu 24.04 unable to start the AppImage"
    )
    pinned = config.get("appBuilderLibVersion")
    assert pinned is not None and re.fullmatch(r"\d+\.\d+\.\d+", pinned), (
        "todesktop.js must pin appBuilderLibVersion to an exact version; 'latest' would let "
        "the packager move under a release"
    )
    assert tuple(int(part) for part in pinned.split(".")) >= (26, 9, 0), (
        f"appBuilderLibVersion {pinned} predates the AppImage support for linux.noSandbox (26.9.0)"
    )
    assert config["linux"]["category"], "todesktop.js must set linux.category for the desktop entry"


def test_bundle_latchkey_uses_pnpm_deploy_against_lockfile() -> None:
    """Guard: bundleLatchkey() must use ``pnpm deploy --prod`` so the shipped
    latchkey tree is pinned by ``pnpm-lock.yaml``, not a fresh registry resolve.

    The previous implementation did ``npm install --no-package-lock`` into a
    scratch dir, which re-resolved every latchkey transitive from version
    ranges at build time. That floated the shipped ``playwright`` /
    ``playwright-core`` independently of dev/CI and already caused user-facing
    breakage (playwright-core 1.60 internals shipped against latchkey code
    expecting the pre-1.60 layout). If a future change reintroduces an
    install path that bypasses the lockfile, this guard fails.
    """
    text = (APP_ROOT / "scripts" / "build.js").read_text()
    match = re.search(r"function bundleLatchkey\(\) \{(.*?)\n\}\n", text, re.DOTALL)
    assert match is not None, "Could not locate bundleLatchkey() in build.js"
    body = match.group(1)

    assert "'pnpm'" in body and "'deploy'" in body and "'--prod'" in body, (
        "bundleLatchkey() must invoke `pnpm deploy --prod` so the shipped "
        "latchkey tree is lockfile-pinned. See "
        "/tmp/minds-build-js-pnpm-deploy-handoff.md for context."
    )
    forbidden = [
        ("npm install", "'install'"),
        ("--no-package-lock flag", "--no-package-lock"),
    ]
    for label, needle in forbidden:
        assert needle not in body, (
            f"bundleLatchkey() contains {label} ({needle!r}). That bypasses "
            "pnpm-lock.yaml and floats the shipped playwright independently "
            "of what dev/CI tested. Use `pnpm deploy --prod` instead."
        )


def test_bundle_latchkey_writes_the_integrity_manifest() -> None:
    """bundleLatchkey() must write the manifest the backend checks a failing bundle against."""
    text = (APP_ROOT / "scripts" / "build.js").read_text()
    match = re.search(r"function bundleLatchkey\(\) \{(.*?)\n\}\n", text, re.DOTALL)
    assert match is not None, "Could not locate bundleLatchkey() in build.js"
    assert "writeBundleManifest(destDir)" in match.group(1)


def _build_js_function_body(declaration: str) -> str:
    """The body of one top-level function of build.js, named by its declaration up to the opening brace."""
    text = (APP_ROOT / "scripts" / "build.js").read_text()
    match = re.search(re.escape(declaration) + r" \{(.*?)\n\}\n", text, re.DOTALL)
    assert match is not None, f"Could not locate `{declaration}` in build.js"
    return match.group(1)


def test_build_js_stages_the_doorway_where_the_shell_looks_for_it() -> None:
    """Guard: build.js must stage the doorway in the order and at the paths the packaged app needs.

    A doorway staged any other way ships dead with no error at build time: the shell
    (``electron/doorway-env.js``) names a doorway to the backend only when its files are
    where it looks, which ``test/unit/doorway-env.test.js`` pins on the shell's side.
    """
    main_body = _build_js_function_body("async function main()")
    main_positions = [main_body.find(call) for call in ("buildDoorway();", "bundleLatchkey();", "bundleDoorway();")]
    assert -1 not in main_positions and main_positions == sorted(main_positions), (
        "build.js main() must build the doorway, then bundle latchkey, which stages the doorway's "
        "JavaScript inside the bundle, then stage the doorway's launcher, which points into that bundle."
    )

    bundle_latchkey_body = _build_js_function_body("function bundleLatchkey()")
    staged_at = bundle_latchkey_body.find("stageDoorwayBesideLatchkey(destNodeModules)")
    manifest_written_at = bundle_latchkey_body.find("writeBundleManifest(destDir)")
    assert -1 < staged_at < manifest_written_at, (
        "bundleLatchkey() must stage the doorway before it writes the integrity manifest, or the "
        "backend's check of a failing bundle reports every file of the doorway as unexpected."
    )

    stage_doorway_body = _build_js_function_body("function stageDoorwayBesideLatchkey(latchkeyNodeModules)")
    dependencies_staged_at = stage_doorway_body.find("stageDoorwayOwnDependencies(DOORWAY_PROJECT_DIR, destDir)")
    smoke_tested_at = stage_doorway_body.find("spawnSync(process.execPath, [stagedMain]")
    assert -1 < dependencies_staged_at < smoke_tested_at, (
        "stageDoorwayBesideLatchkey() must stage the doorway's own dependencies before it starts the staged "
        "doorway, which imports them: the bundle around it holds latchkey and none of them."
    )

    bundle_doorway_body = _build_js_function_body("function bundleDoorway()")
    for staged_path in (
        "path.join(SHARED_RESOURCES_DIR, 'doorway')",
        "path.join(destDir, 'bin')",
        "path.join(destBinDir, 'doorway')",
        "path.join(destDir, 'machine-package')",
        "stageDoorwayMachineInstaller(installerBuildDir, destPackageDir)",
    ):
        assert staged_path in bundle_doorway_body, (
            f"bundleDoorway() no longer contains {staged_path}. The shell reads the launcher at "
            "<resources>/doorway/bin/doorway and the machine installer's manifest at "
            "<resources>/doorway/machine-package/manifest.json; move both sides together."
        )


def test_build_js_builds_the_doorways_installer_with_no_package() -> None:
    """Guard: the app ships the doorway's installer alone, so its build asks the doorway's for no package.

    A forward that finds a package beside the installer installs it on every pass, over whatever
    the machine runs, which would undo the machine's own update each time a released app connected.
    ``scripts/doorway-machine-installer.js`` refuses to stage a manifest that names one, which
    ``test/unit/doorway-machine-installer.test.js`` pins.
    """
    build_installer_body = _build_js_function_body("function buildDoorwayMachineInstaller(outputDir)")

    assert "['run', 'package', '--no-packages', '--output', outputDir]" in build_installer_body, (
        "buildDoorwayMachineInstaller() must run the doorway's package build with --no-packages."
    )


def test_build_js_builds_the_doorways_installer_outside_the_checkouts_package_directory() -> None:
    """Guard: building the app leaves ``libs/doorway/dist-package`` as it is.

    A run from source installs what that directory holds on a machine, and the doorway's package
    build removes the packages of the directory it writes to: an app build that wrote there would
    leave a developer's checkout with an installer and no package, whose machines then wait for a
    package from the apt repository.
    """
    build_js = (APP_ROOT / "scripts" / "build.js").read_text()
    bundle_doorway_body = _build_js_function_body("function bundleDoorway()")

    assert "dist-package'" not in build_js
    assert "buildDoorwayMachineInstaller(installerBuildDir)" in bundle_doorway_body
    assert "fs.mkdtempSync(path.join(os.tmpdir(), 'minds-doorway-installer-'))" in bundle_doorway_body


def _install_node_package(project_dir: Path, name: str, version: str, dependencies: Mapping[str, str]) -> None:
    """Install a stand-in package into ``project_dir`` as pnpm does: in its store, behind a link in ``node_modules``."""
    stored_dir = project_dir / "node_modules" / ".pnpm" / f"{name.replace('/', '+')}@{version}" / "node_modules" / name
    stored_dir.mkdir(parents=True)
    (stored_dir / "package.json").write_text(
        json.dumps({"name": name, "version": version, "dependencies": dict(dependencies)})
    )
    (stored_dir / "index.js").write_text("export {};\n")
    link = project_dir / "node_modules" / name
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(stored_dir, target_is_directory=True)


def _write_stand_in_doorway_project(project_dir: Path, pinned_version_by_name: Mapping[str, str]) -> None:
    project_dir.mkdir(parents=True)
    (project_dir / "package.json").write_text(
        json.dumps({"name": "stand-in-doorway", "version": "0.0.1", "dependencies": dict(pinned_version_by_name)})
    )


def _call_doorway_dependencies(
    function_name: str, project_dir: Path, target_dir: Path
) -> subprocess.CompletedProcess[str]:
    """Call one function of ``doorway-dependencies.js`` on a doorway project and a directory, and print what it returns."""
    assert _NODE_BINARY is not None
    return subprocess.run(
        [
            _NODE_BINARY,
            "-e",
            "console.log(JSON.stringify("
            "require(process.argv[1])[process.argv[2]](process.argv[3], process.argv[4]) ?? null));",
            str(_DOORWAY_DEPENDENCIES_PATH),
            function_name,
            str(project_dir),
            str(target_dir),
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_doorway_dependencies_are_staged_inside_the_staged_doorway_as_real_files(tmp_path: Path) -> None:
    """Every dependency of the doorway but the ones the bundle holds is copied out of pnpm's store into the staged doorway.

    The packaged app stages the doorway inside the latchkey bundle, which holds latchkey and the permission library
    latchkey depends on, and nothing else the doorway imports, so a dependency left out is a doorway that cannot load.
    """
    project_dir = tmp_path / "doorway"
    _write_stand_in_doorway_project(
        project_dir, {"latchkey": "3.0.0", "@imbue-ai/detent": "1.0.0", "@scope/first": "1.2.3", "second": "0.4.0"}
    )
    _install_node_package(project_dir, "latchkey", "3.0.0", {"unrelated": "^1.0.0"})
    _install_node_package(project_dir, "@imbue-ai/detent", "1.0.0", {"unrelated": "^1.0.0"})
    _install_node_package(project_dir, "@scope/first", "1.2.3", {"second": "^0.4.0"})
    _install_node_package(project_dir, "second", "0.4.0", {})
    staged_doorway_dir = tmp_path / "bundle" / "node_modules" / "stand-in-doorway"

    staged = _call_doorway_dependencies("stageDoorwayOwnDependencies", project_dir, staged_doorway_dir)

    assert staged.returncode == 0, staged.stderr
    assert json.loads(staged.stdout) == ["@scope/first@1.2.3", "second@0.4.0"]
    staged_node_modules = staged_doorway_dir / "node_modules"
    assert sorted(path.relative_to(staged_node_modules).as_posix() for path in staged_node_modules.rglob("*.js")) == [
        "@scope/first/index.js",
        "second/index.js",
    ]
    assert [path for path in staged_node_modules.rglob("*") if path.is_symlink()] == []
    assert json.loads((staged_node_modules / "@scope" / "first" / "package.json").read_text())["version"] == "1.2.3"


@pytest.mark.parametrize(
    ("installed_version", "installed_dependencies", "expected_refusal"),
    [
        pytest.param("0.5.0", {}, "pins second to 0.4.0", id="another-version-installed"),
        pytest.param("0.4.0", {"third": "^2.0.0"}, "depends on third", id="depends-on-a-package-not-named"),
        pytest.param(None, {}, "second is not installed", id="not-installed"),
    ],
)
def test_doorway_dependencies_that_would_stage_a_doorway_that_cannot_load_are_refused(
    tmp_path: Path,
    installed_version: str | None,
    installed_dependencies: Mapping[str, str],
    expected_refusal: str,
) -> None:
    project_dir = tmp_path / "doorway"
    _write_stand_in_doorway_project(project_dir, {"latchkey": "3.0.0", "second": "0.4.0"})
    if installed_version is not None:
        _install_node_package(project_dir, "second", installed_version, installed_dependencies)

    staged = _call_doorway_dependencies("stageDoorwayOwnDependencies", project_dir, tmp_path / "staged")

    assert staged.returncode != 0
    assert expected_refusal in staged.stderr
    assert not (tmp_path / "staged" / "node_modules" / "second").exists()


@pytest.mark.skipif(
    not (_DOORWAY_PROJECT_DIR / "node_modules").is_dir(),
    reason="staging the doorway's dependencies needs them installed (pnpm install in libs/doorway)",
)
def test_this_checkouts_doorway_dependencies_can_be_staged(tmp_path: Path) -> None:
    """Guard: a dependency ``libs/doorway`` names must be one the app's build can stage, or takes from the bundle.

    One with dependencies of its own that the doorway does not name fails the build of the app, and nothing before it.
    """
    staged = _call_doorway_dependencies("stageDoorwayOwnDependencies", _DOORWAY_PROJECT_DIR, tmp_path / "staged")

    assert staged.returncode == 0, staged.stderr


_STAND_IN_SHARED_PINS: Final[Mapping[str, str]] = {"latchkey": "3.0.0", "@imbue-ai/detent": "1.0.0"}


def _require_shared_dependencies_in_bundle(
    tmp_path: Path, bundled_version_by_name: Mapping[str, str]
) -> subprocess.CompletedProcess[str]:
    """Check a bundle that holds ``bundled_version_by_name`` for what a stand-in doorway takes from it."""
    project_dir = tmp_path / "doorway"
    _write_stand_in_doorway_project(project_dir, {**_STAND_IN_SHARED_PINS, "second": "0.4.0"})
    bundle_dir = tmp_path / "bundle"
    for name, version in bundled_version_by_name.items():
        _install_node_package(bundle_dir, name, version, {})
    return _call_doorway_dependencies("requireSharedDependenciesInBundle", project_dir, bundle_dir / "node_modules")


def test_a_bundle_that_holds_what_the_doorway_takes_from_it_at_the_pinned_versions_is_accepted(tmp_path: Path) -> None:
    checked = _require_shared_dependencies_in_bundle(tmp_path, _STAND_IN_SHARED_PINS)

    assert checked.returncode == 0, checked.stderr


@pytest.mark.parametrize(
    ("bundled_version_by_name", "expected_refusal"),
    [
        pytest.param(
            {"latchkey": "3.1.0", "@imbue-ai/detent": "1.0.0"},
            "built against latchkey 3.0.0 and the app bundles 3.1.0",
            id="another-latchkey-bundled",
        ),
        pytest.param(
            {"latchkey": "3.0.0", "@imbue-ai/detent": "1.1.0"},
            "built against @imbue-ai/detent 1.0.0 and the app bundles 1.1.0",
            id="another-permission-library-bundled",
        ),
        pytest.param(
            {"latchkey": "3.0.0"},
            "built against @imbue-ai/detent 1.0.0 and the app bundles none",
            id="permission-library-not-bundled",
        ),
    ],
)
def test_a_bundle_that_does_not_hold_what_the_doorway_takes_from_it_is_refused(
    tmp_path: Path, bundled_version_by_name: Mapping[str, str], expected_refusal: str
) -> None:
    """The staged doorway loads the bundle's copies, which it was tested against at the versions it pins."""
    checked = _require_shared_dependencies_in_bundle(tmp_path, bundled_version_by_name)

    assert checked.returncode != 0
    assert expected_refusal in checked.stderr


def test_bundle_manifest_round_trips_into_the_backend_integrity_check(tmp_path: Path) -> None:
    """The manifest bundle-manifest.js writes is the one the backend's integrity check reads."""
    bundle_dir = tmp_path / "latchkey"
    (bundle_dir / "bin").mkdir(parents=True)
    (bundle_dir / "bin" / "latchkey").write_text("#!/usr/bin/env bash\n")
    services_dir = bundle_dir / "node_modules" / "latchkey" / "dist" / "src" / "services"
    services_dir.mkdir(parents=True)
    (services_dir / "zoom.js").write_text("export const ZoomCredentials = {};\n")
    keyring_node = bundle_dir / "node_modules" / "@napi-rs" / "keyring-darwin-arm64" / "keyring.node"
    keyring_node.parent.mkdir(parents=True)
    # A little-endian arm64 Mach-O header: MH_CIGAM_64 then CPU_TYPE_ARM64.
    keyring_node.write_bytes(bytes.fromhex("cffaedfe0c000001") + b"unsigned")

    assert _NODE_BINARY is not None
    written = subprocess.run(
        [
            _NODE_BINARY,
            "-e",
            "console.log(require(process.argv[1]).writeBundleManifest(process.argv[2]));",
            str(_BUNDLE_MANIFEST_PATH),
            str(bundle_dir),
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert written.returncode == 0, written.stderr
    assert written.stdout.strip() == "3"

    integrity = check_latchkey_bundle_integrity(bundle_dir)
    assert integrity is not None
    assert integrity.manifest_file_count == 3
    assert (integrity.missing_paths, integrity.mismatched_paths, integrity.unexpected_paths) == ((), (), ())

    (services_dir / "zoom.js").write_text("export const SomethingElse = {};\n")
    keyring_node.write_bytes(bytes.fromhex("cffaedfe0c000001") + b"re-signed")
    drifted = check_latchkey_bundle_integrity(bundle_dir)
    assert drifted is not None
    assert drifted.mismatched_paths == ("node_modules/latchkey/dist/src/services/zoom.js",)


def test_pnpm_workspace_pins_cross_platform_architectures() -> None:
    """Guard: pnpm-workspace.yaml must list every target platform under
    ``supportedArchitectures`` so cross-platform native prebuilds
    (@napi-rs/keyring-*, playwright fsevents, ...) materialize in the
    ``pnpm deploy`` output regardless of the build host's OS/arch/libc.

    ToDesktop runs ``pnpm build`` once per release on a single host, so the
    bundle must contain prebuilds for every target. Without this block,
    pnpm (like npm) only installs prebuilds matching the build host and the
    shipped resources/latchkey/ would crash on user platforms different
    from the builder's. Every variant is already resolved in
    ``pnpm-lock.yaml``, so this only changes which resolved entries get
    materialized.
    """
    text = (APP_ROOT / "pnpm-workspace.yaml").read_text()
    assert "supportedArchitectures:" in text, (
        "pnpm-workspace.yaml must declare supportedArchitectures so "
        "scripts/build.js's `pnpm deploy` materializes cross-platform "
        "native prebuilds."
    )
    for platform_name in ("darwin", "linux", "win32"):
        assert platform_name in text, (
            f"pnpm-workspace.yaml supportedArchitectures.os must include "
            f"'{platform_name}' (the ToDesktop build targets it)."
        )
    for cpu in ("x64", "arm64"):
        assert cpu in text, f"pnpm-workspace.yaml supportedArchitectures.cpu must include '{cpu}'."


# Drift guards for scripts/git-manifest.json, the single source of truth for
# the pinned dugite-native git payload (design: specs/minds-managed-git/concise.md).
# Pure file-parsing tests: no network, no toolchain.

# The manifest targets and the per-target asset "label" segment
# (dugite-native-v<gitVersion>-<shortsha>-<label>.tar.gz) that each target's
# asset filename must carry. Mirrors the naming scheme dugite-native publishes.
_GIT_MANIFEST_ASSET_LABEL_BY_TARGET: Final[dict[str, str]] = {
    "darwin-arm64": "macOS-arm64",
    "darwin-x64": "macOS-x64",
    "linux-x64": "ubuntu-x64",
    "linux-arm64": "ubuntu-arm64",
    "win32-x64": "windows-x64",
}

# The subset of manifest targets that release verification and CI acceptance
# tests gate on. Non-shipped entries exist so dev machines and future platform
# bring-up get the managed download path for free (spec "Scope decisions").
_GIT_MANIFEST_SHIPPED_TARGETS: Final[frozenset[str]] = frozenset({"darwin-arm64", "linux-x64"})

_SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")


def _load_git_manifest() -> dict:
    """Load scripts/git-manifest.json (must be valid JSON)."""
    text = (APP_ROOT / "scripts" / "git-manifest.json").read_text()
    return json.loads(text)


def test_git_manifest_version_fields_are_consistent() -> None:
    """The manifest's version fields must be well-formed and mutually consistent.

    ``dugiteNativeTag`` is dugite-native's release tag (``v<git>-<build>``) and
    ``gitVersion`` is the bundled git version. The runtime and docs promise
    ``git --version`` reports exactly ``gitVersion`` on every platform, and the
    download URL is derived from ``dugiteNativeTag``; a tag that does not embed
    ``gitVersion`` would ship a git whose version silently disagrees with what
    the manifest claims. See specs/minds-managed-git/concise.md.
    """
    manifest = _load_git_manifest()

    dugite_native_tag = manifest["dugiteNativeTag"]
    git_version = manifest["gitVersion"]
    assert re.match(r"^v\d+\.\d+\.\d+-\d+$", dugite_native_tag), (
        f"git-manifest.json dugiteNativeTag {dugite_native_tag!r} must match "
        "the dugite-native release tag shape v<major>.<minor>.<patch>-<build>."
    )
    assert re.match(r"^\d+\.\d+\.\d+$", git_version), (
        f"git-manifest.json gitVersion {git_version!r} must be a bare semantic git version <major>.<minor>.<patch>."
    )
    assert dugite_native_tag.startswith(f"v{git_version}"), (
        f"git-manifest.json dugiteNativeTag {dugite_native_tag!r} must start with "
        f"'v{git_version}' so the pinned tag and the reported gitVersion agree."
    )


def test_git_manifest_target_set_is_exact() -> None:
    """The manifest must carry exactly the five expected target keys.

    download-binaries.js and the acceptance test key off these platform-arch
    strings. An unexpected extra key, or a missing one, means a target was added
    or renamed without updating the consumers. See specs/minds-managed-git/concise.md.
    """
    manifest = _load_git_manifest()
    assert set(manifest["targets"]) == set(_GIT_MANIFEST_ASSET_LABEL_BY_TARGET), (
        "git-manifest.json targets must be exactly "
        f"{sorted(_GIT_MANIFEST_ASSET_LABEL_BY_TARGET)}; got {sorted(manifest['targets'])}."
    )


def test_git_manifest_entries_are_well_formed() -> None:
    """Every manifest target entry must be well-formed and consistently named.

    Each entry needs a 64-hex ``sha256`` (SHA256-verified download is the whole
    provenance story -- no artifact mirroring), a boolean ``shipped`` flag, and
    an ``asset`` following dugite-native's naming scheme
    ``dugite-native-v<gitVersion>-<shortsha>-<label>.tar.gz`` where the
    ``<shortsha>`` (a dugite-native commit) is identical across all five assets
    of a single release and ``<label>`` is the expected per-target platform
    label. Asset names embed the short-SHA verbatim, so they cannot be templated
    from the version alone. See specs/minds-managed-git/concise.md.
    """
    manifest = _load_git_manifest()
    git_version = manifest["gitVersion"]
    asset_pattern = re.compile(rf"^dugite-native-v{re.escape(git_version)}-([0-9a-f]+)-([A-Za-z0-9-]+)\.tar\.gz$")

    short_shas: set[str] = set()
    for target_key, label in _GIT_MANIFEST_ASSET_LABEL_BY_TARGET.items():
        entry = manifest["targets"][target_key]

        sha256 = entry["sha256"]
        assert _SHA256_HEX.match(sha256), (
            f"git-manifest.json target {target_key} sha256 {sha256!r} must be 64 lowercase hex chars."
        )
        assert isinstance(entry["shipped"], bool), (
            f"git-manifest.json target {target_key} 'shipped' must be a JSON boolean, got {entry['shipped']!r}."
        )

        asset = entry["asset"]
        asset_match = asset_pattern.match(asset)
        assert asset_match is not None, (
            f"git-manifest.json target {target_key} asset {asset!r} must match "
            f"dugite-native-v{git_version}-<shortsha>-{label}.tar.gz."
        )
        short_shas.add(asset_match.group(1))
        assert asset_match.group(2) == label, (
            f"git-manifest.json target {target_key} asset {asset!r} must carry the "
            f"platform label {label!r}, got {asset_match.group(2)!r}."
        )

    assert len(short_shas) == 1, (
        "git-manifest.json asset names must all share one dugite-native commit "
        f"short-SHA (a single release), but found {sorted(short_shas)}."
    )


def test_git_manifest_sha256_values_are_distinct() -> None:
    """All five pinned SHA256 hashes must be distinct.

    The five assets are distinct per-platform tarballs, so identical hashes would
    mean a copy-paste error left one target pinned to another's bytes -- pinning
    defends against future substitution, not against pasting a wrong value in.
    See specs/minds-managed-git/concise.md.
    """
    manifest = _load_git_manifest()
    hashes = [entry["sha256"] for entry in manifest["targets"].values()]
    assert len(set(hashes)) == len(hashes), (
        "git-manifest.json has duplicate sha256 values across targets: "
        f"{sorted(hashes)}. Each per-platform asset must pin its own bytes."
    )


def test_git_manifest_shipped_targets_are_exact() -> None:
    """The set of ``shipped: true`` targets must be exactly the shipped platforms.

    ``shipped`` marks the targets that release verification and CI acceptance
    tests gate on (darwin-arm64 and linux-x64). Flipping a flag here without the
    corresponding CI/release work -- or forgetting to flip one when a platform is
    brought up -- is exactly the drift this guards. See specs/minds-managed-git/concise.md.
    """
    manifest = _load_git_manifest()
    shipped = {key for key, entry in manifest["targets"].items() if entry["shipped"]}
    assert shipped == set(_GIT_MANIFEST_SHIPPED_TARGETS), (
        f"git-manifest.json shipped:true targets must be exactly {sorted(_GIT_MANIFEST_SHIPPED_TARGETS)}; "
        f"got {sorted(shipped)}."
    )


def _parse_git_manifest_target_by_platform_arch() -> set[str]:
    """Extract the GIT_MANIFEST_TARGET_BY_PLATFORM_ARCH values from download-binaries.js.

    The object literal looks like
    ``const GIT_MANIFEST_TARGET_BY_PLATFORM_ARCH = { 'darwin/aarch64': 'darwin-arm64', ... };``
    -- we slice out that block and pull every quoted map value (the manifest
    target key on the right-hand side of each ``:``).
    """
    text = _DOWNLOAD_BINARIES_PATH.read_text()
    match = re.search(r"const GIT_MANIFEST_TARGET_BY_PLATFORM_ARCH\s*=\s*\{(.*?)\};", text, re.DOTALL)
    assert match is not None, "Could not locate GIT_MANIFEST_TARGET_BY_PLATFORM_ARCH object in download-binaries.js"
    return set(re.findall(r""":\s*['"]([^'"]+)['"]""", match.group(1)))


def test_download_binaries_git_map_agrees_with_manifest() -> None:
    """Drift guard: download-binaries.js's platform map must line up with the manifest.

    GIT_MANIFEST_TARGET_BY_PLATFORM_ARCH maps each ``(platform, arch)`` the
    downloader supports to a manifest target key. Every value it names must exist
    in the manifest (a typo'd key would hard-fail the build with "No dugite-native
    manifest entry"), and every shipped manifest target must be reachable through
    some mapping (otherwise a platform we claim to ship could never actually be
    downloaded). Windows deliberately stays on the MinGit path, so win32-x64 must
    NOT appear among the map's values. See specs/minds-managed-git/concise.md.
    """
    manifest = _load_git_manifest()
    manifest_targets = set(manifest["targets"])
    shipped = {key for key, entry in manifest["targets"].items() if entry["shipped"]}
    mapped_targets = _parse_git_manifest_target_by_platform_arch()

    unknown = mapped_targets - manifest_targets
    assert not unknown, (
        "download-binaries.js GIT_MANIFEST_TARGET_BY_PLATFORM_ARCH maps to target "
        f"keys absent from git-manifest.json: {sorted(unknown)}."
    )
    unreachable = shipped - mapped_targets
    assert not unreachable, (
        "download-binaries.js GIT_MANIFEST_TARGET_BY_PLATFORM_ARCH does not cover "
        f"these shipped manifest targets: {sorted(unreachable)}. Shipped targets "
        "must be reachable by the downloader."
    )
    assert "win32-x64" not in mapped_targets, (
        "download-binaries.js must NOT route win32-x64 through the dugite-native "
        "map -- Windows deliberately stays on the MinGit path (spec 'Windows "
        "bring-up' out of scope)."
    )


def test_ensure_binaries_derives_its_required_set_from_the_binaries_table() -> None:
    """Guard: the dev required-set must be derived, never restated.

    ensure-binaries.js used to hand-maintain a list of paths parallel to what
    download-binaries.js actually produces, and it drifted twice. The second time
    was lima, which download-binaries.js never provisioned at all: the path could
    never be satisfied, so every ``pnpm start`` re-ran the full downloader and
    re-fetched every binary. Deriving the set from BINARIES makes that unrepresentable.
    """
    text = (APP_ROOT / "scripts" / "ensure-binaries.js").read_text()
    assert "getProvisionedBinaries(" in text, (
        "ensure-binaries.js must derive its required set from "
        "getProvisionedBinaries() in download-binaries.js, so it can never require "
        "a path the downloader does not produce."
    )
    assert "usedInDev" in text, (
        "ensure-binaries.js must filter the provisioned set by BINARIES[].usedInDev, "
        "so dev does not download binaries it never resolves (e.g. uv, which dev "
        "deliberately takes from the developer's PATH)."
    )


def _backend_dev_branch() -> str:
    """The body of backend.js's ``if (paths.isDev())`` branch."""
    text = (APP_ROOT / "electron" / "backend.js").read_text()
    match = re.search(r"if \(paths\.isDev\(\)\) \{(.*?)\n      \} else \{", text, re.DOTALL)
    assert match is not None, "Could not locate the dev-mode branch in backend.js"
    return match.group(1)


def _backend_packaged_branch() -> str:
    """The body of the ``else`` branch that pairs with backend.js's ``if (paths.isDev())``."""
    text = (APP_ROOT / "electron" / "backend.js").read_text()
    match = re.search(r"\n      \} else \{\n(.*?)\n      \}\n", text, re.DOTALL)
    assert match is not None, "Could not locate the packaged-mode branch in backend.js"
    return match.group(1)


def test_both_uv_spawn_sites_shadow_install_name_tool() -> None:
    """Guard: every uv spawn must put the shim dir ahead of /usr/bin on PATH.

    uv execs a bare ``install_name_tool`` after fetching a managed CPython
    (astral-sh/uv#14893). Resolved from /usr/bin on a Mac without Xcode Command
    Line Tools, that is the xcselect stub, which raises the developer-tools
    installer.

    Both sites fetch: ``env-setup.js`` on first launch, and ``backend.js``
    whenever no matching interpreter is installed. Covering only one leaves the
    dialog reachable.

    backend.js is read one branch at a time: only its packaged branch ships to
    users, and a shim reaching the dev branch instead is the regression, not the
    fix.
    """
    spawn_sites = {
        "electron/env-setup.js": (APP_ROOT / "electron" / "env-setup.js").read_text(),
        "electron/backend.js's packaged-mode branch": _backend_packaged_branch(),
    }

    for label, text in spawn_sites.items():
        assert "getUvShimBinDir()" in text, (
            f"{label} spawns uv but does not put paths.getUvShimBinDir() on its "
            "PATH, so uv resolves install_name_tool from /usr/bin and a Mac without Xcode "
            "Command Line Tools gets the developer-tools installer dialog."
        )
        assert "process.platform === 'darwin'" in text, (
            f"{label} must gate the shim on darwin; the shim is provisioned only "
            "on macOS, so adding its directory elsewhere puts a nonexistent path on PATH."
        )


def test_dev_mode_puts_bundled_lima_on_path() -> None:
    """Guard: dev must resolve the pinned limactl, not the developer's own.

    ``mngr_lima`` resolves ``limactl`` via ``shutil.which``, and lima is pinned
    (see download-binaries.js) because 2.1.x's usernet forwarder wedges fresh ssh
    connections and hangs agent creation forever. ``check_lima_version`` only
    enforces a *minimum*, so a newer system lima passes and then hangs. Dev
    therefore has to prepend the bundled lima bin dir like packaged mode does.
    """
    assert "getLimaBinDir()" in _backend_dev_branch(), (
        "backend.js's dev branch must prepend paths.getLimaBinDir() to PATH so agent "
        "creation uses the pinned limactl; mngr_lima resolves it from PATH and only "
        "checks a minimum version, so a newer system lima silently hangs creation."
    )


def test_both_backend_branches_put_bundled_unison_ahead_on_path() -> None:
    """Guard: both backend modes put the bundled unison and unison-fsmonitor on PATH, ahead of the developer's own."""
    for label, branch, array_name in (
        ("dev-mode", _backend_dev_branch(), "devBinDirs"),
        ("packaged-mode", _backend_packaged_branch(), "bundledBinDirs"),
    ):
        bin_dirs = re.search(rf"const {array_name} = \[(.*?)\];", branch, re.DOTALL)
        assert bin_dirs is not None, f"Could not locate {array_name} in backend.js's {label} branch"
        assert re.search(rf"^\s+PATH: `\$\{{{array_name}\.join\(':'\)\}}:", branch, re.MULTILINE), (
            f"backend.js's {label} PATH must start with {array_name}, or a unison installed on the "
            "machine shadows the bundled one."
        )
        for getter in ("getUnisonBinDir()", "getUnisonFsmonitorBinDir()"):
            assert getter in bin_dirs.group(1), f"backend.js's {label} {array_name} must include paths.{getter}"


def _run_cache_harness(tmp_path: Path, concurrency: int) -> dict:
    """Exercise ensureCachedBinary under contention, with a stubbed download."""
    assert _NODE_BINARY is not None
    result = subprocess.run(
        [
            _NODE_BINARY,
            str(APP_ROOT / "test" / "binary_cache_harness.js"),
            str(tmp_path / "cache"),
            str(concurrency),
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=120,
    )
    return json.loads(result.stdout)


def test_binary_cache_survives_concurrent_provisioners(tmp_path: Path) -> None:
    """Parallel provisioners must converge on one complete entry.

    Many worktrees and many agents share one machine and one cache, so several
    processes routinely provision the same binary at the same moment. Each
    stages its download and renames it into place, so the losers of the race
    find a complete entry rather than clobbering a directory another process is
    already reading from -- and no caller ever observes a half-extracted one.
    """
    outcome = _run_cache_harness(tmp_path, concurrency=8)
    assert outcome["distinctEntriesFromRace"] == 1, (
        "concurrent provisioners must all resolve to the same cache entry; got "
        f"{outcome['distinctEntriesFromRace']} distinct paths"
    )
    assert outcome["racedContent"] == "v1", "the surviving entry must hold complete content"
    assert outcome["stagingLeftBehind"] == 0, (
        "staging directories must be cleaned up even when a provisioner loses the race, "
        "or the cache accumulates partial downloads forever"
    )


def test_binary_cache_provisions_a_bumped_version_without_disturbing_the_old(tmp_path: Path) -> None:
    """Bumping a pinned version must fetch the new one and leave the old alone.

    Cache entries are keyed by version, so a bump is a cache miss that fetches
    fresh rather than silently reusing the previous bytes. The old entry stays
    intact because checkouts still pinned to it -- other branches, other agents
    mid-run -- are reading from it through their symlinks.
    """
    outcome = _run_cache_harness(tmp_path, concurrency=8)
    assert outcome["bumpDownloadCount"] == 1, (
        "a version bump must be a cache miss that downloads exactly once; got "
        f"{outcome['bumpDownloadCount']} downloads"
    )
    assert outcome["bumpedContent"] == "v2", "the bumped entry must hold the new version's content"
    assert outcome["oldVersionStillIntact"], (
        "the previous version's entry must survive a bump -- other checkouts still "
        "symlink at it and would break mid-run"
    )


def test_binary_cache_repairs_an_entry_whose_files_were_pruned(tmp_path: Path) -> None:
    """A partially-pruned cache entry must be repaired, not wedge the cache.

    Cache cleaners delete files but leave directories, so an entry can survive
    with its completion marker gone. Such an entry can satisfy nothing, and
    renaming a fresh download onto it fails with ENOTEMPTY -- so without an
    explicit repair the failure is permanent and every later launch dies on it,
    with nothing pointing at the cache as the cause.
    """
    outcome = _run_cache_harness(tmp_path, concurrency=8)
    assert outcome["repairDownloadCount"] == 1, (
        f"a pruned entry must be re-provisioned exactly once; got {outcome['repairDownloadCount']} downloads"
    )
    assert outcome["repairedContent"] == "v2", "the repaired entry must hold complete content"


def _parse_binaries_table() -> dict[str, dict]:
    """Return download-binaries.js's BINARIES table, evaluated by node.

    Read from the module itself rather than regex-parsed, so the guards below
    assert against the table the scripts actually use.
    """
    assert _NODE_BINARY is not None
    result = subprocess.run(
        [
            _NODE_BINARY,
            "-e",
            "const {BINARIES} = require(process.argv[1]);"
            "console.log(JSON.stringify(Object.fromEntries(Object.entries(BINARIES).map("
            "([k, v]) => [k, {requiredPath: v.requiredPath, usedInDev: v.usedInDev,"
            "}]))))",
            str(_DOWNLOAD_BINARIES_PATH),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(result.stdout)


def _parse_binaries_table_names() -> set[str]:
    """Names of the binaries download-binaries.js provisions."""
    return set(_parse_binaries_table())


def test_binaries_required_paths_match_what_the_runtime_resolves() -> None:
    """Guard: each BINARIES entry's completion path must be the path the app runs.

    ``requiredPath`` is what decides an install is complete -- in the shared cache
    and in ``resources/``. If it names a file the app never resolves, a broken
    install passes the check; if it names the wrong one, a good install is
    re-fetched forever. Both are silent, so tie the table to electron/paths.js.
    """
    paths_text = (APP_ROOT / "electron" / "paths.js").read_text()
    resolved = {
        tuple(re.findall(r"'([^']+)'", components))
        for components in re.findall(r"path\.join\(getResourcesDir\(\),\s*([^)]+)\)", paths_text)
    }
    for name, entry in _parse_binaries_table().items():
        expected = (name, *entry["requiredPath"].split(os.sep))
        assert expected in resolved, (
            f"BINARIES.{name}.requiredPath is {entry['requiredPath']!r}, so the install is "
            f"considered complete at resources/{'/'.join(expected)} -- but electron/paths.js "
            f"resolves no such path. Bring the table and the runtime back in agreement."
        )


def test_ensure_binaries_replaces_anything_but_the_current_cache_entry() -> None:
    """Guard: resources/<name> is re-provisioned unless it resolves to the current entry.

    The pinned version is a path segment of the cache entry, so "resolves to the
    current entry" IS the version check. That one comparison covers a link to a
    superseded entry, a real directory staged by ``pnpm build``, and a checkout
    provisioned before the cache existed -- cases that otherwise need a
    per-payload version marker each. Losing it silently serves old bytes.
    """
    text = _ENSURE_BINARIES_PATH.read_text()
    assert "getCacheEntryPath" in text and "realpathSync(cacheEntry)" in text, (
        "ensure-binaries.js must compare resources/<name> against the CURRENT cache "
        "entry (which carries the pinned version in its path); without it a bumped "
        "version keeps serving the old payload."
    )


def test_curl_shims_pin_agrees_with_the_latchkey_gateway() -> None:
    """Drift guard: the two latchkey-curl-shims pins must name the same release.

    The curl router is fetched from two independent places -- minds bundles
    it for the desktop app (``download-binaries.js``) and the latchkey gateway
    installs it on the VPS (``mngr_latchkey.remote.provisioning``) -- and the pin is
    duplicated because the mngr wheel must not read files outside the ``imbue``
    package, so a shared manifest is not available across the two projects.
    Bumping one and not the other would leave a desktop client impersonating
    with a different curl than the gateway it talks to.
    """
    download_text = _DOWNLOAD_BINARIES_PATH.read_text()
    match = re.search(r"^const CURL_SHIMS_VERSION = '([^']+)';", download_text, re.MULTILINE)
    assert match is not None, "Could not find CURL_SHIMS_VERSION in download-binaries.js"
    assert match.group(1) == GATEWAY_CURL_SHIMS_VERSION, (
        f"download-binaries.js pins latchkey-curl-shims {match.group(1)} but "
        f"mngr_latchkey.remote.provisioning pins {GATEWAY_CURL_SHIMS_VERSION}; "
        "bump both together."
    )
    # Both sides also pin tarball checksums, and at least the Linux x86_64
    # tarball is pinned by both.
    desktop_sha256_by_triple = dict(
        re.findall(r"'latchkey-curl-shims-([\w-]+)\.tar\.gz':\s+'([0-9a-f]{64})'", download_text)
    )
    shared_triples = desktop_sha256_by_triple.keys() & GATEWAY_CURL_SHIMS_SHA256_BY_TRIPLE.keys()
    assert "x86_64-unknown-linux-musl" in shared_triples
    for triple in shared_triples:
        assert desktop_sha256_by_triple[triple] == GATEWAY_CURL_SHIMS_SHA256_BY_TRIPLE[triple], (
            f"download-binaries.js and mngr_latchkey.remote.provisioning pin different sha256s for {triple}"
        )


def test_unison_pin_agrees_with_the_mngr_pair_remote_install() -> None:
    """Drift guard: the desktop's Linux x86_64 unison and the one ``mngr pair`` installs on remotes are one asset."""
    download_text = _DOWNLOAD_BINARIES_PATH.read_text()
    match = re.search(r"^const UNISON_VERSION = '([^']+)';", download_text, re.MULTILINE)
    assert match is not None, "Could not find UNISON_VERSION in download-binaries.js"
    assert match.group(1) == REMOTE_UNISON_VERSION, (
        f"download-binaries.js pins unison {match.group(1)} but mngr_pair.remote pins {REMOTE_UNISON_VERSION}; "
        "bump both together."
    )
    desktop_sha256_by_asset = dict(re.findall(r"'(unison-[\w.-]+\.tar\.gz)':\s+'([0-9a-f]{64})'", download_text))
    linux_x86_64_asset = f"unison-{REMOTE_UNISON_VERSION}-ubuntu-22.04-x86_64-static.tar.gz"
    assert desktop_sha256_by_asset.get(linux_x86_64_asset) == REMOTE_UNISON_SHA256, (
        f"download-binaries.js and mngr_pair.remote pin different sha256s for {linux_x86_64_asset}"
    )


def test_linux_installer_pins_the_mngr_vps_gvisor_release() -> None:
    """Drift guard: the Linux installer's Pi mode must install the gVisor release the cloud hosts pin.

    ``install-linux.sh --raspberry-pi`` registers runsc the way ``mngr_vps.host_setup``
    does, but a shell script cannot import ``PINNED_GVISOR_RELEASE``, so the release is
    restated there. Bumping mngr_vps without the script would leave the Pi on an
    older runsc than every other Docker host mngr provisions.
    """
    script_text = _INSTALL_LINUX_PATH.read_text()
    match = re.search(r'^GVISOR_RELEASE="([^"]+)"', script_text, re.MULTILINE)
    assert match is not None, "Could not find GVISOR_RELEASE in install-linux.sh"
    assert match.group(1) == PINNED_GVISOR_RELEASE, (
        f"install-linux.sh pins gVisor {match.group(1)} but mngr_vps.host_setup pins "
        f"{PINNED_GVISOR_RELEASE}; bump both together."
    )


def _run_electron_sandbox_tool(
    checkout_app_dir: Path, restriction_file: Path, profile_dir: Path, subcommand: str
) -> subprocess.CompletedProcess[str]:
    """Run a copy of ``electron-sandbox.sh`` that sits in ``checkout_app_dir``, against stand-ins for the system's files."""
    scripts_dir = checkout_app_dir / "scripts"
    scripts_dir.mkdir(parents=True, exist_ok=True)
    tool = scripts_dir / _ELECTRON_SANDBOX_PATH.name
    shutil.copy2(_ELECTRON_SANDBOX_PATH, tool)
    return subprocess.run(
        ["bash", str(tool), subcommand],
        env={
            **os.environ,
            "IMBUE_STUDIO_USERNS_RESTRICTION_FILE": str(restriction_file),
            "IMBUE_STUDIO_APPARMOR_PROFILE_DIR": str(profile_dir),
        },
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def test_electron_sandbox_status_passes_only_once_the_checkouts_profile_is_installed(tmp_path: Path) -> None:
    app_dir = tmp_path / "checkout one" / "apps" / "minds"
    profile_dir = tmp_path / "apparmor.d"
    profile_dir.mkdir()
    restricted = tmp_path / "restricted"
    restricted.write_text("1\n")

    before = _run_electron_sandbox_tool(app_dir, restricted, profile_dir, "status")
    profile_path = Path(_run_electron_sandbox_tool(app_dir, restricted, profile_dir, "profile-path").stdout.strip())
    profile_text = _run_electron_sandbox_tool(app_dir, restricted, profile_dir, "profile-text").stdout
    profile_path.write_text(profile_text)
    after = _run_electron_sandbox_tool(app_dir, restricted, profile_dir, "status")
    # A profile left by an older copy of the script is not this one's: the installer installs it again.
    profile_path.write_text(profile_text.replace("userns,", ""))
    stale = _run_electron_sandbox_tool(app_dir, restricted, profile_dir, "status")

    assert before.returncode == 1
    # The refusal ends with the one command that installs the profile, which runs as printed: the tool's path,
    # with its space, is one word of it.
    assert shlex.split(before.stderr.splitlines()[-1]) == [
        str(app_dir / "scripts" / _ELECTRON_SANDBOX_PATH.name),
        "profile-text",
        "|",
        "sudo",
        "tee",
        str(profile_path),
        ">/dev/null",
        "&&",
        "sudo",
        "apparmor_parser",
        "-r",
        str(profile_path),
    ]
    assert profile_path.parent == profile_dir
    assert (after.returncode, after.stderr) == (0, "")
    assert stale.returncode == 1


def test_electron_sandbox_status_passes_where_the_system_denies_no_user_namespaces(tmp_path: Path) -> None:
    app_dir = tmp_path / "checkout" / "apps" / "minds"
    profile_dir = tmp_path / "apparmor.d"
    profile_dir.mkdir()
    unrestricted = tmp_path / "unrestricted"
    unrestricted.write_text("0\n")

    allowed = _run_electron_sandbox_tool(app_dir, unrestricted, profile_dir, "status")
    # A kernel with no such switch (Debian, Raspberry Pi OS) denies nothing either.
    absent = _run_electron_sandbox_tool(app_dir, tmp_path / "no-such-file", profile_dir, "status")

    assert (allowed.returncode, allowed.stderr) == (0, "")
    assert (absent.returncode, absent.stderr) == (0, "")


def test_electron_sandbox_profile_allows_user_namespaces_to_the_checkouts_electron_alone(tmp_path: Path) -> None:
    # A path with a space and with characters an AppArmor path pattern gives a meaning to.
    app_dir = tmp_path / "check out [2]" / "apps" / "minds"
    other_app_dir = tmp_path / "other" / "apps" / "minds"
    profile_dir = tmp_path / "apparmor.d"
    restricted = tmp_path / "restricted"
    restricted.write_text("1\n")

    profile_text = _run_electron_sandbox_tool(app_dir, restricted, profile_dir, "profile-text").stdout
    profile_path = _run_electron_sandbox_tool(app_dir, restricted, profile_dir, "profile-path").stdout.strip()
    other_profile_path = _run_electron_sandbox_tool(
        other_app_dir, restricted, profile_dir, "profile-path"
    ).stdout.strip()

    profile_line = next(line for line in profile_text.splitlines() if line.startswith("profile "))
    profile_name = Path(profile_path).name
    escaped_app_dir = str(app_dir).replace("[", "\\[").replace("]", "\\]")
    # The version in the binary's path is a pattern, so an Electron upgrade needs no new profile.
    assert profile_line == (
        f'profile {profile_name} "{escaped_app_dir}/node_modules/.pnpm/electron@*/node_modules/electron/dist/electron" '
        "flags=(unconfined) {"
    )
    assert "  userns," in profile_text.splitlines()
    assert re.fullmatch(r"imbue-studio-source-[A-Za-z0-9-]+-[0-9]+", profile_name)
    # Each checkout has a profile of its own.
    assert other_profile_path != profile_path


def test_electron_sandbox_profile_names_a_symlinked_checkout_by_its_real_path(tmp_path: Path) -> None:
    app_dir = tmp_path / "real" / "apps" / "minds"
    app_dir.mkdir(parents=True)
    linked_checkout = tmp_path / "linked"
    linked_checkout.symlink_to(tmp_path / "real")
    linked_app_dir = linked_checkout / "apps" / "minds"
    profile_dir = tmp_path / "apparmor.d"
    restricted = tmp_path / "restricted"
    restricted.write_text("1\n")

    linked_profile_text = _run_electron_sandbox_tool(linked_app_dir, restricted, profile_dir, "profile-text").stdout
    linked_profile_path = _run_electron_sandbox_tool(
        linked_app_dir, restricted, profile_dir, "profile-path"
    ).stdout.strip()
    profile_path = _run_electron_sandbox_tool(app_dir, restricted, profile_dir, "profile-path").stdout.strip()

    # AppArmor attaches a profile by the executable's resolved path, so one that named the symlink would never attach.
    assert f' "{app_dir}/node_modules/.pnpm/electron@*/node_modules/electron/dist/electron" ' in linked_profile_text
    assert linked_profile_path == profile_path


def test_the_launcher_and_the_installer_go_through_the_sandbox_tool() -> None:
    """Drift guard: the launcher refuses a launch that would abort, and the installer installs what the tool prints."""
    assert '"$script_dir/electron-sandbox.sh" status || exit 2' in _START_DESKTOP_PATH.read_text()
    installer_text = _INSTALL_LINUX_PATH.read_text()
    assert '"$ELECTRON_SANDBOX_TOOL" status' in installer_text
    assert '"$ELECTRON_SANDBOX_TOOL" profile-text > "$sandbox_profile_staged"' in installer_text


def test_verify_linux_artifacts_runs_every_linux_provisioned_binary() -> None:
    """Drift guard: the CI artifact check must exercise every binary the Linux target ships.

    ``verify-linux-artifacts.sh`` restates the Linux entries of ``BINARIES`` by hand
    (a shell script cannot read the table), so a binary added to the table would be
    format-checked at build time yet skipped by the check that runs the shipped
    artifacts.
    """
    script_text = _VERIFY_LINUX_ARTIFACTS_PATH.read_text()
    listed_paths = set(re.findall(r'^\s+"([^"|]+)\|', script_text, re.MULTILINE))
    assert listed_paths, "Could not find RUNNABLE_TOOLS entries in verify-linux-artifacts.sh"
    provisioned = _run_download_binaries_function(
        "const target = db.SHIPPED_TARGETS.find((entry) => entry.platform === 'linux');"
        "console.log(JSON.stringify(db.getProvisionedBinaries(target).map("
        "(name) => [name, db.BINARIES[name].requiredPath])));"
    )
    assert provisioned.returncode == 0, provisioned.stderr
    for name, required_path in json.loads(provisioned.stdout):
        assert f"{name}/{required_path}" in listed_paths, (
            f"BINARIES.{name} ships on Linux but verify-linux-artifacts.sh's RUNNABLE_TOOLS "
            f"never runs {name}/{required_path}; add it with the argument that makes it exit 0."
        )


def test_every_shipped_target_provisions_the_unison_folder_sync_runs() -> None:
    """Guard: folder sync's ``mngr pair`` needs unison and unison-fsmonitor in every shipped app."""
    provisioned = _run_download_binaries_function(
        "console.log(JSON.stringify(db.SHIPPED_TARGETS.map("
        "(target) => [`${target.platform}-${target.arch}`, db.getProvisionedBinaries(target)])));"
    )
    assert provisioned.returncode == 0, provisioned.stderr
    for target_name, binary_names in json.loads(provisioned.stdout):
        missing = {"unison", "unison-fsmonitor"} - set(binary_names)
        assert not missing, f"{target_name} ships without {sorted(missing)}, so folder sync cannot run there."


def _run_download_binaries_function(expression: str, *arguments: str) -> subprocess.CompletedProcess[str]:
    """Run one exported download-binaries.js function via ``node -e``.

    ``expression`` sees the module as ``db`` and the given arguments as
    ``process.argv[2..]`` (argv[1] is the module path).
    """
    assert _NODE_BINARY is not None
    return subprocess.run(
        [
            _NODE_BINARY,
            "-e",
            f"const db = require(process.argv[1]); {expression}",
            str(_DOWNLOAD_BINARIES_PATH),
            *arguments,
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )


def _estimate_todesktop_upload(app_root: Path, config: Mapping[str, object]) -> subprocess.CompletedProcess[str]:
    """Price ``config``'s upload from ``app_root`` through the estimator; stdout carries the JSON estimate."""
    return _run_download_binaries_function(
        "console.log(JSON.stringify(db.estimateToDesktopUploadBytes(process.argv[2], JSON.parse("
        + json.dumps(json.dumps(config))
        + "))));",
        str(app_root),
    )


def _make_fake_git_payload(payload_root: Path) -> None:
    """Lay out a miniature dugite-native-shaped payload with the real link shapes.

    ``libexec/git-core/git`` is an executable script that echoes its argv, so a
    converted shim can be executed and its dispatch observed directly.
    """
    git_core = payload_root / "libexec" / "git-core"
    git_core.mkdir(parents=True)
    (payload_root / "bin").mkdir()
    fake_git = git_core / "git"
    fake_git.write_text('#!/bin/sh\necho "git-multicall $@"\n')
    fake_git.chmod(0o755)
    fake_remote_http = git_core / "git-remote-http"
    fake_remote_http.write_text('#!/bin/sh\necho "remote-http $@"\n')
    fake_remote_http.chmod(0o755)
    (git_core / "git-fetch").symlink_to("git")
    (git_core / "git-status").symlink_to("git")
    (git_core / "git-remote-https").symlink_to("git-remote-http")


def test_convert_git_payload_symlinks_produces_working_symlink_free_shims(tmp_path: Path) -> None:
    """The shim conversion must leave zero symlinks and preserve dispatch behavior.

    ToDesktop's app-source zip follows symlinks, so the 142 dugite-native
    ``libexec/git-core`` links to the multicall git binary would be zipped as
    ~480MB of copies (the 2026-07 launch-to-msg 701MB upload failure). The
    conversion replaces each link with an sh shim; this test runs the real
    exported function on a miniature payload and then executes the shims:
    a dashed builtin must dispatch as ``git <subcommand>`` and a remote
    helper must exec its sibling helper unchanged.
    """
    payload_root = tmp_path / "git"
    _make_fake_git_payload(payload_root)

    result = _run_download_binaries_function(
        "console.log(db.convertGitPayloadSymlinksToShims(process.argv[2]));", str(payload_root)
    )
    assert result.returncode == 0, f"conversion failed:\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    assert result.stdout.strip() == "3", f"expected 3 converted symlinks, got {result.stdout.strip()!r}"
    assert [entry for entry in payload_root.rglob("*") if entry.is_symlink()] == []

    git_core = payload_root / "libexec" / "git-core"
    for shim_name in ("git-fetch", "git-status", "git-remote-https"):
        shim_path = git_core / shim_name
        assert shim_path.read_text().startswith("#!/bin/sh"), f"{shim_name} is not an sh shim"
        assert os.access(shim_path, os.X_OK), f"{shim_name} lost its executable bit"

    fetch_output = subprocess.run(
        [str(git_core / "git-fetch"), "origin", "main"], capture_output=True, text=True, timeout=30
    )
    assert fetch_output.returncode == 0 and fetch_output.stdout.strip() == "git-multicall fetch origin main", (
        f"dashed builtin shim dispatched wrong: stdout={fetch_output.stdout!r} stderr={fetch_output.stderr!r}"
    )
    helper_output = subprocess.run(
        [str(git_core / "git-remote-https"), "origin", "https://example.invalid/repo.git"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert (
        helper_output.returncode == 0
        and helper_output.stdout.strip() == "remote-http origin https://example.invalid/repo.git"
    ), f"remote helper shim dispatched wrong: stdout={helper_output.stdout!r} stderr={helper_output.stderr!r}"


def test_convert_git_payload_symlinks_rejects_links_escaping_the_payload(tmp_path: Path) -> None:
    """A payload symlink pointing outside the payload must abort the conversion.

    Such a link means the upstream payload layout changed (or the archive is
    malicious); silently shimming it would bake an absolute path to a
    build-machine file into the shipped app.
    """
    payload_root = tmp_path / "git"
    _make_fake_git_payload(payload_root)
    outside_file = tmp_path / "outside-the-payload"
    outside_file.write_text("not payload content\n")
    (payload_root / "libexec" / "git-core" / "git-escape").symlink_to(outside_file)

    result = _run_download_binaries_function(
        "db.convertGitPayloadSymlinksToShims(process.argv[2]);", str(payload_root)
    )
    assert result.returncode != 0, "conversion must fail on a payload-escaping symlink"
    assert "escapes the payload" in result.stderr


def test_install_name_tool_shim_delegates_rather_than_faking_success(tmp_path: Path) -> None:
    """The generated shim must exec the real tool, and fail when there is none.

    uv execs a bare ``install_name_tool`` after fetching a managed CPython
    (astral-sh/uv#14893), and backend.js hands the shim's directory to the minds
    Python process and everything it spawns -- so the shim stands in for the tool
    for every descendant, not just uv. This runs the real table entry and then
    the shim it writes, because the properties that matter are all invisible to
    reading the generator: the executable bit, valid ``sh``, argv forwarded
    verbatim, and the real tool's exit status propagated rather than swallowed by
    a faked success.
    """
    written = _run_download_binaries_function(
        "db.BINARIES['uv-shims'].download(process.argv[2], {platform: 'darwin'});", str(tmp_path)
    )
    assert written.returncode == 0, f"writing the shim failed:\nstderr:\n{written.stderr}"

    shim = tmp_path / "uv-shims" / "install_name_tool"
    assert os.access(shim, os.X_OK), "the shim must be executable; uv reaches it by a PATH lookup"
    syntax = subprocess.run(["sh", "-n", str(shim)], capture_output=True, text=True, timeout=30)
    assert syntax.returncode == 0, f"the shim is not valid sh: {syntax.stderr}"

    developer_dir = tmp_path / "developer"
    toolchain_bin = developer_dir / "Toolchains" / "XcodeDefault.xctoolchain" / "usr" / "bin"
    toolchain_bin.mkdir(parents=True)
    real_tool = toolchain_bin / "install_name_tool"
    real_tool.write_text('#!/bin/sh\necho "real $@"\nexit 42\n')
    real_tool.chmod(0o755)

    arguments = ["-id", "@rpath/libpython3.12.dylib", str(tmp_path / "absent.dylib")]
    delegated = subprocess.run(
        [str(shim), *arguments],
        env={**os.environ, "DEVELOPER_DIR": str(developer_dir)},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert delegated.stdout.strip() == f"real {' '.join(arguments)}", (
        "the shim must exec the toolchain's install_name_tool with argv unchanged, or uv's "
        f"libpython patching silently stops happening on machines that can do it; got {delegated.stdout!r}"
    )
    assert delegated.returncode == 42, (
        f"the shim must exec the real tool, so the real tool's exit status is the shim's; got {delegated.returncode}"
    )

    absent_developer_dir = tmp_path / "no-developer"
    absent_developer_dir.mkdir()
    unresolved = subprocess.run(
        [str(shim), *arguments],
        env={**os.environ, "DEVELOPER_DIR": str(absent_developer_dir)},
        capture_output=True,
        text=True,
        timeout=30,
    )
    # Only discriminating where no Command Line Tools are installed, which the
    # shim probes at a fixed absolute path: a Mac that has them delegates here,
    # and the real tool rejects a nonexistent target nonzero too. Asserting on
    # the shim's own stderr message instead would fail on exactly those Macs.
    assert unresolved.returncode != 0, (
        "the shim must not fake success. uv reports a nonzero exit as a non-fatal warning, "
        "where a faked one would leave any descendant that truly needed the tool with a "
        "silently wrong artifact."
    )


def test_measure_tree_as_archived_prices_symlinks_at_target_size(tmp_path: Path) -> None:
    """measureTreeAsArchived must model a symlink-following archiver.

    A symlink contributes its target's full size to the archived total (that
    is exactly what ToDesktop's zip does), while the real total only carries
    the link entry itself -- the difference is the inflation the build guard
    alarms on.
    """
    tree_root = tmp_path / "tree"
    tree_root.mkdir()
    payload_file = tree_root / "payload.bin"
    payload_file.write_bytes(b"x" * 10_000)
    (tree_root / "link-one").symlink_to("payload.bin")
    (tree_root / "link-two").symlink_to("payload.bin")

    result = _run_download_binaries_function(
        "console.log(JSON.stringify(db.measureTreeAsArchived(process.argv[2])));", str(tree_root)
    )
    assert result.returncode == 0, f"measureTreeAsArchived failed:\nstderr:\n{result.stderr}"
    measurement = json.loads(result.stdout)
    assert measurement["symlinkCount"] == 2
    assert measurement["archivedBytes"] == 30_000, "each symlink must count at its target's 10KB"
    assert measurement["realBytes"] < 11_000, "the real total must not include materialized symlink copies"


def test_assert_tree_fits_upload_budget_fails_on_symlink_inflation(tmp_path: Path) -> None:
    """The payload guard must fail a tree whose symlinks would materialize past the threshold.

    ToDesktop prices symlinks harmlessly, but downstream symlink-dereferencing
    copiers (electron-builder's extraResources copy into the final app) would
    materialize a full copy per link. Uses a sparse 100MB target (instant to
    create) with two symlinks: 200MB of materialization against a 100MB real
    payload must fail even far below the upload limit; a symlink-free tree of
    the same size must pass.
    """
    tree_root = tmp_path / "tree"
    tree_root.mkdir()
    sparse_target = tree_root / "big.bin"
    sparse_target.touch()
    os.truncate(sparse_target, 100 * 1024 * 1024)
    (tree_root / "copy-one").symlink_to("big.bin")
    (tree_root / "copy-two").symlink_to("big.bin")

    guard_expression = (
        "db.assertTreeFitsUploadBudget(process.argv[2], { uploadSizeLimitMb: 600, label: 'resources/' });"
    )
    inflated = _run_download_binaries_function(guard_expression, str(tree_root))
    assert inflated.returncode != 0, "the guard must fail on 200MB of symlink materialization"
    assert "materialize" in inflated.stderr and "shims" in inflated.stderr

    (tree_root / "copy-one").unlink()
    (tree_root / "copy-two").unlink()
    symlink_free = _run_download_binaries_function(guard_expression, str(tree_root))
    assert symlink_free.returncode == 0, f"symlink-free tree must pass the guard:\nstderr:\n{symlink_free.stderr}"


def test_build_pipeline_keeps_payload_shim_and_budget_guards() -> None:
    """Drift guard: the shim conversion and upload-budget guard must stay wired in.

    ``downloadGit`` must convert payload symlinks to shims, and ``build.js``
        must run the upload-budget assertion so a symlink regression fails the local
        build instead of the ToDesktop upload.
    """
    download_binaries_text = _DOWNLOAD_BINARIES_PATH.read_text()
    assert "convertGitPayloadSymlinksToShims(gitDir)" in download_binaries_text, (
        "downloadGit must call convertGitPayloadSymlinksToShims on the payload"
    )
    build_text = (APP_ROOT / "scripts" / "build.js").read_text()
    assert "assertUploadFitsToDesktopLimit(ROOT" in build_text, (
        "build.js must estimate the WHOLE ToDesktop app-source upload (appFiles + "
        "extraResources) against uploadSizeLimit -- a resources/-only check passed at "
        "371MB while the real upload was 701MB (2026-07 launch-to-msg failures)"
    )
    assert "assertTreeFitsUploadBudget(RESOURCES_DIR" in build_text, (
        "build.js must keep the payload symlink-inflation guard so downstream "
        "symlink-dereferencing copiers cannot balloon the final app"
    )


def test_estimate_todesktop_upload_mirrors_cli_composition(tmp_path: Path) -> None:
    """The upload estimator must reproduce @todesktop/cli's selection rules.

    App files drop node_modules/.git at any depth, .gitignore files, symlinks,
    and appFiles-excluded prefixes; extraResources are priced whole (lstat) on
    top, even when the same directory is excluded from app files. These are
    exactly the semantics that made resources/ upload twice (701MB, 2026-07),
    so the estimator asserting them is what keeps the build-time guard honest.
    """
    app_root = tmp_path / "app"
    (app_root / "electron").mkdir(parents=True)
    (app_root / "electron" / "main.js").write_bytes(b"m" * 1_000)
    (app_root / "node_modules" / "dep").mkdir(parents=True)
    (app_root / "node_modules" / "dep" / "big.js").write_bytes(b"n" * 50_000)
    (app_root / "nested").mkdir()
    (app_root / "nested" / "node_modules").mkdir()
    (app_root / "nested" / "node_modules" / "inner.js").write_bytes(b"n" * 40_000)
    (app_root / ".gitignore").write_bytes(b"resources/\n")
    (app_root / "electron" / "main-link.js").symlink_to("main.js")
    resources_dir = app_root / "resources"
    (resources_dir / "latchkey" / "node_modules").mkdir(parents=True)
    (resources_dir / "latchkey" / "node_modules" / "dep.js").write_bytes(b"r" * 30_000)
    (resources_dir / "payload.bin").write_bytes(b"r" * 20_000)
    icon = app_root / "icon.png"
    icon.write_bytes(b"i" * 500)

    config = {
        "appFiles": ["**", "!resources/**"],
        "extraResources": [{"from": "resources/", "to": "."}],
        "icon": "./icon.png",
        "uploadSizeLimit": 600,
    }
    result = _estimate_todesktop_upload(app_root, config)
    assert result.returncode == 0, f"estimator failed:\nstderr:\n{result.stderr}"
    estimate = json.loads(result.stdout)
    # App files: electron/main.js (1000) plus icon.png (500) -- the icon
    # matches '**' AND uploads again to icons/, mirroring the real CLI.
    # node_modules at both depths, the symlink, the .gitignore file, and
    # resources/** are all out.
    assert estimate["appFilesBytes"] == 1_500
    # Extra: the whole resources tree INCLUDING its nested node_modules
    # (30000 + 20000) plus the 500-byte icon again.
    assert estimate["extraBytes"] == 50_500
    assert estimate["totalBytes"] == 52_000


def test_estimate_todesktop_upload_prices_every_list(tmp_path: Path) -> None:
    """One upload serves every platform, so the base, platform, and target lists are all charged.

    Each list's entries go to their own archive directory, so a source two lists
    name is uploaded twice and is priced twice. Skipping an override would pass
    builds that do not fit.
    """
    app_root = tmp_path / "app"
    (app_root / "resources" / "shared").mkdir(parents=True)
    (app_root / "resources" / "shared" / "wheel.whl").write_bytes(b"s" * 10_000)
    (app_root / "resources" / "darwin-arm64").mkdir()
    (app_root / "resources" / "darwin-arm64" / "uv").write_bytes(b"d" * 3_000)
    (app_root / "resources" / "linux-x64").mkdir()
    (app_root / "resources" / "linux-x64" / "uv").write_bytes(b"l" * 5_000)
    (app_root / "main.js").write_bytes(b"m" * 100)

    config = {
        "appFiles": ["**", "!resources/**"],
        "extraResources": [{"from": "resources/shared/", "to": "."}, {"from": "resources/darwin-arm64/", "to": "."}],
        "platformOverrides": {
            "linux": {
                "extraResources": [
                    {"from": "resources/shared/", "to": "."},
                ]
            }
        },
        "targetOverrides": {"linux": {"x64": {"extraResources": [{"from": "resources/linux-x64/", "to": "."}]}}},
        "uploadSizeLimit": 600,
    }
    result = _estimate_todesktop_upload(app_root, config)
    assert result.returncode == 0, f"estimator failed:\nstderr:\n{result.stderr}"
    estimate = json.loads(result.stdout)
    assert estimate["appFilesBytes"] == 100
    assert estimate["extraBytes"] == 10_000 + 3_000 + 10_000 + 5_000
    assert estimate["totalBytes"] == 28_100


def test_estimate_todesktop_upload_rejects_unsupported_globs(tmp_path: Path) -> None:
    """Unsupported appFiles shapes must throw rather than silently mis-estimate.

    The estimator only models the glob shapes this repo uses ('**' and
    '!<dir>/**'); anything fancier must fail loudly so the guard is extended
    together with todesktop.js instead of drifting from the real zip.
    """
    app_root = tmp_path / "app"
    app_root.mkdir()
    (app_root / "main.js").write_bytes(b"m")
    config = {"appFiles": ["dist/**"], "uploadSizeLimit": 600}
    result = _estimate_todesktop_upload(app_root, config)
    assert result.returncode != 0
    assert "only understands" in result.stderr


def test_assert_upload_fits_todesktop_limit_enforces_the_limit(tmp_path: Path) -> None:
    """The whole-upload guard must fail past uploadSizeLimit and pass under it.

    Uses a sparse file so a >limit tree is instant to create. The passing case
    re-runs with a limit above the tree size.
    """
    app_root = tmp_path / "app"
    app_root.mkdir()
    (app_root / "main.js").write_bytes(b"m" * 1_000)
    sparse = app_root / "huge.bin"
    sparse.touch()
    os.truncate(sparse, 700 * 1_000_000)

    def run_with_limit(limit_mb: int) -> subprocess.CompletedProcess[str]:
        config = {"uploadSizeLimit": limit_mb}
        return _run_download_binaries_function(
            "db.assertUploadFitsToDesktopLimit(process.argv[2], JSON.parse(" + json.dumps(json.dumps(config)) + "));",
            str(app_root),
        )

    over = run_with_limit(600)
    assert over.returncode != 0, "700MB of app files must fail a 600MB limit"
    assert "uploadSizeLimit" in over.stderr
    under = run_with_limit(800)
    assert under.returncode == 0, f"700MB of app files must pass an 800MB limit:\nstderr:\n{under.stderr}"


def test_todesktop_config_excludes_resources_from_app_files() -> None:
    """Drift guard: resources/ must reach the app only through extraResources.

    ``extraResources`` uploads the tree whole regardless of the appFiles
    globs, and it is the only channel that fills ``Contents/Resources`` --
    what ``paths.getResourcesDir()`` reads. Anything appFiles also matches is
    packed into ``app.asar``, where nothing reads it -- and it is charged to
    the upload twice, which is what breached ``uploadSizeLimit`` in 2026-07.
    """
    config = _load_todesktop_config()
    app_files = config.get("appFiles")
    assert app_files is not None and "**" in app_files, "todesktop.js appFiles must include '**' for the app code"
    exclusions = [glob for glob in app_files if glob.startswith("!")]
    assert "!resources/**" in exclusions, (
        "todesktop.js appFiles must exclude resources/ wholesale; extraResources already "
        f"delivers it, and anything left in appFiles ships a dead copy in app.asar. Got {exclusions}."
    )
    listed = _run_download_binaries_function(
        "console.log(JSON.stringify(db.extraFileEntries(require(process.argv[2]))));",
        str(APP_ROOT / "todesktop.js"),
    )
    assert listed.returncode == 0, listed.stderr
    extra_resource_sources = [entry["from"] for entry in json.loads(listed.stdout)]
    assert extra_resource_sources, (
        "todesktop.js must keep uploading resources/ via extraResources; it is the only "
        "channel that reaches the packaged resources dir, so excluding it from appFiles "
        "without these entries would ship an app with no bundled binaries at all"
    )
    for source in extra_resource_sources:
        assert source.startswith("resources/"), (
            f"extraResources source {source!r} lives outside resources/, where appFiles would "
            "upload it a second time into app.asar"
        )


def test_macos_icon_package_declares_a_flat_material() -> None:
    """Guard: ``mac.icon`` must be an Icon Composer package that turns glass off.

    macOS 26 reads a legacy ``.icns`` as artwork to light -- it separates the
    cream figure from the brown plate and applies the Liquid Glass material,
    which puts a bevel, a specular rim and a top-to-bottom shade on a tile the
    brand draws flat. Pointing ``mac.icon`` at a ``.icon`` package is what
    states the material instead of leaving it to be guessed. The gloss is only
    visible in a packaged build on macOS 26.
    """
    todesktop = _load_todesktop_config()
    icon_rel = todesktop.get("mac", {}).get("icon")
    assert icon_rel and icon_rel.endswith(".icon"), (
        "todesktop.js must point mac.icon at an Icon Composer .icon package; "
        f"got {icon_rel!r}. A .icns or .png there is auto-glassed by macOS 26."
    )
    icon_dir = APP_ROOT / icon_rel
    assert icon_dir.is_dir(), f"{icon_rel} must be a directory (a .icon is a package)"

    manifest = json.loads((icon_dir / "icon.json").read_text())
    # figure.png is the figure alone on transparency, so the plate the brand draws
    # lives only in this key, and Icon Composer's own default for it is a gradient.
    fill = manifest.get("fill", {})
    assert "solid" in fill, f"icon.json must paint the plate with a solid fill; its fill declares {sorted(fill)}"
    space, _, channels = fill["solid"].partition(":")
    assert space in ("srgb", "extended-srgb"), f"unexpected colour space in icon.json's fill: {fill['solid']!r}"
    red, green, blue, alpha = (float(channel) for channel in channels.split(","))
    plate = "#" + "".join(f"{round(channel * 255):02x}" for channel in (red, green, blue))
    master = re.search(
        r'<rect[^>]+fill="(#[0-9a-fA-F]{6})"', (APP_ROOT / "electron" / "assets" / "icon.svg").read_text()
    )
    assert master is not None, "icon.svg must paint its tile with a hex <rect> fill for this guard to read"
    assert (plate, alpha) == (master.group(1).lower(), 1.0), (
        f"icon.json fills the plate with {plate} at alpha {alpha}; icon.svg draws the tile {master.group(1)}, opaque"
    )

    groups = manifest["groups"]
    assert groups, "icon.json must declare at least one layer group"
    for group in groups:
        assert group.get("specular") is False, "specular must be off or the figure gets a highlight"
        assert group.get("shadow", {}).get("kind") == "none", "the figure must not cast a shadow onto the plate"
        assert group.get("translucency", {}).get("enabled") is False, "the figure must not be translucent"
        layers = group.get("layers", [])
        assert layers, f"group {group.get('name')!r} must carry a layer, or the package draws a bare plate"
        for layer in layers:
            name = layer.get("image-name")
            assert name, f"every layer must name its artwork; group {group.get('name')!r} has one that does not"
            assert layer.get("glass") is False, f"every layer must set glass: false; {name} does not"
            asset = icon_dir / "Assets" / name
            assert asset.is_file(), f"icon.json references a missing asset: {asset}"
