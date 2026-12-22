"""Zero-dependency pure-Python QR code encoder (ISO/IEC 18004, Versions 1-10, ECC-L)
and compact Unicode terminal renderer for `lab wechat pair`.
"""

from __future__ import annotations

from typing import List, Optional, Tuple

# (version, total_data_codewords, ec_per_block, [(num_blocks, data_cw_per_block), ...], align_coords)
_VERSION_SPECS: List[Tuple[int, int, int, List[Tuple[int, int]], List[int]]] = [
    (1, 19, 7, [(1, 19)], []),
    (2, 34, 10, [(1, 34)], [6, 18]),
    (3, 55, 15, [(1, 55)], [6, 22]),
    (4, 80, 20, [(1, 80)], [6, 26]),
    (5, 108, 26, [(1, 108)], [6, 30]),
    (6, 136, 18, [(2, 68)], [6, 34]),
    (7, 156, 20, [(2, 78)], [6, 22, 38]),
    (8, 194, 24, [(2, 97)], [6, 24, 42]),
    (9, 232, 30, [(2, 116)], [6, 26, 46]),
    (10, 274, 18, [(2, 68), (2, 69)], [6, 28, 50]),
]

# GF(256) with primitive polynomial 0x11D
_GF_EXP = [0] * 512
_GF_LOG = [0] * 256
_x = 1
for _i in range(255):
    _GF_EXP[_i] = _x
    _GF_LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _GF_EXP[_i] = _GF_EXP[_i - 255]


def _gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _GF_EXP[_GF_LOG[a] + _GF_LOG[b]]


def _rs_generator(degree: int) -> List[int]:
    poly = [1]
    for i in range(degree):
        root = _GF_EXP[i]
        nxt = [0] * (len(poly) + 1)
        for j, coeff in enumerate(poly):
            nxt[j] ^= coeff
            nxt[j + 1] ^= _gf_mul(coeff, root)
        poly = nxt
    return poly


def _rs_remainder(data: List[int], ec_len: int) -> List[int]:
    gen = _rs_generator(ec_len)
    rem = list(data) + [0] * ec_len
    for i in range(len(data)):
        factor = rem[i]
        if factor:
            for j in range(1, len(gen)):
                rem[i + j] ^= _gf_mul(gen[j], factor)
    return rem[len(data) :]


def _format_bits(mask: int) -> int:
    # ECC-L indicator = 01 (2 bits), mask = 3 bits
    data = (0b01 << 3) | (mask & 0b111)
    rem = data << 10
    for i in range(4, -1, -1):
        if rem & (1 << (i + 10)):
            rem ^= 0x537 << i
    return ((data << 10) | rem) ^ 0x5412


def _version_bits(version: int) -> int:
    rem = version << 12
    for i in range(5, -1, -1):
        if rem & (1 << (i + 12)):
            rem ^= 0x1F25 << i
    return (version << 12) | rem


def _select_version(payload_len: int) -> Optional[Tuple[int, int, int, List[Tuple[int, int]], List[int]]]:
    for spec in _VERSION_SPECS:
        ver, data_cw, _, _, _ = spec
        count_bits = 8 if ver <= 9 else 16
        # 4 mode bits + count_bits + 8*payload_len must fit in data_cw*8 bits
        if 4 + count_bits + 8 * payload_len <= data_cw * 8:
            return spec
    return None


