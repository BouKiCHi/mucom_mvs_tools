#!/usr/bin/env python3
"""Best-effort MUCOM88 (.muc) to MIDI converter.

This is intentionally conservative:
- it parses the text form of MUCOM88 modules
- preserves metadata and raw commands in JSON
- converts note/rest streams to MIDI

It does not try to re-create Furnace's native .fur binary format.
The practical interchange path is:

    .muc -> .mid -> Furnace -> .fur

Supported command subset:
- tempo: tNNN
- octave: oN, <, >
- default length: lN
- volume: vN
- quantize/gate: qN (rendered as note-length shortening; q1..q8 are treated
  as 1/8-step gate ratios, q0 keeps the full length)
- instrument/program: @N (stored in JSON IR only)
- loops: [ ... ]N
- notes/rests: a-g, r, optional accidentals, lengths and dots

Everything else is preserved as raw command data in JSON and ignored for MIDI.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import math
import pathlib
import re
import struct
import sys
from typing import Any, Iterable

from mucom_voice import (
    VoiceDefinition,
    load_voice_dat,
    parse_binary_voice_block,
    parse_text_voice_block,
    strip_comment,
)


NOTE_OFFSETS = {
    "c": 0,
    "d": 2,
    "e": 4,
    "f": 5,
    "g": 7,
    "a": 9,
    "b": 11,
}


COMMAND_PREFIXES = set("oOlLtTvVqQpP@CDEFGHIJKLMNYySshHd")
TOKEN_STARTERS = set("[]<>cdefgabr()%^/!|*;")
DRUM_CHANNEL = 9
MUCOM_TRACK_TO_MIDI_CHANNEL = {
    "A": 0,
    "B": 1,
    "C": 2,
    "H": 3,
    "D": 4,
    "E": 5,
    "F": 6,
    "K": DRUM_CHANNEL,
}
TRACK_K_DRUM_MAP = {
    1: 36,   # Bass Drum 1
    11: 38,  # Acoustic Snare
}


@dataclasses.dataclass
class Token:
    kind: str
    raw: str
    value: Any = None


@dataclasses.dataclass
class TrackEvent:
    kind: str
    raw: str
    tick: int = 0
    duration: int = 0
    midi_note: int | None = None
    velocity: int | None = None
    meta: dict[str, Any] = dataclasses.field(default_factory=dict)


@dataclasses.dataclass
class TrackState:
    octave: int = 6
    default_length: int = 16
    clock_resolution: int = 128
    tempo_bpm: int = 120
    tempo_explicit: bool = False
    volume: int = 100
    program: int = 0
    gate: int | None = None
    length_in_clocks: int | None = None
    tie_next: bool = False


def dotted_length(base: int, dots: int) -> float:
    value = float(base)
    add = value / 2.0
    for _ in range(dots):
        value += add
        add /= 2.0
    return value


def length_to_ticks(denom: int, dots: int, ppqn: int) -> int:
    if denom <= 0:
        denom = 1
    beats = 4.0 / float(denom)
    beats *= dotted_length(1, dots)
    return max(1, int(round(ppqn * beats)))


def clocks_to_ticks(clocks: int, clock_resolution: int, ppqn: int) -> int:
    if clocks <= 0:
        clocks = 1
    clock_resolution = max(1, clock_resolution)
    return max(1, int(round(clocks * ppqn / float(clock_resolution))))


def t_value_to_bpm(t_value: int, clock_resolution: int) -> float:
    # MUCOM88's t command is a Timer-B register value, not a BPM value.
    # The relationship is approximate and depends on C.
    clock_resolution = max(1, clock_resolution)
    t_value = max(0, min(255, t_value))
    return 832000.0 / (float(256 - t_value) * float(clock_resolution))


def gate_played_clocks(clocks: int, gate: int | None) -> int:
    if gate is None or gate <= 0:
        return max(1, clocks)
    if gate <= 8:
        return max(1, int(round(clocks * gate / 8.0)))
    return max(1, clocks - min(gate, clocks - 1))


def length_to_count(denom: int, dots: int) -> int:
    if denom <= 0:
        denom = 1
    return max(1, int(round(128.0 / float(denom) * dotted_length(1, dots))))


def clocks_to_count(clocks: int, clock_resolution: int) -> int:
    if clocks <= 0:
        clocks = 1
    clock_resolution = max(1, clock_resolution)
    return max(1, int(round(clocks * clock_resolution / 128.0)))


def note_length_to_clocks(denom: int, dots: int, clock_resolution: int) -> int:
    if denom <= 0:
        denom = 1
    clock_resolution = max(1, clock_resolution)
    clocks = clock_resolution * 4.0 / float(denom)
    clocks *= dotted_length(1, dots)
    return max(1, int(round(clocks)))


def midi_note_number(note: str, octave: int, accidental: int = 0) -> int:
    return 12 * (octave + 1) + NOTE_OFFSETS[note.lower()] + accidental


def midi_channel_for_track(track_name: str) -> int | None:
    return MUCOM_TRACK_TO_MIDI_CHANNEL.get(track_name)


def midi_note_for_event(track_name: str, ev: TrackEvent) -> int:
    if track_name == "K":
        program = int(ev.meta.get("program", -1))
        if program in TRACK_K_DRUM_MAP:
            return TRACK_K_DRUM_MAP[program]
    return int(ev.midi_note or 60) & 0x7F


def varlen(value: int) -> bytes:
    value = int(value)
    if value < 0:
        raise ValueError("MIDI delta times must be non-negative")
    out = bytearray([value & 0x7F])
    value >>= 7
    while value:
        out.insert(0, 0x80 | (value & 0x7F))
        value >>= 7
    return bytes(out)


def write_midi(path: pathlib.Path, tracks: list[dict[str, Any]], ppqn: int = 480) -> None:
    def meta_track_name(name: str) -> bytes:
        data = name.encode("utf-8")
        return b"\x00\xff\x03" + varlen(len(data)) + data

    def tempo_meta(bpm: int) -> bytes:
        bpm = max(1, bpm)
        us_per_qn = int(round(60_000_000 / bpm))
        return b"\xff\x51\x03" + struct.pack(">I", us_per_qn)[1:]

    # Merge everything into a single track for maximum compatibility.
    merged: list[tuple[int, int, bytes]] = []
    order = 0
    has_tempo_event = False
    for track in tracks:
        track_name = str(track.get("name", ""))
        events = [TrackEvent(**ev) if isinstance(ev, dict) else ev for ev in track.get("events", [])]
        channel = track.get("channel")
        if channel is None:
            channel = midi_channel_for_track(track_name)
        if channel is None:
            continue
        for ev in events:
            if ev.kind == "tempo":
                has_tempo_event = True
                merged.append((ev.tick, order, b"\xff\x51\x03" + struct.pack(">I", int(round(60_000_000 / max(1, int(ev.meta.get("tempo", 120))))))[1:]))
                order += 1
            elif ev.kind == "volume":
                volume = int(ev.meta.get("volume", 100)) & 0x7F
                merged.append((ev.tick, order, bytes([0xB0 | channel, 7, volume])))
                order += 1
            elif ev.kind == "program":
                program = int(ev.meta.get("program", 0)) & 0x7F
                merged.append((ev.tick, order, bytes([0xC0 | channel, program])))
                order += 1
            elif ev.kind == "note":
                note = midi_note_for_event(track_name, ev)
                vel = int(ev.velocity or 100) & 0x7F
                dur = max(1, int(ev.duration))
                merged.append((ev.tick, order, bytes([0x90 | channel, note, vel])))
                order += 1
                merged.append((ev.tick + dur, order, bytes([0x80 | channel, note, 0x40])))
                order += 1

    merged.sort(key=lambda item: (item[0], item[1]))

    track = bytearray()
    track.extend(meta_track_name("MUCOM88 conversion"))
    current_time = 0
    for tick, _, payload in merged:
        delta = tick - current_time
        if delta < 0:
            delta = 0
        track.extend(varlen(delta))
        track.extend(payload)
        current_time = tick
    track.extend(b"\x00\xff\x2f\x00")
    chunks = [bytes(track)]

    with path.open("wb") as f:
        f.write(b"MThd")
        f.write(struct.pack(">IHHH", 6, 0, len(chunks), ppqn))
        for track in chunks:
            f.write(b"MTrk")
            f.write(struct.pack(">I", len(track)))
            f.write(track)


def tokenize(text: str) -> list[Token]:
    tokens: list[Token] = []
    i = 0
    n = len(text)

    def is_new_command_boundary(pos: int, prev: str) -> bool:
        if pos >= n:
            return False
        ch = text[pos]
        if ch in " \t\r\n[]<>":
            return True
        if ch in TOKEN_STARTERS:
            return True
        if ch in COMMAND_PREFIXES and prev and prev[-1] in "0123456789,.)":
            return True
        return False

    while i < n:
        ch = text[i]
        if ch.isspace():
            i += 1
            continue
        if ch == "[":
            tokens.append(Token("loop_open", "["))
            i += 1
            continue
        if ch == "]":
            j = i + 1
            while j < n and text[j].isdigit():
                j += 1
            repeat = int(text[i + 1 : j] or "1")
            tokens.append(Token("loop_close", text[i:j], repeat))
            i = j
            continue
        if ch in "<>":
            tokens.append(Token("octave_shift", ch, 1 if ch == ">" else -1))
            i += 1
            continue
        if ch == "&":
            tokens.append(Token("tie", "&"))
            i += 1
            continue
        if ch in "cdefgabr":
            j = i + 1
            if j < n and text[j] in "+-#":
                j += 1
            while j < n and text[j].isdigit():
                j += 1
            while j < n and text[j] == ".":
                j += 1
            tokens.append(Token("note" if ch.lower() != "r" else "rest", text[i:j]))
            i = j
            continue

        # Generic command. Consume a chunk and split at obvious command boundaries.
        j = i + 1
        while j < n and not is_new_command_boundary(j, text[i:j]):
            j += 1
        tokens.append(Token("command", text[i:j]))
        i = j

    return tokens


def parse_note_token(raw: str, state: TrackState) -> tuple[int, int]:
    m = re.match(r"^([a-grA-G])([+#-]?)(\d*)(\.*)$", raw)
    if not m:
        clocks = state.length_in_clocks if state.length_in_clocks is not None else note_length_to_clocks(state.default_length, 0, state.clock_resolution)
        return 0, clocks
    note = m.group(1).lower()
    acc = m.group(2)
    denom = int(m.group(3) or state.default_length)
    dots = len(m.group(4) or "")
    accidental = 0
    if acc in ("#", "+"):
        accidental = 1
    elif acc == "-":
        accidental = -1
    clocks = state.length_in_clocks if state.length_in_clocks is not None else note_length_to_clocks(denom, dots, state.clock_resolution)
    return midi_note_number(note, state.octave, accidental), clocks


def count_track_tokens(tokens: list[dict[str, Any]]) -> tuple[int, int]:
    def find_matching_loop_close(start_idx: int) -> int | None:
        depth = 0
        for i in range(start_idx + 1, len(tokens)):
            kind = tokens[i].get("kind")
            if kind == "loop_open":
                depth += 1
            elif kind == "loop_close":
                if depth == 0:
                    return i
                depth -= 1
        return None

    total = 0
    loop_start: int | None = None
    state = TrackState()

    def walk(idx: int, end_idx: int, stop_on_escape: bool) -> bool:
        nonlocal total, loop_start, state
        while idx < end_idx:
            tok = tokens[idx]
            kind = tok.get("kind")
            raw = tok.get("raw", "")

            if kind == "loop_open":
                close_idx = find_matching_loop_close(idx)
                if close_idx is None or close_idx >= end_idx:
                    idx += 1
                    continue
                repeat = max(1, int(tokens[close_idx].get("value") or 1))
                body_start = idx + 1
                body_end = close_idx
                for rep in range(repeat):
                    escaped = walk(body_start, body_end, rep == repeat - 1)
                    if escaped:
                        break
                idx = close_idx + 1
                continue

            if kind == "loop_close":
                return False

            if kind == "command":
                parse_command(raw, state, {})
                if raw == "L" and loop_start is None:
                    loop_start = total
                if raw == "/" and stop_on_escape:
                    return True
                idx += 1
                continue

            if kind == "octave_shift":
                state.octave = max(0, min(8, state.octave + int(tok.get("value") or 0)))
                idx += 1
                continue

            if kind == "tie":
                idx += 1
                continue

            if kind == "note":
                m = re.match(r"^([a-grA-G])([+#-]?)(\d*)(\.*)$", raw)
                if state.length_in_clocks is not None:
                    total += clocks_to_count(state.length_in_clocks, state.clock_resolution)
                else:
                    denom = int(m.group(3) or state.default_length) if m else state.default_length
                    dots = len(m.group(4) or "") if m else 0
                    total += clocks_to_count(length_to_count(denom, dots), state.clock_resolution)
                state.length_in_clocks = None
                idx += 1
                continue

            if kind == "rest":
                m = re.match(r"^r(\d*)(\.*)$", raw, re.IGNORECASE)
                if m and m.group(1):
                    total += clocks_to_count(length_to_count(int(m.group(1)), len(m.group(2) or "")), state.clock_resolution)
                elif state.length_in_clocks is not None:
                    total += clocks_to_count(state.length_in_clocks, state.clock_resolution)
                else:
                    total += clocks_to_count(length_to_count(state.default_length, len(m.group(2) or "") if m else 0), state.clock_resolution)
                state.length_in_clocks = None
                idx += 1
                continue

            idx += 1

        return False

    walk(0, len(tokens), False)
    loop = total - loop_start if loop_start is not None else 0
    return total, max(0, loop)


def parse_command(raw: str, state: TrackState, meta: dict[str, Any]) -> Token | None:
    if not raw:
        return None
    prefix = raw[0]
    payload = raw[1:]

    if prefix in ("o", "O") and payload.isdigit():
        state.octave = int(payload)
        return None
    if prefix == "L":
        meta["loop_label"] = raw
        return Token("loop_point", raw, {})
    if prefix == "l" and payload.isdigit():
        state.default_length = max(1, int(payload))
        return None
    if prefix in ("c", "C") and payload.isdigit():
        state.clock_resolution = max(1, int(payload))
        meta["clock_resolution"] = state.clock_resolution
        return Token("clock", raw, {"clock_resolution": state.clock_resolution})
    if prefix in ("t", "T") and payload.isdigit():
        raw_tempo = int(payload)
        if prefix == "t":
            state.tempo_bpm = t_value_to_bpm(raw_tempo, state.clock_resolution)
        else:
            state.tempo_bpm = max(1, raw_tempo)
        state.tempo_explicit = True
        meta["tempo"] = state.tempo_bpm
        meta["tempo_source"] = prefix
        meta["tempo_raw"] = raw_tempo
        return Token("tempo", raw, {"tempo": state.tempo_bpm, "source": prefix, "raw": raw_tempo})
    if prefix in ("v", "V") and payload.isdigit():
        state.volume = max(0, min(127, int(payload) * 8))
        meta["volume"] = state.volume
        return Token("volume", raw, {"volume": state.volume})
    if prefix in ("q", "Q") and payload.isdigit():
        state.gate = int(payload)
        meta["gate"] = state.gate
        return Token("gate", raw, {"gate": state.gate})
    if prefix == "@" and payload and re.match(r"^[0-9]+$", payload):
        state.program = int(payload)
        meta["program"] = state.program
        return Token("program", raw, {"program": state.program})
    if prefix == "%" and payload.isdigit():
        state.length_in_clocks = int(payload)
        meta["length_in_clocks"] = state.length_in_clocks
        return Token("clock_length", raw, {"length_in_clocks": state.length_in_clocks})
    # Everything else is retained in the JSON IR but ignored by the MIDI backend.
    return Token("raw_command", raw)


def parse_sequence(tokens: list[Token], idx: int, state: TrackState, ir: list[dict[str, Any]]) -> tuple[list[TrackEvent], int]:
    events: list[TrackEvent] = []
    current_tick = 0
    pending_tie = False

    def find_matching_loop_close(start_idx: int) -> int | None:
        depth = 0
        for i in range(start_idx + 1, len(tokens)):
            kind = tokens[i].kind
            if kind == "loop_open":
                depth += 1
            elif kind == "loop_close":
                if depth == 0:
                    return i
                depth -= 1
        return None

    def find_loop_escape(start_idx: int, end_idx: int) -> int | None:
        depth = 0
        for i in range(start_idx, end_idx):
            kind = tokens[i].kind
            if kind == "loop_open":
                depth += 1
                continue
            if kind == "loop_close":
                if depth > 0:
                    depth -= 1
                continue
            if kind == "command" and tokens[i].raw == "/" and depth == 0:
                return i
        return None

    while idx < len(tokens):
        tok = tokens[idx]

        if tok.kind == "loop_open":
            close_idx = find_matching_loop_close(idx)
            if close_idx is None:
                idx += 1
                continue
            repeat = max(1, int(tokens[close_idx].value or 1))
            body_start = idx + 1
            escape_idx = find_loop_escape(body_start, close_idx)
            for rep in range(repeat):
                body_end = escape_idx if escape_idx is not None and rep == repeat - 1 else close_idx
                sub_state = dataclasses.replace(state)
                sub_ir: list[dict[str, Any]] = []
                sub_events, sub_elapsed = parse_sequence(tokens[body_start:body_end], 0, sub_state, sub_ir)
                ir.extend(sub_ir)
                body_offset = current_tick
                body_end_tick = body_offset + sub_elapsed
                for ev in sub_events:
                    copied = dataclasses.replace(ev, tick=ev.tick + body_offset, meta=dict(ev.meta))
                    events.append(copied)
                    body_end_tick = max(body_end_tick, copied.tick + copied.duration)
                current_tick = body_end_tick
            idx = close_idx + 1
            continue

        if tok.kind == "loop_close":
            return events, current_tick

        if tok.kind == "octave_shift":
            state.octave = max(0, min(8, state.octave + int(tok.value)))
            idx += 1
            continue

        if tok.kind == "tie":
            pending_tie = True
            idx += 1
            continue

        if tok.kind == "command":
            parsed = parse_command(tok.raw, state, {})
            if parsed is not None:
                ir.append({"kind": parsed.kind, "raw": parsed.raw, "meta": parsed.value if isinstance(parsed.value, dict) else {}})
                if parsed.kind == "tempo":
                    events.append(TrackEvent("tempo", tok.raw, tick=current_tick, meta={"tempo": state.tempo_bpm, "source": parsed.value.get("source") if isinstance(parsed.value, dict) else None}))
                elif parsed.kind == "volume":
                    events.append(TrackEvent("volume", tok.raw, tick=current_tick, meta={"volume": state.volume}))
                elif parsed.kind == "program":
                    events.append(TrackEvent("program", tok.raw, tick=current_tick, meta={"program": state.program}))
                elif parsed.kind == "gate":
                    # gate is applied to subsequent notes as a clock offset
                    pass
            idx += 1
            continue

        if tok.kind in ("note", "rest"):
            if tok.kind == "rest":
                m = re.match(r"^r(\d*)(\.*)$", tok.raw, re.IGNORECASE)
                denom = int(m.group(1) or state.default_length) if m else state.default_length
                dots = len(m.group(2) or "") if m else 0
                clocks = state.length_in_clocks if state.length_in_clocks is not None else note_length_to_clocks(denom, dots, state.clock_resolution)
                dur = clocks_to_ticks(clocks, state.clock_resolution, 480)
                ir.append({"kind": "rest", "raw": tok.raw, "duration": dur})
                current_tick += dur
                pending_tie = False
                state.length_in_clocks = None
                idx += 1
                continue

            midi_note, clocks = parse_note_token(tok.raw, state)
            gate_clocks = state.gate if state.gate is not None else 0
            full_dur = clocks_to_ticks(clocks, state.clock_resolution, 480)
            played_clocks = gate_played_clocks(clocks, state.gate)
            dur = clocks_to_ticks(played_clocks, state.clock_resolution, 480)
            ev = TrackEvent(
                "note",
                tok.raw,
                tick=current_tick,
                duration=dur,
                midi_note=midi_note,
                velocity=state.volume,
                meta={
                    "clock_duration": clocks,
                    "gate_clocks": gate_clocks,
                    "program": state.program,
                },
            )
            if pending_tie and events and events[-1].kind == "note" and events[-1].midi_note == midi_note:
                events[-1].duration += dur
                events[-1].raw += "&" + tok.raw
                current_tick += full_dur
                pending_tie = False
            else:
                events.append(ev)
                current_tick += full_dur
                pending_tie = False
            ir.append({"kind": "note", "raw": tok.raw, "midi_note": midi_note, "duration": dur})
            state.length_in_clocks = None
            idx += 1
            continue

        idx += 1

    return events, current_tick


def parse_muc(path: pathlib.Path, voice_dat_override: pathlib.Path | None = None) -> dict[str, Any]:
    directives: dict[str, str] = {}
    tracks: dict[str, list[str]] = {}
    order: list[str] = []
    current_track: str | None = None
    inline_voice_defs: dict[int, VoiceDefinition] = {}
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    idx = 0

    while idx < len(lines):
        line = lines[idx]
        plain = strip_comment(line)
        stripped = plain.strip()
        if not stripped:
            idx += 1
            continue
        if re.match(r"^\s*@(\d+)(?::\s*\{)?\s*$", plain):
            voice, _next_idx = parse_text_voice_block(lines, idx, source=f"{path}:{idx + 1}")
            inline_voice_defs[voice.number] = voice
            idx += 6
            continue
        if re.match(r"^\s*@%\d+\s*$", plain):
            voice, _next_idx = parse_binary_voice_block(lines, idx, source=f"{path}:{idx + 1}")
            inline_voice_defs[voice.number] = voice
            idx += 8
            continue
        if stripped.startswith("#"):
            m = re.match(r"^#(\w+)\s*(.*)$", stripped)
            if m:
                directives[m.group(1).lower()] = m.group(2).strip()
            idx += 1
            continue
        m = re.match(r"^\s*([A-K])(?:\s+(.*)|\s*$|(?=\S))", line)
        if m:
            track = m.group(1)
            body = (m.group(2) or "").strip()
            current_track = track
            if track not in tracks:
                tracks[track] = []
                order.append(track)
            if body:
                tracks[track].append(body)
            idx += 1
            continue
        if current_track is not None:
            tracks[current_track].append(stripped)
        idx += 1

    voice_defs: dict[int, VoiceDefinition] = {}
    voice_file = directives.get("voice", "")
    voice_path: pathlib.Path | None = None
    if voice_dat_override is not None:
        voice_path = voice_dat_override.resolve()
    elif voice_file:
        voice_path = (path.parent / voice_file).resolve()
    if voice_path is not None:
        if voice_path.exists():
            voice_defs.update(load_voice_dat(voice_path))
        else:
            print(
                f"warning: voice data file was not found: {voice_path}",
                file=sys.stderr,
            )
    voice_defs.update(inline_voice_defs)

    result = {
        "source": str(path),
        "directives": directives,
        "track_order": [track for track in "ABCDEFGHIJK" if track in tracks] + [track for track in order if track not in "ABCDEFGHIJK"],
        "tracks": [],
        "voices": [voice.to_dict() for _, voice in sorted(voice_defs.items())],
    }

    for track_name in [track for track in "ABCDEFGHIJK" if track in tracks] + [track for track in order if track not in "ABCDEFGHIJK"]:
        text = " ".join(tracks[track_name])
        tokens = tokenize(text)
        state = TrackState()
        ir: list[dict[str, Any]] = []
        events, _ = parse_sequence(tokens, 0, state, ir)
        result["tracks"].append(
            {
                "name": track_name,
                "text": text,
                "tokens": [dataclasses.asdict(tok) for tok in tokens],
                "ir": ir,
                "events": [dataclasses.asdict(ev) for ev in events],
            }
        )

    return result


def build_midi_tracks(parsed: dict[str, Any]) -> list[dict[str, Any]]:
    midi_tracks: list[dict[str, Any]] = []
    for track in parsed["tracks"]:
        track_name = str(track["name"])
        channel = midi_channel_for_track(track_name)
        if channel is None:
            continue
        midi_tracks.append(
            {
                "name": track_name,
                "channel": channel,
                "events": [TrackEvent(**ev) for ev in track["events"]],
            }
        )
    return midi_tracks


def main() -> int:
    ap = argparse.ArgumentParser(description="Convert MUCOM88 .muc to MIDI and JSON IR")
    ap.add_argument("input", type=pathlib.Path, help="Input .muc file")
    ap.add_argument("-o", "--output", type=pathlib.Path, required=True, help="Output .mid file")
    ap.add_argument("--json", dest="json_output", type=pathlib.Path, help="Optional JSON IR output")
    ap.add_argument("--voice-dat", type=pathlib.Path, help="Override #voice lookup with an explicit voice.dat path")
    ap.add_argument("--ppqn", type=int, default=480, help="Ticks per quarter note for MIDI output")
    args = ap.parse_args()

    parsed = parse_muc(args.input, voice_dat_override=args.voice_dat)

    if args.json_output:
        args.json_output.write_text(json.dumps(parsed, indent=2, ensure_ascii=True), encoding="utf-8")

    midi_tracks = build_midi_tracks(parsed)
    write_midi(args.output, midi_tracks, ppqn=args.ppqn)

    counts_by_name: dict[str, tuple[int, int]] = {}
    for track in parsed["tracks"]:
        counts_by_name[track["name"]] = count_track_tokens(track["tokens"])

    print("[ Total count ]")
    total_parts: list[str] = []
    for name in "ABCDEFGHIJK":
        total, _loop = counts_by_name.get(name, (0, 0))
        total_parts.append(f"{name}:{total}")
    print(" ".join(total_parts), "")
    print("[ Loop count  ]")
    loop_parts: list[str] = []
    for name in "ABCDEFGHIJK":
        _total, loop = counts_by_name.get(name, (0, 0))
        loop_parts.append(f"{name}:{loop}")
    print(" ".join(loop_parts), "")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
