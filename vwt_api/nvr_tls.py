"""TLS for synchronous ISAPI requests, including explicit legacy IP pins."""

import hashlib
import ssl
from ipaddress import ip_address
from pathlib import Path
from urllib.parse import urlsplit


def client_context(origin, ca):
    if not ca or not Path(ca).name.lower().endswith(".pin.pem"):
        return ssl.create_default_context(cafile=ca)

    path = Path(ca)
    host = str(ip_address(urlsplit(str(origin)).hostname))
    der = ssl.PEM_cert_to_DER_cert(path.read_text(encoding="ascii"))
    if hashlib.sha256(der).hexdigest() != path.name[:-8].lower():
        raise ValueError("Unexpected recorder certificate fingerprint")

    class PinnedSocket(ssl.SSLSocket):
        def do_handshake(self, *args, **kwargs):
            # OpenSSL still checks the chain and validity before HTTPX can send data.
            super().do_handshake(*args, **kwargs)
            cert = self.getpeercert()
            names = [v for rdn in cert["subject"] for k, v in rdn if k == "commonName"]
            if (self.server_hostname != host or self.getpeercert(binary_form=True) != der
                    or "subjectAltName" in cert or names != [host]
                    or cert["issuer"] != cert["subject"]):
                self.close()
                raise ssl.SSLCertVerificationError("Legacy recorder identity mismatch")

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(cadata=der)
    context.check_hostname = False  # Replaced by exact leaf + IP checks above.
    context.sslsocket_class = PinnedSocket
    return context
