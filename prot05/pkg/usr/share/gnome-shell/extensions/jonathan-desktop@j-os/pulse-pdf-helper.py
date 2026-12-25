#!/usr/bin/env python3
"""J_OS PULSE Background Article-to-PDF Saver (prot05).

Workflow:
  1. Pops up a native GTK4 Save File dialog so the user chooses destination folder
     and filename (pre-populated with a clean sanitized article title + .pdf).
  2. Immediately closes the dialog and renders/prints the article completely in
     the background using headless Chromium/Chrome/Edge controlled via localhost
     Chrome DevTools Protocol (CDP `Page.printToPDF`, pure Python stdlib):
       - Waits for `Page.loadEventFired`, OR `Page.domContentEventFired` + 4s
         paint settle (hard cap 18s) so hung third-party ad/tracker scripts on
         news websites can NEVER stall or time out PDF generation.
       - Runs inside an isolated temp `--user-data-dir` and tears down the full
         process group cleanly so it never opens a visible browser window or
         touches the user's running browser session.
  3. Sends a desktop notification with the saved PDF size and path.

Usage:
  pulse-pdf-helper.py --url <http(s)://...> [--title <title>] [--source <source>] [--dest <path>]
"""

import argparse
import base64
import json
import os
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request


def sanitize_filename(source: str, title: str) -> str:
    raw = f"{source} - {title}" if source and title else (title or source or "pulse-article")
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", raw)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .-")
    if not cleaned:
        cleaned = "pulse-article"
    if len(cleaned) > 90:
        cleaned = cleaned[:90].rstrip(" .-")
    if not cleaned.lower().endswith(".pdf"):
        cleaned += ".pdf"
    return cleaned


