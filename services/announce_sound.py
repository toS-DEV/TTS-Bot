# 内部API announce 用の通知音（鳩時計）。
#
# NENELoBo ポモドーロのフェーズ切替を、読み上げではなく鳩時計の音で
# 知らせるための音源。外部素材は使わず、ここでコード合成して wav を
# 生成し、voice_cache 配下へキャッシュする（再生成はファイルが無い
# ときだけ）。音量は再生側（audio_engine の volume フィルタ）で絞る
# 前提で、生成波形自体のピークは 0.7 程度に抑えてある。
#
# sound 名はホワイトリスト方式。内部APIから任意のファイルパスを
# 受け付けない（パス指定で任意ファイル再生にならないように）。
import math
import os
import struct
import wave
from pathlib import Path

# announce で受け付ける sound 名。増やすときはここへ足す。
SUPPORTED_SOUNDS = frozenset({"cuckoo"})

# volume の許容範囲。NENELoBo 側でも 0.05..0.30 に丸めて送るが、
# 大音量事故を防ぐため TTS 側でも必ずこの範囲へクランプする。
MIN_VOLUME = 0.05
MAX_VOLUME = 0.30
DEFAULT_VOLUME = 0.15

MIN_REPEAT = 1
MAX_REPEAT = 4

_SAMPLE_RATE = 48000
_PEAK = 0.7
# 鳩時計の二音（下降する短三度）。1音目・2音目の (周波数Hz, 長さ秒)。
_NOTES = ((659.25, 0.22), (554.37, 0.30))
_GAP_SEC = 0.06
_TAIL_SEC = 0.15

# 生成パラメータを変えたら版を上げて古いキャッシュと混ざらないようにする。
_CACHE_FILENAME = "cuckoo-v1.wav"


def clamp_volume(value: object) -> float | None:
    """volume を検証して 0.05..0.30 へクランプする。不正なら None。

    bool は int のサブクラスなので明示的に弾く。NaN / inf も弾く。
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    volume = float(value)
    if not math.isfinite(volume):
        return None
    return min(MAX_VOLUME, max(MIN_VOLUME, volume))


def clamp_repeat(value: object) -> int | None:
    """repeat を検証して 1..4 へクランプする。不正なら None。"""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return min(MAX_REPEAT, max(MIN_REPEAT, value))


def _render_note(freq: float, duration: float) -> list[float]:
    """1音分のサンプル（-1..1）。倍音とエンベロープで鳩らしくする。"""
    count = int(_SAMPLE_RATE * duration)
    samples = []
    phase = 0.0
    for i in range(count):
        t = i / _SAMPLE_RATE
        # わずかに音程を落として「クッコー」の下がり感を出す。
        current_freq = freq * (1.0 - 0.03 * (i / count))
        phase += 2.0 * math.pi * current_freq / _SAMPLE_RATE
        value = (
            math.sin(phase)
            + 0.35 * math.sin(2.0 * phase)
            + 0.12 * math.sin(3.0 * phase)
        ) / 1.47
        # 立ち上がり 12ms、末尾 40% で減衰。クリックノイズを防ぐ。
        attack = min(1.0, t / 0.012)
        decay_start = duration * 0.6
        decay = (
            1.0
            if t < decay_start
            else max(0.0, 1.0 - (t - decay_start) / (duration - decay_start))
        )
        samples.append(value * attack * decay)
    return samples


def render_cuckoo_samples() -> list[float]:
    """鳩時計1回分（二音＋間＋余韻）のサンプル列。ピークは _PEAK。"""
    samples: list[float] = []
    for index, (freq, duration) in enumerate(_NOTES):
        if index > 0:
            samples.extend([0.0] * int(_SAMPLE_RATE * _GAP_SEC))
        samples.extend(_render_note(freq, duration))
    samples.extend([0.0] * int(_SAMPLE_RATE * _TAIL_SEC))
    peak = max(abs(s) for s in samples) or 1.0
    scale = _PEAK / peak
    return [s * scale for s in samples]


def cuckoo_duration_sec() -> float:
    total = sum(duration for _freq, duration in _NOTES)
    return total + _GAP_SEC * (len(_NOTES) - 1) + _TAIL_SEC


def default_cache_dir() -> Path:
    """生成wavの置き場。voice_cache はボリュームマウントで書ける前提。"""
    override = os.getenv("TTS_ANNOUNCE_SOUND_DIR", "").strip()
    if override:
        return Path(override)
    return Path("voice_cache") / "announce"


def ensure_cuckoo_wav(cache_dir: Path | None = None) -> Path:
    """鳩時計wavを用意してパスを返す。無ければ生成して原子的に置く。"""
    directory = cache_dir if cache_dir is not None else default_cache_dir()
    path = directory / _CACHE_FILENAME
    if path.exists() and path.stat().st_size > 0:
        return path
    directory.mkdir(parents=True, exist_ok=True)
    frames = b"".join(
        struct.pack("<h", int(max(-1.0, min(1.0, s)) * 32767))
        for s in render_cuckoo_samples()
    )
    tmp_path = directory / f".{_CACHE_FILENAME}.tmp-{os.getpid()}"
    try:
        with wave.open(str(tmp_path), "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(_SAMPLE_RATE)
            wav.writeframes(frames)
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink()
    return path
