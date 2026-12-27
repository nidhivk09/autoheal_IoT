#!/usr/bin/env python3
"""Self-signed TLS certificate for the hub's local IoT Hub REST API
(https://localhost:8443). Trusted only by the demo's own processes, through
REQUESTS_CA_BUNDLE (demo_common.py)."""
import datetime as dt
import ipaddress

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

import demo_common

demo_common.TLS_DIR.mkdir(parents=True, exist_ok=True)
cert_path, key_path = demo_common.TLS_DIR / "cert.pem", demo_common.TLS_DIR / "key.pem"
if cert_path.exists() and key_path.exists():
    raise SystemExit(0)

key = ec.generate_private_key(ec.SECP256R1())
name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
now = dt.datetime.now(dt.timezone.utc)
cert = (
    x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
    .serial_number(x509.random_serial_number())
    .not_valid_before(now - dt.timedelta(days=1)).not_valid_after(now + dt.timedelta(days=3650))
    .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost"),
                                                x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), False)
    .add_extension(x509.BasicConstraints(ca=True, path_length=None), True)
    .sign(key, hashes.SHA256())
)
key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                       serialization.NoEncryption()))
cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
print("generated", cert_path)
