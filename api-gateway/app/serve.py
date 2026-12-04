"""
Startpunkt i produksjon: HTTP på 8000 og lokal HTTPS på 8443 i samme prosess.

    python -m app.serve

To uvicorn-servere deler én event loop og én app. Bare HTTP-serveren kjører lifespan (mDNS,
claim-kode), ellers ville oppstartslogikken gått to ganger. Signalhåndtering eies her, ikke av
uvicorn: hver uvicorn-server installerer og re-sender signaler selv, og med to servere ville den
første som stoppet drept prosessen før den andre fikk avsluttet pent.

HTTP (8000) beholdes for utvikling, eldre app-bygg og reverse proxy med TLS-terminering. Appen
spør `/discovery` over HTTPS først, så når alle app-bygg er oppdatert kan HTTP stenges for
lokalnettet med `GATEWAY_HTTP_HOST=127.0.0.1` (Pi/host-nettverk). Ikke i Mac-compose: med
docker-bridge når portmappingen bare containerens 0.0.0.0, ikke 127.0.0.1.

Miljøvariabler: `GATEWAY_HOST` (begge, standard 0.0.0.0), `GATEWAY_HTTP_HOST` (bare HTTP,
standard = GATEWAY_HOST), `GATEWAY_PORT` (8000), `GATEWAY_TLS_PORT` (8443).

Utvikling uten TLS fungerer som før: `uvicorn app.main:app --reload`.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal

import uvicorn

from app import local_tls

logger = logging.getLogger("serve")


class _Server(uvicorn.Server):
    @contextlib.contextmanager
    def capture_signals(self):  # noqa: D401 - signaler håndteres i _run()
        yield


async def _run() -> None:
    from app import main as gateway

    host = os.environ.get("GATEWAY_HOST", "0.0.0.0")
    http_host = os.environ.get("GATEWAY_HTTP_HOST", host)
    if not local_tls.tls_enabled() and http_host in {"127.0.0.1", "::1", "localhost"}:
        # Uten TLS er HTTP eneste vei inn - da ville gatewayen vært utilgjengelig for appen.
        logger.warning("GATEWAY_HTTP_HOST=%s with TLS disabled: only local clients can reach the gateway", http_host)
    servers = [
        _Server(
            uvicorn.Config(gateway.app, host=http_host, port=int(os.environ.get("GATEWAY_PORT", 8000)), lifespan="on")
        )
    ]
    if local_tls.tls_enabled():
        material = gateway.init_tls()
        servers.append(
            _Server(
                uvicorn.Config(
                    gateway.app,
                    host=host,
                    port=local_tls.tls_port(),
                    ssl_certfile=material.cert_file,
                    ssl_keyfile=material.key_file,
                    lifespan="off",
                )
            )
        )
    else:
        logger.info("local TLS disabled (GATEWAY_TLS_ENABLED=false)")

    def stop() -> None:
        for server in servers:
            server.should_exit = True

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop)

    tasks = [asyncio.create_task(server.serve()) for server in servers]
    # Stopper én (krasj, portkonflikt), stoppes alle - ellers kjører gatewayen halvveis.
    await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    stop()
    await asyncio.gather(*tasks, return_exceptions=True)


if __name__ == "__main__":
    asyncio.run(_run())
