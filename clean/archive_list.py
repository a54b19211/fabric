"""压缩包里的文件清单（不解压）：CDE 附件里的 .rar（eCTD 技术规范附件包、水污染排放标准）以前记 unsupported，库里
不知道包里有什么（CDE 审计 B11 #10 / F6）。机器上没有 unrar、7z，所以只读 RAR 4.x 的文件头（RAR 5、加密文件头读不出，
照旧 unsupported）。文件名：带 Unicode 标记的按 RAR 的 Unicode 编码解开，其余按 GBK（中文 Windows 打的包）。
"""

from __future__ import annotations

import struct

RAR4 = b"Rar!\x1a\x07\x00"
MAX_ENTRIES = 5000


def is_rar(head: bytes) -> bool:
    return head.startswith(RAR4)


def rar_names(path) -> list[str] | None:
    """RAR 4.x 里的文件（不含目录）路径，按包里的顺序；读不出（RAR 5、加密文件头、坏包）返回 None。"""
    with open(path, "rb") as stream:
        if stream.read(7) != RAR4:
            return None
        names = []
        while len(names) < MAX_ENTRIES:
            head = stream.read(7)
            if len(head) < 7:
                return names
            _, kind, flags, size = struct.unpack("<HBHH", head)
            if size < 7:
                return None
            body = stream.read(size - 7)
            if kind == 0x73 and flags & 0x0080:  # 主文件头：文件头加了密
                return None
            extra = struct.unpack("<I", body[:4])[0] if flags & 0x8000 and len(body) >= 4 else 0
            if kind == 0x74:
                name = _file_name(body, flags)
                if name is None:
                    return None
                if flags & 0x00E0 != 0x00E0:  # 目录不列
                    names.append(name)
                if flags & 0x0100 and len(body) >= 33:  # 大文件：压缩后大小的高 32 位
                    extra += struct.unpack("<I", body[25:29])[0] << 32
            elif kind == 0x7B:  # 结束块
                return names
            stream.seek(extra, 1)
        return names


def _file_name(body: bytes, flags: int) -> str | None:
    if len(body) < 25:
        return None
    length = struct.unpack("<H", body[19:21])[0]
    start = 25 + (8 if flags & 0x0100 else 0)
    raw = body[start:start + length]
    if flags & 0x0200:
        std, _, encoded = raw.partition(b"\x00")
        name = _rar_unicode(std, encoded) if encoded else raw.decode("utf-8", "replace")
    else:
        try:
            name = raw.decode("gbk")
        except UnicodeDecodeError:
            name = raw.decode("latin-1")
    return name.replace("\\", "/")


def _rar_unicode(std: bytes, enc: bytes) -> str:
    """RAR 3.x 文件名的 Unicode 编码（和 ASCII 名对照压缩，unrar 的 EncodeFileName 反过来）。"""
    out, pos, high, flags, bits = [], 1, enc[0], 0, 0
    try:
        while pos < len(enc):
            if bits == 0:
                flags, bits, pos = enc[pos], 8, pos + 1
            bits -= 2
            kind = (flags >> bits) & 3
            if kind == 0:
                out.append(enc[pos])
                pos += 1
            elif kind == 1:
                out.append(enc[pos] + (high << 8))
                pos += 1
            elif kind == 2:
                out.append(enc[pos] + (enc[pos + 1] << 8))
                pos += 2
            else:
                n = enc[pos]
                pos += 1
                if n & 0x80:
                    correction, pos = enc[pos], pos + 1
                    out += [((std[len(out)] + correction) & 0xFF) + (high << 8) for _ in range((n & 0x7F) + 2)]
                else:
                    out += [std[len(out)] for _ in range(n + 2)]
    except IndexError:
        pass
    return "".join(map(chr, out)) or std.decode("latin-1")


def listing(names: list[str]) -> str:
    """清单正文：“压缩包内文件（N 个）：”加一行一个路径。"""
    return "压缩包内文件（%d 个）：\n\n" % len(names) + "\n".join("- " + n for n in names)
