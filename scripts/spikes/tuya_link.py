#!/usr/bin/env python3
"""Spike: koble en Tuya/Smart Life-konto til HA via det offentlige config-flow-API-et.

Formål (se docs/design/tuya-cloud-beta.md):
  * verifisere at gatewayen kan styre HA sin Tuya-flyt uten custom integration,
  * hente ut QR-innholdet slik appen må vise det,
  * se hvilke felter (model_id = Tuya-PID, model, manufacturer) vi får i device registry.

Bruk (fra repo-roten, med gatewayens venv):
  export HA_BASE_URL=http://192.168.99.59:8123
  export HA_TOKEN=...            # langlevd HA-token, aldri committ
  python scripts/spikes/tuya_link.py start <user_code>   # -> flow_id + QR (PNG hvis `qrcode` er installert)
  # skann QR med Smart Life og godkjenn, deretter:
  python scripts/spikes/tuya_link.py finish <flow_id>
  python scripts/spikes/tuya_link.py devices             # Tuya-enheter i device registry
  python scripts/spikes/tuya_link.py abort <flow_id>
  python scripts/spikes/tuya_link.py remove              # fjern Tuya-config-entry etter test

NB: `finish` før godkjenning får HA til å lage en NY QR-kode (den gamle blir ugyldig).
Ikke poll med `finish` – det er et av spike-funnene.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

import httpx
import websockets

BASE = os.environ.get("HA_BASE_URL", "http://localhost:8123").rstrip("/")
TOKEN = os.environ.get("HA_TOKEN", "")
OUT_DIR = Path(os.environ.get("TUYA_SPIKE_OUT", "/tmp/tuya-spike"))


def _client() -> httpx.Client:
    if not TOKEN:
        sys.exit("HA_TOKEN mangler i miljøet")
    return httpx.Client(
        base_url=BASE, headers={"Authorization": f"Bearer {TOKEN}"}, timeout=20
    )


def _qr_data(step: dict) -> str | None:
    for field in step.get("data_schema") or []:
        qr = (field.get("selector") or {}).get("qr_code")
        if qr:
            return qr.get("data")
    return None


def _report_step(step: dict) -> None:
    summary = {
        k: step.get(k)
        for k in ("flow_id", "type", "step_id", "errors", "description_placeholders", "reason", "title")
        if step.get(k) is not None
    }
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    data = _qr_data(step)
    if not data:
        return
    token = data.split("token=", 1)[-1]
    print(f"\nQR-innhold : {data}")
    print(f"Token      : {token[:6]}… ({len(token)} tegn)")
    print("Deep link-kandidater å teste på telefonen (spike-punkt):")
    for candidate in (data, f"tuyasmart://{data}", f"smartlife://{data}"):
        print(f"  {candidate}")
    try:
        import qrcode  # valgfri

        OUT_DIR.mkdir(parents=True, exist_ok=True)
        path = OUT_DIR / f"tuya-qr-{step['flow_id'][:8]}.png"
        qrcode.make(data).save(path)
        print(f"\nQR lagret som bilde: {path}  (test: skann fra album i Smart Life)")
        qr = qrcode.QRCode(border=1)
        qr.add_data(data)
        qr.print_ascii(invert=True)
    except ImportError:
        print("\n(`pip install qrcode` for PNG/ASCII-QR)")


def cmd_start(user_code: str) -> None:
    with _client() as c:
        step = c.post("/api/config/config_entries/flow", json={"handler": "tuya"}).raise_for_status().json()
        step = c.post(
            f"/api/config/config_entries/flow/{step['flow_id']}", json={"user_code": user_code}
        ).raise_for_status().json()
    _report_step(step)


def cmd_finish(flow_id: str) -> None:
    with _client() as c:
        step = c.post(f"/api/config/config_entries/flow/{flow_id}", json={}).raise_for_status().json()
    if step.get("type") == "create_entry":
        entry = step.get("result") or {}
        print(f"Koblet! config entry: {entry.get('entry_id')} tittel: {step.get('title')}")
    else:
        print("Ikke godkjent ennå – HA har laget en NY QR-kode:")
    _report_step(step)


def cmd_abort(flow_id: str) -> None:
    with _client() as c:
        c.delete(f"/api/config/config_entries/flow/{flow_id}").raise_for_status()
    print("Flow avbrutt")


async def _ws(*messages: dict) -> list:
    url = BASE.replace("http", "ws", 1) + "/api/websocket"
    async with websockets.connect(url, open_timeout=5, max_size=None) as ws:
        await ws.recv()
        await ws.send(json.dumps({"type": "auth", "access_token": TOKEN}))
        if json.loads(await ws.recv()).get("type") != "auth_ok":
            sys.exit("HA-autentisering feilet")
        results = []
        for i, msg in enumerate(messages, start=1):
            await ws.send(json.dumps({"id": i, **msg}))
            while True:
                resp = json.loads(await ws.recv())
                if resp.get("id") == i:
                    results.append(resp.get("result"))
                    break
        return results


def _tuya_entries() -> list[dict]:
    with _client() as c:
        entries = c.get("/api/config/config_entries/entry").raise_for_status().json()
    return [e for e in entries if e.get("domain") == "tuya"]


def cmd_devices() -> None:
    entry_ids = {e["entry_id"] for e in _tuya_entries()}
    if not entry_ids:
        sys.exit("Ingen Tuya-config-entry")
    devices, entities = asyncio.run(
        _ws({"type": "config/device_registry/list"}, {"type": "config/entity_registry/list"})
    )
    per_device: dict[str, list[str]] = {}
    for ent in entities:
        if ent.get("config_entry_id") in entry_ids and ent.get("device_id"):
            per_device.setdefault(ent["device_id"], []).append(ent["entity_id"].split(".")[0])
    rows = [d for d in devices if entry_ids & set(d.get("config_entries") or [])]
    print(f"{len(rows)} Tuya-enheter\n")
    for d in rows:
        print(json.dumps({
            "name": d.get("name_by_user") or d.get("name"),
            "manufacturer": d.get("manufacturer"),
            "model": d.get("model"),
            "model_id (PID)": d.get("model_id"),
            "via_device_id": d.get("via_device_id"),
            "disabled_by": d.get("disabled_by"),
            "domains": sorted(set(per_device.get(d["id"], []))),
        }, ensure_ascii=False))


def cmd_remove() -> None:
    with _client() as c:
        for e in _tuya_entries():
            c.delete(f"/api/config/config_entries/entry/{e['entry_id']}").raise_for_status()
            print(f"Fjernet {e['entry_id']} ({e.get('title')})")


def main() -> None:
    args = sys.argv[1:]
    cmds = {"start": cmd_start, "finish": cmd_finish, "abort": cmd_abort, "devices": cmd_devices, "remove": cmd_remove}
    if not args or args[0] not in cmds:
        sys.exit(__doc__)
    cmds[args[0]](*args[1:])


if __name__ == "__main__":
    main()
