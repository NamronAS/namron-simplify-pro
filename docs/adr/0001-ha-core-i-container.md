# ADR 0001: HA Core i container, OS-uavhengig kjøremiljø

- **Status:** Akseptert
- **Dato:** 2026-11-30
- **Berører:** Sprint 0 (0.2–0.4, 0.9), Sprint 1–2 (Drift & OTA, produkt-OS)

## Kontekst

Vi må velge hvordan Home Assistant Core og våre egne tjenester (API Gateway, Mosquitto,
senere Drift & OTA, ICE/P2P, BLE Mesh) skal kjøres på huben. Kravene er:

- Enkelt og robust i drift, tåle hyppige HA-releaser (CRA).
- Ikke låse oss til én maskinvare eller ett OS – vi tester på Pi 3/Pi 4, produktet blir
  trolig CM4/CM5, RK3566 eller tilsvarende.
- Kunne legge til nye protokoller og tjenester (Matter, Thread, BLE Mesh, Zigbee2MQTT) uten
  å endre HA Core.
- Namron skal eie OTA-flyten og stå som produsent etter RED/CRA.
- Ingen sluttbrukerinnlogging direkte mot HA (arkitekturprinsipp 7).

HA støtter i dag to installasjonsmetoder: **HA OS** og **HA Container**. Installasjon i
Python-venv («Core») og «Supervised» er avviklet av HA, det samme er 32-bit-plattformer.

## Beslutning

1. **HA Core kjøres som container** (`ghcr.io/home-assistant/home-assistant`), orkestrert med
   Docker Compose sammen med våre egne tjenester.
2. **Hver ny protokoll/tjeneste er en egen container** som snakker med HA via offentlige
   API-er (WebSocket/REST, MQTT) eller HA sine standardintegrasjoner – f.eks.
   `python-matter-server` (Matter), OTBR (Thread), egen BLE Mesh-tjeneste, Drift & OTA-agent.
3. **OS-et er utskiftbart.** Eneste krav: 64-bit Linux (aarch64/amd64) med Docker.
   - Test/utvikling: Raspberry Pi OS Lite 64-bit (Pi 3/Pi 4), `docker-compose.mac.yml` på Mac.
   - Produkt: minimalt OS med A/B-partisjoner, skrivebeskyttet rot og signerte oppdateringer.
     Valget av produkt-OS tas som egen ADR i Sprint 1–2.
4. **Vi bruker ikke HA OS** (eller Supervisor/add-ons).

## Begrunnelse

- **Støttet og fremtidsrettet:** Container er én av to installasjonsmetoder HA fortsatt
  støtter, og den eneste av dem som lar oss eie OS og OTA.
- **Utvidbarhet:** HA selv kjører Matter og Thread som separate tjenester. Samme mønster
  dekker våre egne tjenester uten tett kobling mot HA (prinsipp 3).
- **Portabilitet:** Samme images kjører på Pi 3, Pi 4 og fremtidig produktmaskinvare. Bytte
  av OS eller hardware er en flytting, ikke en omskriving.
- **Prosessisolasjon:** Feil i gateway eller OTA-agent påvirker ikke HA Core (prinsipp 6).
- **OTA/CRA:** HA-oppdatering = bytte av image-tag med mulighet for rollback, orkestrert av
  vår egen OTA-flyt.

### Hvorfor ikke HA OS

- Nabu Casa styrer OS-oppdateringer, Supervisor og add-on-modellen – vi ville ikke eid
  OTA-flyten, noe som er vanskelig å forsvare som produsent etter CRA.
- Våre tjenester måtte pakkes som HA add-ons.
- Bygget rundt brukerinnlogging i HA, i strid med prinsipp 7.

## Konsekvenser

**Positive**
- Én kjøremodell fra utvikling til produkt.
- Nye protokoller legges til som compose-tjenester.
- Ingen avhengighet til Raspberry Pi OS eller en bestemt distribusjon.

**Negative / ting vi må bygge selv**
- Ingen Supervisor-backup: backup/restore blir en del av Drift & OTA (Sprint 1–2).
- Ingen add-on-butikk: følgetjenester vedlikeholdes som egne compose-tjenester.
- Produkt-OS med A/B-oppdatering må velges og bygges (Debian/Yocto + RAUC, Mender eller
  SWUpdate er kandidater) – egen ADR.
- BLE Mesh-provisionering har ingen standardløsning i HA og må bli egen tjeneste med egen
  radio. Bør startes tidlig.

**Krav som følger av beslutningen**
- Containere for HA og radiotjenester trenger `network_mode: host` og tilgang til
  enheter/D-Bus på target (Zigbee, BLE, mDNS). Gjelder kun `docker-compose.yml`, aldri
  Mac-varianten.
- HA image-tag skal pinnes (ikke `stable`) før produkt, slik at OTA styrer versjonen.
- SBOM (Syft/CycloneDX) genereres per image i CI.

## Relatert

- `docker-compose.yml`, `docker-compose.mac.yml`, `docker-compose.pi3.yml`
- `scripts/pi3-setup.sh`, `scripts/measure.sh` (maskinvaregulv, ticket 0.4/0.9)
- `.github/copilot-instructions.md` – arkitekturprinsipper 3, 6 og 7
