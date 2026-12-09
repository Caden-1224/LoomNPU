<div align="center">

# LoomNPU

**A compact, cycle-accurate RISC-V core with a decoupled vector backend — and a bare-metal C stack that runs a quantized MNIST model on it, measured cycle by cycle.**

![RTL](https://img.shields.io/badge/RTL-SystemVerilog-purple?style=flat-square)
![Simulation](https://img.shields.io/badge/simulation-Verilator%205.028-orange?style=flat-square)
![Verification](https://img.shields.io/badge/verification-cocotb%201.9.2-green?style=flat-square)
![Tests](https://img.shields.io/badge/tests-219%20passed-brightgreen?style=flat-square)
![Milestone](https://img.shields.io/badge/milestone-M3%20%2B%20tier%203%20complete-success?style=flat-square)

**English** · [简体中文](README.zh-CN.md)

</div>

---

## Table of contents

- [Overview](#overview)
- [Highlights](#highlights)
- [Architecture](#architecture)
- [Measured results](#measured-results)
- [Quick start](#quick-start)
- [Repository layout](#repository-layout)
- [Verification methodology](#verification-methodology)
- [Documentation](#documentation)
- [Scope and limitations](#scope-and-limitations)
- [Roadmap](#roadmap)
- [References](#references)

## Overview

LoomNPU is an educational but rigorously verified hardware/software stack built in five independently checkable milestones:

> **M0 single-cycle core → M1 five-stage pipeline → M2 decoupled vector backend → M3 command-stream execution → tier 2 parameterized comparison → tier 3 bare-metal software stack**

The scalar front end and the dispatch/execute separation follow the open-source [Google Coral NPU](https://github.com/google-coral/coralnpu) (Apache-2.0): decoded vector instructions enter a small instruction queue, are tracked by a scoreboard, and retire in order through a reorder buffer (ROB). LoomNPU keeps that **organization** and deliberately stops there — no out-of-order reservation stations, no matrix engine, no RVV compatibility, and a custom four-lane encoding instead. The descriptor-driven job stream is shaped after ARM Ethos-U and NVIDIA NVDLA, not Coral.

**Why “NPU”?** Only the interface is: a six-word descriptor, `VSTART`, hardware job generation and a `done` write-back. The datapath is not an Ethos-U-class device — four lanes, no DMA engine, no on-chip SRAM hierarchy, no multi-core. Read every number below as a teaching-scale accelerator measured in Verilator cycles.

Everything here is measured, not estimated: each milestone ships exact-cycle assertions, an architecture-state comparison against a host golden, waveform-inspected stall/flush/retire behavior, and a public document with reproduction commands. Numbers in this README come from real Verilator runs; the version of record is in the per-topic documents and `DEVNOTES.md`.

**At a glance:** 4 RTL files, 8 build configurations, 219 tests (plus 283 bare-metal image-loader checks), 0 build warnings, and one end-to-end `784 → 16 → 10` quantized MNIST MLP running out of reset on a 64 KiB-data core.

## Highlights

- **RV32I subset scalar core** with a single-cycle baseline and two five-stage pipeline variants (full-stall and forwarding).
- **Hazard-correct pipeline** — branch flush, load-use interlock, forwarding from EX/MEM and MEM/WB.
- **128-bit vector backend** — four 32-bit lanes, four custom vector instructions, a 4-entry instruction queue, a 4-entry ROB, and scoreboard-based dependency tracking.
- **Decoupled execution** — independent scalar arithmetic runs while the vector unit is busy; bidirectional barriers preserve program order on the shared data memory.
- **NPU-style command stream** — software writes a six-word matvec descriptor and issues `VSTART`; a hardware `J_FETCH → J_GEN → J_FLAG` controller fetches it, generates vector micro-operations, waits for retirement and raises `done`.
- **Bare-metal C boot** — from one ELF to separate instruction/data images, startup code clears `.bss` and builds the stack; real `MUL`, `AUIPC`, `JALR`, `BLTU`, `BGEU`, shifts and bitwise ops are decoded behind an audited `EXT_ISA` gate.
- **int8 kernel library** — one `int8_matvec(x, w, y, k, r)` API, linked twice: a scalar `mul` implementation and a descriptor-driven vector implementation. Convolution and a quantized MLP are built on top of it, with no fixture-only branches.
- **End-to-end quantized MNIST** — a numpy-trained MLP exported as data (not code), deployed on both tiers, checked word by word against a host golden, and cycle-measured on a fixed, pre-registered sample.
- **Exact-cycle evidence** — every timing claim is bracketed by `N−1` incomplete / `N` complete assertions plus a quiet-cycle check.

## Architecture

```mermaid
flowchart LR
    PC([pc]) --> IF[IF<br/>Fetch] --> ID[ID<br/>Decode] --> EX[EX<br/>ALU / Branch] --> MEM[MEM<br/>Memory] --> WB[WB<br/>Write-back] --> RF[(regs)]
    ID -. dispatch .-> IQ[/instruction queue<br/>4 entries/]
    IQ --> SC{scoreboard}
    SC --> VB[vector backend<br/>4 x 32-bit lanes]
    IQ --> ROB[ROB<br/>4 entries, in-order retire]
    ROB --> VR[(vregs)]
    VB --> VR
    MEM <--> DM[(data memory)]
    VB --> DM
    VSTART -. job dispatch .-> JC[job controller<br/>J_FETCH / J_GEN / J_FLAG]
    JC --> IQ
```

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

All vector signal declarations remain at module scope for stable observation. Vector behavior is placed in the `g_vec` generate branch, while `g_novec` ties the scalar/vector coupling signals to zero. The main scalar `always_ff` remains the only driver of the shared data-memory write port.

### Decoupled vector backend

Vector instructions enter an instruction queue and execute independently; results retire in order through a ROB before becoming visible in the vector register file. RAW and WAW dependencies are tracked by the scoreboard, while bidirectional memory barriers preserve program order between scalar and vector accesses to the shared data memory.

| `funct3` | Instruction | Operation |
| --- | --- | --- |
| `000` | `VLE32 vd, imm(rs1)` | Load four contiguous 32-bit words into `vd[0..3]` |
| `001` | `VSE32 vs, imm(rs1)` | Store `vs[0..3]` to four contiguous 32-bit words |
| `010` | `VMAC vd, vs1, vs2` | `vd[i] += vs1[i] * vs2[i]` with 32-bit wraparound |
| `011` | `VXOR vd, vs1, vs2` | `vd[i] = vs1[i] ^ vs2[i]`; `VXOR vd,vd,vd` clears the register |

All four use custom-0 opcode `7'b0001011`. Lane 0 occupies the least-significant 32 bits, and `v0` is not hardwired to zero.

### Command-stream controller

M3 adds a job controller without adding a separate computation datapath. Each matvec row is lowered to a micro-operation sequence that reuses the existing vector queue, backend, scoreboard, ROB and data memory:

```text
VXOR v3, v3, v3
for each 4-element chunk:
    VLE  v1, W[row, chunk]
    VLE  v2, x[chunk]
    VMAC v3, v1, v2
VRED v3 -> y[row]
```

`VRED` is an internal micro-operation with no ISA encoding: it reduces four 32-bit lanes with wraparound addition and writes one output word. The job uses `v1`–`v3` as scratch registers; `v0` and `v4`–`v7` remain untouched.

A descriptor is six consecutive 32-bit words:

| Word | Field | Meaning |
| --- | --- | --- |
| 0 | `in_base` | Byte address of input `x` |
| 1 | `w_base` | Byte address of row-major weight matrix `W` |
| 2 | `out_base` | Byte address of output `y` |
| 3 | `K` | Elements per row; `K >= 4` and divisible by four |
| 4 | `R` | Row count; `R >= 1`, not necessarily divisible by four |
| 5 | `done` | Software writes 0; hardware writes 1 on completion |

`VSTART` uses custom-0 opcode `7'b0001011`, `funct3=100`, and an I-type layout with `rd=0`. The descriptor byte address is `D = rs1 + sign_extend(imm12)`. For a matvec job, the micro-operation count is `M = R × (2 + 3K/4)`; if `VSTART` issues at edge `E0`, the micro-operation `k` completes at `E0 + 13 + 4k` and the completion edge is `F = E0 + 9 + 4M` (one op in flight, 4 lane cycles each). `R=0` is supported as an empty-job control case with `F = E0 + 7`.

## Measured results

All numbers come from Verilator simulation. Cycle counts use one architectural completion criterion across configurations: the first cycle at which registers, vector registers and data memory match the expected terminal state.

### Project status

| Milestone | Implementation | Status | Verification |
| --- | --- | --- | --- |
| **M0** | Single-cycle RV32I subset core | Complete | 15/15 tests |
| **M1a** | Five-stage pipeline with full stalls | Complete | 22/22 tests |
| **M1b** | Five-stage pipeline with forwarding | Complete | 26/26 tests |
| **M2** | Decoupled vector backend | Complete | 46/46 tests |
| **m2s** | Scalar-only tier from `core_m2.sv` | Complete | 35/35 tests |
| **M3** | Descriptor-driven command-stream execution | Complete | 56/56 tests |
| **s3** | Bare-metal C boot (16 KiB / 64 KiB, extended scalar ISA) | Complete | 10/10 tests |
| **s3s** | Bare-metal boot with vectors and job controller stripped | Complete | 9/9 tests |

All eight configurations build and pass independently with no skips: **219 tests** (200 scalar/vector/command-stream + 19 bare-metal) and **283** standalone image-loader checks, with zero build warnings.

### Scalar pipeline

The same `tb/hex/loop.hex` program (17 dynamic instructions) runs across configurations:

| Configuration | Cycles | Observation |
| --- | ---: | --- |
| M0 single-cycle | **16** | One instruction per cycle |
| M1a full stall | **42** | 16 baseline + 4 fill + 14 pre-terminal stalls + branch flushes |
| M1b forwarding | **28** | 16 baseline + 4 fill + branch flushes; no data stalls |
| M2 / m2s / M3 | **28** | Identical scalar cycle behavior |

M1b removes 14 measured pre-terminal stall bubbles relative to M1a.

### Decoupling

- **M2 probe:** 16 cycles measured versus a 22-cycle serialized upper bound, absorbing 6 cycles of independent scalar work.
- **M3 job-level probe:** 98 cycles for a 4×4 matvec job with eight independent scalar `ADDI`s, versus a 106-cycle serialized upper bound.

### Tier 2 — 16-element dot product (m2s vs m2)

Identical data, identical result address; both write **816** to `dmem[32]`.

| Tier | Program | Cycles | Dynamic instructions | IPC |
| --- | --- | ---: | ---: | ---: |
| m2s | `dot16_scalar.hex` | **182** | 134 | 0.736 |
| m2 | `dot16_vector.hex` | **92** | 43 | 0.467 |

Cycle-count ratio **182 / 92 ≈ 1.98×**, from fewer dynamic instructions and decoupled overlap — not lane parallelism (the backend retires one lane per cycle). See the [tier-2 comparison](docs/s2-cycle-comparison.md).

### Tier 3 — bare-metal stack

| Capability | s3s | s3 | Evidence |
| --- | ---: | ---: | --- |
| Boot + `MUL` + stack + `auipc`/`jalr` | 64 cycles | 64 cycles | Word 256 above the old 256-word boundary |
| C submits and reuses descriptors | — | 1 688 cycles | Software clears `done`, second job at word ≥300 |
| int8 dot + matvec, 3 shapes | 370 | 316 | Results match a reference element by element |
| int8 2-D convolution (3×4 × 2×3) | 804 | 758 | Output `[[4,3],[20,4]]`, window buffer audited |
| Quantized MLP `784 → 16 → 10` | 127 991 | **4 009** | Logits and class match, word by word |

### Model-level cycles on one fixed sample

One pre-registered sample (t10k index 0, label 7, pixels md5 `1081cd36…`) runs the full model on both tiers. The window starts at the first rising edge after reset and ends at the first edge where the result and the application's `done` word are both in place — startup, both matvec layers, submit/poll and write-back, but no host loading. `run_until` returns `(N, snapshot at N−1)`; tests assert the condition is false at `N−1`, true at `N`, and unchanged 20 cycles later.

| Tier | Cycles | Ratio | Absolute throughput |
| --- | ---: | ---: | ---: |
| s3s | **127 991** | 1× | 0.10 MAC/cycle |
| s3 | **4 009** | **31.93×** | **3.17 MAC/cycle** |

With `784×16 + 16×10 = 12 704` effective MACs, the command-stream tier reaches `12 704 / 4 009` = **3.17 MAC/cycle**. The model-level utilization is `12 704 / (4 009 × 4 lanes)` = **79.2 %**: after [ADR-0011](docs/adr/0011-four-lane-parallel.md) the backend executes all four lanes in one cycle, so the denominator is cycles × lanes rather than one MAC per cycle. Older 71.92 % / 87.7 % / 66.1 % figures were measured under earlier micro-op compositions and are kept only as history.

Why not 100 %: the window mixes MAC cycles with everything else. A `VLDMAC` is one cycle for four MACs (3 176 of them = 3 176 cycles) and reads both the x block and the weight row in that same cycle, so no separate load cycles remain; 26 `VXOR` + 26 `VRED` cost 52 cycles and startup, submit and polling cost about 781 more: `3 176 / 4 009` = 79.2 %. The remaining headroom is almost entirely fixed per-job overhead: `12 704 / (4 × (3 176 + 781)) ≈ 80.3 %` is the cap if reductions were free. Fixed artifact ids, quantization, word layout and reproduction commands are in the [tier-3 model cycles](docs/s3-model-cycles.md) page.

## Quick start

### Requirements

Verified environment: WSL2 Ubuntu 22.04, Verilator **5.028**, cocotb **1.9.2**, Python **3.10.12**, GNU Make, and the Verilator build prerequisites.

```bash
sudo apt update
sudo apt install -y git make g++ perl python3 python3-dev python3-pip autoconf flex bison help2man
python3 -m pip install cocotb==1.9.2
```

Install Verilator 5.028 from source to reproduce the verified build:

```bash
git clone --branch v5.028 --depth 1 https://github.com/verilator/verilator.git
cd verilator && autoconf && ./configure --prefix=/usr/local
make -j"$(nproc)" && sudo make install
```

### Run the regression

```bash
git clone https://github.com/Caden-1224/LoomNPU.git
cd LoomNPU/tb

make CORE=m0     # 15 tests
make CORE=m1a    # 22 tests
make CORE=m1b    # 26 tests
make CORE=m2     # 46 tests
make CORE=m2s    # 35 tests
make CORE=m3     # 56 tests
make CORE=s3     # 10 bare-metal tests
make CORE=s3s    # 9 bare-metal tests
```

Each configuration builds in its own `sim_build/<core>` directory, so a parameter change can never silently reuse a stale binary. A focused run:

```bash
make CORE=m2  TESTCASE=test_dot16_vector
make CORE=s3  TESTCASE=test_mnist_mlp_vector
make CORE=s3s TESTCASE=test_mnist_mlp_scalar
```

### Cross toolchain and bare-metal images

The bare-metal images need the RISC-V toolchain (`riscv64-linux-gnu-gcc` 11.4.0 was verified):

```bash
make -C tb/bare all      # rebuild probe/ops/conv/mlp images in tb/hex
make -C tb/bare check    # 283 loader checks: ELF facts, reject fixtures, image drift
```

The model artifacts (`tb/hex/mnist_model.json`, `tb/hex/mnist.dmem.hex`) are committed; regenerating them takes the MNIST dataset and is bit-for-bit reproducible with `make -C tb/bare mnist MNIST_DIR=...`. Daily regression never downloads, trains or re-exports.

### Waveforms

The testbench enables VCD tracing. After a run, `dump.vcd` shows pipeline valid/bubble/flush/stall behavior, forwarding paths, vector queue occupancy, scoreboard/ROB state, and M3 descriptor fetch / job FSM / micro-operation / `done` writeback edges.

## Repository layout

```text
rtl/
  core_top.sv             M0 single-cycle baseline
  core_m1.sv              M1 five-stage pipeline (FORWARD=0/1)
  core_m2.sv              M2 decoupled vector backend + VECTOR_EN tiers (m2/m2s)
  core_m3.sv              M3 command stream + s3/s3s tiers (IMEM_IDX_W/DMEM_IDX_W/VECTOR_EN/EXT_ISA)
tb/
  Makefile                Configuration selection and isolated build directories
  common.py               Shared clock, reset, hex loading, and assertion helpers
  test_m0.py              15 single-cycle tests
  test_m1a.py             22 full-stall pipeline tests
  test_m1b.py             26 forwarding pipeline tests
  test_m2.py              46 decoupled vector backend tests
  test_m2s.py             35 scalar-only tier tests
  test_m3.py              56 command-stream tests
  test_s3.py              10 bare-metal boot, descriptor, kernel and model tests
  test_s3s.py             9 scalar-only bare-metal tests (imports test_s3)
  bare/                   riscv64 toolchain: C kernels, linkers, elf2img.py, loader checks
  hex/                    hand-written programs plus the bare-metal and MNIST images
docs/
  m1-cycle-comparison.md  Three-core cycle comparison and bubble accounting
  m2-cycle-observation.md Vector timing, decoupling, and stall behavior
  m3-cycle-observation.md Descriptor, job cycle model, and command-stream traces
  s2-cycle-comparison.md  Parameterized-tier dot-product cycles and speedup accounting
  s3-model-cycles.md      Model-level cycles on a fixed MNIST sample (tier 3)
  adr/                    Architectural decision records
GLOSSARY.md               Canonical hardware and project terminology
```

## Verification methodology

- **Architectural observation seam:** tests observe top-level clocks, reset, `pc`, register files and memory arrays — never internal pipeline registers as pass criteria.
- **Exact-cycle bracketing:** focused timing tests check that the terminal state is incomplete at `N−1` and complete at `N`, then confirm it stays stable.
- **Host golden:** every C-level workload is recomputed in Python with the same integer formula and compared word by word, so a wrong prediction fails loudly instead of being asserted away.
- **Deterministic fixtures:** programs are hand-encoded with documented presets, expected state and cycle derivation; mutations are used to prove the assertions bite.
- **Reproducible evidence:** every documented number comes with the simulation command, cycle model and fixture-level expected state.
- **Annotated RTL:** module and stage comments explain the hardware rationale.

## Documentation

| Document | Contents |
| --- | --- |
| [M1 cycle comparison](docs/m1-cycle-comparison.md) | Single-cycle vs full-stall vs forwarding, bubble accounting |
| [M2 cycle observation](docs/m2-cycle-observation.md) | Vector encoding, timing, decoupling and stall behavior |
| [M3 cycle observation](docs/m3-cycle-observation.md) | Descriptor, job cycle model, command-stream traces |
| [Tier-2 comparison](docs/s2-cycle-comparison.md) | Parameterized m2s/m2 dot-product cycles and speedup accounting |
| [Tier-3 model cycles](docs/s3-model-cycles.md) | Model-level cycles on a fixed MNIST sample |
| [Hex fixture guide](tb/hex/README.md) | Fixture conventions, presets and expected state |
| [Glossary](GLOSSARY.md) | Hardware and project terminology |
| [ADR-0001](docs/adr/0001-custom-vector-encoding.md) | Custom vector encoding |
| [ADR-0002](docs/adr/0002-command-stream-execution.md) | Command-stream execution |
| [ADR-0003](docs/adr/0003-parameterized-tiers-mul-baseline.md) | Parameterized tiers and MUL baseline |
| [ADR-0004](docs/adr/0004-bare-metal-tiers.md) | Bare-metal tiers |
| [ADR-0005](docs/adr/0005-descriptor-submit-widths.md) | Descriptor submission widths |
| [ADR-0006](docs/adr/0006-instruction-allowlist.md) | Instruction allow-list |
| [ADR-0007](docs/adr/0007-mnist-export-and-image-loading.md) | MNIST export and image loading |
| [ADR-0008](docs/adr/0008-pipelined-job-emission.md) | Back-to-back job micro-operation emission |
| [ADR-0009](docs/adr/0009-wide-load-shared-x.md) | Wide vector load and shared x |
| [ADR-0010](docs/adr/0010-fold-weight-load-into-mac.md) | Fold weight load into MAC |
| [ADR-0011](docs/adr/0011-four-lane-parallel.md) | Four-lane parallel execution and the utilization metric |
| [ADR-0012](docs/adr/0012-fold-x-load-into-vldmac.md) | Fold the x load into `VLDMAC` |

## Scope and limitations

- m0/m1/m3 use a 13-instruction RV32I subset. m2s/m2 add only RV32M `MUL`; `MULH`, division and remainder are not implemented.
- s3/s3s add `AUIPC`, `JALR`, `MUL`, `BLTU`, `BGEU`, shifts and bitwise ops (`EXT_ISA=1`); the RV32IM programs they boot remain limited to that audited allow-list.
- Interrupts, exceptions and CSRs are not implemented.
- The vector extension is a compact custom encoding and is not RVV 1.0 compatible.
- The m2s/m2 number is a cycle-count ratio for one kernel, not a frequency, power or area result.
- M3 jobs emit micro-operations back to back with exactly one op in flight; the 4-cycle lane serialization is per op, and the job still waits for each op to complete before retiring it.
- Completion is polled through `done`; with the current coarse memory barrier, the polling load is released only after job completion.
- Invalid `K`/`R` values do not raise traps. Memories and every job address/pointer/count field widen with the elaboration parameters (`docs/adr/0005-descriptor-submit-widths.md`), so s3/s3s cover all 64 KiB of data memory.
- Verilator results are cycle-accurate simulation data, not silicon measurements.
- The repository does not yet include a `LICENSE` file. Confirm permission with the author before redistribution beyond applicable legal exceptions.

## Roadmap

M0–M3, tier 2 and the tier-3 bare-metal stack are complete. Remaining ideas:

- **Optional FPGA bring-up** — synthesis, timing closure, block RAM integration, validation on a Tang Nano 20K.

## References

- **Primary architectural reference:** [Google Coral NPU](https://github.com/google-coral/coralnpu), Apache-2.0 — scalar front end, command/uop queue, dispatch–execute separation, scoreboard and in-order ROB. The borrowing stops at the organization: the datapath (wide load, fused `VLDMAC`, four-lane parallel MAC) and the descriptor job stream are this project's own or Ethos-U/NVDLA-shaped.
- **Command-stream references:** ARM Ethos-U and NVIDIA NVDLA — descriptor submission and autonomous job execution.
- **Driver study reference:** Rockchip RKNPU — NPU job submission and driver organization.
