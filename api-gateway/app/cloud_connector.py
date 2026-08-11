"""
Stub-implementasjon av CloudConnector-grensesnittet.
Se cloudconnector-interface-v0.1.md for full spesifikasjon.

Alle metoder er no-op i denne fasen - de logger kallet og returnerer et
plausibelt tomt svar, slik at resten av systemet kan bygges mot det
endelige grensesnittet uten at sky-tjenesten faktisk finnes ennå.
"""
import logging
from datetime import datetime, timezone
from typing import Any

logger = logging.getLogger("cloud_connector")


class CloudConnector:
    """Erstattes med ekte sky-implementasjon i fase 2 (jf. arkitekturnotatets seksjon 2)."""

    # --- Presence ---
    async def register_presence(self, installation_id: str, reachability_info: dict) -> dict:
        logger.info("STUB register_presence(%s, %s)", installation_id, reachability_info)
        return {"ack": True}

    async def revoke_session(self, session_id: str) -> dict:
        logger.info("STUB revoke_session(%s)", session_id)
        return {"ack": True}

    # --- Oppslag / signalering ---
    async def resolve_installation(self, account_id: str) -> dict:
        logger.info("STUB resolve_installation(%s)", account_id)
        return {"installation_id": None, "reachability_hints": []}

    async def exchange_ice_candidates(self, session_id: str, candidates: list) -> list:
        logger.info("STUB exchange_ice_candidates(%s, %s)", session_id, candidates)
        return []

    # --- Identitet ---
    async def sync_user(self, user_id: str, role_data: dict) -> dict:
        logger.info("STUB sync_user(%s, %s)", user_id, role_data)
        return {"ack": True}

    # --- Support ---
    async def create_support_invite(self, installation_id: str, scope: str, expiry_minutes: int) -> dict:
        logger.info("STUB create_support_invite(%s, %s, %s)", installation_id, scope, expiry_minutes)
        return {"invite_code": "STUB-CODE"}

    async def validate_support_token(self, invite_code: str) -> dict:
        logger.info("STUB validate_support_token(%s)", invite_code)
        return {"token": "STUB-TOKEN"}

    async def revoke_support_access(self, session_id: str) -> dict:
        logger.info("STUB revoke_support_access(%s)", session_id)
        return {"ack": True}

    async def log_support_session(self, session_id: str, actions: list) -> dict:
        logger.info("STUB log_support_session(%s, %s)", session_id, actions)
        return {"ack": True}

    # --- OTA / telemetri ---
    async def report_ota_status(self, installation_id: str, target: str, version: str, status: str) -> dict:
        logger.info("STUB report_ota_status(%s, %s, %s, %s)", installation_id, target, version, status)
        return {"ack": True}

    async def publish_event(self, installation_id: str, event_type: str, payload: dict[str, Any]) -> dict:
        logger.info(
            "STUB publish_event(%s, %s, %s) at %s",
            installation_id, event_type, payload, datetime.now(timezone.utc).isoformat(),
        )
        return {"ack": True}


cloud_connector = CloudConnector()
