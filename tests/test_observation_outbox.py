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
from vwt_api.observation_outbox import ObservationOutbox, main, pending_status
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

    def test_status_never_creates_missing_queue_or_discloses_invalid_payload(self):
        with patch("builtins.print") as output:
            self.assertEqual(main(["--status", str(self.root)]), 1)
            output.assert_called_once_with('{"status": "outbox_unavailable"}')
        self.assertFalse(list(self.root.iterdir()))
        queue = self.queue(Mock())
        queue.enqueue(self.item)
        with closing(sqlite3.connect(queue.path)) as db, db:
            db.execute("UPDATE pending SET payload='private-invalid-report'")
        with patch("builtins.print") as output:
            self.assertEqual(main(["--status", str(self.root)]), 1)
            output.assert_called_once_with('{"status": "outbox_unavailable"}')
        self.assertEqual(self.pending(), [(self.item.report_id,)])

    def test_reduced_capacity_keeps_backlog_until_below_limit(self):
        queue = self.queue(Mock())
        second = self.item.model_copy(update={"report_id": "2"*32})
        queue.enqueue(self.item)
        queue.enqueue(second)
        received = []
        smaller = ObservationOutbox(self.root, "https://example.test", "1"*32, received.append,
                                     Mock(), max_reports=1)
        self.assertTrue(smaller.full)
        self.assertEqual(pending_status(self.root), {
            "status": "pending", "pending_count": 2, "first_observed_at": "2026-01-01T00:00:00+00:00",
        })
        with self.assertRaises(ApiError) as error:
            smaller.enqueue(self.item.model_copy(update={"report_id": "3"*32}))
        self.assertEqual(error.exception.code, "outbox_full")
        self.assertEqual(self.pending(), [(self.item.report_id,), (second.report_id,)])
        smaller._deliver_one()
        self.assertTrue(smaller.full)
        smaller._deliver_one()
        self.assertFalse(smaller.full)
        self.assertEqual(received, [self.item, second])

    def test_full_queue_pauses_hashing_and_resumes_pending_notification(self):
        queue = ObservationOutbox(self.root, "https://example.test", "1"*32, Mock(), Mock(), max_reports=1)
        queue.enqueue(self.item)
        matcher = monitor._RemoteMatcher(self.root, "https://example.test", "unused", "b"*12, queue)
        events = []
        def emit(**event):
            events.append(event["event"])
        (self.root / "sample.bin").write_bytes(b"sample")
        with patch("vwt_api.file_watch.time.monotonic") as clock:
            clock.return_value = 0
            matcher.notify({"event": "created", "name_id": "id"}, "sample.bin")
            clock.return_value = 1
            with patch.object(monitor, "_digest", side_effect=AssertionError):
                matcher.poll(emit)
                matcher.poll(emit)
            self.assertEqual(events, ["outbox_full"])
            queue._deliver_one()
            matcher.poll(emit)
        self.assertEqual(events, ["outbox_full", "outbox_resumed", "observation_queued"])
        self.assertTrue(queue.full)
        self.assertEqual(len(self.pending()), 1)

    def test_paused_watcher_still_reports_notification_overflow(self):
        queue = ObservationOutbox(self.root, "https://example.test", "1"*32, Mock(), Mock(), max_reports=1)
        queue.enqueue(self.item)
        matcher = monitor._RemoteMatcher(self.root, "https://example.test", "unused", "b"*12, queue)
        events = []
        for i in range(129):
            matcher.notify({"event": "created", "name_id": str(i)}, f"{i}.bin")
        matcher.poll(lambda **event: events.append(event["event"]))
        self.assertEqual(events, ["match_queue_full", "outbox_full"])
        self.assertEqual(len(matcher.pending), 128)
        self.assertEqual(self.pending(), [(self.item.report_id,)])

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

    def test_failed_rotation_keeps_old_binding_and_pending_payload(self):
        original = self.queue(Mock())
        original.enqueue(self.item)
        verify = Mock(return_value=False)
        for base in ("https://elsewhere.test", "https://example.test"):
            with self.assertRaises(ApiError):
                ObservationOutbox(self.root, base, "2"*32, Mock(), Mock(), verify_previous=verify)
        verify.assert_called_once_with("1"*32)
        with patch.object(monitor, "_request", side_effect=TimeoutError()):
            with self.assertRaises(ApiError) as error:
                ObservationOutbox(self.root, "https://example.test", "2"*32, Mock(), Mock(),
                                  verify_previous=lambda old: monitor._verify_previous("https://example.test", "token", old))
        self.assertEqual(error.exception.code, "outbox_binding_unavailable")
        self.assertEqual(self.pending(), [(self.item.report_id,)])
        self.assertTrue(original._deliver_one())

    def test_binding_change_during_verification_fails_closed(self):
        self.queue(Mock()).enqueue(self.item)
        def verify(old):
            with closing(sqlite3.connect(self.root / "observations.sqlite3")) as db, db:
                db.execute("UPDATE destination SET credential_id=?", ("3"*32,))
            return True
        with self.assertRaises(ApiError) as error:
            ObservationOutbox(self.root, "https://example.test", "2"*32, Mock(), Mock(), verify_previous=verify)
        self.assertEqual(error.exception.code, "outbox_destination_changed")
        self.assertEqual(self.pending(), [(self.item.report_id,)])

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
