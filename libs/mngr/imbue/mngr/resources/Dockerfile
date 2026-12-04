# Single-stage Dockerfile. mngr's Modal image builder rejects multi-stage
# Dockerfiles (libs/mngr_modal/imbue/mngr_modal/instance.py: assert not
# dfp.is_multistage), so the offload binary is built inside this stage
# rather than COPY'd from a separate builder stage.
FROM python:3.12-slim

# Install system dependencies including tini for proper signal handling
RUN apt-get update && apt-get install -y --no-install-recommends \
    bash \
    build-essential \
    ca-certificates \
    cron \
    curl \
    fd-find \
    git \
    git-lfs \
    gnupg \
    jq \
    lsof \
    nano \
    openssh-server \
    procps \
    ripgrep \
    rsync \
    tini \
    tmux \
    util-linux \
    wget \
    xxd \
    && rm -rf /var/lib/apt/lists/*

# --system writes to /etc/gitconfig so the exemption survives tests that
# redirect HOME to a tmp dir (isolate_home). Tests that also set
# GIT_CONFIG_NOSYSTEM=1 still need a per-test-home .gitconfig, which
# isolate_home and isolate_git both now provide.
RUN git config --system --add safe.directory '*'

# restic, pinned to apps/minds/scripts/download-binaries.js's RESTIC_VERSION
# rather than the distro package. Debian bookworm ships restic 0.14, which is
# ~10x slower than the pinned build (blowing past per-test timeouts in loaded
# offload sandboxes, where the timeout kill surfaces as SIGKILL / "exit -9")
# and predates flags the minds backup code relies on (e.g.
# --insecure-no-password, added in 0.17). This is the same restic end users get
# from the bundled binary, so tests exercise production behavior. Keep the
# version + SHA256s in sync with download-binaries.js.
RUN export RESTIC_VERSION=0.18.1 && \
    ARCH=$(uname -m | sed 's/x86_64/amd64/;s/aarch64/arm64/') && \
    case "$ARCH" in \
        amd64) RESTIC_SHA256=680838f19d67151adba227e1570cdd8af12c19cf1735783ed1ba928bc41f363d ;; \
        arm64) RESTIC_SHA256=87f53fddde38764095e9c058a3b31834052c37e5826d2acf34e18923c006bd45 ;; \
        *) echo "unsupported arch for restic: $ARCH" >&2 ; exit 1 ;; \
    esac && \
    for attempt in 1 2 3 4 5; do \
        curl -fsSL --retry 3 --retry-delay 5 --retry-connrefused \
            "https://github.com/restic/restic/releases/download/v${RESTIC_VERSION}/restic_${RESTIC_VERSION}_linux_${ARCH}.bz2" \
            -o /tmp/restic.bz2 && break ; \
        echo "restic download attempt $attempt failed, retrying in $((attempt * 5))s..." ; \
        sleep $((attempt * 5)) ; \
    done && \
    echo "${RESTIC_SHA256}  /tmp/restic.bz2" | sha256sum -c - && \
    python3 -c "import bz2, shutil; shutil.copyfileobj(bz2.open('/tmp/restic.bz2', 'rb'), open('/usr/local/bin/restic', 'wb'))" && \
    rm -f /tmp/restic.bz2 && \
    chmod 0755 /usr/local/bin/restic && \
    restic version

# unison for `mngr pair`: 2.54.0, the version mngr installs on a remote host too
# (REMOTE_UNISON_VERSION in libs/mngr_pair/imbue/mngr_pair/remote.py; keep the
# version and the binary tarball's SHA256 in sync). On x86_64 it is that same
# static release build, whose tarball also carries unison-fsmonitor. Upstream
# publishes no Linux binary for any other architecture, so elsewhere both are
# built from the release source (a few seconds with Debian's OCaml, which is
# removed again in the same layer). The distro package is 2.53 with no
# fsmonitor, below the floor mngr pair enforces.
RUN export UNISON_VERSION=2.54.0 && \
    export UNISON_BINARY_SHA256=d279dff18682c909d3ddb0b280ab151229b4798b9399b1d227084da424337d24 && \
    export UNISON_SOURCE_SHA256=0f14154611a2dfebb8c229be85ceda29a750eace4fb75d06e0d43fe5b58a6e87 && \
    ARCH=$(uname -m) && \
    if [ "$ARCH" = x86_64 ]; then \
        UNISON_URL="https://github.com/bcpierce00/unison/releases/download/v${UNISON_VERSION}/unison-${UNISON_VERSION}-ubuntu-22.04-x86_64-static.tar.gz" ; \
        UNISON_SHA256=$UNISON_BINARY_SHA256 ; \
    else \
        UNISON_URL="https://github.com/bcpierce00/unison/archive/refs/tags/v${UNISON_VERSION}.tar.gz" ; \
        UNISON_SHA256=$UNISON_SOURCE_SHA256 ; \
    fi && \
    for attempt in 1 2 3 4 5; do \
        curl -fsSL --retry 3 --retry-delay 5 --retry-connrefused "$UNISON_URL" -o /tmp/unison.tar.gz && break ; \
        echo "unison download attempt $attempt failed, retrying in $((attempt * 5))s..." ; \
        sleep $((attempt * 5)) ; \
    done && \
    echo "${UNISON_SHA256}  /tmp/unison.tar.gz" | sha256sum -c - && \
    mkdir -p /tmp/unison && tar -xzf /tmp/unison.tar.gz -C /tmp/unison --strip-components=1 && \
    if [ "$ARCH" != x86_64 ]; then \
        apt-get update && apt-get install -y --no-install-recommends ocaml && \
        make -C /tmp/unison -j"$(nproc)" tui fsmonitor && \
        mkdir -p /tmp/unison/bin && cp /tmp/unison/src/unison /tmp/unison/src/unison-fsmonitor /tmp/unison/bin/ && \
        apt-get purge -y ocaml && apt-get autoremove -y --purge && rm -rf /var/lib/apt/lists/* ; \
    fi && \
    install -m 0755 /tmp/unison/bin/unison /tmp/unison/bin/unison-fsmonitor /usr/local/bin/ && \
    rm -rf /tmp/unison /tmp/unison.tar.gz && \
    unison -version && unison-fsmonitor -version

# Install ttyd binary from GitHub releases (not available via apt).
# Retry with backoff because github.com releases intermittently reset the
# connection when pulled from a Modal builder -- e.g. mngr_schedule release
# tests fail with "curl: (35) Recv failure: Connection reset by peer" on
# the nested deploy image build.
RUN ARCH=$(uname -m) && \
    for attempt in 1 2 3 4 5; do \
        curl -fsSL --retry 3 --retry-delay 5 --retry-connrefused \
            "https://github.com/tsl0922/ttyd/releases/download/1.7.7/ttyd.${ARCH}" \
            -o /usr/local/bin/ttyd && break ; \
        echo "ttyd download attempt $attempt failed, retrying in $((attempt * 5))s..." ; \
        sleep $((attempt * 5)) ; \
    done && \
    test -s /usr/local/bin/ttyd && \
    chmod +x /usr/local/bin/ttyd

RUN mkdir -p -m 755 /etc/apt/keyrings \
	&& out=$(mktemp) && wget -nv -O$out https://cli.github.com/packages/githubcli-archive-keyring.gpg \
	&& cat $out | tee /etc/apt/keyrings/githubcli-archive-keyring.gpg > /dev/null \
	&& chmod go+r /etc/apt/keyrings/githubcli-archive-keyring.gpg \
	&& mkdir -p -m 755 /etc/apt/sources.list.d \
	&& echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" | tee /etc/apt/sources.list.d/github-cli.list > /dev/null \
	&& apt update \
	&& apt install gh -y

# Install uv (fast Python package manager)
RUN curl -LsSf https://astral.sh/uv/0.13.4/install.sh | sh && echo 'PATH="/root/.local/bin:$PATH"' >> /root/.bashrc
ENV PATH="/root/.local/bin:$PATH"

# The CA bundle is upgraded in a layer of its own because the system-dependency
# install above can come from a cached layer built before Debian distrusted a
# compromised root.
RUN apt-get update && apt-get install -y --only-upgrade ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Install claude code (pass CLAUDE_CODE_VERSION as a build arg to pin a specific version).
# The default must be kept in sync with default-workspace-template's
# .mngr/settings.toml pin (`[agent_types.claude].version`). The release-test
# `test_claude_code_version_matches_default_workspace_template_pin` enforces the
# sync; bump both together when rolling a new claude release.
ARG CLAUDE_CODE_VERSION="2.1.331"
RUN curl -fsSL https://claude.ai/install.sh > /tmp/install_claude.sh && ( if [ -n "$CLAUDE_CODE_VERSION" ]; then cat /tmp/install_claude.sh | bash -s "$CLAUDE_CODE_VERSION"; else cat /tmp/install_claude.sh | bash; fi && test -x /root/.local/bin/claude ) || ( cat /tmp/install_claude.sh && exit 1 )
ENV CLAUDE_CODE_VERSION=${CLAUDE_CODE_VERSION}

# Node.js, pinned to apps/minds/package.json's engines.node. Required by the
# mngr_latchkey gateway's .mjs extensions (run under node) and by minds Python
# tests that evaluate apps/minds/todesktop.js via `node -e`.
ARG NODE_VERSION="24.22.1"
RUN ARCH=$(uname -m | sed 's/x86_64/x64/;s/aarch64/arm64/') && \
    curl -fsSL --retry 5 --retry-delay 5 --retry-connrefused \
        "https://nodejs.org/dist/v${NODE_VERSION}/node-v${NODE_VERSION}-linux-${ARCH}.tar.gz" \
        | tar -xz -C /usr/local --strip-components=1 && \
    test -x /usr/local/bin/node
ENV NODE_VERSION=${NODE_VERSION}

# Pre-fetch the pinned dugite-native git payload for apps/minds'
# test_bundled_git.py acceptance test. Offload sandboxes run with network
# disabled, so the test reads the release asset from this cache (env var
# below) instead of downloading it; its SHA256 check against
# apps/minds/scripts/git-manifest.json runs either way. A manifest bump
# invalidates the COPY layer checksum here, and offload-modal-acceptance.toml
# lists the manifest in checkpoint build_inputs so the image rebuilds with the
# new asset. See specs/minds-managed-git/concise.md.
COPY apps/minds/scripts/git-manifest.json /tmp/git-manifest.json
RUN ARCH=$(uname -m | sed 's/x86_64/x64/;s/aarch64/arm64/') && \
    TARGET="linux-${ARCH}" && \
    TAG=$(jq -r '.dugiteNativeTag' /tmp/git-manifest.json) && \
    ASSET=$(jq -r ".targets[\"${TARGET}\"].asset" /tmp/git-manifest.json) && \
    SHA256=$(jq -r ".targets[\"${TARGET}\"].sha256" /tmp/git-manifest.json) && \
    test -n "$ASSET" && test "$ASSET" != "null" && \
    test -n "$SHA256" && test "$SHA256" != "null" && \
    mkdir -p /opt/dugite-native-cache && \
    for attempt in 1 2 3 4 5; do \
        curl -fsSL --retry 3 --retry-delay 5 --retry-connrefused \
            "https://github.com/desktop/dugite-native/releases/download/${TAG}/${ASSET}" \
            -o "/opt/dugite-native-cache/${ASSET}" && break ; \
        echo "dugite-native download attempt $attempt failed, retrying in $((attempt * 5))s..." ; \
        sleep $((attempt * 5)) ; \
    done && \
    echo "${SHA256}  /opt/dugite-native-cache/${ASSET}" | sha256sum -c -
ENV MINDS_DUGITE_NATIVE_CACHE_DIR=/opt/dugite-native-cache

# without this, there are some annoying bugs on modal's side with snapshotting
ENV UV_LINK_MODE=copy

# Install the offload binary in the final image. Offload >=0.9.0 expects
# to invoke `offload apply-diff` inside the sandbox image; without the
# binary present, offload falls back to a full image rebuild on every run,
# defeating the checkpoint cache. Keep OFFLOAD_VERSION in sync with the
# offload version pinned in .github/actions/setup-offload/action.yml.
#
# rustup is fetched, used once for `cargo install offload`, and then both
# the rustup toolchain and the cargo cache are deleted -- offload is the
# only cargo-installed tool in the image, so the toolchain has no further
# purpose. If a future tool needs to be cargo-installed, install it in
# this same RUN before the cleanup line.
RUN export OFFLOAD_VERSION=0.10.0 \
    && curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs \
        | sh -s -- -y --default-toolchain stable --profile minimal --no-modify-path \
    && /root/.cargo/bin/cargo install offload@${OFFLOAD_VERSION} --locked --root /opt/offload \
    && cp /opt/offload/bin/offload /usr/local/bin/offload \
    && rm -rf /opt/offload /root/.cargo /root/.rustup

# Set working directory to the project root before the COPY so the post-
# source-setup script (and any user shells) start at the same path that
# `mngr schedule` and offload's post_patch_cmd assume.
WORKDIR /code/mngr/

# Copy the build context. Two shapes are supported (the shape is
# detected and normalized inside scripts/post-source-setup.sh below):
#   - Real source tree (offload's exported repo, mngr_schedule's
#     producer-side-extracted tree, the test_modal_create release
#     test's unpacked tree, local docker builds).
#   - .mngr/dev/build/ keyframe directory containing current.tar.gz,
#     a .checkpoint marker and apps/minds/scripts/git-manifest.json
#     (typical end-user flow via .mngr/settings.toml's
#     pre_command_scripts hook + create_templates).
# COPY lands files owned by root:root by default, so no chown is needed.
COPY . /code/mngr/

# Bootstrap the source tree for the keyframe shape: if the COPY above
# carried current.tar.gz + a .checkpoint marker (the keyframe
# shape produced by scripts/make_tar_of_repo.sh), extract the tarball
# inline so the post-COPY RUN below can find the script it's trying
# to invoke. We delete the tarball + checkpoint afterwards so the
# script's own equivalent extraction step is a no-op when it runs
# next. No-op for the real-source-tree shape where current.tar.gz
# isn't present.
#
# The condition is phrased "if tarball present" rather than "if script
# absent" so this RUN doesn't trip the mngr_schedule PACKAGE-mode
# install-section-end sentinel (which matches on the substring
# "scripts/post-source-setup.sh").
RUN if [ -f /code/mngr/current.tar.gz ]; then \
        cd /code/mngr && tar xzf current.tar.gz && rm -f current.tar.gz *.checkpoint; \
    fi

# THE single, only post-COPY RUN. All source-dependent setup
# (current.tar.gz extraction, .git normalization, image_commit_hash,
# uv sync, editable installs) lives in scripts/post-source-setup.sh.
# That same script also runs as offload's post_patch_cmd in
# offload-modal*.toml so offload's checkpoint+thin-diff path produces
# the same image state as a from-scratch Dockerfile build. Adding any
# other RUN step below this line causes drift between the two paths.
# Don't.
RUN bash /code/mngr/scripts/post-source-setup.sh

# Run idly forever while being responsive to SIGTERM.
# PID 1 must explicitly install signal handlers in order to respect signals.
# `tail -f /dev/null` does not do this.
# Since `docker stop` issues a `SIGTERM`, we use an explicit `trap`.
# In practice, this appears to enable rapid interactions using `docker stop`.
CMD ["sh", "-c", "trap 'exit 0' TERM; tail -f /dev/null & wait"]
