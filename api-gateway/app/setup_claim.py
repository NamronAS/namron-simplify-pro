"""
Claim-kode for førstegangsoppsett: bevis på at den som oppretter eierkontoen har tilgang til selve
gatewayen, ikke bare er på samme nett.

Uten dette var `POST /accounts/setup` førstemann-til-mølla for alt på LAN-et. Nå må appen sende
en engangskode som bare vises der man har fysisk/administrativ tilgang:

  - Pi/appliance: konsollen (HDMI) og loggen
  - Docker/server: `docker logs <container>` (samme mønster som Portainer/Jenkins sitt
    startpassord)
  - senere: BLE fra appen (DIY uten skjerm) og trykt QR på etiketten (levert gateway, settes
    via `GATEWAY_CLAIM_TOKEN`)

Koden vises som `XXXX-XXXX` (Crockford base32, 40 bit) og som QR med en `simplify://claim`-URI
som også bærer sertifikatets SPKI-fingeravtrykk - appen får da både tillatelse til å opprette
eier og tillit til gatewayens lokale HTTPS i samme skann (se local_tls.py).

Koden lever til eierkonto er opprettet eller gatewayen restartes (da lages en ny). Feil kode
teller mot en felles grense; etter `MAX_ATTEMPTS` feil stenges oppsettet i `LOCKOUT_SECONDS`. 40
bit med 10 forsøk per 5 minutter kan ikke gjettes, og koden kan ikke brute-forces ved å bytte
IP. Ulempen - at noen på nettet kan blokkere oppsettet midlertidig - er akseptert.

**Koden er en hemmelighet.** Den logges bevisst lokalt (stdout), men disse loggene må aldri
videresendes via CloudConnector.publish_event()/telemetri - loggeren heter `setup_claim` slik at
den kan filtreres bort når hendelsesloggen kobles mot skyen.
"""
from __future__ import annotations

import hmac
import logging
import os
import secrets
import time
from collections.abc import Callable
from urllib.parse import urlencode

logger = logging.getLogger("setup_claim")

MAX_ATTEMPTS = 10
LOCKOUT_SECONDS = 300
# Crockford base32: ingen I/L/O/U, så koden tåler å bli lest høyt og skrevet av for hånd.
_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_CONFUSABLES = str.maketrans({"O": "0", "I": "1", "L": "1"})


class ClaimError(Exception):
    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def claim_required() -> bool:
    return os.environ.get("GATEWAY_CLAIM_REQUIRED", "true").strip().lower() not in {"0", "false", "no", "off"}


def normalize(code: str) -> str:
    """`abcd-efgh`, `ABCD EFGH` og `ABCDEFGH` er samme kode; O/I/L tolkes som 0/1/1."""
    return "".join(ch for ch in code.upper() if ch.isalnum()).translate(_CONFUSABLES)


def generate_code() -> str:
    raw = "".join(secrets.choice(_ALPHABET) for _ in range(8))
    return f"{raw[:4]}-{raw[4:]}"


class ClaimManager:
    def __init__(
        self,
        *,
        code_factory: Callable[[], str] = generate_code,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._code_factory = code_factory
        self._clock = clock
        self._code: str | None = None
        self._failures = 0
        self._locked_until = 0.0

    @property
    def active(self) -> bool:
        return self._code is not None

    def ensure_code(self) -> str:
        """Gjeldende kode, eller en ny. `GATEWAY_CLAIM_TOKEN` gir en fast kode (fabrikk-QR)."""
        if self._code is None:
            preset = os.environ.get("GATEWAY_CLAIM_TOKEN", "").strip()
            self._code = preset or self._code_factory()
            self._failures = 0
            self._locked_until = 0.0
        return self._code

    def verify(self, presented: str | None) -> None:
        """Kaster ClaimError ved manglende/feil kode eller under utestengning."""
        if not claim_required():
            return
        now = self._clock()
        if now < self._locked_until:
            raise ClaimError(429, "Too many wrong setup codes - try again later")
        expected = normalize(self.ensure_code())
        if presented and hmac.compare_digest(normalize(presented), expected):
            return
        self._failures += 1
        logger.warning("wrong setup code", extra={"failures": self._failures})
        if self._failures >= MAX_ATTEMPTS:
            self._locked_until = now + LOCKOUT_SECONDS
            self._failures = 0
            logger.warning("setup locked after repeated wrong codes", extra={"seconds": LOCKOUT_SECONDS})
        raise ClaimError(403, "Missing or wrong setup code")

    def consume(self) -> None:
        """Eierkonto er opprettet - koden skal aldri virke igjen."""
        self._code = None
        self._failures = 0
        self._locked_until = 0.0


def claim_uri(*, installation_id: str, code: str, spki_sha256: str | None, host: str | None) -> str:
    params = {"v": "1", "id": installation_id, "t": normalize(code)}
    if spki_sha256:
        params["fp"] = spki_sha256
    if host:
        params["h"] = host
    return "simplify://claim?" + urlencode(params)


def render_qr(data: str) -> list[str]:
    """QR som tekstlinjer med halvblokker (to moduler per tegn i høyden).

    Lyse moduler tegnes som fylte blokker, mørke som mellomrom - slik `qrencode -t UTF8` gjør - så
    koden blir riktig vei på en mørk terminal/`docker logs`, som er det vanlige. Med lys bakgrunn
    blir den invertert; de fleste skannere (inkl. iOS-kamera) leser den likevel.
    """
    import segno

    qr = segno.make(data, error="m", micro=False)
    border = 2
    matrix = [list(row) for row in qr.matrix]
    size = len(matrix)
    dark = lambda r, c: 0 <= r < size and 0 <= c < size and bool(matrix[r][c])  # noqa: E731
    lines = []
    for r in range(-border, size + border, 2):
        line = []
        for c in range(-border, size + border):
            top_light = not dark(r, c)
            bottom_light = not dark(r + 1, c)
            line.append({(True, True): "█", (True, False): "▀", (False, True): "▄", (False, False): " "}[(top_light, bottom_light)])
        lines.append("".join(line))
    return lines


def log_banner(*, code: str, uri: str) -> None:
    lines = [
        "",
        "=" * 60,
        " Simplify Pro - førstegangsoppsett",
        f" Oppsettkode: {code}",
        " Skann QR-koden med Simplify-appen, eller skriv inn koden.",
        "=" * 60,
        *render_qr(uri),
        "",
    ]
    for line in lines:
        logger.info(line)
