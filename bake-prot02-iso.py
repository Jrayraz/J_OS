#!/usr/bin/env python3
"""Minimal fast-layer ISO re-bake for J_OS-prot02.

Starts from J_OS-stable-Prot01-amd64.iso (untouched, read-only) and changes ONLY
the embedded J_OS .deb from Prot01 (j-os-desktop_2.0.6_all.deb) to Prot02
(J_OS-prot02-all.deb):
  1. Upgrades j-os-desktop inside casper/ubuntu-server-minimal.ubuntu-server.j-os.squashfs
     using J_OS-prot02-all.deb (leaving all Ubuntu Desktop, Chrome, Chrome Beta,
     GNOME extensions, and Python GI packages from Prot01 untouched).
  2. Replaces /j-os/j-os-desktop_2.0.6_all.deb with /j-os/J_OS-prot02-all.deb and
     updates the matching cp line in Subiquity user-data inside
     casper/ubuntu-server-minimal.ubuntu-server.installer.generic.custom.squashfs.
  3. Repacks the hybrid BIOS+EFI ISO with xorriso using Prot01's exact El Torito/GPT
     boot parameters into J_OS-prot02/J_OS-prot02-amd64.iso.
"""

import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile

SOURCE_ISO = "/home/jrrosenbum/J_OS/J_OS-stable-Prot01-amd64.iso"
DEB_PATH = "/home/jrrosenbum/J_OS/J_OS-prot02/J_OS-prot02-all.deb"
OUTPUT_ISO = "/home/jrrosenbum/J_OS/J_OS-prot02/J_OS-prot02-amd64.iso"
TARGET_UID = 1000
TARGET_GID = 1000

LAYER_STEM = "ubuntu-server-minimal.ubuntu-server.j-os"
CUSTOM_STEM = "ubuntu-server-minimal.ubuntu-server.installer.generic.custom"


def run(cmd, **kwargs):
    print(f"+ {' '.join(cmd)}", flush=True)
    return subprocess.run(cmd, check=True, **kwargs)


