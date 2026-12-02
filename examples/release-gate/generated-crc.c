/* Freestanding prelude for verbatim H0 C output. */
typedef __UINT64_TYPE__ uint64_t;
typedef struct { const unsigned char *data; uint64_t len; } nb_bytes;
#define UINT64_C(value) value##ULL
#define H0_TRAP() __builtin_trap()
#define H0_MAX_VIEW __PTRDIFF_MAX__
#define H0_EXPORT


static inline nb_bytes nb_borrow(const unsigned char *data, uint64_t len) {
    if ((len && !data) || len > H0_MAX_VIEW) H0_TRAP();
    nb_bytes view = {data, len};
    return view;
}

static inline uint64_t nb_load(nb_bytes view, uint64_t index) {
    if (index >= view.len) H0_TRAP();
    return view.data[index];
}

static inline unsigned char *nb_word_at(nb_bytes view, uint64_t index, unsigned width, unsigned scaled) {
    if (scaled) {
        if (index >= view.len / width) H0_TRAP();
        index *= width;
    } else if (view.len < width || index > view.len - width) H0_TRAP();
    return (unsigned char *)view.data + index;
}

static inline uint64_t nb_word_load(nb_bytes view, uint64_t index, unsigned width, unsigned scaled, unsigned big_endian) {
    const unsigned char *ptr = nb_word_at(view, index, width, scaled);
    uint64_t value = 0;
    for (unsigned i = 0; i < width; ++i)
        value |= (uint64_t)ptr[i] << (8 * (big_endian ? width - 1 - i : i));
    return value;
}

static inline uint64_t nb_fn__h0m_3std_5bytes_5crc32(nb_bytes v_a, uint64_t v_b) {
    uint64_t v_c = (((uint64_t)(~v_b)) & UINT64_C(4294967295));
    nb_bytes v_d = nb_borrow((const unsigned char *)"\000\000\000\000\144\020\267\035\310\040\156\073\254\060\331\046\220\101\334\166\364\121\153\153\130\141\262\115\074\161\005\120\040\203\270\355\104\223\017\360\350\243\326\326\214\263\141\313\260\302\144\233\324\322\323\206\170\342\012\240\034\362\275\275", UINT64_C(64));
    for (uint64_t nb_i = 0, nb_end = (v_a).len; nb_i < nb_end; ++nb_i) {
        uint64_t v_e = nb_i;
        v_c = (v_c ^ nb_load(v_a, v_e));
        v_c = ((v_c >> (UINT64_C(4) & UINT64_C(63))) ^ nb_word_load(v_d, (v_c & UINT64_C(15)), 4, 1, 0));
        v_c = ((v_c >> (UINT64_C(4) & UINT64_C(63))) ^ nb_word_load(v_d, (v_c & UINT64_C(15)), 4, 1, 0));
    }
    return (((uint64_t)(~v_c)) & UINT64_C(4294967295));
}

static inline uint64_t nb_fn_crc32(nb_bytes v_a, uint64_t v_b) {
    return nb_fn__h0m_3std_5bytes_5crc32(v_a, v_b);
}

H0_EXPORT uint64_t h0_crc32(const unsigned char *p_a, uint64_t n_a, uint64_t v_b) {
    nb_bytes view_a = nb_borrow(p_a, n_a);
    return nb_fn_crc32(view_a, v_b);
}
