"""
Lokal HTTPS for API Gatewayen.

Ved første oppstart lager gatewayen sitt eget nøkkelpar (EC P-256) og et selvsignert sertifikat i
`<data>/tls/`. Sertifikatet er ikke godkjent av noen CA. Appen stoler på det fordi den får
fingeravtrykket via en kanal som beviser fysisk tilgang (QR/claim-kode fra konsollen eller
`docker logs`, senere BLE og trykt etikett) - se setup_claim.py og
docs/api/app_api.md#local-https.

Fingeravtrykket er SHA-256 av den offentlige nøkkelen (SPKI), ikke av hele sertifikatet. Da kan
sertifikatet fornyes (ny gyldighet, nye navn) med samme nøkkel uten at appens pin brytes. Nøkkelen
byttes bare ved tilbakestilling, og da må appen pares på nytt.

Eget sertifikat (bedrift med intern CA, eget domene): sett `GATEWAY_TLS_CERT_FILE` og
`GATEWAY_TLS_KEY_FILE`. Da genereres ingenting, og fingeravtrykket regnes av det oppgitte
sertifikatet. TLS-terminering i reverse proxy: sett `GATEWAY_TLS_ENABLED=false` og la proxyen
snakke HTTP med port 8000.

Privatnøkkelen forlater aldri gatewayen og logges aldri.
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import logging
import os
from dataclasses import dataclass
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

logger = logging.getLogger("local_tls")

DEFAULT_TLS_PORT = 8443
# Lang gyldighet med vilje: sertifikatet er pinnet på nøkkel, ikke utstedt av en CA, så kort
# levetid gir ingen sikkerhet her - bare brudd hvis gatewayen står uten fornyelse.
_CERT_VALIDITY_DAYS = 3650


@dataclass(frozen=True)
class TlsMaterial:
    cert_file: str
    key_file: str
    spki_sha256: str  # base64url uten padding - kompakt nok for QR
    generated: bool  # True = vårt selvsignerte, False = oppgitt av operatøren


def tls_enabled() -> bool:
    return os.environ.get("GATEWAY_TLS_ENABLED", "true").strip().lower() not in {"0", "false", "no", "off"}


def tls_port() -> int:
    return int(os.environ.get("GATEWAY_TLS_PORT", DEFAULT_TLS_PORT))


def _default_tls_dir() -> Path:
    db_path = os.environ.get("GATEWAY_DB_PATH", "/app/data/gateway.db")
    return Path(db_path).parent / "tls"


def spki_fingerprint(cert: x509.Certificate) -> str:
    spki = cert.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return base64.urlsafe_b64encode(hashlib.sha256(spki).digest()).rstrip(b"=").decode()


def ensure_tls_material(*, common_name: str, tls_dir: Path | None = None) -> TlsMaterial:
    """Returnerer sertifikat og nøkkel å serve med, og genererer dem første gang."""
    explicit_cert = os.environ.get("GATEWAY_TLS_CERT_FILE", "").strip()
    explicit_key = os.environ.get("GATEWAY_TLS_KEY_FILE", "").strip()
    if explicit_cert or explicit_key:
        if not (explicit_cert and explicit_key):
            raise RuntimeError("GATEWAY_TLS_CERT_FILE og GATEWAY_TLS_KEY_FILE må settes sammen")
        cert = x509.load_pem_x509_certificate(Path(explicit_cert).read_bytes())
        return TlsMaterial(explicit_cert, explicit_key, spki_fingerprint(cert), generated=False)

    directory = tls_dir or _default_tls_dir()
    cert_path = directory / "gateway.crt"
    key_path = directory / "gateway.key"

    if key_path.exists():
        key = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
    else:
        directory.mkdir(parents=True, exist_ok=True)
        key = ec.generate_private_key(ec.SECP256R1())
        # 0600 fra første byte - ikke skriv først og stram inn etterpå.
        fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(
                key.private_bytes(
                    serialization.Encoding.PEM,
                    serialization.PrivateFormat.PKCS8,
                    serialization.NoEncryption(),
                )
            )
        logger.info("generated gateway TLS key", extra={"path": str(key_path)})

    cert = _load_cert(cert_path)
    if cert is None or not _matches(cert, key) or _expires_soon(cert):
        cert = _self_signed(key, common_name)
        cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        logger.info("issued self-signed gateway certificate", extra={"common_name": common_name})

    return TlsMaterial(str(cert_path), str(key_path), spki_fingerprint(cert), generated=True)


def _load_cert(path: Path) -> x509.Certificate | None:
    try:
        return x509.load_pem_x509_certificate(path.read_bytes())
    except (OSError, ValueError):
        return None


def _matches(cert: x509.Certificate, key) -> bool:
    fmt = (serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    return cert.public_key().public_bytes(*fmt) == key.public_key().public_bytes(*fmt)


def _expires_soon(cert: x509.Certificate) -> bool:
    return cert.not_valid_after_utc - dt.datetime.now(dt.UTC) < dt.timedelta(days=30)


def _self_signed(key, common_name: str) -> x509.Certificate:
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    now = dt.datetime.now(dt.UTC)
    return (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=_CERT_VALIDITY_DAYS))
        # Navnet er informativt - klienter som pinner SPKI sjekker ikke vertsnavn/IP, siden
        # gatewayens adresse kan endre seg (DHCP) uten at det er et tillitsproblem.
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(common_name)]), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]), critical=False
        )
        .sign(key, hashes.SHA256())
    )
