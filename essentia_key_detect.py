from __future__ import annotations

import json
import sys
from pathlib import Path

DEFAULT_SAMPLE_RATE = 22050


def main() -> int:
    if len(sys.argv) not in {2, 3}:
        raise SystemExit(
            "Usage: essentia_key_detect.py <audio_path> [sample_rate]"
        )

    audio_path = Path(sys.argv[1])
    sample_rate = int(sys.argv[2]) if len(sys.argv) == 3 else DEFAULT_SAMPLE_RATE

    if not audio_path.exists():
        raise FileNotFoundError(f"Audio file was not found: {audio_path}")

    try:
        import essentia.standard as es
    except ModuleNotFoundError as exc:
        raise ModuleNotFoundError(
            "Python package 'essentia' is not installed in this Python environment."
        ) from exc

    loader = es.MonoLoader(filename=str(audio_path), sampleRate=sample_rate)
    audio = loader()
    if len(audio) == 0:
        raise ValueError("Audio file was empty after loading.")

    key, scale, strength = es.KeyExtractor(
        sampleRate=sample_rate,
        profileType="bgate",
    )(audio)

    json.dump(
        {
            "key": key,
            "scale": scale,
            "strength": float(strength),
        },
        sys.stdout,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
