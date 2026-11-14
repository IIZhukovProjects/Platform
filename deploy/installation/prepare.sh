#!/bin/sh
set -eu
umask 077
export DEBIAN_FRONTEND=noninteractive
if ! command -v docker >/dev/null || ! docker compose version >/dev/null; then
    . /etc/os-release
    case "$ID" in ubuntu|debian) ;; *) exit 2 ;; esac
    apt-get update
    apt-get install -y ca-certificates curl openssl apache2-utils
    install -d -m 0755 /etc/apt/keyrings
    curl -fsSL "https://download.docker.com/linux/$ID/gpg" -o /etc/apt/keyrings/docker.asc
    chmod a+r /etc/apt/keyrings/docker.asc
    echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/$ID $VERSION_CODENAME stable" > /etc/apt/sources.list.d/platform-docker.list
    apt-get update
    apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
fi
if ! command -v htpasswd >/dev/null || ! command -v openssl >/dev/null; then
    apt-get update
    apt-get install -y apache2-utils openssl
fi
systemctl enable --now docker
