#!/usr/bin/env bash
set -Eeuo pipefail

VM_DIR="/home/jrrosenbum/J_OS/vm"
DISK="$VM_DIR/ubuntu-jos-test-30g.qcow2"
ISO="$VM_DIR/iso/ubuntu-26.04.1-desktop-amd64.iso"
DEB_IMG="$VM_DIR/jos-debs-usb.img"
OVMF_CODE="/usr/share/OVMF/OVMF_CODE_4M.fd"
OVMF_VARS_SRC="/usr/share/OVMF/OVMF_VARS_4M.fd"
OVMF_VARS="$VM_DIR/OVMF_VARS_4M.fd"

RAM_MB="${JOS_VM_RAM:-3072}"
CPUS="${JOS_VM_CPUS:-4}"
ATTACH_ISO=1
RECREATE=0

for arg in "$@"; do
    case "$arg" in
        --recreate) RECREATE=1 ;;
        --installed|--no-iso) ATTACH_ISO=0 ;;
        -h|--help)
            echo "Usage: $0 [--recreate] [--installed|--no-iso]"
            echo "  --recreate   Wipe and recreate the 30GB qcow2 disk & UEFI vars"
            echo "  --installed  Boot directly from the 30GB qcow2 disk without the ISO"
            exit 0
            ;;
        *)
            echo "Unknown option: $arg" >&2
            exit 2
            ;;
    esac
done

if [[ "$RECREATE" -eq 1 || ! -f "$DISK" ]]; then
    rm -f "$DISK" "$OVMF_VARS"
    qemu-img create -f qcow2 "$DISK" 30G
fi

if [[ ! -f "$OVMF_VARS" ]]; then
    cp "$OVMF_VARS_SRC" "$OVMF_VARS"
fi

ARGS=(
    -name "J_OS Ubuntu 26.04.1 Test VM"
    -machine q35,accel=kvm
    -cpu host
    -smp "$CPUS"
    -m "$RAM_MB"
    -drive "if=pflash,format=raw,readonly=on,file=$OVMF_CODE"
    -drive "if=pflash,format=raw,file=$OVMF_VARS"
    -drive "if=virtio,format=qcow2,cache=writeback,file=$DISK"
    -device virtio-vga,xres=1920,yres=1080
    -display gtk,show-cursor=on
    -device qemu-xhci,id=xhci
    -device usb-tablet,bus=xhci.0
    -device intel-hda
    -device hda-duplex
    -netdev "user,id=net0,hostfwd=tcp:127.0.0.1:2222-:22"
    -device virtio-net-pci,netdev=net0
)

if [[ -f "$DEB_IMG" ]]; then
    ARGS+=(
        -drive "if=none,id=josdebs,format=raw,readonly=on,file=$DEB_IMG"
        -device usb-storage,bus=xhci.0,drive=josdebs,removable=on
    )
fi

if [[ "$ATTACH_ISO" -eq 1 ]]; then
    if [[ ! -f "$ISO" ]]; then
        echo "ERROR: Ubuntu ISO not found at $ISO" >&2
        exit 1
    fi
    ARGS+=(-cdrom "$ISO")
fi

exec qemu-system-x86_64 "${ARGS[@]}"
