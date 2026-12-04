# App API

This document describes the app-facing non-weather contract exposed by the API Gateway.

## Suggested API shape

The long-term goal is to make the Simplify API feel familiar to a Homey-style app client: a small set of stable resources, predictable nested endpoints, and realtime updates from the gateway instead of direct Home Assistant access.

Recommended top-level resource groups:

- `me` for the current user profile and preferences
- `systems` for the user’s linked installations
- `devices` for grouped device views, capabilities, and control actions
- `areas` for room and zone structure
- `automations` for rules, folders, and lifecycle operations
- `insights` for time-series and historical data
- `favorites` for home screen ordering and shortcuts
- `events` for realtime gateway updates

Suggested API style:

- Use `GET` for collection and detail views
- Use `POST` to create resources or trigger actions
- Use `PATCH` for partial updates
- Keep write operations on resource paths, not ad hoc RPC-style endpoints, unless the action is clearly a command

Concrete structure we can move toward:

- `GET /me`
- `GET /systems`
- `GET /systems/{systemId}`
- `GET /systems/{systemId}/devices`
- `GET /systems/{systemId}/devices/{deviceId}`
- `POST /systems/{systemId}/devices/{deviceId}/actions/{actionId}`
- `GET /systems/{systemId}/areas`
- `GET /systems/{systemId}/automations`
- `POST /systems/{systemId}/automations`
- `PATCH /systems/{systemId}/automations/{automationId}`
- `GET /systems/{systemId}/insights/energy`
- `GET /systems/{systemId}/insights/logs`
- `GET /systems/{systemId}/dashboard`
- `GET /events` or `WS /events` for realtime push

This does not require exposing Home Assistant’s raw entity IDs to the app. The gateway can keep internal entity mapping private and return app-friendly IDs, capability names, and grouped payloads.

## Authentication

### `POST /auth/token`

OAuth2 password flow that returns a Bearer token.

Request body:
- `username`
- `password`

Response:
- `access_token` - short-lived JWT (`JWT_EXPIRE_MINUTES`, default 60)
- `token_type`
- `expires_in` - seconds
- `refresh_token` - long-lived, opaque. Store it securely (Keychain/Keystore) and use it with
  `POST /auth/refresh` instead of asking the user to log in again
- `refresh_expires_in` - seconds of *inactivity* before the refresh token expires
  (`REFRESH_TOKEN_IDLE_DAYS`, default 30)

The access token is then sent as `Authorization: Bearer <token>` on all protected app requests.

### `POST /auth/token/account`

Password login for a profile picked on the login screen (`GET /accounts/profiles`), identified by
account id instead of username. Body: `account_id`, `password`. Response: same shape as
`/auth/token`. `401` on wrong password, `403` if the account is deactivated.

### `POST /auth/refresh`

Body: `refresh_token`. Returns a new `access_token` (same shape as `/auth/token`; the same
`refresh_token` is returned). Each use pushes the refresh token's expiry forward, so the app stays
signed in for as long as it is used and is signed out only after `REFRESH_TOKEN_IDLE_DAYS` without
use, on manual logout, or when the account is deleted/deactivated (`401` - show the login screen).

### `POST /auth/logout`

Body: `refresh_token`. Revokes it (idempotent, always `200`). The access token is short-lived and
simply expires.

### `POST /auth/token/pin`

PIN-based login for `role="member"` accounts (children/guests) - see "Accounts" below. Request
body: `account_id`, `pin`. Response: same shape as `/auth/token`. Locks out after repeated wrong
attempts (`423`) - PIN has lower entropy than a password, so this endpoint rate-limits itself
instead of relying on the caller.

### Security model

- The app authenticates only through the API Gateway. Direct login to Home Assistant is not a valid end-user authentication path.
- The primary identity is the Simplify Pro account. The same account may later be linked to multiple systems and invite other users to those systems.
- Local HA credentials are reserved for operations, maintenance, and system setup, not for ordinary app access.
- A QR code on the product is a recovery/setup backup for discovering or re-linking a system with a short-lived setup token. It is not the primary user identity and must not replace the account model.
- The gateway itself owns accounts and access, not HA and not (yet) cloud - see "Accounts" below
  and `docs/api/user-accounts-and-connectivity-proposal.md` in the app repo for the full
  background/decision. Phase 1 (this section) covers local-only accounts; cloud accounts are a
  later *linking* of the same account id, not a separate model.

## Local discovery

The gateway advertises itself on the LAN with mDNS/DNS-SD so the app can find it without a cloud
account and without the user typing an IP (`app/discovery.py`).

- Service type: `_simplify._tcp`. Instance name: `Simplify Pro <CODE>`, where `<CODE>` is the last
  four characters of the hardware serial (same code as on the label/QR). Host:
  `simplify-pro-<code>.local`, port `8000` (the API Gateway, never HA).
- TXT record:

| Key | Example | Meaning |
|---|---|---|
| `v` | `1` | Discovery protocol version |
| `id` | `inst_7f3a…` | `installation_id` - stable, unique per gateway, survives restarts/upgrades |
| `st` | `new` / `ready` | `new` = no owner account yet (show "Set up"), `ready` = show "Log in" |
| `api` | `1` | App API major version |
| `md` | `simplify-pro-gw` | Model |

- The advertisement is re-checked every 60 s (IP change, Ethernet/WiFi switch) and updated
  immediately when the owner account is created (`st` goes `new` -> `ready`).
- No personal data: the user-set system name, owner name and location are never advertised.

### `GET /discovery`

Unauthenticated. Same content as the TXT record plus `name`, `sw_version` and `port`. The app
calls it to confirm an mDNS hit, or a manually entered IP, before showing anything to the user.

### Expected app behaviour

| Situation | App action |
|---|---|
| Known `installation_id` found (connected locally before) | Reconnect silently, no prompt. mDNS also fixes a changed DHCP address. |
| Unknown gateway, `st=ready`, no active cloud/local session | Suggest "Simplify Pro found on this network - Log in" |
| Unknown gateway, `st=new` | Suggest "New Simplify Pro found - Set up" (see trust note below) |
| Several found | List them, known ones first |

Platform notes: iOS needs `NSLocalNetworkUsageDescription` and `NSBonjourServices =
["_simplify._tcp"]` in Info.plist, browse with `NWBrowser`, and should only start browsing on the
"connect to system" screen (it triggers the Local Network permission prompt). On denial, fall back
to QR or manual IP. Android: `NsdManager` (or a multicast library holding a `MulticastLock`).

**Discovery is not trust.** Anything on the LAN can advertise `_simplify._tcp`. Trust comes from
the setup code / claim QR below, not from mDNS or `GET /discovery`.

Disabled with `DISCOVERY_ENABLED=false` (set in `docker-compose.mac.yml`; the Pi compose uses
`network_mode: host`, which mDNS needs). `GATEWAY_SERIAL` overrides the hardware serial.

## Local HTTPS and setup code

### Local HTTPS (`app/local_tls.py`)

The gateway serves the same API on two ports (`python -m app.serve`):

| Port | Protocol | Use |
|---|---|---|
| `8000` | HTTP | Development, older app builds, reverse proxy with TLS termination. Bind to localhost with `GATEWAY_HTTP_HOST=127.0.0.1` once all app builds probe over HTTPS (not with the Mac compose: a docker-bridge port mapping only reaches the container's `0.0.0.0`). |
| `8443` | HTTPS | Default for the app. Self-signed certificate, trusted via pinning. |

- On first start the gateway generates an EC P-256 key and a self-signed certificate in
  `<data>/tls/` (key file mode `0600`, never logged, never leaves the gateway).
- **Pin the public key, not the certificate:** `tls_spki_sha256` is the base64url (no padding)
  SHA-256 of the certificate's SubjectPublicKeyInfo. The certificate can be renewed with the same
  key without breaking the pin. Pinned clients skip hostname/IP verification - the gateway's
  address can change (DHCP) without that being a trust problem.
- The fingerprint the app pins must come from the claim QR/code (proof of physical access), not
  from `GET /discovery` or mDNS - those are unauthenticated.
- Own certificate (internal CA, own domain): set `GATEWAY_TLS_CERT_FILE` + `GATEWAY_TLS_KEY_FILE`.
  TLS terminated in a reverse proxy: `GATEWAY_TLS_ENABLED=false`. Port: `GATEWAY_TLS_PORT`.
- `GET /discovery` returns `tls_port` and `tls_spki_sha256`; the mDNS TXT record carries `tls`.
- The app probes `GET /discovery` over HTTPS first (TXT `tls` port, or `8443` for a typed
  address) **without** verifying the certificate - the answer is public anyway, and nothing
  else is sent on that connection. It falls back to HTTP for gateways without TLS. Everything
  after the probe uses pinned HTTPS.

### Setup code (`app/setup_claim.py`)

`POST /accounts/setup` requires `claim_token` while no owner exists. Without it, anyone on the
LAN could become owner of a new gateway.

- Shown only where someone has physical/administrative access: the console and `docker logs`
  (later also BLE for DIY without a screen, and a printed label for delivered gateways, via
  `GATEWAY_CLAIM_TOKEN`).
- Format `XXXX-XXXX` (Crockford base32, 40 bits). Case, spaces and dashes are ignored; `O`/`I`/`L`
  are read as `0`/`1`/`1`.
- Also shown as a QR code containing:

  ```
  simplify://claim?v=1&id=<installation_id>&t=<code>&fp=<tls_spki_sha256>&h=<ip>:8443
  ```

  One scan gives the app both the right to create the owner and the fingerprint to pin.
- Valid until the owner account exists or the gateway restarts (then a new code is shown).
- 10 wrong codes lock setup for 5 minutes (`429`), shared across all clients.
- `GET /accounts/setup-status` returns `claim_required`; the app shows the code field when `true`.
  `GATEWAY_CLAIM_REQUIRED=false` disables the check (development only).
- The code is a secret: the `setup_claim` logger must never be forwarded to cloud telemetry.

| Response | Meaning |
|---|---|
| `403` | Missing or wrong code |
| `429` | Locked after repeated wrong codes |
| `409` | Owner already exists (checked first, does not use up attempts) |

## Accounts

Local accounts (`app/accounts.py`), scoped to this gateway/system - no cloud dependency.

`role` (`"admin"` | `"user"` | `"child"` | `"guest"`) is a display/access tier, independent of
`credential_type` (`"password"` | `"pin"`) - an account's login method and its role are two
separate axes on purpose (see `is_owner` and ownership transfer below). Exactly one account per
system is `is_owner: true` - created once via `POST /accounts/setup` during first-run onboarding
("continue without an account"), can't be deleted/deactivated directly, and can be moved to
another account via `POST /accounts/{accountId}/transfer-ownership`. Any account can otherwise
be `role: "admin"` without being the owner.

`is_active` (default `true`) gates login entirely - a deactivated account can't authenticate via
either `/auth/token` or `/auth/token/pin` (`403`), and is filtered out of
`GET /accounts/profiles`.

Per-room/device permission *enforcement* on the existing device/room/automation routes is still
not wired up - `permissions` is stored (incl. a simple `room:<roomId>` list from the app's
"Rettigheter" submenu) and enforced only for account-management itself
(`accounts:manage`/`is_owner`/`role=="admin"`) so far. Full permission vocabulary is still open
(see the app-repo proposal doc).

### Self-service ("Min konto")

- `GET /accounts/me` / `PATCH /accounts/me` - own profile (`display_name`, `preferred_language`,
  `language_follows_system`).
- `POST /accounts/me/password` / `POST /accounts/me/pin` - change own credential, requires the
  current value.
- `PUT /accounts/me/avatar` (multipart, JPEG/PNG/WebP, 2 MB max) / `DELETE /accounts/me/avatar`.
- `GET /accounts/{accountId}/avatar` - unauthenticated (same reasoning as
  `GET /accounts/profiles`: local, non-sensitive, needed pre-login for the profile picker).
- `DELETE /accounts/me` - self-delete; `400` if the account is the owner (transfer first).

### Account administration ("Brukere")

- `PATCH /accounts/{accountId}/active` - deactivate/reactivate; `400` on the owner account or on
  the caller's own account.
- `PATCH /accounts/{accountId}/role` - change the `admin`/`user`/`child`/`guest` tier. `400` if
  the target is the owner and the new role isn't `admin` (the owner must stay `admin`; use
  `.../transfer-ownership` to move `is_owner` itself).
