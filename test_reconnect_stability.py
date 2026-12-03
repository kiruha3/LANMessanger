import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from app.core.engine import Engine


class ReconnectStabilityTests(unittest.TestCase):
    def setUp(self):
        with patch("app.core.engine.History", return_value=None), patch.object(Engine, "load_settings"):
            self.engine = Engine("Test")

    def test_disconnect_burst_schedules_one_attempt_and_backs_off_on_repeat(self):
        engine = self.engine
        key = "127.0.0.1:46221"
        target = SimpleNamespace(key=key, ip="127.0.0.1", tcp_port=46221, online=True)
        with patch("app.core.engine.threading.Thread") as thread, patch("app.core.engine.time.monotonic") as clock, \
                patch.object(engine._wd_stop, "wait", return_value=False) as wait, \
                patch.object(engine, "_check_peer_version"), patch.object(engine.connections, "get_or_dial", return_value=None) as dial:
            clock.return_value = 100
            for _ in range(50):
                engine._on_peer_disconnected(key)
                engine._auto_connect(target)
            self.assertEqual(thread.call_count, 1)
            thread.call_args.kwargs["target"]()
            wait.assert_called_once_with(1)
            dial.assert_called_once_with(key, "127.0.0.1", 46221)

            clock.return_value = 102
            engine._on_peer_disconnected(key)
            self.assertEqual(thread.call_count, 2)
            thread.call_args.kwargs["target"]()
            self.assertGreater(wait.call_args.args[0], 1)

    def test_obsolete_connection_does_not_repeat_sync_on_its_replacement(self):
        engine = self.engine
        key = "127.0.0.1:46221"
        room = {"hub_key": key, "room": "test"}
        engine.my_rooms.append(room)
        before = Mock(alive=True)
        after = Mock(alive=True)
        with patch("app.core.engine.threading.Thread") as thread, \
                patch.object(engine._wd_stop, "wait", return_value=False), patch("app.core.engine.time.sleep"):
            engine.connections.conns[key] = before
            engine._on_peer_connected(key)
            engine.connections.conns[key] = after
            engine._on_peer_connected(key)
            for call in thread.call_args_list:
                call.kwargs["target"]()
        before.send_packet.assert_not_called()
        after.send_packet.assert_called_once_with("hub_join", room="test")

    def test_identical_room_members_do_not_emit_another_update(self):
        engine = self.engine
        key = "127.0.0.1:46221"
        engine.my_rooms.append({"hub_key": key, "room": "test", "members": ["A"]})
        engine.on_rooms_changed = Mock()
        pc = SimpleNamespace(key=key)
        for names in (["A"], ["B"], ["B"]):
            engine._on_hub({"type": "hub_members", "room": "test", "members": names}, pc)
        engine.on_rooms_changed.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
