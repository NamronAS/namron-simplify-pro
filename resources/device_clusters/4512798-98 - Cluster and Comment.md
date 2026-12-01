# 4512797_98 / 4512798 - Cluster- og attributtoversikt

Denne dokumentasjonen beskriver den delte Zigbee-driveren for modellene 4512797_98 og 4512798.
Clusteroversikten du la ved gjelder modell 4512797_98, og brukes her som dokumentasjon for den nye delte driveren.

- Modellidentifikatorer: `4512797_98`, `4512798`
- Produsentkode: `0x1002`
- Endpoint: `1`
- Enhetstype: `LO-dimmerswitch (0x0104)`
- Profil: `0x0104 (HA)`

## Støttede clustre

### Endpoint 1

| Cluster | Navn | Rolle |
| ------- | ---- | ----- |
| `0x0000` | Basic | Server |
| `0x0001` | Power Configuration | Server |
| `0x0003` | Identify | Client / Server |
| `0x0004` | Groups | Client |
| `0x0005` | Scenes | Client |
| `0x0006` | On/Off | Client |
| `0x0008` | Level Control | Client |
| `0x0019` | OTA | Client |
| `0x0020` | Poll Control | Server |
| `0x0300` | Color Control | Client |
| `0x1000` | ZLL Commissioning | Client |
| `0xE004` | Remote Control (privat) | Server |

## Cluster-attributter

### Basic (`0x0000`, server)

| Attributt-ID | Navn | Type | Standardverdi | Beskrivelse |
| ------------ | ---- | ---- | ------------- | ----------- |
| `0x0000` | ZCL Version | `INT8U` | `0x08` | `0x00 - 0xFF` |
| `0x0001` | Application Version | `INT8U` | `0x00` | `0x00 - 0xFF` |
| `0x0002` | Stack Version | `INT8U` | `0x00` | `0x00 - 0xFF` |
| `0x0004` | Manufacturer Name | `CHAR_STRING` | `Namron AS` | 0 - 32 byte |
| `0x0005` | Model Identifier | `CHAR_STRING` | `4512797_98` | 0 - 32 byte |
| `0x0006` | Date Code | `CHAR_STRING` | `20260415` | 0 - 16 byte |
| `0x0007` | Power Source | `ENUM8` | `0x00` | `0x00 - 0xFF`, `0x00` = ukjent |
| `0x0008` | Generic Device Class | `ENUM8` | `0xFF` | `0x00 - 0xFF`, `0xFF` = uspesifisert |
| `0x0009` | Generic Device Type | `ENUM8` | `0xFF` | `0x00 - 0xFF`, `0xFF` = uspesifisert |
| `0x000A` | Product Code | `OCTET_STRING` | `NULL` | 0 - 255 byte |
| `0x000B` | Product URL | `CHAR_STRING` | `NULL` | 0 - 255 byte |
| `0x4000` | SW Build Id | `CHAR_STRING` | `1.00` | 0 - 16 byte |
| `0xFFFD` | Cluster Revision | `INT16U` | `1` | `0x0001 - 0xFFFE` |

Merk: `Hardware Version (0x0003)` er ikke aktivert i dette prosjektet.

### Power Configuration (`0x0001`, server)

| Attributt-ID | Navn | Type | Standardverdi | Beskrivelse |
| ------------ | ---- | ---- | ------------- | ----------- |
| `0x0020` | Battery Voltage | `INT8U` | `30` | `0x00 - 0xFE` i 100 mV-enheter, `0xFF` = ugyldig. Rapporterbar |
| `0x0021` | Battery Percentage Remaining | `INT8U` | `200` | `0x00 - 0xC8` i `0.5 %`, `0xFF` = ugyldig. Rapporterbar |
| `0xFFFD` | Cluster Revision | `INT16U` | `2` | `0x0001 - 0xFFFE` |

### Identify (`0x0003`)

#### Client

| Attributt-ID | Navn | Type | Standardverdi | Beskrivelse |
| ------------ | ---- | ---- | ------------- | ----------- |
| `0xFFFD` | Cluster Revision | `INT16U` | `2` | `0x0001 - 0xFFFE` |

#### Server

| Attributt-ID | Navn | Type | Standardverdi | Beskrivelse |
| ------------ | ---- | ---- | ------------- | ----------- |
| `0x0000` | Identify Time | `INT16U` | `0x0000` | `0x0000 - 0xFFFF`, sekunder, `0` = ikke i identifisering |
| `0xFFFD` | Cluster Revision | `INT16U` | `1` | `0x0001 - 0xFFFE` |

### Groups (`0x0004`, client)

| Attributt-ID | Navn | Type | Standardverdi | Beskrivelse |
| ------------ | ---- | ---- | ------------- | ----------- |
| `0xFFFD` | Cluster Revision | `INT16U` | `3` | `0x0001 - 0xFFFE` |

### Scenes (`0x0005`, client)

