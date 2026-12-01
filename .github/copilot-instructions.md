# Namron Simplify – AI-instrukser

## Prosjektoversikt

Dette er **Namron Simplify neste generasjon** – en lokal-first smarthjem-plattform bygget på Home Assistant Core (Apache 2.0), pakket inn i eget skall og en egen app. Plattformen erstatter en ekstern leverandørløsning og må tilfredsstille GDPR og CRA (rapporteringsplikt fra 11. september 2026).

Pågående fase: **Sprint 0 – Grunnmur** (tickets 0.1–0.9 fra implementeringsplanen).

---

## Arkitekturprinsipper (følges alltid)

1. **Lokal-first:** Sky er aldri i dataplanet for normal drift. Skyen brukes utelukkende til identitet, presence/signalering (ICE), OTA-orkestrering og telemetri.
2. **API Gateway som eneste inngang:** Appen snakker aldri direkte med HA Core – kun via API Gateway (port 8000). HA sine interne entity-ID-er skal ikke eksponeres direkte til appen.
3. **Vanilla HA:** HA Core holdes så nær upstream som mulig. Ingen tett koblet custom integration med direkte tilgang til HA sine interne Python-objekter – bruk det offentlige WebSocket/REST-API-et. Dette er bevisst valgt for å tåle hyppige HA-releaser (CRA-relevant).
4. **CloudConnector alltid via grensesnitt:** All sky-kommunikasjon går via `CloudConnector`-klassen i `api-gateway/app/cloud_connector.py`. Alle metoder er no-op/stub i denne fasen – signaturene er låst og skal ikke endres uten at hele grensesnittet vurderes.
5. **Strukturert logging med korrelasjons-ID:** All logging bruker JSON-format med `correlation_id` som grunnlag for senere `publishEvent()` og CRA/GDPR-hendelseslogg.
6. **Prosessisolasjon:** Drift & OTA og API Gateway er separate prosesser – en feil i dem skal ikke påvirke HA Core.
7. **Ingen end-user HA-login:** HA Core er et systemlag, ikke et sluttbrukerlogin. Direkt login mot HA lokalt er ikke et godkjent end-user-path. App- og sluttbrukerautentisering skjer kun via Simplify Pro-konto og API Gateway. Standard HA-bruker brukes kun for drift/operasjonell vedlikehold og skal ikke være tilgjengelig som vanlig app-login.
8. **QR som setup/recovery-backup:** QR-kode på produktet/installasjonen brukes kun som backup for oppdaging, onboarding og gjenoppretting av systemtilknytning med kortlevd setup-token. QR er aldri hovedidentitet eller hovedautentisering; hovedidentitet er Simplify Pro-kontoen.

---

## Modulstruktur

| Modul | Ansvar | Plassering |
|---|---|---|
| **API Gateway** | Eneste inngang for appen. FastAPI, autentisering, proxy mot HA WebSocket/REST | `api-gateway/` |
| **HA Core** | Automasjonsmotor, ZHA (Zigbee), BLE-integrasjon | kjører i Docker via `docker-compose.yml` |
| **Drift & OTA** | Enhets-onboarding, OTA-agent, event-bus/telemetri | (ikke implementert ennå – Sprint 1-2) |
| **CloudConnector** | Sky-grensesnitt, stubbet i nåværende fase | `api-gateway/app/cloud_connector.py` |
| **ZHA-quirks** | Oversetter Namron-avvik fra ZCL til standard ZHA-entiteter (ZHA sin offisielle utvidelsesmekanisme, ikke custom integration) | `zha_quirks/quirks/` (montert som `/config/custom_zha_quirks`) |

---

## CloudConnector-grensesnitt

Fullstendig spesifikasjon: `cloudconnector-interface-v0.1.md`. Metodene er gruppert i domenene:

- **Presence:** `register_presence()`, `revoke_session()`
- **Oppslag/signalering (P2P/ICE):** `resolve_installation()`, `exchange_ice_candidates()`
- **Identitet:** `sync_user()`
- **Support:** `create_support_invite()`, `validate_support_token()`, `revoke_support_access()`, `log_support_session()`
- **OTA/telemetri:** `report_ota_status()`, `publish_event()`

**Regel:** Alle nye sky-kall implementeres som metoder på `CloudConnector` – aldri som direkte HTTP-kall fra annen kode. Stub-metoder logger kallet og returnerer et plausibelt tomt svar.

---

## Teknologistack

- **API Gateway:** Python 3.11+, FastAPI, uvicorn, httpx (for HA-proxy), pydantic
- **HA Core:** Home Assistant (Docker, `ghcr.io/home-assistant/home-assistant:stable`)
- **Infrastruktur:** Docker Compose (to varianter – se under)
- **Hardware target:** Raspberry Pi 4 (8 GB RAM, 128 GB NVMe)

### Docker Compose-varianter

| Fil | Bruksområde | Særtrekk |
|---|---|---|
| `docker-compose.mac.yml` | Utvikling på Mac | Portmapping (`8123:8123`), ingen `privileged`/dbus – ingen Zigbee/BLE |
| `docker-compose.yml` | Testing på RPi4 | `network_mode: host`, `--privileged`, dbus-mount – nødvendig for Zigbee/BLE/mDNS |

Aldri bruk Pi-compose-filen lokalt på Mac for ytelsestesting – den gir ikke reelle tall.

---

## Kodekonvensjoner (API Gateway)

