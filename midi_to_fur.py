#!/usr/bin/env python3
"""Best-effort MIDI to Furnace .fur converter.

This tool is intentionally conservative:
- it uses an existing Furnace module as a template
- it keeps the template's instruments, metadata, and chip setup
- it rewrites the pattern data from MIDI note events

The current implementation targets the Furnace 232-style module layout used by
the small `cdefg.fur` reference module in this repository.
"""

from __future__ import annotations

import argparse
import dataclasses
import importlib.util
import json
import pathlib
import sys
import struct
import zlib
from collections import defaultdict
from typing import Any



def default_template_path() -> pathlib.Path:
    tools_dir = pathlib.Path(__file__).resolve().parent
    candidate = tools_dir / "template.fur"
    if candidate.exists():
        return candidate
    repo_root = tools_dir.parents[0]
    return repo_root / "00-template/setup/ngdevkit-assets/music/ngdevkit.fur"


DEFAULT_TEMPLATE = default_template_path()
DEFAULT_INSTRUMENT = 0
DEFAULT_TICKS_PER_ROW = 120
DEFAULT_ROWS_PER_PATTERN = 256
ADPCM_A_DRUM_TRACK = 7
ADPCM_A_TRIGGER_NOTE = 108  # C-4 in Furnace's note numbering
MUCOM_FM_TRACK_TO_FURNACE_TRACK = {
    "A": 0,
    "B": 1,
    "C": 2,
    "H": 3,
}
PSG_TRACKS = frozenset({4, 5, 6})
FM_TRACKS = frozenset({0, 1, 2, 3})
GM_DRUM_TO_ADPCM_INSTRUMENT = {
    36: 0,  # kick
    35: 0,
    38: 1,  # snare
    40: 1,
    42: 2,  # hihat
    44: 2,
    46: 2,
    49: 3,  # cymbal
    57: 3,
}


@dataclasses.dataclass
class MidiEvent:
    tick: int
    order: int
    kind: str
    channel: int | None = None
    note: int | None = None
    velocity: int | None = None
    meta: dict[str, Any] = dataclasses.field(default_factory=dict)


@dataclasses.dataclass
class Interval:
    start: int
    end: int
    note: int
    velocity: int
    volume: int
    instrument: int


@dataclasses.dataclass
class RowData:
    note: int = -1
    ins: int = -1
    vol: int = -1

    def empty(self) -> bool:
        return self.note == -1 and self.ins == -1 and self.vol == -1


@dataclasses.dataclass(frozen=True)
class MucomVoice:
    number: int
    fb: int
    al: int
    name: str
    operators: list[dict[str, int]]


class BufferReader:
    def __init__(self, data: bytes):
        self.data = data
        self.pos = 0

    def read(self, count: int) -> bytes:
        out = self.data[self.pos:self.pos + count]
        self.pos += count
        return out

    def seek(self, pos: int) -> None:
        self.pos = pos

    def u1(self) -> int:
        val = struct.unpack_from("<B", self.data, self.pos)[0]
        self.pos += 1
        return val

    def u2(self) -> int:
        val = struct.unpack_from("<H", self.data, self.pos)[0]
        self.pos += 2
        return val

    def u4(self) -> int:
        val = struct.unpack_from("<I", self.data, self.pos)[0]
        self.pos += 4
        return val

    def uf4(self) -> float:
        val = struct.unpack_from("<f", self.data, self.pos)[0]
        self.pos += 4
        return val

    def ustr(self) -> str:
        out = bytearray()
        while True:
            b = self.u1()
            if b == 0:
                return out.decode("utf-8")
            out.append(b)


class MidiReader:
    def __init__(self, data: bytes):
        self.data = data
        self.pos = 0

    def read_u8(self) -> int:
        val = self.data[self.pos]
        self.pos += 1
        return val

    def read_u16(self) -> int:
        val = struct.unpack_from(">H", self.data, self.pos)[0]
        self.pos += 2
        return val

    def read_u32(self) -> int:
        val = struct.unpack_from(">I", self.data, self.pos)[0]
        self.pos += 4
        return val

    def read_bytes(self, count: int) -> bytes:
        out = self.data[self.pos:self.pos + count]
        self.pos += count
        return out

    def read_varlen(self) -> int:
        value = 0
        while True:
            b = self.read_u8()
            value = (value << 7) | (b & 0x7F)
            if not (b & 0x80):
                return value


def decode_module_bytes(path: pathlib.Path) -> bytes:
    data = path.read_bytes()
    try:
        return zlib.decompress(data)
    except zlib.error:
        return data


