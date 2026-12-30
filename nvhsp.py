#!/usr/bin/env python3
# NVHSP - NVENC HEVC Stream Patcher
# Add or alter HDR10 metadata (VUI colour description and SEI: Mastering Display
# Colour Volume + Content Light Level) in raw HEVC (H.265) Annex B streams
# without re-encoding.
#
# Originally based on figgis's h265 parser script
# (https://gist.github.com/figgis/fd509a02d4b1aa89f6ef)
# Reimplemented for Python 3 using only the standard library (2026).
#
# License: Unlicense (public domain), see LICENSE.

import argparse
import os
import re
import sys
import tempfile

# ---------------------------------------------------------------------------
# HEVC enumerations (Tables E-2, E-3, E-4, E-5)
# ---------------------------------------------------------------------------
# NOTE: 'reserved' entries are kept for index/value correspondence.
PRIM_LIST = ['reserved', 'bt709', 'undef', 'reserved', 'bt470m', 'bt470bg',
             'smpte170m', 'smpte240m', 'film', 'bt2020', 'smpte-st-428']
TRC_LIST = ['reserved', 'bt709', 'undef', 'reserved', 'bt470m', 'bt470bg',
            'smpte170m', 'smpte240m', 'linear', 'log100', 'log316', 'iec61966-2-4',
            'bt1361e', 'iec61966-2-1', 'bt2020-10', 'bt2020-12', 'smpte-st-2084',
            'smpte-st-428', 'arib-std-b67']
MTX_LIST = ['GBR', 'bt709', 'undef', 'reserved', 'fcc', 'bt470bg', 'smpte170m',
            'smpte240m', 'YCgCo', 'bt2020nc', 'bt2020c']
VID_FMT_LIST = ['component', 'pal', 'ntsc', 'secam', 'mac', 'unspec']
RANGE_LIST = ['tv', 'full']

NAL_VPS = 32
NAL_SPS = 33
NAL_PPS = 34
NAL_SEI_PREFIX = 39
NAL_SEI_SUFFIX = 40

SEI_MASTERING_DISPLAY = 137
SEI_CONTENT_LIGHT_LEVEL = 144


# ---------------------------------------------------------------------------
# Bit helpers
# ---------------------------------------------------------------------------
class BitReader(object):
    """Simple MSB-first bit reader over a bit string ('0101...')."""

    def __init__(self, bits):
        self.bits = bits
        self.pos = 0

    def u(self, n):
        if self.pos + n > len(self.bits):
            raise ValueError('unexpected end of SPS (bit %d, need %d)' % (self.pos, n))
        v = int(self.bits[self.pos:self.pos + n], 2)
        self.pos += n
        return v

    def ue(self):
        zeros = 0
        while self.u(1) == 0:
            zeros += 1
            if zeros > 32:
                raise ValueError('invalid exp-golomb code at bit %d' % self.pos)
        if zeros == 0:
            return 0
        return (1 << zeros) - 1 + self.u(zeros)

    def se(self):
        v = self.ue()
        return (v + 1) // 2 if v & 1 else -(v // 2)


def bits_from_bytes(data):
    return ''.join('{:08b}'.format(b) for b in data)


def bytes_from_bits(bits):
    if len(bits) % 8:
        bits = bits + '0' * (8 - len(bits) % 8)
    return bytes(int(bits[i:i + 8], 2) for i in range(0, len(bits), 8))


def ebsp_to_rbsp(data):
    """Remove emulation prevention bytes (00 00 03 -> 00 00)."""
    out = bytearray()
    zeros = 0
    for b in data:
        if zeros >= 2 and b == 3:
            zeros = 0
            continue
        out.append(b)
        zeros = zeros + 1 if b == 0 else 0
    return bytes(out)


def rbsp_to_ebsp(data):
    """Insert emulation prevention bytes."""
    out = bytearray()
    zeros = 0
    for b in data:
        if zeros >= 2 and b <= 3:
            out.append(3)
            zeros = 0
        out.append(b)
        zeros = zeros + 1 if b == 0 else 0
    return bytes(out)