def _build_codewords(payload: bytes, spec: Tuple[int, int, int, List[Tuple[int, int]], List[int]]) -> List[int]:
    ver, total_data_cw, ec_len, block_groups, _ = spec
    bits: List[int] = []

    def _push(val: int, width: int) -> None:
        for shift in range(width - 1, -1, -1):
            bits.append((val >> shift) & 1)

    _push(0b0100, 4)  # Byte mode
    _push(len(payload), 8 if ver <= 9 else 16)
    for b in payload:
        _push(b, 8)

    cap_bits = total_data_cw * 8
    term_len = min(4, cap_bits - len(bits))
    _push(0, term_len)
    while len(bits) % 8 != 0:
        bits.append(0)

    data_bytes = [
        sum(bits[i + k] << (7 - k) for k in range(8))
        for i in range(0, len(bits), 8)
    ]
    pad_cycle = (0xEC, 0x11)
    pad_idx = 0
    while len(data_bytes) < total_data_cw:
        data_bytes.append(pad_cycle[pad_idx % 2])
        pad_idx += 1

    data_blocks: List[List[int]] = []
    ec_blocks: List[List[int]] = []
    offset = 0
    for count, block_len in block_groups:
        for _ in range(count):
            blk = data_bytes[offset : offset + block_len]
            offset += block_len
            data_blocks.append(blk)
            ec_blocks.append(_rs_remainder(blk, ec_len))

    result: List[int] = []
    max_data = max(len(b) for b in data_blocks)
    for i in range(max_data):
        for blk in data_blocks:
            if i < len(blk):
                result.append(blk[i])
    for i in range(ec_len):
        for blk in ec_blocks:
            result.append(blk[i])
    return result


def _make_base_matrix(version: int, align_coords: List[int]) -> Tuple[List[List[int]], List[List[bool]]]:
    size = 17 + 4 * version
    mat = [[0] * size for _ in range(size)]
    reserved = [[False] * size for _ in range(size)]

    def _set(r: int, c: int, val: int) -> None:
        if 0 <= r < size and 0 <= c < size:
            mat[r][c] = val
            reserved[r][c] = True

    def _finder(top: int, left: int) -> None:
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = top + dr, left + dc
                if 0 <= r < size and 0 <= c < size:
                    dark = (
                        0 <= dr <= 6
                        and 0 <= dc <= 6
                        and (dr in (0, 6) or dc in (0, 6) or (2 <= dr <= 4 and 2 <= dc <= 4))
                    )
                    _set(r, c, 1 if dark else 0)

    _finder(0, 0)
    _finder(0, size - 7)
    _finder(size - 7, 0)

    # Timing patterns
    for i in range(8, size - 8):
        bit = 1 if i % 2 == 0 else 0
        _set(6, i, bit)
        _set(i, 6, bit)

    # Alignment patterns
    for r0 in align_coords:
        for c0 in align_coords:
            if reserved[r0][c0]:
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    dark = max(abs(dr), abs(dc)) != 1
                    _set(r0 + dr, c0 + dc, 1 if dark else 0)

    # Dark module
    _set(4 * version + 9, 8, 1)

    # Reserve format info areas
    for i in range(9):
        if i != 6:
            reserved[8][i] = True
            reserved[i][8] = True
    for i in range(8):
        reserved[8][size - 1 - i] = True
        reserved[size - 1 - i][8] = True

    # Version info for v >= 7
    if version >= 7:
        vbits = _version_bits(version)
        for i in range(18):
            bit = (vbits >> i) & 1
            r = i // 3
            c = size - 11 + (i % 3)
            _set(r, c, bit)
            _set(c, r, bit)

    return mat, reserved


def _apply_format(mat: List[List[int]], mask: int) -> None:
    size = len(mat)
    fbits = _format_bits(mask)
    # Bit 14 is MSB, bit 0 is LSB.
    coords1 = [
        (8, 0), (8, 1), (8, 2), (8, 3), (8, 4), (8, 5), (8, 7), (8, 8),
        (7, 8), (5, 8), (4, 8), (3, 8), (2, 8), (1, 8), (0, 8),
    ]
    coords2 = [
        (size - 1, 8), (size - 2, 8), (size - 3, 8), (size - 4, 8),
        (size - 5, 8), (size - 6, 8), (size - 7, 8),
        (8, size - 8), (8, size - 7), (8, size - 6), (8, size - 5),
        (8, size - 4), (8, size - 3), (8, size - 2), (8, size - 1),
    ]
    for i in range(15):
        bit = (fbits >> (14 - i)) & 1
        r1, c1 = coords1[i]
        r2, c2 = coords2[i]
        mat[r1][c1] = bit
        mat[r2][c2] = bit


