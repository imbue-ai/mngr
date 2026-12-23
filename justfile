help:
    @just --list

[group("mngr build")]
build target:
  @if [ -d "apps/{{target}}" ]; then \
    uvx --from build pyproject-build --installer=uv --outdir=dist --wheel apps/{{target}}; \
  elif [ -d "libs/{{target}}" ]; then \
    uvx --from build pyproject-build --installer=uv --outdir=dist --wheel libs/{{target}}; \
  else \
    echo "Error: Target '{{target}}' not found in apps/ or libs/"; \
    exit 1; \
  fi

# Xdist parallelism args for local dev recipes. Kept out of pyproject addopts
# so they don't leak into offload sandboxes (which run `-p no:xdist`).
_parallel := "-n 4 --dist=worksteal --max-worker-restart=0"
# Default mark filter for local unit + integration recipes. Kept out of
# pyproject addopts because it would collide with offload-modal-acceptance
# (which runs the opposite filter). A later -m on CLI overrides this.
_skip_acceptance_and_release := "-m 'not acceptance and not release and not minds_deployment and not minds_services and not minds_snapshot_resume and not smoke'"

# Coverage report flags are passed explicitly here (not via root addopts) so
# offload CI batches can suppress them -- see the NOTE in root addopts.
# --coverage-to-file keeps the term-missing report out of the terminal and
# writes it to .test_output/ instead.
[group("mngr test")]
test-unit:
  uv run pytest {{_parallel}} {{_skip_acceptance_and_release}} --cov-report=term-missing --cov-report=xml --cov-report=html --coverage-to-file --ignore-glob="**/test_*.py" --cov-fail-under=36

[group("mngr test")]
test-integration:
  uv run pytest {{_parallel}} {{_skip_acceptance_and_release}} --cov-report=term-missing --cov-report=xml --cov-report=html --coverage-to-file --cov-fail-under=80

# Examples:
#   just test-quick
#   just test-quick libs/mngr
#   just test-quick libs/mngr/.../foo_test.py::test_bar
#   just test-quick "libs/mngr -m 'not tmux and not modal'"
# Note: pass complex argument strings (anything with spaces, like -m exprs)
# as ONE outer-quoted argument. Variadic {{args}} splits on whitespace
# and drops inner quoting, which would truncate `-m 'a and b'` to `-m a`.
# The recipe's default `-m 'not acceptance and not release'` can be
# overridden by supplying a `-m` inside args (later CLI -m wins).
# Fast local iteration: forwards args to pytest. No coverage, xdist-parallel.
[group("mngr test")]
test-quick args="":
  uv run pytest {{_parallel}} {{_skip_acceptance_and_release}} --no-cov {{args}}

# Regenerate the code-derived agent capability matrix doc (libs/mngr/docs/concepts/agent_capabilities.md)
[group("mngr dev")]
regenerate-agent-capabilities-doc:
  uv run python scripts/make_agent_capabilities_doc.py

[group("mngr test")]
test-acceptance:
  # when running these locally, we set the max duration super high just so that we don't fail (which makes it harder to see the errors)
  PYTEST_MAX_DURATION_SECONDS=600 uv run pytest {{_parallel}} --no-cov -m "not release"

[group("mngr test")]
test-release:
  # when running these locally, we set the max duration super high just so that we don't fail (which makes it harder to see the errors)
  PYTEST_MAX_DURATION_SECONDS=1200 uv run pytest {{_parallel}} --no-cov -m "acceptance or not acceptance"

# Generate test timings for pytest-split (run periodically to keep timings up to date. Runs all acceptance and release)
[group("mngr test")]
test-timings:
  # when running these locally, we set the max duration super high just so that we don't fail (which makes it harder to see the errors)
  PYTEST_MAX_DURATION_SECONDS=6000 uv run pytest --no-cov -n 0 -m "acceptance or not acceptance" --store-durations

# useful for running against a single test, regardless of how it is marked
[group("mngr test")]
test target:
  PYTEST_MAX_DURATION_SECONDS=600 uv run pytest -sv --no-cov -n 0 -m "acceptance or not acceptance" "{{target}}"