- `PATCH /accounts/{accountId}/permissions` - replace the account's full `permissions` list.
- `POST /accounts/{accountId}/transfer-ownership` - owner-only. Sets a username/password on the
  target (in addition to any PIN it already has - credentials are additive, not exclusive) and
  moves `is_owner` there; the caller keeps their own role/credentials, only loses `is_owner`. The
  "via cloud" variant mentioned in the app-repo proposal doc is not built (no cloud account
  exists yet).

### `GET /accounts/setup-status`

Unauthenticated. `{"owner_exists": bool}` - the app uses this to decide whether to show
first-run owner setup or the normal login screen.

### `GET /accounts/profiles`

Unauthenticated, deliberately minimal (`id`, `display_name`, `credential_type` only - no
`role`/`permissions`). Backs the app's profile picker: a PIN account can't authenticate to look
up the account list first, so the list of *who* to log in as has to be visible before login,
same pattern as e.g. shared-household streaming service profile pickers.

### `POST /accounts/setup`

Unauthenticated (self-gating - only succeeds while no owner account exists yet for this
system). Body: `username`, `password`, `display_name?`. Returns the created `AccountSummary`.
This is the "continue without an account" flow - the app can be fully set up without a Simplify
cloud account ever being involved.

### `GET /accounts`

Requires an owner account or `accounts:manage` permission. Lists all accounts
(`AccountSummary`, includes `role`/`permissions`) on this system.

### `POST /accounts`

Requires an owner account or `accounts:manage` permission. Body: `display_name`, `pin`,
`permissions?`. Creates a `role: "member"` account.

### `DELETE /accounts/{accountId}`

Requires an owner account or `accounts:manage` permission. `400` if `accountId` is the owner
account (can't be deleted).

### `AccountSummary` object shape

- `id`
- `display_name`
- `role` (`"owner"` | `"member"`)
- `credential_type` (`"password"` | `"pin"`)
- `account_type` (`"local"` | `"cloud"` - always `"local"` today; reserved for the future
  local→cloud upgrade, which links the *same* account id rather than creating a new one)
- `permissions` (string array; `["*"]` for owners)

## Profile

### `GET /me`

Returns the current user profile.

Response fields:
- `id`
- `display_name`
- `avatar_url`
- `preferred_language`

## Systems

### `GET /systems`

Returns the available systems for the user.

Each item includes:
- `id`
- `name`
- `icon` - free-text, app-defined icon identifier (e.g. a Material icon name); gateway-owned,
  no HA equivalent
- `location_label`
- `latitude` / `longitude`
- `is_default`
- `permissions`

### `POST /systems/select`

Sets the active system for the current user.

Request body:
- `system_id`

Response:
- `active_system`

### `PATCH /systems/{systemId}`

"Mitt system" editing: name, icon, and location. All fields are optional - only the ones
present in the request body are updated (unset fields are left untouched).

Request body (all optional):
- `name`
- `icon`
- `location_label`
- `latitude`
- `longitude`

The gateway's own SQLite store is the source of truth for all of these fields (same
ownership model as [modes](#modes)). When `latitude`/`longitude` are part of the update, the
gateway additionally makes a best-effort push to HA via the `homeassistant.set_location`
service, so HA's own automations/sun events stay aligned with what the user sets in the app.
If that push fails (HA unreachable), the edit is still saved in the gateway - the app should
not lose the user's change just because HA happened to be down at that moment.

There is currently no gateway endpoint for embedding HA's own map/location picker UI - the
app must never embed HA's Lovelace UI in any form (see the app repo's CLAUDE.md), so the app
builds its own map + address-search screen and sends the resolved coordinates here.

Response: the updated `SystemSummary`.

## Network

Read-only status plus WiFi provisioning for the gateway's own host network (Ethernet/WiFi on
the Raspberry Pi). See `api-gateway/app/network.py` for the implementation - all calls are
best-effort and degrade to `null`/empty results (never an error) when the host's `ip`/`nmcli`
tooling isn't available, e.g. during local Mac development.

### `GET /systems/{systemId}/network`

Response:
- `gateway_status` - always `"online"` (the gateway process answering the request implies it)
- `connection_type` - `"ethernet" | "wifi" | "unknown"`, based on which interface currently
  owns the default route
- `ethernet` - `cable_connected`, `ip_address`, `interface`
- `wifi` - `connected`, `ssid`, `ip_address`, `signal_percent`, `interface`

### `GET /systems/{systemId}/network/wifi/scan`

Scans for visible WiFi networks. Returns a list of `{ ssid, signal_percent, secured }`,
strongest signal first. Returns an empty list (not an error) if the gateway can't scan
(`nmcli`/NetworkManager unavailable).

### `POST /systems/{systemId}/network/wifi/connect`

Request body:
- `ssid`
- `password` (optional, omit for open networks)

Attempts to join the given WiFi network via `nmcli`. On success, returns the fresh
`GET /systems/{systemId}/network` response. On failure, returns `502` with `detail` set to
`nmcli`'s own error message (safe to show directly to the user, e.g. "wrong password").

Requires `network-manager`/`iproute2` in the `api-gateway` image and `/run/dbus` mounted into
the container (both wired into `Dockerfile`/`docker-compose.yml`) - untested against a real
Pi's NetworkManager/polkit setup so far, worth a real-hardware smoke test before relying on it.

## Modes

Home Assistant has no built-in concept of a house-wide mode (Home/Away/Night/Work/Vacation/...).
This section is implemented as a deliberate split between two sources of truth, not as a single
layer:

- **The API Gateway owns mode *definitions*** - name, icon, sort order, and full CRUD (create,
  rename, delete, reorder) - stored in its own SQLite `system_modes` table
  (`api-gateway/app/state_store.py`). This is what powers the app's own mode-management screen,
  where the user can edit, remove, add their own modes, and reorder how they appear.
- **Home Assistant owns *active state*** via a plain, vanilla `input_select` helper entity,
  `input_select.simplify_mode` (declared in `config/packages/simplify_mode.yaml`, no custom
  integration). This gives HA's own automation engine a real entity to trigger/condition on
  (`platform: state, entity_id: input_select.simplify_mode, to: "..."`) without any callback
  path from HA into the gateway.

The two are kept in sync by the gateway: every CRUD/reorder change pushes the gateway's full,
current id list to HA via `input_select.set_options`; setting the active mode calls
`input_select.select_option`. Critically, **the HA entity's options are stable mode ids, not
display names** - so renaming a mode or changing its icon in the app is a pure gateway-side
metadata change that never touches HA and can never break an existing automation trigger. HA is
treated purely as an operational/automation surface here (consistent with "no end-user HA
login" - see the Authentication section), never shown to the end user directly.

If HA is unreachable, reads fall back to the gateway's last-known-active cache so the mode list
and dashboard keep working; writes that change active state (`PUT .../mode`, and the
active-mode fallback triggered by deleting the active mode) return `502` rather than silently
pretending the change took effect, since that state genuinely lives in HA.

### Mode object shape

Every endpoint below returns one or more objects of this shape (`operationId: getSystemModes`
et al. in `openapi.json` - see "Suggested API shape" at the top of this document for how the
app should generate its client from that spec rather than hand-typing these fields):

```json
{
  "id": "night",
  "name": "Natt",
  "icon": "moon",
  "is_active": false,
  "is_user_defined": false
}
```

- `id` - stable, opaque (`"home"`/`"away"`/`"night"` for Namron's shipped defaults,
  `"mode_xxxxxxxxxx"` for anything the user creates). Never changes for a given mode, even
  across renames - use this, not `name`, as the key when referencing a mode (e.g. in
  `PUT .../mode` or `PUT .../modes/order`).
- `name` - free-text display label, fully user-editable, not unique-constrained.
- `icon` - free-text, app-defined icon identifier (e.g. a Material icon name); the gateway
  stores it opaquely and does not validate it against a known set. `null` if never set.
- `is_active` - `true` for exactly one mode in the list under normal operation. Can be `false`
  for all modes only in the edge case where HA is unreachable *and* the gateway has never
  cached an active mode for this system yet (brand-new install).
- `is_user_defined` - `false` for Namron's shipped defaults (Hjemme/Borte/Natt), `true` for
  anything created via `POST .../modes`. Cosmetic only (e.g. for a "reset to default"
  affordance) - it does not restrict editing or deleting; both are allowed on any mode.

### `GET /systems/{systemId}/modes`

Returns the available modes for a system, in display order. Seeds Namron's default set (Hjemme/
Borte/Natt) on first use if the system has none yet - the app never needs to create the initial
set itself.

