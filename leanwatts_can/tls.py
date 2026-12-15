"""One HTTPS context for every network call (updates, GitHub sign-in, Ops dashboard).

It trusts the Windows certificate store AND four public root authorities shipped in ca_roots.pem (USERTrust ECC/RSA for
GitHub, ISRG X1/X2 for Ops and GitHub downloads). A bench PC that never fetched one of those roots from Windows Update
would otherwise refuse GitHub. Certificate and host-name verification stay fully on; this only adds trust anchors.
"""
import ssl
from pathlib import Path

ROOTS = Path(__file__).with_name("ca_roots.pem")


def context():
    ctx = ssl.create_default_context()
    try:
        ctx.load_verify_locations(cafile=str(ROOTS))
    except (OSError, ssl.SSLError):
        pass  # fall back to the system store alone
    return ctx
