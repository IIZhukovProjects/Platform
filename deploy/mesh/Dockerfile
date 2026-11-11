FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends wireguard-tools wireguard-go iproute2 dnsutils curl ca-certificates && rm -rf /var/lib/apt/lists/*
COPY deploy/mesh/entrypoint.sh /usr/local/bin/mesh-entrypoint
RUN chmod +x /usr/local/bin/mesh-entrypoint
ENTRYPOINT ["/usr/local/bin/mesh-entrypoint"]
