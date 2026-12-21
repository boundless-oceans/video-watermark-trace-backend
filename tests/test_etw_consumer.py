import ctypes as c
import unittest
from unittest.mock import Mock, patch

from vwt_api import etw_consumer as receiver, etw_session as session
from vwt_api.etw_preflight import PROVIDER


class ConsumerTests(unittest.TestCase):
    def setUp(self):
        self.sink = Mock()
        self.consumer = receiver.Consumer(self.sink)
        self.record = receiver._Record(Id=16, Version=1, ProcessId=123, TimeStamp=2**40)
        self.record.ProviderId[:] = PROVIDER.bytes_le
        self.send = self.consumer.log.EventRecordCallback

    def test_callback_filters_and_copies_before_returning(self):
        self.send(c.pointer(receiver._Record()))
        self.sink.assert_not_called()
        data = c.create_string_buffer(b"a\x00b")
        self.record.UserData = c.addressof(data)
        self.record.UserDataLength = 3
        self.send(c.pointer(self.record))
        data.raw = b"xxxx"
        self.sink.assert_called_once_with(16, 1, b"a\x00b", ticks=2**40, sequence=0, process_id=123)
        self.send(c.pointer(self.record))
        self.assertEqual(self.sink.call_args.kwargs["sequence"], 1)
        self.assertFalse(self.consumer.failed)

    def test_failed_sink_suspends_delivery(self):
        self.sink.side_effect = ValueError
        self.send(c.pointer(self.record))
        self.send(c.pointer(self.record))
        self.assertTrue(self.consumer.failed)
        self.sink.assert_called_once()

    def test_missing_data_pointer_is_rejected(self):
        self.record.UserDataLength = 1
        self.send(c.pointer(self.record))
        self.assertTrue(self.consumer.failed)
        self.sink.assert_not_called()

    @patch.object(session.sys, "platform", "win32")
    @patch.object(session.time, "sleep")
    def test_open_failure_still_stops_owned_session(self, sleep):
        stop = Mock(return_value=0)
        close = Mock()
        with (patch.object(session, "_api", return_value=(Mock(return_value=0), stop)),
              patch.object(receiver, "_api", return_value=(Mock(return_value=receiver.INVALID_HANDLE),
                                                          Mock(), close)),
              patch.object(c, "get_last_error", return_value=5, create=True)):
            result = session.probe(self.consumer)
        self.assertFalse(result["consumer_ok"])
        self.assertEqual(result["consumer_error"], 5)
        stop.assert_called_once()
        sleep.assert_not_called()
        close.assert_not_called()

    def test_processing_and_close_errors_reported(self):
        for process_code, close_code in [(0, 0), (87, 0), (0, 6)]:
            consumer = receiver.Consumer(self.sink)
            close = Mock(return_value=close_code)
            api = (Mock(return_value=2**41), Mock(return_value=process_code), close)
            with patch.object(receiver, "_api", return_value=api):
                consumer.start()
                result = consumer.finish()
            self.assertTrue(result["thread_exited"])
            self.assertEqual(result["consumer_ok"], process_code == close_code == 0)
            close.assert_called_once_with(2**41)

    def test_forced_close_does_not_claim_complete_delivery(self):
        self.consumer.handle = c.c_uint64(123)
        self.consumer.thread = Mock()
        self.consumer.thread.is_alive.side_effect = [True, False]
        self.consumer.close = Mock(return_value=receiver.CLOSE_PENDING)
        self.consumer.process_code = 0
        result = self.consumer.finish()
        self.assertTrue(result["thread_exited"])
        self.assertTrue(result["forced_close"])
        self.assertFalse(result["consumer_ok"])
        self.consumer.close.assert_called_once_with(123)
