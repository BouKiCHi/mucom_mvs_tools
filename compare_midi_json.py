#!/usr/bin/env python3
"""Compare MUCOM88 converter JSON IR against generated MIDI timing.

This is useful for checking whether note starts, note lengths, tempo changes,
and basic channel assignments survived the conversion.
"""

from __future__ import annotations

import argparse
import json
import re
import pathlib
import struct
from dataclasses import dataclass
from typing import Any


NOTE_NAMES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]
DRUM_CHANNEL = 9


@dataclass
class MidiEvent:
    tick: int
    delta: int
    kind: str
    channel: int | None = None
    note: int | None = None
    velocity: int | None = None
    meta_type: int | None = None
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


def midi_channel_for_track(index: int) -> int:
    channel = index
    if channel >= DRUM_CHANNEL:
        channel += 1
    return channel % 16


def parse_midi(path: pathlib.Path) -> tuple[int, list[MidiEvent]]:
    data = path.read_bytes()
    r = MidiReader(data)
    if r.read_bytes(4) != b"MThd":
        raise ValueError("Not a MIDI file")
    header_len = r.read_u32()
    if header_len < 6:
        raise ValueError("Invalid MIDI header")
    _fmt = r.read_u16()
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
                tempo_bpm = None
                if meta_type == 0x51 and len(payload) == 3:
                    us_per_qn = int.from_bytes(payload, "big")
                    if us_per_qn:
                        tempo_bpm = 60_000_000 / us_per_qn
                events.append(MidiEvent(tick=tick, delta=delta, kind="meta", meta_type=meta_type, tempo_bpm=tempo_bpm))
                if meta_type == 0x2F:
                    break
                continue

            if status in (0xF0, 0xF7):
                length = track.read_varlen()
                track.read_bytes(length)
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
            elif event_type == 0xB0:
                events.append(MidiEvent(tick=tick, delta=delta, kind="control_change", channel=channel, note=data1, velocity=data2))
            else:
                events.append(MidiEvent(tick=tick, delta=delta, kind=f"unknown_{event_type:02x}", channel=channel, note=data1, velocity=data2))

    return division, events


@dataclass
class JsonTrackView:
    channel: int
    name: str
    length_commands: list[str]
    notes: list[dict[str, Any]]
    tempos: list[dict[str, Any]]
    programs: list[dict[str, Any]]
    volumes: list[dict[str, Any]]


def load_json_tracks(path: pathlib.Path) -> list[JsonTrackView]:
    obj = json.loads(path.read_text(encoding="utf-8"))
    tracks: list[JsonTrackView] = []
    for idx, track in enumerate(obj.get("tracks", [])):
        channel = midi_channel_for_track(idx)
        length_commands = [
            tok.get("raw", "")
            for tok in track.get("tokens", [])
            if tok.get("kind") == "command" and re.match(r"^[lL]\d+$", tok.get("raw", ""))
        ]
        notes = [
            {
                "raw": ev.get("raw"),
                "tick": ev.get("tick", 0),
                "duration": ev.get("duration"),
                "midi_note": ev.get("midi_note"),
                "velocity": ev.get("velocity"),
                "clock_duration": ev.get("meta", {}).get("clock_duration"),
                "gate_clocks": ev.get("meta", {}).get("gate_clocks"),
            }
            for ev in track.get("events", [])
            if ev.get("kind") == "note"
        ]
        tempos = [ev for ev in track.get("events", []) if ev.get("kind") == "tempo"]
        programs = [ev for ev in track.get("events", []) if ev.get("kind") == "program"]
        volumes = [ev for ev in track.get("events", []) if ev.get("kind") == "volume"]
        tracks.append(JsonTrackView(channel=channel, name=track.get("name", f"track{idx}"), length_commands=length_commands, notes=notes, tempos=tempos, programs=programs, volumes=volumes))
    return tracks


def collect_midi_by_channel(events: list[MidiEvent]) -> dict[int, dict[str, list[Any]]]:
    out: dict[int, dict[str, list[Any]]] = {}
    note_stacks: dict[tuple[int, int], list[int]] = {}
    for ev in events:
        if ev.kind == "note_on" and ev.channel is not None and ev.note is not None:
            note_stacks.setdefault((ev.channel, ev.note), []).append((ev.tick, ev.velocity))
            continue
        if ev.kind == "note_off" and ev.channel is not None and ev.note is not None:
            stack = note_stacks.get((ev.channel, ev.note))
            if not stack:
                continue
            start, velocity = stack.pop(0)
            out.setdefault(ev.channel, {}).setdefault("notes", []).append(
                {"tick": start, "duration": ev.tick - start, "midi_note": ev.note, "velocity": velocity}
            )
            continue
        if ev.kind == "control_change" and ev.channel is not None and ev.note == 7:
            out.setdefault(ev.channel, {}).setdefault("volumes", []).append({"tick": ev.tick, "volume": ev.velocity})
            continue
        if ev.kind == "meta" and ev.meta_type == 0x51 and ev.tempo_bpm is not None:
            out.setdefault(-1, {}).setdefault("tempos", []).append({"tick": ev.tick, "tempo": round(ev.tempo_bpm)})
    return out


