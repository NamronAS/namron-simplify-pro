"""
JWT-basert autentisering for API Gateway (ticket 0.6).

Token-utstedelse (`/auth/token`, `/auth/token/pin`) lever her siden begge er kallbare uten et
gyldig token fra før. Selve kontodataene/forretningslogikken (opprettelse, PIN-lockout,
permissions) ligger i `app/accounts.py` - denne modulen sjekker først mot den ekte
accounts-tabellen, og faller kun tilbake til det gamle miljøvariabel-innloggede oppsettet
(`GATEWAY_USERNAME`/`GATEWAY_PASSWORD*`) som et drift-/recovery-snarvei utenom accounts-tabellen,
samme ånd som "HA-credentials reservert for drift" i docs/api/app_api.md#security-model - ikke
appens vanlige sluttbrukervei lenger.
"""
import os
from datetime import datetime, timedelta, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm
from jose import JWTError, jwt
from passlib.context import CryptContext

from app import accounts

JWT_SECRET = os.environ.get("JWT_SECRET", "change-me-in-production")
JWT_ALGORITHM = "HS256"
JWT_EXPIRE_MINUTES = int(os.environ.get("JWT_EXPIRE_MINUTES", "60"))

_GATEWAY_USERNAME = os.environ.get("GATEWAY_USERNAME", "admin")
_GATEWAY_PASSWORD_HASH = os.environ.get("GATEWAY_PASSWORD_HASH", "")
_GATEWAY_PASSWORD_PLAIN = os.environ.get("GATEWAY_PASSWORD", "")

_pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/auth/token")

router = APIRouter(prefix="/auth", tags=["auth"])


def _verify_legacy_password(plain: str) -> bool:
    if _GATEWAY_PASSWORD_HASH:
        return _pwd_context.verify(plain, _GATEWAY_PASSWORD_HASH)
    # Klartekst-fallback for lokal Sprint 0-utvikling – ikke bruk i produksjon.
    return bool(_GATEWAY_PASSWORD_PLAIN) and plain == _GATEWAY_PASSWORD_PLAIN


def create_access_token(subject: str) -> str:
    expire = datetime.now(timezone.utc) + timedelta(minutes=JWT_EXPIRE_MINUTES)
    return jwt.encode({"sub": subject, "exp": expire}, JWT_SECRET, algorithm=JWT_ALGORITHM)


def _token_response(subject: str) -> dict:
    return {
        "access_token": create_access_token(subject),
        "token_type": "bearer",
        "expires_in": JWT_EXPIRE_MINUTES * 60,
    }


async def get_current_user(token: Annotated[str, Depends(oauth2_scheme)]) -> str:
    exc = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Ugyldig eller utløpt token",
        headers={"WWW-Authenticate": "Bearer"},
    )
    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
        subject: str | None = payload.get("sub")
        if not subject:
            raise exc
        return subject
    except JWTError:
        raise exc


async def get_current_account(user_id: Annotated[str, Depends(get_current_user)]) -> accounts.AccountSummary:
    """Slår opp den fulle kontoen (rolle/permissions) for gjeldende token.

    Faller tilbake til en syntetisk full-tilgang-konto når subject ikke finnes i
    accounts-tabellen - det betyr at token ble utstedt via det gamle
    GATEWAY_USERNAME/PASSWORD-drift-sporet (se modulens docstring), som skal beholde samme
    fulle tilgang som før accounts-tabellen fantes.
    """
    summary = accounts.get_account_summary(user_id)
    if summary:
        return summary
    return accounts.AccountSummary(
        id=user_id,
        display_name=user_id,
        role="admin",
        is_owner=True,
        credential_type="password",
        account_type="local",
        permissions=["*"],
    )


@router.post("/token", summary="Logg inn med brukernavn/passord (eierkonto) og få Bearer-token")
async def login(form: Annotated[OAuth2PasswordRequestForm, Depends()]) -> dict:
    """
    Standard OAuth2 password flow. Sjekker først mot en ekte eierkonto i accounts-tabellen;
    faller tilbake til GATEWAY_USERNAME/PASSWORD-drift-sporet (se modulens docstring) kun hvis
    ingen match der. Flutter-appen bruker dette for å få JWT - lagres og sendes som
    `Authorization: Bearer <token>` på alle videre kall.
    """
    account = accounts.verify_password_login(form.username, form.password)
    if account:
        return _token_response(account["id"])

    if form.username == _GATEWAY_USERNAME and _verify_legacy_password(form.password):
        return _token_response(form.username)

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Feil brukernavn eller passord",
        headers={"WWW-Authenticate": "Bearer"},
    )


@router.post("/token/pin", summary="Logg inn med PIN (barn-/gjestekonto) og få Bearer-token")
async def login_with_pin(body: accounts.PinLoginRequest) -> dict:
    """PIN-basert innlogging for `role="member"`-kontoer (barn/gjest) - egen profilvelger i
    appen viser kontoene fra `GET /accounts` og lar brukeren taste PIN for sin egen konto,
    fremfor brukernavn/passord-skjemaet eierkontoen bruker."""
    account = accounts.verify_pin_login(body.account_id, body.pin)
    if not account:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Feil PIN",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return _token_response(account["id"])
