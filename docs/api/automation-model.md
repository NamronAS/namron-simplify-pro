# Automasjons-modell (IF / AND / Action → native HA-automasjoner)

Status: **kompilator + UI-editor implementert og verifisert live mot HA (2026-09-01).** Flyttet
hit fra `namron-simplify-pro-app` sitt `docs/api/automation-model-proposal.md` 2026-09-01 etter
at alle åpne spørsmål ble avklart med brukeren - se den appens `docs/automation/{if,and,action}.svg`
for det opprinnelige designgrunnlaget (Figma-eksport). Dette dokumentet er kilden til sannhet for
`definition`-skjemaet og hvordan gatewayen kompilerer det til en kjørende HA-automasjon; oppdater
det direkte her ved videre endringer, ikke i app-repoet sin kopi.

## Implementasjonsstatus (2026-09-01)

Bygget, i arbeidstreet (ikke committet):

- `state_store.py`: `automations`-tabellen har nå `definition`/`ha_automation_id`/
  `compile_error`-kolonner (migrert med `_add_column_if_missing`, ikke bare `CREATE TABLE IF
  NOT EXISTS` - se den funksjonen for hvorfor).
- `capabilities.py`: `resolve_capability_watch()` - leseside-speilbildet av
  `resolve_capability_command`, dekker `onoff`/`locked`/`button`/alle alarm-capabilities/alle
  direkte sensor-capabilities/`target_temperature`/`measure_temperature`/`thermostat_mode`.
  Skalerte capabilities (`dim`, `light_hue`, `light_saturation`, `light_temperature`,
  `fan_speed`, `windowcoverings_*`) er **ikke** støttet som automasjons-mål ennå - kaster
  `CapabilityError` fremfor å risikere en subtilt feil terskelverdi, se modulens docstring.
- `automation_compiler.py` (ny fil): ren, synkron, godt testet kompilator - trigger/AND-OR
  (Kleene-logikk kompilert til `choose:` + Jinja-`condition: template`, se filens docstring)/
  action. `condition`-typer støttet i v1: `device` og `mode` (ikke `weather` som condition ennå
  - bare som trigger).
- `ha_client.py`: `write_automation`/`delete_automation_config` (HA sin config-editor REST-API)
  og `set_automation_enabled`/`trigger_automation`/`resolve_automation_entity_ids` -
  **verifisert live 2026-09-01** mot en kjørende HA 2026.8.1 (se eget avsnitt under for hva som
  ble funnet og rettet).
- `main.py`: `POST`/`PATCH /systems/{id}/automations` kompilerer og pusher til HA når
  `definition` er satt (tomt `definition` endrer ingenting, ren bakoverkompatibel).
  Kompilering/HA-skriving feiler aldri selve requesten - feiler til `compile_error` i stedet, se
  `Automation`-modellen i `app_api.md`.
- **IF/AND/Action-editoren i appen** (`namron-simplify-pro-app`,
  `lib/features/automations/definition/`) - se app-repoets `namron-automations-screen`-notat
  for filliste og v1-avgrensninger (flat AND-liste, ingen `system_device`-velger ennå).
- Tester: `tests/test_automation_compiler.py` (36 - AND/OR-logikken **faktisk rendret** via
  Jinja2 med et stub `states()`/`state_attr()`, ikke bare streng-form-sjekket),
  `tests/test_ha_client_automations.py` (9 - entity_id-oppslaget under), utvidelse av
  `tests/test_automations.py`. 185 gateway-tester totalt, alle grønne.

### Live-verifisering mot HA (2026-09-01) - viktig funn

Verifiserte mot en faktisk kjørende HA 2026.8.1 (`docker-compose.mac.yml`, som viste seg å kjøre
**automation-YAML-modus** - `automation: !include automations.yaml`, ikke `.storage/automation`
- config-API-et skriver riktig dit uansett modus, så antakelsen "standard UI-forvaltet lagring"
holder i praksis for begge modus).

**Bug funnet og rettet:** `{config_key}` i `POST /api/config/automation/config/{config_key}`
blir automasjonens `unique_id` i entity-registeret - **ikke** dens `entity_id`. HA slugifiserer
i stedet `entity_id` fra `alias` (f.eks. alias "Test" → `automation.test`, med `_2`/`_3` ved
kollisjon). `set_automation_enabled`/`trigger_automation` antok opprinnelig at `ha_automation_id`
kunne brukes direkte som `entity_id` i servicekall - dette ga `400 Bad Request` fra HA for hvert
kall. Rettet ved å legge til `ha_client.resolve_automation_entity_ids()` (slår opp faktisk
`entity_id` via `config/entity_registry/list`, matcher på `unique_id` + `platform: automation`)
og bruke den før ethvert servicekall - både for enable/disable/trigger på egen automasjon
(`ha_client.py`) og for `action.type: automation` sitt mål-oppslag (`main.py` sin
`_build_compile_context`, `CompileContext.automation_entity_id_by_automation_id` holder nå
entity_id-er, ikke `ha_automation_id`-er - feltet ble omdøpt for å gjøre forskjellen eksplisitt).