def ue_bits(v):
    v += 1
    n = v.bit_length() - 1
    return '0' * n + '{:0{}b}'.format(v, n + 1)


def fix_rbsp_trailing(bits):
    """Rebuild rbsp_trailing_bits after a bit splice (stop bit must stay the last '1')."""
    stop = bits.rfind('1')
    if stop < 0:
        raise ValueError('broken RBSP (no stop bit)')
    body = bits[:stop]
    zeros = (8 - ((len(body) + 1) % 8)) % 8
    return body + '1' + '0' * zeros


# ---------------------------------------------------------------------------
# Annex B NAL unit iterator
# ---------------------------------------------------------------------------
START_CODE = b'\x00\x00\x01'


def iter_nals(fp, chunk_size=1 << 20):
    """Yield (start_code_bytes, nal_bytes) for each Annex B NAL unit in fp.

    nal_bytes includes the 2-byte HEVC NAL unit header. Trailing data without
    a start code (usually zeros) is yielded as (None, data).
    """
    buf = bytearray()
    eof = False

    def read_more():
        nonlocal eof
        data = fp.read(chunk_size)
        if data:
            buf.extend(data)
            return True
        eof = True
        return False

    def find_sc(start):
        i = buf.find(START_CODE, start)
        if i < 0:
            return -1
        if i - 1 >= start and buf[i - 1] == 0:
            return i - 1
        return i

    # locate the first start code
    sc = -1
    while True:
        sc = find_sc(0)
        if sc >= 0:
            break
        if eof:
            if bytes(buf).strip(b'\x00'):
                yield None, bytes(buf)
            return
        if len(buf) > 2:
            del buf[:-2]
        read_more()

    while True:
        nxt = find_sc(sc + 3)
        if nxt < 0:
            if not eof:
                read_more()
                continue
            nxt = len(buf)
        if buf[sc:sc + 4] == b'\x00\x00\x00\x01':
            code_len = 4
        else:
            code_len = 3
        nal = bytes(buf[sc + code_len:nxt])
        start_code = bytes(buf[sc:sc + code_len])
        yield start_code, nal
        if nxt >= len(buf):
            return
        del buf[:nxt]
        sc = 0


def nal_type(nal):
    if len(nal) < 2:
        return None
    return (nal[0] >> 1) & 0x3F


# ---------------------------------------------------------------------------
# SEI handling
# ---------------------------------------------------------------------------
def parse_sei_messages(rbsp):
    """Return list of (payload_type, payload_bytes) from SEI RBSP."""
    msgs = []
    i = 0
    n = len(rbsp)
    while i < n:
        if rbsp[i] == 0x80:  # rbsp_trailing_bits
            break
        ptype = 0
        while i < n and rbsp[i] == 0xFF:
            ptype += 255
            i += 1
        if i >= n:
            break
        ptype += rbsp[i]
        i += 1
        psize = 0
        while i < n and rbsp[i] == 0xFF:
            psize += 255
            i += 1
        if i >= n:
            break
        psize += rbsp[i]
        i += 1
        payload = rbsp[i:i + psize]
        i += psize
        msgs.append((ptype, payload))
    return msgs


def build_sei_nal(messages):
    """Build prefix SEI NAL unit (including 2-byte header) from [(type, payload)]."""
    rbsp = bytearray()
    for ptype, payload in messages:
        b = ptype
        while b >= 255:
            rbsp.append(255)
            b -= 255
        rbsp.append(b)
        b = len(payload)
        while b >= 255:
            rbsp.append(255)
            b -= 255
        rbsp.append(b)
        rbsp.extend(payload)
    rbsp.append(0x80)  # rbsp_trailing_bits
    header = bytes([(NAL_SEI_PREFIX << 1) & 0x7E, 0x01])  # type 39, layer 0, tid+1 = 1
    return header + rbsp_to_ebsp(bytes(rbsp))


def make_cll_payload(maxcll, maxfall):
    return bytes([(maxcll >> 8) & 0xFF, maxcll & 0xFF,
                  (maxfall >> 8) & 0xFF, maxfall & 0xFF])


