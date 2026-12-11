# syntax=docker/dockerfile:1@sha256:572cebbc2b15e6f84c077742952674889cb63cd5e9b80abdffcbe587b6f19183
# Build from the repository root; the public source archive and both base images
# are immutable. Never compile this dependency on a production VPS.
ARG TOOLCHAIN_IMAGE=grafana/alloy-build-image:v0.1.37@sha256:716ebb596222e7d046384e7bcc908ad8db8e1eaf5efb89bef3183d8c9fdf6c54
FROM --platform=$BUILDPLATFORM ${TOOLCHAIN_IMAGE} AS source
ENV GOMAXPROCS=4 GOMEMLIMIT=1GiB GOFLAGS=-p=4
ADD --checksum=sha256:c3cca8ad8ccac74bc40a081ef9764b0ff78714e536467ece131de17f981f85dd https://codeload.github.com/grafana/alloy/tar.gz/bd570c68ab36fd1328a7d50e79a4e70932a84c54 /tmp/source.tar.gz
RUN mkdir -p /src/alloy && tar -xzf /tmp/source.tar.gz -C /src/alloy --strip-components=1 && rm /tmp/source.tar.gz
WORKDIR /src/alloy
COPY deploy/observability/alloy/wal-missing-marker.patch /tmp/wal-missing-marker.patch
RUN patch --batch --fuzz=0 -p1 < /tmp/wal-missing-marker.patch
RUN --mount=type=cache,id=platform-alloy-wal-gomod,target=/go/pkg/mod \
    --mount=type=cache,id=platform-alloy-wal-gobuild,target=/root/.cache/go-build \
    go test -timeout=3m ./internal/component/common/loki/wal

FROM source AS ui
WORKDIR /src/alloy/internal/web/ui
RUN --mount=type=cache,id=platform-alloy-wal-npm,target=/root/.npm \
    npm ci --no-audit --no-fund && npm run build

FROM source AS build-input
ARG TARGETOS
ARG TARGETARCH
COPY deploy/observability/alloy/beyla-build-download-timeout.patch /tmp/beyla-build-download-timeout.patch
# This build-only downloader still verifies both archives against the committed
# upstream SHA256 values. A slow public release download must not drop Beyla.
RUN patch --batch --fuzz=0 -p1 < /tmp/beyla-build-download-timeout.patch
RUN --mount=type=cache,id=platform-alloy-wal-gomod,target=/go/pkg/mod \
    --mount=type=cache,id=platform-alloy-wal-gobuild,target=/root/.cache/go-build \
    make download-beyla
COPY --from=ui /src/alloy/internal/web/ui/dist /src/alloy/internal/web/ui/dist

# Optional bounded-WORK cache warming. Export only its small JSON report;
# the final runtime remains the default target and still uses make alloy.
FROM build-input AS prewarm-run
ARG TARGETOS
ARG TARGETARCH
ARG PREWARM_PROBE_ONLY=0
COPY deploy/observability/alloy/prewarm_components.py /tmp/prewarm_components.py
RUN --mount=type=cache,id=platform-alloy-wal-gomod,target=/go/pkg/mod \
    --mount=type=cache,id=platform-alloy-wal-gobuild,target=/root/.cache/go-build \
    GOOS=$TARGETOS GOARCH=$TARGETARCH RELEASE_BUILD=1 \
    GO_TAGS="netgo embedalloyui promtail_journal_enabled" \
    VERSION=v1.21.1-platform-wal1 SKIP_UI_BUILD=1 SKIP_CODE_GENERATION=1 \
    PREWARM_PROBE_ONLY=$PREWARM_PROBE_ONLY \
    python3 /tmp/prewarm_components.py GIT_REVISION=bd570c68-platform-wal1 GIT_BRANCH=platform-wal-fix BUILD_DATE=2026-10-21T19:30:22Z

FROM scratch AS prewarm
COPY --from=prewarm-run /tmp/prewarm-report.json /prewarm-report.json

FROM build-input AS build
ARG TARGETOS
ARG TARGETARCH
RUN --mount=type=cache,id=platform-alloy-wal-gomod,target=/go/pkg/mod \
    --mount=type=cache,id=platform-alloy-wal-gobuild,target=/root/.cache/go-build \
    --mount=type=tmpfs,target=/tmp/alloy-work,size=2147483648 \
    GOTMPDIR=/tmp/alloy-work TMPDIR=/tmp/alloy-work \
    GOOS=$TARGETOS GOARCH=$TARGETARCH RELEASE_BUILD=1 \
    GO_TAGS="netgo embedalloyui promtail_journal_enabled" \
    VERSION=v1.21.1-platform-wal1 SKIP_UI_BUILD=1 SKIP_CODE_GENERATION=1 \
    make alloy GIT_REVISION=bd570c68-platform-wal1 GIT_BRANCH=platform-wal-fix BUILD_DATE=2026-10-21T19:30:22Z

FROM grafana/alloy:v1.21.1@sha256:4039c971193053a84e53dd9ed3e7d4561c069256b024631cd3498a353ed7ece8
COPY --from=build /src/alloy/build/alloy /bin/alloy
LABEL platform.observability.wal-fix="missing-marker-replay-oldest-v1" \
      platform.observability.upstream="bd570c68ab36fd1328a7d50e79a4e70932a84c54"