Verifisert ende-til-ende etter fiksen: en kompilert automasjon (`light.turn_on` på en enhet)
kjørte faktisk og slo på lyset, både via `automation.turn_on` (enable) og `automation.trigger`
(manuell kjøring).

Ikke bygget ennå:

- `system_device: "any"` sin live rekompileringshook (device-CRUD → finn berørte automasjoner
  → skriv om `entity_id`-listen) - kompilatoren støtter selve trigger-typen, men ingenting
  kaller den på nytt når enheter legges til/fjernes ennå.
- `warnings`-feltet (sporing av slettede/frakoblede referanser for et advarselsikon i UI-listen)
  - `compile_error` dekker "kompilerte aldri", ikke "kompilerte da, men refererer nå til noe
    slettet".
- `weather` som condition-nodetype (kun trigger i dag).
- OR/gruppering i AND-editoren i appen (skjema/kompilator støtter det, UI-et viser bare en flat
  liste ennå - se `hasUnsupportedConditionShape` i app-repoets `automation_definition.dart`).
- HA-tokenets tilgangsnivå (config-API-kallene fungerte med dagens token i denne
  dev-installasjonen, men rettighetsmodellen er ikke eksplisitt testet mot en mer restriktiv
  token-oppsett).

## Bakgrunn / problemet vi løser

Dagens `automations`-rute (se `app_api.md`, `Automations`-seksjonen) er et Sprint 0-skjelett:

- `POST/PATCH /systems/{id}/automations` lagrer kun `name`, `folder_id`, `enabled`.
- `definition` godtas i requesten (`AutomationCreateRequest.definition: dict`), men finnes ikke
  som kolonne i `automations`-tabellen (`state_store.py`) - den forsvinner i sluket, blir aldri
  lest tilbake, og kjører aldri noe.
- Det finnes ingen DELETE-endepunkt ennå, selv om mockupen viser en slett-dialog
  ("Delete Automation? ... will be permanently deleted").
- Ingen kobling til HA sin automasjonsmotor i det hele tatt - en automasjon opprettet i appen
  gjør i dag helt ingenting.

Målet med dette dokumentet er å definere `definition`-skjemaet og hvordan gatewayen bruker det
til å faktisk kjøre noe i HA.

## Hva mockupene faktisk spesifiserer

Gjennomgått skjerm for skjerm i `if.svg`/`and.svg`/`action.svg`. Automasjonens grunnform (fra
"Automations"-skjermen i `if.svg`):

```
Name
Folder
IF            <trigger, én>
AND           <condition(er), kombinert med AND>
Action True   <handling(er) hvis AND er sann>
Action False  <handling(er) hvis AND er usann>
Save
```

### IF (trigger) - vokabular funnet i `if.svg`

| Type | Konfig i UI | Merknad |
| --- | --- | --- |
| `time` | "Time is exactly" (klokkeslett) eller "Every" (verdi + enhet) | **Besluttet:** kun Second/Minutes/Hours, matcher HA sin `time_pattern`-trigger direkte (mockupens "Every 1 month"-eksempeltekst var en plassholder-inkonsekvens) |
| `astro` | Sunrise/Sunsets, verdi i minutter, Timing: Before/After | Ren sol-offset |
| `weather` | Radio: temperature/humidity/wind_speed/condition "changes" | Ingen terskelverdi på dette trinnet - bare "endret" |
| `mode` | "A mode has changed" (uspesifisert) eller "...changed to" + velg mode (Work/Home/Wakeup/Night) | Mode-listen er konfigurerbar (se `SystemModes`/`set_mode_options` i eksisterende API) |
| `automation` | Kun "Manual start" | Ingen reell trigger - automasjonen kjøres bare på forespørsel |
| `system` | Any device online/offline, eller velg spesifikt device (filtrert på rom + kategori Lights/Climate/Device) for online/offline | **Besluttet:** "Gateway is online/offline" droppes fra v1 - kun device-basert online/offline |
| `device` | Velg device (rom+kategori-filter) → liste av capability-baserte hendelser: `Turned on/off`, `Brightness changed`, `Power value changed`, `Energy meter value changed`, `Ampere/Voltage value changed`, `Mode changed` (klima), `Frost mode/Open Window activated/deactivated`, alarm-typer (`Motion/Contact/Water/Tamper alarm activated/deactivated`) | Alarm-variantene har også en "...has been activated/deactivated for more than X minutes"-variant med et eget "Value (unit: mins)"-felt - en varighets-kvalifikator |

**Kjerneobservasjon:** `device`-listen er ikke noe nytt vokabular - det er **nøyaktig
capability-katalogen** fra `capability-model-proposal.md` (`onoff`, `dim`, `measure_power`,
`meter_power`, `measure_ampere`/`measure_voltage`, `thermostat_mode`, `alarm_*` ...), presentert
som "capability endret seg". Trigger-typen `device` bør derfor modelleres som
`{device_id, capability_id, comparator, ...}`, ikke som en egen greenfield-liste - og listen per
enhet skal genereres fra enhetens faktiske `capabilities`, ikke hardkodes per enhetstype (se eget
avsnitt lenger ned).

