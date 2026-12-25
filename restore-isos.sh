#!/usr/bin/env bash
# Download, reassemble, and SHA-256 verify the J_OS ISO images hosted on
# GitHub Releases (Jrayraz/J_OS) plus the official Ubuntu 26.04.1 Desktop ISO.
#
# Usage:
#   ./restore-isos.sh            # restores Prot01, Prot02, and Ubuntu 26.04.1 ISOs
#   ./restore-isos.sh --prot01   # restores J_OS-stable-Prot01-amd64.iso only
#   ./restore-isos.sh --prot02   # restores archive/J_OS-prot02/J_OS-prot02-amd64.iso only
#   ./restore-isos.sh --ubuntu   # downloads vm/iso/ubuntu-26.04.1-desktop-amd64.iso only
#   ./restore-isos.sh --build-latest
#                                # restores Prot01 base ISO and re-bakes a bootable ISO
#                                # with the newest .deb (prot05/jos_prot05.deb) via
#                                # scripts/bake-jos-iso.py (requires sudo)

set -Eeuo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="Jrayraz/J_OS"

PROT01_OUT="$ROOT_DIR/J_OS-stable-Prot01-amd64.iso"
PROT01_SHA="8e0b8d32a916b87a3666c654f04927726046e7091143c007d365e09a6981d800"

PROT02_OUT="$ROOT_DIR/archive/J_OS-prot02/J_OS-prot02-amd64.iso"
PROT02_SHA="ae1e54973b82a79c4cfbd27b6876e4ed16a8fdc117d994e6d0426eadd6ba4892"

UBUNTU_URL="https://releases.ubuntu.com/26.04/ubuntu-26.04.1-desktop-amd64.iso"
UBUNTU_OUT="$ROOT_DIR/vm/iso/ubuntu-26.04.1-desktop-amd64.iso"
UBUNTU_SHA="601e30fbf5d97759367c632e2c33630665039b7e2158fd068403da3ccf1bda1f"

DO_PROT01=0
DO_PROT02=0
DO_UBUNTU=0
DO_BUILD_LATEST=0

if [[ $# -eq 0 ]]; then
    DO_PROT01=1; DO_PROT02=1; DO_UBUNTU=1
else
    for arg in "$@"; do
        case "$arg" in
            --all) DO_PROT01=1; DO_PROT02=1; DO_UBUNTU=1 ;;
            --prot01) DO_PROT01=1 ;;
            --prot02) DO_PROT02=1 ;;
            --ubuntu) DO_UBUNTU=1 ;;
            --build-latest) DO_PROT01=1; DO_BUILD_LATEST=1 ;;
            *) echo "Usage: $0 [--all|--prot01|--prot02|--ubuntu|--build-latest]" >&2; exit 2 ;;
        esac
    done
fi

restore_split_release() {
    local tag="$1"
    local prefix="$2"
    local out_path="$3"
    local expected_sha="$4"

    if [[ -f "$out_path" ]] && echo "$expected_sha  $out_path" | sha256sum -c - >/dev/null 2>&1; then
        echo "Already present and verified: $out_path"
        return 0
    fi

    mkdir -p "$(dirname "$out_path")"
    local tmp_dir
    tmp_dir="$(mktemp -d /tmp/jos-restore.XXXXXX)"
    trap 'rm -rf "$tmp_dir"' RETURN

    echo "=== Downloading split release '$tag' from github.com/$REPO ==="
    for part in aa ab ac; do
        local fname="${prefix}.part.${part}"
        local url="https://github.com/${REPO}/releases/download/${tag}/${fname}"
        echo "  Fetching $fname ..."
        curl -fL --retry 3 --continue-at - -o "$tmp_dir/$fname" "$url"
    done

    echo "=== Reassembling $out_path ==="
    cat "$tmp_dir/${prefix}.part.aa" "$tmp_dir/${prefix}.part.ab" "$tmp_dir/${prefix}.part.ac" > "$out_path"

    echo "=== Verifying SHA-256 ==="
    echo "$expected_sha  $out_path" | sha256sum -c -
    rm -rf "$tmp_dir"
    trap - RETURN
}

if [[ "$DO_PROT01" -eq 1 ]]; then
    restore_split_release "prot01" "J_OS-stable-Prot01-amd64.iso" "$PROT01_OUT" "$PROT01_SHA"
fi

if [[ "$DO_PROT02" -eq 1 ]]; then
    restore_split_release "prot02" "J_OS-prot02-amd64.iso" "$PROT02_OUT" "$PROT02_SHA"
fi

if [[ "$DO_UBUNTU" -eq 1 ]]; then
    mkdir -p "$(dirname "$UBUNTU_OUT")"
    if [[ -f "$UBUNTU_OUT" ]] && echo "$UBUNTU_SHA  $UBUNTU_OUT" | sha256sum -c - >/dev/null 2>&1; then
        echo "Already present and verified: $UBUNTU_OUT"
    else
        echo "=== Downloading official Ubuntu 26.04.1 Desktop ISO ==="
        curl -fL --retry 3 --continue-at - -o "$UBUNTU_OUT" "$UBUNTU_URL"
        echo "$UBUNTU_SHA  $UBUNTU_OUT" | sha256sum -c -
    fi
fi

echo "=== All requested ISOs restored and verified ==="

if [[ "$DO_BUILD_LATEST" -eq 1 ]]; then
    LATEST_DEB="$ROOT_DIR/prot05/jos_prot05.deb"
    LATEST_ISO="$ROOT_DIR/prot05/J_OS-prot05-amd64.iso"
    echo "=== Re-baking bootable J_OS ISO with newest deb ($LATEST_DEB) ==="
    sudo python3 "$ROOT_DIR/scripts/bake-jos-iso.py" \
        --source-iso "$PROT01_OUT" \
        --deb "$LATEST_DEB" \
        --output "$LATEST_ISO"
fi
