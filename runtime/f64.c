/* The H0 scalar calling convention carries the binary64 bit pattern. */
#if defined(__clang__)
#pragma clang fp contract(off)
#elif defined(__GNUC__)
#pragma GCC push_options
#pragma GCC optimize ("fp-contract=off")
#endif

#ifndef H0_F64_API
#define H0_F64_API
#define H0_F64_SYMBOL(name) h0_f64_ ## name
#endif

_Static_assert(sizeof(double) == 8 && __DBL_MANT_DIG__ == 53 && __DBL_MAX_EXP__ == 1024,
               "H0 needs a binary64 double");
_Static_assert(sizeof(float) == 4 && __FLT_MANT_DIG__ == 24 && __FLT_MAX_EXP__ == 128,
               "H0 needs a binary32 float");

typedef __UINT64_TYPE__ h0_f64_word;
typedef union { h0_f64_word bits; __INT64_TYPE__ signed_value; double value; } h0_f64_repr;
typedef union { __UINT32_TYPE__ bits; float value; } h0_f64_single;

static inline double h0_f64_unpack(h0_f64_word bits) {
    return ((h0_f64_repr){.bits = bits}).value;
}

#define H0_F64_OPERATION(name, op, result) \
    H0_F64_API h0_f64_word H0_F64_SYMBOL(name)(h0_f64_word a, h0_f64_word b) { \
        return result(h0_f64_unpack(a) op h0_f64_unpack(b)); \
    }
#define H0_F64_BITS(value_) (((h0_f64_repr){.value = (value_)}).bits)
#define H0_F64_BOOL(value) ((h0_f64_word)(value))

H0_F64_OPERATION(add, +, H0_F64_BITS)
H0_F64_OPERATION(sub, -, H0_F64_BITS)
H0_F64_OPERATION(mul, *, H0_F64_BITS)
H0_F64_OPERATION(div, /, H0_F64_BITS)
H0_F64_OPERATION(eq, ==, H0_F64_BOOL)
H0_F64_OPERATION(ne, !=, H0_F64_BOOL)
H0_F64_OPERATION(lt, <, H0_F64_BOOL)
H0_F64_OPERATION(le, <=, H0_F64_BOOL)
H0_F64_OPERATION(gt, >, H0_F64_BOOL)
H0_F64_OPERATION(ge, >=, H0_F64_BOOL)

H0_F64_API h0_f64_word H0_F64_SYMBOL(from_u64)(h0_f64_word bits) {
    return H0_F64_BITS((double)bits);
}

H0_F64_API h0_f64_word H0_F64_SYMBOL(from_i64)(h0_f64_word bits) {
    return H0_F64_BITS((double)((h0_f64_repr){.bits = bits}).signed_value);
}

H0_F64_API h0_f64_word H0_F64_SYMBOL(to_u64)(h0_f64_word bits) {
    if (bits > 0x7ff0000000000000ULL) return 0; /* Negative values and NaNs. */
    if (bits >= 0x43f0000000000000ULL) return 0xffffffffffffffffULL;
    return (h0_f64_word)h0_f64_unpack(bits);
}

H0_F64_API h0_f64_word H0_F64_SYMBOL(to_i64)(h0_f64_word bits) {
    h0_f64_word magnitude = bits & 0x7fffffffffffffffULL;
    if (magnitude > 0x7ff0000000000000ULL) return 0;
    if (magnitude >= 0x43e0000000000000ULL)
        return bits >> 63 ? 0x8000000000000000ULL : 0x7fffffffffffffffULL;
    return (h0_f64_word)(__INT64_TYPE__)h0_f64_unpack(bits);
}

H0_F64_API h0_f64_word H0_F64_SYMBOL(from_f32)(h0_f64_word bits) {
    return H0_F64_BITS((double)((h0_f64_single){.bits = (__UINT32_TYPE__)bits}).value);
}

H0_F64_API h0_f64_word H0_F64_SYMBOL(to_f32)(h0_f64_word bits) {
    return ((h0_f64_single){.value = (float)h0_f64_unpack(bits)}).bits;
}

#undef H0_F64_OPERATION
#undef H0_F64_BITS
#undef H0_F64_BOOL
#undef H0_F64_API
#undef H0_F64_SYMBOL

#if defined(__GNUC__) && !defined(__clang__)
#pragma GCC pop_options
#endif
