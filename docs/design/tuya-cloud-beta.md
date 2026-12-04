# Designnotat: Tuya/Smart Life-enheter i Simplify (BETA)

- **Status:** Utkast – spike pågår
- **Dato:** 2026-12-04
- **Eier:** Pål Hefre
- **Berører:** API Gateway, app, HA-konfigurasjon, GDPR (samtykke), markedsføring

## 1. Sammendrag

Namron har produkter som brukes i Tuya Smart / Smart Life. Brukeren skal kunne koble
Tuya-kontoen sin til Simplify, få se Namron-produktene sine og velge hvilke som skal
legges til.

**Løsning:** HA sin innebygde Tuya-integrasjon, som gatewayen styrer via HA sitt
offentlige config-flow-API. Gatewayen filtrerer på Namrons Tuya-produkt-ID-er (PID) og
viser enhetene som kandidater. Vi bygger ingen egen Tuya-klient og ingen custom
integration.

**Funksjonen er BETA og skal alltid merkes slik.** Tuya-enheter styres via Tuyas sky, så
de virker ikke uten internett. Tilgangen kan forsvinne fordi Tuya kontrollerer både
skyen og avtalen. **Der det er mulig anbefaler vi lokal tilkobling (Zigbee til
Simplify-huben).**

## 2. Prinsipper for funksjonen

1. **BETA overalt:** i API-et, på oppsettskjermene, på enhetskortet og i dokumentasjonen.
   Merkingen skal også stå der etter at oppsettet er ferdig.
2. **Ærlig om risiko:** brukeren aksepterer eksplisitt at enhetene er skyavhengige og
   at tilgangen kan forsvinne. Aksepten lagres som samtykke.
3. **Lokalt først:** for produkter som finnes i Zigbee-variant eller kan pares på nytt
   til huben, anbefaler appen alltid migrering *før* Tuya-import.
4. **Kan slås av sentralt:** en funksjonsbryter i gatewayen. Trekker Tuya tilgangen,
   skjuler vi funksjonen uten ny app-versjon.
5. **Ikke likeverdig med lokale enheter:** Tuya-enheter brukes ikke i automasjoner som
   er merket lokale, uten advarsel.

## 3. Avvik fra arkitekturprinsippene

| Prinsipp | Avvik | Begrunnelse |
|---|---|---|
| 1. Lokal-first | Tuya-enheter har Tuya Cloud i dataplanet (`iot_class: cloud_push`) | Ingen offisiell lokal vei for Tuya Wi-Fi. Avviket er avgrenset til enheter med merket `tuya_cloud` |
| 3. Vanilla HA | Ingen | Offisiell HA-integrasjon, styrt via det offentlige REST/WS-API-et |
| 4. CloudConnector | Ingen | Tuya-trafikken går fra HA, ikke fra gatewayen. Gatewayen snakker aldri direkte med Tuya |

Lokale alternativer som `tuya-local` og LocalTuya er **forkastet**. Det er custom
integrations (bryter med prinsipp 3), og de trenger lokale nøkler som uansett hentes
fra skyen.

## 4. Funn fra kildekoden (HA 2026.11.3, tuya-device-sharing-sdk 0.2.15)

| Funn | Konsekvens |
|---|---|
| Innlogging er Device Sharing: brukeren oppgir **User Code** (Smart Life → Meg → Innstillinger → Konto og sikkerhet), og HA viser en QR-kode som skannes i Smart Life | Ikke brukernavn/passord. Flyten har to steg i appen |
| QR-innholdet er `tuyaSmart--qrLogin?token=<token>`, en Tuya-intern streng og ingen URL | Det er usikkert om det kan brukes som deep link. Må testes |
| Kallet går til `…/v1.0/m/life/home-assistant/qrcode/tokens` med HA sin client-ID `HA_3y9q4ak7g4ephrvke` | **Vi rir på HA sin avtale med Tuya.** Kommersiell bruk må avklares med Tuya (se §10) |
| Sendes `scan`-steget inn før brukeren har godkjent, lager HA en **ny QR-kode** og den gamle blir ugyldig | Gatewayen kan **ikke polle** ved å sende inn flyten. Brukeren må trykke «Jeg har godkjent» (§6) |
| Feil returneres strukturert (`description_placeholders.code`, f.eks. `USERCODE_INCORRECT`) | Gatewayen kan oversette feilene til forståelig norsk tekst |
| Device registry: `manufacturer: "Tuya"`, `model` = produktnavn, **`model_id` = Tuya-PID** | Vi kan filtrere på PID uten å lese Tuya-interne data |
| En quirk i `tuya-device-handlers` kan overstyre `manufacturer`/`model`/`model_id` | Mulighet: bidra med Namron-quirks upstream slik at HA viser «Namron» og riktig modell. Da må filtreringen tåle at `model_id` endres |
| Én config entry importerer **alle** enheter i alle hjem på Tuya-kontoen | Gatewayen må filtrere og deaktivere enheter som ikke er fra Namron |
| Tokenet fornyes automatisk. Utløper det, starter HA en `reauth`-flyt | Gatewayen må vise «Tuya-kobling må fornyes» i appen (via `notifications`) |

