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
内存中描述一层计算的数据结构（输入/权重/输出地址、维度、量化参数），由运行时填写、命令流状态机消费。字段格式在 M3 开工时定义。
_Avoid_: command buffer、命令包（指代本结构时）

**Command stream execution（命令流执行）**:
NPU 式工作模式：硬件状态机按描述符自动遍历存储完成整层计算，复用向量 MAC 通路，CPU 只提交与等待完成。参考 ARM Ethos-U 命令流与 NVIDIA NVDLA job 提交模型；业界通用 NPU 形态，非 Coral NPU 特征。
_Avoid_: 指令驱动（指代本模式时）

## Milestones

**M0**:
单周期 RV32I 子集核，手写指令 hex + cocotb 断言验证。目标是建立取指→译码→执行→写回的完整心智模型。

**M1**:
经典五级流水线里程碑，拆 M1a（全停顿冒险处理）与 M1b（加 forwarding）两步；同一程序与 M0 对比周期数。

**M2**:
解耦向量后端（指令队列 + 记分板 + 按序退休），即规划文档的档位一。VLEN=128、v0–v7、VLE32 / VSE32 / VMAC / VXOR 与 custom-0 编码已确认；队列 / ROB 深度均为 4，采用合并发射预算。四档回归与周期观测已闭环。

**M3**:
NPU 命令流模式：描述符 + 硬件状态机自主执行整层计算，档位三的硬件前置。描述符格式与完成通知方式此时才定。