def notify(title: str, body: str):
    try:
        subprocess.Popen(
            ["notify-send", "-a", "J_OS PULSE News", str(title), str(body)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        pass


def find_headless_pdf_browser() -> str | None:
    candidates = [
        "/usr/bin/google-chrome-stable",
        "/usr/bin/google-chrome",
        "/usr/bin/microsoft-edge-stable",
        "/usr/bin/microsoft-edge",
        "/usr/bin/google-chrome-beta",
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
        "/usr/bin/brave-browser",
        shutil.which("google-chrome-stable"),
        shutil.which("google-chrome"),
        shutil.which("microsoft-edge-stable"),
        shutil.which("chromium"),
    ]
    for c in candidates:
        if c and os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    return None


class _LocalCDPWebSocket:
    """Minimal RFC 6455 WebSocket client over 127.0.0.1 using Python stdlib only."""

    def __init__(self, ws_url: str, timeout: float = 15.0):
        u = urllib.parse.urlsplit(ws_url)
        self._sock = socket.create_connection((u.hostname, u.port), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {u.path or '/'} HTTP/1.1\r\n"
            f"Host: {u.hostname}:{u.port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        ).encode("ascii")
        self._sock.sendall(req)
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise ConnectionError("CDP WebSocket handshake closed unexpectedly")
            buf += chunk
        hdr_bytes, rest = buf.split(b"\r\n\r\n", 1)
        status_line = hdr_bytes.split(b"\r\n", 1)[0].decode("ascii", errors="replace")
        if " 101 " not in status_line:
            raise ConnectionError(f"CDP WebSocket upgrade failed: {status_line}")
        self._rx = bytearray(rest)

    def settimeout(self, sec: float):
        self._sock.settimeout(sec)

    def send_json(self, obj: dict):
        payload = json.dumps(obj).encode("utf-8")
        mask = os.urandom(4)
        hdr = bytearray([0x81])
        n = len(payload)
        if n < 126:
            hdr.append(0x80 | n)
        elif n < 65536:
            hdr.append(0x80 | 126)
            hdr.extend(struct.pack("!H", n))
        else:
            hdr.append(0x80 | 127)
            hdr.extend(struct.pack("!Q", n))
        hdr.extend(mask)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self._sock.sendall(bytes(hdr) + masked)

    def _recv_exact(self, n: int) -> bytes:
        while len(self._rx) < n:
            chunk = self._sock.recv(65536)
            if not chunk:
                raise EOFError("CDP WebSocket closed")
            self._rx.extend(chunk)
        out = bytes(self._rx[:n])
        del self._rx[:n]
        return out

    def recv_json(self) -> dict:
        frag_buf = bytearray()
        frag_opcode = 0
        while True:
            b1, b2 = self._recv_exact(2)
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            ln = b2 & 0x7F
            if ln == 126:
                ln = struct.unpack("!H", self._recv_exact(2))[0]
            elif ln == 127:
                ln = struct.unpack("!Q", self._recv_exact(8))[0]
            mask_key = self._recv_exact(4) if masked else b""
            data = self._recv_exact(ln)
            if masked:
                data = bytes(b ^ mask_key[i % 4] for i, b in enumerate(data))
            if opcode == 0x8:
                raise EOFError("CDP WebSocket close frame")
            if opcode == 0x9:  # ping -> pong
                self._send_pong(data)
                continue
            if opcode == 0xA:  # unsolicited pong
                continue
            if opcode in (0x1, 0x2):
                if fin and not frag_buf:
                    return json.loads(data.decode("utf-8"))
                frag_opcode = opcode
                frag_buf = bytearray(data)
                continue
            if opcode == 0x0 and frag_opcode in (0x1, 0x2):
                frag_buf.extend(data)
                if fin:
                    payload = bytes(frag_buf)
                    frag_buf.clear()
                    frag_opcode = 0
                    return json.loads(payload.decode("utf-8"))

    def _send_pong(self, data: bytes):
        mask = os.urandom(4)
        n = min(len(data), 125)
        hdr = bytes([0x8A, 0x80 | n]) + mask
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(data[:n]))
        try:
            self._sock.sendall(hdr + masked)
        except OSError:
            pass

    def close(self):
        try:
            self._sock.close()
        except OSError:
            pass


def _print_via_cdp(browser: str, url: str, prof_dir: str) -> bytes:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        dbg_port = s.getsockname()[1]

    proc = subprocess.Popen(
        [
            browser,
            "--headless=new",
            "--disable-gpu",
            "--disable-extensions",
            "--no-first-run",
            "--no-default-browser-check",
            "--mute-audio",
            f"--user-data-dir={prof_dir}",
            f"--remote-debugging-port={dbg_port}",
            "about:blank",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    ws = None
    try:
        ws_url = None
        for _ in range(80):
            try:
                raw = urllib.request.urlopen(f"http://127.0.0.1:{dbg_port}/json/list", timeout=1).read()
                for page in json.loads(raw):
                    if page.get("type") == "page" and page.get("webSocketDebuggerUrl"):
                        ws_url = page["webSocketDebuggerUrl"]
                        break
                if ws_url:
                    break
            except Exception:
                time.sleep(0.1)
        if not ws_url:
            raise RuntimeError("Headless browser debugging port did not become ready")

        ws = _LocalCDPWebSocket(ws_url, timeout=15.0)
        ws.send_json({"id": 1, "method": "Page.enable"})
        ws.send_json({"id": 2, "method": "Page.navigate", "params": {"url": url}})

        # Wait for full load, OR 4s after DOMContentLoaded, capped at 18s total
        # so hung ad/analytics trackers never block PDF printing.
        deadline = time.monotonic() + 18.0
        dom_at = None
        nav_acked = False
        ws.settimeout(1.0)
        while time.monotonic() < deadline:
            try:
                msg = ws.recv_json()
            except socket.timeout:
                if dom_at is not None and time.monotonic() - dom_at >= 3.0:
                    break
                continue
            if msg.get("id") == 2:
                nav_acked = True
                if "error" in msg:
                    raise RuntimeError(str(msg["error"]))
                err_txt = (msg.get("result") or {}).get("errorText")
                if err_txt:
                    raise RuntimeError(f"Navigation failed: {err_txt}")
                continue
            method = msg.get("method")
            if method == "Page.loadEventFired" and nav_acked:
                time.sleep(1.0)
                break
            if method == "Page.domContentEventFired" and nav_acked and dom_at is None:
                dom_at = time.monotonic()
                deadline = min(deadline, dom_at + 4.0)

        ws.send_json({
            "id": 3,
            "method": "Page.printToPDF",
            "params": {
                "printBackground": True,
                "marginTop": 0.4,
                "marginBottom": 0.4,
                "marginLeft": 0.4,
                "marginRight": 0.4,
            },
        })
        pdf_deadline = time.monotonic() + 35.0
        ws.settimeout(5.0)
        while time.monotonic() < pdf_deadline:
            try:
                msg = ws.recv_json()
            except socket.timeout:
                continue
            if msg.get("id") == 3:
                if "error" in msg:
                    raise RuntimeError(str(msg["error"]))
                b64 = (msg.get("result") or {}).get("data") or ""
                return base64.b64decode(b64)
        raise TimeoutError("Timed out waiting for CDP Page.printToPDF response")
    finally:
        if ws is not None:
            ws.close()
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except Exception:
            pass
        try:
            proc.wait(timeout=3)
        except Exception:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except Exception:
                pass


def print_url_to_pdf_background(url: str, dest_path: str) -> tuple[bool, str]:
    """Render and print `url` to `dest_path` completely headless in the background."""
    scheme = (urllib.parse.urlsplit(url).scheme or "").lower()
    if scheme not in ("http", "https"):
        return False, "Only http:// and https:// URLs can be saved as PDF."

    browser = find_headless_pdf_browser()
    if not browser:
        return False, "No Chromium-based browser (Chrome, Edge, Chromium) found for background PDF printing."

    dest_path = os.path.abspath(os.path.expanduser(dest_path))
    if not dest_path.lower().endswith(".pdf"):
        dest_path += ".pdf"
    os.makedirs(os.path.dirname(dest_path) or ".", exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="jos-pulse-pdf-", ignore_cleanup_errors=True) as tmp_dir:
        prof_dir = os.path.join(tmp_dir, "profile")
        tmp_pdf = os.path.join(tmp_dir, "output.pdf")

        # Primary: bounded CDP Page.printToPDF (immune to hung ad trackers)
        cdp_err = ""
        try:
            pdf_bytes = _print_via_cdp(browser, url, prof_dir)
            if len(pdf_bytes) >= 256 and pdf_bytes[:5] == b"%PDF-":
                with open(tmp_pdf, "wb") as fh:
                    fh.write(pdf_bytes)
                shutil.move(tmp_pdf, dest_path)
                size_kb = max(1, os.path.getsize(dest_path) // 1024)
                return True, f"Saved {os.path.basename(dest_path)} ({size_kb} KB) to {os.path.dirname(dest_path)}"
            cdp_err = "CDP returned empty/invalid PDF"
        except Exception as exc:
            cdp_err = str(exc)

        # Fallback: direct headless --print-to-pdf with --timeout (no virtual-time-budget)
        prof_fb = os.path.join(tmp_dir, "profile-fb")
        cmd = [
            browser,
            "--headless=new",
            "--disable-gpu",
            "--disable-extensions",
            "--no-first-run",
            "--no-default-browser-check",
            "--mute-audio",
            f"--user-data-dir={prof_fb}",
            "--timeout=20000",
            "--no-pdf-header-footer",
            f"--print-to-pdf={tmp_pdf}",
            url,
        ]
        fb_stderr = ""
        fb_rc = -1
        fb_proc = None
        try:
            fb_proc = subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
            _, fb_stderr = fb_proc.communicate(timeout=35)
            fb_rc = fb_proc.returncode
        except subprocess.TimeoutExpired:
            if fb_proc is not None:
                try:
                    os.killpg(fb_proc.pid, signal.SIGTERM)
                    fb_proc.wait(timeout=3)
                except Exception:
                    try:
                        os.killpg(fb_proc.pid, signal.SIGKILL)
                    except Exception:
                        pass
            return False, f"Timed out while rendering article to PDF (CDP: {cdp_err})."
        except Exception as exc:
            return False, f"Failed to launch background PDF printer: {exc}"

        if not os.path.isfile(tmp_pdf) or os.path.getsize(tmp_pdf) < 256:
            err = (fb_stderr or "").strip().splitlines()
            tail = err[-1] if err else f"exit code {fb_rc}"
            return False, f"Could not generate PDF ({tail}; CDP: {cdp_err})."

        with open(tmp_pdf, "rb") as fh:
            header = fh.read(5)
        if header != b"%PDF-":
            return False, "Generated file was not a valid PDF document."

        try:
            shutil.move(tmp_pdf, dest_path)
            size_kb = max(1, os.path.getsize(dest_path) // 1024)
            return True, f"Saved {os.path.basename(dest_path)} ({size_kb} KB) to {os.path.dirname(dest_path)}"
        except OSError as exc:
            return False, f"PDF generated but could not save to {dest_path}: {exc}"


def choose_destination_via_dialog(suggested_name: str) -> str | None:
    """Open ONLY a native GTK4 Save File dialog for the user to pick folder & filename."""
    import gi
    gi.require_version("Gtk", "4.0")
    from gi.repository import Gio, GLib, Gtk

    chosen = {"path": None}
    loop = GLib.MainLoop()

    app = Gtk.Application(application_id=None, flags=Gio.ApplicationFlags.NON_UNIQUE)

    def on_activate(a):
        dlg = Gtk.FileDialog()
        dlg.set_title("Save PULSE Article as PDF")
        dlg.set_initial_name(suggested_name)

        docs_dir = os.path.expanduser("~/Documents")
        if not os.path.isdir(docs_dir):
            docs_dir = os.path.expanduser("~")
        dlg.set_initial_folder(Gio.File.new_for_path(docs_dir))

        pdf_filter = Gtk.FileFilter()
        pdf_filter.set_name("PDF Documents (*.pdf)")
        pdf_filter.add_mime_type("application/pdf")
        pdf_filter.add_pattern("*.pdf")
        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(pdf_filter)
        dlg.set_filters(filters)
        dlg.set_default_filter(pdf_filter)

        def on_save_finish(d, res):
            try:
                gfile = d.save_finish(res)
                if gfile:
                    chosen["path"] = gfile.get_path()
            except Exception:
                chosen["path"] = None
            finally:
                a.release()
                if loop.is_running():
                    loop.quit()

        a.hold()
        dlg.save(None, None, on_save_finish)

    app.connect("activate", on_activate)
    app.register(None)
    app.activate()
    loop.run()
    return chosen["path"]


def main(argv=None):
    parser = argparse.ArgumentParser(description="J_OS PULSE Background Article-to-PDF Saver")
    parser.add_argument("--url", required=True)
    parser.add_argument("--title", default="")
    parser.add_argument("--source", default="")
    parser.add_argument("--dest", default="", help="Optional non-interactive destination path")
    args = parser.parse_args(argv)

    dest = args.dest.strip()
    if not dest:
        suggested = sanitize_filename(args.source, args.title)
        dest = choose_destination_via_dialog(suggested)
        if not dest:
            return 0  # User cancelled cleanly

    if not dest.lower().endswith(".pdf"):
        dest += ".pdf"

    if not args.dest:
        notify("Saving Article PDF…", f"Printing in background to {os.path.basename(dest)}")

    ok, msg = print_url_to_pdf_background(args.url, dest)
    if not args.dest:
        notify("Article PDF Saved" if ok else "Article PDF Failed", msg)
    else:
        print(("OK: " if ok else "ERROR: ") + msg)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
