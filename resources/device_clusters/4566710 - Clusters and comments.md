# 4566710 - Oppdatert cluster- og attributtoversikt

> **Presisering (2026-12-01, Pål):** RGB er også tilgjengelig. Hvilke fargefunksjoner som er aktive (RGB / fargetemperatur) avhenger av modusen enheten står i (`0xE008` Device Type / Pure Mode). `Color Capabilities (0x400A) = 0x0004` gjelder altså bare standardmodusen.

Denne dokumentasjonen er en oversatt og oppdatert oversikt for modell 4566710. Den beskriver hvilke Zigbee-clustre enheten eksponerer per endpoint, samt hvilke attributter som er tilgjengelige og hva de brukes til.

- Modell: `4566710`
- Produsentkode: `0x126A`

## Stottede clustre

### Endpoint 1 - LO-colordimmablelight (`0x0102`) / profil `0x0104`

| Cluster | Navn | Rolle |
| ------- | ---- | ----- |
| `0x0000` | Basic | Server |
| `0x0003` | Identify | Server |
| `0x0004` | Groups | Server |
| `0x0005` | Scenes | Server |
| `0x0006` | On/Off | Server |
| `0x0008` | Level Control | Server |
| `0x0019` | OTA | Client |
| `0x0300` | Color Control | Server |
| `0x0702` | Simple Metering | Server |
| `0x0B04` | Electrical Measurement | Server |
| `0x1000` | ZLL Commissioning | Server |
| `0xE008` | GOLDEN LUMEN (privat) | Server |

### Endpoint 2 - HA-remote (`0x0006`) / profil `0x0104`

| Cluster | Navn | Rolle |
| ------- | ---- | ----- |
| `0x0000` | Basic | Server |
| `0x0003` | Identify | Client / Server |
| `0x0006` | On/Off | Client |
| `0x0008` | Level Control | Client |
| `0xE004` | Remote Control (privat) | Server |

## Cluster-attributter

Tilgangskoder i tabellene:

- `R` = lesbar
- `W` = skrivbar
- `Rep` = rapporterbar

ACL for standardclustre er dokumentert ut fra ZCL-attributtene og tilgjengelig produsentdokumentasjon. For private clustre er datatype og tilgang avstemt mot appens clusterdefinisjoner og produsentens oversikter.

## Endpoint 1

### Basic

| Attributt-ID | Attributtnavn | Datatype | Tilgang | Standardverdi | Beskrivelse / verdiomrade |
| ------------ | ------------- | -------- | ------- | ------------- | ------------------------- |
| `0x0000` | ZCL Version | `uint8` | `R` | `0x08` | `0x00 - 0xFF` |
| `0x0001` | Application Version | `uint8` | `R` | `0x00` | `0x00 - 0xFF` |
| `0x0002` | Stack Version | `uint8` | `R` | `0x00` | `0x00 - 0xFF` |
| `0x0003` | Hardware Version | `uint8` | `R` | `0x00` | `0x00 - 0xFF` |
| `0x0004` | Manufacturer Name | `char string` | `R` | `Namron AS` | Streng pa 0 - 32 byte |
| `0x0005` | Model Identifier | `char string` | `R` | `4566710` | Streng pa 0 - 32 byte |
| `0x0006` | Date Code | `char string` | `R` | `20260724` | Streng pa 0 - 16 byte |
| `0x0007` | Power Source | `enum8` | `R` | `0x01` | `0x00 - 0xFF`, der `0x01` = enfase nettspenning |
| `0x0008` | Generic Device Class | `enum8` | `R` | `0xFF` | `0x00 - 0xFF`, der `0xFF` = uspesifisert |
| `0x0009` | Generic Device Type | `enum8` | `R` | `0xFF` | `0x00 - 0xFF`, der `0xFF` = uspesifisert |
| `0x000A` | Product Code | `octet string` | `R` | `0` | 0 - 255 byte |
| `0x000B` | Product URL | `char string` | `R` | `0` | Streng pa 0 - 255 byte |
| `0x4000` | SW Build ID | `char string` | `R` | `1.1.0` | Streng pa 0 - 16 byte |
| `0xFFFD` | Cluster Revision | `uint16` | `R` | `1` | `0x0001 - 0xFFFE` |

