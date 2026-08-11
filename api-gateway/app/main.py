"""
Namron Simplify - API Gateway (skjelett)
Eneste inngang for Simplify-appen. Se arkitekturnotatets seksjon 2.

Kjør lokalt: uvicorn app.main:app --reload
Kjør i Docker: se docker-compose.yml / docker-compose.mac.yml
"""
import logging

from fastapi import FastAPI

from app.cloud_connector import cloud_connector

logging.basicConfig(level=logging.INFO)

app = FastAPI(title="Namron Simplify API Gateway", version="0.1.0")


@app.get("/health")
async def health() -> dict:
    return {"status": "ok"}


@app.get("/cloud-connector/ping")
async def cloud_connector_ping() -> dict:
    """Demonstrerer at CloudConnector-stubben er koblet til og fungerer."""
    result = await cloud_connector.publish_event(
        installation_id="dev-installation",
        event_type="gateway_started",
        payload={"note": "api gateway skjelett kjører"},
    )
    return {"cloud_connector_stub_response": result}


# TODO (ticket 0.6): proxy et lite sett HA WebSocket/REST-kall her,
# uten å eksponere HA sine interne entity-ID-er direkte til appen.
