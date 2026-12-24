"""Run: /usr/bin/python3 -m unittest -v   (file logic only, no window)"""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from photo_selector import Session


class SessionTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.src, self.dst = self.root / "src", self.root / "new" / "dst"
        self.src.mkdir()
        for name in ("a10.jpg", "a2.JPG", "b.png", "notes.txt"):
            (self.src / name).write_bytes(name.encode())

    def open(self):
        return Session(self.src, self.dst, self.root / "cfg")

    def names(self):
        return sorted(p.name for p in self.dst.iterdir())

    def test_keep_discard_and_source_untouched(self):
        s = self.open()
        self.assertEqual(list(s.queue), ["a2.JPG", "a10.jpg", "b.png"])
        s.decide(True); s.decide(False); s.decide(True)
        self.assertEqual(self.names(), ["a2.JPG", "b.png"])
        self.assertIsNone(s.current)
        self.assertEqual(len(list(self.src.iterdir())), 4)

    def test_resume_and_undo_after_restart(self):
        self.open().decide(True)
        s = self.open()
        self.assertEqual((s.current, s.kept), ("a10.jpg", 1))
        self.assertTrue(s.undo())
        self.assertEqual((s.current, self.names()), ("a2.JPG", []))
        self.assertFalse(s.undo())

    def test_name_clash_does_not_overwrite(self):
        s = self.open()
        (self.dst / "a2.JPG").write_bytes(b"other photo")
        s.decide(True)
        self.assertEqual(self.names(), ["a2.JPG", "a2_1.JPG"])
        s.undo()
        self.assertEqual((self.dst / "a2.JPG").read_bytes(), b"other photo")
        self.assertEqual(self.names(), ["a2.JPG"])

    def test_undo_leaves_files_we_did_not_create(self):
        s = self.open()
        (self.dst / "a2.JPG").write_bytes(b"a2.JPG")
        s.decide(True); s.undo()
        self.assertEqual(self.names(), ["a2.JPG"])

    def test_undo_leaves_edited_copy(self):
        s = self.open()
        s.decide(True)
        (self.dst / "a2.JPG").write_bytes(b"edited by user")
        s.undo()
        self.assertEqual(self.names(), ["a2.JPG"])

    def test_failed_copy_is_not_counted(self):
        s = self.open()
        with mock.patch("photo_selector.shutil.copy2", side_effect=OSError("full")):
            with self.assertRaises(OSError):
                s.decide(True)
        self.assertEqual((s.current, s.history, self.names()), ("a2.JPG", [], []))

    def test_shuffle_undo_and_order_survives_restart(self):
        for i in range(20):
            (self.src / f"c{i}.jpg").write_bytes(b"x%d" % i)
        s = self.open()
        before = list(s.queue)
        self.assertTrue(s.shuffle())
        self.assertGreater(list(s.queue).index("a2.JPG"), 3)
        self.assertEqual(sorted(s.queue), sorted(before))
        self.assertEqual(list(self.open().queue), list(s.queue))
        s.decide(True)              # a10.jpg
        s.undo()                    # takes back the keep first
        self.assertEqual((s.current, self.names()), ("a10.jpg", []))
        s.undo()                    # then the shuffle
        self.assertEqual(list(s.queue), before)
        self.assertFalse(s.can_undo)

    def test_shuffle_last_photo_does_nothing(self):
        s = self.open()
        s.decide(False); s.decide(False)
        self.assertFalse(s.shuffle())
        self.assertEqual(s.current, "b.png")

    def test_same_folder_refused(self):
        with self.assertRaises(ValueError):
            Session(self.src, self.src, self.root / "cfg")


if __name__ == "__main__":
    unittest.main()
