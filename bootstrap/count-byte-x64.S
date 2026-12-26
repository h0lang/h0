# Inline SSE2 block used by compiler/count-byte.h0. GNU as --64.
# In: RAX = u64 key, RCX = pointer, RDX = byte length. Out: RAX = count.
# Scratch: RCX, RDX, flags and XMM0..5. No stack accesses or relocations.
.intel_syntax noprefix
.text
    cmp rax, 255
    ja .Lwide
    imul eax, eax, 0x01010101
    movd xmm0, eax
    pshufd xmm0, xmm0, 0
    pxor xmm1, xmm1
    pxor xmm2, xmm2
    cmp rdx, 64
    jb .Lblocks
.Lloop:
    movdqu xmm3, [rcx]
    movdqu xmm4, [rcx+16]
    pcmpeqb xmm3, xmm0
    pcmpeqb xmm4, xmm0
    pxor xmm5, xmm5
    psubb xmm5, xmm3
    psubb xmm5, xmm4
    movdqu xmm3, [rcx+32]
    movdqu xmm4, [rcx+48]
    pcmpeqb xmm3, xmm0
    pcmpeqb xmm4, xmm0
    psubb xmm5, xmm3
    psubb xmm5, xmm4
    # Each lane is now in 0..4, so no byte overflows before the widening sum.
    psadbw xmm5, xmm1
    paddq xmm2, xmm5
    add rcx, 64
    sub rdx, 64
    cmp rdx, 64
    jae .Lloop
.Lblocks:
    cmp rdx, 16
    jb .Ltail
    movdqu xmm3, [rcx]
    pcmpeqb xmm3, xmm0
    pxor xmm5, xmm5
    psubb xmm5, xmm3
    psadbw xmm5, xmm1
    paddq xmm2, xmm5
    add rcx, 16
    sub rdx, 16
    jmp .Lblocks
.Ltail:
    mov ah, al
    xor al, al
    test rdx, rdx
    jz .Lsum
.Lbyte:
    cmp ah, [rcx]
    jne .Lnext
    inc al
.Lnext:
    inc rcx
    dec rdx
    jnz .Lbyte
.Lsum:
    movzx eax, al
    movdqa xmm3, xmm2
    psrldq xmm3, 8
    paddq xmm2, xmm3
    movq rcx, xmm2
    add rax, rcx
    jmp .Ldone
.Lwide:
    xor eax, eax
.Ldone:
