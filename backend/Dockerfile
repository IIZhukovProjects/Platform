FROM postgres:17-bookworm AS postgres_tools

FROM python:3.12-slim-bookworm AS api
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY agent /app/agent
COPY backend /app/backend
RUN pip install --no-cache-dir ./agent ./backend
EXPOSE 8000
CMD ["uvicorn", "platform_backend.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]

FROM api AS vps_worker
COPY backend/workers/vps /app/backend/workers/vps
RUN pip install --no-cache-dir ./backend/workers/vps
CMD ["python", "-m", "platform_vps_worker.main"]

FROM api AS projects_worker
RUN pip install --no-cache-dir ./backend/workers/projects
CMD ["python", "-m", "platform_projects_worker.main"]

FROM api AS data_access_worker
RUN pip install --no-cache-dir ./backend/workers/data_access
CMD ["python", "-m", "platform_data_access_worker.main"]

FROM api AS data_infra_worker
COPY --from=postgres_tools /usr/lib/postgresql/17/bin/pg_dump /usr/local/bin/pg_dump
COPY --from=postgres_tools /usr/lib/postgresql/17/bin/pg_restore /usr/local/bin/pg_restore
COPY --from=postgres_tools /usr/lib/*-linux-gnu/libpq.so.* /usr/local/lib/
RUN apt-get update && apt-get install -y --no-install-recommends libgssapi-krb5-2 libldap-2.5-0 liblz4-1 libzstd1 && ldconfig && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir ./backend/workers/data_infra
CMD ["python", "-m", "platform_data_infra_worker.main"]

FROM api AS vpn_gateway
RUN apt-get update && apt-get install -y --no-install-recommends wireguard-tools wireguard-go iproute2 iptables ipset dnsmasq-base && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir ./backend/workers/vpn
CMD ["python", "-m", "platform_vpn_gateway.main"]

FROM docker:28-cli AS docker_cli

FROM api AS delivery_worker
COPY --from=docker_cli /usr/local/bin/docker /usr/local/bin/docker
COPY --from=docker_cli /usr/local/libexec/docker/cli-plugins/docker-buildx /usr/local/libexec/docker/cli-plugins/docker-buildx
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir ./backend/workers/delivery
CMD ["python", "-m", "platform_delivery_worker.main"]

FROM api AS documentation_worker
RUN pip install --no-cache-dir ./backend/workers/documentation
CMD ["python", "-m", "platform_documentation_worker.main"]

FROM data_infra_worker AS installation
COPY --from=docker_cli /usr/local/bin/docker /usr/local/bin/docker
COPY --from=docker_cli /usr/local/libexec/docker/cli-plugins/docker-buildx /usr/local/libexec/docker/cli-plugins/docker-buildx
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates wireguard-tools wireguard-go iproute2 iptables ipset dnsmasq-base && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir ./backend/workers/vps ./backend/workers/projects ./backend/workers/data_access ./backend/workers/delivery ./backend/workers/documentation ./backend/workers/vpn
COPY deploy/installation/runtime.py /app/platform-installation.py
