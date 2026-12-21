"""The join, reframe, probe and sound mix, on real files made by ffmpeg (skipped without ffmpeg)."""

import subprocess
import tempfile
import unittest
from pathlib import Path

from mcp_magichour import media_tools as m


@unittest.skipUnless(m.have_ffmpeg(), "needs ffmpeg")
class FrameTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def clip(self, name, size, seconds):
        out = self.dir / name
        subprocess.check_call([m.ffmpeg_exe(), "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc=s={size}:d={seconds}", str(out)])
        return out

    def test_the_join_fits_every_clip_to_the_frame(self):
        files = [self.clip("a.mp4", "480x854", 2), self.clip("b.mp4", "480x720", 2), self.clip("c.mp4", "854x480", 2)]
        info = m.probe(m.join(files, self.dir / "film.mp4", False, (480, 854)))
        self.assertAlmostEqual(info["seconds"], 6.0, delta=0.15)
        self.assertEqual((info["width"], info["height"]), (480, 854))

    def test_reframe_returns_the_new_size(self):
        got = m.reframe(self.clip("w.mp4", "854x480", 1), "9:16", self.dir / "r.mp4")
        self.assertEqual((got["width"], got["height"], got["way"]), (480, 854, "fill"))
        self.assertEqual((m.probe(self.dir / "r.mp4")["width"], m.probe(self.dir / "r.mp4")["height"]), (480, 854))

    def test_a_recording_with_no_length_in_its_header_is_trimmed(self):
        recording = self.dir / "recording.webm"   # written to a pipe, so the header holds no length, as in a browser recording
        with recording.open("wb") as out:
            subprocess.check_call([m.ffmpeg_exe(), "-v", "error", "-f", "lavfi", "-i", "testsrc=s=320x240:d=2", "-f", "webm", "-"], stdout=out)
        self.assertEqual(m.probe(recording)["seconds"], 0)
        self.assertAlmostEqual(m.probe(m.trim(recording, self.dir / "part.mp4", 0.5))["seconds"], 1.5, delta=0.15)

    def test_text_is_drawn_while_it_is_on_screen_and_a_letter_the_font_lacks_is_refused(self):
        def whitest(seconds):   # of a frame of the result; the source is plain blue, the letters are white
            return max(subprocess.check_output([m.ffmpeg_exe(), "-v", "error", "-ss", str(seconds), "-i", str(out), "-frames:v", "1",
                                                "-vf", "format=gray", "-f", "rawvideo", "-"]))
        subprocess.check_call([m.ffmpeg_exe(), "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=blue:s=640x360:d=2", str(self.dir / "t.mp4")])
        out = m.add_text(self.dir / "t.mp4", [{"text": "Café — 50% off", "place": "bottom", "size": "large", "start_seconds": 1, "end_seconds": None}], self.dir / "worded.mp4")
        self.assertLess(whitest(0.5), 100)
        self.assertGreater(whitest(1.5), 200)
        with self.assertRaisesRegex(ValueError, "no letter for: ა"):
            m.add_text(self.dir / "t.mp4", [{"text": "ა", "place": "top", "size": "normal", "start_seconds": 0, "end_seconds": None}], self.dir / "no.mp4")

    def test_text_takes_the_font_with_its_letters_and_chinese_wraps_without_spaces(self):
        for text, name, face in [("Café", "ArchivoBlack-Regular.ttf", 0), ("С Новым годом 2026!", "NotoSans-Black.ttf", 0),
                                 ("Շնորհավոր 2026!", "NotoSansArmenian-Black.ttf", 0), ("メリー", "NotoSansCJK-Black.ttc", 0),
                                 ("메리", "NotoSansCJK-Black.ttc", 1), ("圣诞快乐 Magic Hour", "NotoSansCJK-Black.ttc", 2)]:
            font = m.text_lines(text, (1920, 1080), 0.052)[0]
            self.assertEqual((Path(font.path).name, font.index), (name, face))
        text = "圣诞快乐！我们祝您和您的家人新年快乐，万事如意，身体健康，心想事成。"
        lines = m.text_lines(text, (540, 310), 0.075)[2]
        self.assertGreater(len(lines), 1)
        self.assertEqual("".join(lines), text)
        self.assertEqual(m.text_lines("我们 don’t stop", (1920, 1080), 0.052)[2], ["我们 don't stop"])
        self.assertFalse([line for line in lines if line[0] in "，。！"])
        for text, others, face in [("直行便", "東京へようこそ", 0), ("欢迎光临", "ようこそ 환영합니다", 2), ("免費運送", "", 3),
                                   ("直接", "免費運送", 3), ("営業中", "", 0), ("免费・包邮", "", 2), ("看着電影", "", 3), ("★ Don’t wait", "", 0)]:
            self.assertEqual(m.text_lines(text, (1920, 1080), 0.052, others)[0].index, face)
        for text in ("ﾒﾘｰｸﾘｽﾏｽ" * 6, "支持Instagram、YouTube、TikTok、Facebook"):
            self.assertGreater(len(m.text_lines(text, (1080, 1920), 0.052)[2]), 1)
        self.assertEqual(m.text_lines("\ufa19谷\u200f e\u0301\ufe0f", (1920, 1080), 0.052)[2], ["\ufa19谷 é"])
        with self.assertRaisesRegex(ValueError, "no letter for"):
            m.text_lines("М\u0301осква", (1920, 1080), 0.052)

    def test_joined_scripts_are_drawn_joined_in_their_own_font_and_wrap(self):
        from PIL import Image

        def drawn(text, size=(1920, 1080)):
            return Image.open(m._text_png(text, size, self.dir / "j.png", 0.5, 0.052))

        def across(text):
            left, _, right, _ = drawn(text).getbbox()
            return right - left

        apart = "\u200c"   # keeps two letters from joining
        self.assertLess(across("سسسسسس"), across(apart.join("سسسسسس")) * 0.9)
        self.assertLess(across("क्ष"), across("क्" + apart + "ष") * 0.9)
        for letter, width in zip("سरಕ", (530, 476, 488)):   # another font or size gives another width
            self.assertAlmostEqual(across(f"{letter} HHHHHHHHHH"), width, delta=5)
        self.assertEqual(max(drawn("سلام").getdata()), (255, 255, 255, 255))
        for words in ("سال نو مبارک ", "नया साल मुबारक हो ", "ಹೊಸ ವರ್ಷದ ಶುಭಾಶಯಗಳು "):
            self.assertEqual(len(m._joined_lines(words, (640, 360), 0.075)[0]), 1)
            self.assertGreater(len(m._joined_lines(words * 5, (640, 360), 0.075)[0]), 1)
        first, blank, last = m._joined_lines("नमस्ते\r\n\r\nनमस्ते", (1920, 1080), 0.052)[0]
        self.assertIsNone(blank.getbbox())
        self.assertEqual(first.getbbox(), last.getbbox())
        for text in ("ರಾಷ್ಟ್ರ", "كُلُّ", "عٍ", "گًّ", "\ufdfd"):   # marks far above or below stay in the picture of their one line
            line, = m._joined_lines(text, (1920, 1080), 0.052)[0]
            self.assertTrue(0 < line.getbbox()[1] < line.getbbox()[3] < line.height)
        self.assertGreater(across("سلام \u06dd١٢"), across("سلام ١٢"))

        def dot_at_left(text):   # the full stop is at the end of the line: at the left when it reads from the right
            line = m._joined_lines(text, (1920, 1080), 0.052)[0][0]
            box = line.getbbox()
            return line.crop((box[0], 0, box[0] + 12, line.height)).getbbox()[1] > line.crop((box[2] - 12, 0, box[2], line.height)).getbbox()[1]

        for text, from_right in (("عرض من Magic Hour.", True), ("Magic Hour بهترین ابزار است.", True), ("He said سلام to everyone.", False)):
            self.assertEqual(dot_at_left(text), from_right, text)
        def ink(text, at):
            m._text_png(text, (1920, 1080), self.dir / "j.png", at, 0.075)
            return sum(p > 0 for p in Image.open(self.dir / "j.png").getchannel("A").getdata())

        self.assertEqual(ink("كُلُّ\nكُلُّ", 0.0), ink("كُلُّ\nكُلُّ", 0.5))   # marks are not cut at the top of the frame
        self.assertEqual(ink("كُلُّ عٍ شَّ\nكُلُّ", 0.5), ink("كُلُّ عٍ شَّ", 0.5) + ink("كُلُّ", 0.5))   # nor drawn over the line above
        self.assertIsNone(m._joined_lines("Привет\u061c мир", (1920, 1080), 0.052))   # an invisible Arabic mark does not choose the font
        self.assertGreater(across("{\\b1}سلام\\Nسلام"), across("سلام سلام"))   # typed commands are drawn, not run
        with self.assertRaisesRegex(ValueError, "no letter for: ❤"):
            m.check_text("سلام ❤", (1920, 1080), 0.052)
        with self.assertRaisesRegex(ValueError, "does not fit"):
            m.check_text("नमस्ते " * 200, (640, 360), 0.075)

    def test_probe_reports_a_turned_phone_video_as_shown(self):
        phone = self.dir / "phone.mp4"   # stored 640x360 with a rotation flag, as a phone stores a portrait video
        subprocess.check_call([m.ffmpeg_exe(), "-v", "error", "-y", "-display_rotation", "90", "-i", str(self.clip("l.mp4", "640x360", 1)), "-c", "copy", str(phone)])
        info = m.probe(phone)
        self.assertEqual((info["width"], info["height"]), (360, 640))

    def tone(self, name, seconds, freq=440):
        out = self.dir / name
        subprocess.check_call([m.ffmpeg_exe(), "-v", "error", "-y", "-f", "lavfi", "-i", f"sine=f={freq}:d={seconds}", str(out)])
        return out

    def test_sound_files_join_end_to_end_and_mix_over_each_other(self):
        music, voice = self.tone("music.wav", 4), self.tone("voice.wav", 2, 660)
        self.assertAlmostEqual(m.probe(m.join_audio([music, voice], self.dir / "j.m4a"))["seconds"], 6, delta=0.15)
        self.assertAlmostEqual(m.probe(m.mix_audio([{"file": music, "volume": 0.25}, {"file": voice, "at": 3}], self.dir / "m.m4a"))["seconds"], 5, delta=0.15)
