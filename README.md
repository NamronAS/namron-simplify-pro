# Namron Simplify – Sprint 0 starter

Dekker tickets 0.1–0.3 fra implementeringsplanen: repo/CI-grunnlag, HA Core på RPi4, og tilkobling av 2–3 testenheter.

## Del 1 – Fysisk oppsett av RPi4

1. Last ned **Raspberry Pi Imager** (raspberrypi.com/software).
2. Flash **Raspberry Pi OS Lite (64-bit)** til NVMe-en (via USB-adapter fra utviklingsmaskinen, eller boot fra SD først og migrer over).
3. Bruk Imager sitt "avanserte innstillinger"-tannhjul til å forhåndskonfigurere hostname, SSH (aktiver med nøkkel), WiFi/Ethernet og brukernavn før du flasher – da slipper du skjerm/tastatur på selve Pi-en.
4. Sett inn NVMe, koble til strøm og nettverk, vent ~1 min på første oppstart.

## Del 2 – VS Code Remote-SSH-oppsett

1. Installer **Remote - SSH**-extensionen i VS Code (ligger i `.vscode/extensions.json` i dette repoet – VS Code foreslår den automatisk når du åpner mappen).
2. `Cmd/Ctrl+Shift+P` → `Remote-SSH: Connect to Host` → skriv inn `pi@<pi-ens-ip-eller-hostname>`.
3. VS Code åpner et nytt vindu koblet direkte til Pi-en – terminalen, filsystemet og extensions kjører nå på selve enheten.
4. Klon/kopier dette repoet til Pi-en (eller åpne en mappe direkte på Pi-en via `File > Open Folder` i det tilkoblede vinduet).

## Del 3 – Kjør Home Assistant Core

Fra en terminal i VS Code **koblet til Pi-en** (viktig – ikke lokal terminal):

```bash
chmod +x setup-pi.sh
./setup-pi.sh
```

Dette installerer Docker, og starter HA Core via `docker-compose.yml`. Merk: `--privileged`, `network_mode: host` og dbus-mount er nødvendig for Bluetooth/BLE- og mDNS-tilgang – se arkitekturnotatets seksjon 2 for begrunnelse.

Åpne `http://<pi-ip>:8123` i nettleseren og fullfør onboarding-veiviseren (oppretter owner-kontoen).

## Del 4 – Koble til Zigbee-koordinator (SkyConnect)

1. Plugg SkyConnect i en USB-port på Pi-en.
2. I HA: **Innstillinger → Enheter og tjenester → Legg til integrasjon → ZHA**.
3. ZHA finner SkyConnect automatisk på seriell-porten (typisk `/dev/ttyUSB0` eller `/dev/serial/by-id/...`).
4. Sett Zigbee-nettverket i inkluderingsmodus og koble til 2–3 fysiske Namron-testenheter (ticket 0.3).

## Del 5 – BLE

BLE-integrasjonen bruker Pi-ens innebygde Bluetooth-adapter direkte (derfor dbus-mounten i `docker-compose.yml`) – legg til **Bluetooth**-integrasjonen i HA på samme måte som ZHA over.

## Neste steg

Når dette kjører: gå videre til ticket 0.4 (belastningstest) og 0.5–0.8 (API Gateway/event-bus/`CloudConnector`-stubbing) fra implementeringsplanen.

## Del 6 – Utvikle raskt på Mac, teste maskinvare på Pi

For rask iterasjon på programvare (API Gateway, `CloudConnector`-stubbing, HA-automasjoner/registre) uten å være avhengig av en tilkoblet Pi:

```bash
docker compose -f docker-compose.mac.yml up -d
```

Dette bruker portmapping (`8123:8123`) i stedet for `network_mode: host`, og har ingen `privileged`/dbus-mount – **ingen Zigbee- eller BLE-tilgang på Mac**. `docker-compose.yml` (Pi-varianten) er nødvendig så snart noe skal testes mot ekte enheter, mDNS-oppdagelse, eller for reelle ytelsestall (ticket 0.4).

**Anbefalt flyt:**
1. Utvikle og iterer på Mac med `docker-compose.mac.yml`
2. Kopier `config/`-mappen over til Pi-en (f.eks. `rsync -av config/ pi@<pi-ip>:~/namron-simplify-starter/config/`) når noe skal testes mot maskinvare
3. Kjør `docker-compose.yml` på Pi-en for Zigbee/BLE/ytelsestesting