### AND (condition) - vokabular funnet i `and.svg`

Samme capability-baserte mønster som `device`-trigger, men med numeriske sammenligninger i
tillegg til "endret":

- `Ampere value is over 15A` / `... is under 15A` / `... is in the range of 15-22A`
- Samme mønster for `Voltage value` og `Energy meter value`

Dvs. comparator-settet for numeriske capabilities er: `changed | above | below | between`.
For boolske capabilities (alarmer, `onoff`): `is_true | is_false` (skjermene kaller dette
`activated/deactivated` eller `turned on/off`).

**Besluttet:** selve mockupen (`and.svg`) viser kun flate AND-lister i navn og skjermbilder, men
v1 av skjemaet skal likevel støtte **OR/gruppering** fra start (ikke bare AND) - se
"Condition-node"-skjemaet under. Dette er en bevisst utvidelse utover det som faktisk er tegnet i
`and.svg` per dags dato; **UI-bestillingen for AND-skjermen må ta høyde for dette** (gruppering/
"legg til OR-gruppe") når den skrives, ikke bare den flate `and.svg`-mockupen som foreligger nå.

### Action - vokabular funnet i `action.svg`

Rot-meny: `Mode`, `Automation`, `System`, `Push notification`, `Message center`, `Device`,
`Device types`.

| Actiontype | Konfig i UI | Merknad |
| --- | --- | --- |
| `device` (capability-skriving) | `Set brightness to X%`, `Set relative brightness to ±X%`, `Set brightness to X% over a time`, `Set color temperature to X`, `Set RGB to "color"`, alle med en valgfri **Delay**-toggle (verdi + Second/Minutes) | Rett fram capability-write, samme skjema som `PUT .../capabilities/{id}` i capability-forslaget, pluss en `delay` og en `transition`("over a time")-parameter |
| `automation` | `Start/Enable/Disable a automation` + velg blant eksisterende automasjoner (Party/Receive guest/Open light/Auto heat), + Delay | **Besluttet:** "Activate a scene" var samme konsept presentert to steder i mockupen - fjernet som egen actiontype, dekkes av `automation`/`op: start` |
| `mode` | `Change mode to` + velg mode, + Delay | Samme mode-liste som trigger |
| `push notification` | Fritekst-varsel | |

## Kjerneinnsikt: IF/AND/Action-modellen kompilerer til én native HA-automasjon

Hele Name/Folder/**IF**/**AND**/**Action True**/**Action False**-formen fra mockupen kompilerer
**direkte** til én vanlig HA-automasjon, uten at gatewayen trenger sin egen kjøremotor - HA sin
egen motor eier all trigger-lytting, tidsstyring og handlingsutførelse. *(Skisseversjonen brukte
opprinnelig HA sin `if`/`then`/`else`-handling + `condition: and/or` direkte for AND-steget, men
se "Referanser til slettede enheter" lenger ned - riktig oppførsel ved manglende referanser krever
tre-verdi-logikk, som kompileres til `choose:` + Jinja-`template`-conditions i stedet. Selve
prinsippet under - at *alt* kjører i HA sin motor, ikke i gatewayen - står fortsatt fast, bare at
condition-kompileringen er mer involvert enn en ren 1:1 `condition: and/or`-oversettelse.)*

Dette er en vesentlig forskjell fra min første vurdering tidligere i samtalen (at gatewayen
sannsynligvis måtte eie evalueringen selv) - **alt** treffer et natives HA-primitiv (trigger,
service-kall, `choose:`, `template`-conditions er alle vanlige HA-byggeklosser, bare satt sammen
av gatewayen fremfor håndskrevet av brukeren):

| Namron-konsept | Natives HA-primitiv |
| --- | --- |
| `time` (exact) | `trigger: time` |
| `time` (every) | `trigger: time_pattern` (sekund/minutt/time) |
| `astro` | `trigger: sun`, `event: sunrise\|sunset`, `offset` |
| `weather` | `trigger: state` på `weather.*`-entiteten, `attribute: temperature\|humidity\|...` |
| `mode` | `trigger: state` på mode-entiteten (`input_select.simplify_mode`, se `_MODE_ENTITY_ID` i `ha_client.py`) - **allerede en ekte HA-entitet i dag** |
| `automation` (manual start) | Tom `triggers: []` - automasjonen kjører kun via `automation.trigger`-servicekall |
| `system` (device online/offline) | `trigger: state` på entiteten, `to: "unavailable"` / `from: "unavailable"` |
| `device` (capability endret/over/under/range) | `trigger`/`condition: numeric_state` (`above`/`below`) eller `state` (boolsk), med `for:` for varighets-kvalifikatoren ("...for more than X minutes") |
| `AND`/`OR`-conditions (nøstet) | `choose:`-handling med to `condition: template`-grener (sann/usann) - se "Referanser til slettede enheter" for hvorfor |
| Action: capability-skriving | Vanlig service-kall (`light.turn_on` + `brightness_pct`/`transition`, `climate.set_temperature`, ...) - samme oversettelse som `resolve_capability_command` gjør allerede for direkte styring |
| Action: mode-endring | Servicekall på mode-entiteten (samme som `set_mode_state` gjør internt i dag) |
| Action: start/enable/disable automasjon | `automation.trigger` / `automation.turn_on` / `automation.turn_off` - **native HA-service, ingen egen logikk nødvendig** |
| Action: delay | `delay:`-handling før neste steg |
| Action: push notification | HA-hendelsen `simplify_notification` -> gatewayen lagrer lokalt og sender via CloudConnector (se app/notifications.py) |

