"""``python -m jarvis.remote cert --local``: this PC's own certificate authority for phones on the home network.

Behaviour is checked the way a phone sees it: a TLS client that trusts only the home CA connects to a server
using the issued certificate."""
import datetime
import json
import socket
import ssl
import threading
import urllib.error
import urllib.request

import pytest

pytest.importorskip("cryptography")

from cryptography import x509  # noqa: E402
from cryptography.hazmat.primitives import hashes, serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import ec  # noqa: E402
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID  # noqa: E402

ADDRESSES = ["127.0.0.1"]


def issue(folder, addresses=ADDRESSES, name="testpc", now=None):
    from jarvis.remote.local_ca import issue_local_certificate
    return issue_local_certificate(folder, pc_name=name, addresses=addresses, now=now)


def handshake(cert, key, ca, server_name="127.0.0.1"):
    """Serve ``cert``/``key`` on loopback and connect as a phone that trusts only ``ca``. True on success."""
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.load_cert_chain(str(cert), str(key))
    listener = socket.create_server(("127.0.0.1", 0))
    port = listener.getsockname()[1]

    def accept():
        conn, _ = listener.accept()
        try:
            with server_ctx.wrap_socket(conn, server_side=True) as tls:
                tls.recv(1)
        except (ssl.SSLError, OSError):
            pass

    thread = threading.Thread(target=accept, daemon=True)
    thread.start()
    client_ctx = ssl.create_default_context(cafile=str(ca))
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=5) as raw:
            with client_ctx.wrap_socket(raw, server_hostname=server_name) as tls:
                tls.sendall(b"x")
        return True
    except ssl.SSLError:
        return False
    finally:
        thread.join(5)
        listener.close()


# --- the certificate a phone trusts -----------------------------------------------------------------

def test_a_phone_that_trusts_the_home_ca_accepts_the_server_certificate(tmp_path):
    issued = issue(tmp_path)
    assert handshake(issued.cert, issued.key, issued.ca_cert)


def test_a_phone_that_does_not_trust_the_home_ca_refuses_it(tmp_path):
    issued = issue(tmp_path)
    other = issue(tmp_path / "other")
    assert not handshake(issued.cert, issued.key, other.ca_cert)


def test_the_certificate_names_the_pc_and_its_home_addresses(tmp_path):
    issued = issue(tmp_path, addresses=["192.168.1.20", "100.70.1.2"], name="owen")
    names = x509.load_pem_x509_certificate(issued.cert.read_bytes()).extensions.get_extension_for_class(
        x509.SubjectAlternativeName).value
    import ipaddress
    assert set(names.get_values_for_type(x509.IPAddress)) == {ipaddress.ip_address("192.168.1.20"),
                                                             ipaddress.ip_address("100.70.1.2")}
    assert set(names.get_values_for_type(x509.DNSName)) == {"owen.local"}


def test_the_server_certificate_meets_apples_rules(tmp_path):
    issued = issue(tmp_path)
    cert = x509.load_pem_x509_certificate(issued.cert.read_bytes())
    assert cert.not_valid_after_utc - cert.not_valid_before_utc <= datetime.timedelta(days=825)
    assert ExtendedKeyUsageOID.SERVER_AUTH in cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
    assert cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca is False
    assert isinstance(cert.signature_hash_algorithm, hashes.SHA256)
    assert issued.expires == cert.not_valid_after_utc


def test_the_ca_cannot_vouch_for_a_public_website(tmp_path):
    """Even with the CA key, a certificate for a public name or address is rejected by a phone trusting it."""
    issued = issue(tmp_path)
    ca_key = serialization.load_pem_private_key((tmp_path / "remote_access_ca.key").read_bytes(), None)
    ca_cert = x509.load_pem_x509_certificate(issued.ca_cert.read_bytes())
    key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.datetime.now(datetime.timezone.utc)
    fake = (x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "bank.example")]))
            .issuer_name(ca_cert.subject).public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(minutes=5)).not_valid_after(now + datetime.timedelta(days=30))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("bank.example")]), critical=False)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .sign(ca_key, hashes.SHA256()))
    (tmp_path / "fake.crt").write_bytes(fake.public_bytes(serialization.Encoding.PEM))
    (tmp_path / "fake.key").write_bytes(key.private_bytes(serialization.Encoding.PEM,
                                                          serialization.PrivateFormat.PKCS8,
                                                          serialization.NoEncryption()))
    assert not handshake(tmp_path / "fake.crt", tmp_path / "fake.key", issued.ca_cert, server_name="bank.example")


