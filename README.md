# MUCOM88 conversion helpers

## `mucom88_to_midi.py`

Best-effort converter for `.muc` files.

Example:

```bash
python3 tools/mucom88_to_midi.py song.muc -o song.mid --json song.json
```

If `#voice voice.dat` is not next to the `.muc`, pass it explicitly:

```bash
python3 tools/mucom88_to_midi.py song.muc -o song.mid --json song.json --voice-dat path/to/voice.dat
```

What it does:
- parses MUCOM88 text modules
- preserves directives and unsupported commands in JSON
- emits a MIDI file for further editing in Furnace
- emits `@N` as MIDI program changes and also preserves them in JSON
- collects `#voice` / inline FM voice definitions into the JSON IR
- prints MUCOM88-style `Total count` and `Loop count` for each track
- treats `T` as a direct BPM-style tempo when present
- converts `t` from MUCOM88 Timer-B values using the current `C` setting
- uses `C` as the MUCOM88 clock resolution for clock-based lengths
- reports count values in MUCOM88 clock units, so `C192` tracks print 1.5x the
  `C128`-normalized lengths
- applies `q` as note-length shortening; `q1..q8` act like 1/8-step gate ratios

Practical workflow:
1. convert `.muc` to `.mid`
2. either open the MIDI in Furnace and fine-tune it manually, or use
   `tools/midi_to_fur.py` to produce a Furnace module directly
3. fine-tune instruments, envelopes, and chip-specific effects if needed
4. save or re-export the result as `.fur`

This is intentionally conservative. Direct `.fur` generation is handled by
`midi_to_fur.py`, but it uses a template-based best-effort writer rather than a
full Furnace serializer.

MML notes for this converter:
- the main supported note stream is the ordinary MUCOM88 track syntax used on `A`-`K`
- supported control subset is `C`, `t`, `T`, `o`, `<`, `>`, `l`, `v`, `q`, `@N`, loops, notes, and rests
- FM voice definitions are supported through `#voice voice.dat`, inline `@N:{...}`, and inline `@%N`
- track assignment for this converter is:
  `A/B/C/H = FM1-4`, `D/E/F = PSG1-3`
- `I` and `J` are currently treated as unsupported
- FM voice-to-Furnace instrument conversion is only applied to FM tracks: `A`, `B`, `C`, `H`
- `G` rhythm and `K` ADPCM are not documented as a stable conversion path yet
- in particular, `K` track should currently be treated as experimental for `.fur` generation

## `midi_to_fur.py`

Best-effort MIDI to Furnace module conversion.

Example:

```bash
python3 tools/midi_to_fur.py sampl1.mid --json sampl1.json -o sampl1.fur
```

What it does:
- uses `tools/template.fur` as the default base template when present
- rewrites PATN blocks from MIDI note events
- uses the MIDI tempo map to stretch/compress note placement
- maps MIDI `program change` to Furnace instrument numbers when the value fits
  the template's instrument table
- when `--json` is given, appends MUCOM88 FM voice definitions from the JSON IR
  as Furnace instruments and maps `@N` program changes to them
- keeps the template's instrument setup and metadata
- defaults to one MIDI tick per Furnace row for exact timing inspection
- splits long songs into multiple fixed-length patterns automatically
- accepts `--ticks-per-row` if you want a coarser grid and smaller patterns
- accepts `--rows-per-pattern` to cap the pattern length Furnace sees
- writes the first MIDI tempo into the Furnace module `frequency` field, or
  use `--tempo-bpm` to override it
- validates the generated `.fur` by reading it back with `furtool` unless you
  pass `--no-validate`

Template selection:
- default: `tools/template.fur`
- fallback: `00-template/setup/ngdevkit-assets/music/ngdevkit.fur`
- explicit override: `--template path/to/base.fur`

This is suitable for timing checks and quick round-trips into Furnace, not for
full manual tracker-style arrangement.

## `dump_midi.py`

Readable MIDI event dump for timing checks.

Example:

```bash
python3 tools/dump_midi.py sampl1.mid > sampl1.midi.txt
```

What it shows:
- absolute tick
- elapsed time in seconds
- delta time
- note on/off, program changes, and tempo meta events

Use this when a converted MIDI sounds late, early, or has suspicious note lengths.

## `compare_midi_json.py`

Compare the JSON IR from `mucom88_to_midi.py` against the generated MIDI.

Example:

```bash
python3 tools/compare_midi_json.py sampl1.json sampl1.mid
```

What it checks:
- note start ticks
- note durations
- note velocities
- `@N` program commands as JSON metadata
- volume changes
- tempo events
- `lN` length commands as context for note durations

This is the fastest way to spot whether the converter preserved timing or
lost metadata along the way.

If you want to compare against the official compiler, use the printed
`Total count` / `Loop count` lines from `mucom88.exe` and match them against
the converter's stdout. One reference result is:

```text
[ Total count ]
A:3072 B:3072 C:3072 D:3072 E:3072 F:3072 G:3072 H:3072 I:3072 J:3072 K:3072
[ Loop count  ]
A:3072 B:3072 C:3072 D:3072 E:3072 F:3072 G:3072 H:3072 I:3072 J:3072 K:3072
```

## `check_note_lengths.py`

Sanity-check dotted note lengths and default-length parsing.

Example:

```bash
python3 tools/check_note_lengths.py
```

What it verifies:
- `c8` is an eighth note
- `c8.` is a dotted eighth note
- `c4...` expands correctly across three dots
- `f8.` and similar note tokens parse to the expected clock lengths

## `voice_dat_to_text.py`

Convert MUCOM88 `voice.dat` into text-form `@N` voice definitions.

Example:

```bash
python3 tools/voice_dat_to_text.py voice.dat -o voice.txt
```

What it does:
- reads the 8192-byte `voice.dat` format
- decodes all 256 voices
- emits `@N` using the record position (`0`th record -> `@0`)
- restores operator order as `OP1, OP2, OP3, OP4`
- emits MUCOM88-style text blocks with `FB, AL` and per-operator parameters
- optionally skips all-zero voices with `--skip-empty`

## `embed_fur_16_sound_music.py`

Install a `.fur` into the `16-sound-music` example.

Example:

```bash
python3 tools/embed_fur_16_sound_music.py song.fur
```

What it does:
- copies the `.fur` into `16-sound-music/assets/musics/`
- rewrites `16-sound-music/assets/music-map.yaml`
- updates `16-sound-music/Makefile` `MUSIC_ASSET_BASENAME`

After that, build `16-sound-music` as usual.
