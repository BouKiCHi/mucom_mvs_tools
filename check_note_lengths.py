#!/usr/bin/env python3
"""Sanity-check MUCOM88 note-length parsing.

This verifies dotted lengths such as c8., c4..., and default-length notes.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from mucom88_to_midi import TrackState, note_length_to_clocks, parse_note_token


def main() -> int:
    clock_resolution = 192

    cases = [
        ("c8", 8, 0, 96),
        ("c8.", 8, 1, 144),
        ("c4...", 4, 3, 360),
    ]
    for raw, denom, dots, expected_clocks in cases:
        got = note_length_to_clocks(denom, dots, clock_resolution)
        assert got == expected_clocks, f"{raw}: expected {expected_clocks}, got {got}"
        print(f"{raw}: {got} clocks")

    state = TrackState(clock_resolution=clock_resolution, default_length=16)
    for raw, expected_clocks in [("f8.", 144), ("f8", 96), ("f4...", 360)]:
        _, clocks = parse_note_token(raw, state)
        assert clocks == expected_clocks, f"{raw}: expected {expected_clocks}, got {clocks}"
        print(f"{raw}: {clocks} clocks (parsed)")

    print("ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
