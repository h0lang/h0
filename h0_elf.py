"""Write minimal RV64 and Arm ELF relocatable objects for firmware linkers."""
from struct import pack


def object_file(text, symbols, calls=()):
    strings = bytearray(b"\0")
    entries = bytearray(24)
    for name, (offset, size) in symbols.items():
        entries.extend(pack("<IBBHQQ", len(strings), 0x12, 0, 1, offset, size))
        strings.extend(name.encode("ascii") + b"\0")
    undefined = {}
    relocations = bytearray()
    for offset, name in calls:
        if name not in undefined:
            undefined[name] = len(entries) // 24
            entries.extend(pack("<IBBHQQ", len(strings), 0x12, 0, 0, 0, 0))
            strings.extend(name.encode("ascii") + b"\0")
        relocations.extend(pack("<QQq", offset, undefined[name] << 32 | 19, 0))  # R_RISCV_CALL_PLT

    image = bytearray(64)
    sections = [bytes(64)]

    def section(name_offset, kind, flags, content, align, link=0, info=0, entsize=0):
        image.extend(bytes(-len(image) % align))
        sections.append(pack("<IIQQQQIIQQ", name_offset, kind, flags, 0, len(image),
                             len(content), link, info, align, entsize))
        image.extend(content)

    names = b"\0.text\0.symtab\0.strtab\0.shstrtab\0.note.GNU-stack\0"
    if calls:
        names += b".rela.text\0"
    section(names.index(b".text"), 1, 6, text, 2)
    section(names.index(b".symtab"), 2, 0, entries, 8, link=3, info=1, entsize=24)
    section(names.index(b".strtab"), 3, 0, strings, 1)
    section(names.index(b".shstrtab"), 3, 0, names, 1)
    section(names.index(b".note"), 1, 0, b"", 1)
    if calls:
        section(names.index(b".rela.text"), 4, 0x40, relocations, 8, link=2, info=1, entsize=24)
    image.extend(bytes(-len(image) % 8))
    header = pack("<16sHHIQQQIHHHHHH", b"\x7fELF\x02\x01\x01", 1, 243, 1,
                  0, 0, len(image), 1, 64, 0, 0, 64, len(sections), 4)
    image[:64] = header
    image.extend(b"".join(sections))
    return bytes(image)


def thumb_object(text, symbols, calls=()):
    strings = bytearray(b"\0$t\0")
    entries = bytearray(16)
    entries.extend(pack("<IIIBBH", 1, 0, 0, 0, 0, 1))
    for name, (offset, size) in symbols.items():
        entries.extend(pack("<IIIBBH", len(strings), offset | 1, size, 0x12, 0, 1))
        strings.extend(name.encode("ascii") + b"\0")
    undefined = {}
    relocations = bytearray()
    for offset, name, tail in calls:
        if name not in undefined:
            undefined[name] = len(entries) // 16
            entries.extend(pack("<IIIBBH", len(strings), 0, 0, 0x12, 0, 0))
            strings.extend(name.encode("ascii") + b"\0")
        kind = 30 if tail else 10  # R_ARM_THM_JUMP24 / R_ARM_THM_CALL
        relocations.extend(pack("<II", offset, undefined[name] << 8 | kind))

    names = b"\0.text\0.symtab\0.strtab\0.shstrtab\0.ARM.attributes\0.note.GNU-stack\0"
    if calls:
        names += b".rel.text\0"
    image = bytearray(52)
    sections = [bytes(40)]

    def section(name, kind, flags, content, align, link=0, info=0, entsize=0):
        image.extend(bytes(-len(image) % align))
        sections.append(pack("<10I", names.index(name), kind, flags, 0, len(image),
                             len(content), link, info, align, entsize))
        image.extend(content)

    cpu = bytes((6, 13, 7, ord("M"), 9, 2))
    file_attributes = b"\x01" + pack("<I", len(cpu) + 5) + cpu
    attributes = b"A" + pack("<I", 10 + len(file_attributes)) + b"aeabi\0" + file_attributes
    section(b".text", 1, 6, text, 2)
    section(b".symtab", 2, 0, entries, 4, link=3, info=2, entsize=16)
    section(b".strtab", 3, 0, strings, 1)
    section(b".shstrtab", 3, 0, names, 1)
    section(b".ARM.attributes", 0x70000003, 0, attributes, 1)
    section(b".note", 1, 0, b"", 1)
    if calls:
        section(b".rel.text", 9, 0x40, relocations, 4, link=2, info=1, entsize=8)
    image.extend(bytes(-len(image) % 4))
    image[:52] = pack("<16sHHIIIIIHHHHHH", b"\x7fELF\x01\x01\x01", 1, 40, 1,
                      0, 0, len(image), 0x05000200, 52, 0, 0, 40, len(sections), 4)
    image.extend(b"".join(sections))
    return bytes(image)
