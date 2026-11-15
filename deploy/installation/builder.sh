#!/bin/sh
set -eu
root=$1
registry=$2
user=platform-builder
export DEBIAN_FRONTEND=noninteractive
packages="uidmap rootlesskit slirp4netns dbus-user-session acl"
missing=""
for package in $packages; do
    if ! dpkg-query -W -f='${db:Status-Abbrev}' "$package" 2>/dev/null | grep -q '^ii'; then
        missing="$missing $package"
    fi
done
if test -n "$missing"; then
    apt-get update -qq
    apt-get install -y -qq $missing
fi
if ! id "$user" >/dev/null 2>&1; then
    useradd -m -d /var/lib/platform-builder -s /usr/sbin/nologin "$user"
fi
# Use the same pinned daemon/CLI major, independently of the host package.
bin="$root/builder-bin"
install -d -m 0755 "$bin"
if ! test -x "$bin/dockerd"; then
    image=$(docker create docker:28-dind@sha256:2a232a42256f70d78e3cc5d2b5d6b3276710a0de0596c145f627ecfae90282ac)
    trap 'docker rm "$image" >/dev/null' EXIT
    for name in dockerd containerd containerd-shim-runc-v2 runc docker-proxy docker-init; do
        docker cp "$image:/usr/local/bin/$name" "$bin/$name"
    done
    docker rm "$image" >/dev/null
    trap - EXIT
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
# Rootless Docker loads registry trust from its own XDG config directory.
trust="$home/.config/docker/certs.d"
install -d -m 0755 -o "$user" -g "$user" "$trust" "$trust/$registry"
install -m 0644 -o "$user" -g "$user" "$root/registry/tls.crt" "$trust/$registry/ca.crt"
# RootlessKit copies /run into its own namespace. Unlink only the copied
# symlinks before starting Docker so it can create private runtime directories.
cat > "$bin/start-dockerd" <<'EOF_DOCKER'
#!/bin/sh
set -eu
test -n "${ROOTLESSKIT_STATE_DIR:-}"
for path in /run/docker /run/containerd /run/xtables.lock; do
    if test -L "$path"; then
        unlink "$path"
    fi
done
exec dockerd "$@"
EOF_DOCKER
chmod 0755 "$bin/start-dockerd"
# Pin the containerd shim by path as well as the daemon. A host shim with
# a newer protocol can otherwise be resolved for the default runtime.
cat > "$bin/daemon.json" <<EOF_DAEMON
{
    "default-runtime": "platform-runc",
    "runtimes": {
        "platform-runc": {
            "runtimeType": "$bin/containerd-shim-runc-v2",
            "options": {"BinaryName": "$bin/runc"}
        }
    }
}
EOF_DAEMON
cat > "$home/.config/systemd/user/platform-builder.service" <<EOF_SERVICE
[Unit]
Description=Rootless Platform build engine

[Service]
Type=notify
NotifyAccess=all
Environment=PATH=$bin:/usr/sbin:/usr/bin:/sbin:/bin
ExecStart=/usr/bin/rootlesskit --net=slirp4netns --disable-host-loopback --copy-up=/etc --copy-up=/run --propagation=rslave --state-dir=%t/platform-builder-rootless $bin/start-dockerd --rootless --config-file=$bin/daemon.json --host=unix://$root/builder/docker.sock --data-root=$home/.local/share/docker-28 --storage-driver=overlay2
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
