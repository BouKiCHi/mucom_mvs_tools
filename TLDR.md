# TLDR

## MUC から `.fur` まで

前提条件としてsong.mucと、
voice.dat(音色定義)、
mameがプロジェクトルートにある想定

### 備考
aes.zipとneogeo.zipは無くてもダミーのBIOSがコピーされる


```bash
python3 tools/mucom88_to_midi.py song.muc -o song.mid --json song.json
python3 tools/midi_to_fur.py song.mid --json song.json -o song.fur --validate
```

これで以下を行います。

- `song.muc` を解析
- `#voice` と MML 内の FM 音色定義を `song.json` に書き出し
- `@N` を保持したまま `song.mid` を生成
- `song.json` 内の FM 音色を `.fur` に instrument として追加
- ノートに対応する instrument を `.fur` 側へ割り当て

## `.fur` を `16-sound-music` に組み込む

```bash
python3 tools/embed_fur_16_sound_music.py song.fur
make -C 16-sound-music
```

これで以下を行います。

- `song.fur` を `16-sound-music/assets/musics/` にコピー
- `16-sound-music/assets/music-map.yaml` を更新
- `16-sound-music/Makefile` の `MUSIC_ASSET_BASENAME` を更新
- `16-sound-music` を通常どおりビルド

## MAME で再生確認

MVS:

```bat
tools\play_music_mvs.bat
```

`tools` フォルダからバッチをダブルクリックしても起動できます。

AES:

```bat
tools\play_music_aes.bat
```

## `voice.dat` をテキスト化

```bash
python3 tools/voice_dat_to_text.py voice.dat -o voice.txt
```

空音色を飛ばしたい場合:

```bash
python3 tools/voice_dat_to_text.py voice.dat -o voice.txt --skip-empty
```

## 最小例

```mml
#mucom88 1.5
#title Voice Test
#voice voice.dat

A C192 t200 o5 v12 l8 @200 cdefgab>c
```

または MML 内に直接音色を書く:

```text
  @200:{
  3, 4
  31, 10, 0, 8, 5, 24, 1, 1, 3
  20,  8, 0, 6, 4, 18, 1, 2, 2
  24,  9, 0, 7, 4, 20, 1, 1, 2
  18,  7, 0, 5, 3, 16, 1, 1, 1, "TESTFM"}
```

そのうえでトラック側で:

```mml
A @200 cdefgab
```

## 現状の対象範囲

- 主対象トラック割り当ては `A/B/C/H = FM1-4`, `D/E/F = PSG1-3`
- `#voice voice.dat` と MML 内 `@N:{...}` / `@%N` を使った FM 音色定義に対応
- `I`, `J` は未対応
- `G` リズムと `K` ADPCM は、まだ安定した `.fur` 変換対象としては整理していない