def summarize_diffs(json_tracks: list[JsonTrackView], midi_by_channel: dict[int, dict[str, list[Any]]], ignore_initial_tempo_120: bool) -> list[str]:
    lines: list[str] = []
    json_tempos = [{"tick": ev.get("tick", 0), "tempo": ev.get("meta", {}).get("tempo")} for track in json_tracks for ev in track.tempos]
    actual_tempos = midi_by_channel.get(-1, {}).get("tempos", [])
    if ignore_initial_tempo_120 and actual_tempos and actual_tempos[0].get("tick") == 0 and actual_tempos[0].get("tempo") == 120:
        actual_tempos = actual_tempos[1:]
    lines.append("[tempo global]")
    lines.extend(compare_seq("  tmp ", json_tempos, actual_tempos, note_fields=("tick", "tempo")))

    for track in json_tracks:
        actual = midi_by_channel.get(track.channel, {})
        expected_notes = track.notes
        actual_notes = actual.get("notes", [])
        expected_volumes = [{"tick": ev.get("tick", 0), "volume": ev.get("meta", {}).get("volume")} for ev in track.volumes]
        actual_volumes = actual.get("volumes", [])
        lines.append(f"[track {track.name} ch={track.channel}] notes expected={len(expected_notes)} actual={len(actual_notes)}")
        if track.length_commands:
            lines.append(f"  len  commands={', '.join(track.length_commands[:12])}{' ...' if len(track.length_commands) > 12 else ''}")
        if track.programs:
            prog_list = ", ".join(f"@{ev.get('meta', {}).get('program')}@{ev.get('tick', 0)}" for ev in track.programs[:12])
            lines.append(f"  prog commands={prog_list}{' ...' if len(track.programs) > 12 else ''}")
        lines.extend(compare_note_seq(expected_notes, actual_notes))
        lines.extend(compare_seq("  vol ", expected_volumes, actual_volumes, note_fields=("tick", "volume")))
    return lines


def compare_note_seq(expected: list[dict[str, Any]], actual: list[dict[str, Any]]) -> list[str]:
    lines: list[str] = []
    n = max(len(expected), len(actual))
    for i in range(min(n, 12)):
        e = expected[i] if i < len(expected) else None
        a = actual[i] if i < len(actual) else None
        if e == a:
            continue
        if e is None:
            lines.append(f"  note[{i}] extra actual {format_item(a, ('tick', 'duration', 'midi_note', 'velocity'))}")
            continue
        if a is None:
            lines.append(f"  note[{i}] missing actual expected {format_item(e, ('raw', 'tick', 'duration', 'midi_note', 'velocity', 'clock_duration', 'gate_clocks'))}")
            continue
        lines.append(f"  note[{i}] expected {format_item(e, ('raw', 'tick', 'duration', 'midi_note', 'velocity', 'clock_duration', 'gate_clocks'))}")
        lines.append(f"  note[{i}] actual   {format_item(a, ('tick', 'duration', 'midi_note', 'velocity'))}")
    if n > 12:
        lines.append(f"  note ... truncated ({n} items)")
    return lines


def compare_seq(prefix: str, expected: list[dict[str, Any]], actual: list[dict[str, Any]], note_fields: tuple[str, ...]) -> list[str]:
    lines: list[str] = []
    n = max(len(expected), len(actual))
    for i in range(min(n, 12)):
        e = expected[i] if i < len(expected) else None
        a = actual[i] if i < len(actual) else None
        if e == a:
            continue
        if e is None:
            lines.append(f"{prefix}[{i}] extra actual {format_item(a, note_fields)}")
            continue
        if a is None:
            lines.append(f"{prefix}[{i}] missing actual expected {format_item(e, note_fields)}")
            continue
        lines.append(f"{prefix}[{i}] expected {format_item(e, note_fields)}")
        lines.append(f"{prefix}[{i}] actual   {format_item(a, note_fields)}")
    if n > 12:
        lines.append(f"{prefix} ... truncated ({n} items)")
    return lines


def format_item(item: dict[str, Any] | None, fields: tuple[str, ...]) -> str:
    if item is None:
        return "None"
    parts = []
    for field in fields:
        parts.append(f"{field}={item.get(field)}")
    if "midi_note" in item and item.get("midi_note") is not None:
        parts.append(f"name={note_name(int(item['midi_note']))}")
    return "{" + ", ".join(parts) + "}"


def main() -> int:
    ap = argparse.ArgumentParser(description="Compare JSON IR with generated MIDI")
    ap.add_argument("json", type=pathlib.Path, help="JSON IR from mucom88_to_midi.py")
    ap.add_argument("midi", type=pathlib.Path, help="Generated MIDI file")
    ap.add_argument("--keep-default-tempo", action="store_true", help="Do not hide the writer's initial tempo=120 meta event")
    args = ap.parse_args()

    json_tracks = load_json_tracks(args.json)
    _division, midi_events = parse_midi(args.midi)
    midi_by_channel = collect_midi_by_channel(midi_events)

    print(f"# json={args.json}")
    print(f"# midi={args.midi}")
    print(f"# tracks={len(json_tracks)}")
    for line in summarize_diffs(json_tracks, midi_by_channel, ignore_initial_tempo_120=not args.keep_default_tempo):
        print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
