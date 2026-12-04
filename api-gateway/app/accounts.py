"""
Lokale brukerkontoer for API Gateway.

Kontomodell (bakgrunn/beslutning i `docs/api/user-accounts-and-connectivity-proposal.md` i
app-repoet): gatewayen selv eier kontoer og tilganger - ikke Home Assistant, ikke cloud. Se
"Gjenbruk av HA-funksjonalitet fremfor egen gateway-state" i app-repoets copilot-instructions:
dette er et bevisst unntak av samme type som husmoduser, siden HA sin brukermodell er scoped til
én instans og ikke dekker multi-system/cloud/app-spesifikk tilgangsgranularitet.

To kontotyper i denne fasen, begge lokale (`account_type="local"`). Cloud kommer senere som en
kobling på en *eksisterende* konto (`account_type="cloud"` + `cloud_account_id`), ikke som en ny
kontomodell - skjemaet her er klargjort for det uten at det er bygget.

Roller (`role`) - rent visnings-/tilgangsnivå, uavhengig av `credential_type` (se under):
- `"admin"`: full tilgang (`accounts:manage` implisitt). Én admin-konto per system er i tillegg
  `is_owner=True` - den som ble opprettet ved førstegangsoppsett (`POST /accounts/setup`), som
  ikke kan slettes uten å overføre eierskapet videre først (`transfer_ownership`). Det kan finnes
  flere admin-kontoer som ikke er eier.
- `"user"` / `"child"` / `"guest"`: gradvis mer begrensede nivåer. Selve håndhevelsen per
  rom/enhet er ikke bygget ennå (se "Åpne spørsmål" i proposal-docen) - `permissions` lagres og
  kan redigeres (bl.a. en enkel `room:<roomId>`-liste fra appens "Rettigheter"-undermeny), men
  ingen eksisterende device-/rom-/automasjonsrute leser dem ennå.

`credential_type` (`"password"` | `"pin"`) er bevisst *ikke* låst til rolle - se
`verify_password_login`/`verify_pin_login`, som kun sjekker om kontoen har den type hash satt, én
konto kan ha begge samtidig. Dette er det som gjør `transfer_ownership` mulig uten
skjemaendring: å gjøre en PIN-basert konto til eier betyr bare å sette et passord på den også,
ikke å bytte "type".

PIN har lavere entropi enn passord, så PIN-innlogging har enkel lockout etter gjentatte feil
forsøk (`ACCOUNT_PIN_MAX_ATTEMPTS`/`ACCOUNT_PIN_LOCKOUT_MINUTES`). Deaktiverte kontoer
(`is_active=False`, se "Mulighet for å deaktivere konto") kan ikke logge inn i det hele tatt,
uansett credential.
"""
import os
from datetime import UTC, datetime
from typing import Literal
from uuid import uuid4

from fastapi import HTTPException, status
from passlib.context import CryptContext
from pydantic import BaseModel, Field

from app.cloud_connector import cloud_connector
from app.state_store import state_store

_pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")

_PIN_MAX_ATTEMPTS = int(os.environ.get("ACCOUNT_PIN_MAX_ATTEMPTS", "5"))
_PIN_LOCKOUT_MINUTES = int(os.environ.get("ACCOUNT_PIN_LOCKOUT_MINUTES", "5"))

_GATEWAY_DB_PATH = os.environ.get("GATEWAY_DB_PATH", "/app/data/gateway.db")
_AVATAR_DIR = os.path.join(os.path.dirname(_GATEWAY_DB_PATH) or ".", "avatars")
_MAX_AVATAR_BYTES = 2 * 1024 * 1024  # 2 MB - stort nok for et profilbilde, lite nok til å ikke trenge strømming.
_AVATAR_CONTENT_TYPES = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}

Role = Literal["admin", "user", "child", "guest"]