### Identify

| Attributt-ID | Attributtnavn | Datatype | Tilgang | Standardverdi | Beskrivelse / verdiomrade |
| ------------ | ------------- | -------- | ------- | ------------- | ------------------------- |
| `0x0000` | Identify Time | `uint16` | `R/W` | `0x0000` | `0x0000 - 0xFFFF` sekunder, der `0` avslutter identifisering |
| `0xFFFD` | Cluster Revision | `uint16` | `R` | `1` | `0x0001 - 0xFFFE` |

### Groups

| Attributt-ID | Attributtnavn | Datatype | Tilgang | Standardverdi | Beskrivelse / verdiomrade |
| ------------ | ------------- | -------- | ------- | ------------- | ------------------------- |
| `0x0000` | Name Support | `bitmap8` | `R` | `NULL` | Bit 7 angir stotte for gruppenavn. Denne enheten bruker `0x00`, altsa ingen stotte |
| `0xFFFD` | Cluster Revision | `uint16` | `R` | `1` | `0x0001 - 0xFFFE` |

### Scenes

| Attributt-ID | Attributtnavn | Datatype | Tilgang | Standardverdi | Beskrivelse / verdiomrade |
| ------------ | ------------- | -------- | ------- | ------------- | ------------------------- |
| `0x0000` | Scene Count | `uint8` | `R` | `0x00` | `0x00 - 0xFF` |
| `0x0001` | Current Scene | `uint8` | `R` | `0x00` | `0x00 - 0xFF` |
| `0x0002` | Current Group | `uint16` | `R` | `0x0000` | `0x0000 - 0xFFF7`, der `0x0000` betyr at enheten ikke tilhorer noen gruppe |
| `0x0003` | Scene Valid | `boolean` | `R` | `0x00` | `0x00` = ugyldig, `0x01` = gyldig |
| `0x0004` | Name Support | `bitmap8` | `R` | `NULL` | Bit 7 angir stotte for scenenavn. Denne enheten bruker `0x00`, altsa ingen stotte |
| `0xFFFD` | Cluster Revision | `uint16` | `R` | `1` | `0x0001 - 0xFFFE` |

### On/Off

| Attributt-ID | Attributtnavn | Datatype | Tilgang | Standardverdi | Beskrivelse / verdiomrade |
| ------------ | ------------- | -------- | ------- | ------------- | ------------------------- |
| `0x0000` | On/Off | `boolean` | `R/Rep` | `0x00` | `0x00` = av, `0x01` = pa |
| `0x4000` | Global Scene Control | `boolean` | `R` | `0x01` | `0x00` eller `0x01` |
| `0x4003` | Start Up On Off | `enum8` | `R/W` | `0x00` | `0x00` = av, `0x01` = pa, `0x02` = veksle, `0xFF` = gjenopprett forrige tilstand etter strombrudd |
| `0xFFFD` | Cluster Revision | `uint16` | `R` | `1` | `0x0001 - 0xFFFE` |

### Level Control

