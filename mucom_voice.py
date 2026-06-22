#!/usr/bin/env python3
"""Shared MUCOM88 voice parsing helpers."""

from __future__ import annotations

import dataclasses
import pathlib
import re
from typing import Any


VOICE_COUNT = 256
VOICE_SIZE = 32
FILE_SIZE = VOICE_COUNT * VOICE_SIZE
OPERATOR_ORDER = (0, 2, 1, 3)


@dataclasses.dataclass(frozen=True)
class OperatorParams:
    ar: int
    dr: int
    sr: int
    rr: int
    sl: int
    tl: int
    ks: int
    ml: int
    dt: int
    am: int = 0

    def to_dict(self) -> dict[str, int]:
        return dataclasses.asdict(self)


@dataclasses.dataclass(frozen=True)
class VoiceDefinition:
    number: int
    fb: int
    al: int
    operators: tuple[OperatorParams, OperatorParams, OperatorParams, OperatorParams]
    name: str = ""
    source: str = ""
    source_type: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "number": self.number,
            "fb": self.fb,
            "al": self.al,
            "name": self.name,
            "source": self.source,
            "source_type": self.source_type,
            "operators": [op.to_dict() for op in self.operators],
        }


def parse_int_token(token: str) -> int:
    token = token.strip()
    if token.startswith("$"):
        return int(token[1:], 16)
    return int(token, 10)


def strip_comment(line: str) -> str:
    return line.split(";", 1)[0].rstrip()


def extract_numbers(line: str) -> list[int]:
    return [parse_int_token(tok) for tok in re.findall(r"\$[0-9A-Fa-f]+|-?\d+", line)]


def decode_name(raw: bytes) -> str:
    chars: list[str] = []
    for byte in raw:
        if byte == 0x00:
            continue
        if 0x20 <= byte <= 0x7E:
            chars.append(chr(byte))
            continue
        if 0xA1 <= byte <= 0xDF:
            chars.append(bytes([byte]).decode("cp932"))
    return "".join(chars).strip()


def decode_operator_from_record(record: bytes, text_op_index: int) -> OperatorParams:
    stored_index = OPERATOR_ORDER[text_op_index]
    dt_ml = record[1 + stored_index]
    tl = record[5 + stored_index]
    ks_ar = record[9 + stored_index]
    am_dr = record[13 + stored_index]
    sr = record[17 + stored_index]
    sl_rr = record[21 + stored_index]
    return OperatorParams(
        ar=ks_ar & 0x1F,
        dr=am_dr & 0x1F,
        sr=sr & 0x1F,
        rr=sl_rr & 0x0F,
        sl=(sl_rr >> 4) & 0x0F,
        tl=tl & 0x7F,
        ks=(ks_ar >> 6) & 0x03,
        ml=dt_ml & 0x1F,
        dt=(dt_ml >> 5) & 0x07,
        am=(am_dr >> 7) & 0x01,
    )


def decode_voice_record(record: bytes, slot_index: int, source: str = "") -> VoiceDefinition:
    if len(record) != VOICE_SIZE:
        raise ValueError(f"voice slot {slot_index}: expected {VOICE_SIZE} bytes, got {len(record)}")
    fb_al = record[25]
    return VoiceDefinition(
        number=slot_index,
        fb=(fb_al >> 3) & 0x07,
        al=fb_al & 0x07,
        operators=tuple(decode_operator_from_record(record, op_index) for op_index in range(4)),
        name=decode_name(record[26:32]),
        source=source,
        source_type="voice.dat",
    )


def load_voice_dat(path: pathlib.Path) -> dict[int, VoiceDefinition]:
    data = path.read_bytes()
    if len(data) != FILE_SIZE:
        raise ValueError(f"{path}: expected {FILE_SIZE} bytes, got {len(data)}")
    out: dict[int, VoiceDefinition] = {}
    for slot_index in range(VOICE_COUNT):
        offset = slot_index * VOICE_SIZE
        record = data[offset : offset + VOICE_SIZE]
        out[slot_index] = decode_voice_record(record, slot_index, source=str(path))
    return out


def parse_text_voice_block(lines: list[str], start: int, source: str = "") -> tuple[VoiceDefinition, int]:
    header = strip_comment(lines[start]).strip()
    match = re.match(r"^@(\d+)(?::\s*\{)?$", header)
    if not match:
        raise ValueError(f"invalid text voice header at line {start + 1}: {lines[start]!r}")
    number = int(match.group(1))
    if start + 5 >= len(lines):
        raise ValueError(f"incomplete text voice block at line {start + 1}")

    fb_al = extract_numbers(strip_comment(lines[start + 1]))
    if len(fb_al) < 2:
        raise ValueError(f"voice @{number}: missing FB/AL")

    ops: list[OperatorParams] = []
    name = ""
    for op_index in range(4):
        raw_line = strip_comment(lines[start + 2 + op_index])
        values = extract_numbers(raw_line)
        if len(values) < 9:
            raise ValueError(f"voice @{number}: operator {op_index + 1} missing parameters")
        quoted = re.search(r'"([^"]*)"', raw_line)
        if quoted:
            name = quoted.group(1)
        ops.append(
            OperatorParams(
                ar=values[0],
                dr=values[1],
                sr=values[2],
                rr=values[3],
                sl=values[4],
                tl=values[5],
                ks=values[6],
                ml=values[7],
                dt=values[8],
                am=0,
            )
        )

    voice = VoiceDefinition(
        number=number,
        fb=fb_al[0],
        al=fb_al[1],
        operators=tuple(ops),
        name=name.strip()[:6],
        source=source,
        source_type="mml-text",
    )
    return voice, start + 6


def parse_binary_voice_block(lines: list[str], start: int, source: str = "") -> tuple[VoiceDefinition, int]:
    header = strip_comment(lines[start]).strip()
    match = re.match(r"^@%(\d+)$", header)
    if not match:
        raise ValueError(f"invalid binary voice header at line {start + 1}: {lines[start]!r}")
    number = int(match.group(1))
    if start + 7 >= len(lines):
        raise ValueError(f"incomplete binary voice block at line {start + 1}")

    rows: list[list[int]] = []
    for row_index in range(6):
        values = extract_numbers(strip_comment(lines[start + 1 + row_index]))
        if len(values) < 4:
            raise ValueError(f"voice @%{number}: row {row_index + 1} missing parameters")
        rows.append(values[:4])
    fb_al_row = extract_numbers(strip_comment(lines[start + 7]))
    if not fb_al_row:
        raise ValueError(f"voice @%{number}: missing FB/AL")

    record = bytearray(VOICE_SIZE)
    record[0] = number & 0xFF
    for row_index, base in enumerate((1, 5, 9, 13, 17, 21)):
        for col in range(4):
            record[base + col] = rows[row_index][col] & 0xFF
    record[25] = fb_al_row[0] & 0xFF

    voice = decode_voice_record(bytes(record), number, source=source)
    return dataclasses.replace(voice, source_type="mml-binary"), start + 8


def parse_inline_voice_definitions(lines: list[str], source: str = "") -> dict[int, VoiceDefinition]:
    voices: dict[int, VoiceDefinition] = {}
    idx = 0
    while idx < len(lines):
        stripped = strip_comment(lines[idx]).strip()
        if re.match(r"^@(\d+)(?::\s*\{)?$", stripped):
            voice, idx = parse_text_voice_block(lines, idx, source=source)
            voices[voice.number] = voice
            continue
        if re.match(r"^@%\d+$", stripped):
            voice, idx = parse_binary_voice_block(lines, idx, source=source)
            voices[voice.number] = voice
            continue
        idx += 1
    return voices
