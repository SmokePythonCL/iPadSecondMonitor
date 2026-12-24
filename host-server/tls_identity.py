"""Persistent self-signed certificate that identifies this PC to the iPad over Wi-Fi."""

from __future__ import annotations

import datetime
import hashlib
import shutil
import ssl
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from config_manager import get_config_dir, write_private_file

COMMON_NAME = "iPad Second Monitor"
VALID_DAYS = 365 * 20


class IdentityError(Exception):
    """The certificate could not be created or loaded."""


@dataclass
class HostIdentity:
    context: ssl.SSLContext
    fingerprint: bytes


def _generate_with_cryptography() -> str:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, COMMON_NAME)])
    now = datetime.datetime.now(datetime.timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=VALID_DAYS))
        .sign(key, hashes.SHA256())
    )
    pem = serialization.Encoding.PEM
    private_key = key.private_bytes(pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    return (private_key + certificate.public_bytes(pem)).decode("ascii")


def _generate_with_openssl(openssl: str) -> str:
    # The temporary directory is private to this user, so the key never leaks through it
    with tempfile.TemporaryDirectory() as tmp:
        key, certificate = Path(tmp, "key.pem"), Path(tmp, "cert.pem")
        command = [openssl, "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes"]
        command += ["-sha256", "-days", str(VALID_DAYS), "-subj", f"/CN={COMMON_NAME}"]
        command += ["-keyout", str(key), "-out", str(certificate)]
        result = subprocess.run(command, capture_output=True, text=True, timeout=30)
        if result.returncode != 0:
            raise IdentityError(f"openssl falló: {result.stderr.strip()[-200:]}")
        return key.read_text("ascii") + certificate.read_text("ascii")


def _generate() -> str:
    try:
        return _generate_with_cryptography()
    except ImportError:
        openssl = shutil.which("openssl")
        if openssl is None:
            raise IdentityError("falta openssl o el paquete cryptography de Python") from None
        return _generate_with_openssl(openssl)


def load_identity() -> HostIdentity:
    """Load this PC's certificate, creating it on first use.

    An unreadable certificate raises instead of being replaced: a new one would look like an
    impostor to every iPad already paired.
    """
    path = get_config_dir() / "identity.pem"
    try:
        if not path.exists():
            write_private_file(path, _generate(), replace=False)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_3
        # A resumed session never shows the certificate the iPad has to check
        context.num_tickets = 0
        context.load_cert_chain(path)
        pem = path.read_text("ascii")
        certificate = ssl.PEM_cert_to_DER_cert(pem[pem.index("-----BEGIN CERTIFICATE-----") :])
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise IdentityError(f"{path}: {exc}") from exc
    return HostIdentity(context, hashlib.sha256(certificate).digest())
