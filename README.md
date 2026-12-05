# LoomNPU

**以 Google 开源 Coral NPU 为参考架构的 RISC-V 标量核 + 向量加速单元与裸机软件栈（建设中）**

![ISA](https://img.shields.io/badge/ISA-RV32I-blue?style=flat-square)
![RTL](https://img.shields.io/badge/RTL-SystemVerilog-purple?style=flat-square)
![Sim](https://img.shields.io/badge/sim-Verilator%205.028-orange?style=flat-square)
![Tests](https://img.shields.io/badge/cocotb-63%20tests-green?style=flat-square)
![Milestone](https://img.shields.io/badge/milestone-M1-success?style=flat-square)

从一条指令一个周期开始，用每一步都能仿真验证的方式，走到发射-执行分离向量后端：

> **M0 单周期 → M1 五级流水线 → M2 发射-执行分离向量后端 → M3 NPU 式命令流**

每个里程碑都有可复现的 cocotb 回归、精确周期断言与中文原理注释；所有周期数都是
Verilator 实跑数据，不写频率、功耗、面积结论。本项目是个人学习性的简化实现，
不是 Coral NPU 的复现或分支。

> **第一参考架构：Google 开源 Coral NPU（`google-coral/coralnpu`，Apache-2.0）。**
> 吸收其发射-执行分离组织（指令队列 + 记分板 + ROB）与配置化多档思想；
> M3 命令流形态参考 ARM Ethos-U / NVIDIA NVDLA。

## 当前进度

| 里程碑 | 内容 | 状态 | 验证 |
| --- | --- | --- | --- |
| **M0** | 单周期 RV32I 子集核（13 条指令） | ✅ 完成 | 15 个 cocotb 测试，CPI = 1.0 |
| **M1** | 五级流水线：M1a 全停顿 / M1b forwarding | ✅ 完成 | 63 个测试全绿，三核周期对比落盘 |
| **M2** | 发射-执行分离向量后端（指令队列 + 记分板 + 按序退休） | 进行中（01–05 完成，43/43） | — |
| **M3** | NPU 式命令流（描述符 + 硬件状态机） | 规划中 | — |

## 微架构一览

M1 把 M0 的单周期执行拆成五级流水；M1a 用全停顿保证正确，M1b 加入两条
forwarding 路径，把数据停顿收窄到 load-use 一格。

```text
         ┌──────┐   ┌──────┐   ┌────────────┐   ┌──────┐   ┌──────┐
   pc ──▶│  IF  │──▶│  ID  │──▶│     EX     │──▶│ MEM  │──▶│  WB  │──▶ regs
         │ 取指 │   │ 译码 │   │ ALU / 分支 │   │ 访存 │   │ 写回 │
         └──────┘   └──┬───┘   └─────▲──────┘   └──────┘   └──────┘
                       │             │
                       │             └── EX/MEM→EX、MEM/WB→EX forwarding
                       └───────────────── hazard 检测：M1a 全停顿 / M1b 仅 load-use
```

- **M0**：单周期基线核，原样保留在 `rtl/core_top.sv`，一条指令一个周期。
- **M1a**：ID 级检测 RAW，生产者仍在 EX/MEM/WB 就停顿并注入 bubble；分支与
  JAL 在 EX 决议，taken 时冲刷 IF/ID 与 ID/EX，固定 2 拍惩罚。
- **M1b**：EX 入口两条 forwarding 路径覆盖 ALU 操作数、分支比较与 store data；
  ID 读另有 MEM/WB→ID 旁路。唯一保留的数据停顿是 load-use（1 拍）。
- 同一套 testbench 与架构断言覆盖三个核，换核只改 `make CORE=<core>`。

## 实测数据

同一条 `tb/hex/loop.hex`（17 条动态指令）、同一测试缝、同一周期口径
（架构状态首次齐全）：

| 核 | 周期数 | 测试数 | 气泡账 |
| --- | ---: | ---: | --- |
| M0 单周期 | **16** | 15 | 单周期：第 16 条写回即齐全（「进入自环」口径为 17） |
| M1a 全停顿 | **42** | 22 | 4 拍填充 + 14 个终点前停顿 + 4×2 拍冲刷 |
| M1b forwarding | **28** | 26 | 4 拍填充 + 4×2 拍冲刷；数据停顿为 0 |

**M1b 相对 M1a 消除 14 个终点前停顿气泡（实测）**。M1a 周期数高于 M0 是预期
现象：流水线的收益在缩短关键路径（频率），Verilator 只能报周期数；本项目不宣称
对 M0 的加速比。完整气泡账、逐轮 trace 与复现命令见
[`docs/m1-cycle-comparison.md`](docs/m1-cycle-comparison.md)。

## 快速开始

环境：WSL2 Ubuntu-22.04、Verilator 5.x、cocotb 1.9.x、Python 3.10。

```bash
cd tb

make CORE=m0     # 单周期基线：15 个测试
make CORE=m1a    # 五级流水全停顿：22 个测试
make CORE=m1b    # 五级流水 + forwarding：26 个测试
```

跑单个测试：

```bash
make CORE=m1b TESTCASE=test_loop_accumulate
```

每档使用独立的 `sim_build/<core>` 构建目录，换档不会复用上一档的 Verilator
二进制。仿真会生成 `dump.vcd`，可观察 bubble、flush、`id_stall` 与各级 `valid`。

## 仓库结构

```text
rtl/
  core_top.sv            M0 单周期核（冻结的对比基线）
  core_m1.sv             M1 五级流水核（FORWARD=0 全停顿 / 1 forwarding）
tb/
  Makefile               CORE 选档与独立构建目录
  common.py              三核共享 helper（时钟 / 载入 hex / 复位 / 周期计数）
  test_m0.py             15 个单周期定向测试
  test_m1a.py            22 个全停顿流水测试
  test_m1b.py            26 个 forwarding 流水测试
  hex/                   25 个手写 hex 程序 + 逐行汇编说明
docs/
  m1-cycle-comparison.md 三核周期对比、气泡账与逐轮 trace
```

## 设计原则

- **唯一测试缝**：只通过核顶层接口（`clk` / `rst` + 顶层存储数组）观测，测试只断言
  架构状态与精确周期数；stall / bubble / flush / forwarding 是内部实现，用波形看，
  不做断言。
- **周期数两边夹逼**：每个测试先跑 N−1 拍确认终值未齐，再跑 1 拍确认齐全，杜绝
  「跑够预算后结果碰巧对」。
- **事实与证据分开**：文档里的周期数、气泡数全部来自实跑；未验证的结论不写入。
- **教学型注释**：RTL 按流水级分段，每个模块/级头部用中文讲原理，术语保留英文原文；
  刻意的简化用 `ponytail:` 标明天花板与升级路径。

## 路线图

- **M2 · 发射-执行分离向量后端**：指令队列 + 记分板 + 按序退休；标量前端发射后继续取指，
  不等待向量指令完成。
- **M3 · NPU 式命令流**：运行时提交描述符，硬件状态机自主完成整层计算，复用向量
  MAC 通路。

## 文档

- [M1 三核周期对比](docs/m1-cycle-comparison.md)
- [hex 测试程序逐行说明](tb/hex/README.md)

## 设计参考

- 第一参考架构：Google 开源 Coral NPU（Apache-2.0）——发射-执行分离、指令队列 + 记分板 + ROB、配置化多档、小容量片上存储
- M3 命令流形态参考：ARM Ethos-U / NVIDIA NVDLA（Apache-2.0）
- 真实 NPU 驱动阅读参考：Rockchip RKNPU

## 边界声明

- 个人学习项目，以 Google 开源 Coral NPU 为参考架构，吸收其发射-执行分离思想，不是其复现、分支或背书项目。
- 只报告 Verilator 仿真周期数，不包含频率、功耗、面积等上板指标。
- 指令集为 RV32I 子集（13 条），不含中断、异常、CSR、JALR 与移位指令。