class AccountProfile(BaseModel):
    """Minimal, bevisst uautentisert profil-visning (id/navn/credential_type/avatar) - brukes av
    appens profilvelger (PIN-kontoer kan per definisjon ikke autentisere seg for å slå opp
    kontolisten først, samme mønster som f.eks. delte husstands-strømmetjenester). Eksponerer
    ikke `role`/`permissions`. Deaktiverte kontoer er filtrert ut av `list_profiles` - de skal
    ikke kunne velges for innlogging i det hele tatt."""

    id: str
    display_name: str
    credential_type: str
    avatar_url: str | None = None


class AccountSummary(BaseModel):
    id: str
    display_name: str
    role: Role
    is_owner: bool = False
    credential_type: str  # "password" | "pin" - viser primær/opprinnelig metode, se moduldoc
    account_type: str = "local"  # "local" | "cloud" - klargjort for fremtidig oppgradering
    permissions: list[str] = Field(default_factory=list)
    avatar_url: str | None = None
    preferred_language: str | None = None
    language_follows_system: bool = True
    is_active: bool = True


class OwnerSetupRequest(BaseModel):
    username: str
    password: str = Field(min_length=8)
    display_name: str | None = None
    # Oppsettkoden fra konsollen / `docker logs` / claim-QR (`t=`). Påkrevd når
    # `GET /accounts/setup-status` sier `claim_required` - se app/setup_claim.py.
    claim_token: str | None = None


class MemberCreateRequest(BaseModel):
    display_name: str
    pin: str = Field(min_length=4, max_length=6, pattern=r"^\d+$")
    role: Literal["user", "child", "guest"] = "guest"
    permissions: list[str] = Field(default_factory=list)


class PinLoginRequest(BaseModel):
    account_id: str
    pin: str


class ProfileUpdateRequest(BaseModel):
    """`PATCH /accounts/me` - "Min konto"-siden. Kun feltene som faktisk sendes endres."""

    display_name: str | None = None
    preferred_language: str | None = None
    language_follows_system: bool | None = None


class PasswordChangeRequest(BaseModel):
    current_password: str
    new_password: str = Field(min_length=8)


class PinChangeRequest(BaseModel):
    current_pin: str
    new_pin: str = Field(min_length=4, max_length=6, pattern=r"^\d+$")


class TransferOwnershipRequest(BaseModel):
    """Målkontoen får satt et passord som del av overføringen selv om den i dag kun har PIN -
    se moduldoc for hvorfor det ikke krever en skjema-/typeendring på kontoen."""

    new_username: str
    new_password: str = Field(min_length=8)


class ActiveStateRequest(BaseModel):
    is_active: bool


class RoleUpdateRequest(BaseModel):
    role: Role


class PermissionsUpdateRequest(BaseModel):
    permissions: list[str]


def hash_password(password: str) -> str:
    return _pwd_context.hash(password)


def hash_pin(pin: str) -> str:
    return _pwd_context.hash(pin)


def _to_summary(row: dict) -> AccountSummary:
    return AccountSummary(
        id=row["id"],
        display_name=row["display_name"],
        role=row["role"],
        is_owner=row["is_owner"],
        credential_type=row["credential_type"],
        account_type=row["account_type"],
        permissions=row["permissions"],
        avatar_url=f"/accounts/{row['id']}/avatar" if row.get("avatar_path") else None,
        preferred_language=row.get("preferred_language"),
        language_follows_system=row["language_follows_system"],
        is_active=row["is_active"],
    )


def _to_profile(row: dict) -> AccountProfile:
    return AccountProfile(
        id=row["id"],
        display_name=row["display_name"],
        credential_type=row["credential_type"],
        avatar_url=f"/accounts/{row['id']}/avatar" if row.get("avatar_path") else None,
    )


def has_owner_account(system_id: str) -> bool:
    return state_store.has_owner_account(system_id)


def _reject_if_inactive(row: dict) -> None:
    if not row["is_active"]:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Kontoen er deaktivert")


def verify_password_login(username: str, password: str) -> dict | None:
    """Returnerer konto-raden (ikke `AccountSummary`) ved match, ellers None. Sjekker kun at
    kontoen *har* et passord satt - ikke `role` - se moduldoc om hvorfor credential er løsrevet
    fra rolle (nødvendig for `transfer_ownership`)."""
    row = state_store.get_account_by_username(username)
    if not row or not row["password_hash"]:
        return None
    _reject_if_inactive(row)
    if not _pwd_context.verify(password, row["password_hash"]):
        return None
    return row


def verify_password_login_by_id(account_id: str, password: str) -> dict | None:
    """Som `verify_password_login`, men for profilvelgeren i appen (konto-ID i stedet for
    brukernavn)."""
    row = state_store.get_account(account_id)
    if not row or not row["password_hash"]:
        return None
    _reject_if_inactive(row)
    if not _pwd_context.verify(password, row["password_hash"]):
        return None
    return row


def verify_pin_login(account_id: str, pin: str) -> dict | None:
    """Returnerer konto-raden ved match, ellers None. Kaster 423 ved aktiv lockout, 403 hvis
    kontoen er deaktivert."""
    row = state_store.get_account(account_id)
    if not row or not row["pin_hash"]:
        return None
    _reject_if_inactive(row)
    if row.get("locked_until"):
        locked_until = datetime.fromisoformat(row["locked_until"].replace("Z", "+00:00"))
        if locked_until > datetime.now(UTC):
            raise HTTPException(
                status_code=status.HTTP_423_LOCKED,
                detail="For mange feil PIN-forsøk. Prøv igjen senere.",
            )
    if not _pwd_context.verify(pin, row["pin_hash"]):
        state_store.record_account_pin_failure(
            account_id, max_attempts=_PIN_MAX_ATTEMPTS, lockout_minutes=_PIN_LOCKOUT_MINUTES
        )
        return None
    state_store.reset_account_pin_failures(account_id)
    return row


async def create_owner_account(
    system_id: str, username: str, password: str, display_name: str | None
) -> AccountSummary:
    """Førstegangsoppsett - kallbart uten token, men kun så lenge systemet ikke har en
    eierkonto fra før (se `has_owner_account`). Dette er nøyaktig "fortsett uten konto"-flyten:
    appen kan settes opp fullt ut uten at noen cloud-konto noensinne er involvert."""
    if state_store.has_owner_account(system_id):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Dette systemet har allerede en eierkonto",
        )
    if state_store.get_account_by_username(username):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Brukernavnet er allerede i bruk")
    row = state_store.create_account(
        account_id=f"acc-{uuid4().hex[:12]}",
        system_id=system_id,
        display_name=display_name or username,
        role="admin",
        credential_type="password",
        username=username,
        password_hash=hash_password(password),
        pin_hash=None,
        permissions=["*"],
        is_owner=True,
    )
    # Cloud-hook - i dag en no-op-stub (se cloud_connector.py), men kallet er på plass slik at
    # resten av kontoflyten ikke må endres når cloud faktisk finnes.
    await cloud_connector.sync_user(row["id"], {"role": "admin", "account_type": "local"})
    return _to_summary(row)


async def create_member_account(
    system_id: str, display_name: str, pin: str, role: str, permissions: list[str]
) -> AccountSummary:
    row = state_store.create_account(
        account_id=f"acc-{uuid4().hex[:12]}",
        system_id=system_id,
        display_name=display_name,
        role=role,
        credential_type="pin",
        username=None,
        password_hash=None,
        pin_hash=hash_pin(pin),
        permissions=permissions,
    )
    await cloud_connector.sync_user(row["id"], {"role": role, "account_type": "local"})
    return _to_summary(row)


def list_accounts(system_id: str) -> list[AccountSummary]:
    return [_to_summary(row) for row in state_store.list_accounts(system_id)]


def list_profiles(system_id: str) -> list[AccountProfile]:
    return [
        _to_profile(row) for row in state_store.list_accounts(system_id) if row["is_active"]
    ]