## 5. Arkitektur og flyt

```
App ── POST /systems/{id}/integrations/tuya/link {user_code, accepted_beta_terms}
Gateway ── POST /api/config/config_entries/flow {handler: "tuya"}
Gateway ── POST …/flow/{flow_id} {user_code}
HA ──► Tuya Cloud: hent QR-token
Gateway ──► App: {link_id, qr_data, deep_link?, expires_hint}
   Brukeren godkjenner i Smart Life (skann eller deep link)
App ── POST …/tuya/link/{link_id}/confirm   (når brukeren trykker «Jeg har godkjent»)
Gateway ── POST …/flow/{flow_id} {}
   ├─ create_entry → HA importerer enheter → gateway bygger kandidatliste
   └─ login_error  → ny QR i svaret, appen viser den
App ── GET  …/tuya/candidates
App ── POST …/tuya/adopt {device_ids: [...]}
Gateway: valgte → Simplify-enheter i rom. Ikke valgte og ikke-Namron → disabled_by: user i HA
```

- `flow_id` og HA sine device-ID-er eksponeres aldri. Gatewayen mapper til egne ID-er
  (prinsipp 2).
- Gatewayen bruker samme HA-token og klient som i `ha_client.py`. Ingen nye hemmeligheter.
- Ikke-Namron-enheter **deaktiveres**, de slettes ikke. Sletting fungerer ikke fordi
  neste synk importerer dem igjen.

## 6. Innlogging og QR i appen

Rekkefølge etter UX-prioritet. Endelig valg tas etter spiken:

1. **Deep link** («Åpne i Smart Life»). Det beste alternativet hvis Smart Life tar imot
   QR-innholdet som lenke. Det er ikke verifisert.
2. **Lagre QR i Bilder / Del**, og deretter Smart Life → + → Skann → velg fra album.
   Krever at skanneren i Smart Life kan lese bilder (testes på iOS og Android).
3. **Annen skjerm:** vis QR-koden på et nettbrett eller en PC. Dette fungerer alltid.

Appen skal **ikke** ha opplasting av QR-bilder. QR-koden går fra Simplify til Smart Life,
ikke motsatt vei.

Etter visning av QR-koden: knapp med teksten «Jeg har godkjent i Smart Life». Bruk ikke
automatisk polling (se §4). Hvis godkjenningen feiler, viser appen den nye QR-koden fra
svaret.

## 7. Merking (BETA og skyavhengighet)

### 7.1 API

Alle enhetsresponser for Tuya-enheter får:

```json
"source": {
  "type": "tuya_cloud",
  "stability": "beta",
  "requires_internet": true,
  "availability_notice": "may_be_withdrawn",
  "local_alternative": "zigbee_migration"
}
```

- `local_alternative` er `"zigbee_migration"` eller `null` og settes fra PID-tabellen.
- `GET /capabilities` får `features.tuya_import: "beta" | "disabled"`. Er verdien
  `disabled`, svarer Tuya-endepunktene `404`, men enheter som allerede er koblet beholdes.
- Automasjonscompileren gir en advarsel (`warnings[]`) når en Tuya-enhet brukes i en
  automasjon som er merket lokal.

### 7.2 App

| Sted | Innhold |
|---|---|
| Liste over tilkoblingsmåter | «Tuya / Smart Life» med BETA-merke, nederst i listen |
| Vilkår før kobling (avkryssing, lagres som samtykke) | «Dette er en betafunksjon. Enhetene styres via Tuyas sky og virker ikke uten internett. Tilgangen kan bli endret eller forsvinne uten forvarsel. Vi anbefaler lokal tilkobling (Zigbee) der det er mulig.» |
| Kandidatliste | Zigbee-kompatible produkter: primærknapp «Koble lokalt til Simplify-huben (anbefalt)», sekundærknapp «Legg til via Tuya (beta)» |
| Enhetskort | Permanent sky-ikon og «BETA» |
| Ved tap av tilgang | «Ikke tilgjengelig – Tuya-tilkoblingen virker ikke», med lenke til migrering. Skal ikke vises som en vanlig enhetsfeil |
| Ved reauth | Varsel: «Tuya-koblingen må fornyes» |