def chroot_run(rootfs, cmd):
    env = os.environ.copy()
    env.update({
        "DEBIAN_FRONTEND": "noninteractive",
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


def main():
    if os.geteuid() != 0:
        sys.exit("ERROR: bake-prot02-iso.py must run as root.")
    if not os.path.isfile(SOURCE_ISO):
        sys.exit(f"ERROR: Missing source ISO: {SOURCE_ISO}")
    if not os.path.isfile(DEB_PATH):
        sys.exit(f"ERROR: Missing Prot02 deb: {DEB_PATH}")

    os.makedirs("/var/tmp/j-os-prot02-iso-build", exist_ok=True)
    work_root = tempfile.mkdtemp(prefix="bake-", dir="/var/tmp/j-os-prot02-iso-build")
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
        run(["mount", "-o", "loop,ro", SOURCE_ISO, iso_mnt])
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

        # 3. Mount L0 + L1 underneath upperdir to chroot-upgrade ONLY j-os-desktop
        run(["mount", "-o", "loop,ro", src_l0, l0_mnt])
        mounts.append(l0_mnt)
        run(["mount", "-o", "loop,ro", src_l1, l1_mnt])
        mounts.append(l1_mnt)
        run(["mount", "-t", "overlay", "overlay", "-o", f"lowerdir={l1_mnt}:{l0_mnt},upperdir={upper},workdir={ov_work}", target])
        mounts.append(target)

        api_mounts = []
        policy_rc = os.path.join(target, "usr", "sbin", "policy-rc.d")
        deb_name = os.path.basename(DEB_PATH)
        deb_in_chroot = os.path.join(target, "tmp", deb_name)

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

            # Prevent daemon starts inside chroot
            with open(policy_rc, "w", encoding="utf-8") as fh:
                fh.write("#!/bin/sh\nexit 101\n")
            os.chmod(policy_rc, 0o755)

            shutil.copy2(DEB_PATH, deb_in_chroot)
            os.chmod(deb_in_chroot, 0o644)

            print(f"=== Upgrading j-os-desktop in chroot with {deb_name} ===", flush=True)
            chroot_run(target, ["dpkg", "-i", f"/tmp/{deb_name}"])
            chroot_run(target, ["glib-compile-schemas", "/usr/share/glib-2.0/schemas"])
            chroot_run(target, ["dconf", "update"])

            print("=== Verifying Prot02 package inside chroot ===", flush=True)
            chroot_run(
                target,
                [
                    "bash", "-c",
                    "dpkg-query -W -f='j-os-desktop=${Version}\\n' j-os-desktop && "
                    "test -f /usr/share/gnome-shell/extensions/jonathan-desktop@j-os/widgets/desktopSwitcher.js && "
                    "test -x /usr/share/gnome-shell/extensions/jonathan-desktop@j-os/pulse-bootstrap-helper.py && "
                    "test -x /usr/share/gnome-shell/extensions/jonathan-desktop@j-os/pulse-news-server.py && "
                    "test -x /usr/bin/j-os-pulse-webapp && "
                    "test -x /usr/bin/j-os-pulse-bootstrap && "
                    "test -x /usr/bin/j-os-pulse-server && "
                    "test -x /usr/bin/j-os-onboard && "
                    "test -f /usr/share/gnome-shell/extensions/jonathan-desktop@j-os/schemas/gschemas.compiled && "
                    "test -s /etc/dconf/db/jos && "
                    "grep -Fxq 'system-db:jos' /etc/dconf/profile/user && "
                    "which google-chrome-stable google-chrome-beta && "
                    "python3 -c 'import gi; gi.require_version(\"Gtk\",\"4.0\"); gi.require_version(\"Adw\",\"1\"); gi.require_version(\"Vte\",\"3.91\"); from gi.repository import Gtk, Adw, Vte; print(\"PYGI OK\")'",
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

        # 4. Copy ISO tree to NVMe staging (excluding the 2 squashfs files + old deb we're replacing)
        print("=== Staging ISO tree on NVMe ===", flush=True)
        run([
            "rsync", "-a",
            f"--exclude=/casper/{LAYER_STEM}.squashfs",
            f"--exclude=/casper/{CUSTOM_STEM}.squashfs",
            "--exclude=/j-os/",
            f"{iso_mnt}/", f"{new_iso_tree}/",
        ])

        # Copy Prot02 deb into /j-os/
        new_jos_dir = os.path.join(new_iso_tree, "j-os")
        os.makedirs(new_jos_dir, exist_ok=True)
        shutil.copy2(DEB_PATH, os.path.join(new_jos_dir, deb_name))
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
        print("=== Updating deb reference in custom.squashfs user-data ===", flush=True)
        run(["unsquashfs", "-d", custom_root, src_custom])
        ud_path = os.path.join(custom_root, "var", "lib", "cloud", "seed", "nocloud", "user-data")
        with open(ud_path, "r", encoding="utf-8") as fh:
            ud_text = fh.read()
        if "j-os-desktop_*.deb" not in ud_text:
            raise RuntimeError("Expected 'j-os-desktop_*.deb' line not found in Prot01 user-data")
        ud_new = ud_text.replace("j-os-desktop_*.deb", deb_name)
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
            ["xorriso", "-indev", SOURCE_ISO, "-report_el_torito", "as_mkisofs"],
            capture_output=True, text=True, check=True,
        ).stdout
        import shlex
        boot_flags = []
        for ln in rep.splitlines():
            ln = ln.strip()
            if ln:
                boot_flags.extend(shlex.split(ln))

        tmp_out_iso = os.path.join(work_root, "J_OS-prot02-amd64.iso")
        print("=== Repacking hybrid BIOS+EFI ISO with xorriso ===", flush=True)
        run(["xorriso", "-as", "mkisofs"] + boot_flags + ["-o", tmp_out_iso, new_iso_tree])

        print(f"=== Moving final ISO to {OUTPUT_ISO} ===", flush=True)
        shutil.move(tmp_out_iso, OUTPUT_ISO)
        os.chown(OUTPUT_ISO, TARGET_UID, TARGET_GID)
        os.chmod(OUTPUT_ISO, 0o644)

        sha = hashlib.sha256()
        with open(OUTPUT_ISO, "rb") as fh:
            for chunk in iter(lambda: fh.read(4 * 1024 * 1024), b""):
                sha.update(chunk)
        print(f"=== DONE: {OUTPUT_ISO} ===", flush=True)
        print(f"SIZE:   {os.path.getsize(OUTPUT_ISO)} bytes", flush=True)
        print(f"SHA256: {sha.hexdigest()}", flush=True)
    finally:
        umount_list(mounts)
        shutil.rmtree(work_root, ignore_errors=True)


if __name__ == "__main__":
    main()