def make_mdcv_payload(md):
    # md: 8 x uint16 primaries / white point (G, B, R, WP order as HEVC expects),
    #     then max_display_mastering_luminance u32, min_display_mastering_luminance u32
    out = bytearray()
    for v in md[:8]:
        out += bytes([(v >> 8) & 0xFF, v & 0xFF])
    for v in md[8:10]:
        out += bytes([(v >> 24) & 0xFF, (v >> 16) & 0xFF, (v >> 8) & 0xFF, v & 0xFF])
    return bytes(out)


# ---------------------------------------------------------------------------
# SPS parsing (only as far as the VUI video_signal_type / chroma_loc fields)
# ---------------------------------------------------------------------------
class SpsParser(object):
    def __init__(self, rbsp_bytes):
        self.r = BitReader(bits_from_bytes(rbsp_bytes))
        self.vui_present_pos = None
        self.vui_present = False
        self.vsig_start = self.vsig_end = None
        self.vsig_present = False
        self.vsig_values = None
        self.chroma_start = self.chroma_end = None
        self.chroma_present = False
        self.chroma_values = None

    def _ptl_profile(self):
        r = self.r
        r.u(2)   # general_profile_space
        r.u(1)   # general_tier_flag
        r.u(5)   # general_profile_idc
        r.u(32)  # general_profile_compatibility_flag
        r.u(1)   # general_progressive_source_flag
        r.u(1)   # general_interlaced_source_flag
        r.u(1)   # general_non_packed_constraint_flag
        r.u(1)   # general_frame_only_constraint_flag
        r.u(44)  # general constraint/reserved 44 bits

    def parse_ptl(self, max_sub_layers_minus1):
        self._ptl_profile()
        self.r.u(8)  # general_level_idc
        sub_profile = []
        sub_level = []
        for i in range(max_sub_layers_minus1):
            sub_profile.append(self.r.u(1))
            sub_level.append(self.r.u(1))
        if max_sub_layers_minus1 > 0:
            for i in range(max_sub_layers_minus1, 8):
                self.r.u(2)  # reserved_zero_2bits
        for i in range(max_sub_layers_minus1):
            if sub_profile[i]:
                self._ptl_profile()
            if sub_level[i]:
                self.r.u(8)

    def parse_scaling_list_data(self):
        r = self.r
        for size_id in range(4):
            matrix_id = 0
            while matrix_id < 6:
                pred_mode = r.u(1)
                if pred_mode == 0:
                    r.ue()  # scaling_list_pred_matrix_id_delta
                else:
                    coef_num = min(64, 1 << (4 + (size_id << 1)))
                    if size_id > 1:
                        r.se()  # scaling_list_dc_coef_minus8
                    for i in range(coef_num):
                        r.se()  # scaling_list_delta_coef
                matrix_id += 3 if size_id == 3 else 1

    def parse_st_rps(self, idx, num_sets, num_delta_pocs):
        r = self.r
        inter_pred = 0
        if idx != 0:
            inter_pred = r.u(1)
        if inter_pred:
            delta_idx_minus1 = 0
            if idx == num_sets:
                delta_idx_minus1 = r.ue()
            r.u(1)   # delta_rps_sign
            r.ue()   # abs_delta_rps_minus1
            ref_idx = idx - (delta_idx_minus1 + 1)
            num_delta = num_delta_pocs[ref_idx] if 0 <= ref_idx < len(num_delta_pocs) else 0
            cnt = 0
            for j in range(num_delta + 1):
                used = r.u(1)
                use_delta = 1
                if not used:
                    use_delta = r.u(1)
                if use_delta:
                    cnt += 1
            num_delta_pocs.append(cnt)
        else:
            num_negative = r.ue()
            num_positive = r.ue()
            for i in range(num_negative):
                r.ue()  # delta_poc_s0_minus1
                r.u(1)  # used_by_curr_pic_s0_flag
            for i in range(num_positive):
                r.ue()  # delta_poc_s1_minus1
                r.u(1)  # used_by_curr_pic_s1_flag
            num_delta_pocs.append(num_negative + num_positive)

    def parse(self):
        r = self.r
        r.u(4)      # sps_video_parameter_set_id
        max_sub = r.u(3)
        r.u(1)      # sps_temporal_id_nesting_flag
        self.parse_ptl(max_sub)
        r.ue()      # sps_seq_parameter_set_id
        chroma_format_idc = r.ue()
        if chroma_format_idc == 3:
            r.u(1)  # separate_colour_plane_flag
        r.ue()      # pic_width_in_luma_samples
        r.ue()      # pic_height_in_luma_samples
        if r.u(1):  # conformance_window_flag
            for _ in range(4):
                r.ue()
        r.ue()      # bit_depth_luma_minus8
        r.ue()      # bit_depth_chroma_minus8
        log2_max_poc_lsb_minus4 = r.ue()
        ordering_present = r.u(1)
        start = 0 if ordering_present else max_sub
        for i in range(start, max_sub + 1):
            r.ue()  # sps_max_dec_pic_buffering_minus1
            r.ue()  # sps_max_num_reorder_pics
            r.ue()  # sps_max_latency_increase_plus1
        for _ in range(6):
            r.ue()
        scaling_list_enabled = r.u(1)
        if scaling_list_enabled:
            if r.u(1):  # sps_scaling_list_data_present_flag
                self.parse_scaling_list_data()
        r.u(1)      # amp_enabled_flag
        r.u(1)      # sample_adaptive_offset_enabled_flag
        if r.u(1):  # pcm_enabled_flag
            r.u(4)
            r.u(4)
            r.ue()
            r.ue()
            r.u(1)
        num_st_rps = r.ue()
        num_delta_pocs = []
        for i in range(num_st_rps):
            self.parse_st_rps(i, num_st_rps, num_delta_pocs)
        if r.u(1):  # long_term_ref_pics_present_flag
            num_lt = r.ue()
            for _ in range(num_lt):
                r.u(log2_max_poc_lsb_minus4 + 4)  # lt_ref_pic_poc_lsb_sps
                r.u(1)                            # used_by_curr_pic_lt_sps_flag
        r.u(1)      # sps_temporal_mvp_enabled_flag
        r.u(1)      # strong_intra_smoothing_enabled_flag
        self.vui_present_pos = r.pos
        self.vui_present = r.u(1)
        if not self.vui_present:
            return
        # ---- VUI ----
        if r.u(1):  # aspect_ratio_info_present_flag
            if r.u(8) == 255:
                r.u(16)
                r.u(16)
        if r.u(1):  # overscan_info_present_flag
            r.u(1)
        self.vsig_start = r.pos
        self.vsig_present = r.u(1)
        if self.vsig_present:
            fmt = r.u(3)
            full = r.u(1)
            cd = r.u(1)
            prim = trc = mtx = 2  # 'undef' when colour description is absent
            if cd:
                prim = r.u(8)
                trc = r.u(8)
                mtx = r.u(8)
            self.vsig_values = (fmt, full, cd, prim, trc, mtx)
        self.vsig_end = r.pos
        self.chroma_start = r.pos
        self.chroma_present = r.u(1)
        if self.chroma_present:
            top = r.ue()
            bottom = r.ue()
            self.chroma_values = (top, bottom)
        self.chroma_end = r.pos


