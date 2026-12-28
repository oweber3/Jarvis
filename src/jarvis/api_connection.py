"""Validate the single API destination and bind its key to the exact base address."""
from __future__ import annotations

import ipaddress
import json
import re
from urllib.parse import urlsplit

from . import credentials

CREDENTIAL = "api.connection"


def base_address(value: str) -> str:
    """Return a canonical base URL, or an empty string for an unsafe address."""
    if not isinstance(value, str) or not value.isascii() or not value.isprintable() or any(
            c in value for c in " ?#\\"):
        return ""
    try:
        url = urlsplit(value)
        host, port = url.hostname, url.port
        if not host or url.username is not None or port == 0:
            return ""
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            ip = None
        if url.scheme != "https" and not (url.scheme == "http" and (
                host == "localhost" or (ip and ip.is_loopback))):
            return ""
        if not re.fullmatch(r"[a-z0-9_.-]+", host) and not isinstance(ip, ipaddress.IPv6Address):
            return ""
        authority = f"[{host}]" if ":" in host else host
        if port is not None:
            authority += f":{port}"
        if url.netloc.lower() != authority or "%" in host:
            return ""
        return f"{url.scheme}://{authority}{url.path.rstrip('/')}"
    except ValueError:
        return ""


def valid_key(value: str) -> bool:
    return isinstance(value, str) and 0 < len(value) <= 4096 and all(33 <= ord(c) <= 126 for c in value)


def store_key(address: str, value: str) -> bool:
    address = base_address(address)
    return bool(address and valid_key(value) and credentials.set_secret(CREDENTIAL, json.dumps([address, value])))


def read_key(address: str) -> str:
    address = base_address(address)
    if address:
        try:
            record = json.loads(credentials.get_secret(CREDENTIAL))
            if isinstance(record, list) and len(record) == 2 and record[0] == address and valid_key(record[1]):
                return record[1]
        except (ValueError, RecursionError):
            pass
    return ""


def remove_key() -> bool:
    return credentials.delete_secret(CREDENTIAL)
