"""Sinh mã QR dạng SVG nội bộ bằng Python thuần (ISO/IEC 18004, Byte mode, EC Level M).

Dùng cho URI `otpauth://totp/...` trên Admin Web nhằm giữ nguyên CSP `default-src 'self'`
và `Referrer-Policy: no-referrer`, tuyệt đối không gọi dịch vụ/CDN bên ngoài.
"""

from __future__ import annotations

from dataclasses import dataclass

# Bảng dung lượng & cấu trúc block cho Version 1..10, Error Correction Level M:
# (max_bytes, ec_codewords_per_block, group1_blocks, group1_data, group2_blocks, group2_data)
_VERSION_SPECS_M: dict[int, tuple[int, int, int, int, int, int]] = {
    1: (14, 10, 1, 16, 0, 0),
    2: (26, 16, 1, 28, 0, 0),
    3: (42, 26, 1, 44, 0, 0),
    4: (62, 18, 2, 32, 0, 0),
    5: (84, 24, 2, 43, 0, 0),
    6: (106, 16, 4, 27, 0, 0),
    7: (122, 18, 4, 31, 0, 0),
    8: (152, 22, 2, 38, 2, 39),
    9: (180, 22, 3, 36, 2, 37),
    10: (213, 26, 4, 43, 1, 44),
}

_ALIGNMENT_CENTERS: dict[int, tuple[int, ...]] = {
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
}


def _gf_mul(x: int, y: int) -> int:
    """Nhân hai phần tử trong trường GF(2^8) với đa thức nguyên thủy 0x11D."""
    z = 0
    for bit in range(7, -1, -1):
        z = (z << 1) ^ ((z >> 7) * 0x11D)
        if (y >> bit) & 1:
            z ^= x
    return z


def _rs_divisor(degree: int) -> list[int]:
    result = [0] * (degree - 1) + [1]
    root = 1
    for _ in range(degree):
        for idx in range(degree):
            result[idx] = _gf_mul(result[idx], root)
            if idx + 1 < degree:
                result[idx] ^= result[idx + 1]
        root = _gf_mul(root, 0x02)
    return result


def _rs_remainder(data: list[int], divisor: list[int]) -> list[int]:
    result = [0] * len(divisor)
    for byte in data:
        factor = byte ^ result[0]
        result = [*result[1:], 0]
        for idx, coeff in enumerate(divisor):
            result[idx] ^= _gf_mul(coeff, factor)
    return result


def _select_version(byte_len: int) -> int:
    for version, spec in _VERSION_SPECS_M.items():
        if byte_len <= spec[0]:
            return version
    raise ValueError("Dữ liệu QR vượt quá dung lượng tối đa hỗ trợ (213 byte)")


def _encode_data_codewords(payload: bytes, version: int) -> list[int]:
    _, _, g1_b, g1_d, g2_b, g2_d = _VERSION_SPECS_M[version]
    total_data = g1_b * g1_d + g2_b * g2_d
    bits: list[int] = []

    def push_bits(val: int, length: int) -> None:
        for shift in range(length - 1, -1, -1):
            bits.append((val >> shift) & 1)

    # Byte mode indicator (0100) + character count (8 bit cho V1..9, 16 bit cho V10).
    push_bits(0b0100, 4)
    push_bits(len(payload), 8 if version <= 9 else 16)
    for byte in payload:
        push_bits(byte, 8)

    capacity_bits = total_data * 8
    terminator_len = min(4, capacity_bits - len(bits))
    push_bits(0, terminator_len)
    while len(bits) % 8 != 0:
        bits.append(0)

    codewords = [sum(bits[i + b] << (7 - b) for b in range(8)) for i in range(0, len(bits), 8)]
    pad_bytes = (0xEC, 0x11)
    pad_idx = 0
    while len(codewords) < total_data:
        codewords.append(pad_bytes[pad_idx % 2])
        pad_idx += 1
    return codewords


