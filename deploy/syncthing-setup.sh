#!/bin/bash
# Pair a phone or laptop with Hausvogt's notes vault, run as root after install.sh --syncthing.
# Shares only /var/lib/$APP-vault, and only with the device IDs you enter here.
#
#   sudo bash deploy/syncthing-setup.sh
set -euo pipefail

if [[ -n "${APP:-}" ]]; then
    [[ "$APP" =~ ^[a-z][a-z0-9-]{1,30}$ ]] || { echo "Invalid APP name: $APP" >&2; exit 2; }
elif [[ -e /etc/sidekick/sidekick.env ]]; then
    APP=sidekick
else
    APP=hausvogt
fi

vault="/var/lib/$APP-vault"
folder_id="$APP-vault"
folder_label="Hausvogt notes"
if [[ "$APP" == sidekick ]]; then
    folder_label="Sidekick notes"
fi

[[ $EUID -eq 0 ]] || { echo "Run with sudo." >&2; exit 1; }
systemctl is-active --quiet syncthing.service || { echo "syncthing.service is not running. Run install.sh --syncthing first." >&2; exit 1; }

cli() {
    sudo -u syncthing env HOME=/var/lib/syncthing /usr/bin/syncthing cli --home=/var/lib/syncthing "$@"
}

# No usage reports to Syncthing's servers.
cli config options uraccepted set -- -1
if ! cli config folders list | grep -qx "$folder_id"; then
    cli config folders add --id "$folder_id" --label "$folder_label" --path "$vault" --ignore-perms
    # Notes deleted or overwritten from a device are kept in .stversions for recovery.
    cli config folders "$folder_id" versioning type set trashcan
fi

server_id="$(cli show system | sed -n 's/.*"myID": "\([^"]*\)".*/\1/p')"
printf '\nThis server'"'"'s Syncthing device ID:\n  %s\n\n' "$server_id"
printf 'On each phone or laptop: install Syncthing (Android: Syncthing-Fork; iPhone: Möbius Sync),\n'
printf 'add this device ID as a remote device, then enter that device'"'"'s own ID below.\n\n'

while true; do
    read -r -p "Device ID to share the notes with (blank to finish): " device
    [[ -z "$device" ]] && break
    device="${device^^}"
    if [[ ! "$device" =~ ^[A-Z2-7]{7}(-[A-Z2-7]{7}){7}$ ]]; then
        echo "That doesn't look like a Syncthing device ID (8 groups of 7 letters and digits)." >&2
        continue
    fi
    read -r -p "Name for this device (e.g. phone): " name
    cli config devices list | grep -qx "$device" || cli config devices add --device-id "$device" --name "${name:-device}"
    cli config folders "$folder_id" devices list | grep -qx "$device" ||
        cli config folders "$folder_id" devices add --device-id "$device"
    printf 'Shared. Accept the "%s" folder on %s and point it at your Obsidian vault folder.\n' "$folder_label" "${name:-the device}"
done
