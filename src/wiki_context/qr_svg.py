"""Pure-stdlib offline QR Code encoder & SVG renderer (ISO/IEC 18004, Byte mode, V1-16, ECC-M).

Zero third-party dependencies. Generates strict self-contained SVG markup and
``data:image/svg+xml;base64,...`` URIs safe under ``img-src 'self' blob: data:``.
"""

from __future__ import annotations

import base64

# ISO/IEC 18004 Byte-mode capacity table for Version 1-16, ECC Level M:
# (total_codewords, ec_codewords_per_block, num_blocks_g1, data_cw_g1, num_blocks_g2, data_cw_g2)
_V_SPECS_M: dict[int, tuple[int, int, int, int, int, int]] = {
    1: (26, 10, 1, 16, 0, 0),
    2: (44, 16, 1, 28, 0, 0),
    3: (70, 26, 1, 44, 0, 0),
    4: (100, 18, 2, 32, 0, 0),
    5: (134, 24, 2, 43, 0, 0),
    6: (172, 16, 4, 27, 0, 0),
    7: (196, 18, 4, 31, 0, 0),
    8: (242, 22, 2, 38, 2, 39),
    9: (292, 22, 3, 36, 2, 37),
    10: (346, 26, 4, 43, 1, 44),
    11: (404, 30, 1, 50, 4, 51),
    12: (466, 22, 6, 36, 2, 37),
    13: (532, 22, 8, 37, 1, 38),
    14: (581, 24, 4, 40, 5, 41),
    15: (655, 24, 5, 41, 5, 42),
    16: (733, 28, 7, 45, 3, 46),
}

# Alignment pattern center coordinates per version (V1-16)
_ALIGN_POS: dict[int, tuple[int, ...]] = {
    1: (),
    2: (6, 18),
    3: (6, 22),
    4: (6, 26),
    5: (6, 30),
    6: (6, 34),
    7: (6, 22, 38),
    8: (6, 24, 42),
    9: (6, 26, 46),
    10: (6, 28, 50),
    11: (6, 30, 54),
    12: (6, 32, 58),
    13: (6, 34, 62),
    14: (6, 26, 46, 66),
    15: (6, 26, 48, 70),
    16: (6, 26, 50, 74),
}

# GF(256) with primitive polynomial x^8 + x^4 + x^3 + x^2 + 1 (0x11D)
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


def _rs_generator_poly(ec_len: int) -> list[int]:
    g = [1]
    for i in range(ec_len):
        root = _GF_EXP[i]
        nxt = [0] * (len(g) + 1)
        for j, coef in enumerate(g):
            nxt[j] ^= coef
            nxt[j + 1] ^= _gf_mul(coef, root)
        g = nxt
    return g


def _rs_remainder(data: list[int], ec_len: int) -> list[int]:
    gen = _rs_generator_poly(ec_len)
    buf = list(data) + [0] * ec_len
    for i in range(len(data)):
        factor = buf[i]
        if factor != 0:
            for j in range(1, len(gen)):
                buf[i + j] ^= _gf_mul(gen[j], factor)
    return buf[len(data):]


def _pick_version(byte_len: int) -> int:
    for v in range(1, 17):
        _, _, n1, d1, n2, d2 = _V_SPECS_M[v]
        total_data_cw = n1 * d1 + n2 * d2
        # Mode (4) + char count (8 for v1-9, 16 for v10+)
        count_bits = 8 if v <= 9 else 16
        header_bits = 4 + count_bits
        if header_bits + byte_len * 8 <= total_data_cw * 8:
            return v
    raise ValueError(f"QR data exceeds Version 16 ECC-M byte capacity (max 450 bytes, got {byte_len})")


def _build_codewords(payload: bytes, version: int) -> list[int]:
    _, ec_len, n1, d1, n2, d2 = _V_SPECS_M[version]
    total_data_cw = n1 * d1 + n2 * d2
    count_bits = 8 if version <= 9 else 16

    bits: list[int] = []

    def _append(val: int, width: int) -> None:
        for shift in range(width - 1, -1, -1):
            bits.append((val >> shift) & 1)

    _append(0b0100, 4)  # Byte mode indicator
    _append(len(payload), count_bits)
    for b in payload:
        _append(b, 8)

    max_bits = total_data_cw * 8
    term_len = min(4, max_bits - len(bits))
    if term_len > 0:
        _append(0, term_len)
    while len(bits) % 8 != 0:
        bits.append(0)

    data_cw: list[int] = []
    for i in range(0, len(bits), 8):
        byte = 0
        for j in range(8):
            byte = (byte << 1) | bits[i + j]
        data_cw.append(byte)

    pad_bytes = (0xEC, 0x11)
    pidx = 0
    while len(data_cw) < total_data_cw:
        data_cw.append(pad_bytes[pidx & 1])
        pidx += 1

    blocks_data: list[list[int]] = []
    blocks_ec: list[list[int]] = []
    pos = 0
    for count, size in ((n1, d1), (n2, d2)):
        for _ in range(count):
            blk = data_cw[pos: pos + size]
            pos += size
            blocks_data.append(blk)
            blocks_ec.append(_rs_remainder(blk, ec_len))

    result: list[int] = []
    max_d = max(len(b) for b in blocks_data)
    for i in range(max_d):
        for blk in blocks_data:
            if i < len(blk):
                result.append(blk[i])
    for i in range(ec_len):
        for ec in blocks_ec:
            result.append(ec[i])
    return result


