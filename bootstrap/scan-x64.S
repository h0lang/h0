# Position-independent leaf for a checked prefix scan. GNU as --64.
# R10 points to the H0 argument frame (bytes ptr, len, start). Return RAX.
# Uses only volatile registers under both x64 ABIs. No reads beyond len.
# The compiler copies .text and fills the last 100 bytes for this predicate.
.intel_syntax noprefix
.text
    mov r8, [r10]
    mov r9, [r10+8]
    mov rax, [r10+16]
    cmp rax, r9
    jae .Ldone
    mov r11, r9
    sub r11, rax
    cmp r11, 16
    jb .Ltail
    movdqu xmm1, [rip+.Lbias]
    movdqu xmm2, [rip+.Llimit]
    movdqu xmm3, [rip+.Lfirst]
    movdqu xmm4, [rip+.Lsecond]
    mov r10d, [rip+.Lflip]
    lea r11, [r9-16]
.Lloop:
    movdqu xmm0, [r8+rax]
    movdqa xmm5, xmm0
    pcmpeqb xmm5, xmm3
    pcmpeqb xmm0, xmm4
    por xmm5, xmm0
    # A circular range [lo, lo+n) becomes the top n signed bytes
    # after subtracting (lo+n+128) modulo 256 from each lane.
    movdqu xmm0, [r8+rax]
    psubb xmm0, xmm1
    pcmpgtb xmm0, xmm2
    por xmm5, xmm0
    pmovmskb edx, xmm5
    xor edx, r10d
    jnz .Lhit
    add rax, 16
    cmp rax, r11
    jbe .Lloop
    cmp rax, r9
    je .Ldone
.Ltail:
    movzx ecx, byte ptr [r8+rax]
    bt qword ptr [rip+.Lmask], rcx
    jc .Ldone
    inc rax
    cmp rax, r9
    jb .Ltail
.Ldone:
    ret
.Lhit:
    bsf edx, edx
    add rax, rdx
    ret
.Lbias:   .zero 16
.Llimit:  .zero 16
.Lfirst:  .zero 16
.Lsecond: .zero 16
.Lflip:   .zero 4
.Lmask:   .zero 32
