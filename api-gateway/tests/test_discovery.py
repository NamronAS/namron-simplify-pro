import tempfile
import unittest
from pathlib import Path

import app.main as main
from app import accounts, discovery
from app.state_store import GatewayStateStore


class FakeService:
    def __init__(self, name: str, properties: dict, addresses: list[str], port: int) -> None:
        self.name = name
        self.properties = properties
        self.addresses = addresses
        self.port = port


class FakeZeroconf:
    def __init__(self, collide: bool = False) -> None:
        self.collide = collide
        self.calls: list[tuple[str, str]] = []
        self.closed = False

    async def async_register_service(self, info, allow_name_change=False):
        if self.collide and allow_name_change:
            # Slik zeroconf gjør det: navnet endres på selve info-objektet.
            info.name = info.name.replace("._simplify", " (2)._simplify")
        self.calls.append(("register", info.name))

    async def async_update_service(self, info):
        self.calls.append(("update", info.name))

    async def async_unregister_service(self, info):
        self.calls.append(("unregister", info.name))

    async def async_close(self):
        self.closed = True


def _fake_build(info, properties, addresses, *, name):
    return FakeService(name, properties, addresses, info.port)


class BuildInfoTests(unittest.TestCase):
    def test_new_until_owner_exists(self):
        info = discovery.build_info(installation_id="inst_abc", owner_exists=False, sw_version="0.1.0", serial=None)
        self.assertEqual(info.state, "new")
        info = discovery.build_info(installation_id="inst_abc", owner_exists=True, sw_version="0.1.0", serial=None)
        self.assertEqual(info.state, "ready")

    def test_name_uses_last_four_of_serial(self):
        info = discovery.build_info(
            installation_id="inst_abc", owner_exists=True, sw_version="0.1.0", serial="10000000a1b2c3d4"
        )
        self.assertEqual(info.name, "Simplify Pro C3D4")

    def test_name_falls_back_to_installation_id(self):
        a = discovery.build_info(installation_id="inst_a", owner_exists=True, sw_version="0.1.0", serial=None)
        b = discovery.build_info(installation_id="inst_b", owner_exists=True, sw_version="0.1.0", serial=None)
        self.assertRegex(a.name, r"^Simplify Pro [0-9A-F]{4}$")
        self.assertNotEqual(a.name, b.name)

    def test_txt_contains_no_personal_data_and_fits(self):
        info = discovery.build_info(installation_id="inst_" + "f" * 32, owner_exists=True, sw_version="0.1.0", serial=None)
        txt = discovery.txt_properties(info)
        self.assertEqual(set(txt), {"v", "id", "st", "api", "md"})
        self.assertLess(sum(len(k) + len(v) + 2 for k, v in txt.items()), 200)

    def test_txt_announces_tls_port_when_enabled(self):
        info = discovery.build_info(
            installation_id="inst_a", owner_exists=True, sw_version="0.1.0", serial=None, tls_port=8443,
            tls_spki_sha256="abc",
        )
        self.assertEqual(discovery.txt_properties(info)["tls"], "8443")


class AdvertiserTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.owner_exists = False
        self.addresses = ["192.168.1.20"]
        self.zc = FakeZeroconf()
        self._orig_build = discovery._build_service_info
        discovery._build_service_info = _fake_build
        self.adv = discovery.DiscoveryAdvertiser(
            lambda: discovery.build_info(
                installation_id="inst_x", owner_exists=self.owner_exists, sw_version="0.1.0", serial="ABCD1234"
            ),
            address_provider=lambda: list(self.addresses),
            zeroconf_factory=lambda: self.zc,
            refresh_interval=3600,
        )

    async def asyncTearDown(self):
        await self.adv.stop()
        discovery._build_service_info = self._orig_build

    async def test_refresh_is_noop_before_start(self):
        await self.adv.refresh()
        self.assertEqual(self.zc.calls, [])

    async def test_register_then_update_only_on_change(self):
        await self.adv.start()
        self.assertEqual(self.zc.calls, [("register", "Simplify Pro 1234._simplify._tcp.local.")])
        self.assertEqual(self.adv._service.properties["st"], "new")

        await self.adv.refresh()
        self.assertEqual(len(self.zc.calls), 1, "uendret annonse skal ikke sendes på nytt")

        self.owner_exists = True
        await self.adv.refresh()
        self.assertEqual(self.zc.calls[-1][0], "update")
        self.assertEqual(self.adv._service.properties["st"], "ready")

        self.addresses = ["192.168.1.99"]
        await self.adv.refresh()
        self.assertEqual(self.zc.calls[-1][0], "update")
        self.assertEqual(self.adv._service.addresses, ["192.168.1.99"])

    async def test_keeps_collision_renamed_name_on_update(self):
        self.zc.collide = True
        await self.adv.start()
        self.owner_exists = True
        await self.adv.refresh()
        self.assertEqual(self.zc.calls[-1], ("update", "Simplify Pro 1234 (2)._simplify._tcp.local."))

    async def test_waits_for_network_then_withdraws_when_lost(self):
        self.addresses = []
        await self.adv.start()
        self.assertEqual(self.zc.calls, [])

        self.addresses = ["10.0.0.5"]
        await self.adv.refresh()
        self.assertEqual(self.zc.calls[-1][0], "register")

        self.addresses = []
        await self.adv.refresh()
        self.assertEqual(self.zc.calls[-1][0], "unregister")

        self.addresses = ["10.0.0.6"]
        await self.adv.refresh()
        self.assertEqual(self.zc.calls[-1][0], "register")

    async def test_zeroconf_errors_do_not_propagate(self):
        async def boom(*_args, **_kwargs):
            raise OSError("multicast not available")

        self.zc.async_register_service = boom
        await self.adv.start()  # skal ikke kaste
        self.assertIsNone(self.adv.published_name)

    async def test_stop_unregisters_and_closes(self):
        await self.adv.start()
        await self.adv.stop()
        self.assertEqual(self.zc.calls[-1][0], "unregister")
        self.assertTrue(self.zc.closed)


class DiscoveryRouteTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        store = GatewayStateStore(str(Path(self._tmp.name) / "gateway.db"))
        self._orig = (main.state_store, accounts.state_store)
        main.state_store = store
        accounts.state_store = store

    def tearDown(self):
        main.state_store, accounts.state_store = self._orig
        self._tmp.cleanup()

    async def test_discovery_route_flips_to_ready_after_owner_setup(self):
        before = await main.get_discovery_info()
        self.assertEqual(before.state, "new")
        self.assertTrue(before.installation_id.startswith("inst_"))

        await main.setup_owner_account(
            accounts.OwnerSetupRequest(
                username="eier",
                password="hemmelig-passord-1",
                display_name="Eier",
                claim_token=main.claim_manager.ensure_code(),
            )
        )
        after = await main.get_discovery_info()
        self.assertEqual(after.state, "ready")
        self.assertEqual(after.installation_id, before.installation_id, "installation_id må være stabil")
        self.assertNotIn("Eier", after.model_dump_json())


class InstallationIdTests(unittest.TestCase):
    def test_persists_across_store_instances(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "gateway.db")
            first = GatewayStateStore(path).get_or_create_installation_id()
            self.assertEqual(GatewayStateStore(path).get_or_create_installation_id(), first)


if __name__ == "__main__":
    unittest.main()
