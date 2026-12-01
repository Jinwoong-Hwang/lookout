"""앱 빌드 때 만드는 알림음(macapp/gen_sound.py)이 macOS 알림음 조건을 지키는지 —
30초 이하 PCM wav, 소리가 실제로 나고, 시작·끝이 0 근처라 '틱' 잡음이 없다."""
import importlib.util
import os
import shutil
import struct
import tempfile
import unittest
import wave

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("gen_sound", os.path.join(HERE, "..", "macapp", "gen_sound.py"))
gen_sound = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gen_sound)


class GenSoundTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)

    def test_writes_a_short_clean_pcm_wav(self):
        path = os.path.join(self.dir, "Lookout.wav")
        gen_sound.write(path)
        with wave.open(path, "rb") as w:
            self.assertEqual((w.getnchannels(), w.getsampwidth(), w.getframerate()), (1, 2, 44100))
            frames = w.getnframes()
            data = struct.unpack(f"<{frames}h", w.readframes(frames))
        self.assertLess(frames / 44100, 30)          # macOS 알림음 상한
        peak = max(abs(v) for v in data) / 32767
        self.assertGreater(peak, 0.2)                # 들리는 크기
        self.assertLessEqual(peak, gen_sound.PEAK + 1e-3)  # 튀지 않게 상한을 지킨다
        self.assertLess(abs(data[0]), 50)            # 시작·끝이 0 근처 — 클릭 잡음 없음
        self.assertLess(abs(data[-1]), 50)


if __name__ == "__main__":
    unittest.main()
