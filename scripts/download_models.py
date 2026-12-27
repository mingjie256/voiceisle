# -*- coding: utf-8 -*-
"""Download and SHA-256 verify on-device ONNX audio models for 声屿 · VoiceIsle.

Models downloaded into `./models/`:
  1. FireRedVAD streaming neural VAD (~2.3 MB total, Apache-2.0)
     - `firered_vad.onnx`
     - `cmvn.json`
  2. 3D-Speaker ERes2NetV2 Chinese/multilingual speaker verification (~68.1 MB, Apache-2.0)
     - `3dspeaker_speech_eres2netv2_sv_zh-cn_16k-common.onnx`

Usage:
  python scripts/download_models.py             # Download all models (VAD + Voiceprint)
  python scripts/download_models.py --vad-only  # Download FireRedVAD only (~2.3 MB)
"""
from __future__ import annotations

import argparse
import hashlib
from pathlib import Path
import sys
import urllib.request

ROOT = Path(__file__).resolve().parent.parent
MODELS_DIR = ROOT / "models"

SPECS = [
    {
        "name": "firered_vad.onnx",
        "group": "vad",
        "sha256": "e91eb229a5f7c91d76976b186d89fa0798141abd473bcc06113a67ccfcf401f6",
        "urls": [
            "https://huggingface.co/Mazino0/fire-red-streaming-vad-onnx/resolve/main/firered_vad.onnx",
            "https://hf-mirror.com/Mazino0/fire-red-streaming-vad-onnx/resolve/main/firered_vad.onnx",
        ],
    },
    {
        "name": "cmvn.json",
        "group": "vad",
        "sha256": "f3dabbc5d611fd2d73edadb0730909b4f03ac93538cff75c6a43c23f4cd771b4",
        "urls": [
            "https://huggingface.co/Mazino0/fire-red-streaming-vad-onnx/resolve/main/cmvn.json",
            "https://hf-mirror.com/Mazino0/fire-red-streaming-vad-onnx/resolve/main/cmvn.json",
        ],
    },
    {
        "name": "3dspeaker_speech_eres2netv2_sv_zh-cn_16k-common.onnx",
        "group": "voiceprint",
        "sha256": "eda0bf86422a9725a3523d5a1d3d75dedf340664e0ba65cfc1c7b2a78b6cf0b5",
        "urls": [
            "https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/3dspeaker_speech_eres2netv2_sv_zh-cn_16k-common.onnx",
        ],
    },
]


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest().lower()


def download_verified(spec: dict) -> bool:
    MODELS_DIR.mkdir(parents=True, exist_ok=True)
    dest = MODELS_DIR / spec["name"]
    expected = spec["sha256"].lower()

    if dest.is_file() and sha256_file(dest) == expected:
        print(f"[SKIP] {spec['name']} already present and SHA-256 verified.")
        return True

    tmp = dest.with_suffix(dest.suffix + ".part")
    for url in spec["urls"]:
        try:
            print(f"[GET]  {spec['name']} <- {url}")
            req = urllib.request.Request(url, headers={"User-Agent": "VoiceIsle-ModelDownloader/1.0"})
            with urllib.request.urlopen(req, timeout=60) as resp, tmp.open("wb") as out:
                total = int(resp.headers.get("Content-Length") or 0)
                done = 0
                while True:
                    chunk = resp.read(256 * 1024)
                    if not chunk:
                        break
                    out.write(chunk)
                    done += len(chunk)
                    if total > 0:
                        pct = done * 100.0 / total
                        print(f"\r       {done / 1048576:.1f} / {total / 1048576:.1f} MB ({pct:.0f}%)", end="", flush=True)
            print()
            got = sha256_file(tmp)
            if got != expected:
                print(f"[WARN] SHA-256 mismatch for {spec['name']}: got {got}, expected {expected}")
                tmp.unlink(missing_ok=True)
                continue
            tmp.replace(dest)
            print(f"[OK]   {spec['name']} verified ({dest.stat().st_size / 1048576:.2f} MB).")
            return True
        except Exception as exc:
            print(f"\n[WARN] Failed from {url}: {exc}")
            tmp.unlink(missing_ok=True)
    print(f"[FAIL] Could not download verified {spec['name']}.")
    return False


def main() -> int:
    ap = argparse.ArgumentParser(description="Download verified ONNX audio models for 声屿 · VoiceIsle")
    ap.add_argument("--vad-only", action="store_true", help="Only download FireRedVAD weights (~2.3 MB)")
    args = ap.parse_args()

    selected = [s for s in SPECS if not args.vad_only or s["group"] == "vad"]
    all_ok = all(download_verified(s) for s in selected)
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
