# LoomNPU

**A reproducible RISC-V scalar core and decoupled vector accelerator with NPU-style command-stream execution**

[![简体中文](https://img.shields.io/badge/lang-简体中文-red?style=flat-square)](README.zh-CN.md)

![ISA](https://img.shields.io/badge/ISA-RV32I%20subset%20%2B%20MUL-blue?style=flat-square)
![RTL](https://img.shields.io/badge/RTL-SystemVerilog-purple?style=flat-square)
![Simulation](https://img.shields.io/badge/simulation-Verilator%205.028-orange?style=flat-square)
![Verification](https://img.shields.io/badge/verification-cocotb%201.9.2-green?style=flat-square)
![Tests](https://img.shields.io/badge/tests-219%20passed-brightgreen?style=flat-square)
![Milestone](https://img.shields.io/badge/milestone-M3%20%2B%20tier%202%20complete-success?style=flat-square)

LoomNPU is a compact, cycle-accurate RTL implementation of a RISC-V scalar core and a decoupled vector accelerator. The project is organized as a sequence of independently verifiable milestones:

> **M0 single-cycle core → M1 five-stage pipeline → M2 decoupled vector backend → M3 command-stream execution → Tier 2 parameterized comparison**

Every milestone is backed by reproducible cocotb regression, exact-cycle assertions, waveform inspection, and measured documentation. The implementation emphasizes compact RTL and explicit microarchitectural mechanisms: instruction queues, scoreboards, reorder buffers, memory barriers, and hardware job controllers.

Tier 2 parameterizes the M2 RTL into scalar-only **m2s** and vector-enabled **m2** configurations, adds a shared single-cycle `MUL`, and measures a fair 16-element dot-product comparison on identical data and output addresses.

Tier 3 boots bare-metal C. `core_m3.sv` is parameterized into **s3** (16 KiB instruction / 64 KiB data Harvard layout, `AUIPC`/`JALR`/`MUL`/`BLTU`/`BGEU`, vectors and command stream enabled) and **s3s** (the same source with the vector backend and job controller stripped at elaboration), then runs a cross-compiled RV32IM probe straight out of reset.

The microarchitecture draws on the dispatch/execute separation and queue-based decoupling of the open-source [Google Coral NPU](https://github.com/google-coral/coralnpu). The command-stream design follows descriptor and job-submission patterns used by ARM Ethos-U and NVIDIA NVDLA.

## Core capabilities

- **RV32I subset scalar core** with a single-cycle baseline and two five-stage pipeline variants.
- **Shared RV32M `MUL`** in the m2s/m2 configurations, producing the low 32-bit product in one EX cycle.
- **Parameterized scalar/vector tiers** elaborated from the same `core_m2.sv` with `VECTOR_EN`.
- **Bare-metal C boot** on s3/s3s: separate instruction and data images from one ELF, startup code that builds the stack and clears `.bss`, real `MUL`, and data accesses far beyond the old 256-word boundary.
- **Hazard-correct pipeline** with full-stall and forwarding implementations, including branch flush and load-use handling.
- **128-bit vector backend** with four 32-bit lanes, four custom vector instructions, a 4-entry instruction queue, a 4-entry ROB, and scoreboard-based dependency tracking.
- **Decoupled execution** allowing independent scalar arithmetic to overlap with vector work while preserving memory ordering.
- **NPU-style command stream** using a six-word matvec descriptor, a `VSTART` instruction, and a hardware `J_FETCH → J_GEN → J_FLAG` controller.
- **Hardware-generated micro-operations** that reuse the existing vector queue, backend, scoreboard, ROB, and data memory.
- **Exact-cycle timing tests** with architectural state checks at `N−1` and `N` cycles.
- **Fair kernel-level cycle comparison** between m2s and m2 using identical dot-product data and a shared result location.
- **Detailed public evidence** covering instruction encoding, cycle models, measured traces, design boundaries, and reproduction commands.

## Project status

| Milestone | Implementation | Status | Verification |
| --- | --- | --- | --- |
| **M0** | Single-cycle RV32I subset core | Complete | 15/15 tests |
| **M1a** | Five-stage pipeline with full stalls | Complete | 22/22 tests |
| **M1b** | Five-stage pipeline with forwarding | Complete | 26/26 tests |
| **M2** | Decoupled vector backend | Complete | 46/46 tests |
| **m2s** | Scalar-only tier from `core_m2.sv` | Complete | 35/35 tests |
| **M3** | Descriptor-driven command-stream execution | Complete | 56/56 tests |
| **s3** | Bare-metal C boot from `core_m3.sv` (16 KiB / 64 KiB, extended scalar ISA) | Complete | 2/2 tests |
| **s3s** | Bare-metal boot with vectors and job controller stripped | Complete | 3/3 tests |

All eight configurations build and pass independently with no skips. The full regression contains **219 tests** (200 scalar/vector/command-stream tests plus 19 bare-metal tests); the bare-metal image loader additionally runs 283 standalone checks.

## Architecture

### Scalar frontend

M1 splits the single-cycle datapath into five stages. M1a resolves hazards by stalling, while M1b adds forwarding and reduces data stalls to the unavoidable load-use case.

```text
         ┌──────┐   ┌──────┐   ┌────────────┐   ┌──────┐   ┌──────┐
   pc ──▶│  IF  │──▶│  ID  │──▶│     EX     │──▶│ MEM  │──▶│  WB  │──▶ regs
         │Fetch │   │Decode│   │ALU / Branch│   │Memory│   │Write │
         └──────┘   └──┬───┘   └─────▲──────┘   └──────┘   └──────┘
                       │             │
                       │             └── EX/MEM→EX, MEM/WB→EX forwarding
                       └───────────────── hazards: M1a full stall / M1b load-use only
```

### Parameterized scalar and vector tiers

`rtl/core_m2.sv` exposes `VECTOR_EN` as an elaboration-time parameter. The default `VECTOR_EN=1` builds m2; `make CORE=m2s` passes `-GVECTOR_EN=0` and builds the scalar-only m2s tier. Both tiers share the same five-stage scalar frontend, forwarding, load-use interlock, branch handling, and `MUL`; only the vector backend is generated or removed.

All vector signal declarations remain at module scope for stable observation. Vector behavior is placed in the `g_vec` generate branch, while `g_novec` ties the six scalar/vector coupling signals to zero. The main scalar `always_ff` remains the only driver of the shared data-memory write port.

### Decoupled vector backend

M2 retains the M1b scalar frontend and adds a custom-vector decode path. Vector instructions enter an instruction queue and execute independently; results retire in order through a ROB before becoming visible in the vector register file.

```text
                         ID dispatch
                            │
                            ▼
                   ┌────────────────┐   lane 0..3    ┌──────────┐
          vregs ◀──│ ROB retire     │◀── 128bit ────│ Execute  │
            ▲      └────────────────┘                └─────▲────┘
            │             ▲                                  │
            └─ scoreboard ┘        instruction queue (4) ────┘
                                       ▲
                                       │ enqueue and release
                                     ID
```

The combined queue/ROB budget is four entries. RAW and WAW dependencies are tracked by the scoreboard, while bidirectional memory barriers preserve program order between scalar and vector accesses to the shared data memory.

### Command-stream controller

M3 adds a job controller without adding a separate computation datapath. Software writes a six-word matvec descriptor and issues `VSTART`; hardware then fetches the descriptor, generates vector micro-operations, waits for retirement, and sets the `done` flag.

```text
                         VSTART
                            │
                      ┌─────▼─────┐
       descriptor dmem ─▶│  J_FETCH  │  read six descriptor words
                      └─────┬─────┘
                            ▼
                      ┌──────────┐
                      │  J_GEN   │  emit VXOR / VLE / VMAC / VRED
                      └─────┬────┘
                            ▼
                 M2 instruction queue
                            │
                            ▼
                 M2 backend / ROB / dmem
                            │
                      ┌─────▼─────┐
                      │  J_FLAG   │  write done=1 after drain
                      └───────────┘
```

Each matvec row is lowered to the following micro-operation sequence:

```text
VXOR v3, v3, v3
for each 4-element chunk:
    VLE  v1, W[row, chunk]
    VLE  v2, x[chunk]
    VMAC v3, v1, v2
VRED v3 -> y[row]
```

`VRED` is an internal micro-operation with no ISA encoding. It reduces four 32-bit lanes with wraparound addition and writes one output word. The job uses `v1`–`v3` as scratch registers; `v0` and `v4`–`v7` remain untouched.

### Instruction and descriptor contracts

The m2s/m2 scalar subset contains 13 RV32I instructions—`ADD`, `SUB`, `AND`, `OR`, `XOR`, `SLT`, `ADDI`, `LUI`, `LW`, `SW`, `BEQ`, `BNE`, and `JAL`—plus RV32M `MUL`. `MUL` uses opcode `0110011`, `funct7=0000001`, and `funct3=000`; the result is the low 32 bits of `rs1 × rs2`, with wraparound and no flags. m0/m1/m3 remain on the 13-instruction RV32I subset.

The vector backend implements four custom-0 instructions:

| `funct3` | Instruction | Operation |
| --- | --- | --- |
| `000` | `VLE32 vd, imm(rs1)` | Load four contiguous 32-bit words into `vd[0..3]` |
| `001` | `VSE32 vs, imm(rs1)` | Store `vs[0..3]` to four contiguous 32-bit words |
| `010` | `VMAC vd, vs1, vs2` | `vd[i] += vs1[i] * vs2[i]` with 32-bit wraparound |
| `011` | `VXOR vd, vs1, vs2` | `vd[i] = vs1[i] ^ vs2[i]`; `VXOR vd,vd,vd` clears the register |

All four use custom-0 opcode `7'b0001011`. Lane 0 occupies the least-significant 32 bits, and `v0` is not hardwired to zero. Full field layouts are documented in the [M2 cycle observation](docs/m2-cycle-observation.md).

M3 descriptors contain six consecutive 32-bit words:

| Word | Field | Meaning |
| --- | --- | --- |
| 0 | `in_base` | Byte address of input `x` |
| 1 | `w_base` | Byte address of row-major weight matrix `W` |
| 2 | `out_base` | Byte address of output `y` |
| 3 | `K` | Elements per row; `K >= 4` and divisible by four |
| 4 | `R` | Row count; `R >= 1`, not necessarily divisible by four |
| 5 | `done` | Software writes 0; hardware writes 1 on completion |

Addresses are byte addresses and must be word-aligned. `R=0` is supported as an empty-job control case that completes without generating compute micro-operations.

`VSTART` uses custom-0 opcode `7'b0001011`, `funct3=100`, and an I-type layout with `rd=0`. The descriptor byte address is `D = rs1 + sign_extend(imm12)`. For a matvec job, the micro-operation count is `M = R × (2 + 3K/4)`; if `VSTART` issues at edge `E0`, the completion edge is `F = E0 + 7 + 6M`.

## Measured results

All numbers below come from Verilator simulation. Cycle counts use the same architectural completion criterion across configurations: the first cycle at which registers, vector registers, and data memory match the expected terminal state.

### Scalar pipeline comparison

The same `tb/hex/loop.hex` program is used across configurations:

| Configuration | Cycles | Tests | Observation |
| --- | ---: | ---: | --- |
| M0 single-cycle | **16** | 15 | One instruction per cycle |
| M1a full stall | **42** | 22 | 16 baseline + 4 fill + 14 pre-terminal stalls + 4×2 branch-flush cycles |
| M1b forwarding | **28** | 26 | 16 baseline + 4 fill + 4×2 branch-flush cycles; no data stalls |
| M2 decoupled backend | **28** | 46 | Identical scalar cycle behavior to M1b |
| m2s scalar-only tier | **28** | 35 | Same scalar cycle behavior as M1b and m2 |
| M3 command stream | **28** | 56 | Reuses the same scalar cycle assertions |

`loop.hex` contains 17 dynamic instructions. The 16-cycle figure is the architectural completion point after the last register write; the final non-writing `BNE` and entry into the self-loop complete at cycle 17. The M0 tests retain both measurements.

M1b removes **14 measured pre-terminal stall bubbles** relative to M1a. M1a's higher cycle count reflects pipeline fill and hazard stalls; pipelining's benefit is a shorter critical path, which Verilator does not measure as clock frequency.

### Decoupling evidence

- **M2 decoupling probe:** 16 cycles measured versus a 22-cycle serialized upper bound, absorbing 6 cycles of independent scalar work.
- **M3 job-level decoupling:** 136 cycles measured for a 4×4 matvec job with eight independent scalar `ADDI` instructions, versus a 144-cycle serialized upper bound.

These figures quantify overlap under the current scheduling policy. Frequency, power, and area are outside the simulation measurement scope.

### Bare-metal boot (tier 3)

A cross-compiled RV32IM probe runs straight out of reset on s3 and s3s. First cycle at which `result = 66` and `done_flag = 1` both hold: **N = 64** cycles (identical on both tiers). The `compute` function lives at `0x400` and writes `dmem` word 256 (`0x10400`); `low_word` at `0x10000` keeps `0x11223344` while the high word advances to `0x55667789`, which fails on any 8-bit address truncation.

| Tier | Program | Cycles | Note |
| --- | --- | ---: | --- |
| s3 | `tb/bare/probe.c` (RV32IM, 16 KiB / 64 KiB) | **64** | Real `MUL`, stack `SW/LW`, `auipc`+`jalr` call and return |
| s3s | same images, vectors + job controller stripped | **64** | Identical architectural state |
| s3s | custom-0 probe vs NOP twin | **12 / 12** | Equal cycles and identical data memory: custom-0 is a NOP here |

Image ranges, tool versions, and the white-list/reject fixtures are recorded in `DEVNOTES.md` and `docs/adr/0004-bare-metal-tiers.md`.

### Descriptor submission from C (tier 3)

`tb/bare/job_probe.c` does not get a pre-filled descriptor: C writes all six words itself, issues `VSTART`, polls the `done` word, clears it back to 0 in software, then rewrites the same descriptor for a second job with a different shape. Both jobs finish at **N = 2482** cycles on s3.

| Step | Observed in `dmem` | Meaning |
| --- | --- | --- |
| job A (`K=4, R=1`) | `out = 10`, `done: 0→1` | C-filled descriptor drives the job controller |
| software clear | `done: 1→0` | `done` is an ordinary data word, not a sticky hardware flag |
| job B (`K=260, R=2`) | `out = 25, 47`, `done: 0→1` | Second job lives entirely above the old 256-word boundary |

Job B's descriptor, inputs, two weight rows, and outputs all sit at word indices ≥300; its input starts at word 510, so the first 4-lane load straddles 511/512, and the row stride is the full `K=260`. Sentinels at every low-page alias position (510/512/769/1290 truncated to 8 bits) stay untouched. Reverting the row stride to the low 8 bits makes the second output `0` instead of `47`, so the assertion bites. The image auditor admits exactly one custom encoding — `VSTART`'s exact field pattern (`opcode 0x0B`, `funct3=100`, `rd=0`), any `rs1`/`imm` — and rejects everything else as a white-list violation.

Address, pointer, and count fields inside the vector/job datapath now widen with `DMEM_IDX_W` (see `docs/adr/0005-descriptor-submit-widths.md`), so the same RTL keeps m3's 8-bit baseline while s3 covers all 64 KiB.

### int8 dot and matrix-vector product (tier 3)

`tb/bare/int8ops.h` exposes one entry point: `int8_matvec(x, w, y, k, r)` computes an R-by-K int8 matrix product (`K=1` degenerates to a dot product) with int32 accumulation wrapping on overflow. Each tier links a different implementation of the same API:

- `tb/bare/int8ops_scalar.c` (s3s): scalar `mul` accumulation, row starts aligned to `kpad = (k+3)&~3`;
- `tb/bare/int8ops_vec.c` (s3): descriptor lives in `.bss`, cleared and filled by C, submitted with `vstart`, then the `done` word is polled; the backend does the arithmetic with `VLE32`, `VMAC`, `VXOR`, and `VRED`.

`tb/bare/ops_probe.c` covers three shapes and the results match a reference implementation element by element:

| Call | Inputs | Expected | Measured |
| --- | --- | ---: | ---: |
| `dot(x, w5, K=5)` | `x=[-128,127,-3,2,-1]`, `w5=[1,-1,-2,4,5]` | -246 | -246 |
| `mv(x, wmv, K=5, R=3)` | three weight rows | `[-246, 114, 134]` | match |
| `dot(x, w5, K=4)` | first four elements | -241 | -241 |

s3s finishes at **N = 370** cycles, s3 at **N = 384** (cap 4000). All three jobs are far smaller than a full 32 lane-chunk, so the vector tier's per-row fixed cost (one `VLE`, one `VMAC`, one `VRED`, one poll) does not amortize: on this small kernel the vector tier is **slightly slower**. Arithmetic speedups for tier 3 have to be read off the whole-model tickets (05/06), not these three calls.

The layout is pinned by `tb/bare/ops.ld` (word indices): `x` 64..71, `w5` 72..79, `dot_out` 80..82, `wmv` 88..111, `mv_out` 112..116, `dot4_out` 120..122, `app_done` at word 256, `app_pad` 257..258. Putting `app_done` above the old 256-word boundary means any 8-bit truncation turns the poll into a timeout. The loader does not copy these addresses by hand: it derives `dmem` indices from the `.json` symbol table, then checks sentinel words, the 259-word image length, and the instruction-histogram split (s3s has `mul` and no `vstart`, s3 the reverse).

To run this C, `core_m3` gained `andi`, `slli`, and `bge` under the `EXT_ISA` gate (array indexing and address scaling compile to them); m3's default tier keeps its decode and timing. The instruction white-list and the RTL decode are one table seen from two sides — see `docs/adr/0006-instruction-allowlist.md`. Their semantics are pinned separately, by hand-written assembly (`tb/bare/isa_probe.S`) that feeds edge values C will not generate: shift by 0 and 31, `INT32_MIN >= 0`, equal-implies-taken, and forwarded compare values into `bge`. Both tiers run that image and finish at **N = 54** with identical words 256..266.

### int8 convolution (tier 3)

`tb/bare/conv_probe.c` runs one small 2-D convolution on both tiers: a 3x4 input, a 2x3 kernel, single channel, stride 1, valid windows only. For every output position the C clears the reused `kpad`-word window buffer, copies that window in, and calls `int8_matvec(win, kern, &out[r*ow + c], kh*kw, 1)` — one dot per window, K = 6, no bias, no scaling, no activation, and no new hardware or descriptor shape. Weights keep their original order (cross-correlation, not flipped), and the output index uses the output row stride `ow` rather than the input width `iw`; the latter is the failure this probe exists to catch.

| Tier | `dot` implementation | Result `[[4,3],[20,4]]` | Cycles |
| --- | --- | --- | ---: |
| s3s | `int8ops_scalar.c` (mul) | match, word by word | **N = 804** |
| s3 | `int8ops_vec.c` (descriptor job) | match, word by word | **N = 814** |

Word layout (`tb/bare/conv.ld`): input 64..75, kernel 80..87 (6 values + 2 padding words), reused window buffer 88..95, output 100..105 with a sentinel on each side, `app_done` at word 256, `app_pad` 257..258. The window buffer is seeded with eight distinct sentinels in the image, so "clear it before each window" is observable: after the run it must hold exactly the last window plus a zeroed tail (`[-1,2,1,1,0,-2,0,0]`). Three mutations were each caught by a distinct assertion: output stride `iw` instead of `ow` (`dmem[103]`), dropping the clear (`dmem[94] = 0xC0DE0007`), and flipping the weights to a true convolution (`dmem[101] = 15`, wanted `4`).

### int8 MLP inference (tier 3)

`tb/bare/mlp_probe.c` runs the whole `784 -> 16 -> 10` inference path that ticket 06 will reuse, on both tiers, through the same C code. The first layer is one `int8_matvec` call with `R=16, K=784`; the second is one with `R=10, K=16`. There is no fixture-only branch: the parameters live in the image at the same addresses the exported model will use, and `mlp_forward` takes them as pointers.

Per-neuron quantization contract: `raw = sum(x*w)` (int32) -> `+bias` -> ReLU -> `>> shift[i]` (`shift` 0..31, from the image) -> saturate to 127 -> written to the hidden buffer. The hidden activation is written to dmem by the target code and then fed back in as the second layer's input pointer, so `dmem` shows the value the second layer actually consumed. The second layer adds its bias to the raw sums and takes `argmax`; ties keep the lowest class index and there is no softmax.

| Tier | Layer-1 matvec | Layer-2 matvec | Logits / class | Cycles |
| --- | --- | --- | --- | ---: |
| s3s | `int8ops_scalar.c` (mul) | `int8ops_scalar.c` | match, word by word | **N = 127991** |
| s3 | `int8ops_vec.c` (descriptor job) | `int8ops_vec.c` | match, word by word | **N = 58257** |

The directed fixture makes four numbers load-bearing: input first item 7 and last item 3; row 0 first weight -2, row 3 first weight 2 and last weight -1; layer-1 biases `8, 2, 120, 0` with `shift = 1` for those rows. That yields layer-1 raw sums `[-14, 7, 140, 11]`, biased `[-6, 9, 260, 11]`, activations `[0, 4, 127, 5]` and 12 zeros:
row 0 breaks if bias is added after ReLU (0 instead of -6), row 1 covers odd truncation, row 2 the 127 saturation, row 3 the long-row last item. Layer 2 gives class 2 and class 7 the same raw sum (131 and 127), so with biases 1 and 5 both logits are 132 and the class must be 2; re-running with class 7's bias at 6 makes only that logit 133 and the class must become 7 via the tie, not via a hard-coded index.

Result layout (`tb/bare/mlp.ld`, fixed for tickets 06 and 07): input 64..847, `w1` 1024..13567, `b1` 13568..13583, `shift` 13584..13599, `w2` 13600..13759, `b2` 13760..13769; results `pre` 848, `l1_raw` 852..867, `l1_biased` 868..883, `hidden` 884..899, `l2_raw` 900..909, `logits` 910..919, `class` 920, `post` 921..922, `app_done` 926 (last write), `app_pad` 927..928. Four mutations were each caught on both tiers: ties taking the last index (`dmem[920] = 7`), unsigned argmax (`dmem[920] = 0` because logit[0] = -1 is huge unsigned), bias before ReLU (`dmem[868] = 8`, wanted `-6`), and dropping the saturation (`dmem[886] = 130`, wanted `127`).

Ticket 05 needed three fixed-point instructions the core did not decode yet — `xori` (the branchless ReLU's `not`), `srai` and `sra` (the quantized right shift). They are added behind `EXT_ISA` like the ticket-03 ones and covered by the directed assembly fixture.

### Real MNIST model on both tiers (tier 3)

`tb/bare/mnist_export.py` trains a `784 -> 16 -> 10` ReLU MLP in numpy (seed 20261208, 12 epochs, batch 128, Adam, lr 0.001), quantizes it, and writes two committed artifacts: `tb/hex/mnist_model.json` (the whole model as arrays plus scales, shift, provenance and environment) and `tb/hex/mnist.dmem.hex` (the same parameters placed at the addresses `mlp_probe.c` already uses, image area zeroed). The dataset is deliberately not in the repo: `make -C tb/bare mnist MNIST_DIR=...` regenerates both files bit-for-bit, and the regression only reads them — it never downloads, trains or re-exports. A second export into a temp directory reproduces both md5s exactly (`mnist_model.json` `97ff62c5…`, `mnist.dmem.hex` `95801768…`).

Quantization: symmetric int8 per layer (`s1 = 0.004834512`, `s2 = 0.013150207`; round-to-nearest, clamp to -127..127, no -128), biases as int32 at the layer's input scale, hidden activations rescaled by `2^-12` (hidden scale 19.802). Target and host reference (`_golden_mnist` in `tb/test_s3.py`) implement the same integer formula. Nothing is left on the host: the pixels are loaded into dmem as int8 values, and the class index, post sentinel and done word are target writes, checked word by word together with all 16 hidden activations, both raw layers and the 10 logits, then 20 quiet cycles.

Accuracy is reported, not gated: float **95.43 %** and int8 **94.83 %** on the 10 000-image test set (host reference — this is not an RTL accuracy claim). Two held-out samples are registered before training in `tb/hex/mnist_samples.json` (t10k index 0, label 7, md5 `1081cd36…`; index 1, label 2, md5 `106efcb2…`); ticket 07 pins one of them.

| Tier | Samples (label -> predicted) | Cycles (sample 0 / sample 1) |
| --- | --- | ---: |
| s3s | 7 -> 7, 2 -> 2 | **N = 127991 / 127989** |
| s3 | 7 -> 7, 2 -> 2 | **N = 58257 / 58255** |

The test asserts the predicted class only as a recorded observation, not as a pass criterion: the pass criterion is that the target's every word equals the host golden (so a mis-prediction would still be reported truthfully). Sample 0's logits are `[487, -2842, 1241, 1851, -1342, 729, -2278, 2786, 970, 650]`.

This section exposed a loader bug worth naming: the dmem image used to end at the last non-zero word, so a parameter table whose final entries are zeros fell outside the image and kept whatever the previous test had left in dmem. `tb/bare/elf2img.py` now cuts at the end of the last loaded section instead (BSS and stack still stay out), which took the MLP images from 13 768 to 13 770 words.

### Parameterized-tier dot-product comparison

The same 16-element int32 dot-product kernel runs in m2s and m2 with identical input data and the same result address. Both produce **816** at `dmem[32]`.

| Tier | Program | Cycles | Dynamic instructions | IPC |
| --- | --- | ---: | ---: | ---: |
| m2s | `dot16_scalar.hex` | **182** | 134 | 0.736 |
| m2 | `dot16_vector.hex` | **92** | 43 | 0.467 |

The measured cycle-count ratio is **182 / 92 ≈ 1.98×**. It comes from fewer dynamic instructions and decoupled overlap, not lane parallelism: the vector backend processes one lane per cycle, so its VMAC throughput is the same 1 MAC/cycle as the scalar single-cycle `MUL`. The vector tier's lower IPC reflects four-lane instruction occupancy and scoreboard stalls; total kernel cycles are the comparison metric.

Full programs, exact `N−1`/`N` bracketing, cycle accounting, and reproduction commands are in the [tier-2 cycle comparison](docs/s2-cycle-comparison.md).

Full cycle tables, micro-operation issue edges, stall windows, and reproduction commands are available in:

- [M1 cycle comparison](docs/m1-cycle-comparison.md)
- [M2 cycle observation](docs/m2-cycle-observation.md)
- [M3 cycle observation](docs/m3-cycle-observation.md)
- [Tier-2 parameterized cycle comparison](docs/s2-cycle-comparison.md)

## Quick start

### Requirements

Verified environment:

- WSL2 Ubuntu 22.04 or a comparable Linux environment
- Verilator 5.028
- cocotb 1.9.2
- Python 3.10.12
- GNU Make
- C++ build tools and the Verilator development prerequisites

On Debian/Ubuntu, install the required packages:

```bash
sudo apt update
sudo apt install -y git make g++ perl python3 python3-dev python3-pip
sudo apt install -y autoconf flex bison help2man
python3 -m pip install cocotb==1.9.2
```

Install Verilator from source to reproduce the verified 5.028 build:

```bash
git clone --branch v5.028 --depth 1 https://github.com/verilator/verilator.git
cd verilator
autoconf
./configure --prefix=/usr/local
make -j"$(nproc)"
sudo make install
cd ..
```

The commands above are a setup recipe, not a promise that every distribution provides identical package names. Use an isolated Python environment if your system restricts package installation.

### Clone and simulate

```bash
git clone https://github.com/Caden-1224/LoomNPU.git
cd LoomNPU/tb
```

Run a complete configuration:

```bash
make CORE=m0     # 15 tests
make CORE=m1a    # 22 tests
make CORE=m1b    # 26 tests
make CORE=m2     # 46 tests
make CORE=m2s    # 35 tests
make CORE=m3     # 56 tests
make CORE=s3     # 4 bare-metal tests
make CORE=s3s    # 3 bare-metal tests (2 reused from s3 + custom-0 equivalence)
```

Run a focused test:

```bash
make CORE=m1b TESTCASE=test_loop_accumulate
make CORE=m2 TESTCASE=test_decouple_probe
make CORE=m2s TESTCASE=test_dot16_scalar
make CORE=m2  TESTCASE=test_dot16_vector
make CORE=m3 TESTCASE=test_job_decouple
make CORE=m3 TESTCASE=test_post_job_vec
make CORE=s3 TESTCASE=test_bare_boot
make CORE=s3 TESTCASE=test_job_reuse_descriptor
make CORE=s3s TESTCASE=test_custom0_is_nop
```

The bare-metal toolchain is separate from the simulator:

```bash
make -C tb/bare all     # cross-compile the probe and emit tb/hex/bare_probe.*.hex
make -C tb/bare check   # 283 loader checks: ELF facts, reject fixtures, image drift
```

Each configuration uses an isolated `sim_build/<core>` directory, preventing stale Verilator binaries from contaminating cross-configuration comparisons.

### Waveform inspection

The testbench enables VCD tracing. After a run, inspect `dump.vcd` to observe:

- pipeline `valid`, bubble, flush, and stall behavior;
- forwarding paths and load-use stalls;
- vector queue occupancy, scoreboard state, ROB retirement, and lane timing;
- M3 descriptor fetch, job FSM transitions, micro-operation generation, and `done` writeback.

## Repository layout

```text
rtl/
  core_top.sv             M0 single-cycle baseline
  core_m1.sv              M1 five-stage pipeline (FORWARD=0/1)
  core_m2.sv              M2 decoupled vector backend + VECTOR_EN tiers (m2/m2s)
  core_m3.sv              M3 command stream + s3/s3s bare-metal tiers (IMEM_IDX_W/DMEM_IDX_W/VECTOR_EN/EXT_ISA)
tb/
  Makefile                Configuration selection and isolated build directories
  common.py               Shared clock, reset, hex loading, and assertion helpers
  test_m0.py              15 single-cycle tests
  test_m1a.py             22 full-stall pipeline tests
  test_m1b.py             26 forwarding pipeline tests
  test_m2.py              46 decoupled vector backend tests
  test_m2s.py             35 scalar-only tier tests
  test_m3.py              56 command-stream tests
  test_s3.py              4 bare-metal boot + descriptor-submission tests
  test_s3s.py             3 scalar-only bare-metal tests (imports test_s3)
  bare/                   rv32im cross toolchain: probe.c, link.ld, elf2img.py, loader checks
  hex/                    hand-written programs plus the bare-metal images
                          (bare_probe.{imem,dmem}.hex, custom0_vstart / nop_twin)
docs/
  m1-cycle-comparison.md   Three-core cycle comparison and bubble accounting
  m2-cycle-observation.md  Vector timing, decoupling, and stall behavior
  m3-cycle-observation.md  Descriptor, job cycle model, and command-stream traces
  s2-cycle-comparison.md   Parameterized-tier dot-product cycles and speedup accounting
  adr/                     Architectural decision records
GLOSSARY.md                Canonical hardware and project terminology
```

## Verification methodology

- **Architectural observation seam:** tests observe top-level clocks, reset, `pc`, register files, and memory arrays.
- **No implementation-coupled assertions:** stall, bubble, flush, queue, and scoreboard behavior is inspected through waveforms rather than asserted as microarchitectural state.
- **Exact-cycle bracketing:** focused timing tests check that the terminal state is incomplete at `N−1` and complete at `N`.
- **Deterministic fixtures:** programs are hand-encoded with documented presets, expected state, and cycle derivation.
- **Reproducible evidence:** documented results come with simulation commands, cycle models, and fixture-level expected state.
- **Annotated RTL:** module and pipeline-stage comments explain the hardware rationale in Chinese while preserving standard English microarchitecture terms.

## Roadmap

The current M0–M3 and tier-2 scope is complete. Planned follow-up work includes:

1. **Bare-metal software stack** — C runtime, descriptor submission and completion handling, int8 kernel library, and end-to-end MNIST MLP deployment.
2. **Optional FPGA bring-up** — synthesis, timing closure, block RAM integration, and validation on a Tang Nano 20K board.

## Documentation

- [M1 cycle comparison](docs/m1-cycle-comparison.md)
- [M2 decoupled vector backend](docs/m2-cycle-observation.md)
- [M3 command-stream execution](docs/m3-cycle-observation.md)
- [Tier-2 parameterized cycle comparison](docs/s2-cycle-comparison.md)
- [Hex fixture guide](tb/hex/README.md)
- [Glossary](GLOSSARY.md)
- [Custom vector encoding decision](docs/adr/0001-custom-vector-encoding.md)
- [Command-stream architecture decision](docs/adr/0002-command-stream-execution.md)
- [Parameterized tiers and MUL baseline decision](docs/adr/0003-parameterized-tiers-mul-baseline.md)
- [Bare-metal tiers decision](docs/adr/0004-bare-metal-tiers.md)

## Scope and limitations

- m0/m1/m3 use a 13-instruction RV32I subset. m2s/m2 add only RV32M `MUL`; `MULH`, division, and remainder are not implemented.
- s3/s3s additionally implement `AUIPC`, `JALR`, `MUL`, `BLTU`, and `BGEU` (`EXT_ISA=1`); the RV32IM programs they boot are still limited to that audited white list. Shifts, `DIV`/`REM`, and `MULH` remain unimplemented.
- Interrupts, exceptions, and CSRs are not implemented.
- The vector extension is a compact custom encoding and is not RVV 1.0 compatible.
- The m2s/m2 comparison is a cycle-count ratio for one dot-product kernel, not a frequency, power, or area result.
- M3 jobs generate micro-operations in drain-serial order, favoring deterministic cycle behavior over overlap within a job.
- Completion is detected by polling `done`; with the current coarse memory barrier, the polling load is released only after job completion.
- Invalid `K`/`R` values do not raise traps. The 8-bit counters are a deliberate implementation boundary; m3 keeps 256-word memories, while s3/s3s widen them through elaboration parameters. The vector/job address fields are still 8-bit page offsets, so vector accesses on s3 stay within the first 256 data words until a later ticket widens them.
- Verilator results are cycle-accurate simulation data, not frequency, power, or area measurements.
- The repository does not yet include a `LICENSE` file. Confirm permission with the author before redistribution or reuse beyond applicable legal exceptions.

## References and attribution

- **Primary architectural reference:** [Google Coral NPU](https://github.com/google-coral/coralnpu), Apache-2.0 — dispatch/execute separation, instruction queue, scoreboard, ROB, and configuration-oriented organization.
- **Command-stream references:** ARM Ethos-U and NVIDIA NVDLA — descriptor submission and autonomous job execution concepts.
- **Driver study reference:** Rockchip RKNPU — real-world NPU job submission and driver organization.
