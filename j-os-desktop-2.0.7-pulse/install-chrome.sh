#!/usr/bin/env bash
set -Eeuo pipefail

TMP_DIR="$(mktemp -d /tmp/chrome-install.XXXXXX)"
trap 'rm -rf "$TMP_DIR"' EXIT

sudo apt-get update
sudo apt-get install -y curl

curl -fL --retry 3 -o "$TMP_DIR/google-chrome-stable_current_amd64.deb" \
    "https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb"
curl -fL --retry 3 -o "$TMP_DIR/google-chrome-beta_current_amd64.deb" \
    "https://dl.google.com/linux/direct/google-chrome-beta_current_amd64.deb"

sudo apt-get install -y \
    "$TMP_DIR/google-chrome-stable_current_amd64.deb" \
    "$TMP_DIR/google-chrome-beta_current_amd64.deb"
