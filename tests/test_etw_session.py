import ctypes as c
import io
import json
import unittest
from contextlib import redirect_stdout
from unittest.mock import Mock, patch

from vwt_api import etw_session as session


class EtwSessionTests(unittest.TestCase):
    def setUp(self):
        self.start = Mock(side_effect=self.open_session)
        self.stop = Mock(return_value=0)
        for target, name, value in [
            (session.sys, "platform", "win32"),
            (session, "_api", Mock(return_value=(self.start, self.stop))),
            (session.time, "sleep", Mock()),
        ]:
            change = patch.object(target, name, value)
            change.start()
            self.addCleanup(change.stop)

    def open_session(self, handle, name, properties):
        self.assertEqual(name, session.SESSION)
        props = properties.contents
        self.assertEqual(props.Wnode.BufferSize, c.sizeof(props))
        self.assertEqual(props.LoggerNameOffset, 120 if c.sizeof(c.c_void_p) == 8 else 116)
        self.assertEqual(props.LogFileNameOffset, 0)
        self.assertEqual(props.EnableFlags, 0)
        self.assertEqual(props.LogFileMode, 0x100)
        handle.contents.value = 2**44 + 7
        return 0

    def test_empty_session_stops_by_full_handle(self):
        def stop(handle, name, properties, action):
            self.assertEqual((handle, name, action), (2**44 + 7, None, 1))
            properties.contents.EventsLost = 4
            properties.contents.RealTimeBuffersLost = 3
            return 0

        self.stop.side_effect = stop
        result = session.probe()
        session.time.sleep.assert_called_once_with(1)
        self.stop.assert_called_once()
        self.assertEqual(result["status"], "session_stopped")
        self.assertFalse(result["capture_verified"])
        self.assertEqual((result["events_lost"], result["buffers_lost"]), (4, 3))

    def test_start_failure_never_stops_existing_session(self):
        self.start.side_effect = None
        for code, status in [(5, "access_denied"), (183, "session_exists"), (87, "start_failed")]:
            self.start.return_value = code
            result = session.probe()
            self.assertEqual((result["status"], result["winerror"]), (status, code))
        self.stop.assert_not_called()
        session.time.sleep.assert_not_called()

    def test_interrupt_and_unexpected_failure_release_session(self):
        session.time.sleep.side_effect = KeyboardInterrupt
        self.assertTrue(session.probe()["interrupted"])
        self.stop.assert_called_once()
        self.stop.reset_mock()
        session.time.sleep.side_effect = RuntimeError
        with self.assertRaises(RuntimeError):
            session.probe()
        self.stop.assert_called_once()

    def test_stop_error_is_visible_to_cli(self):
        self.stop.return_value = 5
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(session.main(["--probe"]), 1)
        result = json.loads(output.getvalue())
        self.assertEqual((result["status"], result["winerror"]), ("stop_unconfirmed", 5))

    def test_no_implicit_session(self):
        with self.assertRaises(SystemExit), patch("sys.stderr", io.StringIO()):
            session.main([])
        self.start.assert_not_called()
        with patch.object(session.sys, "platform", "linux"):
            self.assertEqual(session.probe()["status"], "unsupported_platform")
        session._api.assert_not_called()
