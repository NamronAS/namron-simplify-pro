# Namron Simplify – Claude Code-instrukser

@.github/copilot-instructions.md

---

## Claude Code-spesifikke driftsnotater

Disse gjelder i tillegg til arkitekturprinsippene og sprint-statusen over (de er ikke
Copilot-spesifikke, men hører hjemme her fordi de er operasjonelle "hvordan jobbe i
dette repoet"-fakta, ikke arkitektur):

- **Kjøre tester lokalt:** se README.md → "Kjøre tester lokalt". Krever Python 3.12/3.13
  i venv (3.14 er foreløpig ikke kompatibel med pinnet `fastapi`/`pydantic`), og
  `GATEWAY_DB_PATH` satt eksplisitt utenfor Docker (`state_store.py` prøver ellers å
  opprette `/app/data`, som ikke finnes lokalt).
- **Dev-only avhengigheter** (`paho-mqtt`, `pytest`) ligger i
  `api-gateway/requirements-dev.txt`, ikke i `requirements.txt` – sistnevnte er
  produksjonsimaget og skal holdes minimalt.
- **`api-gateway/data/*.db` er gitignored** – ikke committ SQLite-databasen
  (`gateway.db`). `.gitkeep` holder mappen i git.
- **`build_device_payloads` i `ha_client.py`:** `device.state` velges fra entiteten
  hvis domene matcher `device_type` (samme prioritetsrekkefølge som
  `_infer_device_type`), ikke bare første entitet alfabetisk – viktig å bevare denne
  logikken hvis flere entitet-domener legges til på samme enhet.