# Run the opt-in live Claude Agent SDK tests (libs/mngr_robinhood). These make real,
# paid API calls and are excluded from every CI run. ANTHROPIC_API_KEY must already be
# exported (e.g. `set -a; source .env; set +a`). Pass extra pytest args via `args`.
[group("mngr test")]
test-sdk-live args="":
  RUN_SDK_LIVE_TESTS=1 PYTEST_MAX_DURATION_SECONDS=2400 uv run pytest -sv --no-cov -n 0 -o timeout=900 -m sdk_live libs/mngr_robinhood {{args}}


# Deploy the apt mirror Worker (apps/apt_mirror/worker) to the production
# Cloudflare account. Requires CLOUDFLARE_API_TOKEN in the environment -- use
# the APT_MIRROR_DEPLOY_CLOUDFLARE_API_TOKEN value from the
# secrets/minds/production/apt-mirror Vault entry (see apps/apt_mirror/README.md).
[group("apt-mirror ops")]
deploy-apt-mirror:
  cd apps/apt_mirror/worker && pnpm install --frozen-lockfile && pnpm exec wrangler deploy --env=""

# Deploy this checkout's apt mirror Worker as `doorway-dev-repository`: the
# instance that serves the doorway's dev repository, in the dev tier's
# Cloudflare account, at its workers.dev address. It is given the bucket
# `doorway-dev-repository` and nothing else, so it serves /doorway/dev alone and
# is no mirror, and it changes nothing that serves production. Run it with the
# dev tier's CLOUDFLARE_API_TOKEN (Workers Scripts: Edit and Workers R2 Storage:
# Read) and CLOUDFLARE_ACCOUNT_ID in the environment, after the bucket exists
# there, and again whenever the Worker's code changes (see
# apps/apt_mirror/README.md, "The dev repository's instance").
[group("apt-mirror ops")]
deploy-doorway-dev-repository:
  #!/usr/bin/env bash
  set -euo pipefail
  # Refused when either is unset: wrangler would otherwise deploy as whoever
  # last ran `wrangler login` here, into whichever account that was.
  : "${CLOUDFLARE_API_TOKEN:?set it to the Cloudflare API token of the dev tier}"
  : "${CLOUDFLARE_ACCOUNT_ID:?set it to the id of the Cloudflare account of the dev tier}"
  cd apps/apt_mirror/worker
  pnpm install --frozen-lockfile
  pnpm exec wrangler deploy --env dev

# Run the apt mirror Worker's vitest suite (workerd runtime, mocked upstreams).
[group("apt-mirror test")]
test-apt-mirror-worker:
  cd apps/apt_mirror/worker && pnpm install --frozen-lockfile && pnpm run typecheck && pnpm test

# The backup store Worker is deployed per environment by `minds-admin env deploy`
# (it renders the per-env wrangler config, creates the bucket, and sets the admin
# secret); there is no standalone deploy. See apps/backup_store/README.md.
[group("backup-store ops")]
deploy-backup-store env:
  @echo "error: the backup store is deployed by 'minds-admin env deploy' for {{env}} (see apps/backup_store/README.md); there is no standalone deploy recipe" >&2
  @exit 1

# Run the backup store Worker's vitest suite (workerd runtime, local R2 + Durable Objects).
[group("backup-store test")]
test-backup-store-worker:
  cd apps/backup_store/worker && pnpm install --frozen-lockfile && pnpm run typecheck && pnpm test

# Type-check, build and test the doorway (libs/doorway).
[group("doorway")]
test-doorway:
  cd libs/doorway && pnpm install --frozen-lockfile && pnpm run typecheck && pnpm run build && pnpm test

# Writes a development build of the .deb for each architecture named (amd64,
# arm64; amd64 when none is), the script that installs the doorway on a
# machine, and a manifest that names them. A build removes the packages of the
# one before it, so name every architecture whose machines are to be served.
# The first build fetches what the package carries into
# libs/doorway/.package-cache. The built doorway is moved into libs/doorway/dist
# whole, so an app that runs its doorway from this checkout is never left
# without one while it is built. The next start of that doorway runs the new
# build.
# Each argument is an architecture to build a package for, or a flag of
# scripts/build-package.mjs: `--no-packages` builds the installer alone, which
# is what a bake on a tier that follows the release repository takes.
# Build the doorway and its machine package (libs/doorway/dist-package).
[group("doorway")]
doorway-package *arguments="amd64":
  #!/usr/bin/env bash
  set -euo pipefail
  build_arguments=()
  for argument in {{arguments}}; do
    case "$argument" in
      --*) build_arguments+=("$argument") ;;
      *) build_arguments+=(--arch "$argument") ;;
    esac
  done
  cd libs/doorway && pnpm install --frozen-lockfile && node scripts/build-package.mjs ${build_arguments[@]+"${build_arguments[@]}"}

