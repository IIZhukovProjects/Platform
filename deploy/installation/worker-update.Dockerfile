ARG BASE_IMAGE
FROM ${BASE_IMAGE}
# Keep installed system tools while replacing the previous release's sources.
RUN rm -rf -- /app/agent /app/backend
COPY agent /app/agent
COPY backend /app/backend
COPY deploy/installation/runtime.py /app/platform-installation.py
ARG DEPENDENCY_OPTIONS=
ARG WORKER_DIRECTORY
# Preserve the selected installed worker's system tools. Updating Python code
# must not rebuild installation-wide apt packages or any VPN runtime.
RUN case "$WORKER_DIRECTORY" in vps|projects|data_access|data_infra|delivery|documentation) ;; *) exit 1 ;; esac \
    && pip install --no-cache-dir ${DEPENDENCY_OPTIONS} /app/agent /app/backend /app/backend/workers/${WORKER_DIRECTORY}
