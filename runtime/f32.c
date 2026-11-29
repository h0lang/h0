/* The H0 scalar calling convention carries binary32 values in low 32 bits. */
#if defined(__clang__)
#pragma clang fp contract(off)
#elif defined(__GNUC__)
#pragma GCC push_options
#pragma GCC optimize ("fp-contract=off")
#endif

#ifndef H0_F32_API
#define H0_F32_API
#define H0_F32_SYMBOL(name) h0_f32_ ## name
#endif

_Static_assert(sizeof(float) == 4 && __FLT_MANT_DIG__ == 24 && __FLT_MAX_EXP__ == 128,
               "H0 needs a binary32 float");

typedef __UINT64_TYPE__ h0_f32_word;
typedef union { __UINT32_TYPE__ bits; float value; } h0_f32_repr;

static inline float h0_f32_unpack(h0_f32_word word) {
    return ((h0_f32_repr){.bits = (__UINT32_TYPE__)word}).value;
}

#define H0_F32_ARITHMETIC(name, op) \
    H0_F32_API h0_f32_word H0_F32_SYMBOL(name)(h0_f32_word a, h0_f32_word b) { \
        return ((h0_f32_repr){.value = h0_f32_unpack(a) op h0_f32_unpack(b)}).bits; \
    }
#define H0_F32_COMPARE(name, op) \
    H0_F32_API h0_f32_word H0_F32_SYMBOL(name)(h0_f32_word a, h0_f32_word b) { \
        return h0_f32_unpack(a) op h0_f32_unpack(b); \
    }

H0_F32_ARITHMETIC(add, +)
H0_F32_ARITHMETIC(sub, -)
H0_F32_ARITHMETIC(mul, *)
H0_F32_ARITHMETIC(div, /)
H0_F32_COMPARE(eq, ==)
H0_F32_COMPARE(ne, !=)
H0_F32_COMPARE(lt, <)
H0_F32_COMPARE(le, <=)
H0_F32_COMPARE(gt, >)
H0_F32_COMPARE(ge, >=)

#undef H0_F32_ARITHMETIC
#undef H0_F32_COMPARE
#undef H0_F32_API
#undef H0_F32_SYMBOL

#if defined(__GNUC__) && !defined(__clang__)
#pragma GCC pop_options
#endif