def parse_midi(path: pathlib.Path) -> tuple[int, list[MidiEvent], list[tuple[int, float]]]:
    data = path.read_bytes()
    r = MidiReader(data)
    if r.read_bytes(4) != b"MThd":
        raise ValueError(f"{path} is not a MIDI file")
    header_len = r.read_u32()
    if header_len < 6:
        raise ValueError("Invalid MIDI header")
    format_type = r.read_u16()
    track_count = r.read_u16()
    division = r.read_u16()
    if header_len > 6:
        r.read_bytes(header_len - 6)

    events: list[MidiEvent] = []
    tempo_events: list[tuple[int, float]] = []
    order = 0
    for _ in range(track_count):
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
                    raise ValueError("Running status without previous status")
                track.pos -= 1
                status = running_status
            elif status < 0xF0:
                running_status = status

            if status == 0xFF:
                meta_type = track.read_u8()
                length = track.read_varlen()
                payload = track.read_bytes(length)
                tempo_bpm: float | None = None
                if meta_type == 0x51 and length == 3:
                    us_per_qn = int.from_bytes(payload, "big")
                    if us_per_qn:
                        tempo_bpm = 60_000_000 / us_per_qn
                        tempo_events.append((tick, tempo_bpm))
                events.append(MidiEvent(tick=tick, order=order, kind="meta", meta={"meta_type": meta_type, "payload": payload, "tempo_bpm": tempo_bpm}))
                order += 1
                continue
            if status in (0xF0, 0xF7):
                length = track.read_varlen()
                track.read_bytes(length)
                continue

            event_type = status & 0xF0
            channel = status & 0x0F
            if event_type in (0xC0, 0xD0):
                data1 = track.read_u8()
                kind = "program_change" if event_type == 0xC0 else "channel_aftertouch"
                events.append(MidiEvent(tick=tick, order=order, kind=kind, channel=channel, note=data1))
                order += 1
                continue

            data1 = track.read_u8()
            data2 = track.read_u8()
            if event_type == 0x80:
                events.append(MidiEvent(tick=tick, order=order, kind="note_off", channel=channel, note=data1, velocity=data2))
            elif event_type == 0x90:
                events.append(MidiEvent(tick=tick, order=order, kind="note_on", channel=channel, note=data1, velocity=data2))
            elif event_type == 0xB0:
                events.append(MidiEvent(tick=tick, order=order, kind="control_change", channel=channel, note=data1, velocity=data2))
            elif event_type == 0xA0:
                events.append(MidiEvent(tick=tick, order=order, kind="poly_aftertouch", channel=channel, note=data1, velocity=data2))
            elif event_type == 0xE0:
                value = ((data2 & 0x7F) << 7) | (data1 & 0x7F)
                events.append(MidiEvent(tick=tick, order=order, kind="pitch_bend", channel=channel, note=value))
            else:
                events.append(MidiEvent(tick=tick, order=order, kind=f"unknown_{event_type:02x}", channel=channel, note=data1, velocity=data2))
            order += 1

    events.sort(key=lambda ev: (ev.tick, ev.order))
    if format_type not in (0, 1):
        raise ValueError(f"Unsupported MIDI format {format_type}")
    if not tempo_events:
        tempo_events = [(0, 120.0)]
    elif tempo_events[0][0] != 0:
        tempo_events.insert(0, (0, 120.0))
    return division, events, tempo_events


def midi_channel_to_track(channel: int) -> int:
    if channel == 9:
        return 16
    if channel < 9:
        return channel
    return channel - 1


def resolve_drum_instrument(note: int | None, instrument_count: int) -> int | None:
    if note is None:
        return None
    instrument = GM_DRUM_TO_ADPCM_INSTRUMENT.get(note)
    if instrument is None or instrument >= instrument_count:
        return None
    return instrument


def resolve_instrument(program: int, default_instrument: int, instrument_count: int) -> int:
    if instrument_count <= 0:
        return default_instrument
    if 0 <= program < instrument_count:
        return program
    return default_instrument


