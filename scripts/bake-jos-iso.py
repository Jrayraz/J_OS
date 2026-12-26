#!/usr/bin/env python3
"""Minimal fast-layer ISO re-bake for the latest J_OS Debian package.

Starts from J_OS-stable-Prot01-amd64.iso (untouched, read-only) and upgrades the
embedded J_OS .deb to the latest build (default: prot05/jos_prot05.deb):
  1. Upgrades j-os-desktop (and installs any new Ubuntu dependencies via apt-get
     inside the overlay chroot, falling back to dpkg -i if offline) inside
     casper/ubuntu-server-minimal.ubuntu-server.j-os.squashfs while leaving
     Ubuntu Desktop, Chrome, Chrome Beta, and Prot01 base layers intact.
  2. Replaces /j-os/j-os-desktop_2.0.6_all.deb with /j-os/<latest-deb> and
     updates the matching cp line in Subiquity user-data inside
     casper/ubuntu-server-minimal.ubuntu-server.installer.generic.custom.squashfs.
  3. Repacks the hybrid BIOS+EFI ISO with xorriso using Prot01's exact El Torito/GPT
     boot parameters into prot05/J_OS-prot05-amd64.iso (or --output).

Usage:
  sudo python3 scripts/bake-jos-iso.py
  sudo python3 scripts/bake-jos-iso.py --deb prot05/jos_prot05.deb --output prot05/J_OS-prot05-amd64.iso
"""

import argparse
import hashlib
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SOURCE_ISO = os.path.join(REPO_ROOT, "J_OS-stable-Prot01-amd64.iso")
DEB_PATH = os.path.join(REPO_ROOT, "prot05", "jos_prot05.deb")
OUTPUT_ISO = os.path.join(REPO_ROOT, "prot05", "J_OS-prot05-amd64.iso")
TARGET_UID = int(os.environ.get("SUDO_UID", "1000") or 1000)
TARGET_GID = int(os.environ.get("SUDO_GID", "1000") or 1000)

LAYER_STEM = "ubuntu-server-minimal.ubuntu-server.j-os"
CUSTOM_STEM = "ubuntu-server-minimal.ubuntu-server.installer.generic.custom"


def run(cmd, **kwargs):
    print(f"+ {' '.join(cmd)}", flush=True)
    return subprocess.run(cmd, check=True, **kwargs)


def chroot_run(rootfs, cmd):
    env = os.environ.copy()
    env.update({
        "DEBIAN_FRONTEND": "noninteractive",
        "NEEDRESTART_MODE": "l",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
    })
    return run(["chroot", rootfs] + cmd, env=env)


def detect_squashfs_comp(sq_path):
    cp = subprocess.run(["unsquashfs", "-s", sq_path], capture_output=True, text=True, check=True)
    m = re.search(r"^Compression\s+(\S+)", cp.stdout, re.MULTILINE)
    return m.group(1).strip() if m else "zstd"


def md5_file(path):
    h = hashlib.md5()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def dir_size_bytes(path):
    cp = subprocess.run(["du", "-sb", path], capture_output=True, text=True, check=True)
    return int(cp.stdout.split()[0])


def umount_list(mounts):
    for m in reversed(mounts):
        try:
            run(["umount", m])
        except subprocess.CalledProcessError:
            subprocess.run(["umount", "-l", m], check=False)


def parse_args():
    parser = argparse.ArgumentParser(
        description="Re-bake a bootable J_OS ISO from Prot01 base ISO using the newest J_OS .deb."
    )
    parser.add_argument(
        "--source-iso",
        default=SOURCE_ISO,
        help=f"Base Prot01 ISO path (default: {SOURCE_ISO})",
    )
    parser.add_argument(
        "--deb",
        default=DEB_PATH,
        help=f"Newest J_OS .deb package to bake into the ISO (default: {DEB_PATH})",
    )
    parser.add_argument(
        "--output",
        default=OUTPUT_ISO,
        help=f"Output bootable ISO path (default: {OUTPUT_ISO})",
    )
    return parser.parse_args()


