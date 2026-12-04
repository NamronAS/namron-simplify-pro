"""
Lokal SQLite-basert state store for app-orienterte gateway-endepunkter.

Maal: flytte bruker/system-state ut av in-memory slik at data overlever restart.
"""

import json
import os
import sqlite3
import threading
import uuid
from datetime import UTC, datetime, timedelta


class GatewayStateStore:
    def __init__(self, db_path: str | None = None) -> None:
        self._db_path = db_path or os.environ.get("GATEWAY_DB_PATH", "/app/data/gateway.db")
        self._lock = threading.Lock()
        db_dir = os.path.dirname(self._db_path)
        if db_dir:
            os.makedirs(db_dir, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS user_active_system (
                  user_id TEXT PRIMARY KEY,
                  system_id TEXT NOT NULL,
                  updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS systems (
                  id TEXT PRIMARY KEY,
                  name TEXT NOT NULL,
                  icon TEXT,
                  location_label TEXT,
                  latitude REAL,
                  longitude REAL,
                  is_default INTEGER NOT NULL DEFAULT 0,
                  permissions TEXT NOT NULL DEFAULT '[]',
                  created_at TEXT NOT NULL,
                  updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS system_active_mode (
                  system_id TEXT PRIMARY KEY,
                  mode_id TEXT NOT NULL,
                  updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS system_modes (
                  system_id TEXT NOT NULL,
                  mode_id TEXT NOT NULL,
                  name TEXT NOT NULL,
                  icon TEXT,
                  is_user_defined INTEGER NOT NULL,
                  sort_order INTEGER NOT NULL,
                  created_at TEXT NOT NULL,
                  updated_at TEXT NOT NULL,
                  PRIMARY KEY (system_id, mode_id)
                );

                CREATE INDEX IF NOT EXISTS idx_system_modes_system_id ON system_modes(system_id);

                -- Rom (HA AreaRegistry) og etasjer (HA FloorRegistry) eies av HA selv, ikke av
                -- gatewayen - se `ha_client.py` sine `create_area`/`create_floor`/... og
                -- docs/api/app_api.md#floors-and-rooms. Etasje-rekkefølge gjenbruker HA sitt
                -- eget `level`-felt (samme betydning som HA sin egen frontend bruker det til).
                -- HA har derimot ingen tilsvarende manuell rekkefølge for rom innenfor en
                -- etasje, så `system_room_order` under er det ENESTE gatewayen selv lagrer for
                -- rom - kun rekkefølgen, ikke navn/ikon/etasje-tilhørighet.
                CREATE TABLE IF NOT EXISTS system_room_order (
                  system_id TEXT PRIMARY KEY,
                  room_ids_ordered TEXT NOT NULL,
                  updated_at TEXT NOT NULL
                );

                -- Om rom-oppsettsguiden (første oppstart) er fullført/hoppet over. Kan ikke
                -- utledes fra HA: HA oppretter selv standardrom (Stue/Kjøkken/Soverom) ved sin
                -- egen onboarding, så "ingen rom" er ikke et pålitelig tegn på første oppstart.
                CREATE TABLE IF NOT EXISTS system_room_setup (
                  system_id TEXT PRIMARY KEY,
                  completed_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS user_home_favorites (
                  user_id TEXT PRIMARY KEY,
                  room_ids_ordered TEXT NOT NULL,
                  device_ids_ordered TEXT NOT NULL,
                  updated_at TEXT NOT NULL
                );

                -- Devices (HA DeviceRegistry) are owned by HA itself, same as rooms/floors -
                -- name (`name_by_user`) and room (`area_id`) are written straight through to
                -- HA (see `ha_client.update_device`). The one thing HA's DeviceRegistry has no
                -- field for at all is a per-device icon override, so - same "gateway only adds
                -- what HA is missing" shape as `system_room_order` above - this table is the
                -- ENTIRE gateway-owned device state: just the icon, nothing else.
                CREATE TABLE IF NOT EXISTS system_device_icons (
                  system_id TEXT NOT NULL,
                  device_id TEXT NOT NULL,
                  icon TEXT NOT NULL,
                  updated_at TEXT NOT NULL,
                  PRIMARY KEY (system_id, device_id)
                );

                -- Enhetsgrupper er Zigbee-grupper som eies av ZHA (medlemmer lagres i selve
                -- enhetene). ZHA kan ikke gi en gruppe nytt navn, så visningsnavnet ligger her.
                -- Gruppe uten rad her vises med ZHA sitt navn. Se switch_bindings.py.
                CREATE TABLE IF NOT EXISTS device_groups (
                  system_id TEXT NOT NULL,
                  group_id INTEGER NOT NULL,
                  name TEXT NOT NULL,
                  updated_at TEXT NOT NULL,
                  PRIMARY KEY (system_id, group_id)
                );

                -- Direkte binding: hver bryterkanal er bundet (i bryteren) til sin egen,
                -- systemgenererte Zigbee-gruppe `group_id`. Hva kanalen styrer, er bare
                -- gruppens medlemmer - bryteren trenger derfor bare vekkes første gang.
                -- `target_type`: NULL (ingenting), 'devices' (`device_ids`, JSON-liste) eller
                -- 'group' (medlemmene speiler enhetsgruppen `follows_group_id`).
                CREATE TABLE IF NOT EXISTS switch_channels (
                  system_id TEXT NOT NULL,
                  device_id TEXT NOT NULL,
                  channel INTEGER NOT NULL,
                  group_id INTEGER NOT NULL,
                  target_type TEXT,
                  device_ids TEXT NOT NULL DEFAULT '[]',
                  follows_group_id INTEGER,
                  updated_at TEXT NOT NULL,
                  PRIMARY KEY (system_id, device_id, channel)
                );

                -- «Erstatt enhet»: én rad per gjennomført erstatning (device_replacement.py).
                -- Gamle device_id-er kan slås opp videre til den nye enheten, og raden er
                -- sporbar (hvem, når, hva som ble flyttet) i samme lokale lager som resten.
                CREATE TABLE IF NOT EXISTS device_replacements (
                  id TEXT PRIMARY KEY,
                  system_id TEXT NOT NULL,
                  old_device_id TEXT NOT NULL,
                  new_device_id TEXT NOT NULL,
                  replaced_by TEXT,
                  report TEXT NOT NULL DEFAULT '{}',
                  replaced_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS automation_folders (
                  id TEXT PRIMARY KEY,
                  system_id TEXT NOT NULL,
                  name TEXT NOT NULL,
                  parent_folder_id TEXT,
                  created_at TEXT NOT NULL
                );

                -- `definition` is the app-facing trigger/AND/action JSON (Namron's own
                -- capability-based vocabulary, see docs/api/automation-model.md) - source of
                -- truth for re-rendering the edit UI. `ha_automation_id` is the id of the
                -- compiled HA automation entity this definition was last pushed to
                -- (`config/automation/config`, see automation_compiler.py/ha_client.py) - null
                -- until the first successful compile, so a definition that fails to compile
                -- (e.g. a referenced device doesn't exist) still saves without silently
                -- pretending it's running in HA.
                CREATE TABLE IF NOT EXISTS automations (
                  id TEXT PRIMARY KEY,
                  system_id TEXT NOT NULL,
                  name TEXT NOT NULL,
                  folder_id TEXT,
                  enabled INTEGER NOT NULL,
                  definition TEXT NOT NULL DEFAULT '{}',
                  ha_automation_id TEXT,
                  compile_error TEXT,
                  created_at TEXT NOT NULL,
                  updated_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_automations_system_id ON automations(system_id);
                CREATE INDEX IF NOT EXISTS idx_automation_folders_system_id ON automation_folders(system_id);

                -- Lokale kontoer (se app.accounts og
                -- docs/api/user-accounts-and-connectivity-proposal.md i app-repoet). Gatewayen
                -- eier kontoer og tilganger selv - ikke HA, ikke cloud. `role='owner'` er
                -- passord-basert og opprettes én gang ved førstegangsoppsett;
                -- `role='member'` (barn/gjest) er PIN-basert og opprettes av en eier.
                -- `account_type`/`cloud_account_id` er klargjort for en fremtidig
                -- lokal->cloud-oppgradering uten skjemaendring - se proposal-docen.
                CREATE TABLE IF NOT EXISTS accounts (
                  id TEXT PRIMARY KEY,
                  system_id TEXT NOT NULL,
                  display_name TEXT NOT NULL,
                  role TEXT NOT NULL,
                  credential_type TEXT NOT NULL,
                  username TEXT,
                  password_hash TEXT,
                  pin_hash TEXT,
                  permissions TEXT NOT NULL DEFAULT '[]',
                  account_type TEXT NOT NULL DEFAULT 'local',
                  cloud_account_id TEXT,
                  failed_pin_attempts INTEGER NOT NULL DEFAULT 0,
                  locked_until TEXT,
                  avatar_path TEXT,
                  preferred_language TEXT,
                  language_follows_system INTEGER NOT NULL DEFAULT 1,
                  is_owner INTEGER NOT NULL DEFAULT 0,
                  is_active INTEGER NOT NULL DEFAULT 1,
                  created_at TEXT NOT NULL,
                  updated_at TEXT NOT NULL
                );

                CREATE UNIQUE INDEX IF NOT EXISTS idx_accounts_username ON accounts(username);
                CREATE INDEX IF NOT EXISTS idx_accounts_system_id ON accounts(system_id);

                -- Varsler fra automasjoner (`push_notification`-handlingen, se
                -- app/notifications.py). Lagres lokalt først - grunnlaget for meldingssenteret
                -- og det som sendes videre som push via CloudConnector.
                CREATE TABLE IF NOT EXISTS notifications (
                  id TEXT PRIMARY KEY,
                  system_id TEXT NOT NULL,
                  automation_id TEXT,
                  automation_name TEXT,
                  title TEXT NOT NULL,
                  body TEXT NOT NULL,
                  created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_notifications_system_created
                  ON notifications(system_id, created_at);

                -- Gateway-globale nøkkel/verdi-par som ikke hører til et bestemt system,
                -- f.eks. `installation_id` (se `get_or_create_installation_id`).
                CREATE TABLE IF NOT EXISTS gateway_meta (
                  key TEXT PRIMARY KEY,
                  value TEXT NOT NULL,
                  updated_at TEXT NOT NULL
                );

                -- Refresh-tokens for appens innlogging (se app/auth.py). Kun SHA-256-hash av
                -- tokenet lagres. `expires_at` glir fram ved hver bruk, så en innlogging lever
                -- så lenge appen brukes og utløper først etter en periode uten bruk.
                CREATE TABLE IF NOT EXISTS refresh_tokens (
                  token_hash TEXT PRIMARY KEY,
                  subject TEXT NOT NULL,
                  created_at TEXT NOT NULL,
                  last_used_at TEXT NOT NULL,
                  expires_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_refresh_tokens_subject ON refresh_tokens(subject);
                """
            )
            # `CREATE TABLE IF NOT EXISTS` above is a no-op against a database from before
            # avatar_path/preferred_language/language_follows_system existed (see "Min konto" -
            # docs/api/app_api.md#accounts) - add them if missing so upgrading an existing
            # gateway.db doesn't require a fresh database.
            self._add_column_if_missing("accounts", "avatar_path", "TEXT")
            self._add_column_if_missing("accounts", "preferred_language", "TEXT")
            self._add_column_if_missing(
                "accounts", "language_follows_system", "INTEGER NOT NULL DEFAULT 1"
            )
            self._add_column_if_missing("accounts", "is_owner", "INTEGER NOT NULL DEFAULT 0")
            self._add_column_if_missing("accounts", "is_active", "INTEGER NOT NULL DEFAULT 1")
            # `definition`/`ha_automation_id` added 2026-09-01 (see automations table comment
            # above) - upgrade an existing gateway.db instead of requiring a fresh one.
            self._add_column_if_missing("automations", "definition", "TEXT NOT NULL DEFAULT '{}'")
            self._add_column_if_missing("automations", "ha_automation_id", "TEXT")
            self._add_column_if_missing("automations", "compile_error", "TEXT")
            # `role` vocabulary changed from owner/member to admin/user/child/guest (see "Min
            # konto"/"Brukere" - docs/api/app_api.md#accounts) - `is_owner` now carries what
            # `role == "owner"` used to mean. Idempotent: matches nothing once migrated.
            with self._connect() as conn:
                conn.execute("UPDATE accounts SET role = 'admin', is_owner = 1 WHERE role = 'owner'")
                conn.execute("UPDATE accounts SET role = 'user' WHERE role = 'member'")

    def _add_column_if_missing(self, table: str, column: str, ddl_type: str) -> None:
        with self._connect() as conn:
            existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
            if column not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl_type}")

    @staticmethod
    def _now() -> str:
        return datetime.now(UTC).isoformat().replace("+00:00", "Z")

    def get_or_create_installation_id(self) -> str:
        """Stabil, unik ID for denne gatewayen/installasjonen. Genereres én gang og overlever
        omstart og oppgradering (ligger i gateway.db). Brukes av lokal oppdaging (discovery.py)
        slik at appen kan kjenne igjen en gateway den har koblet til før, og er ment å være
        samme `installation_id` som CloudConnector bruker når skyen kobles på - ikke
        regenerer den. `system_id` (`system-primary`) er lik på alle gatewayer og kan ikke
        brukes til dette."""
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT value FROM gateway_meta WHERE key = 'installation_id'").fetchone()
            if row:
                return row["value"]
            installation_id = f"inst_{uuid.uuid4().hex}"
            conn.execute(
                "INSERT INTO gateway_meta (key, value, updated_at) VALUES ('installation_id', ?, ?)",
                (installation_id, self._now()),
            )
            return installation_id

    def get_active_system(self, user_id: str) -> str | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT system_id FROM user_active_system WHERE user_id = ?",
                (user_id,),
            ).fetchone()
            return row["system_id"] if row else None

    def set_active_system(self, user_id: str, system_id: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO user_active_system(user_id, system_id, updated_at)
                VALUES(?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                  system_id = excluded.system_id,
                  updated_at = excluded.updated_at
                """,
                (user_id, system_id, self._now()),
            )

    # `systems` er gatewayens egen sannhetskilde for de brukerredigerbare "Mitt system"-feltene
    # (navn, ikon, lokasjon) - se docs/api/app_api.md#systems. Seedes fra `_DEFAULT_SYSTEMS` i
    # main.py første gang tabellen er tom (samme lat-seeding-mønster som `seed_default_modes`).
    def seed_systems(self, defaults: list[dict]) -> None:
        with self._lock, self._connect() as conn:
            existing = conn.execute("SELECT COUNT(*) AS n FROM systems").fetchone()
            if existing["n"] > 0:
                return
            now = self._now()
            for system in defaults:
                conn.execute(
                    """
                    INSERT INTO systems(id, name, icon, location_label, latitude, longitude, is_default, permissions, created_at, updated_at)
                    VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        system["id"],
                        system["name"],
                        system.get("icon"),
                        system.get("location_label"),
                        system.get("latitude"),
                        system.get("longitude"),
                        1 if system.get("is_default") else 0,
                        json.dumps(system.get("permissions") or []),
                        now,
                        now,
                    ),
                )

    def list_systems(self) -> list[dict]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM systems ORDER BY is_default DESC, name ASC").fetchall()
            return [self._row_to_system_dict(row) for row in rows]

    def get_system(self, system_id: str) -> dict | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM systems WHERE id = ?", (system_id,)).fetchone()
            return self._row_to_system_dict(row) if row else None

    def update_system(self, system_id: str, fields: dict) -> dict | None:
        """Partial update of the editable "Mitt system" fields. Unknown keys in `fields`
        (e.g. accidental extra request fields) are ignored rather than raising, since the
        caller (main.py) already validates the request shape via the Pydantic model."""
        allowed = {"name", "icon", "location_label", "latitude", "longitude"}
        updates = {key: value for key, value in fields.items() if key in allowed}
        if not updates:
            return self.get_system(system_id)
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT id FROM systems WHERE id = ?", (system_id,)).fetchone()
            if not row:
                return None
            set_clause = ", ".join(f"{key} = ?" for key in updates)
            conn.execute(
                f"UPDATE systems SET {set_clause}, updated_at = ? WHERE id = ?",
                (*updates.values(), self._now(), system_id),
            )
        return self.get_system(system_id)

    @staticmethod
    def _row_to_system_dict(row: sqlite3.Row) -> dict:
        return {
            "id": row["id"],
            "name": row["name"],
            "icon": row["icon"],
            "location_label": row["location_label"],
            "latitude": row["latitude"],
            "longitude": row["longitude"],
            "is_default": bool(row["is_default"]),
            "permissions": json.loads(row["permissions"]),
        }

    # `system_active_mode` er en best-effort cache av sist kjente aktive modus-id, brukt av
    # main.py som fallback når HA (den egentlige sannhetskilden for AKTIV tilstand, via
    # `input_select.simplify_mode`) er utilgjengelig. Se `system_modes` under for
    # modus-definisjonene (navn/ikon/rekkefølge/CRUD), som gatewayen eier uavhengig av HA.
    def get_active_mode(self, system_id: str) -> str | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT mode_id FROM system_active_mode WHERE system_id = ?",
                (system_id,),
            ).fetchone()
            return row["mode_id"] if row else None

    def set_active_mode(self, system_id: str, mode_id: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO system_active_mode(system_id, mode_id, updated_at)
                VALUES(?, ?, ?)
                ON CONFLICT(system_id) DO UPDATE SET
                  mode_id = excluded.mode_id,
                  updated_at = excluded.updated_at
                """,
                (system_id, mode_id, self._now()),
            )

    def list_modes(self, system_id: str) -> list[dict]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT mode_id, name, icon, is_user_defined
                FROM system_modes
                WHERE system_id = ?
                ORDER BY sort_order ASC
                """,
                (system_id,),
            ).fetchall()
            return [
                {
                    "id": row["mode_id"],
                    "name": row["name"],
                    "icon": row["icon"],
                    "is_user_defined": bool(row["is_user_defined"]),
                }
                for row in rows
            ]

    def seed_default_modes(self, system_id: str, presets: list[dict]) -> None:
        """Setter inn Namrons standard modussett hvis systemet ikke har noen moduser fra før.

        Lat seeding (samme mønster som `get_home_favorites`/`set_home_favorites` i main.py) -
        kalles ved enhver berøring av modus-ruter, er en no-op etter første gang.
        """
        with self._lock, self._connect() as conn:
            existing = conn.execute(
                "SELECT COUNT(*) AS n FROM system_modes WHERE system_id = ?", (system_id,)
            ).fetchone()
            if existing["n"] > 0:
                return
            now = self._now()
            for index, preset in enumerate(presets):
                conn.execute(
                    """
                    INSERT INTO system_modes(system_id, mode_id, name, icon, is_user_defined, sort_order, created_at, updated_at)
                    VALUES(?, ?, ?, ?, 0, ?, ?, ?)
                    """,
                    (system_id, preset["id"], preset["name"], preset["icon"], index, now, now),
                )

    def create_mode(self, system_id: str, mode_id: str, name: str, icon: str | None, is_user_defined: bool) -> dict:
        now = self._now()
        with self._lock, self._connect() as conn:
            max_row = conn.execute(
                "SELECT COALESCE(MAX(sort_order), -1) AS max_order FROM system_modes WHERE system_id = ?",
                (system_id,),
            ).fetchone()
            conn.execute(
                """
                INSERT INTO system_modes(system_id, mode_id, name, icon, is_user_defined, sort_order, created_at, updated_at)
                VALUES(?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (system_id, mode_id, name, icon, 1 if is_user_defined else 0, max_row["max_order"] + 1, now, now),
            )
        return {"id": mode_id, "name": name, "icon": icon, "is_user_defined": is_user_defined}

    def patch_mode(self, system_id: str, mode_id: str, fields: dict) -> dict | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT mode_id, name, icon, is_user_defined FROM system_modes WHERE system_id = ? AND mode_id = ?",
                (system_id, mode_id),
            ).fetchone()
            if not row:
                return None

            name = fields.get("name", row["name"])
            icon = fields.get("icon", row["icon"])
            conn.execute(
                "UPDATE system_modes SET name = ?, icon = ?, updated_at = ? WHERE system_id = ? AND mode_id = ?",
                (name, icon, self._now(), system_id, mode_id),
            )
            return {"id": mode_id, "name": name, "icon": icon, "is_user_defined": bool(row["is_user_defined"])}

    def delete_mode(self, system_id: str, mode_id: str) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM system_modes WHERE system_id = ? AND mode_id = ?", (system_id, mode_id)
            )
            return cur.rowcount > 0

    def reorder_modes(self, system_id: str, mode_ids_ordered: list[str]) -> None:
        now = self._now()
        with self._lock, self._connect() as conn:
            for index, mode_id in enumerate(mode_ids_ordered):
                conn.execute(
                    "UPDATE system_modes SET sort_order = ?, updated_at = ? WHERE system_id = ? AND mode_id = ?",
                    (index, now, system_id, mode_id),
                )

    # Rom og etasjer i Settings > Rom er nå HA sitt eget AreaRegistry/FloorRegistry (se
    # ha_client.py) - gatewayen eier kun rom-rekkefølgen her, siden HA ikke har et manuelt
    # sorteringsfelt for rom (i motsetning til etasjer, som gjenbruker HA sitt `level`-felt).
    # `room_ids_ordered` er en åpen liste - rom som finnes i HA men ikke er nevnt her sorteres
    # sist av kalleren (main.py), ikke lagt til automatisk her.
    def get_room_order(self, system_id: str) -> list[str] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT room_ids_ordered FROM system_room_order WHERE system_id = ?",
                (system_id,),
            ).fetchone()
            return json.loads(row["room_ids_ordered"]) if row else None

    def set_room_order(self, system_id: str, room_ids_ordered: list[str]) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO system_room_order(system_id, room_ids_ordered, updated_at)
                VALUES(?, ?, ?)
                ON CONFLICT(system_id) DO UPDATE SET
                  room_ids_ordered = excluded.room_ids_ordered,
                  updated_at = excluded.updated_at
                """,
                (system_id, json.dumps(room_ids_ordered), self._now()),
            )

    def get_room_setup_completed_at(self, system_id: str) -> str | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT completed_at FROM system_room_setup WHERE system_id = ?",
                (system_id,),
            ).fetchone()
            return row["completed_at"] if row else None

    def set_room_setup_completed(self, system_id: str) -> str:
        now = self._now()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO system_room_setup(system_id, completed_at)
                VALUES(?, ?)
                ON CONFLICT(system_id) DO UPDATE SET completed_at = excluded.completed_at
                """,
                (system_id, now),
            )
        return now

    def list_device_icons(self, system_id: str) -> dict[str, str]:
        """Every device icon override for a system, keyed by device id - fetched once per
        device-list request and merged in by the caller (`main._public_devices`) rather than
        one query per device."""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT device_id, icon FROM system_device_icons WHERE system_id = ?",
                (system_id,),
            ).fetchall()
            return {row["device_id"]: row["icon"] for row in rows}

    def set_device_icon(self, system_id: str, device_id: str, icon: str | None) -> None:
        """`icon=None` clears the override (falls back to whatever the app itself derives
        from the device's `class`) rather than storing a literal null row."""
        with self._lock, self._connect() as conn:
            if icon is None:
                conn.execute(
                    "DELETE FROM system_device_icons WHERE system_id = ? AND device_id = ?",
                    (system_id, device_id),
                )
                return
            conn.execute(
                """
                INSERT INTO system_device_icons(system_id, device_id, icon, updated_at)
                VALUES(?, ?, ?, ?)
                ON CONFLICT(system_id, device_id) DO UPDATE SET
                  icon = excluded.icon,
                  updated_at = excluded.updated_at
                """,
                (system_id, device_id, icon, self._now()),
            )

    # -- Enhetsgrupper og bryterkanaler (switch_bindings.py) -------------------

    def list_device_group_names(self, system_id: str) -> dict[int, str]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT group_id, name FROM device_groups WHERE system_id = ?", (system_id,)
            ).fetchall()
            return {int(row["group_id"]): row["name"] for row in rows}

    def set_device_group_name(self, system_id: str, group_id: int, name: str | None) -> None:
        """`name=None` sletter raden (gruppen er slettet, eller ZHA-navnet skal brukes)."""
        with self._lock, self._connect() as conn:
            if name is None:
                conn.execute(
                    "DELETE FROM device_groups WHERE system_id = ? AND group_id = ?",
                    (system_id, group_id),
                )
                return
            conn.execute(
                """
                INSERT INTO device_groups(system_id, group_id, name, updated_at)
                VALUES(?, ?, ?, ?)
                ON CONFLICT(system_id, group_id) DO UPDATE SET
                  name = excluded.name, updated_at = excluded.updated_at
                """,
                (system_id, group_id, name, self._now()),
            )

    @staticmethod
    def _row_to_channel(row: sqlite3.Row) -> dict:
        return {
            "device_id": row["device_id"],
            "channel": int(row["channel"]),
            "group_id": int(row["group_id"]),
            "target_type": row["target_type"],
            "device_ids": json.loads(row["device_ids"] or "[]"),
            "follows_group_id": row["follows_group_id"],
        }

    def list_switch_channels(self, system_id: str, device_id: str | None = None) -> list[dict]:
        query = "SELECT * FROM switch_channels WHERE system_id = ?"
        params: tuple = (system_id,)
        if device_id is not None:
            query += " AND device_id = ?"
            params = (system_id, device_id)
        with self._lock, self._connect() as conn:
            rows = conn.execute(query + " ORDER BY device_id, channel", params).fetchall()
            return [self._row_to_channel(row) for row in rows]

    def upsert_switch_channel(
        self,
        system_id: str,
        device_id: str,
        channel: int,
        group_id: int,
        target_type: str | None = None,
        device_ids: list[str] | None = None,
        follows_group_id: int | None = None,
    ) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO switch_channels(system_id, device_id, channel, group_id, target_type,
                                            device_ids, follows_group_id, updated_at)
                VALUES(?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(system_id, device_id, channel) DO UPDATE SET
                  group_id = excluded.group_id,
                  target_type = excluded.target_type,
                  device_ids = excluded.device_ids,
                  follows_group_id = excluded.follows_group_id,
                  updated_at = excluded.updated_at
                """,
                (
                    system_id,
                    device_id,
                    channel,
                    group_id,
                    target_type,
                    json.dumps(device_ids or []),
                    follows_group_id,
                    self._now(),
                ),
            )

    def delete_switch_channels(self, system_id: str, device_id: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "DELETE FROM switch_channels WHERE system_id = ? AND device_id = ?",
                (system_id, device_id),
            )

    # -- Erstatt enhet (device_replacement.py) -----------------------------------

    @staticmethod
    def _swap_id(value, old: str, new: str):
        """Bytter alle strenger lik `old` med `new` i en JSON-struktur. device_id-er er
        HA-UUID-er, så et eksakt strengtreff er alltid en referanse til enheten."""
        if isinstance(value, str):
            return new if value == old else value
        if isinstance(value, list):
            swapped = [GatewayStateStore._swap_id(v, old, new) for v in value]
            # Både gammel og ny i samme liste -> én
            return list(dict.fromkeys(swapped)) if all(isinstance(v, str) for v in swapped) else swapped
        if isinstance(value, dict):
            return {k: GatewayStateStore._swap_id(v, old, new) for k, v in value.items()}
        return value

    def replace_device_references(self, system_id: str, old_device_id: str, new_device_id: str) -> dict:
        """Flytter alt gatewayen selv har lagret om `old_device_id` over på `new_device_id`, i én
        transaksjon: ikon, hjem-favoritter (alle brukere), bryterkanaler (både som bryter og som
        mål) og automasjonsdefinisjoner. Returnerer hva som ble endret - automasjonene må
        kompileres på nytt av kalleren."""

        def swap(value):
            return self._swap_id(value, old_device_id, new_device_id)

        now = self._now()
        changed: dict = {"icon": False, "favorites": 0, "switch_channels": 0, "automation_ids": []}
        with self._lock, self._connect() as conn:
            icon = conn.execute(
                "SELECT icon FROM system_device_icons WHERE system_id = ? AND device_id = ?",
                (system_id, old_device_id),
            ).fetchone()
            if icon:
                conn.execute(
                    """
                    INSERT INTO system_device_icons(system_id, device_id, icon, updated_at)
                    VALUES(?, ?, ?, ?)
                    ON CONFLICT(system_id, device_id) DO UPDATE SET
                      icon = excluded.icon, updated_at = excluded.updated_at
                    """,
                    (system_id, new_device_id, icon["icon"], now),
                )
                conn.execute(
                    "DELETE FROM system_device_icons WHERE system_id = ? AND device_id = ?",
                    (system_id, old_device_id),
                )
                changed["icon"] = True

            for row in conn.execute("SELECT user_id, device_ids_ordered FROM user_home_favorites").fetchall():
                ids = json.loads(row["device_ids_ordered"] or "[]")
                if old_device_id in ids:
                    conn.execute(
                        "UPDATE user_home_favorites SET device_ids_ordered = ?, updated_at = ? WHERE user_id = ?",
                        (json.dumps(swap(ids)), now, row["user_id"]),
                    )
                    changed["favorites"] += 1

            # Bryteren selv: kanalene (og kanalgruppene) følger med til den nye bryteren
            cur = conn.execute(
                "UPDATE switch_channels SET device_id = ?, updated_at = ? WHERE system_id = ? AND device_id = ?",
                (new_device_id, now, system_id, old_device_id),
            )
            changed["switch_channels"] += cur.rowcount
            # Enheten som mål for en bryterkanal
            for row in conn.execute(
                "SELECT device_id, channel, device_ids FROM switch_channels WHERE system_id = ?", (system_id,)
            ).fetchall():
                ids = json.loads(row["device_ids"] or "[]")
                if old_device_id in ids:
                    conn.execute(
                        """UPDATE switch_channels SET device_ids = ?, updated_at = ?
                           WHERE system_id = ? AND device_id = ? AND channel = ?""",
                        (json.dumps(swap(ids)), now, system_id, row["device_id"], row["channel"]),
                    )
                    changed["switch_channels"] += 1

            for row in conn.execute(
                "SELECT id, definition FROM automations WHERE system_id = ?", (system_id,)
            ).fetchall():
                definition = json.loads(row["definition"] or "{}")
                swapped = swap(definition)
                if swapped != definition:
                    conn.execute(
                        "UPDATE automations SET definition = ?, updated_at = ? WHERE id = ?",
                        (json.dumps(swapped), now, row["id"]),
                    )
                    changed["automation_ids"].append(row["id"])
        return changed

    def remove_switch_target(self, system_id: str, device_id: str) -> None:
        """En slettet enhet skal ikke bli stående som mål i en bryterkanal."""
        with self._lock, self._connect() as conn:
            for row in conn.execute(
                "SELECT device_id, channel, device_ids FROM switch_channels WHERE system_id = ?", (system_id,)
            ).fetchall():
                ids = json.loads(row["device_ids"] or "[]")
                if device_id in ids:
                    conn.execute(
                        """UPDATE switch_channels SET device_ids = ?, updated_at = ?
                           WHERE system_id = ? AND device_id = ? AND channel = ?""",
                        (json.dumps([i for i in ids if i != device_id]), self._now(),
                         system_id, row["device_id"], row["channel"]),
                    )

    def record_device_replacement(
        self, system_id: str, old_device_id: str, new_device_id: str, replaced_by: str | None, report: dict
    ) -> dict:
        item = {
            "id": f"repl_{uuid.uuid4().hex[:12]}",
            "old_device_id": old_device_id,
            "new_device_id": new_device_id,
            "replaced_by": replaced_by,
            "report": report,
            "replaced_at": self._now(),
        }
        with self._lock, self._connect() as conn:
            conn.execute(
                """INSERT INTO device_replacements(id, system_id, old_device_id, new_device_id,
                                                   replaced_by, report, replaced_at)
                   VALUES(?, ?, ?, ?, ?, ?, ?)""",
                (item["id"], system_id, old_device_id, new_device_id, replaced_by,
                 json.dumps(report), item["replaced_at"]),
            )
        return item

    def resolve_replaced_device_id(self, system_id: str, device_id: str) -> str | None:
        """Følger erstatningskjeden (A -> B -> C). `None` hvis enheten aldri er erstattet."""
        current, seen = device_id, set()
        with self._lock, self._connect() as conn:
            while current not in seen:
                seen.add(current)
                row = conn.execute(
                    """SELECT new_device_id FROM device_replacements
                       WHERE system_id = ? AND old_device_id = ? ORDER BY replaced_at DESC LIMIT 1""",
                    (system_id, current),
                ).fetchone()
                if not row:
                    break
                current = row["new_device_id"]
        return None if current == device_id else current

    def get_home_favorites(self, user_id: str) -> dict | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT room_ids_ordered, device_ids_ordered
                FROM user_home_favorites
                WHERE user_id = ?
                """,
                (user_id,),
            ).fetchone()
            if not row:
                return None
            return {
                "room_ids_ordered": json.loads(row["room_ids_ordered"]),
                "device_ids_ordered": json.loads(row["device_ids_ordered"]),
            }

    def set_home_favorites(self, user_id: str, room_ids_ordered: list[str], device_ids_ordered: list[str]) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO user_home_favorites(user_id, room_ids_ordered, device_ids_ordered, updated_at)
                VALUES(?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                  room_ids_ordered = excluded.room_ids_ordered,
                  device_ids_ordered = excluded.device_ids_ordered,
                  updated_at = excluded.updated_at
                """,
                (
                    user_id,
                    json.dumps(room_ids_ordered),
                    json.dumps(device_ids_ordered),
                    self._now(),
                ),
            )

    @staticmethod
    def _row_to_automation_dict(row: sqlite3.Row) -> dict:
        return {
            "id": row["id"],
            "name": row["name"],
            "folder_id": row["folder_id"],
            "enabled": bool(row["enabled"]),
            "definition": json.loads(row["definition"]) if row["definition"] else {},
            "ha_automation_id": row["ha_automation_id"],
            "compile_error": row["compile_error"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def list_automations(self, system_id: str) -> list[dict]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, name, folder_id, enabled, definition, ha_automation_id,
                       compile_error, created_at, updated_at
                FROM automations
                WHERE system_id = ?
                ORDER BY created_at ASC
                """,
                (system_id,),
            ).fetchall()
            return [self._row_to_automation_dict(row) for row in rows]

    # Eldre varsler slettes - meldingssenteret er en nylig-logg, ikke et arkiv.
    NOTIFICATION_KEEP = 500

    def add_notification(
        self,
        notification_id: str,
        system_id: str,
        title: str,
        body: str,
        automation_id: str | None = None,
        automation_name: str | None = None,
    ) -> dict:
        created_at = self._now()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO notifications(id, system_id, automation_id, automation_name, title, body, created_at)
                VALUES(?, ?, ?, ?, ?, ?, ?)
                """,
                (notification_id, system_id, automation_id, automation_name, title, body, created_at),
            )
            conn.execute(
                """
                DELETE FROM notifications
                WHERE system_id = ? AND id NOT IN (
                  SELECT id FROM notifications WHERE system_id = ?
                  ORDER BY created_at DESC LIMIT ?
                )
                """,
                (system_id, system_id, self.NOTIFICATION_KEEP),
            )
        return {
            "id": notification_id,
            "automation_id": automation_id,
            "automation_name": automation_name,
            "title": title,
            "body": body,
            "created_at": created_at,
        }

    def list_notifications(self, system_id: str, limit: int = 50) -> list[dict]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, automation_id, automation_name, title, body, created_at
                FROM notifications
                WHERE system_id = ?
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (system_id, limit),
            ).fetchall()
            return [dict(row) for row in rows]

    def get_automation(self, system_id: str, automation_id: str) -> dict | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT id, name, folder_id, enabled, definition, ha_automation_id,
                       compile_error, created_at, updated_at
                FROM automations
                WHERE system_id = ? AND id = ?
                """,
                (system_id, automation_id),
            ).fetchone()
            return self._row_to_automation_dict(row) if row else None

    def create_automation(
        self,
        automation_id: str,
        system_id: str,
        name: str,
        folder_id: str | None,
        enabled: bool,
        definition: dict | None = None,
    ) -> dict:
        now = self._now()
        definition_json = json.dumps(definition or {})
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO automations(
                    id, system_id, name, folder_id, enabled, definition, ha_automation_id,
                    compile_error, created_at, updated_at
                )
                VALUES(?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?)
                """,
                (automation_id, system_id, name, folder_id, 1 if enabled else 0, definition_json, now, now),
            )
        return {
            "id": automation_id,
            "name": name,
            "folder_id": folder_id,
            "enabled": enabled,
            "definition": definition or {},
            "ha_automation_id": None,
            "compile_error": None,
            "created_at": now,
            "updated_at": now,
        }

    def patch_automation(self, system_id: str, automation_id: str, fields: dict) -> dict | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT id, name, folder_id, enabled, definition, ha_automation_id,
                       compile_error, created_at, updated_at
                FROM automations
                WHERE system_id = ? AND id = ?
                """,
                (system_id, automation_id),
            ).fetchone()
            if not row:
                return None

            name = fields.get("name", row["name"])
            folder_id = fields.get("folder_id", row["folder_id"])
            enabled = fields.get("enabled", bool(row["enabled"]))
            definition = fields.get(
                "definition", json.loads(row["definition"]) if row["definition"] else {}
            )
            ha_automation_id = fields.get("ha_automation_id", row["ha_automation_id"])
            compile_error = fields.get("compile_error", row["compile_error"])
            updated_at = self._now()

            conn.execute(
                """
                UPDATE automations
                SET name = ?, folder_id = ?, enabled = ?, definition = ?, ha_automation_id = ?,
                    compile_error = ?, updated_at = ?
                WHERE system_id = ? AND id = ?
                """,
                (
                    name,
                    folder_id,
                    1 if enabled else 0,
                    json.dumps(definition),
                    ha_automation_id,
                    compile_error,
                    updated_at,
                    system_id,
                    automation_id,
                ),
            )

            return {
                "id": row["id"],
                "name": name,
                "folder_id": folder_id,
                "enabled": bool(enabled),
                "definition": definition,
                "ha_automation_id": ha_automation_id,
                "compile_error": compile_error,
                "created_at": row["created_at"],
                "updated_at": updated_at,
            }

    def list_automation_folders(self, system_id: str) -> list[dict]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, name, parent_folder_id
                FROM automation_folders
                WHERE system_id = ?
                ORDER BY created_at ASC
                """,
                (system_id,),
            ).fetchall()
            return [
                {
                    "id": row["id"],
                    "name": row["name"],
                    "parent_folder_id": row["parent_folder_id"],
                }
                for row in rows
            ]

    def create_automation_folder(
        self,
        folder_id: str,
        system_id: str,
        name: str,
        parent_folder_id: str | None,
    ) -> dict:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO automation_folders(id, system_id, name, parent_folder_id, created_at)
                VALUES(?, ?, ?, ?, ?)
                """,
                (folder_id, system_id, name, parent_folder_id, self._now()),
            )
        return {"id": folder_id, "name": name, "parent_folder_id": parent_folder_id}

    def patch_automation_folder(self, system_id: str, folder_id: str, fields: dict) -> dict | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT id, name, parent_folder_id
                FROM automation_folders
                WHERE system_id = ? AND id = ?
                """,
                (system_id, folder_id),
            ).fetchone()
            if not row:
                return None

            name = fields.get("name", row["name"])
            parent_folder_id = fields.get("parent_folder_id", row["parent_folder_id"])

            conn.execute(
                """
                UPDATE automation_folders
                SET name = ?, parent_folder_id = ?
                WHERE system_id = ? AND id = ?
                """,
                (name, parent_folder_id, system_id, folder_id),
            )

            return {"id": row["id"], "name": name, "parent_folder_id": parent_folder_id}

    def delete_automation_folder(self, system_id: str, folder_id: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "DELETE FROM automation_folders WHERE system_id = ? AND id = ?",
                (system_id, folder_id),
            )

    def delete_automation(self, system_id: str, automation_id: str) -> bool:
        with self._lock, self._connect() as conn:
            cursor = conn.execute(
                "DELETE FROM automations WHERE system_id = ? AND id = ?",
                (system_id, automation_id),
            )
            return cursor.rowcount > 0

    # --- Kontoer (app.accounts) ---

    @staticmethod
    def _row_to_account_dict(row: sqlite3.Row) -> dict:
        return {
            "id": row["id"],
            "system_id": row["system_id"],
            "display_name": row["display_name"],
            "role": row["role"],
            "credential_type": row["credential_type"],
            "username": row["username"],
            "password_hash": row["password_hash"],
            "pin_hash": row["pin_hash"],
            "permissions": json.loads(row["permissions"]),
            "account_type": row["account_type"],
            "cloud_account_id": row["cloud_account_id"],
            "failed_pin_attempts": row["failed_pin_attempts"],
            "locked_until": row["locked_until"],
            "avatar_path": row["avatar_path"],
            "preferred_language": row["preferred_language"],
            "language_follows_system": bool(row["language_follows_system"]),
            "is_owner": bool(row["is_owner"]),
            "is_active": bool(row["is_active"]),
        }

    def has_owner_account(self, system_id: str) -> bool:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM accounts WHERE system_id = ? AND is_owner = 1",
                (system_id,),
            ).fetchone()
            return row["n"] > 0

    def create_account(
        self,
        account_id: str,
        system_id: str,
        display_name: str,
        role: str,
        credential_type: str,
        username: str | None,
        password_hash: str | None,
        pin_hash: str | None,
        permissions: list[str],
        account_type: str = "local",
        is_owner: bool = False,
    ) -> dict:
        now = self._now()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO accounts(
                  id, system_id, display_name, role, credential_type, username,
                  password_hash, pin_hash, permissions, account_type, is_owner, created_at,
                  updated_at
                )
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    account_id,
                    system_id,
                    display_name,
                    role,
                    credential_type,
                    username,
                    password_hash,
                    pin_hash,
                    json.dumps(permissions),
                    account_type,
                    1 if is_owner else 0,
                    now,
                    now,
                ),
            )
        return self.get_account(account_id)

    def get_account(self, account_id: str) -> dict | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
            return self._row_to_account_dict(row) if row else None

    def get_account_by_username(self, username: str) -> dict | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM accounts WHERE username = ?", (username,)).fetchone()
            return self._row_to_account_dict(row) if row else None

    def list_accounts(self, system_id: str) -> list[dict]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM accounts WHERE system_id = ? ORDER BY is_owner DESC, created_at ASC",
                (system_id,),
            ).fetchall()
            return [self._row_to_account_dict(row) for row in rows]

    def delete_account(self, account_id: str) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM accounts WHERE id = ?", (account_id,))
            conn.execute("DELETE FROM refresh_tokens WHERE subject = ?", (account_id,))
            return cur.rowcount > 0

    _ACCOUNT_UPDATE_FIELDS = {
        "display_name",
        "role",
        "username",
        "credential_type",
        "password_hash",
        "pin_hash",
        "permissions",
        "avatar_path",
        "preferred_language",
        "language_follows_system",
        "is_owner",
        "is_active",
    }

    def update_account(self, account_id: str, fields: dict) -> dict | None:
        """Generic partial update backing `/accounts/me`, avatar/credential changes,
        deactivation, and ownership transfer - see `app/accounts.py`. Unknown keys are ignored
        (same convention as `update_system`); the caller already validates request shape."""
        updates = {key: value for key, value in fields.items() if key in self._ACCOUNT_UPDATE_FIELDS}
        if not updates:
            return self.get_account(account_id)

        set_parts: list[str] = []
        values: list[object] = []
        for key, value in updates.items():
            if key == "permissions":
                value = json.dumps(value)
            elif key in ("is_owner", "is_active", "language_follows_system"):
                value = 1 if value else 0
            set_parts.append(f"{key} = ?")
            values.append(value)

        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT id FROM accounts WHERE id = ?", (account_id,)).fetchone()
            if not row:
                return None
            set_clause = ", ".join(set_parts)
            conn.execute(
                f"UPDATE accounts SET {set_clause}, updated_at = ? WHERE id = ?",
                (*values, self._now(), account_id),
            )
        return self.get_account(account_id)

    def record_account_pin_failure(self, account_id: str, max_attempts: int, lockout_minutes: int) -> None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT failed_pin_attempts FROM accounts WHERE id = ?", (account_id,)
            ).fetchone()
            if not row:
                return
            attempts = row["failed_pin_attempts"] + 1
            locked_until = None
            if attempts >= max_attempts:
                locked_until = (
                    datetime.now(UTC) + timedelta(minutes=lockout_minutes)
                ).isoformat().replace("+00:00", "Z")
                attempts = 0
            conn.execute(
                "UPDATE accounts SET failed_pin_attempts = ?, locked_until = ?, updated_at = ? WHERE id = ?",
                (attempts, locked_until, self._now(), account_id),
            )

    def reset_account_pin_failures(self, account_id: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE accounts SET failed_pin_attempts = 0, locked_until = NULL, updated_at = ? WHERE id = ?",
                (self._now(), account_id),
            )

    # --- Refresh-tokens (se app/auth.py) ---

    def create_refresh_token(self, token_hash: str, subject: str, idle_lifetime: timedelta) -> None:
        now = datetime.now(UTC)
        with self._lock, self._connect() as conn:
            # Rydder bort utløpte tokens samtidig, så tabellen ikke vokser over tid.
            conn.execute("DELETE FROM refresh_tokens WHERE expires_at < ?", (self._iso(now),))
            conn.execute(
                "INSERT INTO refresh_tokens (token_hash, subject, created_at, last_used_at, expires_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (token_hash, subject, self._iso(now), self._iso(now), self._iso(now + idle_lifetime)),
            )

    def use_refresh_token(self, token_hash: str, idle_lifetime: timedelta) -> str | None:
        """Returnerer `subject` hvis tokenet finnes og ikke er utløpt, og skyver utløpet fram
        (glidende levetid). Utløpte tokens slettes og gir None."""
        now = datetime.now(UTC)
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT subject, expires_at FROM refresh_tokens WHERE token_hash = ?", (token_hash,)
            ).fetchone()
            if not row:
                return None
            if row["expires_at"] < self._iso(now):
                conn.execute("DELETE FROM refresh_tokens WHERE token_hash = ?", (token_hash,))
                return None
            conn.execute(
                "UPDATE refresh_tokens SET last_used_at = ?, expires_at = ? WHERE token_hash = ?",
                (self._iso(now), self._iso(now + idle_lifetime), token_hash),
            )
            return row["subject"]

    def revoke_refresh_token(self, token_hash: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM refresh_tokens WHERE token_hash = ?", (token_hash,))

    def revoke_refresh_tokens_for_subject(self, subject: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM refresh_tokens WHERE subject = ?", (subject,))

    @staticmethod
    def _iso(value: datetime) -> str:
        # Fast format (alltid mikrosekunder) så strengsammenligning av tidspunkter er korrekt.
        return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


state_store = GatewayStateStore()
