"""Lookout 알림음 생성기: 나무 건반(마림바)을 부드럽게 두 번 친 '톡-톡'(G5 → C6).

녹음 파일을 들고 다니지 않고 아이콘(gen_icon.swift)처럼 빌드 때 만든다. 표준 라이브러리만 쓴다.
각 음은 사인파 기본음에 마림바 특유의 3.93배 배음을 아주 짧게 얹어 나무를 친 결을 내고,
금방 잦아든다. 끝 30ms 를 0으로 닫아 '틱' 잡음을 막는다.
macOS 알림음은 30초 이하의 aiff·wav·caf 여야 한다 — 이건 0.8초짜리 16-bit PCM wav 다.

  python3 gen_sound.py Lookout.wav
"""
import math
import struct
import sys
import wave

RATE = 44100
LENGTH = 0.8      # 초
PEAK = 0.45       # 최대 진폭(0~1) — 튀지 않게
ATTACK = 0.0015   # 말렛이 닿는 순간
FADE = 0.03

# (시작 초, 기본 주파수 Hz, 세기)
NOTES = ((0.00, 784.0, 1.0), (0.12, 1046.5, 0.8))
# (주파수 배수, 세기, 감쇠 시간 초) — 3.93배는 마림바 건반의 첫 배음
PARTIALS = ((1.0, 1.0, 0.14), (3.93, 0.12, 0.02))


def samples():
    n = int(RATE * LENGTH)
    out = [0.0] * n
    for start, freq, amp in NOTES:
        s0 = int(start * RATE)
        for i in range(n - s0):
            t = i / RATE
            env = min(1.0, t / ATTACK)
            v = sum(a * math.exp(-t / tau) * math.sin(2 * math.pi * freq * k * t)
                    for k, a, tau in PARTIALS)
            out[s0 + i] += amp * env * v
    top = max(abs(v) for v in out) or 1.0
    out = [v / top * PEAK for v in out]
    fade = int(FADE * RATE)
    for i in range(fade):
        out[n - fade + i] *= 1 - i / fade
    return out


def write(path):
    data = samples()
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(b"".join(struct.pack("<h", round(v * 32767)) for v in data))


if __name__ == "__main__":
    write(sys.argv[1] if len(sys.argv) > 1 else "Lookout.wav")
