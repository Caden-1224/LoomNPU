<div align="center">

# LoomNPU

**一个紧凑、周期精确的 RISC-V 标量核与解耦向量加速器，以及让它跑起量化 MNIST 的裸机 C 软件栈——每一个周期都有实测依据。**

![RTL](https://img.shields.io/badge/RTL-SystemVerilog-purple?style=flat-square)
![仿真](https://img.shields.io/badge/simulation-Verilator%205.028-orange?style=flat-square)
![验证](https://img.shields.io/badge/verification-cocotb%201.9.2-green?style=flat-square)
![测试](https://img.shields.io/badge/tests-219%20passed-brightgreen?style=flat-square)
![里程碑](https://img.shields.io/badge/milestone-M3%20%2B%20档位三%20complete-success?style=flat-square)

[English](README.md) · **简体中文**

</div>

---

## 目录

- [项目速览](#项目速览)
- [亮点](#亮点)
- [体系结构](#体系结构)
- [实测结果](#实测结果)
- [快速开始](#快速开始)
- [仓库结构](#仓库结构)
- [验证方法](#验证方法)
- [文档](#文档)
- [范围与限制](#范围与限制)
- [路线图](#路线图)
- [参考](#参考)

## 项目速览

LoomNPU 是一个边做边学、但验证从严的软硬件栈，按五个可独立检查的里程碑推进：

> **M0 单周期核 → M1 五级流水线 → M2 解耦向量后端 → M3 命令流执行 → 档位二 参数化对比 → 档位三 裸机软件栈**

标量前端与「发射 / 执行分离」借鉴开源 [Google Coral NPU](https://github.com/google-coral/coralnpu)（Apache-2.0）：解码后的向量指令进入一个小指令队列，由 scoreboard 追踪依赖，经 ROB 按序退休。LoomNPU 只保留这层**组织**——没有乱序保留站、没有矩阵引擎、不兼容 RVV，向量编码是自定义的四 lane 格式；描述符驱动的 job 流参考的是 ARM Ethos-U 与 NVIDIA NVDLA，不是 Coral。

**为什么叫「NPU」？** 只有接口是：六字描述符、`VSTART`、硬件自主生成 job、`done` 写回。数据通路并不是 Ethos-U 那一级的器件——四 lane、无 DMA 引擎、无片上 SRAM 层级、无多核。下面的每个数字都请当作教学规模加速器在 Verilator 里跑出的周期数。

这里的每个数字都是实测，不是估算：每个里程碑都带精确周期断言、与宿主 golden 的架构状态逐字对拍、用波形核对的停顿 / 冲刷 / 退休行为，以及一份写明复现命令的公开文档。README 中的数字来自真实 Verilator 运行，长期记录在专题文档与 `DEVNOTES.md` 里。

**一句话规模：** 4 个 RTL 文件、8 种构建配置、219 项测试（另有 283 项裸机镜像装载检查）、0 条构建警告，以及一个 `784 → 16 → 10` 量化 MNIST MLP 从复位直接跑在 64 KiB 数据的核上。

## 亮点

- **RV32I 子集标量核**：单周期基线 + 两种五级流水线（全停顿、forwarding）。
- **冒险处理正确**：分支冲刷、load-use 互锁、EX/MEM 与 MEM/WB 前递。
- **128-bit 向量后端**：4 个 32-bit lane、4 条自定义向量指令、4 项指令队列、4 项 ROB、基于 scoreboard 的依赖跟踪。
- **解耦执行**：向量忙碌时标量可独立推进；双向内存屏障保证共享数据存储上的程序顺序。
- **NPU 式命令流**：软件写 6 字 matvec 描述符并 `VSTART`，硬件 `J_FETCH → J_GEN → J_FLAG` 自主取描述符、生成向量微操作、等待退休并置 `done`。
- **裸机 C 启动**：从一个 ELF 拆出指令 / 数据两份映像，启动代码清 `.bss`、建栈；`MUL`、`AUIPC`、`JALR`、`BLTU`、`BGEU`、移位与位运算在受审计的 `EXT_ISA` 门控后补齐。
- **int8 算子库**：统一的 `int8_matvec(x, w, y, k, r)`，同一 API 链接两份实现——标量 `mul` 与描述符驱动的向量实现；卷积与量化 MLP 建在它之上，没有 fixture 专用分支。
- **端到端量化 MNIST**：numpy 训练的 MLP 以「数据」而非「代码」形态导出，双档部署，逐字对拍宿主 golden，并在预先登记的固定样本上实测周期。
- **精确周期证据**：每个时序结论都有 `N−1` 未齐 / `N` 齐的夹逼断言，外加静默周期复查。

## 体系结构

```mermaid
flowchart LR
    PC([pc]) --> IF[IF<br/>取指] --> ID[ID<br/>译码] --> EX[EX<br/>ALU / 分支] --> MEM[MEM<br/>访存] --> WB[WB<br/>写回] --> RF[(寄存器堆)]
    ID -. 发射 .-> IQ[/指令队列<br/>4 项/]
    IQ --> SC{scoreboard}
    SC --> VB[向量后端<br/>4 × 32-bit lane]
    IQ --> ROB[ROB<br/>4 项，按序退休]
    ROB --> VR[(向量寄存器)]
    VB --> VR
    MEM <--> DM[(数据存储)]
    VB --> DM
    VSTART -. job 提交 .-> JC[job 控制器<br/>J_FETCH / J_GEN / J_FLAG]
    JC --> IQ
```

### 标量前端

M1 把单周期数据通路拆成五级。M1a 用停顿解决冒险，M1b 加入 forwarding，把数据停顿压到只剩不可避免的 load-use。

```text
         ┌──────┐   ┌──────┐   ┌────────────┐   ┌──────┐   ┌──────┐
   pc ──▶│  IF  │──▶│  ID  │──▶│     EX     │──▶│ MEM  │──▶│  WB  │──▶ regs
         │Fetch │   │Decode│   │ALU / Branch│   │Memory│   │Write │
         └──────┘   └──┬───┘   └─────▲──────┘   └──────┘   └──────┘
                       │             │
                       │             └── EX/MEM→EX、MEM/WB→EX 前递
                       └───────────────── 冒险：M1a 全停顿 / M1b 只剩 load-use
```

### 参数化标量 / 向量两档

`rtl/core_m2.sv` 把 `VECTOR_EN` 暴露成 elaboration 参数：默认 `VECTOR_EN=1` 构建 m2，`make CORE=m2s` 传 `-GVECTOR_EN=0` 构建纯标量 m2s。两档共享同一五级前端、forwarding、load-use 互锁、分支处理与 `MUL`，唯一变量是是否生成向量后端。

向量信号声明留在模块作用域以保证观测缝稳定；向量行为放在 `g_vec` 分支，`g_novec` 把标量 / 向量耦合信号绑定为 0。共享数据存储的写口仍由主标量 `always_ff` 唯一驱动。

### 解耦向量后端

向量指令进入指令队列后独立执行，结果经 ROB 按序退休才在向量寄存器堆可见。RAW / WAW 依赖由 scoreboard 跟踪，双向内存屏障保证标量与向量访存之间的程序顺序。

| `funct3` | 指令 | 操作 |
| --- | --- | --- |
| `000` | `VLE32 vd, imm(rs1)` | 连续 4 个 32-bit 字载入 `vd[0..3]` |
| `001` | `VSE32 vs, imm(rs1)` | `vs[0..3]` 写回连续 4 个字 |
| `010` | `VMAC vd, vs1, vs2` | `vd[i] += vs1[i] * vs2[i]`，32-bit 回绕 |
| `011` | `VXOR vd, vs1, vs2` | `vd[i] = vs1[i] ^ vs2[i]`；`VXOR vd,vd,vd` 清零 |

四条都用 custom-0 opcode `7'b0001011`；lane 0 占最低 32 位，`v0` 不硬连 0。

### 命令流控制器

M3 只加 job 控制器，不另起计算数据通路。每个 matvec 行展开为复用既有向量队列、后端、scoreboard、ROB 与数据存储的微操作序列：

```text
VXOR v3, v3, v3
对每个 4 元素块：
    VLE  v1, W[row, chunk]
    VLE  v2, x[chunk]
    VMAC v3, v1, v2
VRED v3 -> y[row]
```

`VRED` 是没有 ISA 编码的内部微操作：把四个 32-bit lane 回绕相加，写一个输出字。job 用 `v1`–`v3` 作 scratch，`v0` 与 `v4`–`v7` 不受影响。

描述符是 6 个连续 32-bit 字：

| 字 | 字段 | 含义 |
| --- | --- | --- |
| 0 | `in_base` | 输入 `x` 的字节地址 |
| 1 | `w_base` | 行主序权重矩阵 `W` 的字节地址 |
| 2 | `out_base` | 输出 `y` 的字节地址 |
| 3 | `K` | 每行元素数；`K >= 4` 且为 4 的倍数 |
| 4 | `R` | 行数；`R >= 1`，不必是 4 的倍数 |
| 5 | `done` | 软件写 0，硬件完成后写 1 |

`VSTART` 用 custom-0 opcode `7'b0001011`、`funct3=100` 的 I 型布局，`rd=0`；描述符字节地址 `D = rs1 + sign_extend(imm12)`。matvec job 的微操作数 `M = R × (2 + 3K/4)`；若 `VSTART` 在 `E0` 拍发射，第 `k` 条微操作在 `E0 + 13 + 4k` 完成，完成沿 `F = E0 + 9 + 4M`（同一时刻只有一条在飞，每条 4 个 lane 拍）。`R=0` 是受支持的空 job 控制路径，`F = E0 + 7`。

## 实测结果

所有数字来自 Verilator 仿真；各配置统一用同一完成判据：寄存器、向量寄存器与数据存储首次同时等于期望终值的那一拍。

### 项目状态

| 里程碑 | 实现 | 状态 | 验证 |
| --- | --- | --- | --- |
| **M0** | 单周期 RV32I 子集核 | 已完成 | 15/15 |
| **M1a** | 全停顿五级流水线 | 已完成 | 22/22 |
| **M1b** | 带 forwarding 的五级流水线 | 已完成 | 26/26 |
| **M2** | 解耦向量后端 | 已完成 | 46/46 |
| **m2s** | 由 `core_m2.sv` 生成的纯标量档 | 已完成 | 35/35 |
| **M3** | 描述符驱动的命令流执行 | 已完成 | 56/56 |
| **s3** | 裸机 C 启动（16 KiB / 64 KiB、扩展标量 ISA） | 已完成 | 10/10 |
| **s3s** | 剥离向量与 job 控制器的裸机档 | 已完成 | 9/9 |

八种配置各自独立构建、全部通过、无 skip：**219 项测试**（200 项标量 / 向量 / 命令流 + 19 项裸机）与 **283 项**独立镜像装载检查，构建警告 0。

### 标量流水线

同一份 `tb/hex/loop.hex`（17 条动态指令）跑在各配置上：

| 配置 | 周期数 | 观察 |
| --- | ---: | --- |
| M0 单周期 | **16** | 每拍一条指令 |
| M1a 全停顿 | **42** | 16 基线 + 4 填充 + 14 终值前停顿 + 分支冲刷 |
| M1b forwarding | **28** | 16 基线 + 4 填充 + 分支冲刷，无数据停顿 |
| M2 / m2s / M3 | **28** | 标量周期行为与 M1b 一致 |

M1b 相对 M1a 消除 14 个实测终值前停顿气泡。

### 解耦证据

- **M2 探针**：实测 16 拍，串行上界 22 拍，吸收 6 拍独立标量工作。
- **M3 job 级探针**：4×4 matvec job 加 8 条独立标量 `ADDI` 实测 98 拍，串行上界 106 拍。

### 档位二：16 元素点积（m2s vs m2）

同一份数据、同一个结果地址，两档都往 `dmem[32]` 写 **816**。

| 档位 | 程序 | 周期数 | 动态指令数 | IPC |
| --- | --- | ---: | ---: | ---: |
| m2s | `dot16_scalar.hex` | **182** | 134 | 0.736 |
| m2 | `dot16_vector.hex` | **92** | 43 | 0.467 |

周期数比 **182 / 92 ≈ 1.98×**，来自动态指令更少与解耦重叠——不是 lane 并行（后端每拍退休一个 lane）。详见[档位二周期对比](docs/s2-cycle-comparison.md)。

### 档位三：裸机软件栈

| 能力 | s3s | s3 | 证据 |
| --- | ---: | ---: | --- |
| 启动 + `MUL` + 栈 + `auipc`/`jalr` | 64 拍 | 64 拍 | 字 256 落在旧 256 字边界之上 |
| C 提交并复用描述符 | — | 1 688 拍 | 软件清 `done`，第二个 job 在字 ≥300 |
| int8 点积 + matvec（3 种形状） | 370 | 316 | 结果与参考实现逐元素一致 |
| int8 二维卷积（3×4 × 2×3） | 804 | 758 | 输出 `[[4,3],[20,4]]`，窗口缓冲可审计 |
| 量化 MLP `784 → 16 → 10` | 127 991 | **4 009** | logits 与类别逐字一致 |

### 固定样本的模型级周期

预先登记的固定样本（t10k 第 0 张，真值 7，像素 md5 `1081cd36…`）在两档上跑完整模型。窗口从复位释放后第一个上升沿开始，到结果与应用完成字首次同时齐全的那一拍结束——含启动、两层 matvec、提交 / 轮询与写回，不含宿主装载。`run_until` 返回 `(N, N−1 拍取样)`；测试断言 N−1 拍判据为假、N 拍为真、再空跑 20 拍不变。

| 档位 | 周期数 | 比值 | 绝对吞吐 |
| --- | ---: | ---: | ---: |
| s3s | **127 991** | 1× | 0.10 MAC/拍 |
| s3 | **4 009** | **31.93×** | **3.17 MAC/拍** |

`784×16 + 16×10 = 12 704` 个有效 MAC，命令流档的绝对吞吐是 `12 704 / 4 009` = **3.17 MAC/拍**；模型级 MAC 利用率为 `12 704 / (4 009 × 4 lane)` = **79.2 %**——[ADR-0011](docs/adr/0011-four-lane-parallel.md) 后后端四 lane 同拍执行，分母改成「拍数 × lane 数」。旧的 71.92 % / 87.7 % / 66.1 % 是更早微操作构成下的历史记录，不再直接比较。

为什么不是 100 %：窗口里混着 MAC 与非 MAC 拍。一条 `VLDMAC` 1 拍算 4 个 MAC（共 3 176 条 → 3 176 拍），而且它同拍读 x 块与权重行，装载不再单独占拍；剩下的 26 条 `VXOR` 与 26 条 `VRED` 共 52 拍，再加大约 781 拍的启动、提交与轮询：`3 176 / 4 009` = 79.2 %。余量几乎全是每个 job 的固定开销：把归约也去掉的上界约为 `12 704 / (4 × (3 176 + 781)) ≈ 80.3 %`。固定产物标识、量化、字布局与复现命令见[档位三模型周期实测](docs/s3-model-cycles.md)。

## 快速开始

### 环境要求

已验证环境：WSL2 Ubuntu 22.04、Verilator **5.028**、cocotb **1.9.2**、Python **3.10.12**、GNU Make 及 Verilator 构建依赖。

```bash
sudo apt update
sudo apt install -y git make g++ perl python3 python3-dev python3-pip autoconf flex bison help2man
python3 -m pip install cocotb==1.9.2
```

从源码安装 Verilator 5.028 以复现已验证构建：

```bash
git clone --branch v5.028 --depth 1 https://github.com/verilator/verilator.git
cd verilator && autoconf && ./configure --prefix=/usr/local
make -j"$(nproc)" && sudo make install
```

### 跑回归

```bash
git clone https://github.com/Caden-1224/LoomNPU.git
cd LoomNPU/tb

make CORE=m0     # 15 项
make CORE=m1a    # 22 项
make CORE=m1b    # 26 项
make CORE=m2     # 46 项
make CORE=m2s    # 35 项
make CORE=m3     # 56 项
make CORE=s3     # 10 项裸机测试
make CORE=s3s    # 9 项裸机测试
```

每种配置在独立的 `sim_build/<core>` 下构建，参数变化不会静默复用旧二进制。单跑一项：

```bash
make CORE=m2  TESTCASE=test_dot16_vector
make CORE=s3  TESTCASE=test_mnist_mlp_vector
make CORE=s3s TESTCASE=test_mnist_mlp_scalar
```

### 交叉工具链与裸机镜像

裸机镜像需要 RISC-V 工具链（已验证 `riscv64-linux-gnu-gcc` 11.4.0）：

```bash
make -C tb/bare all      # 重建 tb/hex 下的 probe/ops/conv/mlp 镜像
make -C tb/bare check    # 283 项装载检查：ELF 事实、拒绝夹具、映像防漂移
```

模型产物（`tb/hex/mnist_model.json`、`tb/hex/mnist.dmem.hex`）已入库；重新生成需要 MNIST 数据集，`make -C tb/bare mnist MNIST_DIR=...` 可逐字节复现。日常回归不下载、不训练、不重新导出。

### 波形

测试平台默认开 VCD：跑完看 `dump.vcd`，可核对流水线 valid/bubble/flush/stall、前递路径、向量队列占用、scoreboard/ROB 状态，以及 M3 的描述符取数、job FSM、微操作生成与 `done` 写回沿。

## 仓库结构

```text
rtl/
  core_top.sv             M0 单周期基线
  core_m1.sv              M1 五级流水线（FORWARD=0/1）
  core_m2.sv              M2 解耦向量后端 + VECTOR_EN 两档（m2/m2s）
  core_m3.sv              M3 命令流 + s3/s3s 档（IMEM_IDX_W/DMEM_IDX_W/VECTOR_EN/EXT_ISA）
tb/
  Makefile                配置选择与隔离构建目录
  common.py               时钟、复位、hex 装载与断言公共函数
  test_m0.py              15 项单周期测试
  test_m1a.py             22 项全停顿流水线测试
  test_m1b.py             26 项 forwarding 流水线测试
  test_m2.py              46 项解耦向量后端测试
  test_m2s.py             35 项纯标量档测试
  test_m3.py              56 项命令流测试
  test_s3.py              10 项裸机启动、描述符、算子与模型测试
  test_s3s.py             9 项纯标量裸机测试（复用 test_s3）
  bare/                   riscv64 工具链：C 核、链接脚本、elf2img.py、装载检查
  hex/                    手写程序，以及裸机与 MNIST 镜像
docs/
  m1-cycle-comparison.md  三核周期对比与气泡账
  m2-cycle-observation.md 向量时序、解耦与停顿行为
  m3-cycle-observation.md 描述符、job 周期模型与命令流 trace
  s2-cycle-comparison.md  参数化两档点积周期与加速比对账
  s3-model-cycles.md      固定 MNIST 样本的模型级周期实测（档位三）
  adr/                    体系结构决策记录
GLOSSARY.md               硬件与项目术语表
```

## 验证方法

- **架构观测缝**：测试只观察顶层时钟、复位、`pc`、寄存器堆与存储数组，不把内部流水线寄存器当通过判据。
- **精确周期夹逼**：定向时序测试检查 `N−1` 拍终值未齐、`N` 拍齐全，随后确认保持稳定。
- **宿主 golden**：每个 C 级工作负载都用同一整数公式在 Python 里重算并逐字比对，预测错误会直接失败而不是被断言掩盖。
- **确定性 fixture**：程序手写编码并记录预置数据、期望状态与周期推导；用变异证明断言真的会红。
- **可复现证据**：每个公开数字都附仿真命令、周期模型与 fixture 级期望值。
- **带注释的 RTL**：模块与流水级注释解释硬件设计理由。

## 文档

| 文档 | 内容 |
| --- | --- |
| [M1 周期对比](docs/m1-cycle-comparison.md) | 单周期 / 全停顿 / forwarding 与气泡对账 |
| [M2 周期观测](docs/m2-cycle-observation.md) | 向量编码、时序、解耦与停顿行为 |
| [M3 周期观测](docs/m3-cycle-observation.md) | 描述符、job 周期模型与命令流 trace |
| [档位二周期对比](docs/s2-cycle-comparison.md) | 参数化 m2s/m2 点积周期与加速比对账 |
| [档位三模型周期实测](docs/s3-model-cycles.md) | 固定 MNIST 样本的模型级周期 |
| [Hex fixture 指南](tb/hex/README.md) | fixture 约定、预置数据与期望状态 |
| [术语表](GLOSSARY.md) | 硬件与项目术语 |
| [ADR-0001](docs/adr/0001-custom-vector-encoding.md) | 自定义向量编码 |
| [ADR-0002](docs/adr/0002-command-stream-execution.md) | 命令流执行 |
| [ADR-0003](docs/adr/0003-parameterized-tiers-mul-baseline.md) | 参数化两档与 MUL 基线 |
| [ADR-0004](docs/adr/0004-bare-metal-tiers.md) | 裸机两档 |
| [ADR-0005](docs/adr/0005-descriptor-submit-widths.md) | 描述符提交位宽 |
| [ADR-0006](docs/adr/0006-instruction-allowlist.md) | 指令白名单 |
| [ADR-0007](docs/adr/0007-mnist-export-and-image-loading.md) | MNIST 导出与镜像装载 |
| [ADR-0008](docs/adr/0008-pipelined-job-emission.md) | job 微操作背靠背发射 |
| [ADR-0009](docs/adr/0009-wide-load-shared-x.md) | 宽向量装载与四行共享 x |
| [ADR-0010](docs/adr/0010-fold-weight-load-into-mac.md) | 权重装载融进 MAC |
| [ADR-0011](docs/adr/0011-four-lane-parallel.md) | 四 lane 并行执行与利用率口径 |
| [ADR-0012](docs/adr/0012-fold-x-load-into-vldmac.md) | x 装载折进 `VLDMAC` |

## 范围与限制

- m0/m1/m3 使用 13 条 RV32I 子集；m2s/m2 只加 RV32M `MUL`，`MULH`、除法与取余未实现。
- s3/s3s 另加 `AUIPC`、`JALR`、`MUL`、`BLTU`、`BGEU`、移位与位运算（`EXT_ISA=1`）；其 RV32IM 程序仍限于该审计过的白名单。
- 中断、异常与 CSR 未实现。
- 向量扩展是紧凑的自定义编码，不兼容 RVV 1.0。
- m2s/m2 的数字是单个 kernel 的周期数比，不是频率、功耗或面积结论。
- M3 job 背靠背发射微操作，同一时刻只有一条在飞；4 拍是单条微操作的 lane 串行代价，job 仍要等每条完成才退休。
- 完成通知走 `done` 轮询；当前粗粒度内存屏障会让轮询 load 等 job 完成才放行。
- 非法 `K`/`R` 不触发 trap。存储器与所有 job 地址 / 指针 / 计数字段都随 elaboration 参数加宽（`docs/adr/0005-descriptor-submit-widths.md`），因此 s3/s3s 覆盖全部 64 KiB 数据存储。
- Verilator 结果是周期精确的仿真数据，不是硅片测量。
- 仓库暂无 `LICENSE` 文件；再分发前请与作者确认授权。

## 路线图

M0–M3、档位二与档位三裸机软件栈均已完成。剩余想法：

- **可选 FPGA 上板**——综合、时序收敛、块 RAM 集成，并在 Tang Nano 20K 上验证。

## 参考

- **主要架构参考**：[Google Coral NPU](https://github.com/google-coral/coralnpu)，Apache-2.0——标量前端、命令 / uop 队列、发射–执行分离、scoreboard 与按序 ROB。借鉴止于组织：数据通路（宽装载、融合 `VLDMAC`、四 lane 并行 MAC）与本项目的描述符 job 流是自研或 Ethos-U/NVDLA 形态。
- **命令流参考**：ARM Ethos-U 与 NVIDIA NVDLA——描述符提交与硬件自主执行 job。
- **驱动研究参考**：Rockchip RKNPU——真实 NPU 的 job 提交与驱动组织。
