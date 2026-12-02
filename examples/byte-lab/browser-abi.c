typedef __UINT64_TYPE__ uint64_t;

extern uint64_t h0_sum(const unsigned char *input, uint64_t length);
extern uint64_t h0_sad(const unsigned char *left, uint64_t left_length,
                       const unsigned char *right, uint64_t right_length);

enum { capacity = 4096 };
static unsigned char input[2][capacity];

unsigned char *demo_buffer(unsigned index) {
    if (index >= 2) __builtin_trap();
    return input[index];
}

unsigned demo_capacity(void) {
    return capacity;
}

uint64_t demo_sum(unsigned index, unsigned length) {
    if (length > capacity) __builtin_trap();
    return h0_sum(demo_buffer(index), length);
}

uint64_t demo_sad(unsigned left_length, unsigned right_length) {
    if (left_length > capacity || right_length > capacity) __builtin_trap();
    return h0_sad(input[0], left_length, input[1], right_length);
}