def _interleave_blocks(data_codewords: list[int], version: int) -> list[int]:
    _, ec_len, g1_b, g1_d, g2_b, g2_d = _VERSION_SPECS_M[version]
    divisor = _rs_divisor(ec_len)
    blocks: list[list[int]] = []
    ec_blocks: list[list[int]] = []
    offset = 0
    for count, length in ((g1_b, g1_d), (g2_b, g2_d)):
        for _ in range(count):
            block = data_codewords[offset : offset + length]
            offset += length
            blocks.append(block)
            ec_blocks.append(_rs_remainder(block, divisor))

    out: list[int] = []
    max_data = max(len(b) for b in blocks)
    for idx in range(max_data):
        for block in blocks:
            if idx < len(block):
                out.append(block[idx])
    for idx in range(ec_len):
        for ec in ec_blocks:
            out.append(ec[idx])
    return out


@dataclass
class _QrMatrix:
    size: int
    modules: list[list[bool]]
    is_function: list[list[bool]]

    @classmethod
    def create(cls, version: int) -> _QrMatrix:
        size = version * 4 + 17
        return cls(
            size=size,
            modules=[[False] * size for _ in range(size)],
            is_function=[[False] * size for _ in range(size)],
        )

    def set_func(self, row: int, col: int, dark: bool) -> None:
        self.modules[row][col] = dark
        self.is_function[row][col] = True

    def draw_finder(self, top: int, left: int) -> None:
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = top + dr, left + dc
                if 0 <= r < self.size and 0 <= c < self.size:
                    dist = max(abs(dr - 3), abs(dc - 3))
                    dark = dist != 2 and dist != 4
                    self.set_func(r, c, dark)

    def draw_alignment(self, row_c: int, col_c: int) -> None:
        for dr in range(-2, 3):
            for dc in range(-2, 3):
                dist = max(abs(dr), abs(dc))
                self.set_func(row_c + dr, col_c + dc, dist != 1)

    def draw_function_patterns(self, version: int) -> None:
        for i in range(self.size):
            self.set_func(6, i, i % 2 == 0)
            self.set_func(i, 6, i % 2 == 0)

        self.draw_finder(0, 0)
        self.draw_finder(0, self.size - 7)
        self.draw_finder(self.size - 7, 0)

        centers = _ALIGNMENT_CENTERS[version]
        for i, r_c in enumerate(centers):
            for j, c_c in enumerate(centers):
                if (
                    (i == 0 and j == 0)
                    or (i == 0 and j == len(centers) - 1)
                    or (i == len(centers) - 1 and j == 0)
                ):
                    continue
                self.draw_alignment(r_c, c_c)

        # Đặt chỗ format info (sẽ ghi đè giá trị thật sau khi chọn mask).
        self.draw_format_bits(0)
        if version >= 7:
            self.draw_version_bits(version)

    def draw_format_bits(self, mask: int) -> None:
        # EC Level M = 00
        data = (0b00 << 3) | mask
        rem = data
        for _ in range(10):
            rem = (rem << 1) ^ ((rem >> 9) * 0x537)
        bits = ((data << 10) | rem) ^ 0x5412

        for i in range(6):
            self.set_func(8, i, bool((bits >> i) & 1))
        self.set_func(8, 7, bool((bits >> 6) & 1))
        self.set_func(8, 8, bool((bits >> 7) & 1))
        self.set_func(7, 8, bool((bits >> 8) & 1))
        for i in range(9, 15):
            self.set_func(14 - i, 8, bool((bits >> i) & 1))

        for i in range(8):
            self.set_func(self.size - 1 - i, 8, bool((bits >> i) & 1))
        for i in range(8, 15):
            self.set_func(8, self.size - 15 + i, bool((bits >> i) & 1))
        self.set_func(self.size - 8, 8, True)

    def draw_version_bits(self, version: int) -> None:
        rem = version
        for _ in range(12):
            rem = (rem << 1) ^ ((rem >> 11) * 0x1F25)
        bits = (version << 12) | rem
        for i in range(18):
            dark = bool((bits >> i) & 1)
            a = self.size - 11 + i % 3
            b = i // 3
            self.set_func(a, b, dark)
            self.set_func(b, a, dark)

    def draw_codewords(self, codewords: list[int]) -> None:
        bit_idx = 0
        total_bits = len(codewords) * 8
        col = self.size - 1
        while col >= 1:
            if col == 6:
                col -= 1
            for vert in range(self.size):
                row = self.size - 1 - vert if ((col + 1) & 2) == 0 else vert
                for offset in (0, 1):
                    c = col - offset
                    if not self.is_function[row][c] and bit_idx < total_bits:
                        byte = codewords[bit_idx >> 3]
                        self.modules[row][c] = bool((byte >> (7 - (bit_idx & 7))) & 1)
                        bit_idx += 1
            col -= 2

    def apply_mask(self, mask: int) -> None:
        for r in range(self.size):
            for c in range(self.size):
                if self.is_function[r][c]:
                    continue
                if mask == 0:
                    invert = (r + c) % 2 == 0
                elif mask == 1:
                    invert = r % 2 == 0
                elif mask == 2:
                    invert = c % 3 == 0
                elif mask == 3:
                    invert = (r + c) % 3 == 0
                elif mask == 4:
                    invert = (r // 2 + c // 3) % 2 == 0
                elif mask == 5:
                    invert = (r * c) % 2 + (r * c) % 3 == 0
                elif mask == 6:
                    invert = ((r * c) % 2 + (r * c) % 3) % 2 == 0
                else:
                    invert = ((r + c) % 2 + (r * c) % 3) % 2 == 0
                if invert:
                    self.modules[r][c] = not self.modules[r][c]

    def penalty_score(self) -> int:
        score = 0
        for row in self.modules:
            score += _line_penalty(row)
        for c in range(self.size):
            score += _line_penalty([self.modules[r][c] for r in range(self.size)])
        for r in range(self.size - 1):
            for c in range(self.size - 1):
                val = self.modules[r][c]
                if (
                    self.modules[r][c + 1] == val
                    and self.modules[r + 1][c] == val
                    and self.modules[r + 1][c + 1] == val
                ):
                    score += 3
        dark_count = sum(1 for row in self.modules for cell in row if cell)
        total = self.size * self.size
        k = (abs(dark_count * 20 - total * 10) + total - 1) // total - 1
        score += max(0, k) * 10
        return score


def _line_penalty(line: list[bool]) -> int:
    penalty = 0
    run_color = line[0]
    run_len = 0
    for cell in line:
        if cell == run_color:
            run_len += 1
        else:
            if run_len >= 5:
                penalty += 3 + (run_len - 5)
            run_color = cell
            run_len = 1
    if run_len >= 5:
        penalty += 3 + (run_len - 5)
    return penalty


def build_qr_matrix(text: str) -> list[list[bool]]:
    """Tạo ma trận bit QR Code chuẩn ISO/IEC 18004 (Byte mode, EC Level M)."""
    payload = text.encode("utf-8")
    version = _select_version(len(payload))
    data_cw = _encode_data_codewords(payload, version)
    all_cw = _interleave_blocks(data_cw, version)

    matrix = _QrMatrix.create(version)
    matrix.draw_function_patterns(version)
    matrix.draw_codewords(all_cw)

    best_mask = 0
    best_score = 10**9
    for mask in range(8):
        matrix.apply_mask(mask)
        matrix.draw_format_bits(mask)
        score = matrix.penalty_score()
        if score < best_score:
            best_score = score
            best_mask = mask
        matrix.apply_mask(mask)

    matrix.apply_mask(best_mask)
    matrix.draw_format_bits(best_mask)
    return matrix.modules


def render_qr_svg(text: str, *, quiet_zone: int = 4) -> str:
    """Render chuỗi thành thẻ ``<svg>`` nội bộ, không phụ thuộc CDN hay script ngoài."""
    modules = build_qr_matrix(text)
    size = len(modules)
    total = size + quiet_zone * 2
    parts: list[str] = []
    for r, row in enumerate(modules):
        for c, dark in enumerate(row):
            if dark:
                parts.append(f"M{c + quiet_zone},{r + quiet_zone}h1v1h-1z")
    path_data = "".join(parts)
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {total} {total}" '
        'role="img" aria-label="Mã QR thiết lập ứng dụng xác thực 2FA" '
        'class="account-qr-svg" shape-rendering="crispEdges">'
        f'<rect width="{total}" height="{total}" fill="#ffffff"/>'
        f'<path d="{path_data}" fill="#000000"/>'
        "</svg>"
    )