def patch_sps(nal, args):
    """Return SPS NAL bytes with requested VUI fields patched (bit-spliced)."""
    if len(nal) < 3:
        return nal
    header = nal[:2]
    rbsp = ebsp_to_rbsp(nal[2:])
    sps = SpsParser(rbsp)
    try:
        sps.parse()
    except ValueError as e:
        raise RuntimeError('SPS parsing failed (%s). This stream uses SPS features not supported by nvhsp.' % e)

    want_vsig = any(v is not None for v in (args.colorprim, args.transfer, args.colormatrix,
                                            args.videoformat, args.full_range))
    want_chroma = args.chromaloc is not None
    if not want_vsig and not want_chroma:
        return nal

    bits = bits_from_bytes(rbsp)

    opt_fmt = VID_FMT_LIST.index(args.videoformat) if args.videoformat is not None else None
    opt_full = RANGE_LIST.index(args.full_range) if args.full_range is not None else None
    opt_prim = PRIM_LIST.index(args.colorprim) if args.colorprim is not None else None
    opt_trc = TRC_LIST.index(args.transfer) if args.transfer is not None else None
    opt_mtx = MTX_LIST.index(args.colormatrix) if args.colormatrix is not None else None
    opt_chroma = args.chromaloc

    if not sps.vui_present:
        # No VUI block at all: build a minimal one (only possible when VUI fields requested).
        if not want_vsig:
            return nal
        fmt = opt_fmt if opt_fmt is not None else 5
        full = opt_full if opt_full is not None else 0
        prim = opt_prim if opt_prim is not None else 2
        trc = opt_trc if opt_trc is not None else 2
        mtx = opt_mtx if opt_mtx is not None else 2
        block = '1'  # vui_parameters_present_flag
        block += '0'  # aspect_ratio_info_present_flag
        block += '0'  # overscan_info_present_flag
        block += '1' + '{:03b}'.format(fmt) + '{:d}'.format(full) + '1'
        block += '{:08b}{:08b}{:08b}'.format(prim, trc, mtx)
        if opt_chroma is not None:
            block += '1' + ue_bits(opt_chroma) + ue_bits(opt_chroma)
        else:
            block += '0'
        block += '00000'  # neutral_chroma, field_seq, frame_field_info, default_display_window, timing_info
        block += '0'      # bitstream_restriction_flag
        new_bits = bits[:sps.vui_present_pos] + block + bits[sps.vui_present_pos + 1:]
        new_bits = fix_rbsp_trailing(new_bits)
        return header + rbsp_to_ebsp(bytes_from_bits(new_bits))

    # ---- video_signal_type block ----
    r1 = None
    if want_vsig:
        if sps.vsig_present:
            fmt, full, cd, prim, trc, mtx = sps.vsig_values
            if opt_fmt is not None:
                fmt = opt_fmt
            if opt_full is not None:
                full = opt_full
            if any(v is not None for v in (opt_prim, opt_trc, opt_mtx)):
                cd = 1
            if cd:
                if opt_prim is not None:
                    prim = opt_prim
                if opt_trc is not None:
                    trc = opt_trc
                if opt_mtx is not None:
                    mtx = opt_mtx
            r1 = (sps.vsig_start, sps.vsig_end,
                  '1' + '{:03b}'.format(fmt) + '{:d}'.format(full) + '{:d}'.format(cd) +
                  ('{:08b}{:08b}{:08b}'.format(prim, trc, mtx) if cd else ''))
        else:
            fmt = opt_fmt if opt_fmt is not None else 5
            full = opt_full if opt_full is not None else 0
            prim = opt_prim if opt_prim is not None else 2
            trc = opt_trc if opt_trc is not None else 2
            mtx = opt_mtx if opt_mtx is not None else 2
            r1 = (sps.vsig_start, sps.vsig_start + 1,
                  '1' + '{:03b}'.format(fmt) + '{:d}'.format(full) + '1' +
                  '{:08b}{:08b}{:08b}'.format(prim, trc, mtx))

    # ---- chroma_loc_info block ----
    r2 = None
    if want_chroma:
        repl = '1' + ue_bits(opt_chroma) + ue_bits(opt_chroma)
        if sps.chroma_present:
            r2 = (sps.chroma_start, sps.chroma_end, repl)
        else:
            r2 = (sps.chroma_start, sps.chroma_start + 1, repl)

    new_bits = bits
    # apply from the rightmost region to the leftmost
    if r2 is not None:
        s, e, repl = r2
        new_bits = new_bits[:s] + repl + new_bits[e:]
    if r1 is not None:
        s, e, repl = r1
        new_bits = new_bits[:s] + repl + new_bits[e:]

    new_bits = fix_rbsp_trailing(new_bits)
    return header + rbsp_to_ebsp(bytes_from_bits(new_bits))


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------
EPILOG = """\
examples:
  nvhsp.py in.hevc out.hevc -colorprim bt2020 -transfer smpte-st-2084 -colormatrix bt2020nc \\
      -full_range tv -chromaloc 2 -videoformat unspec \\
      -maxcll 1000,300 \\
      -masterdisplay "G(13250,34500)B(7500,3000)R(34000,16000)WP(15635,16450)L(10000000,1)"

  nvhsp.py in.hevc -maxcll 1000,300               # patch in place (no outfile needed)
  nvhsp.py in.hevc out.hevc -masterdisplay "..."  # only SEI mastering display

How to convert MediaInfo values to -masterdisplay syntax:
  MediaInfo prints primaries in normalized 0..1 coordinates, e.g.:
    R: x=0.6800 y=0.3200  G: x=0.2650 y=0.6900  B: x=0.1500 y=0.0600
    White point: x=0.3127 y=0.3290
    min: 0.0050 cd/m2, max: 4000.0 cd/m2
  Multiply x/y by 50000 and round to integers (ST 2086 uses 0.00002 steps):
    R(34000,16000) G(13250,34500) B(7500,3000) WP(15635,16450)
  Luminance is in 0.0001 cd/m2: max nits * 10000 (4000 -> 40000000),
  min = 0.0050 * 10000 = 50. Full string (G,B,R,WP order as HEVC expects):
    "G(13250,34500)B(7500,3000)R(34000,16000)WP(15635,16450)L(40000000,50)"

Notes:
  - nvhsp does not re-encode video: only NAL units are rewritten.
  - VUI fields are spliced into SPS; existing SEI MDCV/CLL messages are removed
    and new ones are inserted right before the first VCL slice.
  - VUI patching requires an existing VUI block (NVENC and x265 write it).
"""

