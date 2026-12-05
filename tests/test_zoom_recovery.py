import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from ytrec.zoom_capture import SegmentStore, packet_counts
from ytrec.zoom_service import STALL_SECONDS, Capture, Meeting, ZoomRecorder


class SegmentRecoveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = SegmentStore(self.root)
        self.folder = self.store.staging / "2026-12-04_090100-123456789-abcd1234"
        self.folder.mkdir(parents=True)

    def segment(self, index):
        path = self.folder / f"segment-{index:06d}.mkv"
        path.write_bytes(bytes([index]))
        return path

    def test_read_error_keeps_segment_and_publishes_other_segments(self):
        first, unreadable, last = (self.segment(i) for i in range(3))

        def probe(path):
            if path == unreadable:
                raise PermissionError()
            return (30, 46)

        with patch("ytrec.zoom_capture.packet_counts", side_effect=probe):
            with self.assertRaises(OSError):
                self.store.publish(self.folder)
        self.assertFalse(first.exists())
        self.assertTrue(unreadable.exists())
        self.assertFalse(last.exists())
        self.assertEqual(2, len(list(self.root.glob("*.mkv"))))

        with patch("ytrec.zoom_capture.packet_counts", return_value=(30, 46)):
            self.assertEqual(1, self.store.publish(self.folder))
        self.assertEqual(3, len(list(self.root.glob("*.mkv"))))
        self.assertFalse(self.folder.exists())

    def test_partial_join_with_successful_exit_keeps_individual_segments(self):
        for index in range(3):
            self.segment(index)

        def probe(path):
            return (30, 46) if path.name.startswith("segment-") else (60, 92)

        with patch("ytrec.zoom_capture.packet_counts", side_effect=probe), patch(
            "ytrec.zoom_capture.subprocess.run", return_value=Mock(returncode=0)
        ) as ffmpeg:
            self.assertEqual(3, self.store.publish(self.folder))
        self.assertIn("-xerror", ffmpeg.call_args.args[0])
        self.assertFalse((self.root / (self.folder.name + ".mkv")).exists())
        self.assertEqual(3, len(list(self.root.glob("*.mkv"))))

    def test_probe_distinguishes_read_error_from_an_empty_recording(self):
        path = self.segment(0)
        unreadable = subprocess.CompletedProcess(
            [], 1, stdout=b'{"error":{"code":-13}}', stderr=b"Permission denied"
        )
        with patch("ytrec.zoom_capture.subprocess.run", return_value=unreadable):
            with self.assertRaises(OSError):
                packet_counts(path)
        empty = subprocess.CompletedProcess(
            [], 1, stdout=b'{"error":{"code":-541478725}}', stderr=b"End of file"
        )
        with patch("ytrec.zoom_capture.subprocess.run", return_value=empty):
            self.assertEqual((0, 0), packet_counts(path))


class CaptureWatchdogTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.recorder = ZoomRecorder(root / "output", root)
        self.process = Mock()
        self.process.poll.return_value = None
        self.capture = Capture(self.process, root, time.time(), None, "vaapi")
        self.meeting = Meeting("fixture", "123456789", Mock(), Mock(), self.capture)

    def test_stalled_hardware_stops_and_falls_back_to_cpu(self):
        self.capture.last_progress = time.monotonic() - STALL_SECONDS - 1
        with patch.object(self.recorder, "_finish") as stop, patch.object(self.recorder, "_start_capture") as start:
            self.recorder._watch_capture(self.meeting)
        stop.assert_called_once_with(self.meeting, terminate=True)
        start.assert_called_once_with(self.meeting, "cpu", self.capture.started_at, None)

    def test_expired_deadline_does_not_start_another_encoder(self):
        self.capture.deadline = time.monotonic() - 1
        with patch.object(self.recorder, "_finish") as stop, patch.object(self.recorder, "_start_capture") as start:
            self.recorder._watch_capture(self.meeting)
        stop.assert_called_once_with(self.meeting, terminate=False)
        start.assert_not_called()

    def test_growing_segment_resets_stall_timer(self):
        self.capture.last_progress = time.monotonic() - STALL_SECONDS - 1
        path = self.capture.folder / "segment-000000.mkv"
        path.write_bytes(b"media")
        with patch.object(self.recorder, "_finish") as stop:
            self.recorder._watch_capture(self.meeting)
        stop.assert_not_called()
        self.assertEqual((path.name, path.stat().st_size), self.capture.last_write)