Alt over treffer et natives HA-primitiv. Den eneste biten som **ikke** har et naturlig
HA-ekvivalent er "Message center" (appens egen innboks - HA har ikke dette konseptet), og den er
besluttet **droppet fra v1** (se avklarte beslutninger under) nettopp for å unngå å bygge noe
utenfor HA. Det er selve unntaket [[namron-prefer-ha-functionality]]-prinsippet nevner ("proxy
HA ... unless HA sin modell ikke passer") - resten av modellen går gjennom HA sin egen
automasjonsmotor uten unntak.

## Generisk, capability-drevet UI - ikke en hardkodet liste per enhetstype

Mockupen *ser* ut som om hver enhetstype (Thermostat, Namron Zigbee 30A Relay, Water leak
Sensor, ...) har sin egen håndlagde liste med trigger-/action-alternativer ("Set temperature
changed", "Regulator % changed", "NTC1 changed", ...). Det må den **ikke** være i
implementasjonen. Listene i bildene er identiske med - og skal genereres fra - den enheten sin
`capabilities`-liste (`capability-model-proposal.md`), akkurat som enhetsflisen/detaljsiden
allerede gjør. Praktisk konsekvens:

- Device-velgeren i IF/AND/Action bygger opp radene sine ved å iterere
  `device.capabilities`/`capabilities_obj` for den valgte enheten - **ikke** en `switch` på
  `device.class` eller enhetsmodell. Ett rad per capability enheten faktisk har.
- Hvilke comparatorer som tilbys per rad styres av capability sin `type`
  (`boolean` → aktivert/deaktivert eller på/av, `number` → endret/over/under/mellom med
  `min`/`max`/`step`/`unit` allerede på plass, `enum` → endret til `<option>`), ikke av en
  egen per-enhet-liste.
- **Når en ny capability legges til i vokabularet og en enhet begynner å eksponere den** (f.eks.
  en ny sensor-type mappes inn i `build_capabilities`), dukker den automatisk opp som
  trigger-/condition-/action-alternativ for den enheten - null ny kode i verken appen eller
  automasjons-laget i gatewayen. Det eneste stedet som må vite om den nye capability-en, er det
  eneste stedet som allerede må vite om den i dag: capability-katalogen i `capabilities.py`.
- For at dette skal holde på *kompilerings*-siden (trigger/condition → HA `state`/
  `numeric_state`), trenger `capabilities.py` en liten utvidelse: en
  `resolve_capability_watch(entities, capability_id) -> (entity_id, attribute | None)`-funksjon
  som er det leseside-speilbildet av `resolve_capability_command` (som allerede gjør
  skrivesiden). Begge bør være tabelldrevet fra samme capability-id-liste, slik at "legg til én
  capability ett sted" faktisk holder som løfte, ikke bare i teorien.
- Dette er direkte i tråd med [[namron-prefer-ha-functionality]]: capability-laget *er* allerede
  HA-abstraksjonen vi har bestemt oss for; automasjoner skal konsumere det generisk i stedet for
  å finne opp sin egen parallelle enhetstype-taksonomi.

## Foreslått datamodell

### Lagring (app-facing, capability-basert - aldri `entity_id`)

Namron sitt `definition`-skjema forblir i **appens eget vokabular** (device_id + capability_id,
akkurat som capability-forslaget), ikke i HA sin YAML-dialekt. Gatewayen kompilerer om til HA sitt
format ved lagring - appen skal aldri se `entity_id` eller HA-domener, samme prinsipp som
capability-skriving.

```json
{
  "trigger": {
    "type": "device",
    "device_id": "dev_123",
    "capability_id": "onoff",
    "comparator": "is_true",
    "for": { "minutes": 5 }
  },
  "condition": {
    "op": "and",
    "conditions": [
      {
        "type": "device",
        "device_id": "dev_456",
        "capability_id": "measure_temperature",
        "comparator": "below",
        "value": 18
      },
      {
        "op": "or",
        "conditions": [
          { "type": "mode", "mode_id": "mode_home", "comparator": "is_true" },
          { "type": "mode", "mode_id": "mode_wakeup", "comparator": "is_true" }
        ]
      }
    ]
  },
  "action_true": [
    { "type": "device", "device_id": "dev_789", "capability_id": "onoff", "value": true },
    { "type": "mode", "mode_id": "mode_home", "delay": { "seconds": 0 } }
  ],
  "action_false": []
}
```

`condition` er en **tre-struktur**, ikke en flat liste: en node er enten en gruppe
(`{"op": "and"|"or", "conditions": [...]}`, vilkårlig nøstet) eller et løvnode-condition
(`type: device|weather|mode|...` som i tabellen under). Et automasjons-`AND`-steg uten noen
gruppering er bare spesialtilfellet `{"op": "and", "conditions": [<én liste, ingen nøsting>]}`,
så eksisterende enkle automasjoner trenger ingen migrering når UI-et får støtte for gruppering.

`Automation`-ressursen utvides med dette som én ny kolonne/felt (`definition`, faktisk lagret
denne gangen), i tillegg til dagens `name`/`folder_id`/`enabled`.

### Trigger-typer (`trigger.type`)

| `type` | Felter | Kompilerer til |
| --- | --- | --- |
| `time_at` | `time: "HH:MM"` | `trigger: time` |
| `time_every` | `value: int, unit: seconds\|minutes\|hours` | `trigger: time_pattern` |
| `astro` | `event: sunrise\|sunset, offset_minutes: int, direction: before\|after` | `trigger: sun` |
| `weather` | `attribute: temperature\|humidity\|wind_speed\|condition` | `trigger: state` (attribute-watch) på værentiteten |
| `mode_changed` | (ingen - vilkårlig endring) | `trigger: state` på mode-entiteten, uten `to:` |
| `mode_changed_to` | `mode_id` | `trigger: state` på mode-entiteten, `to: <mode-verdi>` |
| `manual` | (ingen) | `triggers: []` |
| `system_device` | `device_id: "any" \| <id>, state: online\|offline` | `trigger: state`, `to/from: "unavailable"` |
| `device` | `device_id, capability_id, comparator, value?, for?` | `numeric_state`- eller `state`-trigger, `for:` hvis satt |

### Condition-node (`condition`-treet)

| Nodetype | Felter | Kompilerer til |
| --- | --- | --- |
| Gruppe | `op: and\|or, conditions: [<node>, ...]` | Kleene `AND`/`OR`-uttrykk i det kompilerte Jinja-treet (nøstet vilkårlig dypt) - se "Referanser til slettede enheter" for hvorfor det ikke er en ren `condition: and/or` |
| Løvnode | `type: device\|weather\|mode\|...` + comparator-felter (se under) | Ett Jinja-deluttrykk som returnerer sann/usann/ukjent for denne ene capability-verdien |

*(En fremtidig `op: not` er triviell å legge til samme sted den dagen UI-et trenger det - Kleene
`NOT` speiler `and`/`or`-håndteringen 1:1 - men er ikke med i v1 siden ingenting i mockupen ber
om det ennå.)*

### Comparators på løvnoder (gjenbrukt av `AND`-condition-noder og trigger-verdier)

| `comparator` | Gjelder | Ekstra felt |
| --- | --- | --- |
| `changed` | alle | - |
| `is_true` / `is_false` | boolske capabilities | - |
| `above` / `below` | numeriske capabilities | `value` |
| `between` | numeriske capabilities | `value_min`, `value_max` |

### Action-typer (`action.type`)

| `type` | Felter | Kompilerer til |
| --- | --- | --- |
| `device` | `device_id, capability_id, value, delay?, transition?` | Servicekall, samme oversettelse som `resolve_capability_command` (+ `transition` der HA-domenet støtter det) |
| `mode` | `mode_id, delay?` | Servicekall på mode-entiteten |
| `automation` | `automation_id, op: start\|enable\|disable, delay?` | `automation.trigger` / `automation.turn_on` / `automation.turn_off` (dekker også "Activate a scene" fra mockupen, se avklarte beslutninger) |
| `push_notification` | `title, body, delay?` | `event: simplify_notification` med `title`/`body`/`automation_id`/`system_id`. Gatewayen lytter (`subscribe_events`), lagrer varselet (`GET /systems/{id}/notifications`) og kaller `CloudConnector.publish_event("push_notification")` - ekte push til telefon kommer i skyfasen. (`notify.notify` ble brukt før 2026-12-04, men finnes ikke i en standard HA og ga stille feil.) |
| `delay` (implisitt) | `seconds\|minutes` | `delay:`-handling foran neste steg i sekvensen |

`message_center` er bevisst utelatt fra v1 (se avklarte beslutninger) - ingen native
HA-ekvivalent, og droppes til den faktisk skal bygges fremfor å designes inn nå.

## Hvordan gatewayen bør lagre og kjøre dette

1. `POST/PATCH /systems/{id}/automations` validerer og lagrer Namron-`definition` som *sannhet*
   i egen DB (som i dag, bare faktisk persistert denne gangen).
2. Ved samme kall kompilerer gatewayen `definition` til en HA-automasjonskonfig (som skissert
   over) og skriver den via HA sin egen automasjon-lagringskommando
   (`config/automation/config/{ha_automation_id}` over WebSocket - samme mekanisme HA sin egen
   Lovelace-automasjonseditor bruker, tilgjengelig gjennom eksisterende `_ws_command`-hjelperen
   i `ha_client.py`). `ha_automation_id` bør navngis deterministisk fra Namron sin
   `automation_id` (f.eks. prefikset `namron_<id>`) slik at HA sin egen liste og Namron sin
   liste aldri kolliderer eller blandes sammen for brukere som også redigerer automasjoner i HA
   direkte. Ingen `labels` i konfigen - se avklarte beslutninger.
3. `enabled`-feltet mappes til `automation.turn_on`/`automation.turn_off` på den kompilerte
   HA-entiteten, i stedet for en ren DB-flagg som i dag.
4. DELETE (som mangler helt i dag) fjerner både Namron-raden og den tilhørende HA-automasjonen
   (`config/automation/config/{id}` med DELETE-kommando).
5. Kjøring, tidsstyring og state-overvåkning skjer **i HA**, ikke i gatewayen - gatewayen er kun
   kompilator + CRUD-lag, akkurat som den allerede er for capability-skriving.
6. Hvert kompilert handlingssteg (action) får `continue_on_error: true` - se eget avsnitt under
   om hvorfor.
7. `GET /systems/{id}/automations` beregner og returnerer et `warnings`-felt per automasjon (se
   under) ved å sjekke om `definition` refererer til device/mode/automation-id-er som fortsatt
   finnes.

## Referanser til slettede enheter/moduser/automasjoner

Presisert av bruker 2026-09-01 - **min forrige versjon av dette avsnittet var feil** for
condition-siden (jeg antok at HA sin native `state`/`numeric_state`-condition kunne håndtere en
manglende entitet ved bare å evaluere til usann, og at det holdt). Det stemmer ikke med ønsket
oppførsel, og krever en annen kompileringsstrategi enn resten av dokumentet. Riktig oppførsel,
per felt:

1. **IF (trigger)** peker på en slettet enhet → automasjonen trigger aldri. Krever ingen egen
   håndtering - en HA-trigger på en `entity_id` som ikke finnes, matcher bare aldri.
2. **AND med kun én condition** som peker på en slettet enhet → automasjonen kan ikke avgjøre om
   betingelsen er sann eller usann, og skal derfor **verken kjøre Action True eller Action
   False**.
3. **AND med flere conditions i grupper** → grupper som *ikke* rører den slettede enheten skal
   fortsatt kunne evalueres normalt, og kan alene avgjøre Action True/False hvis resten av treet
   likevel entydig lar seg avgjøre (se kortslutningsreglene under). Bare når *utfallet av hele
   treet* faktisk avhenger av den ukjente delen, stopper automasjonen (som i punkt 2).
4. **Action** peker på en slettet enhet → hopp over det ene steget, resten av
   Action True/Action False-sekvensen kjører videre (`continue_on_error: true` per action-steg,
   som beskrevet fra før - dette punktet var riktig i forrige versjon og er uendret).

### Hvorfor dette ikke er en ren `condition: and/or`-kompilering

Punkt 2 og 3 krever tre-verdi-logikk (sant / usant / **ukjent**), ikke HA sin vanlige to-verdi
`condition: and/or/state/numeric_state` (som bare kjenner sant/usant - en manglende entitet blir
der bare "ikke oppfylt", altså usant, som ville trigget Action False feilaktig i punkt 2-tilfellet
i stedet for å gjøre ingenting). Vanlig Kleene-logikk løser nøyaktig dette:

| `AND(a, b, ...)` | Regel | `OR(a, b, ...)` | Regel |
| --- | --- | --- | --- |
| Usann | hvis **minst én** operand er usann (uansett de andre) | Sann | hvis **minst én** operand er sann (uansett de andre) |
| Ukjent | ellers, hvis **minst én** operand er ukjent | Ukjent | ellers, hvis **minst én** operand er ukjent |
| Sann | ellers (alle operander sanne) | Usann | ellers (alle operander usanne) |

Dette er nøyaktig de fire reglene over: én ukjent condition alene i en AND-node → ingen andre
operander → resultat blir "ukjent" (kortslutningsregelen for usann/sann treffer ikke) → stopp
(punkt 2). En ukjent condition i én gruppe, men en søster-gruppe som uavhengig blir usann i en
omsluttende AND → den usanne søsteren kortslutter til usann selv med en ukjent operand til stede
→ Action False kjører likevel (punkt 3, første halvdel av eksempelet ditt).

### Kompilering: `choose:` + Jinja-templates i stedet for `if/then/else` + `condition:`

HA sin `if`/`then`/`else`-handling har bare to utfall (sann → `then`, ellers → `else`) og kan
ikke uttrykke "gjør ingenting" som et tredje utfall. HA sin `choose:`-handling kan derimot det:
en liste med `{conditions, sequence}`-par evaluert i rekkefølge, og **hvis ingen matcher og det
ikke finnes noen `default:`, kjøres ingenting** - akkurat det tredje utfallet vi trenger.

Praktisk kompilering: hele condition-treet kompileres til to Jinja-uttrykk (fortsatt kjørt av HA
sin egen template-motor, ikke av gatewayen) som implementerer Kleene-tabellen over, ett som er
sant kun når treet er "sann" og ett kun når det er "usann":

```yaml
actions:
  - choose:
      - conditions:
          - condition: template
            value_template: "{{ <kompilert Kleene-uttrykk, er treet SANN?> }}"
        sequence: <Action True>
      - conditions:
          - condition: template
            value_template: "{{ <kompilert Kleene-uttrykk, er treet USANN?> }}"
        sequence: <Action False>
      # ingen default: -> "ukjent" (minst én referert entitet mangler og utfallet
      # avhenger faktisk av den) betyr at hverken Action True eller Action False kjører
```

Hver løvnode sin Jinja sjekker selv om sin `states(entity_id)` finnes/er gyldig før den
sammenligner verdien, f.eks. (forenklet):

```jinja
{% set s = states.sensor.dev_456_temperature %}
{{ 'unknown' if (s is none or s.state in ['unknown', 'unavailable']) else ('true' if s.state | float < 18 else 'false') }}
```

**Besluttet 2026-09-01:** samme "ukjent"-behandling skal gjelde en enhet som er midlertidig
**utilgjengelig** (offline/`unavailable`), ikke bare en faktisk **slettet** enhet - reflektert i
sjekken over (`s is none` dekker slettet, `s.state in ['unknown', 'unavailable']` dekker
midlertidig frakoblet). Praktisk konsekvens: så lenge en enhet er offline, "fryser" alle AND-grener
som direkte avhenger av den til ukjent (ikke forrige kjente verdi) - automasjonen faller tilbake
til punkt 2/3-oppførselen (gjør ingenting, med mindre resten av treet uansett kortslutter til et
bestemt svar) helt til enheten er tilbake online, i stedet for å handle på en potensielt utdatert
verdi.

Dette er fortsatt **100 % kjørt i HA**, ikke i gatewayen - gatewayen sin jobb er bare å
transpilere condition-treet til disse to Jinja-uttrykkene ved lagring, akkurat som den allerede
transpilerer capability-skriving til service-kall. Det er mer kompilator-logikk enn resten av
dokumentet forutsatte (som stort sett er 1:1-oversettelser til `trigger:`/`condition:`), men
selve *kjøringen* skjer fortsatt utelukkende i HA sin motor - prinsippet
[[namron-prefer-ha-functionality]] holder, bare at kompilatoren er mer involvert for denne ene
biten.

### Sporing og varsling (uendret fra forrige versjon)

- Gatewayen sjekker `definition` mot gjeldende device-/mode-/automation-lister og setter et
  `warnings: [{ "type": "missing_device", "device_id": "dev_123" }, ...]`-felt (nytt felt på
  `Automation`-ressursen) - enten beregnet ved hvert `GET`, eller (billigere) vedlikeholdt via en
  hook på device/mode/automation-sletting som flagger berørte automasjoner med det samme. Appen
  bruker dette til å vise et advarselsikon på automasjonen i listen.
- Når "Message center" bygges, skal denne samme hendelsen (referanse ble slettet) også legges
  der som en systemgenerert melding - ikke bare som listevisnings-ikonet. Dette er to
  visningsflater for samme underliggende `warnings`-hendelse, og listevisningen kan bygges *før*
  Message Center finnes uten å måtte bygges om senere.

## Konsekvenser for Flutter-appen

- Samme mønster som capability-forslaget: appen sender/mottar `definition` i Namron sitt eget
  vokabular (device_id/capability_id/mode_id/automation_id), aldri HA-entiteter.
- IF/AND/Action-skjermene i UI-laget (kommende UI-bestillinger) bygger opp nøyaktig disse
  JSON-strukturene og sender dem som `definition` på `POST`/`PATCH`.
- Siden `device`-trigger/condition/action gjenbruker capability-katalogen 1:1, kan device-/
  capability-velgeren i automasjonsflyten gjenbruke samme provider/DTO-lag som
  enhetsdetaljsiden bygger på (`capability-model-proposal.md`) - ikke en egen greenfield-modell.

## Avklarte beslutninger (2026-09-01)

- **"Gateway is online/offline" droppet fra v1.** System-triggeren dekker kun
  device-basert online/offline (`Any device` / spesifikt device). Kan legges til senere hvis vi
  finner en konkret, HA-observerbar entitet for det (koordinator-tilkobling er den mest
  sannsynlige kandidaten den dagen det blir aktuelt).
- **"Activate a scene" fjernet som egen actiontype.** Det var samme konsept som "Automation"
  presentert to steder i mockupen (identiske eksempelnavn: Party/Receive guest/Open light/Auto
  heat) - dekkes av `action.type: automation, op: start`.
- **`message_center` droppet fra v1.** Ingen native HA-ekvivalent, og vi ønsker i minst mulig
  grad å bygge noe utenfor HA - tas opp igjen som egen, liten leveranse den dagen appens
  varsel-innboks faktisk skal bygges, ikke som en del av dette grunnarbeidet.
- **`time_every` begrenset til sekund/minutt/time**, matcher HA sin `time_pattern`-trigger
  direkte. Mockupens "Every 1 month"-eksempeltekst var en plassholder-inkonsekvens.
- **HA-lagring antas standard UI-forvaltet (`config/automation/config` over storage) på alle
  installasjoner.** Ikke verifisert mot en faktisk installasjon ennå - hvis det finnes
  installasjoner med egendefinert/versjonskontrollert automation-YAML, må de håndteres som en
  egen sak den dagen de dukker opp (ikke designet for i dette dokumentet).
- **App-eid ved konflikt.** Redigerer en bruker en Namron-generert automasjon direkte i HA sin
  egen UI, overskriver appen den stille neste gang automasjonen lagres der. Ingen forsøk på å
  låse/skjule Namron-automasjoner i HA sin egen editor i v1.
- **`condition`-treet støtter OR/gruppering fra v1** (ikke bare flat AND), se
  "Condition-node"-skjemaet over. Selve `and.svg`-mockupen viser ikke dette ennå - UI-bestillingen
  for AND-skjermen må utvides utover det som er tegnet der.
- **Slettede/utilgjengelige referanser følger tre-verdi-logikk (sann/usann/ukjent), ikke en
  enkel "stopp alt" eller "fortsett som normalt".** Trigger på slettet enhet → trigger aldri.
  Én AND-betingelse mot slettet/offline enhet → verken Action True eller False kjører. Flere
  AND/OR-grupper → grupper som ikke rører den berørte enheten evalueres og kortslutter normalt.
  Action mot slettet enhet → hopp over det steget (`continue_on_error: true`), resten fullfører.
  Kompilerer til `choose:` + Jinja-`condition: template` (se eget avsnitt). Et `warnings`-felt på
  `Automation`-ressursen driver et advarselsikon i UI-listen; samme hendelse skal også nå Message
  Center når den bygges, men listevisningen kan leveres uavhengig av det.
- **Samme "ukjent"-behandling gjelder en midlertidig utilgjengelig (offline) enhet, ikke bare en
  faktisk slettet en.** En AND-gren som avhenger av en offline enhet fryser til "ukjent" til
  enheten er tilbake, fremfor å handle på forrige kjente verdi.
- **`system_device: "any"` ("Any device went offline/online") får en live rekompileringshook.**
  HA-triggere er alltid bundet til konkrete `entity_id`-er - det finnes ingen "match hvilken som
  helst enhet i systemet"-jokertrigger i HA. `any`-varianten kompileres derfor til én `state`-
  trigger med `entity_id` satt til *listen over alle enheter i systemet på kompileringstidspunktet*.
  Uten mer enn det ville listen blitt stående fast fra automasjonen sist ble lagret - en enhet
  kjøpt og lagt til i etterkant ville aldri trigget "Any device", og en fjernet enhet ville stå
  igjen som død vekt i listen. Løsning: gatewayens eksisterende device-CRUD (der enheter i dag
  legges til/fjernes fra et system) må etter denne endringen også slå opp alle automasjoner med
  en `any`-trigger og skrive om deres `entity_id`-liste i HA med det samme - en ny kobling fra
  device-laget inn i automasjons-laget, ikke bare noe automasjons-lagring alene løser.
- **`automation_folders` speiles IKKE til HA.** Opprinnelig planlagt som `labels` i den
  kompilerte konfigen, men HA avviser feltet (400 "Message malformed: not a valid option at
  'labels'") - HA-labels hører til entitetsregisteret, ikke automasjonskonfigen. Siden HA er et
  systemlag uten sluttbruker-UI (prinsipp 7) er speilingen droppet (2026-12-04);
  `automation_folders` er ren Namron-metadata.

Alt som gjensto er nå avklart. To rene implementasjonsdetaljer er verdt å nevne, men er ikke
beslutninger som venter på et svar - de avklares når koden faktisk skrives:

- `resolve_capability_watch()` (fra "Generisk, capability-drevet UI"-avsnittet over) formaliseres
  sammen med `capability-model-proposal.md` når det dokumentet godkjennes, ikke separat her.
- HA-tokenets (`_HA_TOKEN`) tilgangsnivå for `config/automation/config`-kommandoen verifiseres
  mot en faktisk installasjon når kompilatoren bygges; oppgraderes til admin-scope da om
  nødvendig.

## Kilder

- `../namron-simplify-pro/api-gateway/app/{main.py,state_store.py,ha_client.py,capabilities.py}` -
  dagens implementasjon (lest 2026-09-01).
- `docs/automation/{if,and,action}.svg` - designkilde (mottatt 2026-09-01).
- Home Assistant sin automasjonsmotor: `trigger`/`condition`/`action`-skjemaet, `if`/`then`/`else`-
  handlingsblokken, og `config/automation/config`-WebSocket-kommandoen som HA sin egen
  automasjonseditor bruker for CRUD - stabil, offentlig dokumentert HA Core-funksjonalitet.
