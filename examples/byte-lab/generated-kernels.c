/* Reachable routines projected from C emitted by H0 0.0.148. */
typedef __UINT64_TYPE__ uint64_t;
#define UINT64_C(x) x##ULL
#define H0_TRAP() __builtin_trap()
#define H0_MAX_VIEW __PTRDIFF_MAX__
typedef struct { const unsigned char *data; uint64_t len; } nb_bytes;

static inline nb_bytes nb_borrow(const unsigned char *data, uint64_t len) {
    if ((len && !data) || len > H0_MAX_VIEW) H0_TRAP();
    nb_bytes view = {data, len};
    return view;
}

static inline uint64_t nb_sum_bytes(nb_bytes view) {
    uint64_t i = 0, sum = 0;
    for (; i < view.len; ++i) sum += view.data[i];
    return sum;
}

static inline uint64_t nb_sum_paired_bytes(nb_bytes a, nb_bytes b, int difference) {
    uint64_t end = a.len < b.len ? a.len : b.len, i = 0, sum = 0;
    for (; i < end; ++i) {
        unsigned int x = a.data[i], y = b.data[i];
        sum += difference ? (x >= y ? x - y : y - x) : x ^ y;
    }
    return sum;
}

static inline uint64_t nb_fn_sum(nb_bytes v_a) {
    uint64_t v__q = UINT64_C(0);
    v__q += nb_sum_bytes(v_a);
    return v__q;
}

uint64_t h0_sum(const unsigned char *p_a, uint64_t n_a) {
    nb_bytes view_a = nb_borrow(p_a, n_a);
    return nb_fn_sum(view_a);
}

static inline uint64_t nb_fn_sad(nb_bytes v_a, nb_bytes v_b) {
    uint64_t v__q = UINT64_C(0);
    v__q += nb_sum_paired_bytes(v_a, v_b, 1);
    return v__q;
}

uint64_t h0_sad(const unsigned char *p_a, uint64_t n_a, const unsigned char *p_b, uint64_t n_b) {
    nb_bytes view_a = nb_borrow(p_a, n_a);
    nb_bytes view_b = nb_borrow(p_b, n_b);
    return nb_fn_sad(view_a, view_b);
}
