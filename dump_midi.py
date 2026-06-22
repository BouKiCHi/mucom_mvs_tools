#!/usr/bin/env python3
"""Dump a Standard MIDI File as a readable event table.

This is meant for checking timing, tempo changes, and note lengths when a
conversion looks suspicious.
"""

from __future__ import annotations

import argparse
import pathlib
import struct
from dataclasses import dataclass


NOTE_NAMES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]


@dataclass
class MidiEvent:
    tick: int
    delta: int
    kind: str
    channel: int | None = None
    note: int | None = None
    velocity: int | None = None
    meta_type: int | None = None
    text: str | None = None
    tempo_bpm: float | None = None


class MidiReader:
    def __init__(self, data: bytes):
        self.data = data
        self.pos = 0

    def read_u8(self) -> int:
        if self.pos >= len(self.data):
            raise ValueError("Unexpected EOF")
        value = self.data[self.pos]
        self.pos += 1
        return value

    def read_u16(self) -> int:
        return struct.unpack(">H", self.read_bytes(2))[0]

    def read_u32(self) -> int:
        return struct.unpack(">I", self.read_bytes(4))[0]

    def read_bytes(self, count: int) -> bytes:
        if self.pos + count > len(self.data):
            raise ValueError("Unexpected EOF")
        out = self.data[self.pos : self.pos + count]
        self.pos += count
        return out

    def read_varlen(self) -> int:
        value = 0
        while True:
            b = self.read_u8()
            value = (value << 7) | (b & 0x7F)
            if not (b & 0x80):
                return value


def note_name(note: int) -> str:
    octave = note // 12 - 1
    return f"{NOTE_NAMES[note % 12]}{octave}"


def parse_midi(path: pathlib.Path) -> tuple[int, list[MidiEvent]]:
    data = path.read_bytes()
    r = MidiReader(data)

    if r.read_bytes(4) != b"MThd":
        raise ValueError("Not a MIDI file")
    header_len = r.read_u32()
    if header_len < 6:
        raise ValueError("Invalid MIDI header")
    fmt = r.read_u16()
    ntrks = r.read_u16()
    division = r.read_u16()
    if header_len > 6:
        r.read_bytes(header_len - 6)

    events: list[MidiEvent] = []
    for _ in range(ntrks):
        if r.read_bytes(4) != b"MTrk":
            raise ValueError("Missing track chunk")
        track_len = r.read_u32()
        track = MidiReader(r.read_bytes(track_len))
        tick = 0
        running_status: int | None = None
        while track.pos < len(track.data):
            delta = track.read_varlen()
            tick += delta
            status = track.read_u8()
            if status < 0x80:
                if running_status is None:
                    raise ValueError("Running status without prior status")
                track.pos -= 1
                status = running_status
            else:
                running_status = status

            if status == 0xFF:
                meta_type = track.read_u8()
                length = track.read_varlen()
                payload = track.read_bytes(length)
                text: str | None = None
                tempo_bpm: float | None = None
                if meta_type in (0x01, 0x03, 0x05, 0x06, 0x07, 0x02, 0x09):
                    text = payload.decode("utf-8", errors="replace")
                elif meta_type == 0x51 and len(payload) == 3:
                    us_per_qn = int.from_bytes(payload, "big")
                    if us_per_qn:
                        tempo_bpm = 60_000_000 / us_per_qn
                events.append(
                    MidiEvent(
                        tick=tick,
                        delta=delta,
                        kind="meta",
                        meta_type=meta_type,
                        text=text,
                        tempo_bpm=tempo_bpm,
                    )
                )
                if meta_type == 0x2F:
                    break
                continue

            if status in (0xF0, 0xF7):
                length = track.read_varlen()
                track.read_bytes(length)
                events.append(MidiEvent(tick=tick, delta=delta, kind="sysex"))
                continue

            event_type = status & 0xF0
            channel = status & 0x0F

            if event_type in (0xC0, 0xD0):
                data1 = track.read_u8()
                kind = "program_change" if event_type == 0xC0 else "channel_pressure"
                events.append(MidiEvent(tick=tick, delta=delta, kind=kind, channel=channel, note=data1))
                continue

            data1 = track.read_u8()
            data2 = track.read_u8()
            if event_type == 0x80 or (event_type == 0x90 and data2 == 0):
                events.append(MidiEvent(tick=tick, delta=delta, kind="note_off", channel=channel, note=data1, velocity=data2))
            elif event_type == 0x90:
                events.append(MidiEvent(tick=tick, delta=delta, kind="note_on", channel=channel, note=data1, velocity=data2))
            elif event_type == 0xA0:
                events.append(MidiEvent(tick=tick, delta=delta, kind="poly_aftertouch", channel=channel, note=data1, velocity=data2))
            elif event_type == 0xB0:
                events.append(MidiEvent(tick=tick, delta=delta, kind="control_change", channel=channel, note=data1, velocity=data2))
            elif event_type == 0xE0:
                value = data1 | (data2 << 7)
                events.append(MidiEvent(tick=tick, delta=delta, kind="pitch_bend", channel=channel, note=value))
            else:
                events.append(MidiEvent(tick=tick, delta=delta, kind=f"unknown_{event_type:02x}", channel=channel, note=data1, velocity=data2))

    return division, events


