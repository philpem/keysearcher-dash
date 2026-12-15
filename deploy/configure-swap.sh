#!/bin/sh
# Configure a persistent emergency swap file for the small production host.
set -eu

swap_file=${KEYSEARCHER_SWAP_FILE:-/swapfile}
swap_size_mib=${KEYSEARCHER_SWAP_SIZE_MIB:-1024}
swappiness=${KEYSEARCHER_SWAPPINESS:-10}
sysctl_file=/etc/sysctl.d/60-keysearcher-swap.conf

if [ "$(id -u)" -ne 0 ]; then
    echo "configure-swap: run this script as root" >&2
    exit 1
fi
case "$swap_size_mib" in
    ''|*[!0-9]*|0)
        echo "configure-swap: KEYSEARCHER_SWAP_SIZE_MIB must be a positive integer" >&2
        exit 2
        ;;
esac
case "$swappiness" in
    ''|*[!0-9]*)
        echo "configure-swap: KEYSEARCHER_SWAPPINESS must be an integer from 0 to 100" >&2
        exit 2
        ;;
esac
if [ "$swappiness" -gt 100 ]; then
    echo "configure-swap: KEYSEARCHER_SWAPPINESS must be an integer from 0 to 100" >&2
    exit 2
fi
expected_size_bytes=$((swap_size_mib * 1024 * 1024))
if [ -e "$swap_file" ]; then
    if [ ! -f "$swap_file" ]; then
        echo "configure-swap: $swap_file exists but is not a regular file" >&2
        exit 1
    fi
    actual_size_bytes=$(stat -c '%s' "$swap_file")
    if [ "$actual_size_bytes" -ne "$expected_size_bytes" ]; then
        echo "configure-swap: existing $swap_file is not ${swap_size_mib} MiB" >&2
        echo "configure-swap: disable it before performing a separate resize" >&2
        exit 1
    fi
fi

swap_is_active() {
    awk -v path="$swap_file" 'NR > 1 && $1 == path { found = 1 } END { exit !found }' \
        /proc/swaps
}

if ! swap_is_active; then
    if [ -e "$swap_file" ]; then
        chmod 0600 "$swap_file"
    else
        fallocate -l "${swap_size_mib}M" "$swap_file"
        chmod 0600 "$swap_file"
        mkswap "$swap_file" >/dev/null
    fi
    swapon "$swap_file"
fi

if ! awk -v path="$swap_file" \
    '$1 == path && $3 == "swap" { found = 1 } END { exit !found }' /etc/fstab; then
    printf '%s none swap sw 0 0\n' "$swap_file" >>/etc/fstab
fi

printf 'vm.swappiness = %s\n' "$swappiness" >"$sysctl_file"
sysctl --load "$sysctl_file" >/dev/null
echo "configure-swap: $swap_file is active (${swap_size_mib} MiB, swappiness $swappiness)"
