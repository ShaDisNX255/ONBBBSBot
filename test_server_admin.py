import tempfile
import unittest
from pathlib import Path

from server_admin import ServerAdmin, duration


class ServerAdminTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = str(Path(self.tmp.name) / "commands.db")
        self.admin = ServerAdmin(self.path, 1, 1, "test")
        self.admin.init_db()

    def test_settings_are_independent_and_persist(self):
        self.assertFalse(self.admin.enabled("login"))
        self.assertFalse(self.admin.enabled("logout"))
        self.admin.toggle("login")
        restarted = ServerAdmin(self.path, 1, 1, "test")
        restarted.init_db()
        self.assertTrue(restarted.enabled("login"))
        self.assertFalse(restarted.enabled("logout"))

    def test_requests_are_correlated_and_consumed_once(self):
        request_id = self.admin.queue("players")
        self.assertEqual(self.admin.next_request(), {"id": request_id, "kind": "players"})
        result = {"ok": True, "online_count": 0, "players": []}
        self.assertFalse(self.admin.accept_result("unknown", result))
        self.assertTrue(self.admin.accept_result(request_id, result))
        self.assertFalse(self.admin.accept_result(request_id, result))
        self.assertIsNone(self.admin.next_request())
        self.assertEqual(self.admin.take_result(request_id), result)
        self.assertIsNone(self.admin.take_result(request_id))

    def test_expired_request_is_not_served(self):
        request_id = self.admin.queue("status")
        self.admin.requests[request_id]["expires"] = 0
        self.assertIsNone(self.admin.next_request())
        self.assertFalse(self.admin.accept_result(request_id, {}))

    def test_format_snapshot(self):
        self.assertIn("No players online.", self.admin.format_result(
            "players", {"ok": True, "online_count": 0, "players": []}
        )[0])
        self.assertEqual(duration(90061), "1d 1h 1m 1s")


if __name__ == "__main__":
    unittest.main()