# Marks the machine and runs a provisioning pass, so its software changes with
# the recipe. Run it in an activated minds env: the pass has to use the latchkey
# directory and program the app itself uses for that env, which hold this
# computer's record of the machine. A move to the doorway installs the package
# `just doorway-package` built on an env that follows the dev repository, and
# a released doorway from the repository on production and staging.
# Move a workspace's machine to the doorway (generation 2) or back to the mngr-latchkey package (1).
[group("doorway")]
doorway-set-machine-generation host_id agent_id generation:
  #!/usr/bin/env bash
  set -euo pipefail
  # An activation exports both; MNGR_HOST_DIR alone is also what an mngr agent's shell holds.
  if [ -z "${MINDS_ROOT_NAME:-}" ] || [ -z "${MNGR_HOST_DIR:-}" ]; then
    echo "error: no minds env activated in this shell." >&2
    echo "       Run \`eval \"\$(uv run minds-admin env activate <name>)\"\` first." >&2
    exit 2
  fi
  latchkey_directory="${MNGR_LATCHKEY_DIRECTORY:-$(dirname "$MNGR_HOST_DIR")/latchkey}"
  latchkey_binary="${MNGR_LATCHKEY_BINARY:-$PWD/apps/minds/node_modules/.bin/latchkey}"
  package_arguments=()
  if [ "{{generation}}" = "2" ]; then
    # Production and staging follow the release repository, and every other env the dev one, as the app's own
    # passes have their machines.
    case "$MINDS_ROOT_NAME" in
      minds|minds-staging) doorway_repository=release ;;
      *) doorway_repository=dev ;;
    esac
    package_arguments=(--doorway-package-directory libs/doorway/dist-package --doorway-repository "$doorway_repository")
  fi
  uv run mngr latchkey set-machine-generation \
    --latchkey-directory "$latchkey_directory" --latchkey-binary "$latchkey_binary" \
    --host-id {{host_id}} --agent-id {{agent_id}} --generation {{generation}} \
    ${package_arguments[@]+"${package_arguments[@]}"}

# Run the minds JS suites (Electron shell node:test units + SPA frontend vitest).
[group("minds test")]
test-minds-js:
  # --ignore-scripts: the units need the packages they load but none of the
  # packages' postinstalls, and a plain install fetches Playwright's browsers,
  # which they never run.
  cd apps/minds && pnpm install --frozen-lockfile --ignore-scripts && pnpm test:unit
  # `generate` before `check`: src/generated/ is gitignored, so a fresh checkout
  # has no ui.ts and tsc would otherwise fail on the missing import rather than
  # on anything real. `check` at all because vitest transpiles TypeScript
  # without typechecking it, so the suites alone never see a type error.
  cd apps/minds/frontend && pnpm install --frozen-lockfile && pnpm run generate && pnpm run check && pnpm test

# Render one relay's on-disk config (frps.toml, frps.env -- the one file that
# holds the plugin secret -- with the unit of the ping cache that reads it,
# nftables.conf, the :80 redirector) into OUT_DIR. The deploy recipe copies
# these onto the VPS; see apps/share_relay/README.md.
# RELAY_ID comes from `just register-share-relay`
# (or `minds-admin relays list`); CONTENT_DOMAIN is the env's content
# apex (imbue.space / personal-imbue-staging.com / personal-imbue-dev.com,
# the tier deploy.toml's content_domain); PLUGIN_AUTH_URL is
# the connector's /frps/auth endpoint for that env, WITHOUT any secret. The
# plugin secret is read from FRPS_AUTH_SECRET in the environment
# (Vault: secrets/minds/<tier>/sharing/FRPS_AUTH_SECRET).
[group("share-relay ops")]
render-share-relay relay_id region content_domain plugin_auth_url out_dir:
  uv run share-relay render --relay-id {{relay_id}} --region {{region}} \
    --content-domain {{content_domain}} --plugin-auth-url {{plugin_auth_url}} --out-dir {{out_dir}}

