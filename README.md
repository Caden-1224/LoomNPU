# LoomNPU

借鉴 Google Coral NPU 解耦思想的简化自研 RISC-V 标量核 + 精简向量单元（建设中）。用小步可验证的里程碑走通「标量核 → 五级流水线 → 解耦向量后端 → NPU 式命令流」的硬件实现，并逐步配套裸机软件栈。

> 本项目是个人学习性的简化实现，不是 Coral NPU 的复现或分支。

## 当前进度：M0 单周期核

- RV32I 子集 13 条指令：ADD / SUB / AND / OR / XOR / SLT / ADDI / LUI / LW / SW / BEQ / BNE / JAL
- Harvard 式指令 ROM + 数据 RAM，32×32bit 寄存器堆，x0 硬连线零
- 单周期组织，CPI = 1；无流水线、停顿、forwarding
- cocotb 定向回归 14 个用例全部通过
- 周期基线：`loop.hex` 动态 17 条指令，17 个周期进入自环，CPI = 1.0（Verilator 仿真周期数，不含频率 / 功耗）

## 目录

```text
rtl/core_top.sv      # 单周期核（唯一 RTL 模块）
tb/test_m0.py        # cocotb 定向测试
tb/hex/              # 手写指令 hex 程序与逐行说明
tb/Makefile          # 仿真入口
```

## 仿真

环境：WSL2 Ubuntu-22.04、Verilator 5.x、cocotb 1.9.x、Python 3.10。

```bash
cd tb
make
```

跑单个测试：

```bash
cd tb
make TESTCASE=test_cpi_baseline
```

仿真会生成 VCD 波形（`dump.vcd`），可用 GTKWave 或 Surfer 打开。

## 路线

- M0：单周期 RV32I 子集核（当前）
- M1：经典五级流水线 + 冒险处理，与 M0 对比周期数
- M2：解耦向量后端（指令队列 + 记分板 + 按序退休）
- M3：NPU 式命令流执行（描述符 + 硬件状态机）