Vær obs på at HA sin `config/.storage`-mappe inneholder maskinspesifikke ID-er (device/entity-registre) – ved første overføring til Pi kan det være enklere å starte med tom config og heller re-onboarde enn å risikere inkonsistens mellom registre opprettet på Mac og faktiske Zigbee/BLE-enheter på Pi.

## Del 7 – API Gateway-skjelett (ticket 0.6)

Ny tjeneste i begge compose-filene: `api-gateway/`, en minimal FastAPI-app med `CloudConnector`-stubben (`app/cloud_connector.py`) allerede koblet til. Kjører på port 8000.

- `GET http://localhost:8000/health` – enkel helsesjekk
- `GET http://localhost:8000/cloud-connector/ping` – demonstrerer at stubben svarer

`./api-gateway/app` er volum-mountet inn i containeren, så endringer i koden krever kun en restart av tjenesten (`docker compose restart api-gateway`), ikke full rebuild – rebuild trengs bare når `requirements.txt` endres.

### Kjøre tester lokalt

```bash
cd api-gateway
python3 -m venv .venv && source .venv/bin/activate   # bruk Python 3.12/3.13 – 3.14 er ikke kompatibel med pinnet fastapi/pydantic ennå
pip install -r requirements-dev.txt
GATEWAY_DB_PATH=./data/gateway.db python -m pytest tests -q
```

`GATEWAY_DB_PATH` må settes eksplisitt utenfor Docker – uten den forsøker `state_store.py` å opprette `/app/data`, som ikke finnes lokalt.

## Del 0 – Fra scratch: Docker + VS Code

Hvis Docker Desktop og VS Code ikke er installert ennå:

1. Last ned **Docker Desktop** fra docker.com/products/docker-desktop (velg riktig variant: Apple Silicon eller Intel)
2. Installer og start Docker Desktop – vent til hval-ikonet i menylinjen viser "Docker Desktop is running"
3. Last ned **VS Code** fra code.visualstudio.com
4. Pakk ut `namron-simplify-starter.zip` og åpne mappen i VS Code (`File > Open Folder`)
5. VS Code spør om å installere anbefalte extensions (fra `.vscode/extensions.json`) – trykk "Install All"
6. Åpne en terminal i VS Code (`` Ctrl+` ``) og kjør:
   ```bash
   docker compose -f docker-compose.mac.yml up -d --build
   ```
7. Sjekk at alt kjører: `docker compose -f docker-compose.mac.yml ps` – begge tjenestene skal vise "running"
8. Åpne `http://localhost:8123` (HA onboarding) og `http://localhost:8000/health` (API Gateway) i nettleseren


## Notater

Konkret for å faktisk komme i gang med git nå (kjør i VS Code-terminalen, i prosjektmappen på Mac):

bash
git init
git add .
git commit -m "Sprint 0 starter: HA + API Gateway skjelett"

Har dere ikke opprettet et remote repo hos Namron ennå (GitHub/GitLab/Azure DevOps — hva dere nå bruker internt), oppretter du et tomt der og kobler til:

bash
git remote add origin <url-til-repoet>
git push -u origin main

På Pi-en, første gang:

bash
git clone <url-til-repoet>
cd namron-simplify-starter
docker compose -f docker-compose.yml up -d --build

Senere, etter endringer på Mac:

bash
git pull
docker compose -f docker-compose.yml up -d --build

Merk: --build trengs kun når api-gateway/-koden eller Dockerfile/requirements.txt har endret seg — for ren HA-konfigurasjonsendring holder det med up -d.

## Del 7 – Egne ZHA-quirks (Namron Simplify)

Quirks for Simplify-enheter ligger i [`zha_quirks/quirks/`](zha_quirks/quirks/) og monteres inn i HA-containeren som `/config/custom_zha_quirks` (se `docker-compose.yml`). ZHA må få beskjed om mappen i `config/configuration.yaml` (gitignored, så legg det inn manuelt på hver installasjon):

```yaml
zha:
  custom_quirks_path: /config/custom_zha_quirks/
```

Etter endring i en quirk: start HA på nytt, og velg **Rekonfigurer** på enheten i ZHA hvis bindinger eller rapportering er endret.

| Fil | Enhet |
|---|---|
| `namron_thermostat_4512795.py` | Simplify Termostat 16A, 4512795 (hvit) / 4512796 (sort) |

Kjøre testene lokalt (Python 3.13):

```bash
python3.13 -m venv .venv-quirks && .venv-quirks/bin/pip install -r zha_quirks/requirements-dev.txt
.venv-quirks/bin/python -m pytest zha_quirks/tests
```
