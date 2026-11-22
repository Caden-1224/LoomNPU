# M0 周期基线

本文件记录 M0 单周期核的第一批实测周期数。M1a/M1b 将复用同一程序
`tb/hex/loop.hex` 做对比；数据为 Verilator 仿真周期数，不含频率 / 功耗，
跑通前不宣称任何加速比。

## 基线程序：`tb/hex/loop.hex`

| PC | 指令字 | 汇编 | 语义 |
| --- | --- | --- | --- |
| 0  | `00000093` | `ADDI x1, x0, 0`  | acc = 0 |
| 4  | `00500113` | `ADDI x2, x0, 5`  | counter = 5 |
| 8  | `00108093` | `ADDI x1, x1, 1`  | loop: acc++ |
| 12 | `FFF10113` | `ADDI x2, x2, -1` | counter-- |
| 16 | `FE011CE3` | `BNE x2, x0, -8`  | counter != 0 → 跳回 PC=8（目标 = 16 + (-8)） |
| 20 | `0000006F` | `JAL x0, 0`       | 自环（无 halt 硬件） |

动态指令数 = 2 条初始化 + 5 轮 × 3 条循环体 = **17 条**。

## 实测数据

| 指标 | 数值 | 来源 |
| --- | --- | --- |
| 进入自环所需周期数 | **17** | `test_cpi_baseline` 断言：第 16 周期末 pc=16，第 17 周期末 pc=20 |
| 动态指令数 | 17 | 上表手算 |
| CPI | **1.0** | 17 周期 / 17 条指令 |
| 最终架构状态 | x1=5、x2=0 | `test_cpi_baseline` 断言 |

第 18 周期起核在 PC=20 的自环里空转，架构状态不再变化；这正是
「单周期每周期退休一条指令」的可观测证据。

## 测量环境

- WSL2 Ubuntu-22.04
- Verilator 5.028（源码安装，`/usr/local/bin/verilator`）
- cocotb 1.9.2（系统 Python 3.10）
- 测量日期：2026-11-22

## 复现方式

Windows 侧：

```
wsl.exe -d Ubuntu-22.04 --cd /mnt/d/Desktop/LoomNPU/tb -- make TESTCASE=test_cpi_baseline
```

WSL 内：

```
cd /mnt/d/Desktop/LoomNPU/tb && make TESTCASE=test_cpi_baseline
```

全量回归：同一目录直接 `make`。

## 用途声明

- M1a/M1b 复用 `loop.hex` 对比周期数，计算流水线相对 M0 的加速比。
- 本文数据是 Verilator 仿真周期数，不包含频率、功耗等上板指标（规划边界）。
- 事实与证据分开：以上数值由 `test_cpi_baseline` 实测产生，不是估算。
