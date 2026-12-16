#!/bin/bash
# One-time Signal registration for the bot's own number, run as root.
# Registers, verifies the SMS/voice code, and sets a registration-lock PIN so that
# if the phone number is later reassigned, a new holder cannot re-register it and
# take over the bot's Signal account without the PIN.
#
#   sudo bash deploy/signal-setup.sh
set -euo pipefail

if [[ -n "${APP:-}" ]]; then
    [[ "$APP" =~ ^[a-z][a-z0-9-]{1,30}$ ]] || { echo "Invalid APP name: $APP" >&2; exit 2; }
elif [[ -e /etc/sidekick/sidekick.env ]]; then
    APP=sidekick
else
    APP=hausvogt
fi

config_file="/etc/$APP/$APP.env"
signal_env="/etc/$APP/signal.env"
signal_home=/var/lib/signal

[[ $EUID -eq 0 ]] || { echo "Run with sudo." >&2; exit 1; }
command -v /usr/local/bin/signal-cli >/dev/null || { echo "signal-cli is not installed. Run install.sh --signal first." >&2; exit 1; }

account="${SIGNAL_ACCOUNT:-}"
[[ -z "$account" && -f "$signal_env" ]] && account="$(sed -n 's/^SIGNAL_ACCOUNT=//p' "$signal_env" | tr -d '[:space:]')"
if [[ -z "$account" ]]; then
    read -r -p "Bot's Signal number (the spare number, e.g. +15551234567): " account
fi
# Pasted numbers often carry spaces, dashes or invisible direction marks (Google Voice adds them).
account="+$(LC_ALL=C tr -cd '0-9' <<<"$account")"
[[ "$account" =~ ^\+[0-9]{8,15}$ ]] || { echo "Number must be in +15551234567 form." >&2; exit 1; }

run() {
    sudo -u signal env HOME="$signal_home" XDG_DATA_HOME="$signal_home" \
        XDG_CONFIG_HOME="$signal_home/.config" XDG_CACHE_HOME="$signal_home/.cache" \
        /usr/local/bin/signal-cli -a "$account" "$@"
}

# The daemon holds a lock on the account, so stop it during registration.
systemctl stop signal.service 2>/dev/null || true

echo
echo "1. Open https://signalcaptchas.org/registration/generate.html in a browser, solve the captcha, and copy the"
echo "   full token it produces (it starts with 'signalcaptcha://')."
read -r -p "Captcha token: " captcha
read -r -p "Receive the code by [s]ms or [v]oice call? [s/v]: " method
voice=()
[[ "$method" == v* ]] && voice=(--voice)

echo "Requesting a verification code for $account ..."
run register --captcha "${captcha#signalcaptcha://}" "${voice[@]}"

read -r -p "Enter the verification code you received: " code
run verify "${code//[^0-9]/}"

echo
echo "Set a registration-lock PIN. You will need it to re-register this number later,"
echo "and it blocks anyone who is assigned the number after you from taking over the account."
read -r -s -p "Choose a PIN (digits, 4+): " pin; echo
[[ "$pin" =~ ^[0-9]{4,}$ ]] || { echo "PIN must be at least 4 digits." >&2; exit 1; }
run setPin "$pin"

echo
echo "Registered $account and enabled registration lock. Store the PIN somewhere safe."
echo "Next:"
echo "  - Put $account in SIGNAL_ACCOUNT in $config_file and $signal_env."
echo "  - Put your personal Signal number in SIGNAL_OWNER in $config_file."
echo "  - sudo systemctl start signal.service $APP.service"
echo "  - Message the bot from your personal Signal; send /help."
