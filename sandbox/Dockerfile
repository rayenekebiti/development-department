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

# The node account starts as 1000:1000. Match the bind-mount owner when the host differs.
RUN if [ "$HOST_GID" != "1000" ]; then groupmod --gid "$HOST_GID" node; fi \
    && if [ "$HOST_UID" != "1000" ]; then usermod --uid "$HOST_UID" --gid "$HOST_GID" node; fi \
    && mkdir -p /home/node /opt/development-department \
    && chown -R "$HOST_UID:$HOST_GID" /home/node /opt/development-department

COPY --chown=node:node agents /opt/development-department/agents
COPY --chown=node:node hooks /opt/development-department/hooks
COPY --chown=node:node settings /opt/development-department/settings
COPY --chown=node:node install.sh /opt/development-department/install.sh
COPY sandbox/container-settings.json /etc/development-department/settings.json
COPY sandbox/entrypoint.sh /usr/local/bin/development-department-entrypoint
RUN chmod 0555 /usr/local/bin/development-department-entrypoint

USER node
ENV HOME=/home/node \
    CLAUDE_CODE_SUBPROCESS_ENV_SCRUB=1
WORKDIR /work
ENTRYPOINT ["/usr/local/bin/development-department-entrypoint"]
CMD ["--agent", "team-lead"]