def get_account_summary(account_id: str) -> AccountSummary | None:
    row = state_store.get_account(account_id)
    return _to_summary(row) if row else None


def _get_row_or_404(account_id: str) -> dict:
    row = state_store.get_account(account_id)
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Fant ikke kontoen")
    return row


def delete_account(system_id: str, account_id: str) -> bool:
    row = state_store.get_account(account_id)
    if not row or row["system_id"] != system_id:
        return False
    if row["is_owner"]:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Kan ikke slette eierkontoen")
    return state_store.delete_account(account_id)


def delete_own_account(account_id: str) -> None:
    """Selvbetjent sletting fra "Min konto" - se `delete_account` for admin-sletting av andre.
    Eier må overføre eierskapet videre først (`transfer_ownership`), samme regel som over."""
    row = _get_row_or_404(account_id)
    if row["is_owner"]:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Overfør eierskap til en annen konto før du kan slette din egen konto",
        )
    if row["avatar_path"] and os.path.exists(row["avatar_path"]):
        os.remove(row["avatar_path"])
    state_store.delete_account(account_id)


def require_manage_accounts(account: AccountSummary) -> None:
    if (
        not account.is_owner
        and account.role != "admin"
        and "accounts:manage" not in account.permissions
        and "*" not in account.permissions
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Mangler tilgang til å administrere kontoer",
        )


def require_manage_devices(account: AccountSummary) -> None:
    """Legge til (pare) enheter åpner Zigbee-nettverket for join - forbeholdt eier/admin eller
    eksplisitt `devices:manage`-permission. Barn/gjest skal ikke kunne gjøre det."""
    if (
        not account.is_owner
        and account.role != "admin"
        and "devices:manage" not in account.permissions
        and "*" not in account.permissions
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Mangler tilgang til å legge til enheter",
        )


def update_profile(account_id: str, fields: dict) -> AccountSummary:
    """`PATCH /accounts/me` - navn/språk. `fields` kommer fra `ProfileUpdateRequest`, allerede
    filtrert til kun de feltene som faktisk ble sendt (`exclude_unset`, se main.py)."""
    updated = state_store.update_account(account_id, fields)
    if not updated:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Fant ikke kontoen")
    return _to_summary(updated)


def change_password(account_id: str, current_password: str, new_password: str) -> AccountSummary:
    row = _get_row_or_404(account_id)
    if not row["password_hash"]:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Kontoen har ikke passord fra før - be en admin sette opp overføring av eierskap først",
        )
    if not _pwd_context.verify(current_password, row["password_hash"]):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Feil nåværende passord")
    updated = state_store.update_account(account_id, {"password_hash": hash_password(new_password)})
    return _to_summary(updated)


def change_pin(account_id: str, current_pin: str, new_pin: str) -> AccountSummary:
    row = _get_row_or_404(account_id)
    if not row["pin_hash"]:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Kontoen har ikke PIN fra før")
    if not _pwd_context.verify(current_pin, row["pin_hash"]):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Feil nåværende PIN")
    updated = state_store.update_account(account_id, {"pin_hash": hash_pin(new_pin)})
    return _to_summary(updated)


def set_active(acting_account: AccountSummary, target_account_id: str, is_active: bool) -> AccountSummary:
    require_manage_accounts(acting_account)
    row = _get_row_or_404(target_account_id)
    if row["is_owner"]:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Kan ikke deaktivere eierkontoen")
    if row["id"] == acting_account.id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Kan ikke deaktivere din egen konto")
    updated = state_store.update_account(target_account_id, {"is_active": is_active})
    return _to_summary(updated)


