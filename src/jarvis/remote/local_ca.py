"""A certificate made on this PC for phones on the home network (``python -m jarvis.remote cert --local``).

This PC keeps its own small certificate authority in the config folder, limited by a name constraint to
private addresses and this PC's name, and signs the phone access server's certificate with it. The phone
installs the CA once from a temporary download page. Nothing leaves the PC. See ``remote.spec.md``, HTTPS.
"""
from __future__ import annotations

import datetime
import html
import ipaddress
import threading
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional, Sequence

from ..debug import debug_log
from .networks import is_allowed_client
from .tailscale import CERT_FILE, KEY_FILE, CertProblem

CA_CERT_FILE = "remote_access_ca.crt"
CA_KEY_FILE = "remote_access_ca.key"
DOWNLOAD_PATH = "/jarvis-home.crt"
CA_DAYS = 3650
CA_RENEW_DAYS = 30
SERVER_DAYS = 820  # Apple accepts at most 825 days for a TLS server certificate
SHARE_MINUTES = 15

# What the CA may sign for: loopback, home ranges, VPN shared space and IPv6 unique-local addresses.
PERMITTED_NETWORKS = tuple(ipaddress.ip_network(net) for net in (
    "127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "fc00::/7"))
# Home ranges in the order a phone most likely reaches them: Hyper-V and WSL adapters often sit in 172.16/12.
_HOME_NETWORKS = tuple(ipaddress.ip_network(net) for net in ("192.168.0.0/16", "10.0.0.0/8", "172.16.0.0/12"))


def _permitted(address: str) -> bool:
    """A private address the CA may sign for (link-local and IPv6 loopback are not)."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    return any(ip.version == net.version and ip in net for net in PERMITTED_NETWORKS)


@dataclass(frozen=True)
class LocalCertificate:
    host: str
    cert: Path
    key: Path
    ca_cert: Path
    ca_created: bool
    fingerprint: str
    expires: datetime.datetime


def choose_host(addresses: Sequence[str], preferred: Optional[str] = None) -> Optional[str]:
    """The address a phone opens: ``preferred`` (the PC's routed address) when it is one of ``addresses``,
    otherwise a home network address before a VPN one, in the order given."""
    usable = [a for a in addresses if _permitted(a)]
    if preferred in usable:
        return preferred
    for network in _HOME_NETWORKS:
        home = [a for a in usable if ipaddress.ip_address(a) in network]
        if home:
            return home[0]
    return (usable or [None])[0]


def routed_address() -> Optional[str]:
    """The local address Windows would send outside traffic from (a UDP ``connect`` only looks up the
    route; nothing is sent). ``None`` without a network."""
    import socket
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("192.0.2.1", 9))  # TEST-NET-1: never answered, and connect sends no packet
            return probe.getsockname()[0]
    except OSError:
        return None


def _pem_key(key) -> bytes:
    from cryptography.hazmat.primitives import serialization
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption())


def _write(path: Path, data: bytes) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_bytes(data)
    temporary.replace(path)


def _local_name(pc_name: str) -> str:
    return f"{pc_name}.local"


def _load_ca(folder: Path, pc_name: str, now: datetime.datetime):
    """The existing CA (certificate, key) when both load, match, cover this PC's name and have time left,
    else ``None``. A file that exists but cannot be read now (locked by sync or antivirus software) raises
    ``CertProblem``, so a CA a phone already trusts is never replaced by accident."""
    from cryptography import x509
    from cryptography.exceptions import UnsupportedAlgorithm
    from cryptography.hazmat.primitives import serialization
    try:
        cert_bytes = (folder / CA_CERT_FILE).read_bytes()
        key_bytes = (folder / CA_KEY_FILE).read_bytes()
    except FileNotFoundError:
        return None
    except OSError:
        raise CertProblem("This PC's certificate authority could not be read.",
                          "Close anything that may have the Jarvis config folder open (such as a sync app), "
                          "then run this command again.") from None
    try:
        cert = x509.load_pem_x509_certificate(cert_bytes)
        key = serialization.load_pem_private_key(key_bytes, None)
        constraints = cert.extensions.get_extension_for_class(x509.NameConstraints).value
    except (ValueError, TypeError, UnsupportedAlgorithm, x509.ExtensionNotFound):
        return None
    if cert.public_key().public_numbers() != key.public_key().public_numbers():
        return None
    if x509.DNSName(_local_name(pc_name)) not in (constraints.permitted_subtrees or []):
        debug_log("remote: the PC was renamed, making a new home certificate authority", "remote")
        return None
    if cert.not_valid_after_utc - now < datetime.timedelta(days=CA_RENEW_DAYS):
        return None
    return cert, key


def _make_ca(folder: Path, pc_name: str, now: datetime.datetime):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, f"Jarvis home certificate ({pc_name})"[:64]),
                      x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Jarvis")])
    permitted = [x509.IPAddress(net) for net in PERMITTED_NETWORKS]
    permitted += [x509.DNSName(_local_name(pc_name))]
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(minutes=5))
            .not_valid_after(now + datetime.timedelta(days=CA_DAYS))
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .add_extension(x509.KeyUsage(digital_signature=True, content_commitment=False, key_encipherment=False,
                                         data_encipherment=False, key_agreement=False, key_cert_sign=True,
                                         crl_sign=True, encipher_only=False, decipher_only=False), critical=True)
            .add_extension(x509.NameConstraints(permitted_subtrees=permitted, excluded_subtrees=None), critical=True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
            .sign(key, hashes.SHA256()))
    _write(folder / CA_KEY_FILE, _pem_key(key))
    _write(folder / CA_CERT_FILE, cert.public_bytes(serialization.Encoding.PEM))
    debug_log("remote: home certificate authority created", "remote")
    return cert, key


def issue_local_certificate(folder: Path, *, pc_name: str, addresses: Sequence[str],
                            preferred: Optional[str] = None,
                            now: Optional[datetime.datetime] = None) -> LocalCertificate:
    """Make (or reuse) the home CA in ``folder`` and write a new server certificate signed by it."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    now = now or datetime.datetime.now(datetime.timezone.utc)
    addresses = [a for a in addresses if _permitted(a)]
    host = choose_host(addresses, preferred)
    if host is None:
        raise CertProblem("This PC has no home network address.",
                          "Connect the PC to your home Wi-Fi or network, then run this command again.")
    pc_name = (pc_name or "jarvis").lower()
    folder.mkdir(parents=True, exist_ok=True)
    existing = _load_ca(folder, pc_name, now)
    ca_cert, ca_key = existing or _make_ca(folder, pc_name, now)

    key = ec.generate_private_key(ec.SECP256R1())
    names = [x509.IPAddress(ipaddress.ip_address(a)) for a in addresses]
    names += [x509.DNSName(_local_name(pc_name))]
    expires = now + datetime.timedelta(days=SERVER_DAYS)
    cert = (x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, host)]))
            .issuer_name(ca_cert.subject).public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(minutes=5)).not_valid_after(expires)
            .add_extension(x509.SubjectAlternativeName(names), critical=False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.KeyUsage(digital_signature=True, content_commitment=False, key_encipherment=False,
                                         data_encipherment=False, key_agreement=False, key_cert_sign=False,
                                         crl_sign=False, encipher_only=False, decipher_only=False), critical=True)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
            .sign(ca_key, hashes.SHA256()))
    cert_path, key_path = folder / CERT_FILE, folder / KEY_FILE
    _write(key_path, _pem_key(key))
    _write(cert_path, cert.public_bytes(serialization.Encoding.PEM))
    fingerprint = ":".join(f"{b:02X}" for b in ca_cert.fingerprint(hashes.SHA256()))
    debug_log(f"remote: home server certificate issued ({len(addresses)} addresses)", "remote")
    return LocalCertificate(host=host, cert=cert_path, key=key_path, ca_cert=folder / CA_CERT_FILE,
                            ca_created=existing is None, fingerprint=fingerprint, expires=cert.not_valid_after_utc)