| Attributt-ID | Attributtnavn | Datatype | Tilgang | Standardverdi | Beskrivelse / verdiomrade |
| ------------ | ------------- | -------- | ------- | ------------- | ------------------------- |
| `0x0000` | Current Level | `uint8` | `R/Rep` | `0x7F` | `0x01 - 0xFE`, men faktisk begrenset av Min Level og Max Level |
| `0x0001` | Remaining Time | `uint16` | `R` | `0x0000` | `0x0000 - 0xFFFF`, read-only, i tideler av et sekund |
| `0x0002` | Min Level | `uint8` | `R` | `0x01` | `0x01 - 0xFE`, ma vaere mindre enn eller lik Max Level |
| `0x0003` | Max Level | `uint8` | `R` | `0xFE` | `0x01 - 0xFE`, ma vaere storre enn eller lik Min Level |
| `0x000F` | Options | `bitmap8` | `R/W` | `0x00` | Bit 0 = ExecuteIfOff, bit 1 = CoupleColorTempToLevel, gyldig verdi `0x00 - 0x03` |
| `0x0011` | On Level | `uint8` | `R/W` | `0xFF` | `0x01 - 0xFE`, der `0xFF` betyr at forrige lysniva beholdes |
| `0x0012` | On Transition Time | `uint16` | `R/W` | `10` | `0 - 50` i tideler av et sekund. `0` bruker MCU-standard for fade |
| `0x0013` | Off Transition Time | `uint16` | `R/W` | `10` | `0 - 50` i tideler av et sekund. `0` bruker MCU-standard for fade |
| `0x0014` | Default Move Rate | `uint8` | `R/W` | `0x03` | `0x01 - 0xFE`, angitt som level per sekund |
| `0xA000` | Device Min Level | `uint8` | `R/W` | `0x01` | Produsentspesifikk nedre lysgrense som maskinvaren faktisk stotter |
| `0xA003` | Device Max Level | `uint8` | `R/W` | `0x64` | Produsentspesifikk ovre lysgrense som maskinvaren faktisk stotter |
| `0xFFFD` | Cluster Revision | `uint16` | `R` | `1` | `0x0001 - 0xFFFE` |

### OTA (client)

| Attributt-ID | Attributtnavn | Datatype | Tilgang | Standardverdi | Beskrivelse / verdiomrade |
| ------------ | ------------- | -------- | ------- | ------------- | ------------------------- |
| `0x0000` | OTA Upgrade Server ID | `uint64` | `R` | `0xFFFFFFFFFFFFFFFF` | Gyldig IEEE-adresse. `0xFFFFFFFFFFFFFFFF` betyr ukjent server |
| `0x0001` | Offset Into The File | `uint32` | `R` | `0xFFFFFFFF` | `0x00000000 - 0xFFFFFFFF`, der `0xFFFFFFFF` betyr ugyldig / ikke satt |
| `0x0006` | OTA Upgrade Status | `enum8` | `R` | `0x00` | `0x00 - 0x06`: `0` normal, `1` laster ned, `2` nedlasting ferdig, `3` venter pa oppgradering, `4` nedtelling, `5` venter pa mer data, `6` venter pa ekstern hendelse |
| `0xFFFD` | Cluster Revision | `uint16` | `R` | `1` | `0x0001 - 0xFFFE` |

### Color Control