Tekstene må avstemmes med markedsføring (Robert Terøy) før lansering.

## 8. API-skisse (utkast)

| Metode | Sti | Beskrivelse |
|---|---|---|
| `GET` | `/systems/{id}/integrations/tuya` | Status: `not_linked` \| `linked` \| `reauth_required` \| `disabled`, konto-tittel, antall enheter |
| `POST` | `/systems/{id}/integrations/tuya/link` | `{user_code, accepted_beta_terms: true}` → `{link_id, qr_data, deep_link}`. Krever `accepted_beta_terms` |
| `POST` | `/systems/{id}/integrations/tuya/link/{link_id}/confirm` | → `{status: "linked"}` eller `{status: "pending", qr_data}` (ny QR) |
| `DELETE` | `/systems/{id}/integrations/tuya/link/{link_id}` | Avbryt (aborter HA-flow) |
| `GET` | `/systems/{id}/integrations/tuya/candidates` | Namron-enheter som ikke er lagt til: navn, Namron-SKU, `local_alternative` |
| `POST` | `/systems/{id}/integrations/tuya/adopt` | `{device_ids, room_id?}` |
| `DELETE` | `/systems/{id}/integrations/tuya` | Koble fra: fjern config entry og Tuya-enhetene fra Simplify. Trekk samtykket |

Bare administrator og eier har tilgang. Endepunktene legges inn i `docs/api/app_api.md`
når spiken har bekreftet flyten.

## 9. Personvern og sikkerhet

- **Ny databehandler:** Tuya (EU-datasenter). Kontokoblingen krever et eget
  `consent_records`-objekt med versjon av beta-vilkårene.
- **Tokens:** HA lagrer access- og refresh-token i `.storage/core.config_entries`. Backup
  av HA-konfigurasjonen må krypteres. Det gjelder også ellers, men er spesielt viktig her.
- **Dataminimering:** gatewayen lagrer bare Namron-enhetene brukeren har valgt.
  Ikke-Namron-enheter blir liggende deaktivert i HA og vises ikke i appen.
- **Utkobling:** «Koble fra» fjerner config entry og tokens. Brukeren bør i tillegg få
  beskjed om å oppheve delingen i Smart Life.
- **Hendelseslogg:** `tuya_linked`, `tuya_unlinked`, `tuya_reauth_required` og
  `tuya_devices_adopted` logges i den felles strukturerte loggen.

## 10. Risikoer og åpne spørsmål

| # | Spørsmål / risiko | Alvorlighet | Eier | Status |
|---|---|---|---|---|
| 1 | **Client-ID og avtale med Tuya:** er det greit at et kommersielt produkt bruker HA sin client-ID, eller trenger Namron egen? | Høy, blokkerer lansering | Pål / Wiva | Åpen |
| 2 | Liste over Namron-produkter på Tuya: PID, SKU og protokoll (Wi-Fi/Zigbee) | Høy, nødvendig for filtrering | Pål / Wiva | Åpen |
| 3 | Kan Smart Life åpne QR-innholdet som deep link? | Middels (UX) | Spike | Åpen |
| 4 | Kan skanneren i Smart Life lese QR fra bildealbum (iOS og Android)? | Middels (UX) | Spike | Åpen |
| 5 | Hvor lenge er QR-tokenet gyldig? | Lav | Spike | Åpen |
| 6 | Hvordan oppfører enhetene seg uten internett (status `unavailable`, tid til gjenoppretting)? | Middels | Spike | Åpen |
| 7 | Hvilke HA-domener og -entiteter får Namron Tuya-produkter (er capabilities-mappingen tilstrekkelig)? | Middels | Spike | Åpen |
| 8 | Merkevarerisiko hvis tilgangen forsvinner, til tross for BETA-merking | Middels | Pål / Arne | Åpen |

## 11. Spike-plan

Script: `scripts/spikes/tuya_link.py` (kjøres fra Mac mot Pi-riggen).

| Steg | Status |
|---|---|
| Lese HA sin Tuya-kildekode (config flow, device info) | ✅ Ferdig, se §4 |
| Starte flyten via REST fra gatewayen (ugyldig user code → `USERCODE_INCORRECT`) | ✅ Ferdig 2026-12-04 |
| Koble ekte konto: QR → godkjenning → config entry | ⏳ Trenger user code fra en testkonto med Namron-enheter |
| Teste deep link og skanning fra album (iOS og Android) | ⏳ |
| Lese device registry: `model_id`/PID, domener, entiteter | ⏳ |
| Teste internettbrudd og reauth | ⏳ |
| Rydde opp: `tuya_link.py remove` og oppheve delingen i Smart Life | ⏳ |
