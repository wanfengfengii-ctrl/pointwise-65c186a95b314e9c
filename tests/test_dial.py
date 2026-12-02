import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from tests.support import HttpService, PROGRAM, SEAT
from monitor.listen_service import serve_monitor
from studio.source_service import serve_source


def freeze_edition(service, voice):
    service.ok("record_frame", {"program": PROGRAM, "source_frame": 101,
                                "contributions": {"m1": 80, "m3": voice}})
    service.ok("preview", {"program": PROGRAM, "revision": "joint", "source_frames": [101]})
    return service.ok("freeze", {"program": PROGRAM, "revision": "joint"})


class DialShortCodeTests(TestCase):
    def setUp(self):
        self.stack = []
        self._tmp = TemporaryDirectory(prefix="dial-test-")
        self.root = Path(self._tmp.name)
        self.addCleanup(self._cleanup)

        self.guest = self._start(serve_source, self.root / "guest.sqlite")
        self.resident = self._start(serve_source, self.root / "resident.sqlite")
        self.monitor = self._start(serve_monitor, self.root / "monitor.sqlite")
        self.guest_frozen = freeze_edition(self.guest, 90)
        self.resident_frozen = freeze_edition(self.resident, 70)

    def as_issuer(self, issuer):
        return patch.dict(os.environ, {"DIAL_ISSUER": issuer})

    def _start(self, factory, database):
        service = HttpService(factory, database)
        service.__enter__()
        self.stack.append(service)
        return service

    def _cleanup(self):
        for service in reversed(self.stack):
            service.__exit__(None, None, None)
        self._tmp.cleanup()

    def test_full_code_return_workflow(self):
        seat, guest, resident = self.monitor, self.guest, self.resident
        seat.ok("load", {"seat": SEAT, "package": self.resident_frozen["package"]})
        seat.ok("handover", {"seat": SEAT, "operator": "a"})

        status, grant = seat.call("dial-grants", {
            "seat": SEAT, "issuer": "guest", "codes": ["041", "042", "043"],
            "request": "first-grant"})
        self.assertEqual(status, 200)
        self.assertEqual(grant["return_mode"], "code")
        self.assertEqual(seat.call("dial-listen", {
            "seat": SEAT, "code": "41", "frame": 1, "request": "bad"})[0], 400)
        self.assertEqual(seat.call("dial-listen", {
            "seat": SEAT, "code": "999", "frame": 1, "request": "unknown"})[0], 404)
        self.assertEqual(resident.call("dial-grant-import", {
            "document": grant["document"], "request": "wrong"})[0], 409)
        with self.as_issuer("guest"):
            guest.ok("dial-grant-import", {"document": grant["document"], "request": "install"})

        status, _ = seat.call("dial-listen", {
            "seat": SEAT, "code": "041", "frame": 1, "request": "listen-041"})
        self.assertEqual(status, 202)
        self.assertEqual(seat.call("dial-grants", {
            "seat": SEAT, "issuer": "resident", "codes": ["041"],
            "request": "occupied"})[0], 409)

        status, printed = None, None
        with self.as_issuer("guest"):
            status, printed = guest.call("dial-issue", {
                "grant_id": grant["grant_id"], "code": "041", "edition": 1,
                "request": "print-041"})
        self.assertEqual(status, 200)
        with self.as_issuer("guest"):
            self.assertEqual(guest.call("dial-issue", {
                "grant_id": grant["grant_id"], "code": "041", "edition": 1,
                "request": "again"})[0], 409)

        with self.as_issuer("guest"):
            status, terminal = guest.call("dial-return", {
                "grant_id": grant["grant_id"], "code": "042", "request": "return-042"})
        self.assertEqual(status, 200)
        with self.as_issuer("guest"):
            self.assertEqual(guest.call("dial-return", {
                "grant_id": grant["grant_id"], "code": "041",
                "request": "return-printed"})[0], 409)

        seat.ok("dial-import", {"seat": SEAT, "document": terminal["document"],
                                "request": "receive-terminal"})
        self.assertEqual(seat.call("dial-grants", {
            "seat": SEAT, "issuer": "resident", "codes": ["043"],
            "request": "still-guest"})[0], 409)
        status, second = seat.call("dial-grants", {
            "seat": SEAT, "issuer": "resident", "codes": ["042"], "request": "second-grant"})
        self.assertEqual(status, 200)
        self.assertNotEqual(second["grant_id"], grant["grant_id"])

        status, import_041 = seat.call("dial-import", {
            "seat": SEAT, "document": printed["document"], "request": "receive-041"})
        self.assertEqual(status, 200)
        self.assertTrue(import_041["accepted"])
        status, replay = seat.call("dial-import", {
            "seat": SEAT, "document": printed["document"], "request": "receive-041-again"})
        self.assertEqual(status, 200)
        self.assertFalse(replay["accepted"])

        heard = seat.ok("dial-listen", {
            "seat": SEAT, "code": "041", "frame": 1, "request": "listen-041"})
        self.assertEqual((heard["sample"], heard["issuer"], heard["sequence"]), (90, "guest", 1))
        self.assertEqual(heard["grant_id"], grant["grant_id"])
        self.assertEqual(seat.ok("dial-listen", {
            "seat": SEAT, "code": "041", "frame": 1, "request": "listen-041"}), heard)

        with self.as_issuer("resident"):
            resident2 = self._start(serve_source, self.root / "resident.sqlite")
            resident2.ok("dial-grant-import", {"document": second["document"],
                                               "request": "install-second"})
            status, new_print = resident2.call("dial-issue", {
                "grant_id": second["grant_id"], "code": "042", "edition": 1,
                "request": "print-042"})
        self.assertEqual(status, 200)
        seat.ok("dial-import", {"seat": SEAT, "document": new_print["document"],
                                "request": "receive-042"})
        reused = seat.ok("dial-listen", {
            "seat": SEAT, "code": "042", "frame": 1, "request": "listen-042"})
        self.assertEqual((reused["sample"], reused["issuer"], reused["sequence"]),
                         (70, "resident", 2))
        self.assertEqual(reused["grant_id"], second["grant_id"])

        seat.ok("dial-import", {"seat": SEAT, "document": terminal["document"],
                                "request": "replay-terminal"})
        self.assertEqual(seat.ok("dial-listen", {
            "seat": SEAT, "code": "042", "frame": 1, "request": "listen-042"}), reused)

    def test_grant_settlement_blocks_further_first_prints(self):
        seat, guest = self.monitor, self.guest
        with patch("monitor.dial.RETURN_MODE", "grant"):
            status, grant = seat.call("dial-grants", {
                "seat": SEAT, "issuer": "guest", "codes": ["041", "042"],
                "request": "grant-order"})
            self.assertEqual(status, 200)
            self.assertEqual(grant["return_mode"], "grant")
            with self.as_issuer("guest"):
                guest.ok("dial-grant-import", {"document": grant["document"],
                                               "request": "install"})
                status, terminal = guest.call("dial-return", {
                    "grant_id": grant["grant_id"], "request": "settle"})
            self.assertEqual(status, 200)
            self.assertEqual(set(terminal["codes"]), {"041", "042"})
            with self.as_issuer("guest"):
                self.assertEqual(guest.call("dial-issue", {
                    "grant_id": grant["grant_id"], "code": "041", "edition": 1,
                    "request": "late-print"})[0], 409)
            seat.ok("dial-import", {"seat": SEAT, "document": terminal["document"],
                                    "request": "receive-settle"})
            status, reassigned = seat.call("dial-grants", {
                "seat": SEAT, "issuer": "resident", "codes": ["041", "042"],
                "request": "reassign"})
            self.assertEqual(status, 200)
            self.assertNotEqual(reassigned["grant_id"], grant["grant_id"])

    def test_receipt_unknown_request_returns_404(self):
        status, error = self.monitor.call("dial-receipt", seat=SEAT, request="missing")
        self.assertEqual(status, 404)
        self.assertEqual(error["error"], "receipt_unavailable")
