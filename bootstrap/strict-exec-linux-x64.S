/* Static Linux x64 ELF-only launcher; no shell interpretation on exec failure.
 * Rebuild using GNU binutils (output files may be in any existing directory):
 *   as --64 -o strict-exec.o bootstrap/strict-exec-linux-x64.S
 *   objcopy -O binary -j .text strict-exec.o bootstrap/seed/h0-exec-linux-x64
 * The complete ELF is in .text, without linker-generated metadata.
 */
.section .text
.equ image_base, 0x400000
image:
    .byte 0x7f, 0x45, 0x4c, 0x46, 2, 1, 1, 0
    .zero 8
    .short 2, 62
    .long 1
    .quad image_base + entry - image
    .quad 64, 0
    .long 0
    .short 64, 56, 2, 0, 0, 0
    .long 1, 5
    .quad 0, image_base, image_base
    .quad image_end - image, image_end - image, 4096
    .long 0x6474e551, 6 /* PT_GNU_STACK: read/write, not executable. */
    .quad 0, 0, 0, 0, 0, 16
entry:
    cmpq $2, (%rsp)
    jb usage
    movq 16(%rsp), %r12
    leaq 16(%rsp), %r13
    movq (%rsp), %rax
    leaq 16(%rsp,%rax,8), %r14
    subq $16, %rsp
    movq %r12, %rdi
    movl $0xa0000, %esi /* O_RDONLY | O_NOFOLLOW | O_CLOEXEC. */
    xorl %edx, %edx
    movl $2, %eax /* open */
    syscall
    testq %rax, %rax
    js failure
    movq %rax, %r15
    movq %r15, %rdi
    movq %rsp, %rsi
    movl $8, %edx
    xorl %eax, %eax /* read */
    syscall
    cmpq $8, %rax
    jne close_failure
    cmpl $0x464c457f, (%rsp)
    jne close_failure
    cmpw $0x0102, 4(%rsp) /* 64-bit, little-endian ELF. */
    jne close_failure
    cmpb $1, 6(%rsp)
    jne close_failure
    movq %r15, %rdi
    leaq empty_path(%rip), %rsi
    movq %r13, %rdx
    movq %r14, %r10
    movl $0x1000, %r8d /* AT_EMPTY_PATH: execute the checked file descriptor. */
    movl $322, %eax /* execveat; requires Linux 3.19+. */
    syscall
close_failure:
    movq %r15, %rdi
    movl $3, %eax /* close */
    syscall
failure:
    movl $126, %edi
    jmp finish
usage:
    movl $125, %edi
finish:
    movl $60, %eax
    syscall
empty_path:
    .byte 0
image_end:
