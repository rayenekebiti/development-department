FROM node:22-bookworm-slim

ARG CLAUDE_CODE_VERSION=latest
ARG HOST_UID=1000
ARG HOST_GID=1000

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
       bubblewrap ca-certificates git python3 ripgrep socat \
    && rm -rf /var/lib/apt/lists/* \
    && npm install -g "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" \
    && npm cache clean --force

# Use numeric ownership directly: remapping the node account collides when a host UID/GID already exists.
RUN mkdir -p /home/node /opt/development-department \
    && chown -R "$HOST_UID:$HOST_GID" /home/node /opt/development-department

COPY --chown=${HOST_UID}:${HOST_GID} agents /opt/development-department/agents
COPY --chown=${HOST_UID}:${HOST_GID} hooks /opt/development-department/hooks
COPY --chown=${HOST_UID}:${HOST_GID} settings /opt/development-department/settings
COPY --chown=${HOST_UID}:${HOST_GID} tools /opt/development-department/tools
COPY --chown=${HOST_UID}:${HOST_GID} install.sh /opt/development-department/install.sh
COPY sandbox/container-settings.json /etc/development-department/settings.json
COPY sandbox/entrypoint.sh /usr/local/bin/development-department-entrypoint
COPY sandbox/snapshot.sh /usr/local/bin/development-department-snapshot
RUN chmod 0555 /usr/local/bin/development-department-entrypoint /usr/local/bin/development-department-snapshot

USER ${HOST_UID}:${HOST_GID}
ENV HOME=/home/node \
    CLAUDE_CODE_SUBPROCESS_ENV_SCRUB=1
WORKDIR /work
ENTRYPOINT ["/usr/local/bin/development-department-entrypoint"]
CMD ["--agent", "team-lead"]
