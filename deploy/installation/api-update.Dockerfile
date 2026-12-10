ARG BASE_IMAGE
FROM ${BASE_IMAGE}
COPY agent /app/agent
COPY backend /app/backend
# Used only after the CLI has verified unchanged dependency manifests against
# the exact running image. Preserve its tested dependencies and system tools.
RUN pip install --no-cache-dir --no-deps /app/agent /app/backend