# Create one relay instance on OVH Public Cloud (reads OVH_* + OVH_CLOUD_PROJECT_ID
# from the env; values live in Vault under secrets/minds/<tier>/ovh). Regions
# run several relays; ordinal picks which one this is (names the instance
# share-relay-<env>-<region>-<n>).
[group("share-relay ops")]
provision-share-relay env_name region ordinal ovh_region ssh_public_key_file:
  uv run share-relay provision --env-name {{env_name}} --region {{region}} \
    --ordinal {{ordinal}} --ovh-region {{ovh_region}} --ssh-public-key-file {{ssh_public_key_file}}

# Register a relay in the connector's fleet inventory (the final provisioning
# step; reads MINDS_ADMIN_KEY from the env). Prints the relay record with its
# minted relay_id -- deploy-share-relay needs that id.
[group("share-relay ops")]
register-share-relay connector_url region tunnel_endpoint ip instance_name="":
  uv run share-relay register --connector-url {{connector_url}} --region {{region}} \
    --tunnel-endpoint {{tunnel_endpoint}} --ip {{ip}} --instance-name "{{instance_name}}"

# Retire a relay from the connector's fleet inventory (reads MINDS_ADMIN_KEY).
[group("share-relay ops")]
deregister-share-relay connector_url relay_id:
  uv run share-relay deregister --connector-url {{connector_url}} --relay-id {{relay_id}}

# Install/refresh a relay host's software + config (pinned frps, the ping
# cache between frps and the connector, nftables, :80 redirector, healthcheck,
# the control-port certificate), restart its services, and publish the
# certificate to the connector for workspaces to pin. It stops before it
# touches frps unless the ping cache has carried a call to the connector, so
# the connector must be reachable and accept the secret. SHARE_RELAY_PING_CACHE_TTL_SECONDS
# and SHARE_RELAY_PING_CACHE_STALE_LIMIT_SECONDS in the environment change the
# cache's 60 and 600 seconds, and SHARE_RELAY_PING_CACHE_REFUSED_LOGIN_TTL_SECONDS
# the 60 it keeps a rejected login for. relay_id comes from `just register-share-relay` (or `minds-admin relays
# list`); plugin_auth_url is the secret-free connector endpoint
# (https://<connector>/frps/auth); the plugin secret is read from
# FRPS_AUTH_SECRET and the connector admin key from MINDS_ADMIN_KEY in the
# environment (Vault: secrets/minds/<tier>/sharing and
# secrets/minds/<tier>/supertokens respectively).
[group("share-relay ops")]
deploy-share-relay connector_url host relay_id region content_domain plugin_auth_url:
  uv run share-relay deploy --connector-url {{connector_url}} --host {{host}} --relay-id {{relay_id}} \
    --region {{region}} --content-domain {{content_domain}} --plugin-auth-url {{plugin_auth_url}}

# Check that the tier's relays are in order, and exit non-zero when one is not:
# services, healthcheck, the certificate on disk and the one served against
# the one the connector publishes, and what each frps logged since it started.
# Pass `--relay-id <id>` for one relay. Reads MINDS_ADMIN_KEY from the
# environment; with FRPS_AUTH_SECRET set too, also checks that each relay
# holds that secret and that the connector accepts it (a relay answers with a
# hash of its secret; no secret is printed). Read-only.
[group("share-relay ops")]
verify-share-relays connector_url *args:
  uv run share-relay verify --connector-url {{connector_url}} {{args}}

# Reconcile the region's DNS record set: relay.<region>.<domain> + *.<region>.<domain>
# gray-cloud A records covering EVERY relay IP in the region (pass --ip per relay via
# ips="ip1 ip2"). Bring-up / disaster-recovery path; the connector's health sweep
# maintains the same records in steady state. Reads CLOUDFLARE_API_TOKEN from
# the env and looks the content domain's zone up by name.
[group("share-relay ops")]
dns-share-relay region content_domain +ips:
  uv run share-relay dns --region {{region}} --content-domain {{content_domain}} \
    $(for ip in {{ips}}; do printf -- "--ip %s " "$ip"; done)

# List / destroy relay instances in the OVH Public Cloud project.
[group("share-relay ops")]
list-share-relays:
  uv run share-relay list

[group("share-relay ops")]
destroy-share-relay instance_id:
  uv run share-relay destroy --instance-id {{instance_id}}

# Run the share_relay test suite.
[group("share-relay test")]
test-share-relay:
  uv run pytest apps/share_relay

