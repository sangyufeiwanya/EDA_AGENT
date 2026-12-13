import io
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from eda_agent import public_parts, web
from eda_agent.spec import DesignError


class WindowsDurabilityTests(unittest.TestCase):
    def test_atomic_pointer_retries_transient_windows_sharing_only(self):
        pointer = Mock()
        temporary = PermissionError("held briefly")
        temporary.winerror = 32
        pointer.replace.side_effect = [temporary, temporary, "done"]
        with patch.object(public_parts, "sleep") as sleep:
            public_parts._publish_pointer(pointer, "target")
        self.assertEqual(pointer.replace.call_count, 3)
        self.assertEqual(sleep.call_count, 2)
        pointer.reset_mock()
        pointer.replace.side_effect = PermissionError("permanent; not a Windows share error")
        with self.assertRaises(PermissionError):
            public_parts._publish_pointer(pointer, "target")
        pointer.replace.assert_called_once_with("target")

    def test_wrong_token_drains_without_parsing_and_preserves_timeout(self):
        data = io.BytesIO(b"not json")
        socket = Mock()
        socket.gettimeout.return_value = 7
        handler = SimpleNamespace(headers={"Content-Length": "8"}, rfile=data, connection=socket,
                                  _authorized=lambda: False,
                                  _require_token=Mock(side_effect=DesignError("unauthorized")))
        with patch.object(web.json, "loads", side_effect=AssertionError("unauthorized body parsed")):
            with self.assertRaisesRegex(DesignError, "unauthorized"):
                web.EDARequestHandler._read_json(handler)
        self.assertEqual(data.tell(), 8)
        timeouts = [c.args[0] for c in socket.settimeout.call_args_list]
        self.assertEqual(timeouts[-1], 7)
        self.assertTrue(0 < timeouts[0] <= 1.0)

    def test_invalid_length_does_not_read_body(self):
        data = Mock()
        handler = SimpleNamespace(headers={"Content-Length": str(web.MAX_BODY+1)}, rfile=data)
        with self.assertRaises(DesignError):
            web.EDARequestHandler._read_json(handler)
        data.read.assert_not_called()