def update_role(acting_account: AccountSummary, target_account_id: str, role: str) -> AccountSummary:
    """Endrer rolle-visningsnivået (`admin`/`user`/`child`/`guest`) - se moduldoc. Eierkontoen
    må beholde `role="admin"` (den eneste koblingen som fortsatt håndheves mellom `is_owner` og
    `role` - resten er fri), bruk `transfer_ownership` for å flytte selve eierskapet."""
    require_manage_accounts(acting_account)
    row = _get_row_or_404(target_account_id)
    if row["is_owner"] and role != "admin":
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Eierkontoen må ha rollen admin")
    updated = state_store.update_account(target_account_id, {"role": role})
    return _to_summary(updated)


def update_permissions(
    acting_account: AccountSummary, target_account_id: str, permissions: list[str]
) -> AccountSummary:
    """Setter kontoens fulle `permissions`-liste, f.eks. `room:<roomId>`-strenger fra appens
    "Rettigheter"-undermeny (se moduldoc: lagres, men håndheves ikke av andre ruter ennå)."""
    require_manage_accounts(acting_account)
    updated = state_store.update_account(target_account_id, {"permissions": permissions})
    if not updated:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Fant ikke kontoen")
    return _to_summary(updated)


async def transfer_ownership(
    current_account: AccountSummary, target_account_id: str, new_username: str, new_password: str
) -> AccountSummary:
    """Gir `target_account_id` et passord (i tillegg til evt. eksisterende PIN - se moduldoc) og
    flytter `is_owner` dit. `current_account` beholder rollen sin (typisk admin) og sine
    eksisterende credentials - kun eier-flagget flyttes, ingenting slettes."""
    if not current_account.is_owner:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Kun eier kan overføre eierskap")
    if target_account_id == current_account.id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Kan ikke overføre eierskap til deg selv")

    target = _get_row_or_404(target_account_id)
    existing_username_owner = state_store.get_account_by_username(new_username)
    if existing_username_owner and existing_username_owner["id"] != target["id"]:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Brukernavnet er allerede i bruk")

    updated_target = state_store.update_account(
        target["id"],
        {
            "role": "admin",
            "is_owner": True,
            "username": new_username,
            "password_hash": hash_password(new_password),
            "credential_type": "password",
            "permissions": ["*"],
        },
    )
    state_store.update_account(current_account.id, {"is_owner": False})

    await cloud_connector.sync_user(updated_target["id"], {"role": "admin", "account_type": "local"})
    return _to_summary(updated_target)


def save_avatar(account_id: str, content: bytes, content_type: str) -> AccountSummary:
    ext = _AVATAR_CONTENT_TYPES.get(content_type)
    if not ext:
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail="Kun JPEG/PNG/WebP støttes for profilbilde",
        )
    if len(content) > _MAX_AVATAR_BYTES:
        raise HTTPException(status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, detail="Bildet er for stort (maks 2 MB)")
    _get_row_or_404(account_id)

    os.makedirs(_AVATAR_DIR, exist_ok=True)
    # Fjern et tidligere bilde med annen filendelse, så bytte av filtype ikke etterlater seg
    # foreldreløse filer.
    for other_ext in _AVATAR_CONTENT_TYPES.values():
        stale_path = os.path.join(_AVATAR_DIR, f"{account_id}.{other_ext}")
        if os.path.exists(stale_path):
            os.remove(stale_path)

    file_path = os.path.join(_AVATAR_DIR, f"{account_id}.{ext}")
    with open(file_path, "wb") as avatar_file:
        avatar_file.write(content)

    updated = state_store.update_account(account_id, {"avatar_path": file_path})
    return _to_summary(updated)


def delete_avatar(account_id: str) -> AccountSummary:
    row = _get_row_or_404(account_id)
    if row["avatar_path"] and os.path.exists(row["avatar_path"]):
        os.remove(row["avatar_path"])
    updated = state_store.update_account(account_id, {"avatar_path": None})
    return _to_summary(updated)


def get_avatar_file_path(account_id: str) -> str | None:
    row = state_store.get_account(account_id)
    if not row or not row["avatar_path"] or not os.path.exists(row["avatar_path"]):
        return None
    return row["avatar_path"]