parser = argparse.ArgumentParser(
    description='Creates a new HEVC raw stream with HDR10 metadata (VUI + SEI), without re-encoding.',
    epilog=EPILOG,
    formatter_class=argparse.RawDescriptionHelpFormatter)
parser.add_argument('infile', help='source raw HEVC stream (Annex B, .h265/.hevc)')
parser.add_argument('outfile', nargs='?', default=None,
                    help='destination file (optional: if omitted, infile is patched in place)')
parser.add_argument('-colorprim', help='Colour primaries (VUI). Default: keep existing',
                    choices=[x for x in PRIM_LIST if x != 'reserved'], default=None)
parser.add_argument('-transfer', help='Transfer characteristics (VUI). Default: keep existing',
                    choices=[x for x in TRC_LIST if x != 'reserved'], default=None)
parser.add_argument('-colormatrix', help='Colour matrix (VUI). Default: keep existing',
                    choices=[x for x in MTX_LIST if x != 'reserved'], default=None)
parser.add_argument('-chromaloc', help='Chroma sample location (0..5; UHD BD requires 2)',
                    choices=list(range(6)), type=int, default=None)
parser.add_argument('-maxcll', help='MaxCLL and MaxFALL in nits. Syntax: "1000,300"', type=str)
parser.add_argument('-videoformat', help='Video format (VUI). Default: keep existing',
                    choices=VID_FMT_LIST, default=None)