def scale_volume_for_track(track: int, volume: int) -> int:
    volume = max(0, int(volume))
    if track in PSG_TRACKS:
        return min(0x0F, volume // 8)
    return min(0x7F, volume)


def build_mucom_voice_maps(data: dict[str, Any], base_instrument_count: int) -> tuple[dict[int, int], dict[tuple[int, int, int], int]]:
    voices = {int(v["number"]): MucomVoice(number=int(v["number"]), fb=int(v["fb"]), al=int(v["al"]), name=str(v.get("name", "")), operators=[dict(op) for op in v.get("operators", [])]) for v in data.get("voices", [])}
    used: set[int] = set()
    note_map: dict[tuple[int, int, int], int] = {}
    for track in data.get("tracks", []):
        track_name = str(track.get("name", ""))
        if track_name not in MUCOM_FM_TRACK_TO_FURNACE_TRACK:
            continue
        for event in track.get("events", []):
            if event.get("kind") == "program":
                program = int(event.get("meta", {}).get("program", -1))
                if program in voices:
                    used.add(program)
            elif event.get("kind") == "note":
                program = int(event.get("meta", {}).get("program", -1))
                if program in voices:
                    used.add(program)
    program_map = {program: base_instrument_count + idx for idx, program in enumerate(sorted(used))}
    for track in data.get("tracks", []):
        track_name = str(track.get("name", ""))
        furnace_track = MUCOM_FM_TRACK_TO_FURNACE_TRACK.get(track_name)
        if furnace_track is None:
            continue
        for event in track.get("events", []):
            if event.get("kind") != "note":
                continue
            program = int(event.get("meta", {}).get("program", -1))
            mapped = program_map.get(program)
            midi_note = event.get("midi_note")
            tick = event.get("tick")
            if mapped is None or midi_note is None or tick is None:
                continue
            note_map[(furnace_track, int(tick), int(midi_note))] = mapped
    return program_map, note_map


def encode_fm_detune(detune: int) -> int:
    detune = max(0, min(7, int(detune)))
    mapping = {0: 3, 1: 4, 2: 5, 3: 6, 4: 7, 5: 2, 6: 1, 7: 0}
    return mapping[detune]


def build_fm_instrument_block(version: int, name: str, voice: MucomVoice) -> bytes:
    name_bytes = name.encode("utf-8", errors="replace")[:31] + b"\x00"
    payload = bytearray()
    payload.extend(struct.pack("<H", version))
    payload.extend(struct.pack("<H", 1))
    payload.extend(b"NA")
    payload.extend(struct.pack("<H", len(name_bytes)))
    payload.extend(name_bytes)
    fm = bytearray()
    fm.append(0xF4)
    fm.append(((voice.fb & 0x07) << 4) | (voice.al & 0x07))
    fm.append(0)
    fm.append(0x20)
    fm.append(0)
    for op in voice.operators:
        fm.append((encode_fm_detune(op.get("dt", 0)) << 4) | (op.get("ml", 0) & 0x0F))
        fm.append(op.get("tl", 0) & 0x7F)
        fm.append(((op.get("ks", 0) & 0x03) << 6) | (op.get("ar", 0) & 0x1F))
        fm.append(((op.get("am", 0) & 0x01) << 7) | (op.get("dr", 0) & 0x1F))
        fm.append(op.get("sr", 0) & 0x1F)
        fm.append(((op.get("sl", 0) & 0x0F) << 4) | (op.get("rr", 0) & 0x0F))
        fm.append(0)
        fm.append(0)
    payload.extend(b"FM")
    payload.extend(struct.pack("<H", len(fm)))
    payload.extend(fm)
    payload.extend(b"EN")
    return b"INS2" + struct.pack("<I", len(payload)) + bytes(payload)


def build_ssg_instrument_block(version: int, name: str = "MUCOM PSG") -> bytes:
    name_bytes = name.encode("utf-8", errors="replace")[:31] + b"\x00"
    payload = bytearray()
    payload.extend(struct.pack("<H", version))
    payload.extend(struct.pack("<H", 6))
    payload.extend(b"NA")
    payload.extend(struct.pack("<H", len(name_bytes)))
    payload.extend(name_bytes)
    ma = bytearray()
    ma.extend(struct.pack("<H", 8))
    # vol macro: one step at max volume.
    ma.extend(bytes([0, 1, 255, 255, 0, 0, 0, 1, 15]))
    # wave macro: one step, tone on / noise off / env off.
    ma.extend(bytes([3, 1, 255, 255, 0, 0, 0, 1, 1]))
    ma.append(255)
    payload.extend(b"MA")
    payload.extend(struct.pack("<H", len(ma)))
    payload.extend(ma)
    payload.extend(b"EN")
    return b"INS2" + struct.pack("<I", len(payload)) + bytes(payload)


def instrument_block_has_supported_feature(block: bytes) -> bool:
    if block[:4] != b"INS2":
        return False
    size = struct.unpack_from("<I", block, 4)[0]
    end = min(len(block), 8 + size)
    pos = 8 + 4
    while pos + 4 <= end:
        feat = block[pos : pos + 2]
        if feat in (b"FM", b"MA", b"SM"):
            return True
        if feat == b"EN":
            return False
        length = struct.unpack_from("<H", block, pos + 2)[0]
        pos += 4 + length
    return False


def tick_to_reference_units(tick: int, division: int, tempo_events: list[tuple[int, float]], reference_bpm: float) -> int:
    """Convert MIDI ticks to tempo-normalized row units.

    The returned value is scaled so that one quarter note at `reference_bpm`
    maps to `division` units. Tempo changes are folded into the result using
    the MIDI tempo map.
    """
    if division <= 0:
        division = 480
    if reference_bpm <= 0:
        reference_bpm = 120.0

    seconds = 0.0
    last_tick = 0
    last_bpm = tempo_events[0][1] if tempo_events else reference_bpm
    for tempo_tick, tempo_bpm in tempo_events[1:]:
        if tempo_tick >= tick:
            break
        span = tempo_tick - last_tick
        seconds += span * 60.0 / (last_bpm * division)
        last_tick = tempo_tick
        last_bpm = tempo_bpm
    seconds += (tick - last_tick) * 60.0 / (last_bpm * division)
    return max(0, int(round(seconds * reference_bpm * division / 60.0)))


def parse_template_layout(raw: bytes) -> dict[str, Any]:
    r = BufferReader(raw)
    if r.read(16) != b"-Furnace module-":
        raise ValueError("Template is not a Furnace module")
    version = r.u2()
    r.u2()
    info_desc = r.u4()
    r.seek(info_desc)
    if r.read(4) != b"INFO":
        raise ValueError("Template INFO block missing")
    info_size_pos = r.pos
    info_size = r.u4()  # block size
    r.u1()  # timebase
    r.u1()  # speed 1
    r.u1()  # speed 2
    r.u1()  # arpeggio
    frequency_pos = r.pos
    r.uf4()  # frequency
    pattern_len_pos = r.pos
    pattern_len = r.u2()
    nb_orders_pos = r.pos
    nb_orders = r.u2()
    r.read(2)  # highlights
    nb_instruments = r.u2()
    nb_wavetables = r.u2()
    nb_samples = r.u2()
    nb_patterns_pos = r.pos
    nb_patterns = r.u4()
    chips = list(r.read(32))
    chip_id = chips[0] if chips else 0
    tracks = 17 if chip_id == 0xA6 else 14
    r.read(32)  # chips vol
    r.read(32)  # chips pan
    chip_flags_pos = r.pos
    r.read(128)
    r.ustr()
    r.ustr()
    r.u4()  # tuning
    r.read(20)
    instrument_ptrs_pos = r.pos
    r.read(4 * nb_instruments)
    wavetable_ptrs_pos = r.pos
    r.read(4 * nb_wavetables)
    sample_ptrs_pos = r.pos
    r.read(4 * nb_samples)
    pattern_ptrs_pos = r.pos
    r.read(4 * nb_patterns)
    orders_pos = r.pos
    r.read(tracks * nb_orders)
    fxcolumns_pos = r.pos
    r.read(tracks)
    r.read(tracks)  # hide
    r.read(tracks)  # collapse
    for _ in range(tracks):
        r.ustr()
    for _ in range(tracks):
        r.ustr()
    r.ustr()  # comment
    r.uf4()  # master vol
    r.read(28)  # extended compat flags
    r.u2()  # virtual tempo numerator
    r.u2()  # virtual tempo denominator
    r.ustr()  # subsong name
    r.ustr()  # subsong comment
    r.u1()  # subsongs
    r.read(3)  # reserved
    r.ustr()  # system name
    r.ustr()  # game name
    r.ustr()  # song name jp
    r.ustr()  # song author jp
    r.ustr()  # system name jp
    r.ustr()  # game name jp
    r.read(12)  # extra chip output setting
    r.read(4 * r.u4())  # patchbay
    r.u1()  # auto patchbay
    r.read(8)  # compat flags
    speed_len_pos = r.pos
    speed_length = r.u1()
    speeds_pos = r.pos
    r.read(16)
    groove_count = r.u1()
    for _ in range(groove_count):
        r.read(17)
    asset_dir_ptrs_pos = r.pos
    r.read(12)
    # The pre-240 file stores the data block region separately from the header.
    # The block area begins at the first non-zero pointer referenced from the
    # INFO block.
    chip_flags = [struct.unpack_from("<I", raw, chip_flags_pos + i * 4)[0] for i in range(32)]
    asset_dir_ptrs = [struct.unpack_from("<I", raw, asset_dir_ptrs_pos + i * 4)[0] for i in range(3)]
    instrument_ptrs = [struct.unpack_from("<I", raw, instrument_ptrs_pos + i * 4)[0] for i in range(nb_instruments)]
    wavetable_ptrs = [struct.unpack_from("<I", raw, wavetable_ptrs_pos + i * 4)[0] for i in range(nb_wavetables)]
    sample_ptrs = [struct.unpack_from("<I", raw, sample_ptrs_pos + i * 4)[0] for i in range(nb_samples)]
    pattern_ptrs = [struct.unpack_from("<I", raw, pattern_ptrs_pos + i * 4)[0] for i in range(nb_patterns)]
    all_ptrs = [p for p in chip_flags + asset_dir_ptrs + instrument_ptrs + wavetable_ptrs + sample_ptrs + pattern_ptrs if p]
    blocks_start = min(all_ptrs) if all_ptrs else r.pos
    info_desc = struct.unpack_from("<I", raw, 20)[0]
    info_end = info_desc + 8 + info_size
    if version < 240:
        adir0 = raw.find(b"ADIR", info_end)
        if adir0 >= 0:
            actual_asset_dir_ptrs: list[int] = []
            pos = adir0
            for _ in range(3):
                if raw[pos : pos + 4] != b"ADIR":
                    break
                size = struct.unpack_from("<I", raw, pos + 4)[0]
                actual_asset_dir_ptrs.append(pos)
                pos += 8 + size
            if len(actual_asset_dir_ptrs) == 3:
                needle = b"".join(struct.pack("<I", ptr) for ptr in actual_asset_dir_ptrs)
                found = raw.find(needle, 0, adir0)
                if found >= 0:
                    asset_dir_ptrs_pos = found
                    asset_dir_ptrs = actual_asset_dir_ptrs
                    blocks_start = adir0
    return {
        "version": version,
        "info_desc": info_desc,
        "info_end": info_end,
        "info_size_pos": info_size_pos,
        "pattern_len_pos": pattern_len_pos,
        "pattern_len": pattern_len,
        "nb_orders_pos": nb_orders_pos,
        "nb_patterns_pos": nb_patterns_pos,
        "frequency_pos": frequency_pos,
        "chip_flags_pos": chip_flags_pos,
        "instrument_ptrs_pos": instrument_ptrs_pos,
        "wavetable_ptrs_pos": wavetable_ptrs_pos,
        "sample_ptrs_pos": sample_ptrs_pos,
        "pattern_ptrs_pos": pattern_ptrs_pos,
        "orders_pos": orders_pos,
        "fxcolumns_pos": fxcolumns_pos,
        "tracks": tracks,
        "nb_orders": nb_orders,
        "nb_instruments": nb_instruments,
        "nb_wavetables": nb_wavetables,
        "nb_samples": nb_samples,
        "nb_patterns": nb_patterns,
        "chip_id": chip_id,
        "blocks_start": blocks_start,
        "speed_len_pos": speed_len_pos,
        "speed_length": speed_length,
        "speeds_pos": speeds_pos,
        "asset_dir_ptrs_pos": asset_dir_ptrs_pos,
        "chip_flags": chip_flags,
        "asset_dir_ptrs": asset_dir_ptrs,
        "instrument_ptrs": instrument_ptrs,
        "wavetable_ptrs": wavetable_ptrs,
        "sample_ptrs": sample_ptrs,
        "pattern_ptrs": pattern_ptrs,
    }


def parse_blocks(raw: bytes, start: int) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = []
    pos = start
    while pos < len(raw):
        if pos + 8 > len(raw):
            raise ValueError("Truncated Furnace block")
        tag = raw[pos:pos + 4]
        size = struct.unpack_from("<I", raw, pos + 4)[0]
        total = 8 + size
        if pos + total > len(raw):
            raise ValueError(f"Truncated Furnace block {tag!r}")
        blocks.append({"tag": tag, "data": raw[pos:pos + total]})
        pos += total
    return blocks


def pack_u1(value: int) -> bytes:
    return struct.pack("<B", value & 0xFF)


def pack_u2(value: int) -> bytes:
    return struct.pack("<H", value & 0xFFFF)


def pack_u4(value: int) -> bytes:
    return struct.pack("<I", value & 0xFFFFFFFF)


def build_asset_dir_block(entry_count: int) -> bytes:
    payload = bytearray()
    if entry_count > 0:
        payload.extend(pack_u4(1))
        payload.extend(b"\x00")
        payload.extend(struct.pack("<H", entry_count))
        payload.extend(bytes(range(entry_count)))
    else:
        payload.extend(pack_u4(0))
    return b"ADIR" + pack_u4(len(payload)) + bytes(payload)


def pack_f4(value: float) -> bytes:
    return struct.pack("<f", float(value))


def pack_ustr(text: str) -> bytes:
    return text.encode("utf-8") + b"\x00"


def build_row_payload(row: RowData, fxcols: int = 1) -> bytes:
    desc = 0
    if row.note != -1:
        desc |= 0x01
    if row.ins != -1:
        desc |= 0x02
    if row.vol != -1:
        desc |= 0x04
    out = bytearray([desc])
    if row.note != -1:
        out.append(row.note & 0xFF)
    if row.ins != -1:
        out.append(row.ins & 0xFF)
    if row.vol != -1:
        out.append(row.vol & 0xFF)
    # No effect columns are emitted; desc bits stay clear.
    return bytes(out)


def emit_empty_run(out: bytearray, run: int) -> None:
    while run > 0:
        if run == 1:
            out.append(0x00)
            run -= 1
            continue
        seg = min(run, 128)
        out.append(0x80 | (seg - 2))
        run -= seg


def build_patn_block(channel: int, index: int, rows: list[RowData], fxcols: int = 1) -> bytes:
    payload = bytearray()
    payload.append(0x00)  # unused subsong
    payload.append(channel & 0xFF)
    payload.extend(pack_u2(index))
    payload.extend(pack_ustr(""))

    empty_run = 0
    for row in rows:
        if row.empty():
            empty_run += 1
            continue
        if empty_run:
            emit_empty_run(payload, empty_run)
            empty_run = 0
        payload.extend(build_row_payload(row, fxcols=fxcols))

    # Pattern data can stop early; the parser pads the remainder to pattern_len.
    payload.append(0xFF)
    return b"PATN" + pack_u4(len(payload)) + bytes(payload)


def build_rows_for_track(
    events: list[MidiEvent],
    track_count: int,
    ticks_per_row: int,
    default_instrument: int,
    instrument_count: int,
    sample_count: int,
    division: int,
    tempo_events: list[tuple[int, float]],
    reference_bpm: float,
    program_map: dict[int, int] | None = None,
    note_program_map: dict[tuple[int, int, int], int] | None = None,
    psg_instrument: int | None = None,
) -> tuple[int, list[dict[int, RowData]]]:
    if ticks_per_row <= 0:
        ticks_per_row = max(1, division // 4)

    # Collect events per tick, but process each tick in a stable order:
    # CC7 changes first, then note-offs, then note-ons.
    by_tick: dict[int, list[MidiEvent]] = defaultdict(list)
    for ev in events:
        by_tick[ev.tick].append(ev)

    current_volume = [100 for _ in range(track_count)]
    current_program = [default_instrument for _ in range(track_count)]
    active: dict[tuple[int, int], list[tuple[int, int, int, int]]] = defaultdict(list)
    intervals: dict[int, list[Interval]] = defaultdict(list)
    drum_hits: dict[int, dict[int, RowData]] = defaultdict(dict)
    volume_rows: dict[int, dict[int, int]] = defaultdict(dict)
    max_tick = 0
    use_adpcm_drums = track_count == 14 and instrument_count >= 4 and sample_count >= 4

    for tick in sorted(by_tick):
        tick_events = by_tick[tick]
        max_tick = max(max_tick, tick)
        # 0. program changes
        for ev in tick_events:
            if ev.kind == "program_change" and ev.channel is not None and ev.note is not None:
                if use_adpcm_drums and ev.channel == 9:
                    continue
                track = midi_channel_to_track(ev.channel)
                if track >= track_count:
                    continue
                if psg_instrument is not None and track in PSG_TRACKS:
                    current_program[track] = psg_instrument
                    continue
                mapped_program = ev.note
                if program_map and ev.note in program_map:
                    mapped_program = program_map[ev.note]
                current_program[track] = resolve_instrument(mapped_program, default_instrument, instrument_count)
        # 1. volume controls
        for ev in tick_events:
            if ev.kind == "control_change" and ev.channel is not None and ev.note == 7:
                if use_adpcm_drums and ev.channel == 9:
                    continue
                track = midi_channel_to_track(ev.channel)
                if track >= track_count:
                    continue
                current_volume[track] = int(ev.velocity or 0)
                row_tick = tick_to_reference_units(tick, division, tempo_events, reference_bpm)
                volume_rows[track][row_tick // ticks_per_row] = current_volume[track]
        # 2. note offs
        for ev in tick_events:
            if ev.channel is None or ev.note is None:
                continue
            if use_adpcm_drums and ev.channel == 9:
                continue
            track = midi_channel_to_track(ev.channel)
            if track >= track_count:
                continue
            if ev.kind == "note_off" or (ev.kind == "note_on" and (ev.velocity or 0) == 0):
                stack = active[(track, ev.note)]
                if stack:
                    start_tick, velocity, volume, instrument = stack.pop()
                    end_tick = max(tick, start_tick + 1)
                    start_unit = tick_to_reference_units(start_tick, division, tempo_events, reference_bpm)
                    end_unit = tick_to_reference_units(end_tick, division, tempo_events, reference_bpm)
                    if end_unit <= start_unit:
                        end_unit = start_unit + 1
                    intervals[track].append(Interval(start_unit, end_unit, ev.note, velocity, volume, instrument))
                    max_tick = max(max_tick, end_tick)
        # 3. note ons
        for ev in tick_events:
            if ev.kind != "note_on" or ev.channel is None or ev.note is None:
                continue
            if use_adpcm_drums and ev.channel == 9:
                velocity = int(ev.velocity or 0)
                if velocity <= 0:
                    continue
                instrument = resolve_drum_instrument(ev.note, instrument_count)
                if instrument is None:
                    continue
                row_tick = tick_to_reference_units(tick, division, tempo_events, reference_bpm)
                row_idx = row_tick // ticks_per_row
                drum_hits[ADPCM_A_DRUM_TRACK][row_idx] = RowData(
                    note=ADPCM_A_TRIGGER_NOTE,
                    ins=instrument,
                )
                max_tick = max(max_tick, tick)
                continue
            track = midi_channel_to_track(ev.channel)
            if track >= track_count:
                continue
            velocity = int(ev.velocity or 0)
            if velocity <= 0:
                continue
            instrument = current_program[track]
            if psg_instrument is not None and track in PSG_TRACKS:
                instrument = psg_instrument
            if note_program_map is not None:
                instrument = note_program_map.get((track, tick, ev.note), instrument)
            active[(track, ev.note)].append((tick, velocity, current_volume[track], instrument))

    # Close any dangling notes at the end of the file.
    for (track, note), stack in active.items():
        while stack:
            start_tick, velocity, volume, instrument = stack.pop()
            end_tick = max(start_tick + 1, max_tick + 1)
            start_unit = tick_to_reference_units(start_tick, division, tempo_events, reference_bpm)
            end_unit = tick_to_reference_units(end_tick, division, tempo_events, reference_bpm)
            if end_unit <= start_unit:
                end_unit = start_unit + 1
            intervals[track].append(Interval(start_unit, end_unit, note, velocity, volume, instrument))
            max_tick = max(max_tick, end_tick)

    max_unit = 0
    for track_intervals in intervals.values():
        for iv in track_intervals:
            max_unit = max(max_unit, iv.end)
    for track_rows in volume_rows.values():
        for row_idx in track_rows:
            max_unit = max(max_unit, row_idx * ticks_per_row)
    for track_rows in drum_hits.values():
        for row_idx in track_rows:
            max_unit = max(max_unit, row_idx * ticks_per_row)

    pattern_len = max(1, max_unit // ticks_per_row + 1)
    rows_by_track: list[dict[int, RowData]] = [dict() for _ in range(track_count)]

    for track, track_intervals in intervals.items():
        for iv in track_intervals:
            start_row = iv.start // ticks_per_row
            end_row = max(start_row + 1, (iv.end + ticks_per_row - 1) // ticks_per_row)
            row = rows_by_track[track].setdefault(start_row, RowData())
            # Furnace note numbers are offset by 5 octaves from MIDI note
            # numbers in the pattern view.
            row.note = 48 + iv.note
            row.ins = iv.instrument
            if track not in FM_TRACKS:
                row.vol = scale_volume_for_track(track, iv.volume)
            # Emit an explicit note-off when the note ends on a later row.
            # This is particularly important for PSG, which otherwise tends
            # to sustain through subsequent empty rows.
            stop_row = rows_by_track[track].setdefault(end_row, RowData())
            if end_row > start_row and stop_row.note == -1:
                stop_row.note = 180

    for track, vol_rows in volume_rows.items():
        for row_idx, vol in vol_rows.items():
            row = rows_by_track[track].setdefault(row_idx, RowData())
            if track not in FM_TRACKS:
                row.vol = scale_volume_for_track(track, vol)

    for track, hit_rows in drum_hits.items():
        for row_idx, row in hit_rows.items():
            rows_by_track[track][row_idx] = row

    return pattern_len, rows_by_track


def build_module(
    template_path: pathlib.Path,
    midi_path: pathlib.Path,
    output_path: pathlib.Path,
    ticks_per_row: int,
    default_instrument: int,
    rows_per_pattern: int,
    tempo_bpm: float | None = None,
    mucom_json_path: pathlib.Path | None = None,
) -> None:
    raw = decode_module_bytes(template_path)
    layout = parse_template_layout(raw)
    blocks = parse_blocks(raw, layout["blocks_start"])
    preserved_instrument_blocks = [
        block["data"] for block in blocks if block["tag"] == b"INS2" and instrument_block_has_supported_feature(block["data"])
    ]
    preserved_instrument_count = len(preserved_instrument_blocks)
    voice_program_map: dict[int, int] = {}
    note_program_map: dict[tuple[int, int, int], int] = {}
    extra_instrument_blocks: list[bytes] = []
    extra_instrument_count = 0
    psg_instrument: int | None = None
    if mucom_json_path is not None:
        mucom_data = json.loads(mucom_json_path.read_text(encoding="utf-8"))
        voice_by_number = {
            int(v["number"]): MucomVoice(
                number=int(v["number"]),
                fb=int(v["fb"]),
                al=int(v["al"]),
                name=str(v.get("name", "")),
                operators=[{k: int(val) for k, val in op.items()} for op in v.get("operators", [])],
            )
            for v in mucom_data.get("voices", [])
        }
        has_psg_notes = any(
            str(track.get("name", "")) in ("D", "E", "F")
            and any(event.get("kind") == "note" for event in track.get("events", []))
            for track in mucom_data.get("tracks", [])
        )
        voice_base_instrument = preserved_instrument_count + (1 if has_psg_notes else 0)
        voice_program_map, note_program_map = build_mucom_voice_maps(mucom_data, voice_base_instrument)
        if has_psg_notes:
            psg_instrument = preserved_instrument_count
            extra_instrument_blocks.append(build_ssg_instrument_block(layout["version"]))
        for program in sorted(voice_program_map):
            voice = voice_by_number.get(program)
            if voice is None:
                continue
            display_name = voice.name or f"MUCOM @{program}"
            extra_instrument_blocks.append(build_fm_instrument_block(layout["version"], display_name, voice))
        extra_instrument_count = len(extra_instrument_blocks)

    division, events, tempo_events = parse_midi(midi_path)
    reference_bpm = tempo_events[0][1] if tempo_events else 120.0
    if tempo_bpm is not None:
        reference_bpm = float(tempo_bpm)

    total_rows, rows_by_track = build_rows_for_track(
        events=events,
        track_count=layout["tracks"],
        ticks_per_row=ticks_per_row,
        default_instrument=default_instrument,
        instrument_count=preserved_instrument_count + extra_instrument_count,
        sample_count=layout["nb_samples"],
        division=division,
        tempo_events=tempo_events,
        reference_bpm=reference_bpm,
        program_map=voice_program_map,
        note_program_map=note_program_map,
        psg_instrument=psg_instrument,
    )

    if rows_per_pattern <= 0:
        raise ValueError("rows-per-pattern must be positive")
    if preserved_instrument_count + extra_instrument_count <= 0:
        has_notes = any(
            ev.kind == "note_on" and ev.channel != 9 and int(ev.velocity or 0) > 0
            for ev in events
        )
        if has_notes:
            raise ValueError(
                "no usable instruments are present in the output .fur. "
                "If you are converting MUCOM88 FM voices, run midi_to_fur.py "
                "with --json song.json so the voice definitions can be embedded."
            )
    pattern_len = min(rows_per_pattern, total_rows)
    order_count = max(1, (total_rows + pattern_len - 1) // pattern_len)
    pattern_count = order_count * layout["tracks"]

    # Rebuild the pre-240 header with expanded pattern-pointer and order tables.
    new_instrument_count = preserved_instrument_count + extra_instrument_count
    instrument_count_pos = layout["nb_orders_pos"] + 4
    wavetable_count_pos = instrument_count_pos + 2
    sample_count_pos = wavetable_count_pos + 2
    header = bytearray(raw[:layout["instrument_ptrs_pos"]])
    struct.pack_into("<H", header, layout["pattern_len_pos"], pattern_len)
    struct.pack_into("<H", header, layout["nb_orders_pos"], order_count)
    struct.pack_into("<H", header, instrument_count_pos, new_instrument_count)
    struct.pack_into("<H", header, wavetable_count_pos, layout["nb_wavetables"])
    struct.pack_into("<H", header, sample_count_pos, layout["nb_samples"])
    struct.pack_into("<I", header, layout["nb_patterns_pos"], pattern_count)
    # Furnace's base tempo field is scaled differently from BPM.
    furnace_base_tempo = float(reference_bpm) / 2.5
    struct.pack_into("<f", header, layout["frequency_pos"], furnace_base_tempo)
    header.extend(b"\x00" * (new_instrument_count * 4))
    header.extend(b"\x00" * (layout["nb_wavetables"] * 4))
    header.extend(b"\x00" * (layout["nb_samples"] * 4))
    header.extend(b"\x00" * (pattern_count * 4))
    orders = bytearray()
    for _channel in range(layout["tracks"]):
        for order_idx in range(order_count):
            orders.append(order_idx & 0xFF)
    header.extend(orders)
    tail_start_new = len(header)
    header.extend(raw[layout["fxcolumns_pos"]:layout["info_end"]])
    struct.pack_into("<I", header, layout["info_size_pos"], len(header) - 40)
    preserved_gap = raw[layout["info_end"]:layout["blocks_start"]]

    # Rebuild the blocks with one fixed-length pattern per track per order.
    # Keep the pattern directory in order-major layout: all channels for order
    # 0 first, then all channels for order 1, and so on.
    # Furnace can be picky about directory metadata blocks when the module is
    # regenerated, so we keep the core data blocks and rebuild the directory
    # pointers from the rewritten header instead.
    new_block_tags: list[bytes] = [
        block["tag"] for block in blocks if block["tag"] not in (b"PATN", b"ADIR", b"INS2")
    ]
    new_blocks: list[bytes] = [
        block["data"] for block in blocks if block["tag"] not in (b"PATN", b"ADIR", b"INS2")
    ]
    new_asset_dir_blocks = [
        build_asset_dir_block(new_instrument_count),
        build_asset_dir_block(layout["nb_wavetables"]),
        build_asset_dir_block(layout["nb_samples"]),
    ]
    new_blocks.extend(new_asset_dir_blocks)
    new_block_tags.extend([b"ADIR", b"ADIR", b"ADIR"])
    new_blocks.extend(preserved_instrument_blocks)
    new_block_tags.extend([b"INS2" for _ in preserved_instrument_blocks])
    new_blocks.extend(extra_instrument_blocks)
    new_block_tags.extend([b"INS2" for _ in extra_instrument_blocks])
    for order_idx in range(order_count):
        for channel in range(layout["tracks"]):
            row_start = order_idx * pattern_len
            track_rows = rows_by_track[channel]
            rows = [track_rows.get(row_start + i, RowData()) for i in range(pattern_len)]
            new_blocks.append(build_patn_block(channel, order_idx, rows, fxcols=1))
            new_block_tags.append(b"PATN")

    # Recompute block positions and patch pointer tables.
    out = bytearray(header)
    out.extend(preserved_gap)
    block_positions: list[int] = []
    for block in new_blocks:
        block_positions.append(len(out))
        out.extend(block)

    instrument_ptrs: list[int] = []
    sample_ptrs: list[int] = []
    pattern_ptrs: list[int] = []
    wavetable_ptrs: list[int] = []
    asset_dir_ptrs: list[int] = []
    flag_ptr = 0
    for tag, pos in zip(new_block_tags, block_positions):
        if tag == b"ADIR":
            asset_dir_ptrs.append(pos)
        elif tag == b"INS2":
            instrument_ptrs.append(pos)
        elif tag == b"SMP2":
            sample_ptrs.append(pos)
        elif tag == b"WAVE":
            wavetable_ptrs.append(pos)
        elif tag == b"PATN":
            pattern_ptrs.append(pos)
        elif tag == b"FLAG" and flag_ptr == 0:
            flag_ptr = pos

    # Patch pointer arrays in the header.
    if flag_ptr:
        struct.pack_into("<I", out, layout["chip_flags_pos"], flag_ptr)
    instrument_ptrs_pos = layout["instrument_ptrs_pos"]
    wavetable_ptrs_pos = instrument_ptrs_pos + new_instrument_count * 4
    sample_ptrs_pos = wavetable_ptrs_pos + layout["nb_wavetables"] * 4
    pattern_ptrs_pos = sample_ptrs_pos + layout["nb_samples"] * 4
    asset_dir_ptrs_pos = tail_start_new + (layout["asset_dir_ptrs_pos"] - layout["fxcolumns_pos"])
    for i, ptr in enumerate(asset_dir_ptrs[:3]):
        struct.pack_into("<I", out, asset_dir_ptrs_pos + i * 4, ptr)
    for i, ptr in enumerate(instrument_ptrs):
        struct.pack_into("<I", out, instrument_ptrs_pos + i * 4, ptr)
    for i, ptr in enumerate(wavetable_ptrs):
        struct.pack_into("<I", out, wavetable_ptrs_pos + i * 4, ptr)
    for i, ptr in enumerate(sample_ptrs):
        struct.pack_into("<I", out, sample_ptrs_pos + i * 4, ptr)
    for i, ptr in enumerate(pattern_ptrs):
        struct.pack_into("<I", out, pattern_ptrs_pos + i * 4, ptr)

    output_path.write_bytes(zlib.compress(bytes(out)))


def validate_output(output_path: pathlib.Path) -> None:
    try:
        import furtool as ng_furtool  # type: ignore
    except Exception as exc:
        system_furtool = pathlib.Path("/usr/bin/furtool.py")
        if not system_furtool.exists():
            raise SystemExit(f"validation failed for {output_path}: {exc}") from exc
        system_tool_dir = str(system_furtool.parent)
        if system_tool_dir not in sys.path:
            sys.path.insert(0, system_tool_dir)
        spec = importlib.util.spec_from_file_location("furtool", system_furtool)
        if spec is None or spec.loader is None:
            raise SystemExit(f"validation failed for {output_path}: {exc}") from exc
        ng_furtool = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(ng_furtool)
    try:
        bs = ng_furtool.load_module(str(output_path))
        ng_furtool.read_module(bs)
    except Exception as exc:
        raise SystemExit(f"validation failed for {output_path}: {exc}") from exc


def main() -> int:
    ap = argparse.ArgumentParser(description="Convert a MIDI file to a Furnace .fur module")
    ap.add_argument("midi", type=pathlib.Path, help="Input MIDI file")
    ap.add_argument("-o", "--output", type=pathlib.Path, required=True, help="Output .fur file")
    ap.add_argument("--template", type=pathlib.Path, default=DEFAULT_TEMPLATE, help="Template Furnace module")
    ap.add_argument("--ticks-per-row", type=int, default=DEFAULT_TICKS_PER_ROW, help="MIDI ticks per Furnace row; 0 selects an automatic value")
    ap.add_argument("--rows-per-pattern", type=int, default=DEFAULT_ROWS_PER_PATTERN, help="Maximum Furnace rows per pattern block")
    ap.add_argument("--instrument", type=int, default=DEFAULT_INSTRUMENT, help="Instrument index to assign to generated notes")
    ap.add_argument("--tempo-bpm", type=float, help="Override the base tempo used for Furnace playback")
    ap.add_argument("--json", dest="mucom_json", type=pathlib.Path, help="Optional JSON IR from mucom88_to_midi.py for voice-to-instrument mapping")
    ap.add_argument("--validate", action=argparse.BooleanOptionalAction, default=False, help="Validate the generated .fur by reading it back with furtool")
    args = ap.parse_args()

    build_module(
        template_path=args.template,
        midi_path=args.midi,
        output_path=args.output,
        ticks_per_row=args.ticks_per_row,
        default_instrument=args.instrument,
        rows_per_pattern=args.rows_per_pattern,
        tempo_bpm=args.tempo_bpm,
        mucom_json_path=args.mucom_json,
    )
    if args.validate:
        validate_output(args.output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