Response: `200`, `SystemMode[]`.

```json
[
  { "id": "home", "name": "Hjemme", "icon": "home", "is_active": true, "is_user_defined": false },
  { "id": "away", "name": "Borte", "icon": "exit", "is_active": false, "is_user_defined": false },
  { "id": "night", "name": "Natt", "icon": "moon", "is_active": false, "is_user_defined": false }
]
```

### `POST /systems/{systemId}/modes`

Creates a new, user-defined mode (e.g. "Jobb", "Ferie"). Appended at the end of the current
display order.

Request body:

```json
{ "name": "Ferie", "icon": "beach" }
```

- `name` - required, non-empty after trimming (`400` otherwise).
- `icon` - optional.

Response: `201`, the created `SystemMode` (`is_user_defined: true`, `is_active: false` unless
this happens to already be HA's active option).

### `PATCH /systems/{systemId}/modes/{modeId}`

Renames a mode and/or changes its icon. Works on both Namron-shipped and user-defined modes -
neither is protected from editing. Never touches HA - `id` (what HA actually stores) is
unaffected by a rename, so this can't break an existing automation trigger (see rationale
above).

Request body (send only the fields you want to change - both are optional and independent):

```json
{ "name": "Kontordag", "icon": "briefcase" }
```

Response: `200`, the updated `SystemMode`.

Errors:
- `400` if `name` is present but empty after trimming
- `404` if `modeId` doesn't exist on this system

### `DELETE /systems/{systemId}/modes/{modeId}`

Deletes a mode. A system must always keep at least one mode. If the deleted mode was active,
the gateway falls back to the new first mode (by sort order) and best-effort pushes that as the
active mode in HA too - the response already reflects this, so the app does not need a
follow-up `GET`.

Response: `200`, the **remaining** `SystemMode[]` (same shape as `GET .../modes`), so the app
can refresh its whole list from this one call.

Errors:
- `400` if this is the system's only remaining mode
- `404` if `modeId` doesn't exist on this system

### `PUT /systems/{systemId}/modes/order`

Sets the app's display order for all of a system's modes.

Request body - must contain exactly the system's current mode ids, each exactly once (no
partial reorder, no implicit add/remove):

```json
{ "mode_ids_ordered": ["night", "away", "home"] }
```

Response: `200`, the reordered `SystemMode[]`.

Errors:
- `400` if the submitted id set doesn't exactly match the system's current mode ids (wrong
  count, missing id, unknown id, or duplicate)

### `PUT /systems/{systemId}/mode`

Changes the **active** mode for a system (distinct from the CRUD routes above, which edit mode
*definitions*, not which one is currently selected). Writes to HA and re-reads the resulting
state before responding - HA service calls are fire-and-forget, same reasoning as the
capability-write endpoint below.

Request body:

```json
{ "mode_id": "night" }
```

Response: `200`, the newly-active `SystemMode` (`is_active: true`).

Errors:
- `404` if `mode_id` doesn't exist
- `502` if the underlying HA call fails - the app should treat the mode as **unchanged** in
  this case, not optimistically flip its local `is_active` state, since the gateway itself
  could not confirm HA applied it

## Floors and rooms

Backs the app's Settings > Rooms screen (create/rename/delete/reorder floors and rooms, each
with a name and an icon). Unlike Modes, this is **not** a gateway-owned parallel dataset - HA's
own FloorRegistry and AreaRegistry (`config/floor_registry/*` / `config/area_registry/*` over
the WebSocket API, see `ha_client.py`) are the source of truth for floor/room identity, name,
icon, and floor assignment. This is a deliberate policy for this app: reuse native HA
functionality through the gateway wherever it fits, rather than maintaining our own copy of
something HA already models - see "Prefer native HA functionality" in `copilot-instructions.md`
in the app repo. `GET /systems/{systemId}/areas` (the older, read-only AreaRegistry passthrough
used elsewhere for device grouping) and `GET .../rooms` below now describe the exact same
underlying HA areas - there is no separate "app room" identity to reconcile anymore.

The gateway only adds two things HA does not provide on its own:
- **Room display order.** HA has no manual ordering field for areas. `PUT .../rooms/order`
  stores an explicit id list in the gateway's own `system_room_order` table (SQLite,
  `state_store.py`) - the only piece of floors/rooms data the gateway itself owns. Rooms not
  yet in that list (e.g. newly created, or pre-existing before the first manual reorder) sort
  after ordered ones, by (floor level, name).
- **Floor display order** reuses HA's own `level` field on floors (the same field HA's own
  frontend sorts floors by) rather than a second gateway-owned order table - reordering floors
  in the app calls `config/floor_registry/update` to renumber `level`, nothing else.
- **Spec rules HA itself doesn't enforce**: HA's `area_registry/create` silently accepts a
  `floor_id` that doesn't exist, and `floor_registry/delete` silently orphans (not blocks) any
  areas still on that floor. The app's spec wants both blocked, so the gateway checks them
  itself before calling HA rather than assuming HA already does.

A system is allowed to have zero floors and zero rooms - nothing is seeded, and existing HA
areas/floors (however many the installation already has configured) show up immediately.

### `SystemFloor` object shape

```json
{ "id": "1_etg", "name": "1 etg", "icon": "mdi:home" }
```

- `id` - HA's own `floor_id` (a slug of the name HA generated at creation time, e.g. `"1_etg"`
  for "1 etg"). Use this, not `name`, when referencing a floor - it does not change on rename.
- `name` - free-text display label, fully user-editable, not unique-constrained.
- `icon` - a Home Assistant icon identifier (`"mdi:<name>"`, the Material Design Icons set) -
  the *same* icon shows correctly in HA's own admin UI, not just this app. `null` if never set.

### `SystemRoom` object shape

```json
{ "id": "stue", "name": "Stue", "icon": "mdi:sofa", "floor_id": "1_etg" }
```

- `id` - HA's own `area_id`.
- `name` - free-text display label.
- `icon` - `mdi:<name>` icon identifier, same convention as `SystemFloor.icon`.
- `floor_id` - references a `SystemFloor.id` on the same system, or `null` - HA allows an area
  with no floor assigned (never set, or orphaned by a floor deletion elsewhere). The app groups
  these under a "no floor" bucket rather than treating it as invalid data. The app's own room
  *creation* flow always requires picking a floor (see `POST .../rooms` below) - a null
  `floor_id` only shows up for rooms that already existed that way in HA.

### `GET /systems/{systemId}/floors`

Returns the system's floors, sorted by HA's `level` field (ties broken by name).
`200`, `SystemFloor[]` (`[]` if none yet).

### `POST /systems/{systemId}/floors`

Creates a floor via `config/floor_registry/create`, with `level` set to one past the current
maximum (i.e. appended at the end of the display order).

Request body: `{ "name": "1. etasje", "icon": "mdi:home" }` - `name` required (non-empty after
trimming, `400` otherwise), `icon` optional.

Response: `201`, the created `SystemFloor`.

### `PATCH /systems/{systemId}/floors/{floorId}`

Renames a floor and/or changes its icon via `config/floor_registry/update`. Send only the
fields you want to change.

Response: `200`, the updated `SystemFloor`.

Errors:
- `400` if `name` is present but empty after trimming
- `404` if `floorId` doesn't exist on this system

### `DELETE /systems/{systemId}/floors/{floorId}`

Deletes a floor via `config/floor_registry/delete`. Response: `200`, the **remaining**
`SystemFloor[]`.

Errors:
- `400` if the floor still has rooms assigned to it - the app is expected to move or delete
  those rooms first. **HA itself does not enforce this** (it silently clears the rooms'
  `floor_id` instead) - the gateway checks `GET .../areas` itself before calling HA's delete.
- `404` if `floorId` doesn't exist on this system

### `PUT /systems/{systemId}/floors/order`

Sets the display order for all of a system's floors by renumbering each one's `level` field
(`config/floor_registry/update`) to match the submitted order - no separate order storage.

Request body - must contain exactly the system's current floor ids, each exactly once:

```json
{ "floor_ids_ordered": ["2_etg", "1_etg"] }
```

Response: `200`, the reordered `SystemFloor[]`.

Errors:
- `400` if the submitted id set doesn't exactly match the system's current floor ids

### `GET /systems/{systemId}/rooms`

Returns the system's rooms. Sorted by the gateway's stored `system_room_order` if the system
has one (rooms missing from that list sort after it, by floor level then name); otherwise
sorted by (floor level, name) as a deterministic default before any manual reorder has ever
happened. `200`, `SystemRoom[]` (`[]` if none yet).

### `POST /systems/{systemId}/rooms`

Creates a room via `config/area_registry/create`, appended at the end of the stored display
order.

Request body: `{ "name": "Stue", "icon": "mdi:sofa", "floor_id": "1_etg" }` - `name`
required; `icon` and `floor_id` optional. Omit `floor_id` (or send `null`) to create a room that
doesn't belong to any floor - HA allows this, and small homes/apartments often don't need floors.

Response: `201`, the created `SystemRoom`.

