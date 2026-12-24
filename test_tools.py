"""Unit tests for fastdl_tools.py: playlist helpers, ffmpeg converter/trimmer, and Zip-Slip safe archive extraction."""
import os
import tempfile
import unittest
import zipfile

import fastdl_tools


class PowerToolsTests(unittest.TestCase):
    def test_playlist_detection_and_numbering(self):
        self.assertTrue(fastdl_tools.looks_like_playlist("https://www.youtube.com/playlist?list=PL123"))
        self.assertTrue(fastdl_tools.looks_like_playlist("https://www.youtube.com/watch?v=abc&list=PL123"))
        self.assertTrue(fastdl_tools.looks_like_playlist("https://www.youtube.com/@cs50/videos"))
        self.assertTrue(fastdl_tools.looks_like_playlist("https://soundcloud.com/user/sets/mix"))
        self.assertFalse(fastdl_tools.looks_like_playlist("https://www.youtube.com/watch?v=abc"))
        self.assertFalse(fastdl_tools.looks_like_playlist("https://example.com/file.zip"))

        self.assertEqual(fastdl_tools.playlist_item_filename(1, 12, "Lecture 0: Intro?"), "01 - Lecture 0 Intro")
        self.assertEqual(fastdl_tools.playlist_item_filename(5, 120, "Trees/Graphs", numbered=True), "005 - Trees Graphs")
        self.assertEqual(fastdl_tools.playlist_item_filename(5, 12, "Trees", numbered=False), "Trees")

    def test_timecode_and_ffmpeg_args_builder(self):
        self.assertEqual(fastdl_tools.parse_timecode("01:30"), 90.0)
        self.assertEqual(fastdl_tools.parse_timecode("01:02:03.5"), 3723.5)
        self.assertEqual(fastdl_tools.parse_timecode("45"), 45.0)
        self.assertIsNone(fastdl_tools.parse_timecode(""))
        with self.assertRaises(ValueError):
            fastdl_tools.parse_timecode("not-a-time")
        with self.assertRaises(ValueError):
            fastdl_tools.build_ffmpeg_args("ffmpeg", "a.mp4", "b.mp3", "mp3", start="02:00", end="01:00")

        cmd = fastdl_tools.build_ffmpeg_args("ffmpeg", "in.mp4", "out.mp3", "mp3", start="00:15", end="01:42", bitrate="320k")
        self.assertIn("-ss", cmd)
        self.assertIn("15.000", cmd)
        self.assertIn("-t", cmd)
        self.assertIn("87.000", cmd)
        self.assertIn("libmp3lame", cmd)
        self.assertEqual(cmd[-1], "out.mp3")

        trim_cmd = fastdl_tools.build_ffmpeg_args("ffmpeg", "in.mp4", "out.mp4", "trim", start="00:10", end="00:20", fast_copy=True)
        self.assertIn("copy", trim_cmd)

    def test_zip_extraction_and_zip_slip_protection(self):
        with tempfile.TemporaryDirectory() as td:
            good_zip = os.path.join(td, "pack.zip")
            with zipfile.ZipFile(good_zip, "w") as zf:
                zf.writestr("hello.txt", "world")
                zf.writestr("sub/data.txt", "12345")

            res = fastdl_tools.extract_archive(good_zip, delete_after=True)
            self.assertEqual(res["files"], 2)
            self.assertTrue(res["archive_deleted"])
            self.assertFalse(os.path.exists(good_zip))
            with open(os.path.join(res["folder"], "sub", "data.txt"), encoding="utf-8") as f:
                self.assertEqual(f.read(), "12345")

            evil_zip = os.path.join(td, "evil.zip")
            with zipfile.ZipFile(evil_zip, "w") as zf:
                zf.writestr("../../escaped.txt", "pwn")
            with self.assertRaises(ValueError):
                fastdl_tools.extract_archive(evil_zip)
            self.assertFalse(os.path.exists(os.path.join(td, "escaped.txt")))
            self.assertFalse(os.path.exists(os.path.join(td, "evil")), "nothing stays behind")

    def test_an_archive_never_unpacks_into_an_existing_folder(self):
        with tempfile.TemporaryDirectory() as td:
            mine = os.path.join(td, "Programs", "tool.exe")
            os.makedirs(os.path.dirname(mine))
            with open(mine, "w") as f:
                f.write("the user's own")
            pack = os.path.join(td, "Programs.zip")
            with zipfile.ZipFile(pack, "w") as zf:
                zf.writestr("tool.exe", "planted")
            res = fastdl_tools.extract_archive(pack)
            self.assertEqual(os.path.basename(res["folder"]), "Programs (1)")
            with open(mine) as f:
                self.assertEqual(f.read(), "the user's own")

    def test_archive_detection_and_stem(self):
        self.assertTrue(fastdl_tools.is_archive("a.zip"))
        self.assertTrue(fastdl_tools.is_archive("a.7z"))
        self.assertTrue(fastdl_tools.is_archive("a.rar"))
        self.assertTrue(fastdl_tools.is_archive("backup.tar.gz"))
        self.assertFalse(fastdl_tools.is_archive("movie.mp4"))
        self.assertEqual(fastdl_tools.archive_stem(r"C:\dl\backup.tar.gz"), "backup")
        self.assertEqual(fastdl_tools.archive_stem(r"C:\dl\ModPack.7z"), "ModPack")


if __name__ == "__main__":
    unittest.main()
