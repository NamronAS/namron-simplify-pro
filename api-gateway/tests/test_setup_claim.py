import os
import ssl
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from cryptography import x509
from fastapi import HTTPException

import app.main as main
from app import accounts, local_tls, setup_claim
from app.state_store import GatewayStateStore


class ClaimManagerTests(unittest.TestCase):
    def setUp(self):
        self.now = 1000.0
        self.manager = setup_claim.ClaimManager(code_factory=lambda: "ABCD-EFGH", clock=lambda: self.now)

    def test_code_format_and_alphabet(self):
        for _ in range(50):
            code = setup_claim.generate_code()
            self.assertRegex(code, r"^[0-9A-HJKMNP-TV-Z]{4}-[0-9A-HJKMNP-TV-Z]{4}$")

    def test_accepts_code_regardless_of_formatting(self):
        self.manager.ensure_code()
        for presented in ("ABCD-EFGH", "abcd efgh", "abcdefgh"):
            self.manager.verify(presented)

    def test_confusable_letters_are_normalised(self):
        manager = setup_claim.ClaimManager(code_factory=lambda: "A0B1-C1D2")
        manager.ensure_code()
        manager.verify("aobi-cld2")

    def test_rejects_missing_and_wrong_code(self):
        self.manager.ensure_code()
        for presented in (None, "", "ABCD-EFGX"):
            with self.assertRaises(setup_claim.ClaimError) as ctx:
                self.manager.verify(presented)
            self.assertEqual(ctx.exception.status_code, 403)

    def test_locks_out_after_max_attempts_then_recovers(self):
        self.manager.ensure_code()
        for _ in range(setup_claim.MAX_ATTEMPTS):
            with self.assertRaises(setup_claim.ClaimError):
                self.manager.verify("WRONG")
        with self.assertRaises(setup_claim.ClaimError) as ctx:
            self.manager.verify("ABCD-EFGH")  # selv riktig kode avvises under utestengning
        self.assertEqual(ctx.exception.status_code, 429)

        self.now += setup_claim.LOCKOUT_SECONDS + 1
        self.manager.verify("ABCD-EFGH")

    def test_consumed_code_never_works_again(self):
        self.manager.ensure_code()
        self.manager.consume()
        self.assertFalse(self.manager.active)
        manager2_code = self.manager.ensure_code()  # ny kode genereres ved behov
        self.assertEqual(manager2_code, "ABCD-EFGH")  # (fast fabrikk i testen)

    def test_preset_code_from_environment(self):
        with patch.dict(os.environ, {"GATEWAY_CLAIM_TOKEN": "FACT-0RY1"}):
            manager = setup_claim.ClaimManager()
            self.assertEqual(manager.ensure_code(), "FACT-0RY1")

    def test_not_required_when_disabled(self):
        with patch.dict(os.environ, {"GATEWAY_CLAIM_REQUIRED": "false"}):
            self.manager.verify(None)

    def test_claim_uri_and_qr(self):
        uri = setup_claim.claim_uri(
            installation_id="inst_a", code="ABCD-EFGH", spki_sha256="fp123", host="192.168.1.20:8443"
        )
        parsed = urlparse(uri)
        self.assertEqual((parsed.scheme, parsed.netloc), ("simplify", "claim"))
        self.assertEqual(
            {k: v[0] for k, v in parse_qs(parsed.query).items()},
            {"v": "1", "id": "inst_a", "t": "ABCDEFGH", "fp": "fp123", "h": "192.168.1.20:8443"},
        )
        lines = setup_claim.render_qr(uri)
        self.assertGreater(len(lines), 10)
        self.assertEqual(len({len(line) for line in lines}), 1, "QR-linjene må være like brede")


class LocalTlsTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name) / "tls"

    def tearDown(self):
        self._tmp.cleanup()

    def test_generates_once_and_keeps_fingerprint(self):
        first = local_tls.ensure_tls_material(common_name="simplify-pro-abcd.local", tls_dir=self.dir)
        self.assertTrue(first.generated)
        self.assertEqual(oct(os.stat(first.key_file).st_mode & 0o777), "0o600")
        second = local_tls.ensure_tls_material(common_name="simplify-pro-abcd.local", tls_dir=self.dir)
        self.assertEqual(first.spki_sha256, second.spki_sha256)

    def test_renewed_certificate_keeps_pinned_key(self):
        first = local_tls.ensure_tls_material(common_name="a.local", tls_dir=self.dir)
        Path(first.cert_file).unlink()  # f.eks. utløpt / slettet sertifikat
        second = local_tls.ensure_tls_material(common_name="b.local", tls_dir=self.dir)
        self.assertEqual(first.spki_sha256, second.spki_sha256)

    def test_material_loads_into_an_ssl_context(self):
        material = local_tls.ensure_tls_material(common_name="a.local", tls_dir=self.dir)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(material.cert_file, material.key_file)

    def test_operator_supplied_certificate(self):
        own = local_tls.ensure_tls_material(common_name="own.example", tls_dir=Path(self._tmp.name) / "own")
        with patch.dict(os.environ, {"GATEWAY_TLS_CERT_FILE": own.cert_file, "GATEWAY_TLS_KEY_FILE": own.key_file}):
            material = local_tls.ensure_tls_material(common_name="ignored", tls_dir=self.dir)
        self.assertFalse(material.generated)
        self.assertEqual(material.spki_sha256, own.spki_sha256)
        self.assertFalse(self.dir.exists(), "ingenting skal genereres når operatøren har eget sertifikat")

    def test_fingerprint_is_compact_base64url(self):
        material = local_tls.ensure_tls_material(common_name="a.local", tls_dir=self.dir)
        cert = x509.load_pem_x509_certificate(Path(material.cert_file).read_bytes())
        self.assertEqual(local_tls.spki_fingerprint(cert), material.spki_sha256)
        self.assertRegex(material.spki_sha256, r"^[A-Za-z0-9_-]{43}$")


class SetupRouteTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        store = GatewayStateStore(str(Path(self._tmp.name) / "gateway.db"))
        self._orig = (main.state_store, accounts.state_store, main.claim_manager)
        main.state_store = store
        accounts.state_store = store
        main.claim_manager = setup_claim.ClaimManager(code_factory=lambda: "ABCD-EFGH")

    def tearDown(self):
        main.state_store, accounts.state_store, main.claim_manager = self._orig
        self._tmp.cleanup()

    def _request(self, token):
        return accounts.OwnerSetupRequest(username="eier", password="hemmelig-passord-1", claim_token=token)

    async def test_setup_without_code_is_rejected(self):
        with self.assertRaises(HTTPException) as ctx:
            await main.setup_owner_account(self._request(None))
        self.assertEqual(ctx.exception.status_code, 403)
        self.assertFalse((await main.get_account_setup_status()).owner_exists)

    async def test_setup_with_code_succeeds_and_consumes_it(self):
        status = await main.get_account_setup_status()
        self.assertTrue(status.claim_required)
        await main.setup_owner_account(self._request("abcd-efgh"))
        self.assertTrue((await main.get_account_setup_status()).owner_exists)
        self.assertFalse(main.claim_manager.active)

    async def test_second_setup_gives_409_without_burning_attempts(self):
        await main.setup_owner_account(self._request("ABCD-EFGH"))
        for _ in range(setup_claim.MAX_ATTEMPTS + 2):
            with self.assertRaises(HTTPException) as ctx:
                await main.setup_owner_account(self._request("WRONG"))
            self.assertEqual(ctx.exception.status_code, 409)


if __name__ == "__main__":
    unittest.main()
