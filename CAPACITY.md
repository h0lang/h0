# Dense H0 programs

The compiler can link and report 98,304 source call sites, up from 8,192.
The usual workspace is tried first. Only a full call table triggers a fresh
pass with a larger table. The old frame is gone before the retry. Its
replacement includes another 256 slots for compiler-generated calls such
as the Linux entry stub. Error E135 reports exhaustion. Source and target
limits can be reached earlier. This limit counts call sites in the program,
not the number of active frames at run time.

The intermediate bootstrap bridge now supports 16,384 fixups, enough to
build the compiler from the frozen seeds. Run the rebuilt host for the
full capacity. No new seed is needed.

## Data layout and cost

The compiler records the physical table capacity at byte 108 and startup
count at byte 90. Each fixup uses eight bytes plus a two-byte caller tag
in the adjacent array. A zero tag identifies a compiler-generated edge.
Reachability flags follow the tags. The large pass reserves 9,728 fixed
bytes, up to 8,192 section slots of 48 bytes, 98,560 fixup and caller
pairs, 8,192 flags, and up to 1 MiB of normalized Tape. The normal layout
also fits the full 1 MiB source and the final section table together.

Linking builds a list of calls per caller. It marks roots, queues a section
once, then visits its outbound edges. The cost is linear in sections plus
calls, even for reverse dependency order or cycles. The queue holds 16-bit
ordinals. Each section head and next-edge index uses 32 bits. These arrays
need at most 443,392 bytes. Graph output is written in chunks of at most
64 KiB. It preserves occurrence order and the same final protocol marker
in worker mode.

## Reproduce the measurements

Build each checkout independently. The baseline is
`5e1295021ecd649556fff16913e3ce7626cbc5bc`. Run in the new tree.

```sh
python3 -B bench/agent_capacity.py --before ../old/build/h0-linux-x64 --after build/h0-linux-x64 --out capacity.json
```

Use the two `h0-windows-x64.exe` paths on Windows. The output path must be
new. Each CLI sample launches a process and includes stdin and stdout.
The driver warms both hosts once, alternates order and records five samples.
It compares both graphs byte for byte with the generator's edges. Only
compilation is timed for the build rows.

| Workload | Windows x64 | Linux x64 under WSL2 |
| --- | ---: | ---: |
| 8,192 sections and 98,064 distinct calls | E135 → 84.418 ms | E135 → 132.878 ms |
| 98,304 calls to one destination | E135 → 65.716 ms | E135 → 119.547 ms |
| Reverse chain of 8,192 sections | 165.152 → 31.393 ms | 220.654 → 79.007 ms |
| Two-section build | 8.846 → 9.506 ms | 41.224 → 39.687 ms |

The reverse chain links faster by 5.26× on Windows and 2.79× on Linux in
these runs. The two-section case includes launch noise. Both build rows
produced the same binary before and after on each host. For workloads
that exceeded the old limit, the comparison measures capacity only.
The [Windows](bench/results/capacity-windows.json) and
[Linux](bench/results/capacity-linux.json) records include compiler hashes,
source digests and individual samples.