def main():
    args = parse_args()
    source_iso = os.path.abspath(args.source_iso)
    deb_path = os.path.abspath(args.deb)
    output_iso = os.path.abspath(args.output)

    if os.geteuid() != 0:
        sys.exit("ERROR: bake-jos-iso.py must run as root (use sudo).")
    if not os.path.isfile(source_iso):
        sys.exit(
            f"ERROR: Missing base source ISO: {source_iso}\n"
            f"Run ./restore-isos.sh --prot01 first to download and verify it."
        )
    if not os.path.isfile(deb_path):
        sys.exit(f"ERROR: Missing J_OS .deb package: {deb_path}")

    os.makedirs("/var/tmp/j-os-iso-build", exist_ok=True)
    work_root = tempfile.mkdtemp(prefix="bake-", dir="/var/tmp/j-os-iso-build")
    mounts = []

    try:
        iso_mnt = os.path.join(work_root, "iso_mnt")
        l0_mnt = os.path.join(work_root, "l0")
        l1_mnt = os.path.join(work_root, "l1")
        upper = os.path.join(work_root, "upper")
        ov_work = os.path.join(work_root, "ov_work")
        target = os.path.join(work_root, "target")
        new_iso_tree = os.path.join(work_root, "new_iso")
        custom_root = os.path.join(work_root, "custom_root")
        for d in (iso_mnt, l0_mnt, l1_mnt, ov_work, target):
            os.makedirs(d, exist_ok=True)

        # 1. Mount Prot01 ISO read-only
        run(["mount", "-o", "loop,ro", source_iso, iso_mnt])
        mounts.append(iso_mnt)

        src_casper = os.path.join(iso_mnt, "casper")
        src_l0 = os.path.join(src_casper, "ubuntu-server-minimal.squashfs")
        src_l1 = os.path.join(src_casper, "ubuntu-server-minimal.ubuntu-server.squashfs")
        src_jos = os.path.join(src_casper, f"{LAYER_STEM}.squashfs")
        src_custom = os.path.join(src_casper, f"{CUSTOM_STEM}.squashfs")

        jos_comp = detect_squashfs_comp(src_jos)
        custom_comp = detect_squashfs_comp(src_custom)
        print(f"=== Detected Prot01 squashfs compression: j-os={jos_comp}, custom={custom_comp} ===", flush=True)

        # 2. Extract Prot01's j-os.squashfs directly into upperdir (preserves every Prot01 package/file)
        print("=== Unpacking Prot01 j-os.squashfs layer ===", flush=True)
        run(["unsquashfs", "-d", upper, src_jos])

        # 3. Mount L0 + L1 underneath upperdir to chroot-upgrade j-os-desktop to the latest deb
        run(["mount", "-o", "loop,ro", src_l0, l0_mnt])
        mounts.append(l0_mnt)
        run(["mount", "-o", "loop,ro", src_l1, l1_mnt])
        mounts.append(l1_mnt)
        run(["mount", "-t", "overlay", "overlay", "-o", f"lowerdir={l1_mnt}:{l0_mnt},upperdir={upper},workdir={ov_work}", target])
        mounts.append(target)

        api_mounts = []
        policy_rc = os.path.join(target, "usr", "sbin", "policy-rc.d")
        deb_name = os.path.basename(deb_path)
        deb_in_chroot = os.path.join(target, "tmp", deb_name)
        resolv_dst = os.path.join(target, "etc", "resolv.conf")
        resolv_bak = os.path.join(work_root, "resolv.conf.bak")
        resolv_was_symlink = False
        resolv_link_target = None
        resolv_replaced = False

        try:
            for fstype, src, rel, opts in [
                ("devtmpfs", "udev", "dev", "mode=0755,nosuid"),
                ("devpts", "devpts", "dev/pts", "gid=5,mode=620"),
                ("proc", "proc", "proc", None),
                ("sysfs", "sysfs", "sys", None),
                ("tmpfs", "tmpfs", "run", "mode=0755,nosuid,nodev"),
            ]:
                dst = os.path.join(target, rel)
                os.makedirs(dst, exist_ok=True)
                cmd = ["mount", "-t", fstype]
                if opts:
                    cmd += ["-o", opts]
                cmd += [src, dst]
                run(cmd)
                api_mounts.append(dst)

            # Temporarily provide host DNS inside chroot so apt-get can fetch any new Prot05 deps
            if os.path.isfile("/etc/resolv.conf"):
                if os.path.islink(resolv_dst):
                    resolv_was_symlink = True
                    resolv_link_target = os.readlink(resolv_dst)
                    os.unlink(resolv_dst)
                elif os.path.isfile(resolv_dst):
                    shutil.copy2(resolv_dst, resolv_bak)
                shutil.copyfile("/etc/resolv.conf", resolv_dst)
                resolv_replaced = True

            # Prevent daemon starts inside chroot
            with open(policy_rc, "w", encoding="utf-8") as fh:
                fh.write("#!/bin/sh\nexit 101\n")
            os.chmod(policy_rc, 0o755)

            shutil.copy2(deb_path, deb_in_chroot)
            os.chmod(deb_in_chroot, 0o644)

            print(f"=== Upgrading j-os-desktop in chroot with {deb_name} ===", flush=True)
            try:
                chroot_run(target, ["apt-get", "update"])
                chroot_run(
                    target,
                    [
                        "apt-get", "install", "-y", "--no-install-recommends",
                        "-o", "Dpkg::Options::=--force-confdef",
                        "-o", "Dpkg::Options::=--force-confold",
                        f"/tmp/{deb_name}",
                    ],
                )
                chroot_run(target, ["apt-get", "clean"])
            except subprocess.CalledProcessError:
                print("WARNING: apt-get install failed in chroot (offline?); falling back to dpkg -i ...", flush=True)
                chroot_run(target, ["dpkg", "-i", f"/tmp/{deb_name}"])

            chroot_run(target, ["glib-compile-schemas", "/usr/share/glib-2.0/schemas"])
            chroot_run(target, ["dconf", "update"])

            print("=== Verifying latest J_OS package inside chroot ===", flush=True)
            chroot_run(
                target,
                [
                    "bash", "-c",
                    "dpkg-query -W -f='j-os-desktop=${Version}\\n' j-os-desktop && "
                    "EXT=/usr/share/gnome-shell/extensions/jonathan-desktop@j-os && "
                    "test -f \"$EXT/widgets/desktopSwitcher.js\" && "
                    "test -f \"$EXT/widgets/clockCalendar.js\" && "
                    "test -f \"$EXT/widgets/controlCenter.js\" && "
                    "test -f \"$EXT/lib/desktopAppGroups.js\" && "
                    "test -f \"$EXT/lib/appGroupsStore.js\" && "
                    "test -x \"$EXT/pulse-bootstrap-helper.py\" && "
                    "test -x \"$EXT/pulse-news-server.py\" && "
                    "test -x \"$EXT/clock-calendar-helper.py\" && "
                    "test -x \"$EXT/memory-manager-helper.py\" && "
                    "test -x \"$EXT/network-manager-helper.py\" && "
                    "test -x \"$EXT/system-debugger-helper.py\" && "
                    "test -x \"$EXT/systemd-manager-helper.py\" && "
                    "test -x \"$EXT/cron-manager-helper.py\" && "
                    "test -x \"$EXT/system-update-helper.py\" && "
                    "test -x \"$EXT/cpu-tuner-helper.py\" && "
                    "test -x \"$EXT/security-vault-helper.py\" && "
                    "test -x \"$EXT/hardware-inspector-helper.py\" && "
                    "test -x \"$EXT/jonathan-dar-helper.py\" && "
                    "test -x \"$EXT/alarm-alert-helper.py\" && "
                    "test -x /usr/bin/j-os-pulse-webapp && "
                    "test -x /usr/bin/j-os-pulse-bootstrap && "
                    "test -x /usr/bin/j-os-pulse-server && "
                    "test -x /usr/bin/j-os-onboard && "
                    "test -x /usr/bin/j-os-alarm-alert && "
                    "test -x /usr/bin/j-os-net-ctl && "
                    "test -x /usr/bin/j-os-systemd-ctl && "
                    "test -x /usr/bin/j-os-cron-ctl && "
                    "test -x /usr/bin/j-os-update-ctl && "
                    "test -x /usr/bin/j-os-cpu-ctl && "
                    "test -x /usr/bin/j-os-cpu-tuner && "
                    "test -x /usr/bin/j-os-security-vault && "
                    "test -x /usr/bin/j-os-hw-ctl && "
                    "test -x /usr/bin/j-os-hw-inspector && "
                    "test -x /usr/bin/j-os-radar && "
                    "test -f \"$EXT/schemas/gschemas.compiled\" && "
                    "test -s /etc/dconf/db/jos && "
                    "grep -Fxq 'system-db:jos' /etc/dconf/profile/user && "
                    "which google-chrome-stable google-chrome-beta && "
                    "python3 -c 'import psutil, requests, gi; gi.require_version(\"Gtk\",\"4.0\"); gi.require_version(\"Adw\",\"1\"); gi.require_version(\"Vte\",\"3.91\"); gi.require_version(\"Secret\",\"1\"); from gi.repository import Gtk, Adw, Vte, Secret; print(\"PYGI+DEPS OK\")'",
                ],
            )

            manifest_text = subprocess.run(
                ["chroot", target, "dpkg-query", "-W", "--showformat=${Package}\t${Version}\n"],
                check=True, capture_output=True, text=True,
            ).stdout

            for p in (deb_in_chroot, policy_rc):
                if os.path.lexists(p):
                    os.unlink(p)
        finally:
            if resolv_replaced:
                if os.path.lexists(resolv_dst):
                    os.unlink(resolv_dst)
                if resolv_was_symlink and resolv_link_target:
                    os.symlink(resolv_link_target, resolv_dst)
                elif os.path.isfile(resolv_bak):
                    shutil.copy2(resolv_bak, resolv_dst)
            umount_list(api_mounts)

        # Measure full unpacked size of target (for casper .size & install-sources.yaml)
        unpacked_size = dir_size_bytes(target)

        # Unmount overlay + L1 + L0 before repacking upperdir
        umount_list([l0_mnt, l1_mnt, target])
        mounts = [iso_mnt]

        # Guard against Subiquity /cdrom FileExistsError (Prot01 critical fix)
        cdrom_in_upper = os.path.join(upper, "cdrom")
        if os.path.exists(cdrom_in_upper):
            shutil.rmtree(cdrom_in_upper)

        # 4. Copy ISO tree to staging (excluding the 2 squashfs files + old deb we're replacing)
        print("=== Staging ISO tree ===", flush=True)
        run([
            "rsync", "-a",
            f"--exclude=/casper/{LAYER_STEM}.squashfs",
            f"--exclude=/casper/{CUSTOM_STEM}.squashfs",
            "--exclude=/j-os/",
            f"{iso_mnt}/", f"{new_iso_tree}/",
        ])

        # Copy latest deb into /j-os/
        new_jos_dir = os.path.join(new_iso_tree, "j-os")
        os.makedirs(new_jos_dir, exist_ok=True)
        shutil.copy2(deb_path, os.path.join(new_jos_dir, deb_name))
        os.chmod(os.path.join(new_jos_dir, deb_name), 0o644)

        # 5. Repack upgraded j-os.squashfs (matching Prot01 compression & -e cdrom)
        new_jos_sq = os.path.join(new_iso_tree, "casper", f"{LAYER_STEM}.squashfs")
        sq_cmd = ["mksquashfs", upper, new_jos_sq, "-noappend", "-e", "cdrom"]
        if jos_comp == "zstd":
            sq_cmd += ["-comp", "zstd", "-Xcompression-level", "1"]
        else:
            sq_cmd += ["-comp", jos_comp]
        print("=== Packing upgraded j-os.squashfs ===", flush=True)
        run(sq_cmd)

        # Update .size & .manifest files for j-os layer
        with open(os.path.join(new_iso_tree, "casper", f"{LAYER_STEM}.size"), "w", encoding="utf-8") as fh:
            fh.write(f"{unpacked_size}\n")
        for mname in (f"{LAYER_STEM}.manifest", f"{LAYER_STEM}.manifest.full"):
            with open(os.path.join(new_iso_tree, "casper", mname), "w", encoding="utf-8") as fh:
                fh.write(manifest_text)

        # Update ONLY the size field of j-os-desktop in casper/install-sources.yaml
        inst_src = os.path.join(new_iso_tree, "casper", "install-sources.yaml")
        with open(inst_src, "r", encoding="utf-8") as fh:
            src_yaml = fh.read()
        src_yaml_new = re.sub(
            r"(path:\s*ubuntu-server-minimal\.ubuntu-server\.j-os\.squashfs\s*\n\s*size:\s*)\d+",
            rf"\g<1>{unpacked_size}",
            src_yaml,
            count=1,
        )
        with open(inst_src, "w", encoding="utf-8") as fh:
            fh.write(src_yaml_new)

        # 6. Update ONLY the deb copy filename inside custom.squashfs user-data
        print(f"=== Updating deb reference in custom.squashfs user-data -> {deb_name} ===", flush=True)
        run(["unsquashfs", "-d", custom_root, src_custom])
        ud_path = os.path.join(custom_root, "var", "lib", "cloud", "seed", "nocloud", "user-data")
        with open(ud_path, "r", encoding="utf-8") as fh:
            ud_text = fh.read()
        if "j-os-desktop_*.deb" in ud_text:
            ud_new = ud_text.replace("j-os-desktop_*.deb", deb_name)
        elif re.search(r"/j-os/[^\s\"']+\.deb", ud_text):
            ud_new = re.sub(r"(/j-os/)[^\s\"']+\.deb", rf"\g<1>{deb_name}", ud_text)
        else:
            raise RuntimeError("Expected J_OS .deb reference not found in Prot01 user-data")
        with open(ud_path, "w", encoding="utf-8") as fh:
            fh.write(ud_new)

        new_custom_sq = os.path.join(new_iso_tree, "casper", f"{CUSTOM_STEM}.squashfs")
        run(["mksquashfs", custom_root, new_custom_sq, "-noappend", "-comp", custom_comp])

        # Refresh md5sum.txt entries for any modified files that already appear in it
        md5_path = os.path.join(new_iso_tree, "md5sum.txt")
        if os.path.isfile(md5_path):
            updated_lines = []
            with open(md5_path, "r", encoding="utf-8") as fh:
                for line in fh:
                    m = re.match(r"^([0-9a-f]{32})\s+\./(.+)$", line.rstrip("\n"))
                    if m:
                        rel = m.group(2)
                        fpath = os.path.join(new_iso_tree, rel)
                        if os.path.isfile(fpath):
                            if rel.startswith(f"casper/{LAYER_STEM}") or rel.startswith(f"casper/{CUSTOM_STEM}") or rel == "casper/install-sources.yaml":
                                updated_lines.append(f"{md5_file(fpath)}  ./{rel}\n")
                            else:
                                updated_lines.append(line)
                    else:
                        updated_lines.append(line)
            with open(md5_path, "w", encoding="utf-8") as fh:
                fh.writelines(updated_lines)

        # Unmount source ISO before xorriso reads its MBR/EFI boot partitions
        umount_list(mounts)
        mounts = []

        # 7. Extract exact El Torito/GPT boot flags from Prot01 ISO & repack with xorriso
        rep = subprocess.run(
            ["xorriso", "-indev", source_iso, "-report_el_torito", "as_mkisofs"],
            capture_output=True, text=True, check=True,
        ).stdout
        boot_flags = []
        for ln in rep.splitlines():
            ln = ln.strip()
            if ln:
                boot_flags.extend(shlex.split(ln))

        tmp_out_iso = os.path.join(work_root, os.path.basename(output_iso))
        print("=== Repacking hybrid BIOS+EFI ISO with xorriso ===", flush=True)
        run(["xorriso", "-as", "mkisofs"] + boot_flags + ["-o", tmp_out_iso, new_iso_tree])

        os.makedirs(os.path.dirname(output_iso), exist_ok=True)
        print(f"=== Moving final ISO to {output_iso} ===", flush=True)
        shutil.move(tmp_out_iso, output_iso)
        os.chown(output_iso, TARGET_UID, TARGET_GID)
        os.chmod(output_iso, 0o644)

        sha = hashlib.sha256()
        with open(output_iso, "rb") as fh:
            for chunk in iter(lambda: fh.read(4 * 1024 * 1024), b""):
                sha.update(chunk)
        print(f"=== DONE: {output_iso} ===", flush=True)
        print(f"DEB:    {deb_path}", flush=True)
        print(f"SIZE:   {os.path.getsize(output_iso)} bytes", flush=True)
        print(f"SHA256: {sha.hexdigest()}", flush=True)
    finally:
        umount_list(mounts)
        shutil.rmtree(work_root, ignore_errors=True)


if __name__ == "__main__":
    main()