def remember(local: LocalCertificate) -> bool:
    """Write the three HTTPS settings to ``config.json`` (nothing else changes). True on success."""
    from ..config import update_config_values
    return update_config_values({"remote_access_tls_cert": str(local.cert),
                                 "remote_access_tls_key": str(local.key),
                                 "remote_access_tls_host": local.host})


_PAGE = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Jarvis certificate</title>
<style>body{{font:17px -apple-system,system-ui,sans-serif;margin:24px;line-height:1.45;color:#111;background:#fff}}
a.button{{display:block;text-align:center;padding:14px;border-radius:12px;background:#0a7cff;color:#fff;
text-decoration:none;font-weight:600;margin:18px 0}}li{{margin:8px 0}}code{{word-break:break-all}}</style>
</head><body><h1>Trust Jarvis on this phone</h1>
<p>Do this once so the phone can use the microphone with Jarvis on your home network.</p>
<a class="button" href="{download}">Download the Jarvis certificate</a>
<ol><li>Tap <b>Allow</b>, then <b>Close</b>.</li>
<li>Open <b>Settings</b>, tap <b>Profile Downloaded</b> near the top, then <b>Install</b> (enter your passcode).</li>
<li>Go to <b>Settings &gt; General &gt; About &gt; Certificate Trust Settings</b> and turn on the Jarvis
certificate.</li>
<li>Open <a href="{link}">{link}</a> in Safari.</li></ol>
<p>The certificate's fingerprint (SHA-256), shown under the profile's details:<br><code>{fingerprint}</code></p>
</body></html>"""


class CaShare:
    """A temporary plain HTTP server for the CA certificate: ``/`` (steps) and ``DOWNLOAD_PATH`` only.

    Private clients only. The CA certificate is public; the keys are never readable through it."""

    def __init__(self, ca_cert: Path, bind_host: str, https_link: str, port: int = 0) -> None:
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        cert = x509.load_pem_x509_certificate(Path(ca_cert).read_bytes())
        der = cert.public_bytes(serialization.Encoding.DER)
        fingerprint = ":".join(f"{b:02X}" for b in cert.fingerprint(hashes.SHA256()))
        page = _PAGE.format(download=DOWNLOAD_PATH, link=html.escape(https_link),
                            fingerprint=fingerprint).encode("utf-8")

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def _send(self, code: int, body: bytes, ctype: str, extra=()):
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                for name, value in extra:
                    self.send_header(name, value)
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)

            def do_GET(self):
                if not is_allowed_client(self.client_address[0]):
                    self._send(403, b"Forbidden", "text/plain")
                    return
                path = self.path.split("?", 1)[0]
                if path == "/":
                    self._send(200, page, "text/html; charset=utf-8")
                elif path == DOWNLOAD_PATH:
                    debug_log("remote: home certificate downloaded", "remote")
                    self._send(200, der, "application/x-x509-ca-cert",
                               [("Content-Disposition", 'attachment; filename="jarvis-home.crt"')])
                else:
                    self._send(404, b"Not found", "text/plain")

            do_HEAD = do_GET

        self._server = ThreadingHTTPServer((bind_host, port), Handler)
        self._server.daemon_threads = True
        self.port = self._server.server_address[1]
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
