typedef __UINT64_TYPE__ uint64_t;
extern uint64_t h0_crc32(const unsigned char *data, uint64_t size, uint64_t crc);

static unsigned char buffer[65536];

unsigned char *input_buffer(void) {
    return buffer;
}

unsigned crc32_chunk(unsigned size, unsigned previous) {
    if (size > sizeof buffer) __builtin_trap();
    return (unsigned)h0_crc32(buffer, size, previous);
}
