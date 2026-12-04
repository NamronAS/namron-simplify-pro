import tempfile
import unittest
from pathlib import Path

from fastapi import HTTPException
from fastapi.security import OAuth2PasswordRequestForm

import app.accounts as accounts
import app.auth as auth
import app.main as main
from app.state_store import GatewayStateStore


class AccountsRouteTests(unittest.IsolatedAsyncioTestCase):
    """Dekker den lokale konto-/innloggingsflyten (se app/accounts.py og
    docs/api/user-accounts-and-connectivity-proposal.md i app-repoet): eierkonto opprettes én
    gang uten cloud ("fortsett uten konto"), barn/gjest-kontoer er PIN-baserte og opprettes av
    en eier/admin. Roller: `admin`/`user`/`child`/`guest`, der nøyaktig én admin-konto per
    system i tillegg er `is_owner=True` (kan overføres, ikke slettes direkte).

    `main.state_store` OG `app.accounts.state_store` må begge pekes til samme midlertidige
    database - de er to separate navnebindinger til (i produksjon) samme singleton, se
    modulenes respektive `from app.state_store import state_store`.
    """

    async def asyncSetUp(self) -> None:
        self._tmp_dir = tempfile.TemporaryDirectory()
        self._original_main_store = main.state_store
        self._original_accounts_store = accounts.state_store
        temp_store = GatewayStateStore(db_path=str(Path(self._tmp_dir.name) / "gateway.db"))
        main.state_store = temp_store
        accounts.state_store = temp_store
        self._original_avatar_dir = accounts._AVATAR_DIR
        accounts._AVATAR_DIR = str(Path(self._tmp_dir.name) / "avatars")

    async def asyncTearDown(self) -> None:
        main.state_store = self._original_main_store
        accounts.state_store = self._original_accounts_store
        accounts._AVATAR_DIR = self._original_avatar_dir
        self._tmp_dir.cleanup()

    async def _make_owner(self, username: str = "pal", password: str = "riktig-hest-batteri", display_name=None):
        return await main.setup_owner_account(
            accounts.OwnerSetupRequest(
                username=username,
                password=password,
                display_name=display_name,
                claim_token=main.claim_manager.ensure_code(),
            )
        )

    async def _make_member(self, owner, display_name="Barn", pin="1234", role="guest", permissions=None):
        return await main.create_member_account(
            accounts.MemberCreateRequest(
                display_name=display_name, pin=pin, role=role, permissions=permissions or []
            ),
            account=owner,
        )

    # --- Eierkonto / førstegangsoppsett ---

    async def test_setup_owner_account_succeeds_without_any_prior_auth(self):
        owner = await self._make_owner()

        self.assertEqual(owner.role, "admin")
        self.assertTrue(owner.is_owner)
        self.assertEqual(owner.credential_type, "password")
        self.assertEqual(owner.permissions, ["*"])

    async def test_setup_owner_account_rejects_second_owner_for_same_system(self):
        await self._make_owner()

        with self.assertRaises(HTTPException) as ctx:
            await main.setup_owner_account(
                accounts.OwnerSetupRequest(username="andre", password="et-annet-passord")
            )
        self.assertEqual(ctx.exception.status_code, 409)

    async def test_login_with_owner_password_issues_token_for_account_id(self):
        owner = await self._make_owner()

        token = await auth.login(
            OAuth2PasswordRequestForm(username="pal", password="riktig-hest-batteri")
        )

        payload = auth.jwt.decode(token["access_token"], auth.JWT_SECRET, algorithms=[auth.JWT_ALGORITHM])
        self.assertEqual(payload["sub"], owner.id)

    async def test_login_with_wrong_password_is_rejected(self):
        await self._make_owner()

        with self.assertRaises(HTTPException) as ctx:
            await auth.login(OAuth2PasswordRequestForm(username="pal", password="feil-passord"))
        self.assertEqual(ctx.exception.status_code, 401)

    async def test_legacy_gateway_credentials_still_work_as_ops_fallback(self):
        auth._GATEWAY_USERNAME = "admin"
        auth._GATEWAY_PASSWORD_PLAIN = "ops-passord"

        token = await auth.login(OAuth2PasswordRequestForm(username="admin", password="ops-passord"))

        payload = auth.jwt.decode(token["access_token"], auth.JWT_SECRET, algorithms=[auth.JWT_ALGORITHM])
        self.assertEqual(payload["sub"], "admin")

    # --- Barn-/gjestekontoer (PIN) ---

    async def test_owner_can_create_and_list_member_accounts(self):
        owner = await self._make_owner()
        member = await self._make_member(owner)

        self.assertEqual(member.role, "guest")
        self.assertFalse(member.is_owner)
        self.assertEqual(member.credential_type, "pin")

        listed = await main.list_accounts(account=owner)
        self.assertEqual({a.id for a in listed}, {owner.id, member.id})

    async def test_member_without_manage_permission_cannot_create_accounts(self):
        owner = await self._make_owner()
        member = await self._make_member(owner, display_name="Gjest", pin="4321")

        with self.assertRaises(HTTPException) as ctx:
            await main.list_accounts(account=member)
        self.assertEqual(ctx.exception.status_code, 403)

    async def test_login_with_pin_issues_token_for_member(self):
        owner = await self._make_owner()
        member = await self._make_member(owner)

        token = await auth.login_with_pin(accounts.PinLoginRequest(account_id=member.id, pin="1234"))

        payload = auth.jwt.decode(token["access_token"], auth.JWT_SECRET, algorithms=[auth.JWT_ALGORITHM])
        self.assertEqual(payload["sub"], member.id)

    async def test_wrong_pin_locks_account_after_max_attempts(self):
        owner = await self._make_owner()
        member = await self._make_member(owner)

        for _ in range(accounts._PIN_MAX_ATTEMPTS):
            result = accounts.verify_pin_login(member.id, "0000")
            self.assertIsNone(result)

        with self.assertRaises(HTTPException) as ctx:
            accounts.verify_pin_login(member.id, "1234")
        self.assertEqual(ctx.exception.status_code, 423)

    async def test_owner_account_cannot_be_deleted(self):
        owner = await self._make_owner()

        with self.assertRaises(HTTPException) as ctx:
            await main.delete_account(owner.id, account=owner)
        self.assertEqual(ctx.exception.status_code, 400)

    async def test_owner_can_delete_member_account(self):
        owner = await self._make_owner()
        member = await self._make_member(owner, display_name="Gjest", pin="4321")

        await main.delete_account(member.id, account=owner)

        self.assertEqual([a.id for a in await main.list_accounts(account=owner)], [owner.id])

    # --- Deaktivering ---

    async def test_deactivated_account_cannot_log_in(self):
        owner = await self._make_owner()
        member = await self._make_member(owner)

        await main.set_account_active(member.id, accounts.ActiveStateRequest(is_active=False), account=owner)

        with self.assertRaises(HTTPException) as ctx:
            accounts.verify_pin_login(member.id, "1234")
        self.assertEqual(ctx.exception.status_code, 403)

    async def test_owner_account_cannot_be_deactivated(self):
        owner = await self._make_owner()

        with self.assertRaises(HTTPException) as ctx:
            await main.set_account_active(owner.id, accounts.ActiveStateRequest(is_active=False), account=owner)
        self.assertEqual(ctx.exception.status_code, 400)

    async def test_owner_can_deactivate_someone_else_but_not_self(self):
        owner = await self._make_owner()
        member = await self._make_member(owner, display_name="Voksen", pin="9999", role="user")

        deactivated = await main.set_account_active(
            member.id, accounts.ActiveStateRequest(is_active=False), account=owner
        )
        self.assertFalse(deactivated.is_active)

        with self.assertRaises(HTTPException) as ctx:
            await main.set_account_active(owner.id, accounts.ActiveStateRequest(is_active=False), account=owner)
        self.assertEqual(ctx.exception.status_code, 400)

    # --- Passord/PIN-bytte ("Min konto") ---

    async def test_change_password_requires_current_password(self):
        owner = await self._make_owner()

        with self.assertRaises(HTTPException) as ctx:
            accounts.change_password(owner.id, "feil-passord", "nytt-passord-123")
        self.assertEqual(ctx.exception.status_code, 401)

        updated = accounts.change_password(owner.id, "riktig-hest-batteri", "nytt-passord-123")
        self.assertEqual(updated.id, owner.id)

        token = await auth.login(OAuth2PasswordRequestForm(username="pal", password="nytt-passord-123"))
        self.assertIsNotNone(token["access_token"])

    async def test_change_pin_requires_current_pin(self):
        owner = await self._make_owner()
        member = await self._make_member(owner)

        with self.assertRaises(HTTPException) as ctx:
            accounts.change_pin(member.id, "0000", "5678")
        self.assertEqual(ctx.exception.status_code, 401)

        accounts.change_pin(member.id, "1234", "5678")
        self.assertIsNotNone(accounts.verify_pin_login(member.id, "5678"))

    # --- Min konto: profil ---

    async def test_update_profile_changes_name_and_language(self):
        owner = await self._make_owner()

        updated = accounts.update_profile(
            owner.id, {"display_name": "Pål H", "preferred_language": "nb", "language_follows_system": False}
        )

        self.assertEqual(updated.display_name, "Pål H")
        self.assertEqual(updated.preferred_language, "nb")
        self.assertFalse(updated.language_follows_system)

    async def test_delete_own_account_blocks_owner_but_allows_member(self):
        owner = await self._make_owner()
        member = await self._make_member(owner)

        with self.assertRaises(HTTPException) as ctx:
            accounts.delete_own_account(owner.id)
        self.assertEqual(ctx.exception.status_code, 400)

        accounts.delete_own_account(member.id)
        self.assertIsNone(accounts.get_account_summary(member.id))

    # --- Avatar ---

    async def test_avatar_round_trip(self):
        owner = await self._make_owner()
        self.assertIsNone(owner.avatar_url)

        updated = accounts.save_avatar(owner.id, b"\xff\xd8\xff-fake-jpeg-bytes", "image/jpeg")
        self.assertIsNotNone(updated.avatar_url)
        self.assertEqual(updated.avatar_url, f"/accounts/{owner.id}/avatar")
        self.assertIsNotNone(accounts.get_avatar_file_path(owner.id))

        deleted = accounts.delete_avatar(owner.id)
        self.assertIsNone(deleted.avatar_url)
        self.assertIsNone(accounts.get_avatar_file_path(owner.id))

    async def test_avatar_rejects_unsupported_content_type(self):
        owner = await self._make_owner()

        with self.assertRaises(HTTPException) as ctx:
            accounts.save_avatar(owner.id, b"not an image", "application/pdf")
        self.assertEqual(ctx.exception.status_code, 415)

    # --- Overføring av eierskap ---

    async def test_transfer_ownership_moves_owner_flag_and_keeps_original_admin(self):
        owner = await self._make_owner()
        member = await self._make_member(owner, display_name="Voksen", pin="5555", role="user")

        new_owner = await accounts.transfer_ownership(owner, member.id, "voksen", "et-nytt-passord")

        self.assertTrue(new_owner.is_owner)
        self.assertEqual(new_owner.role, "admin")
        self.assertEqual(new_owner.credential_type, "password")

        # Målkontoen beholder PIN-en sin i tillegg - credential er løsrevet fra rolle.
        self.assertIsNotNone(accounts.verify_pin_login(member.id, "5555"))
        self.assertIsNotNone(accounts.verify_password_login("voksen", "et-nytt-passord"))

        old_owner = accounts.get_account_summary(owner.id)
        self.assertFalse(old_owner.is_owner)
        # Gammel eier beholder passordet sitt og kan fortsatt logge inn.
        self.assertIsNotNone(accounts.verify_password_login("pal", "riktig-hest-batteri"))

    async def test_only_owner_can_transfer_ownership(self):
        owner = await self._make_owner()
        member = await self._make_member(owner)
        other = await self._make_member(owner, display_name="Annen", pin="6789")

        with self.assertRaises(HTTPException) as ctx:
            await accounts.transfer_ownership(member, other.id, "ny-eier", "et-passord-123")
        self.assertEqual(ctx.exception.status_code, 403)

    async def test_owner_account_cannot_be_deleted_after_transfer_but_new_owner_can(self):
        owner = await self._make_owner()
        member = await self._make_member(owner, role="user")

        new_owner_summary = await accounts.transfer_ownership(owner, member.id, "voksen", "et-nytt-passord")
        new_owner = accounts.get_account_summary(new_owner_summary.id)

        # Den nye eieren kan ikke slettes uten en ny overføring.
        with self.assertRaises(HTTPException) as ctx:
            await main.delete_account(new_owner.id, account=new_owner)
        self.assertEqual(ctx.exception.status_code, 400)

        # Den forrige eieren er nå en vanlig admin-konto og kan slettes av den nye eieren.
        await main.delete_account(owner.id, account=new_owner)
        self.assertIsNone(accounts.get_account_summary(owner.id))

    # --- Rolle-endring ---

    async def test_admin_can_change_member_role(self):
        owner = await self._make_owner()
        member = await self._make_member(owner, role="guest")

        updated = await main.set_account_role(member.id, accounts.RoleUpdateRequest(role="child"), account=owner)

        self.assertEqual(updated.role, "child")

    async def test_owner_account_role_cannot_be_changed_away_from_admin(self):
        owner = await self._make_owner()

        with self.assertRaises(HTTPException) as ctx:
            await main.set_account_role(owner.id, accounts.RoleUpdateRequest(role="user"), account=owner)
        self.assertEqual(ctx.exception.status_code, 400)

    # --- Rettigheter (rom/enheter) ---

    async def test_update_permissions_stores_room_scoped_strings(self):
        owner = await self._make_owner()
        member = await self._make_member(owner)

        updated = accounts.update_permissions(owner, member.id, ["room:stue", "room:kjokken"])

        self.assertEqual(updated.permissions, ["room:stue", "room:kjokken"])

    # --- Uautentiserte hjelperuter for onboarding/profilvelger ---

    async def test_setup_status_reflects_whether_owner_exists(self):
        before = await main.get_account_setup_status()
        self.assertFalse(before.owner_exists)

        await self._make_owner()

        after = await main.get_account_setup_status()
        self.assertTrue(after.owner_exists)

    async def test_profiles_list_omits_role_and_permissions(self):
        owner = await self._make_owner()
        await self._make_member(owner, permissions=["*"])

        profiles = await main.list_account_profiles()

        self.assertEqual({p.display_name for p in profiles}, {owner.display_name, "Barn"})
        for profile in profiles:
            self.assertFalse(hasattr(profile, "permissions"))
            self.assertFalse(hasattr(profile, "role"))

    async def test_profiles_list_hides_deactivated_accounts(self):
        owner = await self._make_owner()
        member = await self._make_member(owner)
        await main.set_account_active(member.id, accounts.ActiveStateRequest(is_active=False), account=owner)

        profiles = await main.list_account_profiles()

        self.assertEqual({p.id for p in profiles}, {owner.id})

    # --- /me og /accounts/me ---

    async def test_get_me_reflects_account_display_name(self):
        owner = await self._make_owner(display_name="Pål")

        profile = await main.get_me(user=owner.id)

        self.assertEqual(profile.id, owner.id)
        self.assertEqual(profile.display_name, "Pål")

    async def test_get_me_reflects_avatar_url(self):
        owner = await self._make_owner()
        self.assertIsNone((await main.get_me(user=owner.id)).avatar_url)

        accounts.save_avatar(owner.id, b"\xff\xd8\xff-fake-jpeg-bytes", "image/jpeg")

        profile = await main.get_me(user=owner.id)
        self.assertEqual(profile.avatar_url, f"/accounts/{owner.id}/avatar")

    async def test_get_my_account_returns_full_summary(self):
        owner = await self._make_owner()

        summary = await main.get_my_account(account=owner)

        self.assertEqual(summary.id, owner.id)
        self.assertTrue(summary.is_owner)


if __name__ == "__main__":
    unittest.main()