Errors:
- `400` if `name` is empty after trimming
- `404` if `floor_id` is set and doesn't reference an existing floor on this system. **HA itself does not
  enforce this** (a dangling `floor_id` is accepted silently) - the gateway checks
  `GET .../floors` itself before calling HA's create.

### `PATCH /systems/{systemId}/rooms/{roomId}`

Renames a room, changes its icon, and/or moves it to another floor via
`config/area_registry/update`. Send only the fields you want to change.

Response: `200`, the updated `SystemRoom`.

Errors:
- `400` if `name` is present but empty after trimming
- `404` if `roomId` doesn't exist on this system, or if `floor_id` is present, non-null, and
  doesn't reference an existing floor

### `DELETE /systems/{systemId}/rooms/{roomId}`

Deletes a room via `config/area_registry/delete`. Also drops the room from the gateway's stored
`system_room_order`, if present. Response: `200`, the **remaining** `SystemRoom[]`.

Errors:
- `404` if `roomId` doesn't exist on this system

### `PUT /systems/{systemId}/rooms/order`

Sets the gateway's stored display order for all of a system's rooms, as a single flat list -
each room's floor grouping is derived from its own `floor_id`, so "order within floor" is just
the relative order of that floor's rooms inside this one list (same approach as reordering
modes). This is the one piece of floors/rooms data the gateway itself persists, since HA has no
equivalent field on areas.

Request body - must contain exactly the system's current room ids, each exactly once:

```json
{ "room_ids_ordered": ["kjokken", "stue", "kontor"] }
```

Response: `200`, the reordered `SystemRoom[]`.

Errors:
- `400` if the submitted id set doesn't exactly match the system's current room ids

## Dashboard

### `GET /systems/{systemId}/dashboard`

Returns a compact dashboard payload for the app.

Top-level fields:
- `user`
- `active_system`
- `systems`
- `modes`
- `weather`
- `favorites`
- `stats`

`stats` currently includes:
- `automation_count`
- `folder_count`

## Insights

### `GET /systems/{systemId}/insights/energy`

kWh per metered device for `[from, to)` - the app's Insights tab. Query params `from`/`to` are
ISO 8601 with time zone (the app sends UTC); naive values are read as UTC. Defaults to the last
24 hours. `to` is capped at now.

Source is Home Assistant's recorder statistics, not raw state history. Per device the gateway
uses an energy meter (`sensor`, device_class `energy`) if there is one - its `change` per period -
otherwise a power sensor (device_class `power`) - its `mean` W times the period length. Devices
with neither are left out; consumption is never estimated from rated power.

Resolution:
- spans over 40 days: daily samples (aligned to the installation's local midnight)
- otherwise hourly samples, plus 5-minute samples for the hour in progress (HA only writes the
  hourly statistic once the hour is complete)

Response:

```json
{
  "samples": [
    {"start": "2026-12-02T12:00:00Z", "minutes": 60},
    {"start": "2026-12-02T13:00:00Z", "minutes": 5}
  ],
  "devices": [
    {
      "id": "<device id>",
      "name": "Stuelys",
      "class": "light",
      "model": "4512791",
      "room_id": "stue",
      "room_name": "Stue",
      "kwh": [0.012, 0.001]
    }
  ]
}
```

`samples` is one shared timeline; each device's `kwh` is aligned with it (0 where a device has no
statistic for that sample). Only samples with data are listed, so the timeline can have gaps - the
client sums samples into its own hour/day/month buckets. No HA entity ids are exposed.

Errors:
- `400` if `to` is not after `from`, or the span is over 800 days
- `502` if HA is unreachable

### `GET /systems/{systemId}/insights/logs`

Everything the devices log besides energy, for `[from, to)` (same query params and defaults as
`/insights/energy`). One log is one measured thing on one device, keyed `device_id:capability`
like Homey Insights.

| capability | category | type | source |
|---|---|---|---|
| `measure_temperature`, `measure_humidity`, `measure_co2`, `measure_pm25`, `measure_luminance`, `measure_pressure` | `climate` | number | statistics |
| `target_temperature` (thermostat setpoint) | `climate` | number | history |
| `measure_battery` | `battery` | number | statistics |
| `alarm_battery` | `battery` | boolean | history |
| `alarm_motion`, `alarm_contact`, `heating` (thermostat `hvac_action`), `onoff` (lights/switches) | `activity` | boolean | history |
| `alarm_smoke`, `alarm_co`, `alarm_water`, `alarm_heat`, `alarm_tamper`, `alarm_problem` | `alarm` | boolean | history |

- **statistics**: HA long-term statistics (sensors with state_class `measurement`), kept forever.
  Hourly (+ 5-minute for the hour in progress), daily for spans over 40 days.
- **history**: HA's raw state history, kept for `recorder.purge_keep_days` only (3 days on the
  Pi 3 config). Requires the `history` integration (in `default_config`, added explicitly to
  `scripts/pi3/ha-configuration.yaml`). Without it `history_available` is `false` and these logs
  have no data. Number logs from history are bucketed per hour (time-weighted).
- A thermostat temperature sensor (quirk) that is newer than the period is back-filled from the
  climate entity's `current_temperature` history.
- Diagnostic entities are left out (device temperature, LQI, ...), except battery.

Response:

```json
{
  "history_available": true,
  "logs": [
    {
      "id": "<device id>:measure_temperature",
      "device_id": "<device id>", "device_name": "Termostat", "device_class": "thermostat",
      "room_id": "bad", "room_name": "Bad",
      "capability": "measure_temperature", "category": "climate", "type": "number", "unit": "°C",
      "current": 21.5,
      "since": "2026-11-30T14:00:00Z",
      "samples": [{"start": "2026-12-02T12:00:00Z", "minutes": 60, "mean": 21.4, "min": 21.0, "max": 21.8}]
    },
    {
      "id": "<device id>:alarm_motion", "capability": "alarm_motion", "category": "activity",
      "type": "boolean", "unit": null, "current": false, "since": "2026-12-01T08:00:00Z",
      "intervals": [{"start": "2026-12-02T07:05:00Z", "end": "2026-12-02T07:07:00Z"}]
    }
  ]
}
```

`intervals` are the periods a boolean log was on, clipped to the requested range; `end` is null
while it is still on. `since` is the oldest data in the range. No HA entity ids are exposed.

Errors: as for `/insights/energy`.

## Favorites

### `GET /users/me/favorites/home`

Returns the stored home favorites ordering.

Fields:
- `room_ids_ordered`
- `device_ids_ordered`

### `PUT /users/me/favorites/home`

Updates the home favorites ordering.

Request body:
- `room_ids_ordered`
- `device_ids_ordered`

## Automations

