"""Write a position-independent Windows x64 PE image."""
from struct import pack


TEXT_RVA = 0x1000
PAGE = 0x1000
FILE_ALIGN = 0x200


def align(value, size):
    return (value + size - 1) & -size


def image(code, functions, exports, imports, entry, library, filename, *, zero_slots=None, windows_gui=False):
    """Resolve import call sites, then write PE headers and sections."""
    code = bytearray(code)
    data_rva = align(TEXT_RVA + len(code), PAGE)
    data = bytearray()
    directories = [(0, 0)] * 16

    def append(value, boundary=1):
        data.extend(bytes(align(len(data), boundary) - len(data)))
        rva = data_rva + len(data)
        data.extend(value)
        return rva

    def patch(rva, fmt, *values):
        start = rva - data_rva
        encoded = pack(fmt, *values)
        data[start:start + len(encoded)] = encoded

    if exports:
        names = sorted(exports)
        header = append(bytes(40), 4)
        module = append(filename.encode("ascii", errors="replace") + b"\0")
        addresses = append(b"".join(pack("<I", TEXT_RVA + exports[name]) for name in names), 4)
        pointers = [append(name.encode("ascii") + b"\0") for name in names]
        name_table = append(pack(f"<{len(names)}I", *pointers), 4)
        ordinals = append(b"".join(pack("<H", index) for index in range(len(names))), 2)
        patch(header, "<IIHHIIIIIII", 0, 0, 0, 0, module, 1, len(names), len(names),
              addresses, name_table, ordinals)
        directories[0] = header, data_rva + len(data) - header

    if imports:
        groups = {}
        for (module, name), sites in imports.items():
            groups.setdefault(module, {})[name] = sites
        descriptors = append(bytes(20 * (len(groups) + 1)), 4)
        directories[1] = descriptors, 20 * (len(groups) + 1)
        slots = []
        for index, (module, symbols) in enumerate(groups.items()):
            dll = append(module.encode("ascii") + b"\0")
            hints = [append(b"\0\0" + name.encode("ascii") + b"\0", 2) for name in symbols]
            thunks = pack(f"<{len(hints) + 1}Q", *hints, 0)
            lookup = append(thunks, 8)
            slots.append((index, dll, lookup, thunks, symbols))
        iat_base = align(data_rva + len(data), 8)
        for index, dll, lookup, thunks, symbols in slots:
            iat = append(thunks, 8)
            patch(descriptors + index * 20, "<IIIII", lookup, 0, 0, dll, iat)
            for offset, sites in enumerate(symbols.values()):
                for site in sites:
                    code[site:site + 4] = pack("<i", iat + offset * 8 - (TEXT_RVA + site + 4))
        directories[12] = iat_base, data_rva + len(data) - iat_base

    for sites in (zero_slots or {}).values():
        address = append(bytes(8), 8)
        for site in sites:
            code[site:site + 4] = pack("<i", address - (TEXT_RVA + site + 4))

    unwind = []
    unwind_info = {}
    for start, end, frame, saved, prologue in functions:
        # Version 1 records here contain no handlers or function-specific
        # addresses. Keep each function range and share matching records.
        key = (frame, tuple(saved), prologue)
        info = unwind_info.get(key)
        if info is None:
            # Unwind allocation, then the nonvolatile pushes in reverse order.
            if frame == 0:
                codes = b""
            elif frame <= 128:
                codes = pack("<BB", prologue, ((frame // 8 - 1) << 4) | 2)
            else:
                codes = pack("<BBH", prologue, 1, frame // 8)
            codes += b"".join(pack("<BB", at, reg << 4) for reg, at in reversed(saved))
            header = pack("<4B", 1, prologue, len(codes) // 2, 0)
            info = unwind_info[key] = append(header + codes.ljust(align(len(codes), 4), b"\0"), 4)
        unwind.append(pack("<III", TEXT_RVA + start, TEXT_RVA + end, info))
    if unwind:
        pdata = append(b"".join(unwind), 4)
        directories[3] = pdata, 12 * len(unwind)

    # Both entries are ABSOLUTE padding. Code and tables use relative locations.
    relocations = append(pack("<IIHH", TEXT_RVA, 12, 0, 0), 4)
    directories[5] = relocations, 12
    raw_code = align(len(code), FILE_ALIGN)
    raw_data = align(len(data), FILE_ALIGN)
    optional = pack("<HBBIIIII", 0x20B, 0, 0, raw_code, raw_data, 0,
                    TEXT_RVA + entry if entry is not None else 0, TEXT_RVA)
    optional += pack("<QII6H4IHH4QII", 0x180000000 if library else 0x140000000, PAGE, FILE_ALIGN,
                     6, 0, 0, 0, 6, 0, 0, align(data_rva + len(data), PAGE), FILE_ALIGN, 0,
                     2 if windows_gui else 3, 0x8160, 2 << 20, PAGE, 1 << 20, PAGE, 0, len(directories))
    optional += b"".join(pack("<II", *item) for item in directories)
    dos = bytearray(64)
    dos[:2] = b"MZ"
    dos[60:64] = pack("<I", len(dos))
    header = dos + b"PE\0\0" + pack("<HHIIIHH", 0x8664, 2, 0, 0, 0, len(optional),
                                    0x22 | (0x2000 if library else 0))
    header += optional
    header += pack("<8sIIIIIIHHI", b".text", len(code), TEXT_RVA, raw_code, FILE_ALIGN, 0, 0, 0, 0, 0x60000020)
    header += pack("<8sIIIIIIHHI", b".data", len(data), data_rva, raw_data, FILE_ALIGN + raw_code,
                   0, 0, 0, 0, 0xC0000040)
    return bytes(header.ljust(FILE_ALIGN, b"\0") + code.ljust(raw_code, b"\0") + data.ljust(raw_data, b"\0"))