def _bch_format_bits(ecc_bits: int, mask: int) -> int:
    data = (ecc_bits << 3) | mask
    rem = data << 10
    poly = 0x537
    for i in range(14, 9, -1):
        if rem & (1 << i):
            rem ^= poly << (i - 10)
    return ((data << 10) | rem) ^ 0x5412


def _bch_version_bits(version: int) -> int:
    rem = version << 12
    poly = 0x1F25
    for i in range(17, 11, -1):
        if rem & (1 << i):
            rem ^= poly << (i - 12)
    return (version << 12) | rem


def _build_base_matrix(version: int) -> tuple[list[list[bool]], list[list[bool]]]:
    size = 17 + 4 * version
    modules = [[False] * size for _ in range(size)]
    is_func = [[False] * size for _ in range(size)]

    def _set_func(x: int, y: int, val: bool) -> None:
        if 0 <= x < size and 0 <= y < size:
            modules[y][x] = val
            is_func[y][x] = True

    def _draw_finder(cx: int, cy: int) -> None:
        for dy in range(-4, 5):
            for dx in range(-4, 5):
                dist = max(abs(dx), abs(dy))
                dark = dist != 2 and dist != 4
                _set_func(cx + dx, cy + dy, dark)

    _draw_finder(3, 3)
    _draw_finder(size - 4, 3)
    _draw_finder(3, size - 4)

    # Timing patterns
    for i in range(8, size - 8):
        dark = (i % 2) == 0
        if not is_func[6][i]:
            _set_func(i, 6, dark)
        if not is_func[i][6]:
            _set_func(6, i, dark)

    # Alignment patterns
    centers = _ALIGN_POS[version]
    for cy in centers:
        for cx in centers:
            if (cx <= 8 and cy <= 8) or (cx >= size - 9 and cy <= 8) or (cx <= 8 and cy >= size - 9):
                continue
            for dy in range(-2, 3):
                for dx in range(-2, 3):
                    dark = max(abs(dx), abs(dy)) != 1
                    _set_func(cx + dx, cy + dy, dark)

    # Reserve format info areas & dark module
    for i in range(9):
        if not is_func[8][i]:
            _set_func(i, 8, False)
        if not is_func[i][8]:
            _set_func(8, i, False)
    for i in range(8):
        _set_func(size - 1 - i, 8, False)
    for i in range(7):
        _set_func(8, size - 1 - i, False)
    _set_func(8, size - 8, True)

    # Version info for V7+
    if version >= 7:
        vbits = _bch_version_bits(version)
        for i in range(18):
            dark = bool((vbits >> i) & 1)
            a = size - 11 + (i % 3)
            b = i // 3
            _set_func(a, b, dark)
            _set_func(b, a, dark)

    return modules, is_func


def _write_format_bits(modules: list[list[bool]], mask: int) -> None:
    size = len(modules)
    # ECC Level M format indicator bits = 00
    bits = _bch_format_bits(0b00, mask)
    # Around top-left finder
    for i in range(6):
        modules[8][i] = bool((bits >> (14 - i)) & 1)
    modules[8][7] = bool((bits >> 8) & 1)
    modules[8][8] = bool((bits >> 7) & 1)
    modules[7][8] = bool((bits >> 6) & 1)
    for i in range(6):
        modules[5 - i][8] = bool((bits >> (5 - i)) & 1)
    # Top-right & bottom-left
    for i in range(8):
        modules[8][size - 1 - i] = bool((bits >> i) & 1)
    for i in range(7):
        modules[size - 1 - i][8] = bool((bits >> (14 - i)) & 1)


