#!/usr/bin/env python3
"""Convert MUCOM88 voice.dat into MUCOM88 text voice definitions."""

from __future__ import annotations

import argparse
import pathlib
import sys

from mucom_voice import load_voice_dat


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Convert MUCOM88 voice.dat into text-form @N voice definitions."
    )
    parser.add_argument("input", type=pathlib.Path, help="path to voice.dat")
    parser.add_argument(
        "-o",
        "--output",
        type=pathlib.Path,
        help="write output to file instead of stdout",
    )
    parser.add_argument(
        "--skip-empty",
        action="store_true",
        help="skip voices whose decoded parameters are all zero",
    )
    return parser.parse_args()


def is_empty(voice: object) -> bool:
    total = int(getattr(voice, "fb")) + int(getattr(voice, "al"))
    for op in getattr(voice, "operators"):
        total += int(op.ar) + int(op.dr) + int(op.sr) + int(op.rr)
        total += int(op.sl) + int(op.tl) + int(op.ks) + int(op.ml) + int(op.dt)
    return total == 0


def format_voice(voice: object) -> str:
    lines = [f"  @{getattr(voice, 'number')}:{{", f"  {getattr(voice, 'fb'):2d}, {getattr(voice, 'al'):2d}"]
    name = getattr(voice, "name")
    for index, op in enumerate(getattr(voice, "operators")):
        suffix = f', "{name}"}}' if index == 3 else ""
        lines.append(
            f"  {op.ar:2d}, {op.dr:2d}, {op.sr:2d}, {op.rr:2d}, {op.sl:2d},"
            f"{op.tl:3d}, {op.ks:2d}, {op.ml:2d}, {op.dt:2d}{suffix}"
        )
    return "\n".join(lines)


def main() -> int:
    args = parse_args()
    voices = [voice for _, voice in sorted(load_voice_dat(args.input).items())]
    blocks = [format_voice(voice) for voice in voices if not (args.skip_empty and is_empty(voice))]
    text = "\n\n".join(blocks) + ("\n" if blocks else "")
    if args.output is not None:
        args.output.write_text(text, encoding="utf-8", newline="\n")
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
