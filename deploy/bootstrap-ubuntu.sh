#!/bin/sh
# Prepare a new Ubuntu 24.04 host for the dedicated keysearcher deploy account.
# Run as root with DEPLOY_PUBLIC_KEY containing one complete OpenSSH public key.
set -eu

deploy_user=keysearcher-deploy
deployment_dir=/srv/keysearcher
script_dir=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)

if [ "$(id -u)" -ne 0 ]; then
    echo "bootstrap: run this script as root" >&2
    exit 1
fi
if [ -z "${DEPLOY_PUBLIC_KEY:-}" ]; then
    echo "bootstrap: DEPLOY_PUBLIC_KEY is required" >&2
    exit 1
fi
case "$DEPLOY_PUBLIC_KEY" in
    ssh-ed25519\ *|sk-ssh-ed25519@openssh.com\ *) ;;
    *)
        echo "bootstrap: DEPLOY_PUBLIC_KEY must be an Ed25519 OpenSSH key" >&2
        exit 1
        ;;
esac

export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get dist-upgrade --yes
apt-get install --yes ca-certificates curl sudo ufw unattended-upgrades
install -m 0755 -d /etc/apt/keyrings
curl --fail --silent --show-error --location \
    https://download.docker.com/linux/ubuntu/gpg \
    --output /etc/apt/keyrings/docker.asc
chmod a+r /etc/apt/keyrings/docker.asc

# Ubuntu provides this machine-readable file; it is outside the repository
# supplied to the static checker.
# shellcheck disable=SC1091
. /etc/os-release
architecture=$(dpkg --print-architecture)
cat >/etc/apt/sources.list.d/docker.sources <<EOF
Types: deb
URIs: https://download.docker.com/linux/ubuntu
Suites: ${UBUNTU_CODENAME:-$VERSION_CODENAME}
Components: stable
Architectures: $architecture
Signed-By: /etc/apt/keyrings/docker.asc
EOF

apt-get update
apt-get install --yes docker-ce docker-ce-cli containerd.io \
    docker-buildx-plugin docker-compose-plugin

if ! id "$deploy_user" >/dev/null 2>&1; then
    useradd --create-home --shell /bin/bash "$deploy_user"
fi
usermod --append --groups docker,sudo "$deploy_user"
deploy_home=$(getent passwd "$deploy_user" | cut -d: -f6)
install -d -m 0700 -o "$deploy_user" -g "$deploy_user" "$deploy_home/.ssh"
printf '%s\n' "$DEPLOY_PUBLIC_KEY" \
    >"$deploy_home/.ssh/authorized_keys"
chown "$deploy_user:$deploy_user" "$deploy_home/.ssh/authorized_keys"
chmod 0600 "$deploy_home/.ssh/authorized_keys"
install -d -m 0750 -o "$deploy_user" -g "$deploy_user" "$deployment_dir"
install -d -m 0700 -o "$deploy_user" -g "$deploy_user" \
    "$deployment_dir/backups" "$deployment_dir/restore"
printf '%s ALL=(ALL) NOPASSWD: ALL\n' "$deploy_user" \
    >/etc/sudoers.d/keysearcher-deploy
chmod 0440 /etc/sudoers.d/keysearcher-deploy
visudo --check --file=/etc/sudoers.d/keysearcher-deploy

cat >/etc/ssh/sshd_config.d/60-keysearcher.conf <<EOF
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin no
AllowUsers $deploy_user
EOF
sshd -t
systemctl reload ssh
systemctl enable --now docker
"$script_dir/configure-swap.sh"
echo "bootstrap: host is ready; reconnect as $deploy_user"