| Attributt-ID | Attributtnavn | Datatype | Tilgang | Standardverdi | Beskrivelse / verdiomrade |
| ------------ | ------------- | -------- | ------- | ------------- | ------------------------- |
| `0x0000` | Current Hue | `uint8` | `R` | `0x00` | `0x00 - 0xFE`, tilsvarer omtrent `0 - 360` grader |
| `0x0001` | Current Saturation | `uint8` | `R` | `0x00` | `0x00 - 0xFE` |
| `0x0002` | Remaining Time | `uint16` | `R` | `0x0000` | `0x0000 - 0xFFFF`, read-only, i tideler av et sekund |
| `0x0007` | Color Temperature | `uint16` | `R/W` | `200` | `100 - 556` mired, begrenset av `0x400B` og `0x400C` |
| `0x0008` | Color Mode | `enum8` | `R` | `0x00` | `0x00` = hue/saturation, `0x01` = XY, `0x02` = fargetemperatur |
| `0x000F` | Color Control Options | `bitmap8` | `R/W` | `0x00` | Bit 0 = ExecuteIfOff, gyldig verdi `0x00 - 0x01` |
| `0x0010` | Number Of Primaries | `uint8` | `R` | `0x00` | `0x00 - 0x06` |
| `0x400A` | Color Capabilities | `bitmap16` | `R` | `4` | Bit 0 = hue/saturation, bit 1 = enhanced hue, bit 2 = fargetemperatur, bit 3 = XY, bit 4 = color loop. Denne enheten bruker `0x0004`, altsa kun fargetemperatur |
| `0x400B` | Color Temp Physical Min | `uint16` | `R` | `100` | `0x0000 - 0xFEFF` mired |
| `0x400C` | Color Temp Physical Max | `uint16` | `R` | `556` | `0x0000 - 0xFEFF` mired |
| `0x400D` | Couple Color Temp To Level Min Mireds | `nullable uint16` | `R/W` | `NULL` | Verdi mellom fysisk minimum og maksimum for fargetemperatur |
| `0x4010` | Start Up Color Temperature Mireds | `nullable uint16` | `R/W` | `0xFFFF` | `0x0000 - 0xFEFF`, der `0xFFFF` betyr at fargetemperaturen fra for strømbrudd beholdes |
| `0xA000` | Soft Color Temp Min Mireds | `uint16` | `R/W` | `1800` | Produsentspesifikk nedre programvaregrense for fargetemperatur |
| `0xA001` | Soft Color Temp Max Mireds | `uint16` | `R/W` | `10000` | Produsentspesifikk ovre programvaregrense for fargetemperatur |
| `0xFFFD` | Cluster Revision | `uint16` | `R` | `3` | `0x0001 - 0xFFFE` |

### Simple Metering

| Attributt-ID | Attributtnavn | Datatype | Tilgang | Standardverdi | Beskrivelse / verdiomrade |
| ------------ | ------------- | -------- | ------- | ------------- | ------------------------- |
| `0x0000` | Current Summation Delivered | `uint48` | `R` | `NULL` | `0x000000000000 - 0xFFFFFFFFFFFF`, 48-bits akkumulert energiverdi |
| `0x0200` | Status | `bitmap8` | `R` | `0x00` | `0x00 - 0xFF`, bitfelt for feilsituasjoner |
| `0x0300` | Unit Of Measure | `enum8` | `R` | `0x00` | `0x00 - 0xFF`, der `0x00` = kWh |
| `0x0301` | Multiplier | `uint24` | `R` | `1` | `0x000001 - 0xFFFFFF` |
| `0x0302` | Divisor | `uint24` | `R` | `100` | `0x000001 - 0xFFFFFF` |
| `0x0303` | Summation Formatting | `bitmap8` | `R` | `NULL` | `0x00 - 0xFF`, bit 0-2 = antall desimaler, bit 3-6 = antall heltallssiffer |
| `0x0306` | Metering Device Type | `enum8` | `R` | `NULL` | `0x00 - 0xFF`, der `0x00` = strommaler |
| `0xFFFD` | Cluster Revision | `uint16` | `R` | `2` | `0x0001 - 0xFFFE` |

Rapportert effekt beregnes som `Active Power x Ac Power Multiplier / Ac Power Divisor`, og akkumulert energi beregnes som `Current Summation Delivered x Multiplier / Divisor`.

### Electrical Measurement

