# LoomNPU

以 Google 开源 Coral NPU 为第一参考架构、吸收其发射-执行分离思想的自研 RISC-V 标量核 + 精简向量单元，及配套裸机软件栈。单人边做边学项目，本文档定义项目的统一用词。

## Language

**LoomNPU**:
项目名（织机隐喻：经线纬线交错＝解耦执行，织出有序布＝按序退休）。核心方法：**以 Google 开源 Coral NPU（`google-coral/coralnpu`，Apache-2.0）为第一参考架构**，吸收其发射-执行分离组织与配置化多档思想，自主实现简化版 RISC-V 标量核 + 向量加速单元，并配套裸机软件栈。对外描述统一为「以 Google 开源 Coral NPU 为第一参考架构的 RISC-V 标量核 + 向量加速单元，支持 NPU 式命令流执行」，名字保留但不宣称是独立 NPU。
_Avoid_: 独立 NPU、NPU 加速器（指代本项目整体时）、Coral NPU 复现/分支

**Decoupled（解耦）**:
标量前端发射向量指令后不等待其完成、继续取指执行；向量后端独立执行，结果按程序序退休。本项目不做乱序执行。
_Avoid_: 乱序、out-of-order（本项目明确不含寄存器重命名/发射队列）

**Custom vector extension（自定义向量扩展）**:
已确认的精简向量指令集：VLEN=128（4×32bit lane）、v0–v7、VLE32 / VSE32 / VMAC / VXOR 四条指令；custom-0 编码，非 RVV 1.0 兼容，经内联汇编访问。逐字段布局与微架构参数见 ADR-0001。
_Avoid_: RVV、标准向量扩展、RVV intrinsics

**MUL**:
RV32M 最小子集中的一条指令：opcode `0110011`、funct7=`0000001`、funct3=`000`，结果为 `rs1 × rs2` 的低 32 位，回绕、无饱和、无标志位。m2s/m2 共享，EX 单周期完成；低 32 位乘积与有符号 / 无符号解释无关。MULH/DIV/REM 不在当前范围。
_Avoid_: 完整 RV32M（当前只实现 MUL）

**m2s / 纯标量档**:
同一份 `rtl/core_m2.sv` 在 `VECTOR_EN=0` 下的 elaboration 配置：保留 M1b 五级标量前端并共享 `MUL`，向量后端在 generate 分支中剥离。测试不观测 `vregs`；`loop.hex` 仍为 28 拍。
_Avoid_: 独立标量核文件（m2s 与 m2 同源）

**加速比（周期数比口径）**:
同一 kernel、同一数据、同一结果地址在两档下的实测周期数之比。本项目的 16 元素点积为 `N_scalar / N_vector = 182 / 92 ≈ 1.98×`；只表示 Verilator 仿真周期数，不表示频率、功耗或面积收益。
_Avoid_: 性能提升 X×、加速 X×（没有「周期数比」限定时）

**Lane（通道）**:
向量寄存器中并行处理的一个 32bit 元素。M2 的 VLEN=128，因此有 4 个 lane；lane i 位于 `vregs[v][32*i +: 32]`。
_Avoid_: 通道（术语统一用 lane）

**Instruction queue（指令队列）**:
解耦前端与后端的 FIFO。M2 深度 4；向量指令在 ID 发射入队后，标量前端继续取指，后端按序消费队头。
_Avoid_: 发射队列（本项目不做乱序发射）

**Scoreboard（记分板）**:
记录向量寄存器是否有未退休写的 8bit 表。M2 在发射时置位目的 vd、退休时清除；向量指令的源或目的命中就在 ID 停顿，防止 RAW/WAW。
_Avoid_: 依赖表（统一用 scoreboard）

**ROB（reorder buffer，重排序缓冲）**:
暂存已完成向量结果、按程序序退休的队列。M2 深度 4；单后端按序完成，所以 ROB 暂不真正重排，但「队头 done 才退休、退休才写 vregs」的结构与规则已实现。
_Avoid_:  retire queue（本项目用 ROB）

**Retire（退休）**:
指令的结果正式成为架构状态的一步。M2 中 ROB 队头 done 时退休：写 vregs、清 scoreboard；VSE 只完成 dmem 写入，不写 vregs。
_Avoid_: 完成（complete 是后端执行完，不等于退休）


**Descriptor（描述符）**:
内存中描述一层计算的数据结构，由运行时填写、命令流状态机消费。本项目采用 6 字 matvec 描述符：in_base / w_base / out_base / K / R / done，均为 32bit 字，地址按字节计；字段契约见 ADR-0002。
_Avoid_: command buffer、命令包（指代本结构时）

**Command stream execution（命令流执行）**:
NPU 式工作模式：硬件状态机按描述符自动遍历存储完成整层计算，复用向量 MAC 通路，CPU 提交 job；等待期间独立标量算术/分支可前进，访存与程序向量受 barrier 限制。M3 已实现；参考 ARM Ethos-U 命令流与 NVIDIA NVDLA job 提交模型，业界通用 NPU 形态，非 Coral NPU 特征。
_Avoid_: 指令驱动（指代本模式时）

**VSTART**:
启动命令流 job 的自定义指令，采用 custom-0 opcode、funct3=100、I-type 布局，rd 字段为 0；以 rs1 + imm 给出描述符字节地址。
_Avoid_: 启动向量指令（它不进入向量 instruction queue）

**VRED**:
把向量寄存器的四个 lane 求和并写成一个输出字的内部微操作，没有 ISA 编码。它复用既有后端与 ROB，不构成独立计算数据通路。
_Avoid_: 归约指令（本项目没有对外暴露的 VRED 编码）

**Job**:
从一次描述符提交到 done 置位的硬件自主执行过程，包含描述符取数与按行生成的向量微操作；不等同于单条向量指令。
_Avoid_: 命令包、一次 VLE（指代完整 job 时）

**Done flag**:
描述符第 5 个字表示的完成标志，由软件写 0、硬件在 job 完成后写 1，供软件轮询。
_Avoid_: 中断状态（当前完成通知采用轮询，不用中断）

## Milestones

**M0**:
单周期 RV32I 子集核，手写指令 hex + cocotb 断言验证。目标是建立取指→译码→执行→写回的完整心智模型。

**M1**:
经典五级流水线里程碑，拆 M1a（全停顿冒险处理）与 M1b（加 forwarding）两步；同一程序与 M0 对比周期数。

**M2**:
解耦向量后端（指令队列 + 记分板 + 按序退休），即规划文档的档位一。VLEN=128、v0–v7、VLE32 / VSE32 / VMAC / VXOR 与 custom-0 编码已确认；队列 / ROB 深度均为 4，采用合并发射预算。四档回归与周期观测已闭环。M2 当时「不宣称加速比」的前提是标量 ISA 无 `MUL`、没有公平基线；档位二补上 `MUL` 后该前提消除，历史记录不改写。

**M3**:
NPU 命令流模式：描述符 + 硬件状态机自主执行整层计算，档位三的硬件前置。VSTART、6 字 matvec 描述符、VRED 与 done 轮询已实现，五档 clean 回归 15 / 22 / 26 / 44 / 56 全绿；实测数据见 `docs/m3-cycle-observation.md`。

**档位二**:
在 M2 同一份 RTL 上用 `VECTOR_EN` 参数生成 m2s / m2 两档，并补共享标量 `MUL`。16 元素点积实测 m2s N=182、m2 N=92，周期数比约 1.98×；六档 clean 回归 15 / 22 / 26 / 46 / 35 / 56 = 200 全绿。数据与复现见 `docs/s2-cycle-comparison.md`，决策见 ADR-0003。
