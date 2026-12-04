import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

from fastapi import HTTPException
from fastapi.security import OAuth2PasswordRequestForm

import app.accounts as accounts
import app.auth as auth
import app.main as main
from app.state_store import GatewayStateStore


class RefreshTokenTests(unittest.IsolatedAsyncioTestCase):
    """Appen skal holde seg innlogget så lenge den brukes: kort access-token + refresh-token med
    glidende levetid, som kun forsvinner ved manuell utlogging, lang inaktivitet eller når
    kontoen slettes/deaktiveres."""

    async def asyncSetUp(self) -> None:
        self._tmp_dir = tempfile.TemporaryDirectory()
        self._original_main_store = main.state_store
        self._original_accounts_store = accounts.state_store
        self.store = GatewayStateStore(db_path=str(Path(self._tmp_dir.name) / "gateway.db"))
        main.state_store = self.store
        accounts.state_store = self.store
        self.owner = await main.setup_owner_account(
            accounts.OwnerSetupRequest(
                username="pal",
                password="riktig-hest-batteri",
                display_name="Pål",
                claim_token=main.claim_manager.ensure_code(),
            )
        )

    async def asyncTearDown(self) -> None:
        main.state_store = self._original_main_store
        accounts.state_store = self._original_accounts_store
        self._tmp_dir.cleanup()

    async def _login(self) -> dict:
        return await auth.login(OAuth2PasswordRequestForm(username="pal", password="riktig-hest-batteri"))

    async def test_login_returns_refresh_token(self):
        tokens = await self._login()
        self.assertTrue(tokens["refresh_token"])
        self.assertEqual(tokens["refresh_expires_in"], auth.REFRESH_TOKEN_IDLE_DAYS * 24 * 3600)

    async def test_refresh_issues_new_access_token_for_same_account(self):
        tokens = await self._login()
        refreshed = await auth.refresh(auth.RefreshRequest(refresh_token=tokens["refresh_token"]))
        self.assertEqual(await auth.get_current_user(refreshed["access_token"]), self.owner.id)
        self.assertEqual(refreshed["refresh_token"], tokens["refresh_token"])

    async def test_unknown_refresh_token_is_rejected(self):
        with self.assertRaises(HTTPException) as ctx:
            await auth.refresh(auth.RefreshRequest(refresh_token="finnes-ikke"))
        self.assertEqual(ctx.exception.status_code, 401)

    async def test_logout_revokes_refresh_token(self):
        tokens = await self._login()
        await auth.logout(auth.RefreshRequest(refresh_token=tokens["refresh_token"]))
        with self.assertRaises(HTTPException):
            await auth.refresh(auth.RefreshRequest(refresh_token=tokens["refresh_token"]))

    async def test_idle_expired_refresh_token_is_rejected(self):
        tokens = await self._login()
        token_hash = auth._hash_refresh_token(tokens["refresh_token"])
        # Simulerer at appen ikke har vært brukt på lenge: siste bruk satte utløpet i fortiden.
        self.assertEqual(self.store.use_refresh_token(token_hash, timedelta(seconds=-1)), self.owner.id)
        with self.assertRaises(HTTPException):
            await auth.refresh(auth.RefreshRequest(refresh_token=tokens["refresh_token"]))

    async def test_refresh_rejected_for_deactivated_account(self):
        member = await main.create_member_account(
            accounts.MemberCreateRequest(display_name="Barn", pin="1234", role="child", permissions=[]),
            account=self.owner,
        )
        tokens = await auth.login_with_pin(accounts.PinLoginRequest(account_id=member.id, pin="1234"))
        self.store.update_account(member.id, {"is_active": False})
        with self.assertRaises(HTTPException):
            await auth.refresh(auth.RefreshRequest(refresh_token=tokens["refresh_token"]))

    async def test_login_with_account_id_and_password(self):
        tokens = await auth.login_with_account_password(
            auth.AccountPasswordLoginRequest(account_id=self.owner.id, password="riktig-hest-batteri")
        )
        self.assertEqual(await auth.get_current_user(tokens["access_token"]), self.owner.id)
        with self.assertRaises(HTTPException) as ctx:
            await auth.login_with_account_password(
                auth.AccountPasswordLoginRequest(account_id=self.owner.id, password="feil")
            )
        self.assertEqual(ctx.exception.status_code, 401)