`definition` (trigger/AND/action, see `docs/api/automation-model.md` for the full schema) is
now persisted and compiled to a native HA automation on every create/patch that includes it
(via `automation_compiler.py`) - an automation with an empty `definition` (`{}`, the only shape
the app UI sends today) stays exactly as before: a pure name/folder/enabled record with nothing
running in HA. Compiling/pushing to HA is best-effort and never fails the request - if it fails
(a referenced device doesn't exist, HA unreachable, ...) the automation still saves, with
`compile_error` set instead of `ha_automation_id`.

### `GET /systems/{systemId}/automations`

Returns automation entries for the system.

Each item includes:
- `id`
- `name`
- `folder_id`
- `enabled`
- `definition` - the raw trigger/AND/action JSON (`{}` if none set)
- `ha_automation_id` - id of the compiled HA automation entity, `null` until a `definition` has
  successfully compiled
- `compile_error` - why compiling/pushing to HA failed, `null` if it succeeded (or there's no
  `definition` yet)
- `created_at`
- `updated_at`

### `POST /systems/{systemId}/automations`

Creates a new automation.

Request body:
- `name`
- `folder_id`
- `definition` (optional, defaults to `{}`)

Response fields: same as `GET` above.

### `PATCH /systems/{systemId}/automations/{automationId}`

Updates an existing automation. Any patch that touches `name`/`folder_id`/`enabled`/`definition`
re-runs the compile/push step (so e.g. moving an automation to a different folder also updates
its HA `labels`, see automation-model.md).

Patchable fields:
- `name`
- `folder_id`
- `enabled`
- `definition`

### `DELETE /systems/{systemId}/automations/{automationId}`

Deletes an automation. `404` if it doesn't exist. Returns the remaining automations for the
system (same shape as `GET /systems/{systemId}/automations`).

### `GET /systems/{systemId}/notifications`

Varsler sendt av automasjoner (`push_notification`-handlingen), nyeste først. Lagres lokalt i
gatewayen (de 500 siste per system), så de finnes også uten internett. Grunnlaget for
meldingssenteret. Query: `limit` (1–200, standard 50).

```json
[
  {
    "id": "ntf_ae5de5c672ee",
    "title": "Døra er åpen",
    "body": "Ytterdøra har stått åpen i 10 minutter",
    "automation_id": "aut_372ba81b163c",
    "automation_name": "Dør åpen",
    "created_at": "2026-12-04T10:31:15.555540Z"
  }
]
```

Ekte push til telefonen (APNs/FCM) går via skyen og er ikke koblet på ennå - gatewayen kaller
`CloudConnector.publish_event("push_notification", …)`, som er en stub i denne fasen.

### `GET /systems/{systemId}/automation-folders`

Returns automation folders for the system.

Each item includes:
- `id`
- `name`
- `parent_folder_id`

### `POST /systems/{systemId}/automation-folders`

Creates a new automation folder.

Request body:
- `name`
- `parent_folder_id`

Response fields:
- `id`
- `name`
- `parent_folder_id`

### `PATCH /systems/{systemId}/automation-folders/{folderId}`

Renames a folder and/or reparents it. Only the fields passed are updated.

Patchable fields:
- `name`
- `parent_folder_id`

### `DELETE /systems/{systemId}/automation-folders/{folderId}`

Deletes a folder. `404` if it doesn't exist, `400` if it still has automations assigned to it
(same "caller moves/deletes dependents first" convention as `DELETE /systems/{systemId}/floors/{floorId}`).
Returns the remaining folders for the system.

## HA proxy and diagnostics

These endpoints are app-facing but mostly internal tooling.

### `GET /areas`
### `GET /devices`

Preferred app-facing equivalents:

- `GET /systems/{systemId}/areas`
- `GET /systems/{systemId}/devices`
- `GET /systems/{systemId}/devices/{deviceId}`

Returns HA device objects grouped with their attached entity entries. This is the app-facing device list to use for UI composition and binding of entities to devices.

Device payload example:

```json
[
  {
    "id": "abc123",
    "name": "Stue",
    "name_by_user": "Stue",
    "manufacturer": "Namron",
    "model": "Dimmer",
    "device_type": "light",
    "area_id": "area_stue",
    "config_entries": ["cfg_1"],
    "entity_count": 3,
    "entities": [
      {
        "entity_id": "light.stue_lamp",
        "platform": "mqtt",
        "unique_id": "stue_lamp",
        "original_name": "Stue lamp",
        "state": "on",
        "attributes": {
          "friendly_name": "Stue lamp"
        }
      },
      {
        "entity_id": "sensor.stue_power",
        "platform": "mqtt",
        "unique_id": "stue_power",
        "original_name": "Stue power",
        "state": "42.3",
        "attributes": {
          "unit_of_measurement": "W",
          "friendly_name": "Stue power"
        }
      }
    ]
  }
]
```

This structure avoids exposing every raw entity as a separate top-level device and keeps the entity-to-device relationship explicit. The `device_type` field is included as an app-friendly convenience so the frontend can filter and render by type without reverse-engineering entity domains.

### Reading values from the app-facing device payload

Use the grouped `GET /systems/{systemId}/devices` response as the app’s primary state source. The gateway adds a normalized set of fields to each device so the app does not need to inspect each raw entity to interpret type-specific state.

Example light device:

```json
{
  "id": "dev_123",
  "name": "Stue lamp",
  "device_type": "light",
  "state": "on",
  "brightness": 180,
  "color_mode": "color_temp",
  "color_temp_kelvin": 2700,
  "entities": [
    {
      "entity_id": "light.stue_lamp",
      "state": "on",
      "attributes": {
        "friendly_name": "Stue lamp",
        "brightness": 180,
        "color_mode": "color_temp",
        "color_temp_kelvin": 2700
      }
    }
  ]
}
```

How to interpret it:
- `device.state` is the primary power state for the device
- `device.brightness` is the current intensity in HA scale (`0..255`)
- if present, `device.color_temp_kelvin` is the white-temperature value
- `device.entities[*].entity_id` is the key to use when sending a service call to HA via `/services/call`

Example climate device:

```json
{
  "id": "dev_456",
  "name": "Værelse",
  "device_type": "climate",
  "state": "heat",
  "current_temperature": 21.5,
  "target_temperature": 22.0,
  "hvac_mode": "heat",
  "entities": [
    {
      "entity_id": "climate.varelse",
      "state": "heat",
      "attributes": {
        "friendly_name": "Værelse",
        "current_temperature": 21.5,
        "temperature": 22.0,
        "hvac_mode": "heat"
      }
    }
  ]
}
```

How to interpret it:
- `device.current_temperature` is the measured room temperature
- `device.target_temperature` is the target setpoint
- `device.hvac_mode` is the current HVAC mode
- the app should not assume the same fields exist on a light or sensor as on a climate device

### Capability-based device model (preferred going forward)

The ad hoc per-`device_type` fields above (`brightness`, `hvac_mode`, `color_temp_kelvin`, ...)
are still returned for backward compatibility, but every device response from
`GET /systems/{systemId}/devices` and `GET /systems/{systemId}/devices/{deviceId}` also carries
a Homey-inspired, normalized capability model - the recommended way to build new app screens.
Full design rationale lives in `capability-model-proposal.md` in the app repo
(`namron-simplify-pro-app/docs/api/`); this section documents what is actually implemented.

Two additive fields per device:

- `class` - a closed enum (`light`, `socket`, `thermostat`, `windowcoverings`, `sensor`,
  `alarm_sensor`, `lock`, `fan`, `remote`, `other`, ...) that the app uses to pick tile design and the
  device-detail page layout. Computed from the device's HA entity domains - see
  `infer_device_class()` in `api-gateway/app/capabilities.py`. `remote` = battery-powered wall
  switch / rotary remote (e.g. Namron 4512793, 4512798): no controllable entity, its buttons are
  events, not state. It has no `onoff` and must not be counted as a switchable "switch".
- `capabilities` / `capabilities_obj` - a flat list of capability ids plus a map from id to a
  normalized capability object. This is what drives which controls/sensor rows the app actually
  renders, independent of `class`.

A third field, `platform`, rides alongside these two: the HA integration a device's entities
belong to (`mqtt`, `zha`, `zwave_js`, ...) - `null` if the device has no entities at all. Shown
on the app's device settings screen as the device's "protocol"; not part of the capability
model proper (no per-capability meaning), just a convenience lift of `entity.platform` from the
device's first entity (entities on one device always share an integration in practice).

Capability object shape:

```json
{
  "id": "dim",
  "value": 0.71,
  "type": "number",
  "getable": true,
  "setable": true,
  "title": "Lysstyrke",
  "unit": null,
  "min": 0,
  "max": 1,
  "step": 0.01,
  "decimals": 2,
  "ui_component": "slider"
}
```

Values are normalized so the app never has to know HA's internal scales: `dim`/`light_hue`/
`light_saturation`/position values are `0..1` (not HA's `0..255` or `0..100`), and
`light_temperature` is raw **Kelvin** (`min`/`max` typically `2000..6500`), not mireds - the
gateway converts in both directions.

Example device payload with the capability fields alongside the legacy ones:

```json
{
  "id": "dev_123",
  "name": "Stue lampe",
  "device_type": "light",
  "class": "light",
  "state": "on",
  "brightness": 180,
  "capabilities": ["dim", "light_temperature", "onoff"],
  "capabilities_obj": {
    "onoff": { "id": "onoff", "value": true, "type": "boolean", "getable": true, "setable": true, "title": "På/av", "ui_component": "toggle" },
    "dim": { "id": "dim", "value": 0.71, "type": "number", "getable": true, "setable": true, "title": "Lysstyrke", "min": 0, "max": 1, "step": 0.01, "decimals": 2, "ui_component": "slider" },
    "light_temperature": { "id": "light_temperature", "value": 2700, "type": "number", "getable": true, "setable": true, "title": "Fargetemperatur", "unit": "K", "min": 2000, "max": 6500, "ui_component": "slider" }
  }
}
```

The current capability vocabulary (lights, climate, covers, locks, fans, the standard
measure/meter/alarm sensor set) is implemented in `api-gateway/app/capabilities.py`. Extend
`build_capabilities()`/`_TITLES` there when a new device type needs a capability id that doesn't
exist yet, rather than inventing a one-off top-level field like the legacy fields above did.

**`thermostat_action` (what the thermostat is doing right now).** Read-only enum on `climate`
devices: `heating`, `cooling`, `idle` or `off`, from HA's `hvac_action` (for the Namron thermostat
that is the relay state, 0x0029). Use it for "heating now" status in the UI instead of comparing
`measure_temperature` with `target_temperature`. Only present when the integration reports it -
fall back to the comparison when it is missing. Also usable as an automation trigger/condition.

**`regulator_level` (thermostat in power-regulator mode).** The Namron thermostat
(4512795/4512796) can run as a *power regulator* ("Effektregulator", the `namron_control_mode`
setting): a fixed duty cycle in % of a period, no sensor, so `target_temperature` is ignored by
the device. While - and only while - the device is in that mode, the gateway adds a
`regulator_level` capability (`type: number`, `unit: "%"`, `min` 10, `max` 100, `step` 10,
backed by the quirk's `regulator_percentage` number entity). Its presence is the signal for the
app to show a %-picker instead of the temperature picker; `target_temperature` stays in the
list so the device is still classified as a thermostat. Writes snap to `step`. If the level
entity is disabled in HA, `value` is `null` and `setable` is `false` (writes return `400`).

**`thermostat_preset` (thermostat work mode).** The thermostat's own setpoint profile
(Namron: `Manuell`, `Hjem`, `Borte`, `Natt`, `Ferie` - the quirk's `work_mode` select).
`type: enum`, `options: [{id, title}]` with the device's own option ids; write one of the ids.
The app shows it as a quick mode picker on the thermostat tile and device page, and hides it
while `regulator_level` is present (setpoint profiles do nothing in power-regulator mode).

### `PUT /systems/{systemId}/devices/{deviceId}/capabilities/{capabilityId}`

Writes a single capability value. This is the preferred write path for the app - it replaces
`/services/call` with its raw HA `domain`/`service`/`service_data` shape, so the app never needs
to know which HA service a given control maps to.

Request body:

```json
{ "value": 0.7 }
```

`value` can be `boolean | number | string` depending on the capability's `type`. The gateway
resolves the underlying HA service call internally (`resolve_capability_command()` in
`capabilities.py`), executes it, re-reads the device from HA, and returns the **updated**
capability object (same shape as in `capabilities_obj`) - not an optimistic guess, since HA
service calls are fire-and-forget.

Errors:
- `404` if the device or the capability id doesn't exist on that device
- `400` if the capability exists but is read-only (`setable: false`), or the value can't be
  translated into a command
- `502` if the underlying HA call fails

A device's `capabilities` also decides whether it can be "identified" from the app (a
magnifying-glass action next to a device's settings, blinking/beeping the physical unit) -
there is no separate identify endpoint. If `capabilities` includes `"button"`, write `true`
to it via this same endpoint (`PUT .../capabilities/button`) to trigger it; devices without a
`button` capability don't support this and the app should hide the action rather than call it.

A device's `button` capability also covers HA's identify button when the integration marks it
`diagnostic` (ZHA does) - it is recognised by `device_class: identify`.

Likewise, `measure_battery`, `alarm_tamper` and `alarm_battery` are capabilities even though ZHA
marks the underlying entities `diagnostic` - for a battery-powered sensor they are part of what
the device reports, and automations can trigger on them. They never change the device's `class`.
The battery entity still also appears under `settings` as read-only diagnostics (unchanged).

Motion sensors with the Namron quirk (4512763) also have `last_motion`: the time of the last
detection, updated on *every* detection - also while `alarm_motion` is already `true`, so it is
not the same as when `alarm_motion` last changed. `null` until the first detection.

```json
"last_motion": { "id": "last_motion", "value": "2026-12-02T09:15:30+00:00", "type": "timestamp",
                 "getable": true, "setable": false, "title": "Siste bevegelse", "unit": null,
                 "ui_component": "sensor" }
```

`value` is ISO 8601 in UTC. Show it relative to now («for 12 s siden», «for 4 min siden») and
tick it on the client - the value itself only changes on a new detection. Not usable as an
automation target. Not listed under `settings`.

### Device settings (`settings`)

Every device in `GET /systems/{systemId}/devices[/{deviceId}]` carries a `settings` array: the
device's own configuration options and diagnostics, as opposed to `capabilities` which describe
what the device *does*. They come from HA's `entity_category`: `config` entities are settings,
`diagnostic` entities are read-only device info. For Namron's own Zigbee devices these are the
entities the ZHA quirks mark `EntityType.CONFIG`/`DIAGNOSTIC` (`zha_quirks/quirks/`), so titles,
ranges and options come from the quirk and a new quirk's settings appear in the app without an
app change. Not included: disabled/hidden entities, the identify button (see `button` above) and
`update` entities (firmware belongs to the OTA flow).

```json
{
  "id": "hysteresis",
  "title": "Hysterese",
  "category": "config",
  "type": "number",
  "value": 1.5,
  "unit": "°C",
  "min": 0.5,
  "max": 5,
  "step": 0.5,
  "setable": true,
  "available": true,
  "ui_component": "stepper",
  "hint": null
}
```

| Field | Meaning |
|---|---|
| `id` | Stable per device: the quirk's `translation_key`, or a slug of the entity name. Never an HA entity id. |
| `title` | Display name (from the quirk; Norwegian today regardless of app locale). |
| `category` | `config` (user-changeable) or `diagnostic` (read-only). |
| `type` / `ui_component` | `boolean`/`toggle`, `number`/`stepper`, `enum`/`picker` (+ `options: [{id, title}]`), `action`/`button` (no value), or read-only `boolean`/`number`/`string` with `ui_component: "sensor"`. |
| `setable` | `true` only for `config` switches, numbers, selects and buttons. |
| `available` | `false` when the device isn't reporting - render disabled; `value` is then `null`. |
| `hint` | Optional explanation (string, may contain `\n`) or `null`. When set, show an info icon next to the title that opens it. Norwegian today, like `title`. |
| `pending` | `true` while a written value is queued for a sleeping device and not yet delivered (see below). `value` already shows the new value. Always `false` for devices without a write queue. |

Order: `config` first, then `diagnostic`, each alphabetical by `title`.

**Sleeping battery devices (`wake_hint`).** The device object also carries `wake_hint` (string,
may contain `\n`, or `null`). It is set for battery remotes that sleep between button presses
(Namron 4512793/94, 4512798). For these, a `PUT .../settings/...` returns `200` right away with
the new value, but the write is queued in the ZHA quirk and only reaches the device the next
time it wakes (any button press). After a successful change on a device with `wake_hint`, show
the text in a dialog so the user knows how to wake it. Norwegian today, like `title`.

Delivery status for such devices:
- While queued, the setting has `pending: true` - show it as "waiting for the device" on the row.
  It flips to `false` on the next poll after the device wakes and accepts the value. The queue
  survives a hub restart.
- If the device rejects a value, the setting goes back to the device's previous value
  (`pending: false`) and the device object carries `sync_error` (string, Norwegian, e.g.
  `"Steg lysstyrke opp ble avvist av enheten (INVALID_VALUE)"`). Show it as an error on the
  settings screen. It is cleared by the next change to that device. `sync_error` is `null`
  otherwise, and for all devices without a write queue.
- There is no push when this happens with the app closed - the status is correct the next time
  the device is fetched.

### `PUT /systems/{systemId}/devices/{deviceId}/settings/{settingId}`

Changes one setting. Body `{ "value": ... }` - `boolean` for toggles, number for steppers, an
option `id` for pickers, `null`/omitted for actions. The gateway validates against the setting's
`type`, `min`/`max` and `options` before calling HA, then re-reads the device and returns the
**updated** setting object.

Errors:
- `404` if the device or setting id doesn't exist on that device
- `400` if the setting is read-only, unavailable, or the value is invalid (the `detail` message
  says why and is safe to show the user)
- `502` if the underlying HA call fails

### `PATCH /systems/{systemId}/devices/{deviceId}`

Renames a device, moves it to another room, and/or overrides its icon - the device-level
counterpart to `PATCH .../rooms/{roomId}`. Send only the fields you want to change.

```json
{ "name": "Stuelampe", "area_id": "stue", "icon": "mdi:floor-lamp" }
```

- `name` -> written straight through to HA's own DeviceRegistry (`name_by_user`). `400` if
  empty/whitespace-only.
- `area_id` -> written straight through to HA's DeviceRegistry too. `null` clears the
  device's room assignment. `404` if a non-null value doesn't match an existing room.
- `icon` -> the one field HA's DeviceRegistry has no equivalent for at all, so this is the
  gateway's own state (`system_device_icons` - same "gateway only adds what HA is missing"
  shape as the room-order overlay under "Floors and rooms"). `null` clears the override.

Returns the updated device (same shape as `GET .../devices/{deviceId}`, including the merged
`icon` field). `404` if the device doesn't exist.

### `DELETE /systems/{systemId}/devices/{deviceId}`

Attempts to remove a device from Home Assistant entirely, via
`config/device_registry/remove_config_entry` - the same WebSocket command HA's own frontend
calls (once per config entry the device belongs to) when a user clicks "Delete device" there.
Not every device can be removed this way:

- `400` if the device has no config entries at all (nothing for the gateway to unlink), or if
  HA's owning integration refuses every unlink attempt (some integrations don't support
  device removal) - the device is left untouched in either case, never partially modified.
- `404` if the device doesn't exist.
- `200` with `{"deleted": true}` on success. Any icon override for the device is cleared too.

**Zigbee devices** (`platform: "zha"`) are removed through ZHA itself (`zha.remove`), because ZHA
doesn't support HA's generic config-entry removal. The device is sent a Zigbee Leave, removed from
the coordinator, and disappears from HA's DeviceRegistry; the endpoint waits (up to ~10 s) until it
is gone before answering. A sleeping battery device may miss the Leave - it is still removed, but
must be factory reset before it can be paired again (worth saying in the app's confirm dialog).
Additional errors for Zigbee devices: `400` for the Zigbee coordinator itself (can't be deleted),
`504` if ZHA accepted the removal but the device is still registered after the wait (refresh the
device list shortly after).

The app is expected to attempt the delete and surface the `400` message (which repeats HA's
own error) rather than trying to predict deletability up front - HA doesn't expose a
"can this be deleted" flag to check first.

### Adding Zigbee devices (pairing)

`POST/GET/DELETE /systems/{systemId}/zigbee/pairing` - the app's "Add device" flow for Zigbee.
The gateway uses ZHA's own pairing mechanism (`zha/devices/permit`, the same call HA's frontend
uses) and turns ZHA's join/interview events into one pollable pairing session. There is one
session per gateway (one coordinator, the join window is network-wide), held in memory only.

Requires owner, `admin` role, or the `devices:manage` permission (`403` otherwise) - opening the
network for join is not something a child/guest account should be able to do.

**`POST`** - opens the network for join. Body is optional:
`{"duration_seconds": 120}` (1-254, default 120). Idempotent while the window is open (returns
the running session). Errors: `503` if Zigbee (ZHA) isn't set up on the system, `504` if the
coordinator doesn't respond within 10 s, `502` if HA is unreachable.

**`GET`** - current (or last) session; `404` if none has been started since the gateway
started. Poll every 1-2 s while the pairing screen is open.

**`DELETE`** - stops the session and closes the join window on the radio immediately. Safe to
call without a session (returns `{"state": "idle", "devices": []}`). Call it when the user
leaves the pairing screen - otherwise the window stays open until `duration_seconds` runs out.

Session shape (all three endpoints):

```json
{
  "id": "5f0c...",
  "state": "open",
  "started_at": "2026-12-02T10:00:00+00:00",
  "permit_expires_at": "2026-12-02T10:02:00+00:00",
  "remaining_seconds": 87,
  "error": null,
  "devices": [
    {
      "ieee": "a4:c1:38:00:00:00:00:01",
      "manufacturer": "NamronAS",
      "model": "Simplify Smart puck dimmer",
      "status": "ready",
      "device_id": "9b1e...",
      "already_known": false,
      "device": { "id": "9b1e...", "name": "...", "capabilities_obj": {}, "...": "same as GET .../devices/{deviceId}" }
    }
  ]
}
```

`state`:

| Value | Meaning |
|---|---|
| `opening` | Waiting for the coordinator to confirm (only seen briefly) |
| `open` | Network accepts new devices - show countdown from `remaining_seconds` |
| `finishing` | Join window has closed, but at least one device is still being interviewed. The gateway keeps listening up to 90 s after the last progress |
| `closed` | Done (window expired, all devices finished, or stopped via `DELETE`) |
| `failed` | Lost connection to HA, or the start failed - see `error`. `POST` again to retry |

Device `status` only moves forward: `joined` (in the network, model unknown yet) → `identified`
(manufacturer/model read) → `ready` (HA has created the device and its entities). `device_id`
and `device` are set only at `ready`; `device` is the same app-facing payload as
`GET .../devices/{deviceId}` (or `null` if HA couldn't be queried - fetch it later). From
`ready`, the app can go straight to name/room/icon via `PATCH .../devices/{deviceId}`.

`already_known: true` means the device already existed before the session started (a re-join
or a reset device being added back) - the app should not present it as new. A device stuck at
`joined`/`identified` when the session reaches `closed` didn't finish its interview: typically a
sleepy battery device - ask the user to wake it (press a button) or reset and try again.

Not supported yet: install codes / Zigbee 3.0 QR codes, and pairing through a specific router.

### Repair and replace Zigbee devices

Two maintenance actions for any Zigbee device (`platform: "zha"`). Both open the network the same
way as pairing and return the pairing session (same shape as `GET .../zigbee/pairing`) with an
extra `purpose` object. The app follows progress by polling `GET .../zigbee/pairing`; leaving the
screen should `DELETE .../zigbee/pairing` as usual. Both require `devices:manage`.

**Repair** - `POST /systems/{systemId}/devices/{deviceId}/repair` (body optional:
`{"duration_seconds": 120}`). The same physical device is reset and paired again (factory reset,
fell out of the network). HA keeps the device, its entities and history because the IEEE address
is unchanged, and reconfigures reporting by itself. What the device forgot is restored by the
gateway: Zigbee group memberships (switch channels, device groups) and - for switches - the
switch's own bindings (written again, forced; a sleeping switch confirms on next button press).

**Replace** - `POST /systems/{systemId}/devices/{deviceId}/replace`:

| Body | Behaviour |
|---|---|
| `{}` or `{"duration_seconds": 120}` | Opens the network. The first *new* device that finishes pairing takes the old device's place. If the old device itself comes back, it is treated as a repair |
| `{"new_device_id": "..."}` | Replaces right away with a device that is already paired (e.g. after repair found a different device). Response is the report below, not a session |

What the new device takes over:

- **Name and room** (copied in HA's device registry).
- **History / insights**: the new device's entities get the old entity ids. HA's recorder keeps
  writing to the old history, so charts and energy statistics continue without a gap. The new
  device gets a new `device_id`, so insight log ids (`<device_id>:<capability>`) change.
- **Links**: every Zigbee group the old device was in (switch channels and device groups); if it
  was a switch, the new switch gets the same channel groups and is bound to them.
- **Automations**: every `device_id` reference in automation definitions is moved to the new
  device and the automations are compiled again.
- **Gateway data**: icon override, home favorites (all users), switch channel targets.

The old device is removed from the Zigbee network and HA first; if that fails, nothing has been
changed. Requirements: both are Zigbee devices of the same kind (`device_type`), and a
replacement switch must have at least the channels the old one had bindings on. A different
model is allowed (`warnings`); entities that have no counterpart are listed in
`entities_unmatched`.

`purpose` in the session:

```json
{
  "type": "replace",
  "device_id": "<device being repaired/replaced>",
  "status": "done",
  "new_device_id": "<device that showed up>",
  "result": "replace",
  "error": null,
  "report": {
    "old_device_id": "...", "new_device_id": "...",
    "entities_moved": 4, "entities_unmatched": [],
    "groups_restored": 2, "groups_failed": [],
    "switch_channels_moved": 1, "automations_updated": 1, "automations_failed": [],
    "favorites_updated": 1, "warnings": []
  }
}
```

| `status` | Meaning |
|---|---|
| `waiting` | Waiting for the device to pair. If the session reaches `closed` while still `waiting`, nothing showed up - offer to try again |
| `working` | The device is back; the gateway is restoring/moving things |
| `done` | Finished. `result`: `repair` or `replace` (replace: the old `device_id` no longer exists - navigate away from it). `report` as above; repair reports `groups_restored`, `groups_failed`, `bindings_requeued` |
| `failed` | `error` says why (e.g. different kind of device). The new device stays paired as a normal device |
| `different_device` | Repair only: a new, different device joined instead. Offer "Replace with this one" → `POST .../replace` with `new_device_id` |

The network is closed as soon as the purpose is done or failed. Errors on the `POST` calls:
`400` not a Zigbee device / incompatible replacement, `404` unknown device, `409` the new switch
already has bindings of its own.

### Switch bindings (direct control without the hub)

A battery switch channel (or the rotary remote's knob) can control lights, relays and plugs
**directly over Zigbee** - it keeps working when the gateway is down. Devices with
`supports_binding: true` (device object) have this. See `api-gateway/app/switch_bindings.py`.

How it works (relevant for the UI):

- Each channel is bound *in the switch* to its own system-generated Zigbee group. What the channel
  controls is only that group's members, stored in the target devices (mains powered, always
  awake). **The switch only has to be woken the first time a channel is bound** - changing
  devices afterwards is instant.
- Right after pairing the gateway binds all channels to empty groups while the switch is still
  awake. Then `switch_ready: true` and the app can skip the wake animation entirely.
- On a light, the switch controls on/off and dimming; the rotary remote also controls colour
  temperature. On a relay/plug, on/off. The gateway binds what the switch supports; targets
  ignore what they can't do (`features` on candidates shows what will work).

Requires owner, `admin` role, or `devices:manage` for writes (same as pairing).

#### `GET /systems/{systemId}/devices/{deviceId}/bindings`

```json
{
  "device_id": "6820...",
  "kind": "switch",
  "channels": [
    {
      "channel": 1,
      "target": {"type": "devices", "device_ids": ["116a..."]},
      "device_ids": ["116a..."],
      "status": "bound",
      "error": null,
      "failed_device_ids": []
    },
    {"channel": 2, "target": null, "device_ids": [], "status": "unbound", "error": null, "failed_device_ids": []}
  ],
  "switch_ready": true,
  "awaiting_wake": false
}
```

- `kind`: `switch` (rocker channels; draw one rocker per channel - channel N = top/bottom button
  pair N) or `rotary` (one channel, the knob).
- `channels`: one per active channel. The wireless switch reports 1, 2 or 3 depending on the
  selector on the back (read from its Zigbee endpoints).
- `target`: what the user chose - `{"type": "devices", "device_ids": [...]}`,
  `{"type": "group", "group_id": "4099"}` (follows a device group), or `null`.
- `device_ids`: what the channel actually controls right now (confirmed group members).
- `status`:

| Value | UI |
|---|---|
| `unbound` | Pencil icon - nothing bound |
| `pending` | Wake animation: "Press a button on the switch three times to wake it". Poll this endpoint every 2 s until it changes |
| `bound` | Green check |
| `error` | Error icon + `error`. Either the switch rejected the binding (binding table full etc.) or some targets in `failed_device_ids` didn't accept group membership (offline?) - offer "try again" (`PUT` again) |

- `switch_ready`: every channel is bound to its group in the switch - a `PUT` will come back
  `bound` without waking.
- `awaiting_wake`: at least one channel is `pending`.

`400` if the device doesn't support direct binding, `503` if Zigbee isn't set up.

#### `GET /systems/{systemId}/devices/{deviceId}/bindings/candidates`

Devices (lights, relays, plugs on Zigbee that support groups) and device groups the switch can
be bound to:

```json
{
  "devices": [
    {"device_id": "116a...", "name": "Stue tak", "area_id": "stue", "device_type": "light", "features": ["on_off", "level"]},
    {"device_id": "ee5f...", "name": "Kjøkken", "area_id": null, "device_type": "switch", "features": ["on_off"]}
  ],
  "groups": [ "... same shape as GET /systems/{systemId}/device-groups, only kind: user ..." ]
}
```

`features`: `on_off`, `level` (dimming), `color_temp` (only the rotary remote uses it).

#### `PUT /systems/{systemId}/devices/{deviceId}/bindings/{channel}`

Body - exactly one of:

```json
{"device_ids": ["116a...", "ee5f..."]}
```
```json
{"group_id": "4099"}
```

Returns the whole switch (same shape as `GET .../bindings`). If the channel comes back
`pending`, show the wake animation and poll `GET .../bindings`. If it comes back `bound`, the
switch was already prepared - no wake needed. `400` for targets a switch can't control
(thermostats, the switch itself, non-Zigbee devices), `404` for an unknown channel/group.

With `group_id`, the channel follows the group: when the group's members change via
`PATCH .../device-groups/{groupId}`, the channel is updated too (no wake needed).

#### `DELETE /systems/{systemId}/devices/{deviceId}/bindings/{channel}`

The channel no longer controls anything. No wake needed. Returns the whole switch.

### Device groups

`GET/POST /systems/{systemId}/device-groups`, `PATCH/DELETE .../device-groups/{groupId}`.
Device groups are Zigbee groups (owned by ZHA); members store the group themselves, so a switch
bound to a group works without the hub.

```json
{
  "id": "4099",
  "name": "Stue",
  "kind": "user",
  "device_ids": ["116a...", "ee5f..."],
  "source": null,
  "used_by": [{"device_id": "6820...", "channel": 1}]
}
```

- `kind: user` - created by the user. Editable.
- `kind: system` - one per switch channel, generated by the gateway (`name` like
  "Bryter gang – kanal 2", `source: {"device_id", "channel"}`). Read-only (`400` on
  `PATCH`/`DELETE`) - they are managed from the switch. Show them in a separate
  "System-generated" section under device groups, and hide those with no `device_ids`.
- `used_by`: switch channels that follow this group.

**`POST`** `{"name": "Stue", "device_ids": [...]}` → `201` with the group.
**`PATCH`** `{"name"?: "...", "device_ids"?: [...]}` → the group. Switch channels following the
group are updated.
**`DELETE`** → `{"deleted": true}`; `409` while a switch channel follows the group.

Same write permissions as bindings. Only lights/relays/plugs can be members (`400` otherwise).

### Writing values back to Home Assistant (legacy path)

The app should write via the gateway service endpoint, not directly to Home Assistant. The service call should use the entity ID from the selected device’s attached entities.

Light: turn on and set brightness

```http
POST /services/call
Authorization: Bearer <token>
Content-Type: application/json
```

```json
{
  "domain": "light",
  "service": "turn_on",
  "service_data": {
    "entity_id": "light.stue_lamp",
    "brightness": 180
  }
}
```

Equivalent percentage form:

```json
{
  "domain": "light",
  "service": "turn_on",
  "service_data": {
    "entity_id": "light.stue_lamp",
    "brightness_pct": 70
  }
}
```

Light: turn off

```json
{
  "domain": "light",
  "service": "turn_off",
  "service_data": {
    "entity_id": "light.stue_lamp"
  }
}
```

Climate: set target temperature

```json
{
  "domain": "climate",
  "service": "set_temperature",
  "service_data": {
    "entity_id": "climate.varelse",
    "temperature": 22.5
  }
}
```

Important rule for the app:
- prefer the capability model above for new screens: read `device.capabilities_obj`, write via
  `PUT .../capabilities/{capabilityId}`
- this raw `/services/call` path still works and is documented here for existing callers, but
  requires the app to know HA's domain/service vocabulary directly - avoid it in new code
- do not assume a single shared shape across device types

### `GET /states`
### `POST /services/call`
### `GET /cloud-connector/ping`
### `GET /health`

`/areas`, `/devices`, `/states`, and `/services/call` proxy through to Home Assistant or related gateway plumbing.

The system-scoped app routes should be preferred for new app features because they match the Homey-style resource layout better and make future per-system isolation easier.

`/health` is the unauthenticated health check.

`/cloud-connector/ping` is a diagnostic endpoint for the CloudConnector stub.

## Notes

- Weather is documented separately in [weather_api.md](weather_api.md).
- The app should prefer the app-oriented endpoints above instead of calling HA directly.
- All endpoints except `/health`, `/auth/token`, `/auth/token/pin`, `/auth/token/account`,
  `/auth/refresh`, `/auth/logout`, `/accounts/setup-status`,
  `/accounts/profiles`, and `/accounts/setup` require a valid JWT Bearer token - see "Accounts"
  above for why the last three are deliberately unauthenticated (self-gating/minimal, not open
  data).

### Room setup guide (first run)

Backs the app's first-run guide where the user picks rooms (from a list of common room types,
several of each if wanted), optionally adds floors, and places rooms on floors. Whether the
guide has been completed is gateway-owned (`system_room_setup`), because it can't be derived
from HA: HA's own onboarding creates default areas (Stue/Kjøkken/Soverom), so "no rooms" is not
a reliable first-run signal.

#### `GET /systems/{systemId}/room-setup`

Response: `{ "completed": false, "completed_at": null }`. The app shows the guide while
`completed` is `false`.

#### `POST /systems/{systemId}/room-setup/skip`

Marks the guide as completed without changing floors/rooms. Response: `RoomSetupStatus`.

#### `PUT /systems/{systemId}/room-setup`

Makes HA's FloorRegistry/AreaRegistry match the submitted **complete desired state**, then marks
the guide completed. List order becomes display order (floor `level`, `system_room_order`).
Existing floors/rooms are kept by sending their `id`; those left out are **deleted**.

```json
{
  "floors": [
    { "ref": "1_etg", "id": "1_etg", "name": "1. etasje", "icon": "mdi:home" },
    { "ref": "new-1", "id": null, "name": "2. etasje", "icon": "mdi:stairs-up" }
  ],
  "rooms": [
    { "id": "stue", "name": "Stue", "icon": "mdi:sofa", "floor_ref": "1_etg" },
    { "id": null, "name": "Soverom 2", "icon": "mdi:bed", "floor_ref": "new-1" },
    { "id": null, "name": "Garasje", "icon": "mdi:garage", "floor_ref": null }
  ]
}
```

`floor_ref` points at a floor's `ref` in the same request (new floors have no id yet);
`null` = no floor. Response: `200`, `{ "floors": SystemFloor[], "rooms": SystemRoom[],
"completed_at": "..." }`.

Everything is validated before anything is changed. Execution order: delete rooms left out
(frees names, since HA requires unique area names) → create/update floors → create/update
rooms → delete floors left out → store room order. HA has no transactions: if HA rejects a
call midway, part of the change may already be applied (`502`); the request is safe to retry
with the same body.

Errors:
- `400` empty or duplicate (case-insensitive) floor/room names, duplicate `ref`/room `id`,
  unknown `floor_ref`
- `404` a floor/room `id` that doesn't exist
- `502` HA rejected a registry call midway

## Change log

- 2026-12-04: Login now also returns a `refresh_token` (sliding expiry, default 30 days of
  inactivity), with new `POST /auth/refresh` and `POST /auth/logout`, and
  `POST /auth/token/account` for password login from the profile picker - see "Authentication".
- 2026-12-02: Added repair and replace for Zigbee devices
  (`POST .../devices/{deviceId}/repair`, `POST .../devices/{deviceId}/replace`) and `purpose` on
  the pairing session - see "Repair and replace Zigbee devices". Pairing now always re-sends a
  switch's bindings (a switch paired again after a factory reset had lost them).
- 2026-12-02: Added switch bindings (`GET/PUT/DELETE .../devices/{deviceId}/bindings[/{channel}]`,
  `GET .../bindings/candidates`) and device groups (`/systems/{systemId}/device-groups`), and
  `supports_binding` on the device object - see "Switch bindings" and "Device groups".
- 2026-12-02: `DELETE /systems/{systemId}/devices/{deviceId}` now removes Zigbee devices through
  ZHA (`zha.remove`) - previously it always returned `400` for them, since ZHA doesn't support
  HA's generic device removal.
- 2026-12-02: Added the read-only `thermostat_action` capability (`heating`/`cooling`/`idle`/`off`).
- 2026-12-02: Added Zigbee pairing (`POST/GET/DELETE /systems/{systemId}/zigbee/pairing`) - see
  "Adding Zigbee devices (pairing)". Requires owner/admin or the new `devices:manage` permission.
- 2026-12-02: Added `class: remote` (battery wall switches / rotary remotes, previously `sensor`)
  and the optional `hint` field on device settings. Added `wake_hint` on the device object
  (sleeping battery remotes: setting writes are queued until the device wakes), `pending` on
  settings and `sync_error` on the device (delivery status for that queue).
- 2026-12-01: Added `settings` to the app-facing device payload and
  `PUT /systems/{systemId}/devices/{deviceId}/settings/{settingId}` - see "Device settings". Device
  type/capabilities now ignore `config`/`diagnostic` entities (a Namron thermostat with many config
  switches was classified as a switch); the identify button is still found via `device_class: identify`.
- 2026-11-30: Rooms can be created without a floor (`floor_id` optional on
  `POST .../rooms`). Added the first-run room setup guide endpoints
  (`GET/PUT /systems/{systemId}/room-setup`, `POST .../room-setup/skip`) - see "Room setup
  guide (first run)".
- 2026-08-27: Added `PATCH/DELETE /systems/{systemId}/devices/{deviceId}` for the app's new
  device settings screen. Name/room follow the "Prefer native HA functionality" principle
  (written to HA's DeviceRegistry via `ha_client.update_device`); icon is gateway-owned
  (`system_device_icons`) since HA's DeviceRegistry has no icon field at all. Delete proxies
  HA's own per-config-entry device removal (`config/device_registry/remove_config_entry`) and
  is best-effort - not every device/integration supports it. "Identify" needed no new
  endpoint - it reuses the existing generic `button` capability
  (`PUT .../capabilities/button`) when a device happens to expose one. See "Capability-based
  device model" above.
- 2026-08-21: Local accounts extended with a 4-tier role model (`admin`/`user`/`child`/`guest`,
  decoupled from `credential_type`), `is_owner` (replaces the old `role=="owner"` check),
  `is_active` (deactivation), avatar upload, and self-service "Min konto" endpoints
  (`GET/PATCH /accounts/me`, password/PIN change, self-delete) plus admin actions
  (`.../active`, `.../permissions`, `.../transfer-ownership`) - see "Accounts" above.
- 2026-08-21: Added local accounts (`app/accounts.py`) - `POST /accounts/setup` (owner,
  password), `POST /accounts` (member, PIN), `GET /accounts`, `DELETE /accounts/{accountId}`,
  `POST /auth/token/pin`, plus unauthenticated `GET /accounts/setup-status` and
  `GET /accounts/profiles` for onboarding/profile-picker. Gateway owns accounts/access fully
  (not HA, not cloud) - see the "Accounts" section above and
  `docs/api/user-accounts-and-connectivity-proposal.md` in the app repo. Phase 1: local-only:
  per-room/device permission enforcement on existing routes is still open.
- 2026-08-21: Added floors and rooms (`GET/POST/PATCH/DELETE /systems/{systemId}/floors[/{floorId}]`,
  `PUT .../floors/order`, and the equivalent `.../rooms[/{roomId}]` + `.../rooms/order` routes),
  backing the app's Settings > Rooms screen. Corrected same-day from an initial gateway-owned
  design to proxy HA's own FloorRegistry/AreaRegistry directly (`ha_client.py`) - reuses HA's
  `level` field for floor order; the gateway only stores a thin room-order overlay
  (`system_room_order`) since HA has no equivalent field for rooms. See the "Floors and rooms"
  section above, and "Prefer native HA functionality" in the app repo's `copilot-instructions.md`
  for why.
- 2026-08-21: Modes are now backed by a real source of truth instead of being fully mocked.
  Added `POST/PATCH/DELETE /systems/{systemId}/modes[/{modeId}]` and
  `PUT /systems/{systemId}/modes/order` for full mode CRUD/reordering (gateway-owned), and wired
  `GET .../modes` / `PUT .../mode` to HA's new `input_select.simplify_mode` helper
  (`config/packages/simplify_mode.yaml`) for active-state, so HA automations can trigger on mode
  changes. See the "Modes" section above for the full split-ownership rationale.
- 2026-08-20: Added the capability-based device model (`class`, `capabilities`,
  `capabilities_obj`) and `PUT /systems/{systemId}/devices/{deviceId}/capabilities/{capabilityId}`
  as the preferred read/write path, additive alongside the existing per-`device_type` fields and
  `/services/call`. See `capability-model-proposal.md` in the app repo for the design rationale.
- 2026-08-12: Added the app-facing API overview for auth, systems, modes, dashboard, favorites, and automations.
