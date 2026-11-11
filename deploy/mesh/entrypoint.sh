#!/bin/sh
set -eu
mkdir -p /etc/wireguard
while [ ! -s /state/network/wg0.conf ]; do sleep 2; done
cp /state/network/wg0.conf /etc/wireguard/wg0.conf
chmod 600 /etc/wireguard/wg0.conf
export WG_QUICK_USERSPACE_IMPLEMENTATION=wireguard-go
wg-quick up wg0
trap 'wg-quick down wg0 || true; exit 0' TERM INT
while :; do
  if ! cmp -s /state/network/wg0.conf /etc/wireguard/wg0.conf; then
    cp /state/network/wg0.conf /etc/wireguard/wg0.conf
    wg-quick strip wg0 > /tmp/wg-sync.conf
    wg syncconf wg0 /tmp/wg-sync.conf
    rm -f /tmp/wg-sync.conf
  fi
  sleep 2 & wait $!
done