parser.add_argument('-full_range', help='tv or full range (VUI). Default: keep existing',
                    choices=RANGE_LIST, default=None)
parser.add_argument('-masterdisplay', type=str,
                    help='Mastering display SEI data, e.g. '
                         '"G(13250,34500)B(7500,3000)R(34000,16000)WP(15635,16450)L(10000000,1)" '
                         '(see examples below for MediaInfo conversion)')


def parse_maxcll(s):
    if not s:
        return None
    nums = re.findall(r'\d+', s)
    if len(nums) != 2:
        raise SystemExit('Error: -maxcll expects two numbers "MaxCLL,MaxFALL" in nits, e.g. "1000,300"')
    vals = [int(x) for x in nums]
    for v in vals:
        if not 0 <= v <= 65535:
            raise SystemExit('Error: -maxcll value out of range (0..65535): %d' % v)
    return vals


def parse_masterdisplay(s):
    if not s:
        return None
    nums = re.findall(r'\d+', s)
    if len(nums) != 10:
        raise SystemExit('Error: -masterdisplay expects 10 numbers, e.g. '
                         '"G(13250,34500)B(7500,3000)R(34000,16000)WP(15635,16450)L(10000000,1)"')
    vals = [int(x) for x in nums]
    for v in vals[:8]:
        if not 0 <= v <= 65535:
            raise SystemExit('Error: -masterdisplay primaries/white point value out of range (0..65535)')
    for v in vals[8:10]:
        if not 0 <= v <= 4294967295:
            raise SystemExit('Error: -masterdisplay luminance value out of range (0..4294967295)')
    return vals