def _mask_bit(mask: int, r: int, c: int) -> bool:
    if mask == 0:
        return (r + c) % 2 == 0
    if mask == 1:
        return r % 2 == 0
    if mask == 2:
        return c % 3 == 0
    if mask == 3:
        return (r + c) % 3 == 0
    if mask == 4:
        return (r // 2 + c // 3) % 2 == 0
    if mask == 5:
        return ((r * c) % 2) + ((r * c) % 3) == 0
    if mask == 6:
        return (((r * c) % 2) + ((r * c) % 3)) % 2 == 0
    return (((r + c) % 2) + ((r * c) % 3)) % 2 == 0


def _penalty(mat: List[List[int]]) -> int:
    size = len(mat)
    score = 0
    # N1: runs of >=5 same color
    for line_iter in (mat, [[mat[r][c] for r in range(size)] for c in range(size)]):
        for line in line_iter:
            run = 1
            for i in range(1, size):
                if line[i] == line[i - 1]:
                    run += 1
                else:
                    if run >= 5:
                        score += 3 + (run - 5)
                    run = 1
            if run >= 5:
                score += 3 + (run - 5)
    # N2: 2x2 blocks
    for r in range(size - 1):
        for c in range(size - 1):
            v = mat[r][c]
            if v == mat[r][c + 1] == mat[r + 1][c] == mat[r + 1][c + 1]:
                score += 3
    # N4: dark ratio balance
    dark = sum(sum(row) for row in mat)
    pct = (dark * 100) // (size * size)
    score += (abs(pct - 50) // 5) * 10
    return score


def encode_qr_matrix(text: str) -> Optional[List[List[int]]]:
    """Encode ``text`` into a 2D QR module matrix (1=dark, 0=light), or None if too long."""
    payload = text.encode("utf-8")
    spec = _select_version(len(payload))
    if spec is None:
        return None
    version, _, _, _, align_coords = spec
    codewords = _build_codewords(payload, spec)
    bits: List[int] = []
    for cw in codewords:
        for shift in range(7, -1, -1):
            bits.append((cw >> shift) & 1)

    base, reserved = _make_base_matrix(version, align_coords)
    size = len(base)
    bit_idx = 0
    upward = True
    col = size - 1
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(size - 1, -1, -1) if upward else range(size)
        for r in rows:
            for dc in (0, -1):
                c = col + dc
                if not reserved[r][c]:
                    val = bits[bit_idx] if bit_idx < len(bits) else 0
                    bit_idx += 1
                    base[r][c] = val
        upward = not upward
        col -= 2

    best_mat: Optional[List[List[int]]] = None
    best_score = 10**9
    for mask in range(8):
        cand = [row[:] for row in base]
        for r in range(size):
            for c in range(size):
                if not reserved[r][c] and _mask_bit(mask, r, c):
                    cand[r][c] ^= 1
        _apply_format(cand, mask)
        sc = _penalty(cand)
        if sc < best_score:
            best_score = sc
            best_mat = cand
    return best_mat


def render_terminal_qr(text: str, *, border: int = 2) -> Optional[str]:
    """Render ``text`` as a compact Unicode half-block QR code suitable for terminals.

    Uses inverted dark/light cells so light modules render as bright blocks on dark
    terminals (scannable by phone cameras on both dark and light terminal themes).
    """
    mat = encode_qr_matrix(text)
    if mat is None:
        return None
    size = len(mat)
    padded_w = size + 2 * border
    padded: List[List[int]] = [[0] * padded_w for _ in range(border)]
    for row in mat:
        padded.append([0] * border + row + [0] * border)
    for _ in range(border):
        padded.append([0] * padded_w)

    # Invert for dark terminal background readability: light module -> filled bright block.
    lines: List[str] = []
    for r in range(0, len(padded), 2):
        top = padded[r]
        bot = padded[r + 1] if r + 1 < len(padded) else [0] * padded_w
        chars: List[str] = []
        for t, b in zip(top, bot):
            if t == 0 and b == 0:
                chars.append("█")
            elif t == 0 and b == 1:
                chars.append("▀")
            elif t == 1 and b == 0:
                chars.append("▄")
            else:
                chars.append(" ")
        lines.append("".join(chars))
    return "\n".join(lines)
