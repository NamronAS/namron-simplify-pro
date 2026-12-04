"""Push-varsler fra automasjoner: kompilering til `simplify_notification`-hendelsen, lokal
lagring, videresending via CloudConnector og lytterens gjenoppkobling (se app/notifications.py)."""
import asyncio
import tempfile
import unittest
from pathlib import Path

from app.automation_compiler import NOTIFICATION_EVENT_TYPE, CompileContext, compile_automation
from app.notifications import NotificationListener, handle_notification_event
from app.state_store import GatewayStateStore


class _RecordingConnector:
    def __init__(self, fail: bool = False) -> None:
        self.events: list[tuple[str, str, dict]] = []
        self._fail = fail

    async def publish_event(self, installation_id, event_type, payload):
        self.events.append((installation_id, event_type, payload))
        if self._fail:
            raise RuntimeError("sky nede")
        return {"ack": True}


def _event(**data) -> dict:
    return {"event_type": NOTIFICATION_EVENT_TYPE, "data": data}


class CompileTests(unittest.TestCase):
    def test_push_notification_compiles_to_event_with_origin(self):
        ctx = CompileContext(automation_id="aut_1", system_id="system-primary")
        config = compile_automation(
            {"trigger": {"type": "manual"}, "action_true": [{"type": "push_notification", "title": "Hei", "body": "Døra er åpen"}]},
            ctx,
            alias="Test",
        )
        [action] = config["actions"]
        self.assertEqual(action["event"], NOTIFICATION_EVENT_TYPE)
        self.assertEqual(
            action["event_data"],
            {"title": "Hei", "body": "Døra er åpen", "automation_id": "aut_1", "system_id": "system-primary"},
        )
        self.assertNotIn("service", action)


class HandleEventTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = GatewayStateStore(db_path=str(Path(self._tmp.name) / "gateway.db"))
        self.store.create_automation("aut_1", "system-primary", "Dør åpen", None, True)

    def tearDown(self):
        self._tmp.cleanup()

    def test_stores_locally_and_publishes(self):
        connector = _RecordingConnector()
        result = asyncio.run(
            handle_notification_event(
                _event(title="Hei", body="Døra er åpen", automation_id="aut_1", system_id="system-primary"),
                self.store, connector, "inst_x",
            )
        )
        self.assertEqual(result["automation_name"], "Dør åpen")
        [stored] = self.store.list_notifications("system-primary")
        self.assertEqual((stored["title"], stored["body"]), ("Hei", "Døra er åpen"))
        [(installation_id, event_type, payload)] = connector.events
        self.assertEqual((installation_id, event_type), ("inst_x", "push_notification"))
        self.assertEqual(payload["id"], stored["id"])

    def test_cloud_failure_keeps_local_notification(self):
        asyncio.run(
            handle_notification_event(_event(title="Hei", body=""), self.store, _RecordingConnector(fail=True), "inst_x")
        )
        self.assertEqual(len(self.store.list_notifications("system-primary")), 1)

    def test_empty_notification_is_ignored(self):
        connector = _RecordingConnector()
        result = asyncio.run(handle_notification_event(_event(title=" ", body=""), self.store, connector, "inst_x"))
        self.assertIsNone(result)
        self.assertEqual(self.store.list_notifications("system-primary"), [])
        self.assertEqual(connector.events, [])

    def test_old_notifications_are_pruned(self):
        self.store.NOTIFICATION_KEEP = 3
        for index in range(5):
            self.store.add_notification(f"ntf_{index}", "system-primary", title=f"#{index}", body="")
        titles = [row["title"] for row in self.store.list_notifications("system-primary")]
        self.assertEqual(len(titles), 3)
        self.assertIn("#4", titles)


class ListenerTests(unittest.TestCase):
    def test_reconnects_after_connection_loss(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = GatewayStateStore(db_path=str(Path(tmp) / "gateway.db"))
            connector = _RecordingConnector()
            calls = 0
            delivered = asyncio.Event()

            async def fake_subscribe(event_type):
                nonlocal calls
                calls += 1
                if calls == 1:
                    raise ConnectionError("HA restarter")
                yield _event(title="Etter restart", body="")
                delivered.set()
                await asyncio.Event().wait()  # hold "tilkoblingen" åpen

            async def scenario():
                listener = NotificationListener(store, "inst_x", connector=connector, subscribe=fake_subscribe)
                import app.notifications as notifications_module

                original_sleep = notifications_module.asyncio.sleep
                notifications_module.asyncio.sleep = lambda _s: original_sleep(0)
                try:
                    listener.start()
                    await asyncio.wait_for(delivered.wait(), timeout=2)
                    await listener.stop()
                finally:
                    notifications_module.asyncio.sleep = original_sleep

            asyncio.run(scenario())
            self.assertEqual(calls, 2)
            self.assertEqual([row["title"] for row in store.list_notifications("system-primary")], ["Etter restart"])


if __name__ == "__main__":
    unittest.main()