def _mask_cond(mask: int, x: int, y: int) -> bool:
    if mask == 0:
        return (x + y) % 2 == 0
    if mask == 1:
        return y % 2 == 0
    if mask == 2:
        return x % 3 == 0
    if mask == 3:
        return (x + y) % 3 == 0
    if mask == 4:
        return (y // 2 + x // 3) % 2 == 0
    if mask == 5:
        return ((x * y) % 2 + (x * y) % 3) == 0
    if mask == 6:
        return ((x * y) % 2 + (x * y) % 3) % 2 == 0
    return ((x + y) % 2 + (x * y) % 3) % 2 == 0


def _penalty_score(modules: list[list[bool]]) -> int:
    size = len(modules)
    score = 0

    def _run_penalty(line: list[bool]) -> int:
        p = 0
        run_len = 1
        for i in range(1, len(line)):
            if line[i] == line[i - 1]:
                run_len += 1
            else:
                if run_len >= 5:
                    p += 3 + (run_len - 5)
                run_len = 1
        if run_len >= 5:
            p += 3 + (run_len - 5)
        return p

    # Rule 1: horizontal & vertical runs
    for y in range(size):
        score += _run_penalty(modules[y])
    for x in range(size):
        score += _run_penalty([modules[y][x] for y in range(size)])

    # Rule 2: 2x2 blocks
    for y in range(size - 1):
        row = modules[y]
        nxt = modules[y + 1]
        for x in range(size - 1):
            c = row[x]
            if c == row[x + 1] == nxt[x] == nxt[x + 1]:
                score += 3

    # Rule 3: finder-like pattern 1:1:3:1:1 with 4 light modules on either side
    pat1 = (True, False, True, True, True, False, True, False, False, False, False)
    pat2 = (False, False, False, False, True, False, True, True, True, False, True)
    for y in range(size):
        row = tuple(modules[y])
        for x in range(size - 10):
            seg = row[x: x + 11]
            if seg == pat1 or seg == pat2:
                score += 40
    for x in range(size):
        col = tuple(modules[y][x] for y in range(size))
        for y in range(size - 10):
            seg = col[y: y + 11]
            if seg == pat1 or seg == pat2:
                score += 40

    # Rule 4: dark module balance
    dark = sum(1 for row in modules for cell in row if cell)
    total = size * size
    pct_diff = abs((dark * 100 // total) - 50)
    score += (pct_diff // 5) * 10
    return score


def encode_qr_matrix(data: str) -> list[list[bool]]:
    """Encode UTF-8 text into a QR boolean matrix (True = dark module)."""
    text = str(data or "")
    if not text:
        raise ValueError("QR data must not be empty")
    payload = text.encode("utf-8")
    version = _pick_version(len(payload))
    codewords = _build_codewords(payload, version)
    size = 17 + 4 * version
    base_modules, is_func = _build_base_matrix(version)

    # Zig-zag data bit placement
    bit_idx = 0
    total_bits = len(codewords) * 8
    upward = True
    x = size - 1
    while x >= 1:
        if x == 6:
            x -= 1
        y_iter = range(size - 1, -1, -1) if upward else range(size)
        for y in y_iter:
            for dx in (0, -1):
                cx = x + dx
                if not is_func[y][cx] and bit_idx < total_bits:
                    cw = codewords[bit_idx >> 3]
                    bit = bool((cw >> (7 - (bit_idx & 7))) & 1)
                    base_modules[y][cx] = bit
                    bit_idx += 1
        upward = not upward
        x -= 2

    # Evaluate all 8 masks and keep minimum penalty
    best_matrix: list[list[bool]] | None = None
    best_score = 10**12
    for mask in range(8):
        cand = [row[:] for row in base_modules]
        for y in range(size):
            for x_pos in range(size):
                if not is_func[y][x_pos] and _mask_cond(mask, x_pos, y):
                    cand[y][x_pos] = not cand[y][x_pos]
        _write_format_bits(cand, mask)
        sc = _penalty_score(cand)
        if sc < best_score:
            best_score = sc
            best_matrix = cand
    assert best_matrix is not None
    return best_matrix


def render_qr_svg(data: str, *, module_px: int = 6, border: int = 4) -> str:
    """Render a minimal, script-free offline SVG QR code string."""
    matrix = encode_qr_matrix(data)
    mpx = max(2, int(module_px))
    quiet = max(2, int(border))
    count = len(matrix)
    dim = (count + quiet * 2) * mpx

    path_parts: list[str] = []
    for y, row in enumerate(matrix):
        py = (y + quiet) * mpx
        x = 0
        while x < count:
            if not row[x]:
                x += 1
                continue
            start_x = x
            while x < count and row[x]:
                x += 1
            px = (start_x + quiet) * mpx
            width = (x - start_x) * mpx
            path_parts.append(f"M{px},{py}h{width}v{mpx}h-{width}z")

    d_attr = "".join(path_parts)
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {dim} {dim}" '
        f'width="{dim}" height="{dim}" shape-rendering="crispEdges">'
        f'<rect width="{dim}" height="{dim}" fill="#ffffff"/>'
        f'<path d="{d_attr}" fill="#111827"/>'
        f"</svg>"
    )


def render_qr_svg_data_uri(data: str, *, module_px: int = 6, border: int = 4) -> str:
    """Render a base64 ``data:image/svg+xml;base64,...`` QR code URI."""
    svg = render_qr_svg(data, module_px=module_px, border=border)
    encoded = base64.b64encode(svg.encode("utf-8")).decode("ascii")
    return f"data:image/svg+xml;base64,{encoded}"
