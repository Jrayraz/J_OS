"""Client for Joytutus / ZTE 4G LTE USB Dongle (/reqproc HTTP API)."""

from __future__ import annotations

import base64
import datetime
import json
import os
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import requests


CONFIG_DIR = Path.home() / ".config" / "j-os-lte-sms"
CONFIG_FILE = CONFIG_DIR / "config.json"

DEFAULT_CONFIG = {
    "base_url": "http://192.168.100.1",
    "password": "admin",
    "poll_interval": 5,
    "notifications": True,
}

# Standard GSM-7 basic character set (BMP hex codepoints)
_GSM7_CHARS = set(
    "@£$¥èéùìòÇ\nØø\rÅåΔ_ΦΓΛΩΠΨΣΘΞÆæßÉ !\"#¤%&'()*+,-./0123456789:;<=>?"
    "¡ABCDEFGHIJKLMNOPQRSTUVWXYZÄÖÑÜ§¿abcdefghijklmnopqrstuvwxyzäöñüà"
    "^{}\\[~]|€"
)


def load_config() -> dict[str, Any]:
    cfg = dict(DEFAULT_CONFIG)
    try:
        if CONFIG_FILE.exists():
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                cfg.update(data)
    except Exception:
        pass
    return cfg


def save_config(cfg: dict[str, Any]) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    CONFIG_FILE.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    try:
        os.chmod(CONFIG_FILE, 0o600)
    except OSError:
        pass


def normalize_number(num: str) -> str:
    """Normalize phone numbers so +14178559555, 14178559555, and 4178559555 group together."""
    digits = re.sub(r"\D", "", num or "")
    if len(digits) == 11 and digits.startswith("1"):
        return digits[1:]
    return digits or (num or "").strip()


def encode_sms_body(text: str) -> tuple[str, str]:
    """Encode message text to ZTE UCS-2 hex format and determine encode_type."""
    if not text:
        return "", "GSM7_default"
    is_gsm7 = all(ch in _GSM7_CHARS for ch in text)
    encode_type = "GSM7_default" if is_gsm7 else "UNICODE"
    # ZTE firmware expects 4-hex-digit uppercase per UTF-16BE code unit
    hex_body = text.encode("utf-16-be").hex().upper()
    return hex_body, encode_type


def decode_sms_body(raw_hex: str) -> str:
    """Decode ZTE UCS-2 hex-encoded SMS content back to Unicode text."""
    if not raw_hex:
        return ""
    cleaned = raw_hex.strip()
    if len(cleaned) >= 4 and len(cleaned) % 4 == 0 and re.fullmatch(r"[0-9A-Fa-f]+", cleaned):
        try:
            text = bytes.fromhex(cleaned).decode("utf-16-be", errors="replace")
            return text.replace("\x00", "")
        except Exception:
            pass
    # Fallback chunk-by-chunk decoder matching lib.js decodeMessage
    out = []
    for m in re.finditer(r"[0-9A-Fa-f]{1,4}", cleaned):
        chunk = m.group(0).upper()
        if chunk in ("0000", "0009"):
            continue
        try:
            out.append(chr(int(chunk, 16)))
        except ValueError:
            pass
    return "".join(out) if out else cleaned


def format_sms_time(raw_date: str) -> str:
    """Convert ZTE date '26,12,21,00,09,15,-6' -> '2026-12-21 00:09:15'."""
    if not raw_date:
        return ""
    parts = [p.strip() for p in raw_date.replace(";", ",").split(",")]
    if len(parts) >= 6:
        try:
            yy, mm, dd, hh, mi, ss = parts[:6]
            year = f"20{yy}" if len(yy) == 2 else yy
            return f"{year}-{int(mm):02d}-{int(dd):02d} {int(hh):02d}:{int(mi):02d}:{int(ss):02d}"
        except ValueError:
            pass
    return raw_date


