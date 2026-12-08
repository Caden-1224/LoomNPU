# LoomNPU

**可复现的 RISC-V 标量核与解耦向量加速器，支持 NPU 式命令流执行**

[![English](https://img.shields.io/badge/lang-English-blue?style=flat-square)](README.md)

![ISA](https://img.shields.io/badge/ISA-RV32I%20subset%20%2B%20MUL-blue?style=flat-square)
![RTL](https://img.shields.io/badge/RTL-SystemVerilog-purple?style=flat-square)
![仿真](https://img.shields.io/badge/simulation-Verilator%205.028-orange?style=flat-square)
![验证](https://img.shields.io/badge/verification-cocotb%201.9.2-green?style=flat-square)
![测试](https://img.shields.io/badge/tests-207%20passed-brightgreen?style=flat-square)
![里程碑](https://img.shields.io/badge/milestone-M3%20%2B%20档位二%20complete-success?style=flat-square)

LoomNPU 是一个紧凑、周期精确的 RTL 实现，包含 RISC-V 标量核与解耦向量加速器。项目按一组可独立验证的里程碑逐步推进：

> **M0 单周期核 → M1 五级流水线 → M2 解耦向量后端 → M3 命令流执行 → 档位二 参数化对比**

每个里程碑都配有可复现的 cocotb 回归、精确周期断言、波形检查和实测文档。实现强调紧凑 RTL 与清晰的微架构机制：指令队列、记分板、重排序缓冲区、内存屏障与硬件 job 控制器。

档位二把 M2 的同一份 RTL 参数化为纯标量 **m2s** 与加向量 **m2** 两档，补上共享的单周期 `MUL`，并在相同数据与相同结果地址上测量 16 元素点积的公平周期对比。

档位三让裸机 C 从复位直接跑起来：`core_m3.sv` 参数化为 **s3**（16 KiB 指令 / 64 KiB 数据的哈佛布局，补上 `AUIPC`、`JALR`、`MUL`、`BLTU`、`BGEU`，向量与命令流照旧启用）与 **s3s**（同源码，在 elaboration 期剥掉向量后端与 job 控制器），运行交叉编译的 RV32IM 探针。

微架构借鉴开源 [Google Coral NPU](https://github.com/google-coral/coralnpu) 的发射 / 执行分离与队列解耦组织；命令流设计采用 ARM Ethos-U 与 NVIDIA NVDLA 的描述符和 job 提交模式。

## 核心能力

- **RV32I 子集标量核**：提供单周期基线及两种五级流水线变体。
- **共享 RV32M `MUL`**：m2s/m2 两档在 EX 单周期产生乘积的低 32 位。
- **参数化标量 / 向量档**：同一份 `core_m2.sv` 通过 `VECTOR_EN` 在 elaboration 期选档。
- **裸机 C 启动**：s3/s3s 从同一份 ELF 拆出指令 / 数据两份映像，启动代码自建栈并清零 `.bss`，探针经过真实 `MUL` 与远超旧 256 字边界的数据访问。
- **完整的冒险处理**：包含全停顿与 forwarding 两种流水线实现，覆盖分支冲刷和 load-use 停顿。
- **128-bit 向量后端**：4 个 32-bit lane、4 条自定义向量指令、4 项指令队列、4 项 ROB，以及基于 scoreboard 的依赖跟踪。
- **解耦执行**：允许独立标量算术与向量计算重叠，同时保持内存访问顺序。
- **NPU 式命令流**：使用 6 字 matvec 描述符、`VSTART` 指令和 `J_FETCH → J_GEN → J_FLAG` 硬件控制器。
- **硬件微操作生成**：复用现有向量队列、后端、scoreboard、ROB 与数据存储器。
- **精确周期测试**：在 `N−1` 与 `N` 周期检查架构状态，确保结果既不会提前也不会延迟出现。
- **公平的 kernel 级周期对比**：m2s/m2 使用相同点积数据与相同结果地址。
- **完整的公开证据**：覆盖指令编码、周期模型、实测 trace、设计边界与复现命令。

## 项目状态

| 里程碑 | 实现内容 | 状态 | 验证 |
| --- | --- | --- | --- |
| **M0** | 单周期 RV32I 子集核 | 已完成 | 15/15 |
| **M1a** | 全停顿五级流水线 | 已完成 | 22/22 |
| **M1b** | 带 forwarding 的五级流水线 | 已完成 | 26/26 |
| **M2** | 解耦向量后端 | 已完成 | 46/46 |
| **m2s** | 由 `core_m2.sv` 生成的纯标量档 | 已完成 | 35/35 |
| **M3** | 描述符驱动的命令流执行 | 已完成 | 56/56 |
| **s3** | 由 `core_m3.sv` 生成的裸机档（16 KiB / 64 KiB、扩展标量 ISA） | 已完成 | 4/4 |
| **s3s** | 剥离向量与 job 控制器的裸机档 | 已完成 | 3/3 |

八种配置均独立构建并通过全部测试，无 skip。完整回归共 **219 项测试**（200 项标量 / 向量 / 命令流测试加 19 项裸机测试）；裸机映像装载器另有 283 项独立检查。

## 体系结构

### 标量前端

M1 将单周期数据通路拆分为五个流水级。M1a 通过停顿解决冒险，M1b 增加 forwarding，将数据停顿收敛到不可避免的 load-use 情况。

```text
         ┌──────┐   ┌──────┐   ┌────────────┐   ┌──────┐   ┌──────┐
   pc ──▶│  IF  │──▶│  ID  │──▶│     EX     │──▶│ MEM  │──▶│  WB  │──▶ regs
         │ 取指 │   │ 译码 │   │ ALU / 分支 │   │ 访存 │   │ 写回 │
         └──────┘   └──┬───┘   └─────▲──────┘   └──────┘   └──────┘
                       │             │
                       │             └── EX/MEM→EX、MEM/WB→EX forwarding
                       └───────────────── hazard 检测：M1a 全停顿 / M1b 仅 load-use
```

### 参数化标量与向量档

`rtl/core_m2.sv` 把 `VECTOR_EN` 暴露为 elaboration 参数。默认 `VECTOR_EN=1` 构建 m2；`make CORE=m2s` 传入 `-GVECTOR_EN=0`，构建纯标量 m2s 档。两档共享同一份五级标量前端、forwarding、load-use interlock、分支处理与 `MUL`，唯一差别是是否生成向量后端。

所有向量信号声明保留在模块级以维持观测路径稳定。向量逻辑放进 `g_vec` generate 分支，`g_novec` 将六根标量 / 向量耦合线恒置零。共享数据存储的唯一写口仍由主标量 `always_ff` 驱动。

### 解耦向量后端

M2 保留 M1b 标量前端，并增加自定义向量译码通路。向量指令进入指令队列后独立执行；结果先进入 ROB，按序退休后才写回向量寄存器堆。

```text
                         ID 发射
                            │
                            ▼
                   ┌────────────────┐   lane 0..3    ┌──────────┐
          vregs ◀──│ ROB 按序退休   │◀── 128bit ────│ 执行单元 │
            ▲      └────────────────┘                └─────▲────┘
            │             ▲                                  │
            └─ scoreboard ┘        instruction queue (4) ────┘
                                       ▲
                                       │ 向量指令入队即放行
                                     ID
```

队列与 ROB 的合并预算为 4 项。scoreboard 跟踪 RAW / WAW 依赖，双向 memory barrier 则保证标量与向量访问共享 dmem 时仍遵守程序顺序。

### 命令流控制器

M3 增加 job 控制器，但不新增独立计算数据通路。软件写入 6 字 matvec 描述符并执行 `VSTART`；硬件随后读取描述符、生成向量微操作、等待退休并置位 `done`。

```text
                         VSTART
                            │
                      ┌─────▼─────┐
       描述符 dmem ───▶│  J_FETCH  │  读取 6 个描述符字
                      └─────┬─────┘
                            ▼
                      ┌──────────┐
                      │  J_GEN   │  生成 VXOR / VLE / VMAC / VRED
                      └─────┬────┘
                            ▼
                 M2 instruction queue
                            │
                            ▼
                 M2 后端 / ROB / dmem
                            │
                      ┌─────▼─────┐
                      │  J_FLAG   │  排空后写 done=1
                      └───────────┘
```

每个 matvec 行被拆解为以下微操作序列：

```text
VXOR v3, v3, v3
for each 4-element chunk:
    VLE  v1, W[row, chunk]
    VLE  v2, x[chunk]
    VMAC v3, v1, v2
VRED v3 -> y[row]
```

`VRED` 是没有 ISA 编码的内部微操作。它将四个 32-bit lane 以回绕加法归约，写回一个输出字。job 使用 `v1`–`v3` 作为 scratch register；`v0` 与 `v4`–`v7` 不受影响。

### 指令与描述符契约

m2s/m2 的标量子集包含 13 条 RV32I 指令——`ADD`、`SUB`、`AND`、`OR`、`XOR`、`SLT`、`ADDI`、`LUI`、`LW`、`SW`、`BEQ`、`BNE`、`JAL`——以及 RV32M `MUL`。`MUL` 使用 opcode `0110011`、`funct7=0000001`、`funct3=000`，结果为 `rs1 × rs2` 的低 32 位，回绕且无标志位。m0/m1/m3 仍保持 13 条 RV32I 子集。

向量后端实现 4 条 custom-0 指令：

| `funct3` | 指令 | 操作 |
| --- | --- | --- |
| `000` | `VLE32 vd, imm(rs1)` | 将四个连续 32-bit 字载入 `vd[0..3]` |
| `001` | `VSE32 vs, imm(rs1)` | 将 `vs[0..3]` 写入四个连续 32-bit 字 |
| `010` | `VMAC vd, vs1, vs2` | `vd[i] += vs1[i] * vs2[i]`，32-bit 回绕 |
| `011` | `VXOR vd, vs1, vs2` | `vd[i] = vs1[i] ^ vs2[i]`；`VXOR vd,vd,vd` 清零 |

四条指令均使用 custom-0 opcode `7'b0001011`。lane 0 位于最低 32 bit，`v0` 不是恒零寄存器。完整字段布局见 [M2 周期观测](docs/m2-cycle-observation.md)。

M3 描述符由六个连续 32-bit 字组成：

| 字 | 字段 | 含义 |
| --- | --- | --- |
| 0 | `in_base` | 输入 `x` 的字节地址 |
| 1 | `w_base` | 行主序权重矩阵 `W` 的字节地址 |
| 2 | `out_base` | 输出 `y` 的字节地址 |
| 3 | `K` | 每行元素数；`K >= 4` 且为 4 的倍数 |
| 4 | `R` | 行数；`R >= 1`，不必为 4 的倍数 |
| 5 | `done` | 软件写 0，硬件完成后写 1 |

地址均为字节地址，且必须按 4 字节字对齐。`R=0` 用作空 job 控制路径，不生成计算微操作而直接完成。

`VSTART` 使用 custom-0 opcode `7'b0001011`、`funct3=100` 与 `rd=0` 的 I-type 布局。描述符字节地址为 `D = rs1 + sign_extend(imm12)`。对 matvec job，微操作总数为 `M = R × (2 + 3K/4)`；若 `VSTART` 在沿 `E0` 发射，则完成沿为 `F = E0 + 7 + 6M`。

## 实测结果

以下数据均来自 Verilator 仿真。各配置采用一致的架构完成口径：寄存器、向量寄存器与数据存储器首次同时达到期望终值的周期。

### 标量流水线对比

不同配置运行同一个 `tb/hex/loop.hex` 程序：

| 配置 | 周期数 | 测试数 | 观测 |
| --- | ---: | ---: | --- |
| M0 单周期 | **16** | 15 | 每条指令一个周期 |
| M1a 全停顿 | **42** | 22 | 16 拍基线 + 4 拍填充 + 14 个终点前停顿 + 4×2 拍分支冲刷 |
| M1b forwarding | **28** | 26 | 16 拍基线 + 4 拍填充 + 4×2 拍分支冲刷；无数据停顿 |
| M2 解耦后端 | **28** | 46 | 标量周期行为与 M1b 一致 |
| m2s 纯标量档 | **28** | 35 | 与 M1b、m2 的标量周期行为一致 |
| M3 命令流 | **28** | 56 | 复用同一组标量周期断言 |

`loop.hex` 共包含 17 条动态指令。16 周期是最后一次寄存器写回后架构状态首次齐全的位置；最后一条不写寄存器的 `BNE` 与进入自环发生在第 17 周期。M0 测试同时保留这两个测量口径。

M1b 相对 M1a 消除了 **14 个实测终点前停顿气泡**。M1a 周期数较高，反映了流水线填充与冒险停顿；流水线的收益在于缩短关键路径，而 Verilator 不测量时钟频率。

### 解耦证据

- **M2 解耦探针**：实测 16 周期，串行化时间模型上界为 22 周期，吸收了 6 周期独立标量工作。
- **M3 job 级解耦**：包含 8 条独立标量 `ADDI` 的 4×4 matvec job 实测 136 周期，串行化时间模型上界为 144 周期。

这些数据用于量化当前调度策略下的重叠效果。频率、功耗与面积不在仿真测量范围内。

### 真实 MNIST 模型双档推理（档位三）

`tb/bare/mnist_export.py` 用 numpy 训练一个 `784 -> 16 -> 10` 的 ReLU MLP（seed 20261208、12 轮、batch 128、Adam、lr 0.001），量化后写两份入库产物：`tb/hex/mnist_model.json`（整个模型：数组、尺度、`shift`、来源与运行环境）和 `tb/hex/mnist.dmem.hex`（同一组参数摆在 `mlp_probe.c` 已经用开的地址上，图像区清零）。数据集不进仓库：`make -C tb/bare mnist MNIST_DIR=...` 能逐字节复现两份产物（再导出一次，md5 完全一致：`mnist_model.json` `97ff62c5…`、`mnist.dmem.hex` `95801768…`），回归只读产物，不下载、不训练、不重新导出。

量化为每层对称 int8（`s1 = 0.004834512`、`s2 = 0.013150207`；四舍五入后钳在 -127…127，不用 -128），bias 用本层输入尺度的 int32，隐藏激活按 `2^-12` 缩放（隐藏尺度 19.802）。目标端与宿主参考（`tb/test_s3.py` 的 `_golden_mnist`）实现同一套整数公式；缩放、bias、argmax 没有一项留在宿主——像素以 int8 载入 dmem，其余由目标代码写，测试逐字核对 16 个隐藏激活、两层 raw、10 个 logits、类别、哨兵与 done，再空跑 20 拍。

准确率只报告不设门槛：浮点 **95.43 %**、int8 **94.83 %**（1 万张测试集，宿主参考，**不是** RTL 准确率主张）。训练前已在 `tb/hex/mnist_samples.json` 登记两张留出样本（t10k 第 0 张、真值 7、md5 `1081cd36…`；第 1 张、真值 2、md5 `106efcb2…`），票 07 固定用其中一张。

| 档 | 样本（真值 -> 预测） | 周期数（样本 0 / 样本 1） |
| --- | --- | ---: |
| s3s | 7 -> 7, 2 -> 2 | **N = 127991 / 127989** |
| s3 | 7 -> 7, 2 -> 2 | **N = 58257 / 58255** |

预测类别只作为观测记录，不作为通过条件：通过条件是目标端每个字都与宿主 golden 相等，所以即使预测错了也会如实报出来。样本 0 的 logits 是 `[487, -2842, 1241, 1851, -1342, 729, -2278, 2786, 970, 650]`。

这一票还顺带查出一个装载器 bug：dmem 镜像原来只到最后一条非零字，参数表末尾若正好是 0，那几格就留在镜像外，保留的是上一个用例的残留（真实模型的 `b2[8] = -1` 因此污染了并列用例）。`tb/bare/elf2img.py` 改为按最后一个已装载 section 的末尾截断（BSS 与栈仍不落盘），MLP 镜像从 13768 字变 13770 字。

### 参数化两档点积对比

同一个 16 元素 int32 点积 kernel 在 m2s 与 m2 下使用相同输入数据和相同结果地址，两档都在 `dmem[32]` 得到 **816**。

| 档位 | 程序 | 周期数 | 动态指令数 | IPC |
| --- | --- | ---: | ---: | ---: |
| m2s | `dot16_scalar.hex` | **182** | 134 | 0.736 |
| m2 | `dot16_vector.hex` | **92** | 43 | 0.467 |

实测周期数比为 **182 / 92 ≈ 1.98×**。来源是动态指令数削减与解耦重叠，不是 lane 并行：向量后端每拍只处理一个 lane，VMAC 吞吐与标量单周期 `MUL` 同为 1 MAC/拍。向量档 IPC 更低，反映一条向量指令占用四个 lane 周期以及 scoreboard 停顿；本对比以整个 kernel 的总周期数为指标。

完整程序、`N−1` / `N` 精确夹逼、周期对账与复现命令见[档位二周期对比](docs/s2-cycle-comparison.md)。

### 裸机启动（档位三）

交叉编译的 RV32IM 探针在 s3 与 s3s 上都从复位直接启动。`result = 66` 与 `done_flag = 1` 首次同时成立的周期为 **N = 64**（两档相同）。`compute` 位于 `0x400`，结果写进 `dmem` 字 256（`0x10400`）；`0x10000` 处的 `low_word` 保持 `0x11223344`，高位字推进到 `0x55667789`——任何 8 位地址截断都会让这条断言失败。

| 档 | 程序 | 周期 | 说明 |
| --- | --- | ---: | --- |
| s3 | `tb/bare/probe.c`（RV32IM，16 KiB / 64 KiB） | **64** | 真实 `MUL`、栈 `SW/LW`、`auipc`+`jalr` 调用与返回 |
| s3s | 同一份映像，剥掉向量与 job 控制器 | **64** | 架构状态完全一致 |
| s3s | custom-0 探针 vs NOP 孪生 | **12 / 12** | 周期与数据存储器逐字相同：custom-0 在此等价于 NOP |

映像区间、工具版本与白名单 / 拒绝夹具记录在 `DEVNOTES.md` 与 `docs/adr/0004-bare-metal-tiers.md`。

### C 提交描述符（档位三）

`tb/bare/job_probe.c` 拿到的描述符是空的：六个字全由 C 自己写，随后发 `VSTART`、轮询 `done`、由软件把 `done` 清回 0，再用同一个描述符地址改写全部字段跑第二个形状不同的 job。两个 job 在 s3 上共用 **N = 2482** 拍完成。

| 步骤 | 在 `dmem` 观察到的 | 含义 |
| --- | --- | --- |
| job A（`K=4, R=1`） | `out = 10`，`done: 0→1` | C 填的描述符真的驱动了 job 控制器 |
| 软件清 0 | `done: 1→0` | `done` 是普通数据字，不是硬件粘性标志 |
| job B（`K=260, R=2`） | `out = 25, 47`，`done: 0→1` | 第二个 job 整条通路在旧 256 字边界之上 |

第二个 job 的描述符、输入、两行权重与输出都在区内字索引 300 以上；输入起点是字 510，首个 4-lane load 横跨 511/512，行步长是完整 `K=260`。所有低页别名位置（510/512/769/1290 截到低 8 位会落进去）的哨兵一字未动。把行步长改回低 8 位，第二行输出会由 `47` 变成 `0`，断言随即失败。映像审计只放行一种自定义编码——`VSTART` 的精确字段模式（`opcode 0x0B`、`funct3=100`、`rd=0`，`rs1`/`imm` 可变），其余一律按白名单外指令拒绝。

向量 / job 数据流里的地址、指针与计数字段改为跟随 `DMEM_IDX_W` 加宽（见 [描述符提交与地址宽度决策](docs/adr/0005-descriptor-submit-widths.md)），因此同一份 RTL 既保持 m3 的 8 位基线，又让 s3 覆盖整片 64 KiB。

### int8 点积与矩阵乘（档位三）

`tb/bare/int8ops.h` 只暴露一个入口：`int8_matvec(x, w, y, k, r)` 计算 R 行 × K 列的 int8 矩阵乘（`K=1` 时退化成点积），int32 结果的加法按回绕处理。两档各有一份实现，C 代码与调用点完全一样，只是链接进来的实现不同：

- `tb/bare/int8ops_scalar.c`（s3s）：标量 `mul` 逐元素累加，行首指针用 `k = (k+3)&~3`（`kpad`）对齐；
- `tb/bare/int8ops_vec.c`（s3）：描述符写在 `.bss` 里，先清 `done`、再填六个字、`vstart` 提交、轮询 `done`；后端用 `VLE32` 取数与权重、`VMAC` 累加、`VXOR` 归约四 lane、`VRED` 写回。

`tb/bare/ops_probe.c` 用三行调用覆盖三种形状，结果与参考实现的逐元素比对：

| 调用 | 输入 | 期望 | 实测 |
| --- | --- | ---: | ---: |
| `dot(x, w5, K=5)` | `x=[-128,127,-3,2,-1]`、`w5=[1,-1,-2,4,5]` | -246 | -246 |
| `mv(x, wmv, K=5, R=3)` | 三行权重 | `[-246, 114, 134]` | 一致 |
| `dot(x, w5, K=4)` | 取前 4 个元素 | -241 | -241 |

s3s 完成 **N = 370** 拍，s3 完成 **N = 384** 拍（上界 4000）。三个 job 的量级都远小于一个 32 lane-chunk 的满载规模，向量档每行的固定开销（一次 `VLE`、一次 `VMAC`、一次 `VRED`、一次轮询）摊不薄，所以这份小内核上向量档**略慢**于标量档——档位三的算术性加速要从 05/06 的整模型上读，不能拿这三行调用下结论。

布局由 `tb/bare/ops.ld` 钉死（字索引）：`x` 64..71、`w5` 72..79、`dot_out` 80..82、`wmv` 88..111、`mv_out` 112..116、`dot4_out` 120..122、`app_done` 字 256、`app_pad` 257..258。装 `app_done` 在旧 256 字边界之上，任何 8 位地址截断都会让轮询超时。装载器不手抄这些地址：它从 `.json` 符号表换算 `dmem` 索引，再核对哨兵字、镜像长度 259 字，以及「s3s 有 `mul` 无 `vstart`、s3 反之」的指令直方图差异。

为了让这份 C 能跑，`core_m3` 在 `EXT_ISA` 门控下补了 `andi`、`slli`、`bge` 三条基础指令（C 的数组索引与地址缩放会落成它们）；m3 默认档的译码与时序没有变化。指令白名单与 RTL 译码同源，见 [指令白名单决策](docs/adr/0006-instruction-allowlist.md)。三条指令的语义另由手写汇编 `tb/bare/isa_probe.S` 钉住，喂的是 C 不会自己生成的边角值（移位 0 / 31、`INT32_MIN >= 0`、相等即跳、前递值进 `bge`）：两档跑同一份映像都在 **N = 54** 拍完成，dmem 字 256..266 逐字相同。

### int8 二维卷积（档位三）

`tb/bare/conv_probe.c` 在两档上跑同一份小型二维卷积：3×4 输入、2×3 核、单通道、stride=1、只取 valid 窗口。每个输出位置先清空复用的 `kpad` 字窗口缓冲区，再把当前窗口拷进去，然后调用 `int8_matvec(win, kern, &out[r*ow + c], kh*kw, 1)`——一个窗口一次 dot，K = 6，不加 bias、不缩放、不加激活，也没有新增硬件或描述符形状。权重保持原序（互相关，不翻转），输出索引用输出行宽 `ow` 而不是输入行宽 `iw`；后者正是这份探针要抓的失败。

| 档位 | dot 实现 | 结果 `[[4,3],[20,4]]` | 周期 |
| --- | --- | --- | ---: |
| s3s | `int8ops_scalar.c`（mul） | 逐字一致 | **N = 804** |
| s3 | `int8ops_vec.c`（描述符 job） | 逐字一致 | **N = 814** |

字布局（`tb/bare/conv.ld`）：输入 64..75、核 80..87（6 个值 + 2 个补齐字）、复用窗口缓冲区 88..95、输出 100..105（两侧各一个哨兵）、`app_done` 字 256、`app_pad` 257..258。窗口缓冲区在镜像里预置了 8 个互不相同的哨兵，所以「每窗口先清 0」是可观测的：跑完必须正好是最后一个窗口加清 0 的尾部（`[-1,2,1,1,0,-2,0,0]`）。三个变异各被一条断言抓住：输出步长误用 `iw`（`dmem[103]`）、省掉清 0（`dmem[94] = 0xC0DE0007`）、权重翻成真卷积（`dmem[101] = 15`，期望 `4`）。

完整周期表、微操作发射沿、停顿窗口与复现命令见：

- [M1 周期对比](docs/m1-cycle-comparison.md)
- [M2 周期观测](docs/m2-cycle-observation.md)
- [M3 周期观测](docs/m3-cycle-observation.md)
- [档位二参数化周期对比](docs/s2-cycle-comparison.md)

## 快速开始

### int8 量化 MLP 推理（档位三）

`tb/bare/mlp_probe.c` 在两档上用同一份 C 代码跑通将来要部署的整条 `784 → 16 → 10` 推理路径。第一层一次 `int8_matvec`（`R=16, K=784`），第二层一次（`R=10, K=16`）。没有 fixture 专用分支：参数就在镜像里、地址与将来导出的模型一致，`mlp_forward` 收的是指针。

逐神经元量化契约：`raw = sum(x*w)`（int32）→ `+bias` → ReLU → `>> shift[i]`（0…31，来自镜像）→ 饱和到 127 → 写进 hidden 缓冲区。隐藏激活由目标侧写 dmem，再作为第二层 matvec 的输入指针传回去，所以 dmem 里看到的就是第二层真正消费的值。第二层给原始和加 bias 后取 `argmax`；并列保留最小类别号，不做 softmax。

| 档位 | 第一层 matvec | 第二层 matvec | logits / 类别 | 周期 |
| --- | --- | --- | --- | ---: |
| s3s | `int8ops_scalar.c`（mul） | `int8ops_scalar.c` | 逐字一致 | **N = 127991** |
| s3 | `int8ops_vec.c`（描述符 job） | `int8ops_vec.c` | 逐字一致 | **N = 58257** |

定向 fixture 里有四个数是承重的：输入首项 7、末项 3；第一层第 0 行首权重 -2、第 3 行首权重 2、第 3 行末权重 -1；这四行 bias 为 `8, 2, 120, 0`、右移量取 1。于是第一层原始和 `[-14, 7, 140, 11]`、加 bias 后 `[-6, 9, 260, 11]`、激活 `[0, 4, 127, 5]` 加 12 个 0：第 0 行在「先 ReLU 再加 bias」时会错成 0（应为 -6），第 1 行覆盖奇数截断，第 2 行覆盖 127 饱和，第 3 行覆盖长行末项。第二层让类别 2 与类别 7 的 logit 都是 132，类别必须是 2；把类别 7 的 bias 单独改成 6 后只有它变成 133，类别变 7——用并列而不是写死的下标判分。

结果布局（`tb/bare/mlp.ld`，06、07 复用）：输入 64..847、`w1` 1024..13567、`b1` 13568..13583、`shift` 13584..13599、`w2` 13600..13759、`b2` 13760..13769；结果区 `pre` 848、`l1_raw` 852..867、`l1_biased` 868..883、`hidden` 884..899、`l2_raw` 900..909、`logits` 910..919、`class` 920、`post` 921..922、`app_done` 926（最后一笔）、`app_pad` 927..928。四个变异在两档上各被抓住：并列取最后一项（`dmem[920] = 7`）、argmax 用无符号比较（`dmem[920] = 0`，因为 logit[0] = -1 的无符号值很大）、先 ReLU 再加 bias（`dmem[868] = 8`，应为 `-6`）、去掉饱和（`dmem[886] = 130`，应为 `127`）。

票 05 需要三条核里还没译码的定点指令——`xori`（无分支 ReLU 的 `not`）、`srai` 与 `sra`（量化右移）。它们和票 03 那三条一样放在 `EXT_ISA` 门控后面，并由定向汇编夹具覆盖。

### 环境要求

已验证环境：

- WSL2 Ubuntu 22.04 或同类 Linux 环境
- Verilator 5.028
- cocotb 1.9.2
- Python 3.10.12
- GNU Make
- C++ 构建工具及 Verilator 开发依赖

在 Debian/Ubuntu 上安装所需软件包：

```bash
sudo apt update
sudo apt install -y git make g++ perl python3 python3-dev python3-pip
sudo apt install -y autoconf flex bison help2man
python3 -m pip install cocotb==1.9.2
```

从源码安装 Verilator，以复现已验证的 5.028 版本：

```bash
git clone --branch v5.028 --depth 1 https://github.com/verilator/verilator.git
cd verilator
autoconf
./configure --prefix=/usr/local
make -j"$(nproc)"
sudo make install
cd ..
```

以上命令是环境搭建示例；不同发行版的软件包名称可能不同。若系统限制全局安装 Python 包，请使用独立 Python 虚拟环境。

### 克隆与仿真

```bash
git clone https://github.com/Caden-1224/LoomNPU.git
cd LoomNPU/tb
```

运行完整配置：

```bash
make CORE=m0     # 15 项测试
make CORE=m1a    # 22 项测试
make CORE=m1b    # 26 项测试
make CORE=m2     # 46 项测试
make CORE=m2s    # 35 项测试
make CORE=m3     # 56 项测试
make CORE=s3     # 4 项裸机测试
make CORE=s3s    # 3 项裸机测试（复用 s3 两例 + custom-0 等价性）
```

运行定向测试：

```bash
make CORE=m1b TESTCASE=test_loop_accumulate
make CORE=m2 TESTCASE=test_decouple_probe
make CORE=m2s TESTCASE=test_dot16_scalar
make CORE=m2  TESTCASE=test_dot16_vector
make CORE=m3 TESTCASE=test_job_decouple
make CORE=m3 TESTCASE=test_post_job_vec
make CORE=s3 TESTCASE=test_bare_boot
make CORE=s3s TESTCASE=test_custom0_is_nop
```

裸机工具链与仿真分开：

```bash
make -C tb/bare all     # 交叉编译探针，产出 tb/hex/bare_probe.*.hex
make -C tb/bare check   # 283 项装载器检查：ELF 事实、拒绝夹具、映像防漂移
```

每种配置使用独立的 `sim_build/<core>` 构建目录，避免旧 Verilator 二进制污染跨配置对比。

### 波形检查

测试框架默认启用 VCD。运行后可查看 `dump.vcd`，检查：

- 流水线 `valid`、bubble、flush 与 stall；
- forwarding 通路和 load-use 停顿；
- 向量队列占用、scoreboard 状态、ROB 退休与 lane 时序；
- M3 描述符取数、job FSM 转移、微操作生成与 `done` 写回。

## 仓库结构

```text
rtl/
  core_top.sv             M0 单周期基线
  core_m1.sv              M1 五级流水线（FORWARD=0/1）
  core_m2.sv              M2 解耦向量后端 + VECTOR_EN 两档（m2/m2s）
  core_m3.sv              M3 命令流控制器
tb/
  Makefile                配置选择与独立构建目录
  common.py               共享时钟、复位、hex 载入与断言辅助函数
  test_m0.py              15 项单周期测试
  test_m1a.py             22 项全停顿流水线测试
  test_m1b.py             26 项 forwarding 流水线测试
  test_m2.py              46 项解耦向量后端测试
  test_m2s.py             35 项纯标量档测试
  test_m3.py              56 项命令流测试
  test_s3.py              4 项裸机启动 + 描述符提交测试
  test_s3s.py             3 项纯标量裸机测试（导入 test_s3）
  bare/                   rv32im 交叉工具链：probe.c、link.ld、elf2img.py、装载器检查
  hex/                    64 个手写程序及逐行汇编说明
docs/
  m1-cycle-comparison.md  三核周期对比与气泡账
  m2-cycle-observation.md 向量时序、解耦与停顿行为
  m3-cycle-observation.md 描述符、job 周期模型与命令流 trace
  s2-cycle-comparison.md   参数化两档点积周期与加速比对账
  adr/                     体系结构决策记录
GLOSSARY.md                硬件与项目术语表
```

## 验证方法

- **架构观测缝**：测试只观察顶层时钟、复位、`pc`、寄存器堆与存储数组。
- **不绑定微架构实现**：stall、bubble、flush、queue 与 scoreboard 行为通过波形检查，不作为架构断言。
- **精确周期夹逼**：定向周期测试检查 `N−1` 周期终值尚未齐全、`N` 周期终值完整出现。
- **确定性 fixture**：程序采用手写编码，并记录预置数据、期望状态与周期推导。
- **证据可复现**：文档同时提供仿真命令、周期模型与 fixture 级期望状态。
- **带原理注释的 RTL**：模块与流水级注释使用中文解释硬件原理，并保留标准英文微架构术语。

## 路线图

当前 M0–M3 与档位二范围已完成。后续计划包括：

1. **裸机软件栈**——C 运行时、描述符提交与完成处理、int8 算子库，以及 MNIST MLP 端到端部署。
2. **可选 FPGA 上板**——综合、时序收敛、块 RAM 集成，并在 Tang Nano 20K 上验证。

## 文档

- [M1 周期对比](docs/m1-cycle-comparison.md)
- [M2 解耦向量后端](docs/m2-cycle-observation.md)
- [M3 命令流执行](docs/m3-cycle-observation.md)
- [档位二参数化周期对比](docs/s2-cycle-comparison.md)
- [Hex fixture 指南](tb/hex/README.md)
- [术语表](GLOSSARY.md)
- [自定义向量编码决策](docs/adr/0001-custom-vector-encoding.md)
- [命令流体系结构决策](docs/adr/0002-command-stream-execution.md)
- [参数化两档与 MUL 基线决策](docs/adr/0003-parameterized-tiers-mul-baseline.md)
- [裸机两档决策](docs/adr/0004-bare-metal-tiers.md)
- [描述符提交与地址宽度决策](docs/adr/0005-descriptor-submit-widths.md)

## 范围与限制

- m0/m1/m3 使用 13 条指令的 RV32I 子集；m2s/m2 仅额外实现 RV32M `MUL`，不含 `MULH`、除法与取余。
- s3/s3s 额外实现 `AUIPC`、`JALR`、`MUL`、`BLTU`、`BGEU`（`EXT_ISA=1`）；它们启动的 RV32IM 程序仍限于这条审计过的白名单。移位、`DIV`/`REM` 与 `MULH` 仍不实现。
- 不包含中断、异常与 CSR。
- 向量部分采用紧凑自定义编码，不兼容 RVV 1.0。
- m2s/m2 对比只是一个点积 kernel 的周期数比，不是频率、功耗或面积结果。
- M3 job 以排空串行方式生成微操作，优先保证 job 内周期行为确定，而非追求微操作间重叠。
- 软件通过轮询 `done` 检测完成；当前粗 barrier 下，轮询 LW 只在 job 完成后放行。
- 非法 `K`/`R` 不会触发 trap。8-bit 计数器是刻意的实现边界；m3 保持 256 字存储器，s3/s3s 通过 elaboration 参数加宽。向量 / job 的地址字段仍是 8 位页内偏移，因此 s3 上的向量访问在后续票加宽字段前仍局限在数据存储器前 256 字。
- Verilator 结果是周期精确的仿真数据，不是频率、功耗或面积指标。
- 仓库尚未指定 `LICENSE`。在适用法律例外之外进行再分发或复用前，请先取得作者许可。

## 参考与归因

- **第一参考架构**：[Google Coral NPU](https://github.com/google-coral/coralnpu)，Apache-2.0——发射 / 执行分离、指令队列、scoreboard、ROB 与面向配置的组织方式。
- **命令流参考**：ARM Ethos-U 与 NVIDIA NVDLA——描述符提交与硬件自主执行 job 的思想。
- **驱动研读参考**：Rockchip RKNPU——真实 NPU job 提交与驱动组织。