| Attributt-ID | Navn | Type | Standardverdi | Beskrivelse |
| ------------ | ---- | ---- | ------------- | ----------- |
| `0xFFFD` | Cluster Revision | `INT16U` | `3` | `0x0001 - 0xFFFE` |

### On/Off (`0x0006`, client)

| Attributt-ID | Navn | Type | Standardverdi | Beskrivelse |
| ------------ | ---- | ---- | ------------- | ----------- |
| `0xFFFD` | Cluster Revision | `INT16U` | `2` | `0x0001 - 0xFFFE` |

### Level Control (`0x0008`, client)

| Attributt-ID | Navn | Type | Standardverdi | Beskrivelse |
| ------------ | ---- | ---- | ------------- | ----------- |
| `0xFFFD` | Cluster Revision | `INT16U` | `3` | `0x0001 - 0xFFFE` |

### OTA (`0x0019`, client)

| Attributt-ID | Navn | Type | Standardverdi | Beskrivelse |
| ------------ | ---- | ---- | ------------- | ----------- |
| `0x0000` | OTA Upgrade Server ID | `IEEE_ADDRESS` | `0xFFFFFFFFFFFFFFFF` | Gyldig IEEE-adresse, alle `F` betyr ukjent server |
| `0x0001` | Offset Into File | `INT32U` | `0xFFFFFFFF` | `0x00000000 - 0xFFFFFFFF`, `0xFFFFFFFF` = ugyldig |
| `0x0006` | OTA Upgrade Status | `ENUM8` | `0x00` | `0x00 - 0x06`, `0x00` = normal |
| `0xFFFD` | Cluster Revision | `INT16U` | `1` | `0x0001 - 0xFFFE` |

### Poll Control (`0x0020`, server)

| Attributt-ID | Navn | Type | Standardverdi | Beskrivelse |
| ------------ | ---- | ---- | ------------- | ----------- |
| `0x0000` | Check-in Interval | `INT32U` | `0x00003840` | `0x00000000 - 0x6E0000` i kvartsekunder, her `14400` = 1 time |
| `0x0001` | Long Poll Interval | `INT32U` | `0x00000014` | `0x04 - 0x6E0000` i kvartsekunder, her `20` = 5 sekunder |
| `0x0002` | Short Poll Interval | `INT16U` | `0x0002` | `0x01 - 0xFFFF` i kvartsekunder, her `2` = 0,5 sekunder |
| `0x0003` | Fast Poll Timeout | `INT16U` | `0x0960` | `0x01 - 0xFFFF` i kvartsekunder, her `2400` = 10 minutter |
| `0xFFFD` | Cluster Revision | `INT16U` | `3` | `0x0001 - 0xFFFE` |

### Color Control (`0x0300`, client)

| Attributt-ID | Navn | Type | Standardverdi | Beskrivelse |
| ------------ | ---- | ---- | ------------- | ----------- |
| `0xFFFD` | Cluster Revision | `INT16U` | `3` | `0x0001 - 0xFFFE` |

### ZLL Commissioning (`0x1000`, client)

| Attributt-ID | Navn | Type | Standardverdi | Beskrivelse |
| ------------ | ---- | ---- | ------------- | ----------- |
| `0xFFFD` | Cluster Revision | `INT16U` | `1` | `0x0001 - 0xFFFE` |

### Remote Control (`0xE004`, privat servercluster)

| Attributt-ID | Navn | Type | Standardverdi | Beskrivelse |
| ------------ | ---- | ---- | ------------- | ----------- |
| `0x0000` | Button_Number | `INT8U` | `0x01` | Knappindeks |
| `0x0001` | Button_Support_Action | `BITMAP8` | `0x0F` | Bit 0 = kort trykk, bit 1 = langt trykk, bit 2 = slipp etter langt trykk, bit 3 = dobbeltrykk |
| `0x0002` | Level_up_step_size | `INT8U` | `0x05` | `1 - 100 %`, rapporterbar og lagret i NVM |
| `0x0003` | Level_down_step_size | `INT8U` | `0x05` | `1 - 100 %`, rapporterbar og lagret i NVM |
| `0x0004` | Color_temp_up_step_size | `INT8U` | `0x0B` | `0x01 - 0xFE` mired per steg, rapporterbar og lagret i NVM |
| `0x0005` | Color_temp_down_step_size | `INT8U` | `0x0B` | `0x01 - 0xFE` mired per steg, rapporterbar og lagret i NVM |
| `0x0006` | Level_Color_Mode | `ENUM8` | `0x00` | `0x00` = ingen automatisk bytte, `0x01` = automatisk bytte mellom lysstyrke og fargetemperatur. Rapporterbar og lagret i NVM |
| `0xFFFD` | Cluster Revision | `INT16U` | `1` | `0x0001 - 0xFFFE` |

Notater:

- Lysstyrkesteg oppgis i prosent og konverteres internt til ZCL-steg `1 - 254`.
- Steg for fargetemperatur sendes videre uendret i colour temperature-kommandoen.