def main(argv=None):
    args = parser.parse_args(argv)

    if not os.path.exists(args.infile):
        raise SystemExit('Error: input file not found: ' + args.infile)

    maxcll = parse_maxcll(args.maxcll)
    masterdisplay = parse_masterdisplay(args.masterdisplay)

    inplace = args.outfile is None
    if not inplace and os.path.exists(args.outfile) and os.path.samefile(args.infile, args.outfile):
        inplace = True
    tmpname = None
    if inplace:
        tmpfd, tmpname = tempfile.mkstemp(prefix='nvhsp_', suffix='.hevc',
                                          dir=os.path.dirname(os.path.abspath(args.infile)))
        os.close(tmpfd)
        outfile = tmpname
    else:
        outfile = args.outfile

    print('Parsing the infile: ' + args.infile)
    if inplace:
        print('Outfile not set: patching in place (temporary file + atomic replace)')

    have_vui_opt = any(v is not None for v in (args.colorprim, args.transfer, args.colormatrix,
                                               args.chromaloc, args.videoformat, args.full_range))
    seimsg = []
    if maxcll:
        seimsg.append((SEI_CONTENT_LIGHT_LEVEL, make_cll_payload(maxcll[0], maxcll[1])))
    if masterdisplay:
        seimsg.append((SEI_MASTERING_DISPLAY, make_mdcv_payload(masterdisplay)))

    n_sps = n_sei_removed = 0
    sei_inserted = False

    try:
        with open(args.infile, 'rb') as fin, open(outfile, 'wb') as fout:
            for sc, nal in iter_nals(fin):
                if sc is None:
                    fout.write(nal)
                    continue
                nt = nal_type(nal)
                if nt == NAL_SPS:
                    n_sps += 1
                    if have_vui_opt:
                        try:
                            nal = patch_sps(nal, args)
                        except RuntimeError as e:
                            raise SystemExit('Error: ' + str(e))
                elif nt == NAL_SEI_PREFIX and (maxcll or masterdisplay):
                    rbsp = ebsp_to_rbsp(nal[2:])
                    msgs = parse_sei_messages(rbsp)
                    kept = []
                    for ptype, payload in msgs:
                        if ptype == SEI_CONTENT_LIGHT_LEVEL and maxcll:
                            n_sei_removed += 1
                            continue
                        if ptype == SEI_MASTERING_DISPLAY and masterdisplay:
                            n_sei_removed += 1
                            continue
                        kept.append((ptype, payload))
                    if not kept:
                        continue  # drop SEI NAL that became empty
                    if len(kept) != len(msgs):
                        nal = build_sei_nal(kept)
                elif nt is not None and nt <= 31:
                    # first VCL NAL: insert our SEI right before it
                    if seimsg and not sei_inserted:
                        fout.write(b'\x00\x00\x00\x01' + build_sei_nal(seimsg))
                        sei_inserted = True
                fout.write(sc)
                fout.write(nal)
    except BaseException:
        if inplace and tmpname and os.path.exists(tmpname):
            os.remove(tmpname)
        raise

    if n_sps == 0:
        print('Warning: no SPS NAL unit found in file; is it a raw HEVC (Annex B) stream?')

    if inplace:
        os.replace(tmpname, args.infile)
        print('Done! Patched in place: ' + args.infile)
    else:
        print('Done! File ' + args.outfile + ' created.')
    if have_vui_opt:
        print('VUI patched in %d SPS NAL unit(s).' % n_sps)
    if seimsg:
        print('SEI: removed %d old message(s), inserted %d new.'
              % (n_sei_removed, len(seimsg) if sei_inserted else 0))
        if not sei_inserted:
            print('Warning: no VCL NAL unit found, SEI was not inserted!')
    return 0


if __name__ == '__main__':
    sys.exit(main())