# Regenerate the committed hash-locked image_requirements.txt exports that the
# Modal service images (remote_service_connector, modal_litellm) install from.
# Run after changing an app's [dependency-groups] image pins or relocking
# uv.lock; per-app drift tests and the `minds-admin env deploy` preflight fail until
# the committed exports match uv.lock again.
[group("mngr dev")]
export-image-requirements:
    uv run python -c "from pathlib import Path; from imbue.imbue_common.modal_image_requirements import IMAGE_PINNED_PACKAGE_NAMES; from imbue.modal_app_kit.testing import regenerate_image_requirements; print('\n'.join(str(p) for p in regenerate_image_requirements(Path.cwd(), IMAGE_PINNED_PACKAGE_NAMES)))"

# Move mngr_usage's committed price table in step with litellm's published
# model-cost map. Reaches the network (litellm fetches that map when imported), so
# it runs here rather than in any test; `litellm-price-sync.yml` runs it daily and
# opens a PR when a rate moves. Pass `--check` to report drift without writing.
[group("mngr dev")]
sync-litellm-prices *args:
    uv run python -m scripts.sync_litellm_prices {{args}}

# Restate the create and connection progress-bar seeds
# (apps/minds/imbue/minds/desktop_client/create_progress_defaults.toml) from
# recorded histories: the create_progress events.jsonl files a desktop data dir
# holds, or the one the create-progress release test exports to
# .test_output/create_progress/. A seed only moves when the measured median has
# drifted past the threshold; `create-progress-defaults-sync.yml` runs this on a
# schedule and opens a PR when one does. Pass `--check` to report drift without writing.
[group("minds dev")]
sync-create-progress-defaults *args:
    uv run python -m scripts.sync_create_progress_defaults {{args}}

# Opens at http://localhost:5180; see apps/minds/docs/outer-app-prototype.md.
# Serve the outer-app prototype: every state of the desktop app's pages over a fake backend.
[group("minds dev")]
minds-prototype:
    cd apps/minds/frontend && pnpm install --frozen-lockfile && pnpm run generate && pnpm prototype

# Writes apps/minds/frontend/dist-prototype/; see apps/minds/docs/outer-app-prototype.md.
# Build the outer-app prototype as a directory that serves itself with Node and installs as a Studio workspace app.
[group("minds dev")]
minds-prototype-build:
    cd apps/minds/frontend && pnpm install --frozen-lockfile && pnpm run generate && pnpm build:prototype

# Run after any change to imbue_common's PUBLIC_EMAIL_DOMAINS, such as a domain
# added to the ones kept by hand; test_public_email_domains_alignment.py fails
# until the two match.
# Restate the web build's copy of the public email domains (apps/minds/frontend/public-email-domains.json).
[group("minds dev")]
export-public-email-domains:
    uv run python -c "import json; from pathlib import Path; from imbue.imbue_common.public_email_domains import PUBLIC_EMAIL_DOMAINS; Path('apps/minds/frontend/public-email-domains.json').write_text(json.dumps(sorted(PUBLIC_EMAIL_DOMAINS), indent=2) + '\n')"

# Rewrites libs/imbue_common/imbue/imbue_common/public_email_domain_snapshot.py.
# To take newer upstream lists, first move the commits
# scripts/refresh_public_email_domains.py pins. Reaches the network and downloads
# an 80 MB site ranking, so a run takes minutes, and neither CI nor a schedule
# runs it: run it when a widely used provider turns out to be missing.
# Restate the public email domains copied from open-source lists, then the web build's copy.
[group("minds dev")]
refresh-public-email-domains: && export-public-email-domains
    uv run python -m scripts.refresh_public_email_domains

# Diffs against the real base branch, so it must run on a real checkout
# (locally or the GitHub Actions runner), NOT inside an offload sandbox -- the
# sandbox has no base ref and the check would pass vacuously. Bare `python`
# (no `uv run`) because the gate is deliberately stdlib-only: no `uv sync`,
# matching how the `check-changelog` CI job invokes it.
# Check that this branch has a changelog entry per project it touches.
[group("mngr dev")]
check-changelog:
    python -m scripts.check_changelog_entries

# mngr-seer operator recipes.
import? 'apps/mngr_issue_generator/seer.just'

# Ops recipes live in private.just, which is absent on the public mirror.
import? 'private.just'
