# NVHSP — NVENC HEVC Stream Patcher

> **Status: archived.** This repository is read-only and no longer maintained.
> Kept as-is for reference. Modern alternatives:
> - VUI colour description: FFmpeg bitstream filter `hevc_metadata`
>   (`-bsf:v hevc_metadata=colour_primaries=9:transfer_characteristics=16:matrix_coefficients=9`);
> - Editing existing SEI MDCV/CLL: [quietvoid/hevc_hdr_editor](https://github.com/quietvoid/hevc_hdr_editor);
> - FFmpeg 9.x with the HDR SEI patch (trac #7756) once merged can do both.
> nvhsp is still useful to **insert** static HDR10 SEI (Mastering Display + MaxCLL/MaxFALL)
> into raw NVENC streams without re-encoding. Prepared for archival with Hermes Agent.

Python 3 script for adding/altering basic HDR10 metadata (SPS VUI and SEI) in raw HEVC (H.265)
Annex B streams from NVENC (Rigaya's NVencC, ffmpeg `hevc_nvenc`, etc.).
**This app does not re-encode video, so it works very fast.**

HDR10 metadata lives in non-VCL NAL units, so it can be changed losslessly:

- VUI colour description (SPS): colour primaries (`-colorprim`), transfer characteristics
  (`-transfer`), colour matrix (`-colormatrix`), chroma sample location (`-chromaloc`),
  video format (`-videoformat`), full/TV range (`-full_range`);
- SEI `mastering_display_colour_volume` (SMPTE ST 2086): `-masterdisplay "G(13250,34500)B(7500,3000)R(34000,16000)WP(15635,16450)L(10000000,1)"`;
- SEI `content_light_level_info`: `-maxcll 1000,300` (MaxCLL, MaxFALL in nits).

Existing MDCV/CLL SEI messages are removed and the new ones are inserted right before the first
VCL slice (after VPS/SPS/PPS). Other SEI messages and all video data are copied untouched.

## Requirements

- Python 3.8+ — **only the standard library**, no third-party packages (`bitstring` is no longer needed)
- FFmpeg is handy for preparing the input and muxing the result (not strictly required at runtime)

## Installation

Nothing to install: download/copy `nvhsp.py` and run it, or build an exe if you like:

```bash
pyinstaller --onefile nvhsp.py
```

(The old `nvhsp.zip` / `nvhsp_w_runtimes.zip` prebuilt 2017 binaries were removed from the repo.)

## Usage

1. Extract a raw HEVC stream from your NVENC-encoded file (or take the raw .h265 output directly):

   ```bash
   ffmpeg -i infile.mp4 -c:v copy -an outfile.h265
   ```

2. Patch it (infile + optional outfile; if outfile is omitted the file is patched in place
   atomically via temporary file):

   ```bash
   python nvhsp.py infile.hevc outfile.hevc -colorprim bt2020 -transfer smpte-st-2084 \
       -colormatrix bt2020nc -full_range tv -chromaloc 2 -videoformat unspec \
       -maxcll 1000,300 \
       -masterdisplay "G(13250,34500)B(7500,3000)R(34000,16000)WP(15635,16450)L(10000000,1)"
   ```

3. Mux the result back:

   ```bash
   ffmpeg -i outfile.hevc -c copy outfile_hdr.mkv
   ```

Run `python nvhsp.py -h` for all options, examples and a MediaInfo → `-masterdisplay` conversion
cheat sheet. Only the specified fields are changed; everything else stays as it was in the stream.

## Notes / limitations

- VUI patching requires the stream to have a VUI block (NVENC and x265 always write one).
- Unsupported SPS features abort with a clear error instead of producing a corrupt file
  (SPS parsing covers PTL with sub-layers, scaling lists, short/long-term RPS, PCM, etc.).
- Tested with ffmpeg/git `hevc_nvenc` (Main 10) and `libx265` streams, verified with `ffprobe`
  and full decode.
- VUI fields can also be set later with FFmpeg (`-bsf:v hevc_metadata`), see top of README.

## History behind this app

In my work and research I needed to create HDR10 compatible HEVC files. I used x265 to encode with
HDR10 metadata, but encoding 4K HEVC videos is slow. GPU NVENC had brilliant hardware 10-bit HEVC
support, but at that moment no encoder using NVENC could write HDR10 metadata into the stream:
you had a nicely graded HDR picture that no TV/player recognised as HDR. As HDR metadata is stored
in non-VCL NAL units, it can be altered without touching picture data — hence this tool.

Based on figgis's h265 parser script (https://gist.github.com/figgis/fd509a02d4b1aa89f6ef).

## License

This is free and unencumbered software released into the public domain — see [LICENSE](LICENSE) (Unlicense).