def test_the_server_certificate_loads_in_phone_access(tmp_path):
    from jarvis.remote.tls import ReloadingContext
    issued = issue(tmp_path)
    assert ReloadingContext(str(issued.cert), str(issued.key)).context() is not None


# --- running it again ----------------------------------------------------------------------------

def test_running_again_keeps_the_ca_so_the_phone_needs_nothing_new(tmp_path):
    first = issue(tmp_path)
    ca_before = first.ca_cert.read_bytes()
    second = issue(tmp_path)
    assert first.ca_created and not second.ca_created
    assert second.ca_cert.read_bytes() == ca_before
    assert handshake(second.cert, second.key, first.ca_cert)


def test_a_ca_close_to_expiry_is_replaced(tmp_path):
    issue(tmp_path, now=datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=3640))
    again = issue(tmp_path)
    assert again.ca_created and handshake(again.cert, again.key, again.ca_cert)


def test_renaming_the_pc_makes_a_new_ca_the_phone_must_install(tmp_path):
    issue(tmp_path, name="oldname")
    again = issue(tmp_path, name="newname")
    assert again.ca_created and handshake(again.cert, again.key, again.ca_cert, server_name="newname.local")


def test_a_ca_that_cannot_be_read_right_now_is_never_overwritten(tmp_path, monkeypatch):
    """A file locked by sync or antivirus software must not cost the phone its trusted CA."""
    from pathlib import Path
    from jarvis.remote.tailscale import CertProblem
    first = issue(tmp_path)
    before = first.ca_cert.read_bytes()
    real = Path.read_bytes

    def locked(self):
        if self.name == "remote_access_ca.key":
            raise PermissionError("locked")
        return real(self)

    monkeypatch.setattr(Path, "read_bytes", locked)
    with pytest.raises(CertProblem):
        issue(tmp_path)
    monkeypatch.undo()
    assert first.ca_cert.read_bytes() == before


def test_link_local_addresses_never_enter_the_certificate(tmp_path):
    issued = issue(tmp_path, addresses=["169.254.3.4", "192.168.1.20"])
    names = x509.load_pem_x509_certificate(issued.cert.read_bytes()).extensions.get_extension_for_class(
        x509.SubjectAlternativeName).value
    assert [str(a) for a in names.get_values_for_type(x509.IPAddress)] == ["192.168.1.20"]


def test_an_unreadable_ca_is_replaced(tmp_path):
    issue(tmp_path)
    (tmp_path / "remote_access_ca.key").write_text("not a key")
    again = issue(tmp_path)
    assert again.ca_created and handshake(again.cert, again.key, again.ca_cert)


def test_without_a_home_network_address_it_stops_with_the_reason(tmp_path):
    from jarvis.remote.tailscale import CertProblem
    with pytest.raises(CertProblem) as problem:
        issue(tmp_path, addresses=[])
    assert "network" in problem.value.lines[0].lower()
    assert not (tmp_path / "remote_access.crt").exists()


# --- which address the phone opens ---------------------------------------------------------------

@pytest.mark.parametrize("addresses,host", [
    (["100.70.1.2", "192.168.1.20"], "192.168.1.20"),
    (["10.0.0.5"], "10.0.0.5"),
    (["100.70.1.2"], "100.70.1.2"),
    (["172.20.0.3", "192.168.0.9"], "192.168.0.9"),
    (["172.20.0.3", "10.0.0.5"], "10.0.0.5"),
    (["169.254.3.4", "fe80::1", "172.20.0.3"], "172.20.0.3"),
])
def test_the_host_is_a_home_network_address_before_a_vpn_one(tmp_path, addresses, host):
    assert issue(tmp_path, addresses=addresses).host == host


def test_the_address_the_pc_routes_through_wins_over_virtual_adapters(tmp_path):
    """A VirtualBox or WSL adapter is also a private address; the one carrying the PC's traffic is the phone's."""
    from jarvis.remote.local_ca import issue_local_certificate
    issued = issue_local_certificate(tmp_path, pc_name="pc", addresses=["192.168.56.1", "172.23.176.1",
                                                                         "192.168.1.200"],
                                     preferred="192.168.1.200")
    assert issued.host == "192.168.1.200"


def test_a_preferred_address_that_is_not_private_is_ignored(tmp_path):
    from jarvis.remote.local_ca import issue_local_certificate
    issued = issue_local_certificate(tmp_path, pc_name="pc", addresses=["192.168.1.200"], preferred="8.8.8.8")
    assert issued.host == "192.168.1.200"


# --- the download page ---------------------------------------------------------------------------

@pytest.fixture
def share(tmp_path):
    from jarvis.remote.local_ca import CaShare
    issued = issue(tmp_path)
    server = CaShare(issued.ca_cert, "127.0.0.1", "https://192.168.1.20:8765/")
    server.start()
    yield issued, f"http://127.0.0.1:{server.port}"
    server.close()


def test_the_page_links_to_the_certificate_and_says_what_to_tap(share):
    _issued, base = share
    page = urllib.request.urlopen(base + "/", timeout=5).read().decode()
    assert "/jarvis-home.crt" in page and "Certificate Trust Settings" in page
    assert "https://192.168.1.20:8765/" in page


def test_the_download_is_the_ca_in_the_form_safari_installs(share):
    issued, base = share
    response = urllib.request.urlopen(base + "/jarvis-home.crt", timeout=5)
    assert response.headers["Content-Type"] == "application/x-x509-ca-cert"
    served = x509.load_der_x509_certificate(response.read())
    assert served == x509.load_pem_x509_certificate(issued.ca_cert.read_bytes())


@pytest.mark.parametrize("path", ["/remote_access_ca.key", "/remote_access.key", "/../remote_access_ca.key",
                                  "/jarvis-home.crt/../remote_access_ca.key", "/config.json"])
def test_nothing_else_is_served(share, path):
    _issued, base = share
    with pytest.raises(urllib.error.HTTPError) as error:
        urllib.request.urlopen(base + path, timeout=5)
    assert error.value.code == 404


def test_the_fingerprint_is_the_cas(tmp_path):
    issued = issue(tmp_path)
    ca = x509.load_pem_x509_certificate(issued.ca_cert.read_bytes())
    assert issued.fingerprint.replace(":", "").lower() == ca.fingerprint(hashes.SHA256()).hex()


# --- the command ---------------------------------------------------------------------------------

@pytest.mark.unit
class TestLocalCertCommand:
    @pytest.fixture
    def config(self, tmp_path, monkeypatch):
        path = tmp_path / "config.json"
        path.write_text(json.dumps({"db_path": str(tmp_path / "jarvis.db"), "remote_access_port": 9100}))
        monkeypatch.setenv("JARVIS_CONFIG_PATH", str(path))
        monkeypatch.setattr("jarvis.remote.networks.local_addresses", lambda: ["192.168.1.20"])
        monkeypatch.setattr("jarvis.remote.networks.pc_name", lambda: "owen")
        return path

    def test_it_saves_the_settings_prints_the_steps_and_shares_a_new_ca(self, tmp_path, config, capsys):
        from jarvis.remote.__main__ import main
        shared = []
        assert main(["cert", "--local"], share=lambda local, cfg: shared.append(local)) == 0
        out = capsys.readouterr().out
        stored = json.loads(config.read_text())
        assert stored["remote_access_tls_host"] == "192.168.1.20"
        assert stored["remote_access_tls_cert"] == str(tmp_path / "remote_access.crt")
        assert stored["remote_access_tls_key"] == str(tmp_path / "remote_access.key")
        assert "https://192.168.1.20:9100/" in out
        assert len(shared) == 1 and "BEGIN" not in out

    def test_sharing_prints_the_iphone_steps_and_closes_the_page(self, tmp_path, config, monkeypatch, capsys):
        from jarvis.config import load_settings
        from jarvis.remote import local_ca
        from jarvis.remote.__main__ import share_ca
        monkeypatch.setattr(local_ca, "SHARE_MINUTES", 0)
        config.write_text(json.dumps({"db_path": str(tmp_path / "jarvis.db"), "remote_access_host": "127.0.0.1"}))
        share_ca(issue(tmp_path), load_settings())
        out = capsys.readouterr().out
        assert "Certificate Trust Settings" in out and "Profile Downloaded" in out and "closed" in out

    def test_running_again_does_not_share_unless_asked(self, tmp_path, config):
        from jarvis.remote.__main__ import main
        shared = []
        main(["cert", "--local"], share=lambda local, cfg: shared.append(local))
        main(["cert", "--local"], share=lambda local, cfg: shared.append(local))
        assert len(shared) == 1
        main(["cert", "--local", "--share"], share=lambda local, cfg: shared.append(local))
        assert len(shared) == 2

    def test_no_home_network_changes_nothing(self, tmp_path, config, monkeypatch, capsys):
        from jarvis.remote.__main__ import main
        monkeypatch.setattr("jarvis.remote.networks.local_addresses", lambda: [])
        assert main(["cert", "--local"], share=lambda local, cfg: None) == 1
        assert "❌" in capsys.readouterr().out
        assert not [k for k in json.loads(config.read_text()) if k.startswith("remote_access_tls")]
