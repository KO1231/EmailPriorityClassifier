# syntax=docker/dockerfile:1
#
# One image for every deployment. What differs between running this locally and
# running it on Fargate is environment variables and mounts, nothing else.
#
# Configuration, credentials and output are mounted rather than baked in:
# config.yml and policy.yml are personal, secrets are secret, and log/ and
# .state/ are written at run time.

# Docker Hardened Images. The runtime image has no shell and no package manager:
# what is not there cannot be used by whoever gets in, and does not have to be
# patched. Python is built and patched by the image's publisher, its TLS library
# included. Pulling needs `docker login dhi.io`, with any Docker account.
#
# Pinned by digest: a tag is mutable, and a base image that changes under a
# build is a supply-chain hole of exactly the kind the lockfile closes. The
# digest is also the only way a fix reaches this image — nothing here can run
# an upgrade — so it is moved with every dependency update. Both lines move
# together: the virtualenv built in one has to find its interpreter in the other.
ARG BUILD_IMAGE=dhi.io/python:3.14.11-debian13-dev@sha256:79fbc1264b8854c34c89be970b48b6b8295ebf486c5ba9922fe1eff6131d5fcc
ARG RUNTIME_IMAGE=dhi.io/python:3.14.11-debian13@sha256:e3668b9a7bdd4b949d7ca23e61f75f9b47f66754df69c2c98d6c465b91cc7c47
# uv is installed from PyPI rather than copied from its own image: it is a
# build-time tool that never reaches the runtime layer, while the supply chain
# that actually ships is pinned by uv.lock's per-package hashes.
ARG UV_VERSION=0.12.5

# ---------------------------------------------------------------------------
# runtime-base — the runtime image untouched, so the builder can read from it
# ---------------------------------------------------------------------------
FROM ${RUNTIME_IMAGE} AS runtime-base

# ---------------------------------------------------------------------------
# builder — resolves and installs into a virtualenv that is copied out whole,
# and prepares everything the runtime stage would need a shell to make
# ---------------------------------------------------------------------------
FROM ${BUILD_IMAGE} AS builder

ARG UV_VERSION
RUN pip install --no-cache-dir "uv==${UV_VERSION}"

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv

WORKDIR /build

# Dependencies before source, so editing code does not re-resolve them.
# `--frozen`: a lockfile that does not match pyproject.toml fails the build
# rather than being quietly resolved around.
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project --extra classify --extra aws

COPY src/ ./src/
COPY README.md ./
# `--no-editable`: uv installs the project as an editable link by default, which
# would point the runtime layer at a /build/src that does not exist there.
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable --extra classify --extra aws

# The runtime stage cannot run `useradd`, `mkdir` or `chown`: it has nothing to
# run them with. So the same results are made here and copied across.
#
# * The account. A fixed UID and GID so a bind-mounted log/ or .state/ has
#   predictable ownership on any host. Appended to the runtime image's own
#   files, so its entries are kept whatever they are.
# * The mount points. Created so a read-only root filesystem still has
#   somewhere to write once these are mounted.
COPY --from=runtime-base /etc/passwd /etc/group /staging/etc/
RUN echo 'epc:x:10001:10001::/nonexistent:/usr/sbin/nologin' >> /staging/etc/passwd \
 && echo 'epc:x:10001:' >> /staging/etc/group \
 && mkdir -p /staging/app/log /staging/app/.state

# ---------------------------------------------------------------------------
# runtime — no shell, no package manager, no compiler, no uv
# ---------------------------------------------------------------------------
FROM ${RUNTIME_IMAGE} AS runtime

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH="/opt/venv/bin:${PATH}" \
    TZ=Asia/Tokyo

COPY --from=builder /staging/etc/passwd /staging/etc/group /etc/
COPY --from=builder /opt/venv /opt/venv
# The generic prompt templates are part of the program. Personal rules are not:
# policy.yml is mounted, which is what lets these stay publishable.
COPY prompts/ /app/prompts/
COPY --from=builder --chown=10001:10001 /staging/app/ /app/

# After the copies, which made /app as root. Made by WORKDIR it would belong to
# the base image's default user instead.
WORKDIR /app

# /tmp as a declared volume. On Fargate, a task volume mounted at a path the
# image declares as a VOLUME is seeded from the image, permissions included.
# Mounted anywhere else it is root-owned 0755, which UID 10001 cannot write to —
# and a dry run on ECS writes its plan there. The base image's /tmp is already
# world-writable with the sticky bit, which CI checks rather than assumes.
VOLUME ["/tmp"]

# Numeric, not the name: it is the number the kernel checks against a bind
# mount, and the one a host or an orchestrator can resolve without this image's
# /etc/passwd.
USER 10001:10001

# `epc` rather than a script path, so `docker run … run --dry-run` reads the
# same as the command you would type locally.
ENTRYPOINT ["epc"]
CMD ["run", "--dry-run"]
