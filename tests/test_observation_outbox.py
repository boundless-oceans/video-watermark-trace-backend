import os
import sqlite3
import threading
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from vwt_api import removable_watch as monitor
from vwt_api.errors import ApiError
from vwt_api.observation_outbox import ObservationOutbox
from vwt_api.terminal_audit import ObservationReport


class OutboxTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.item = ObservationReport(report_id="1"*32, observed_at="2026-01-01T00:00:00Z",
                                      size_bytes=5, sha256="a"*64, fingerprint_prefix="b"*12)

    def queue(self, send, report=None, base="https://example.test", credential="1"*32):
        return ObservationOutbox(self.root, base, credential, send, report or Mock())

    def pending(self):
        with closing(sqlite3.connect(self.root / "observations.sqlite3")) as db:
            return db.execute("SELECT report_id FROM pending ORDER BY sequence").fetchall()

    def test_restart_after_lost_ack_reuses_payload_and_preserves_order(self):
        deferred = threading.Event()
        offline = Mock(side_effect=ApiError(503, "delivery_unconfirmed", "offline"))
        with self.queue(offline, lambda **e: deferred.set()) as queue:
            queue.enqueue(self.item)
            self.assertTrue(deferred.wait(5))
            second = self.item.model_copy(update={"report_id": "2"*32})
            queue.enqueue(second)
        self.assertEqual(self.pending(), [(self.item.report_id,), (second.report_id,)])
        delivered = threading.Event()
        received = []
        def report(**event):
            if event["report_id"] == second.report_id:
                delivered.set()
        with self.queue(received.append, report):
            self.assertTrue(delivered.wait(5))
        self.assertEqual(received, [self.item, second])
        self.assertEqual(offline.call_args.args[0], received[0])
        self.assertEqual(self.pending(), [])

    def test_pending_bound_and_permanent_failure_kept(self):
        denied = Mock(side_effect=ApiError(401, "http_401", "private"))
        queue = self.queue(denied)
        queue.enqueue(self.item)
        for change in ({"base": "https://other.test"}, {"credential": "2"*32}):
            with self.assertRaises(ApiError) as error:
                self.queue(Mock(), **change)
            self.assertEqual(error.exception.code, "outbox_destination_changed")
        with queue:
            queue.worker.join(5)
            self.assertEqual(queue.failure, "http_401")
        denied.assert_called_once()
        self.assertEqual(self.pending(), [(self.item.report_id,)])

    def test_remote_watch_queues_while_sender_waits_and_recovers(self):
        token = "vwt_terminal_" + "1"*32 + "." + "a"*43
        folder = self.root / "scope"
        folder.mkdir()
        seen = []
        sent = []
        deferred, done = threading.Event(), threading.Event()

        def send(base, credential, item):
            sent.append(item)
            if len(sent) == 1:
                raise ApiError(503, "delivery_unconfirmed", "offline")

        def report(**item):
            seen.append(item)
            if item["event"] == "observation_deferred":
                deferred.set()
            if item["event"] == "observation_accepted" and len(sent) == 3:
                done.set()

        def watch(directory, forward, *, matcher, **kwargs):
            matcher._emit_match(forward, "first", (5, "a"*64))
            self.assertTrue(deferred.wait(5))
            matcher._emit_match(forward, "second", (6, "b"*64))
            self.assertTrue(done.wait(6))
            raise KeyboardInterrupt

        with (patch.dict(os.environ, VWT_TERMINAL_TOKEN=token),
              patch.object(monitor, "_volume_info", return_value=(3, "fixed")),
              patch.object(monitor, "mounted_volume", return_value=str(self.root) + os.sep),
              patch.object(monitor, "_submit", send), patch.object(monitor, "watch", watch),
              self.assertRaises(KeyboardInterrupt)):
            monitor.follow("F:", report, match_exports="scope", report_to="https://example.test", outbox=self.root)
        self.assertEqual(sent[0], sent[1])
        self.assertNotEqual(sent[1].report_id, sent[2].report_id)
        self.assertEqual(self.pending(), [])
        self.assertNotIn(token, str(seen))
        self.assertNotIn(token.encode(), (self.root / "observations.sqlite3").read_bytes())

    def test_refuse_removable_outbox_before_watching(self):
        with (patch.dict(os.environ, VWT_TERMINAL_TOKEN="vwt_terminal_" + "1"*32 + "." + "a"*43),
              patch.object(monitor, "_volume_info", return_value=(2, "usb")),
              patch.object(monitor, "mounted_volume") as mount):
            self.assertEqual(monitor.follow("F:", Mock(), match_exports="scope",
                                            report_to="https://host", outbox=self.root), 1)
            mount.assert_not_called()
            self.assertFalse((self.root / "observations.sqlite3").exists())
