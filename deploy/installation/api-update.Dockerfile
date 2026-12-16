ARG BASE_IMAGE
FROM ${BASE_IMAGE}
# COPY merges directories, so discard the previous release's build sources first.
RUN rm -rf -- /app/agent /app/backend
COPY agent /app/agent
COPY backend /app/backend
COPY deploy/installation/runtime.py /app/platform-installation.py
ARG DEPENDENCY_OPTIONS=
# Resolve changed requirements against the installed versions; unchanged
# manifests use --no-deps. Preserve system tools without rebuilding workers.
RUN pip install --no-cache-dir ${DEPENDENCY_OPTIONS} /app/agent /app/backend