def fmt_seconds(tick: int, division: int, tempo_map: list[tuple[int, int]]) -> float:
    if not tempo_map:
        tempo_map = [(0, 500000)]
    last_tick = 0
    last_us_per_qn = tempo_map[0][1]
    seconds = 0.0
    idx = 0
    while idx < len(tempo_map) and tempo_map[idx][0] <= tick:
        t, us_per_qn = tempo_map[idx]
        seconds += (t - last_tick) * last_us_per_qn / 1_000_000.0 / division
        last_tick = t
        last_us_per_qn = us_per_qn
        idx += 1
    seconds += (tick - last_tick) * last_us_per_qn / 1_000_000.0 / division
    return seconds


def main() -> int:
    ap = argparse.ArgumentParser(description="Dump MIDI events as text")
    ap.add_argument("input", type=pathlib.Path, help="Input .mid file")
    ap.add_argument("--limit", type=int, help="Stop after this many events")
    args = ap.parse_args()

    division, events = parse_midi(args.input)
    tempo_map: list[tuple[int, int]] = []
    for ev in events:
        if ev.kind == "meta" and ev.meta_type == 0x51 and ev.tempo_bpm is not None:
            us_per_qn = int(round(60_000_000 / ev.tempo_bpm))
            tempo_map.append((ev.tick, us_per_qn))

    print(f"# file={args.input}")
    print(f"# division={division}")
    for i, ev in enumerate(events, start=1):
        if args.limit is not None and i > args.limit:
            break
        seconds = fmt_seconds(ev.tick, division, tempo_map)
        base = f"{i:06d} tick={ev.tick:08d} sec={seconds:10.6f} delta={ev.delta:5d} kind={ev.kind}"
        if ev.kind in ("note_on", "note_off", "poly_aftertouch", "control_change", "pitch_bend"):
            note = note_name(ev.note) if ev.note is not None and ev.kind in ("note_on", "note_off", "poly_aftertouch") else ev.note
            print(f"{base} ch={ev.channel} note={note} vel={ev.velocity}")
        elif ev.kind == "program_change":
            print(f"{base} ch={ev.channel} program={ev.note}")
        elif ev.kind == "meta":
            extra = []
            if ev.meta_type is not None:
                extra.append(f"meta=0x{ev.meta_type:02x}")
            if ev.tempo_bpm is not None:
                extra.append(f"tempo_bpm={ev.tempo_bpm:.6f}")
            if ev.text is not None:
                extra.append(f"text={ev.text!r}")
            print(f"{base} {' '.join(extra)}")
        else:
            print(base)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