| Attributt-ID | Attributtnavn | Datatype | Tilgang | Standardverdi | Beskrivelse / verdiomrade |
| ------------ | ------------- | -------- | ------- | ------------- | ------------------------- |
| `0x0000` | Measurement Type | `bitmap32` | `R` | `0x00000001` | Bit 0 = AC aktiv effektmaling |
| `0x0505` | RMS Voltage | `uint16` | `R` | `0` | `0x0000 - 0xFFFE`, der `0xFFFF` = ugyldig |
| `0x0508` | RMS Current | `uint16` | `R` | `0` | `0x0000 - 0xFFFE`, der `0xFFFF` = ugyldig |
| `0x050B` | Active Power | `int16` | `R` | `0x00` | `-32767 - 32767`, der `0x8000` = ugyldig |
| `0x0600` | Ac Voltage Multiplier | `uint16` | `R` | `0x01` | `0x0001 - 0xFFFF` |
| `0x0601` | Ac Voltage Divisor | `uint16` | `R` | `10` | `0x0001 - 0xFFFF` |
| `0x0602` | Ac Current Multiplier | `uint16` | `R` | `0x01` | `0x0001 - 0xFFFF` |
| `0x0603` | Ac Current Divisor | `uint16` | `R` | `100` | `0x0001 - 0xFFFF` |
| `0x0604` | Ac Power Multiplier | `uint16` | `R` | `0x01` | `0x0001 - 0xFFFF` |
| `0x0605` | Ac Power Divisor | `uint16` | `R` | `10` | `0x0001 - 0xFFFF` |
| `0xFFFD` | Cluster Revision | `uint16` | `R` | `3` | `0x0001 - 0xFFFE` |

### ZLL Commissioning

| Attributt-ID | Attributtnavn | Datatype | Tilgang | Standardverdi | Beskrivelse / verdiomrade |
| ------------ | ------------- | -------- | ------- | ------------- | ------------------------- |
| `0xFFFD` | Cluster Revision | `uint16` | `R` | `1` | `0x0001 - 0xFFFE` |

### GOLDEN LUMEN (privat `0xE008`)

| Attributt-ID | Attributtnavn | Datatype | Tilgang | Standardverdi | Beskrivelse / verdiomrade |
| ------------ | ------------- | -------- | ------- | ------------- | ------------------------- |
| `0x0000` | Device Type | `enum8` | `R/W` | `0x04` | `0x00` = W, `0x01` = CW, `0x02` = RGB, `0x03` = RGBW, `0x04` = RGBCW |
| `0x0001` | Pure Mode | `enum8` | `R/W` | `0x00` | `0x00` = justerbar hvitmodus (standard), `0x01` = CW-modus, `0x02` = RGB-modus |
| `0x0002` | Color Temperature Mode | `uint8` | `R/W` | `0x00` | Bit 0 = forrige fargetemperatur, bit 1 = forhandsvalgt fargetemperatur, bit 2 = warm adjust. Gyldig verdi `0x00 - 0x07`. Bit 0 og bit 1 er gjensidig utelukkende |
| `0x0003` | Preselect Color Temp | `uint16` | `R/W` | `0x00FA` | Mellom minimum og maksimum fargetemperatur i mired. Denne enheten bruker `100 - 556` |
| `0x0004` | Warm Adjust Range | `uint32` | `R/W` | `0x00` | Hoye 16 bit = nedre grense og lave 16 bit = ovre grense for fargetemperatur, begge i mired og innenfor gyldig minimum/maksimum |
| `0xFFFD` | Cluster Revision | `uint16` | `R` | `1` | `0x0001 - 0xFFFE` |

Notater:

- `Device Type` er `0x04` for denne enheten, som betyr RGBCW.
- I `Color Temperature Mode` betyr bit 0 satt og bit 1 av at lyset bruker fargetemperaturen fra for forrige avslag eller strombrudd.
- I `Color Temperature Mode` betyr bit 1 satt og bit 0 av at enheten bruker verdien i `0x0003` ved oppstart.
- I `Color Temperature Mode` betyr bit 2 satt at warm adjust aktiveres, slik at fargetemperaturen automatisk folger lysniva innenfor omradet satt i `0x0004`.
- Eksempel: `0x0BB8_1770` i `Warm Adjust Range` tilsvarer `3000 - 6000 K`.

## Endpoint 2

### Basic