def current_zte_time_string() -> str:
    """Return ZTE sms_time string 'YY;MM;DD;HH;MM;SS;+TZ'."""
    now = datetime.datetime.now().astimezone()
    offset = now.utcoffset() or datetime.timedelta(0)
    tz_hours = int(offset.total_seconds() // 3600)
    tz_str = f"+{tz_hours}" if tz_hours > 0 else str(tz_hours)
    return (
        f"{now.year % 100:02d};{now.month:02d};{now.day:02d};"
        f"{now.hour:02d};{now.minute:02d};{now.second:02d};{tz_str}"
    )


def format_bytes(num_bytes: int | float | str) -> str:
    try:
        val = float(num_bytes)
    except (TypeError, ValueError):
        return "0 B"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(val) < 1024.0:
            return f"{val:.1f} {unit}" if unit != "B" else f"{int(val)} B"
        val /= 1024.0
    return f"{val:.1f} PB"


@dataclass
class SMSMessage:
    id: str
    number: str
    content: str
    timestamp: str
    tag: str  # "0"=recv read, "1"=recv unread, "2"=sent, "3"=send fail, "4"=draft
    store: str = "device"  # "device" or "sim"
    raw_date: str = ""

    @property
    def is_incoming(self) -> bool:
        return self.tag in ("0", "1")

    @property
    def is_unread(self) -> bool:
        return self.tag == "1"

    @property
    def is_failed(self) -> bool:
        return self.tag == "3"

    @property
    def thread_key(self) -> str:
        return normalize_number(self.number)

    @property
    def sort_key(self) -> tuple[str, int]:
        try:
            num_id = int(self.id)
        except ValueError:
            num_id = 0
        return (self.timestamp, num_id)


@dataclass
class DongleStatus:
    reachable: bool = False
    logged_in: bool = False
    ppp_status: str = ""
    network_type: str = ""
    network_provider: str = ""
    signalbar: int = 0
    lte_rsrp: str = ""
    lte_band: str = ""
    wan_ipaddr: str = ""
    sim_imsi: str = ""
    imei: str = ""
    ssid: str = ""
    wifi_state: str = ""
    station_num: str = ""
    tx_thrpt: int = 0
    rx_thrpt: int = 0
    monthly_tx_bytes: int = 0
    monthly_rx_bytes: int = 0
    sms_unread_num: int = 0
    error: str = ""
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def is_connected(self) -> bool:
        return self.ppp_status in ("ppp_connected", "ipv6_connected", "ipv4_ipv6_connected")


class DongleClient:
    """Thread-safe HTTP API client for the Joytutus / ZTE USB dongle."""

    STATUS_CMDS = (
        "loginfo,modem_main_state,ppp_status,network_type,network_provider,"
        "spn_name_data,signalbar,lte_rsrp,lte_band,wan_ipaddr,sim_imsi,imei,"
        "SSID1,wifi_cur_state,station_num,realtime_tx_thrpt,realtime_rx_thrpt,"
        "monthly_tx_bytes,monthly_rx_bytes,sms_received_flag,sms_unread_num"
    )

    def __init__(self, base_url: str = "http://192.168.100.1", password: str = "admin", timeout: float = 6.0):
        self.base_url = base_url.rstrip("/")
        self.password = password
        self.timeout = timeout
        self._lock = threading.RLock()
        self._session = requests.Session()
        self._update_headers()
        self._logged_in = False

    def _update_headers(self) -> None:
        self._session.headers.update({
            "Referer": f"{self.base_url}/index.html",
            "Origin": self.base_url,
            "X-Requested-With": "XMLHttpRequest",
        })

    def configure(self, base_url: str, password: str) -> None:
        with self._lock:
            self.base_url = base_url.rstrip("/")
            self.password = password
            self._logged_in = False
            self._session = requests.Session()
            self._update_headers()

    def _get(self, params: dict[str, Any]) -> dict[str, Any]:
        params = {"isTest": "false", **params}
        r = self._session.get(
            f"{self.base_url}/reqproc/proc_get",
            params=params,
            timeout=self.timeout,
        )
        r.raise_for_status()
        return r.json()

    def _post(self, data: dict[str, Any]) -> dict[str, Any]:
        payload = {"isTest": "false", **data}
        r = self._session.post(
            f"{self.base_url}/reqproc/proc_post",
            data=payload,
            timeout=self.timeout,
        )
        r.raise_for_status()
        return r.json()

    def login(self) -> tuple[bool, str]:
        with self._lock:
            try:
                encoded_pw = base64.b64encode(self.password.encode("utf-8")).decode("ascii")
                res = self._post({"goformId": "LOGIN", "password": encoded_pw})
                code = str(res.get("result", ""))
                if code in ("0", "4", "success"):
                    self._logged_in = True
                    return True, "Logged in"
                self._logged_in = False
                err_map = {
                    "1": "Login failed",
                    "2": "Another user is logged in (duplicate session)",
                    "3": "Incorrect admin password",
                }
                return False, err_map.get(code, f"Login rejected (result={code})")
            except Exception as exc:
                self._logged_in = False
                return False, str(exc)

    def ensure_login(self) -> tuple[bool, str]:
        with self._lock:
            if self._logged_in:
                try:
                    info = self._get({"cmd": "loginfo"})
                    if info.get("loginfo") == "ok":
                        return True, "OK"
                except Exception:
                    pass
            return self.login()

    def get_status(self) -> DongleStatus:
        with self._lock:
            status = DongleStatus()
            try:
                self.ensure_login()
                data = self._get({"multi_data": "1", "cmd": self.STATUS_CMDS})
                status.reachable = True
                status.logged_in = data.get("loginfo") == "ok" or self._logged_in
                status.ppp_status = str(data.get("ppp_status", ""))
                status.network_type = str(data.get("network_type", ""))
                provider = str(data.get("network_provider", ""))
                spn_raw = str(data.get("spn_name_data", ""))
                spn = decode_sms_body(spn_raw).strip() if spn_raw else ""
                if spn and provider and spn != provider:
                    status.network_provider = f"{spn} ({provider})"
                else:
                    status.network_provider = spn or provider
                try:
                    status.signalbar = int(data.get("signalbar") or 0)
                except ValueError:
                    status.signalbar = 0
                status.lte_rsrp = str(data.get("lte_rsrp", ""))
                status.lte_band = str(data.get("lte_band", ""))
                status.wan_ipaddr = str(data.get("wan_ipaddr", ""))
                status.sim_imsi = str(data.get("sim_imsi", ""))
                status.imei = str(data.get("imei", ""))
                status.ssid = str(data.get("SSID1", ""))
                status.wifi_state = str(data.get("wifi_cur_state", ""))
                status.station_num = str(data.get("station_num", ""))
                for attr, key in [
                    ("tx_thrpt", "realtime_tx_thrpt"),
                    ("rx_thrpt", "realtime_rx_thrpt"),
                    ("monthly_tx_bytes", "monthly_tx_bytes"),
                    ("monthly_rx_bytes", "monthly_rx_bytes"),
                    ("sms_unread_num", "sms_unread_num"),
                ]:
                    try:
                        setattr(status, attr, int(float(data.get(key) or 0)))
                    except (TypeError, ValueError):
                        setattr(status, attr, 0)
                status.raw = data
                return status
            except Exception as exc:
                status.reachable = False
                status.error = str(exc)
                return status

    def get_messages(self, include_sim: bool = True) -> list[SMSMessage]:
        with self._lock:
            ok, err = self.ensure_login()
            if not ok:
                raise RuntimeError(err)

            messages: list[SMSMessage] = []
            seen: set[tuple[str, str]] = set()
            stores = [("device", 1), ("sim", 0)] if include_sim else [("device", 1)]

            for store_name, mem_store in stores:
                try:
                    res = self._get({
                        "cmd": "sms_data_total",
                        "page": "0",
                        "data_per_page": "500",
                        "mem_store": str(mem_store),
                        "tags": "10",
                        "order_by": "order by id desc",
                    })
                except Exception:
                    continue

                for item in res.get("messages", []) or []:
                    msg_id = str(item.get("id", ""))
                    if not msg_id or (store_name, msg_id) in seen:
                        continue
                    seen.add((store_name, msg_id))
                    raw_date = str(item.get("date", ""))
                    messages.append(
                        SMSMessage(
                            id=msg_id,
                            number=str(item.get("number", "")).strip(),
                            content=decode_sms_body(str(item.get("content", ""))),
                            timestamp=format_sms_time(raw_date),
                            tag=str(item.get("tag", "0")),
                            store=store_name,
                            raw_date=raw_date,
                        )
                    )
            messages.sort(key=lambda m: m.sort_key)
            return messages

    def send_sms(self, number: str, text: str) -> tuple[bool, str]:
        number = number.strip()
        if not number:
            return False, "Recipient number cannot be empty"
        if not text:
            return False, "Message cannot be empty"
        with self._lock:
            ok, err = self.ensure_login()
            if not ok:
                return False, err
            body_hex, encode_type = encode_sms_body(text)
            try:
                res = self._post({
                    "goformId": "SEND_SMS",
                    "notCallback": "true",
                    "Number": number,
                    "sms_time": current_zte_time_string(),
                    "MessageBody": body_hex,
                    "ID": "-1",
                    "encode_type": encode_type,
                })
                if res.get("result") == "success":
                    return True, "Sent"
                return False, f"Send failed: {res}"
            except Exception as exc:
                return False, str(exc)

    def mark_read(self, msg_ids: list[str]) -> bool:
        if not msg_ids:
            return True
        with self._lock:
            ok, _ = self.ensure_login()
            if not ok:
                return False
            try:
                res = self._post({
                    "goformId": "SET_MSG_READ",
                    "msg_id": ";".join(msg_ids) + ";",
                    "tag": "0",
                })
                return res.get("result") == "success"
            except Exception:
                return False

    def delete_sms(self, msg_ids: list[str]) -> tuple[bool, str]:
        if not msg_ids:
            return True, "Nothing to delete"
        with self._lock:
            ok, err = self.ensure_login()
            if not ok:
                return False, err
            try:
                res = self._post({
                    "goformId": "DELETE_SMS",
                    "msg_id": ";".join(msg_ids) + ";",
                    "notCallback": "true",
                })
                if res.get("result") == "success":
                    return True, "Deleted"
                return False, f"Delete failed: {res}"
            except Exception as exc:
                return False, str(exc)

    def set_cellular_connected(self, connect: bool) -> tuple[bool, str]:
        with self._lock:
            ok, err = self.ensure_login()
            if not ok:
                return False, err
            cmd = "CONNECT_NETWORK" if connect else "DISCONNECT_NETWORK"
            try:
                res = self._post({"goformId": cmd, "notCallback": "true"})
                if res.get("result") == "success":
                    return True, "OK"
                return False, f"Command failed: {res}"
            except Exception as exc:
                return False, str(exc)

    def send_ussd(self, code: str) -> tuple[bool, str]:
        code = code.strip()
        if not code:
            return False, "Enter a USSD code (e.g. *777#)"
        with self._lock:
            ok, err = self.ensure_login()
            if not ok:
                return False, err
            try:
                res = self._post({
                    "goformId": "USSD_PROCESS",
                    "USSD_operator": "ussd_send",
                    "USSD_send_number": code,
                    "notCallback": "true",
                })
                if res.get("result") != "success":
                    return False, f"USSD send failed: {res}"
            except Exception as exc:
                return False, str(exc)

        import time
        for _ in range(10):
            time.sleep(1.0)
            with self._lock:
                try:
                    info = self._get({"cmd": "ussd_data_info,ussd_write_flag"})
                    flag = str(info.get("ussd_write_flag", ""))
                    raw = str(info.get("ussd_data_info", ""))
                    if raw:
                        return True, decode_sms_body(raw)
                    if flag in ("1", "2"):
                        return True, "(Empty USSD response)"
                except Exception:
                    pass
        return False, "Timed out waiting for USSD reply"
