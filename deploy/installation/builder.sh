#!/bin/sh
set -eu
root=$1
user=platform-builder
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq uidmap rootlesskit slirp4netns fuse-overlayfs dbus-user-session acl
if ! id "$user" >/dev/null 2>&1; then
    useradd -m -d /var/lib/platform-builder -s /usr/sbin/nologin "$user"
fi
uid=$(id -u "$user")
home=$(getent passwd "$user" | cut -d: -f6)
runtime="/run/user/$uid"
for file in /etc/subuid /etc/subgid; do
    awk -F: -v user="$user" '$1 == user && $3 >= 65536 { found=1 } END { exit !found }' "$file"
done
setfacl -m "u:$user:--x" "$(dirname "$root")" "$root"
install -d -m 0700 -o "$user" -g "$user" "$root/builder"
loginctl enable-linger "$user"
systemctl start "user@$uid.service"
install -d -m 0700 -o "$user" -g "$user" "$home/.config" "$home/.config/systemd" "$home/.config/systemd/user" "$home/.config/docker"
cat > "$home/.config/systemd/user/platform-builder.service" <<EOF_SERVICE
[Unit]
Description=Rootless Platform build engine

[Service]
Type=notify
NotifyAccess=all
ExecStart=/usr/bin/rootlesskit --net=slirp4netns --disable-host-loopback --copy-up=/etc --copy-up=/run --propagation=rslave --state-dir=%t/platform-builder-rootless /usr/bin/dockerd --rootless --host=unix://$root/builder/docker.sock --data-root=$home/.local/share/docker --feature containerd-snapshotter=false --storage-driver=fuse-overlayfs
Restart=on-failure
TimeoutStartSec=120
Delegate=yes
LimitNOFILE=infinity

[Install]
WantedBy=default.target
EOF_SERVICE
chown "$user:$user" "$home/.config/systemd/user/platform-builder.service"
chmod 0600 "$home/.config/systemd/user/platform-builder.service"
runuser -u "$user" -- env XDG_RUNTIME_DIR="$runtime" DBUS_SESSION_BUS_ADDRESS="unix:path=$runtime/bus" systemctl --user daemon-reload
runuser -u "$user" -- env XDG_RUNTIME_DIR="$runtime" DBUS_SESSION_BUS_ADDRESS="unix:path=$runtime/bus" systemctl --user reset-failed platform-builder.service 2>/dev/null || true
runuser -u "$user" -- env XDG_RUNTIME_DIR="$runtime" DBUS_SESSION_BUS_ADDRESS="unix:path=$runtime/bus" systemctl --user enable platform-builder.service
runuser -u "$user" -- env XDG_RUNTIME_DIR="$runtime" DBUS_SESSION_BUS_ADDRESS="unix:path=$runtime/bus" systemctl --user restart platform-builder.service
docker -H "unix://$root/builder/docker.sock" info --format '{{json .SecurityOptions}}' | grep -q rootless