| Attributt-ID | Attributtnavn | Datatype | Tilgang | Standardverdi | Beskrivelse / verdiomrade |
| ------------ | ------------- | -------- | ------- | ------------- | ------------------------- |
| `0x0000` | ZCL Version | `uint8` | `R` | `0x08` | `0x00 - 0xFF` |
| `0x0001` | Application Version | `uint8` | `R` | `0x00` | `0x00 - 0xFF` |
| `0x0002` | Stack Version | `uint8` | `R` | `0x00` | `0x00 - 0xFF` |
| `0x0003` | Hardware Version | `uint8` | `R` | `0x00` | `0x00 - 0xFF` |
| `0x0004` | Manufacturer Name | `char string` | `R` | `Namron AS` | Streng pa 0 - 32 byte |
| `0x0005` | Model Identifier | `char string` | `R` | `4566710` | Streng pa 0 - 32 byte |
| `0x0006` | Date Code | `char string` | `R` | `20260724` | Streng pa 0 - 16 byte |
| `0x0007` | Power Source | `enum8` | `R` | `0x01` | `0x00 - 0xFF`, der `0x01` = enfase nettspenning |
| `0x0008` | Generic Device Class | `enum8` | `R` | `0xFF` | `0x00 - 0xFF`, der `0xFF` = uspesifisert |
| `0x0009` | Generic Device Type | `enum8` | `R` | `0xFF` | `0x00 - 0xFF`, der `0xFF` = uspesifisert |
| `0x000A` | Product Code | `octet string` | `R` | `0` | 0 - 255 byte |
| `0x000B` | Product URL | `char string` | `R` | `0` | Streng pa 0 - 255 byte |
| `0xFFFD` | Cluster Revision | `uint16` | `R` | `1` | `0x0001 - 0xFFFE` |

### Identify (client)

| Attributt-ID | Attributtnavn | Datatype | Tilgang | Standardverdi | Beskrivelse / verdiomrade |
| ------------ | ------------- | -------- | ------- | ------------- | ------------------------- |
| `0xFFFD` | Cluster Revision | `uint16` | `R` | `2` | `0x0001 - 0xFFFE` |

### Identify (server)

| Attributt-ID | Attributtnavn | Datatype | Tilgang | Standardverdi | Beskrivelse / verdiomrade |
| ------------ | ------------- | -------- | ------- | ------------- | ------------------------- |
| `0x0000` | Identify Time | `uint16` | `R/W` | `0x0000` | `0x0000 - 0xFFFF` sekunder, der `0` avslutter identifisering |
| `0xFFFD` | Cluster Revision | `uint16` | `R` | `1` | `0x0001 - 0xFFFE` |

### On/Off (client)

| Attributt-ID | Attributtnavn | Datatype | Tilgang | Standardverdi | Beskrivelse / verdiomrade |
| ------------ | ------------- | -------- | ------- | ------------- | ------------------------- |
| `0xFFFD` | Cluster Revision | `uint16` | `R` | `2` | `0x0001 - 0xFFFE` |

### Level Control (client)

| Attributt-ID | Attributtnavn | Datatype | Tilgang | Standardverdi | Beskrivelse / verdiomrade |
| ------------ | ------------- | -------- | ------- | ------------- | ------------------------- |
| `0xFFFD` | Cluster Revision | `uint16` | `R` | `3` | `0x0001 - 0xFFFE` |

### Remote Control (privat `0xE004`)

| Attributt-ID | Attributtnavn | Datatype | Tilgang | Standardverdi | Beskrivelse / verdiomrade |
| ------------ | ------------- | -------- | ------- | ------------- | ------------------------- |
| `0x0000` | Button Number | `uint8` | `R` | `0x01` | `0x01 - 0xFF`. Denne enheten har kun en ekstern knapp, alltid `0x01` |
| `0x0001` | Button Support Action | `bitmap8` | `R` | `0x00` | `0x01` = kort trykk, `0x02` = langt trykk, `0x04` = slipp etter langt trykk, `0x08` = dobbeltrykk. Gyldig verdi `0x00 - 0x0F` |
| `0xFFFD` | Cluster Revision | `uint16` | `R` | `1` | `0x0001 - 0xFFFE` |