- **Asynkron kode overalt:** Alle ruter og CloudConnector-metoder er `async def`.
- **Logging:** Bruk `logging.getLogger("modul_navn")` – ikke `print()`. Logg alle innkommende kall i CloudConnector på INFO-nivå.
- **Returtyper:** FastAPI-ruter returnerer alltid `dict` (eller Pydantic-modell) – ikke rå strenger.
- **Feilhåndtering:** Bruk FastAPI `HTTPException` for feil som skal eksponeres til klienten. Interne feil logges og kastes videre.
- **Ingen hardkodede hemmeligheter:** Bruk miljøvariabler for tokens, nøkler og credentials.
- **TODO-kommentarer:** Bruk `# TODO (ticket X.Y):` for kjente hull som tilhører en bestemt sprint-ticket.

---

## HA-registre og fleet-synk (fremtidig)

HA har `DeviceRegistry`, `EntityRegistry`, `AreaRegistry` og `FloorRegistry` lokalt. Fleet-registeret i skyen bygges som en tynn indeks mot disse – ikke en parallell datamodell. Synk skjer via `publishEvent()` med typer som `device_registry_delta`, `area_registry_delta` osv., nøkkelt på `(installation_id, ha_device_id)`.

**Bevisst valg:** `ha_device_id`/`ha_area_id`/`ha_floor_id` beholdes som HA sine egne ID-er, aldri regenerert – gir idempotent synk.

---

## OTA-manifest (Sprint 1-2)

To targets: `system` (HA Core + skall) og `device` (Zigbee/BLE-firmware).

Nøkkelkrav:
- `signature` + `signing_key_id` er **obligatorisk** – avvis alltid usignert eller feilsignert image, ingen unntak
- `mandatory` + `security_advisory_id` for CRA-koblet tvungen oppdatering
- `rollout_policy` med staged rings: `internal → canary_5pct → expand_25pct → full`
- System-siden: A/B-partisjon med rollback-garanti. Enhets-siden: mer konservativ staging (OTA-cluster-støtte varierer per leverandør)

---

## Support-tilgang

- Bruker inviterer support inn (`createSupportInvite`) eller godkjenner supportens forespørsel
- Support-token: kortlevd JWT (`role: administrator`, `is_support_session: true`), fornyes hvert 10–15 min
- Administrator = full operasjonell tilgang, **med kun to unntak reservert eier**: slette system/konto og overføre eierskap
- To-lags revokering: manglende tokenfornyelse (naturlig utløp) + aktivt kill-signal via presence-kanal
- Sanntidsvarsling: `support_session_started`/`ended` kringkastes til alle tilkoblede app-klienter – synlig banner i appen er obligatorisk
- Audit-logg: sesjonshendelser i samme strukturerte hendelseslogg som GDPR/CRA generelt (korrelert på `session_id`) – ikke egen logg-silo

---

## GDPR/CRA-hensyn

- **SBOM:** Syft/CycloneDX i CI fra første commit – ikke utsett dette
- **Hendelseslogg:** Én strukturert kilde (JSON, korrelasjons-ID) gjenbrukes til support-audit, feilrateovervåkning og CRA-rapportering
- **Samtykke:** Modelleres som eget `consent_records`-objekt – ikke implisitt
- **Dataminimering:** Ingen full EntityRegistry-speiling i sky – fleet-formålet trenger enhetsnivå og status, ikke hver entitet med brukersatte navn
- **CRA-frist:** Rapportering av aktivt utnyttede sårbarheter og alvorlige hendelser må være operativt **før lansering i EU** (frist 11. september 2026)

---

## Tilkoblingsflyt (P2P-arkitektur)

```
App → sky: resolveInstallation(accountId) → reachabilityHints
App → installasjon: direkte lokal (mDNS) hvis samme nettverk
App → installasjon: P2P via STUN/ICE (sky kun til signalering)
App → installasjon: TURN-relay som siste utvei (skal overvåkes som kostnadsindikator)
```

P2P-teknologi: standard ICE (RFC 8445), slank ICE-only-bibliotek (`libjuice`/`pion-ice`) – ikke full WebRTC-stack.

`reachabilityHints` inneholder `local` (mDNS + IP), `ice` (ufrag/pwd/kandidater) og `turn_credentials` (HMAC-generert, tidsbegrenset). `ufrag`/`pwd` er alltid sesjonsspesifikke – aldri gjenbrukt.

---

## Pågående sprint-tickets (Sprint 0)

| Ticket | Beskrivelse | Status |
|---|---|---|
| 0.1 | CI-pipeline for RPi4 | I gang |
| 0.2 | HA Core installert og verifisert på target | I gang |
| 0.3 | ZHA + BLE, 2–3 Namron-testenheter koblet til | Avhenger av 0.2 |
| 0.4 | Belastningstest: RAM/CPU med 20–30 enheter over 48t | Avhenger av 0.3 |
| 0.5 | `CloudConnector`-grensesnitt som kode (stubbet) ✅ | Ferdig |
| 0.6 | Minimal API Gateway: autentisering + HA-proxy ✅ | Skjelett ferdig |
| 0.7 | Verifiser at HA-registre gir mening via API | Avhenger av 0.2 |
| 0.8 | Strukturert lokal logging (JSON, korrelasjons-ID) | I gang |
| 0.9 | Dokumenter RAM/CPU/lagring fra 0.4 som BOM-input | Avhenger av 0.4 |

---

## Hva som ikke skal gjøres

- Ikke bygg tett koblet HA custom integration (Python-interne APIer) – bruk det offentlige WebSocket/REST-API-et
- Ikke implementer sky-funksjonalitet i `CloudConnector` ennå – alt er stub inntil sky-fasen
- Ikke eksponer HA-interne entity-ID-er direkte i API Gateway-responsene
- Ikke legg telemetri eller GDPR-relevante hendelser i egne separate logger – alt i én strukturert kilde
- Ikke bruk `network_mode: host` eller `--privileged` i Mac-compose-filen
