# Skip complete, well-formed UTF-8 prefixes. GNU as --64, no relocations.
# In/out RAX = byte pointer, RDX = bytes left, clobber RCX/R8/R9/XMM0..5.
# On any uncertainty fall through to the original scalar validator with
# the entire current block still pending. Never access a partial vector.
.intel_syntax noprefix
.text
.Lblock:
    cmp rdx, 16
    jb .Lrest
    movdqu xmm0, [rax]
    pmovmskb ecx, xmm0
    test ecx, ecx
    jnz .Lnonascii
    add rax, 16
    sub rdx, 16
    jmp .Lblock
.Lnonascii:
    # The high bits of these lanes mark 11xxxxxx, 111xxxxx, 1111xxxx.
    movdqa xmm1, xmm0
    psllw xmm1, 1
    pand xmm1, xmm0
    pmovmskb r8d, xmm1
    xor ecx, r8d
    movd xmm5, ecx
    # All leading bytes must be in [C2,F4]. Translate those 51 values
    # to the upper 51 signed byte values and compare their masks.
    movdqa xmm2, xmm0
    movdqu xmm3, [rip+.Lbias]
    psubb xmm2, xmm3
    movdqu xmm3, [rip+.Llimit]
    pcmpgtb xmm2, xmm3
    pmovmskb r9d, xmm2
    cmp r9d, r8d
    jne .Lrest
    movdqa xmm2, xmm0
    psllw xmm2, 2
    pand xmm2, xmm1
    movdqa xmm3, xmm0
    psllw xmm3, 3
    pand xmm3, xmm2
    # Required continuation positions = (lead << 1) | (long << 2)
    # | (four << 3). Actual continuation mask is in XMM5.
    pmovmskb r9d, xmm3
    pmovmskb ecx, xmm2
    shl r9d, 1
    or r9d, ecx
    shl r9d, 1
    or r9d, r8d
    shl r9d, 1
    movd ecx, xmm5
    xor ecx, r9d
    test cx, cx
    jnz .Lrest
    # If any required continuation is outside the block, reconsider
    # the final scalar (starting at byte 13, 14 or 15) on the next pass.
    mov r9d, 16
    test ecx, ecx
    jz .Lrange
    bsr r9d, r8d
.Lrange:
    # E0 needs a second byte >= A0. ED needs one below A0.
    movdqu xmm1, [rip+.La0]
    pcmpgtb xmm1, xmm0
    psrldq xmm1, 1
    movdqu xmm2, [rip+.Le0]
    pcmpeqb xmm2, xmm0
    pand xmm2, xmm1
    movdqu xmm3, [rip+.Led]
    pcmpeqb xmm3, xmm0
    pandn xmm1, xmm3
    por xmm2, xmm1
    # F0 and F4 require the analogous checks around 90.
    movdqu xmm1, [rip+.L90]
    pcmpgtb xmm1, xmm0
    psrldq xmm1, 1
    movdqu xmm4, [rip+.Lf0]
    pcmpeqb xmm4, xmm0
    pand xmm4, xmm1
    movdqu xmm3, [rip+.Lf4]
    pcmpeqb xmm3, xmm0
    pandn xmm1, xmm3
    por xmm4, xmm1
    por xmm4, xmm2
    pmovmskb ecx, xmm4
    # A lead in lane 15 always belongs to the next pass.
    test ecx, 0x7fff
    jnz .Lrest
    add rax, r9
    sub rdx, r9
    jmp .Lblock
.Lbias:  .fill 16, 1, 0x75
.Llimit: .fill 16, 1, 0x4c
.La0:    .fill 16, 1, 0xa0
.Le0:    .fill 16, 1, 0xe0
.Led:    .fill 16, 1, 0xed
.L90:    .fill 16, 1, 0x90
.Lf0:    .fill 16, 1, 0xf0
.Lf4:    .fill 16, 1, 0xf4
.Lrest:
