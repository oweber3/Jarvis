"""Phone access from a terminal: ``python -m jarvis.remote pair | devices | revoke <id> | cert``."""
from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path
from typing import Callable

from .pairing import CODE_TTL_SEC, DeviceStore
from .runtime import devices_directory, phone_links
from .tailscale import CertProblem, IssuedCertificate, issue_certificate, remember


def _when(stamp: float) -> str:
    return datetime.fromtimestamp(stamp).strftime("%Y-%m-%d %H:%M") if stamp else "never"


def _cert(cfg, issue: Callable[[Path], IssuedCertificate]) -> int:
    from ..config import _config_path
    print("🔐 Getting an HTTPS certificate for phone access")
    print("   🔎 Asking the local Tailscale for this PC's name and certificate...")
    try:
        issued = issue(_config_path().parent)
    except CertProblem as problem:
        print(f"   ❌ {problem.lines[0]}")
        for line in problem.lines[1:]:
            print(f"      💡 {line}")
        return 1
    if not remember(issued):
        print("   ❌ The certificate was saved but config.json could not be updated.")
        print(f"      💡 Set remote_access_tls_cert, remote_access_tls_key and remote_access_tls_host "
              f"({issued.host}) in Settings > Connections > Phone access.")
        return 1
    print(f"   ✅ Certificate saved for {issued.host}")
    print("   ⚙️ The three HTTPS settings are saved in config.json")
    print(f"   🔗 Open on your phone: https://{issued.host}:{cfg.remote_access_port}/")
    print("   ⏳ The certificate lasts about 90 days. Run this command again to renew it; no restart is needed.")
    print("   ♻️ If phone access is already running, restart Jarvis once so it serves HTTPS.")
    return 0


def share_ca(local, cfg) -> None:
    """Serve the home CA on a temporary page until it is closed or ``SHARE_MINUTES`` pass."""
    import time
    from .local_ca import SHARE_MINUTES, CaShare
    link = f"https://{local.host}:{cfg.remote_access_port}/"
    try:
        server = CaShare(local.ca_cert, local.host, link)
    except OSError:
        print("   ❌ Could not open the download page on this PC.")
        print("      💡 Run python -m jarvis.remote cert --local --share to try again.")
        return
    server.start()
    print("📲 Install the certificate on your iPhone (once)")
    print(f"   1️⃣ On the iPhone, on your home Wi-Fi, open in Safari: http://{local.host}:{server.port}/")
    print("   2️⃣ Tap Download, then Allow and Close.")
    print("   3️⃣ Settings > Profile Downloaded > Install (enter your passcode).")
    print("   4️⃣ Settings > General > About > Certificate Trust Settings: turn on the Jarvis certificate.")
    print(f"   🔏 Fingerprint (SHA-256): {local.fingerprint}")
    print(f"   ⏳ The page stays open for {SHARE_MINUTES} minutes. Press Ctrl+C when the phone has it.")
    try:
        time.sleep(SHARE_MINUTES * 60)
    except KeyboardInterrupt:
        pass
    finally:
        server.close()
    print("   🛑 Download page closed.")


def _cert_local(cfg, share: Callable, force_share: bool) -> int:
    from ..config import _config_path
    from . import networks
    from . import local_ca
    print("🔐 Making a home-network certificate for phone access")
    try:
        local = local_ca.issue_local_certificate(_config_path().parent, pc_name=networks.pc_name(),
                                                 addresses=networks.local_addresses(),
                                                 preferred=local_ca.routed_address())
    except CertProblem as problem:
        print(f"   ❌ {problem.lines[0]}")
        for line in problem.lines[1:]:
            print(f"      💡 {line}")
        return 1
    if local.ca_created:
        print("   🏠 Created a new certificate authority for this PC: the phone needs to install it (steps below)")
    else:
        print("   ♻️ Reusing this PC's certificate authority: a phone that trusts it needs nothing new")
    if not local_ca.remember(local):
        print("   ❌ The certificate was saved but config.json could not be updated.")
        print(f"      💡 Set remote_access_tls_cert, remote_access_tls_key and remote_access_tls_host "
              f"({local.host}) in Settings > Connections > Phone access.")
        return 1
    print(f"   ✅ Certificate saved for {local.host}, valid until {local.expires:%d %b %Y}")
    print("   ⚙️ The three HTTPS settings are saved in config.json")
    print(f"   🔗 Phone address: https://{local.host}:{cfg.remote_access_port}/")
    print("   ♻️ If phone access is already running, restart Jarvis once so it serves HTTPS.")
    print("   💡 If this PC's address changes, run this command again (the phone needs nothing new).")
    print("      Reserving the PC's address in your router avoids that.")
    if local.ca_created or force_share:
        share(local, cfg)
    else:
        print("   📲 To install the certificate on another phone: python -m jarvis.remote cert --local --share")
    return 0


def main(argv=None, *, issue: Callable[[Path], IssuedCertificate] = issue_certificate,
         share: Callable = share_ca) -> int:
    from ..config import load_settings
    for stream in (sys.stdout, sys.stderr):  # a Windows console may not default to UTF-8, and lines start with emoji
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    args = list(sys.argv[1:] if argv is None else argv)
    cfg = load_settings()
    store = DeviceStore(devices_directory(cfg))
    command = args[0] if args else "devices"

    if command == "pair":
        code = store.start_pairing()
        print("📱 Pair a phone with Jarvis")
        if not cfg.remote_access_enabled:
            print("   ⚠️ Phone access is off. Turn it on in Settings > Connections > Phone access and restart Jarvis.")
        print("   🔗 Open one of these on the phone:")
        for link in phone_links(cfg):
            print(f"      {link}")
        if not cfg.remote_access_tls_cert or not cfg.remote_access_tls_key:
            print("   🎙️ Talking to Jarvis from the phone needs HTTPS: run python -m jarvis.remote cert --local "
                  "(home Wi-Fi) or python -m jarvis.remote cert (Tailscale)")
        print(f"   🔑 Pairing code: {code}")
        print(f"   ⏳ Valid for {CODE_TTL_SEC // 60} minutes, once.")
        return 0

    if command == "devices":
        devices = store.devices()
        print(f"📱 Paired phones: {len(devices)}")
        for device in devices:
            print(f"   📲 {device.name}  (id {device.id})")
            print(f"      ➕ added {_when(device.created_at)}   👀 last seen {_when(device.last_seen)}")
        return 0

    if command == "revoke" and len(args) == 2:
        if store.revoke(args[1]):
            print(f"🗑️ Removed phone {args[1]}")
            return 0
        print(f"❌ No paired phone with id {args[1]}")
        return 1

    if command == "cert" and "--local" in args[1:] and set(args[1:]) <= {"--local", "--share"}:
        return _cert_local(cfg, share, "--share" in args[1:])

    if command == "cert" and len(args) == 1:
        return _cert(cfg, issue)

    print("ℹ️ Usage: python -m jarvis.remote pair | devices | revoke <id> | cert [--local [--share]]")
    return 2


if __name__ == "__main__":
    sys.exit(main())
