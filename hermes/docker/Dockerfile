# Local Docker is a separate test topology, but its upstream base must still be
# immutable. Update this multi-architecture digest deliberately after testing.
ARG HERMES_IMAGE=nousresearch/hermes-agent@sha256:0e964bd756f03328d591d12e5457259fdc494f014defc800dfe36798f9d392a8
FROM ${HERMES_IMAGE}

USER root

# Use the same backend patches as VPS so the observability plugin's managed
# lifecycle hook is registered before bootstrap runs the upstream plugin doctor.
RUN --mount=type=bind,source=hermes/runtime,target=/managed/runtime \
    --mount=type=bind,source=hermes/ops/hermes_fallback_exclusions.py,target=/managed/ops/hermes_fallback_exclusions.py \
    HERMES_INSTALL_DIR=/opt/hermes python3 /managed/runtime/apply-hermes-patches.py

# HTTPS GitHub operations and pull-request workflows use the official GitHub
# CLI. Authentication itself remains runtime-only through GITHUB_TOKEN in the
# ignored docker/local.env file; no credential is baked into this image.
RUN apt-get update \
 && apt-get install --no-install-recommends -y gh sudo \
 && printf 'hermes ALL=(ALL:ALL) NOPASSWD: ALL\n' >/etc/sudoers.d/hermes-container-admin \
 && chmod 0440 /etc/sudoers.d/hermes-container-admin \
 && rm -rf /var/lib/apt/lists/*

# The upstream entrypoint remains intact. This cont-init hook runs after its
# volume setup and before Hermes starts, so the agent still runs as the
# unprivileged `hermes` user.
COPY --chmod=0755 hermes/docker/20-local-bootstrap /etc/cont-init.d/20-local-bootstrap
COPY --chmod=0555 hermes/ops/apply-edge-tts-retry.py /opt/hermes-local/apply-edge-tts-retry.py
COPY --chmod=0555 hermes/docker/start-local.sh /opt/hermes-local/start-local.sh
COPY --chmod=0555 hermes/docker/export-vps-config.py /opt/hermes-local/export-vps-config.py
COPY --chmod=0555 hermes/ops/export-metrics.py /opt/hermes-local/export-metrics.py
COPY --chmod=0644 hermes/docker/AGENTS.md /opt/hermes-local/container-admin-AGENTS.md
COPY --chmod=0644 hermes/instructions/common.md /opt/hermes-local/common-AGENTS.md
COPY --chmod=0555 hermes/runtime/manage-workspace-agents.py /opt/hermes-local/manage-workspace-agents.py
COPY --chmod=0444 hermes/runtime/safe_files.py /opt/hermes-local/safe_files.py
# Frozen migration input, not a second source of active rules.
COPY --chmod=0644 hermes/runtime/legacy/container-instructions.md /opt/hermes-local/legacy-container-AGENTS.md

# Version the plugins under test into the image. The bootstrap hook copies them
# into the isolated Hermes data volume on every container start.
COPY --chmod=0644 hermes/ops/plugin/ops-observability/ \
  /opt/hermes-local/ops-observability/
COPY --chmod=0644 hermes/ops/templates/model-prices.json \
  /opt/hermes-local/model-prices.json
