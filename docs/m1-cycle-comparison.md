# M1 三核周期对比

本文件记录同一个基线程序 `tb/hex/loop.hex` 在三个核上的实测周期数与停顿
气泡账：

- **M0**：单周期核（`rtl/core_top.sv`）
- **M1a**：五级流水线 + 全停顿冒险处理（`rtl/core_m1.sv`，`FORWARD=0`）
- **M1b**：五级流水线 + forwarding（同一文件，`FORWARD=1`）

全部数值来自 Verilator 仿真；周期数由测试断言，BNE 决议沿与停顿拍数由同一
仿真的 VCD 逐拍核对。每个数字都能用文末命令重跑并复核。本文不含频率、功耗、
面积结论。

## 基线程序：`tb/hex/loop.hex`

| PC | 指令字 | 汇编 | 语义 |
| --- | --- | --- | --- |
| 0  | `00000093` | `ADDI x1, x0, 0`  | acc = 0 |
| 4  | `00500113` | `ADDI x2, x0, 5`  | counter = 5 |
| 8  | `00108093` | `ADDI x1, x1, 1`  | loop: acc++ |
| 12 | `FFF10113` | `ADDI x2, x2, -1` | counter-- |
| 16 | `FE011CE3` | `BNE x2, x0, -8`  | counter != 0 → 跳回 PC=8（目标 = 16 + (-8)） |
| 20 | `0000006F` | `JAL x0, 0`       | 自环（无 halt 硬件） |

动态指令数 = 2 条初始化 + 5 轮 × 3 条循环体 = **17 条**。最后一次写回发生在
第 16 条动态指令（第 5 轮 `ADDI x2`）；末条 `BNE` 不写寄存器，末条
`JAL x0, 0` 只是自环。

## 周期口径

**架构状态首次齐全**：从释放复位起数上升沿，到寄存器堆与 dmem 首次全部
等于期望终值——即最后一条改变架构状态的指令的生效沿。三个核都用这一口径，
数字可直接比较。

M0 另有一个历史口径「进入自环」：数到末条 BNE 执行完、pc 进入 PC=20 的
自环，为 **17**。两个口径都对，差的 1 拍就是末条 BNE 本身：16 是终值首次
齐全，17 是控制流进入自环。`tb/test_m0.py` 的 `test_cpi_baseline` 保留 17，
新增的 `test_loop_state_complete_cycle16` 校验 16，两个口径并存。

## 实测数据

| 核 | 周期数（首次齐全） | 动态指令数 | 填充 | 终点前停顿 | 冲刷惩罚 | 对账 |
| --- | --- | --- | --- | --- | --- | --- |
| M0 | **16** | 17 | — | — | — | 单周期：第 16 条写回即齐全 |
| M1a | **42** | 17 | 4 | 14 | 8 | 16 + 4 + 14 + 8 = 42 |
| M1b | **28** | 17 | 4 | 0 | 8 | 16 + 4 + 0 + 8 = 28 |

## 停顿气泡账

统一以理想流水线为基准：

- **理想周期数** = 最后写回指令的动态序号 L + 4 拍填充。本程序 L = 16，
  故理想 = **20**。
- **M1a 停顿气泡共 17**：首轮 `ADDI x1` 依赖初始化 `ADDI x1`（距离 2）停
  2 拍；每轮 `BNE x2, x0` 只依赖本轮 `ADDI x2`（距离 1），停 3 拍 × 5 轮
  = 15。合计 2 + 15 = 17。
- **冲刷惩罚**：5 次 BNE 中前 4 次 taken，每次 2 拍，第 5 次 x2 已为 0，
  不 taken、零惩罚。故 M1a / M1b 都是 4 × 2 = **8**。
- **对账**：M1a = 20 + 14 + 8 = 42；M1b = 20 + 0 + 8 = 28；
  差值 **42 − 28 = 14**。
- **14 是终点前消除的停顿气泡，不是 M1a 的全部 17 个**：末条 BNE 的 3 拍
  停顿不推迟最后一次写回（终值在 edge 42 已齐，BNE 到 edge 44 才决议），
  因而不计入差值。M1b 的 forwarding 把这些停顿全部接住，数据停顿为 0
  （loop 中没有 load-use）。

## 逐轮 trace

边沿（edge）从释放复位起编号，edge N 为第 N 个上升沿。写回沿指该指令的
寄存器写回生效沿；BNE 决议沿指 EX 级判定 taken / not-taken 的边沿。

### M1a（全停顿）

| 轮 | `ADDI x1` | `ADDI x2` | BNE 决议沿 | BNE 结果 |
| --- | --- | --- | --- | --- |
| 初始化 | d1 · edge 5 | d2 · edge 6 | — | — |
| 1 | d3 · edge 9 | d4 · edge 10 | edge 12 | taken（+2 冲刷） |
| 2 | d6 · edge 17 | d7 · edge 18 | edge 20 | taken（+2） |
| 3 | d9 · edge 25 | d10 · edge 26 | edge 28 | taken（+2） |
| 4 | d12 · edge 33 | d13 · edge 34 | edge 36 | taken（+2） |
| 5 | d15 · edge 41 | d16 · edge 42 | edge 44 | not taken（终点之后） |

消泡账：初始化后首轮 5 拍（d3 等 2 + BNE 等 3），之后每轮 3 拍，合计
5 + 4 × 3 = 17。终点 = d16 的 edge 42，故终点前是 14 拍。

### M1b（forwarding）

| 轮 | `ADDI x1` | `ADDI x2` | BNE 决议沿 | BNE 结果 |
| --- | --- | --- | --- | --- |
| 初始化 | d1 · edge 5 | d2 · edge 6 | — | — |
| 1 | d3 · edge 7 | d4 · edge 8 | edge 7 | taken（+2 冲刷） |
| 2 | d6 · edge 12 | d7 · edge 13 | edge 12 | taken（+2） |
| 3 | d9 · edge 17 | d10 · edge 18 | edge 17 | taken（+2） |
| 4 | d12 · edge 22 | d13 · edge 23 | edge 22 | taken（+2） |
| 5 | d15 · edge 27 | d16 · edge 28 | edge 27 | not taken（终点之前） |

M1b 的 BNE 不必等本轮 `ADDI x2` 写回：x2 的操作数由 EX/MEM→EX forwarding
从仍在本轮的 `ADDI x2`（EX/MEM 段）直接取到。BNE 恰好与 `ADDI x1` 的写回同沿
完成决议（edge 7 / 12 / 17 / 22 / 27；时间上的重合，不是依赖 x1）。d16 在
edge 28 写回，正好是理想 20 + 4 次 taken × 2 = 28。

## 三点必须讲清

1. **差值 14 ≠ M1a 的全部气泡 17。** 计数终点是最后一次写回（edge 42）；
   末条 BNE 的 3 拍停顿只影响 BNE 自己的决议沿（edge 44），不推迟终值，
   因此不进入差值。结论只能写「M1b 相对 M1a 消除 14 个终点前停顿气泡」，
   不得写成「消除全部气泡」。
2. **M0 的 16 与已发布的 17 是口径不同，不是数据冲突。** 17 是「进入自环」
   口径（含末条 BNE 的执行拍），16 是「架构状态首次齐全」口径。两个数都
   保留，已发布的 M0 基线记录 17 不改写。
3. **M1a（42）> M0（16）不是退步。** 流水线的收益在缩短关键路径（提高
   频率），Verilator 只能报周期数，不能报频率；M1a 的周期数代价来自 4 拍
   填充、14 个终点前停顿与 4 次 taken × 2 拍 = 8 拍冲刷惩罚。本文档不宣称
   任何对 M0 的加速比。

## 测量环境

- WSL2 Ubuntu-22.04，Linux 6.6.36.6-microsoft-standard-WSL2+
- Verilator 5.028（2024-08-21）
- cocotb 1.9.2，Python 3.10.12
- 测量日期：2026-11-28

## 复现方式

在仓库根目录：

```bash
cd tb

# M0：新口径 16（末拍终值齐全）
make CORE=m0 TESTCASE=test_loop_state_complete_cycle16

# M0：旧口径 17（进入自环）
make CORE=m0 TESTCASE=test_cpi_baseline

# M1a：全停顿，N=42
make CORE=m1a TESTCASE=test_loop_accumulate

# M1b：forwarding，N=28
make CORE=m1b TESTCASE=test_loop_accumulate
```

全量回归：

```bash
make CORE=m0    # 15 个测试
make CORE=m1a   # 22 个测试
make CORE=m1b   # 26 个测试
```

每档使用独立的 `sim_build/<core>` 构建目录，换档不会复用上一档的
Verilator 二进制。仿真会 dump `dump.vcd`；`id_stall`、各流水级 `valid` 与
PC 流可直接在波形里核对 bubble 与 flush 的位置。

## 用途声明

- 事实与证据分开：三档周期数与测试通过数由上述测试实跑产生；BNE 决议沿
  与 `id_stall` 拍数来自同一仿真的 VCD 逐拍核对（调试观测，不作断言）。
  M1 各档的精确周期断言采用「N−1 拍终值未齐、N 拍终值齐全」的两边夹逼，
  防止「跑够预算后结果碰巧对」；M0 新口径测试同样卡 15/16 边界，
  `test_cpi_baseline` 的 17 口径则以 pc 16→20 卡边界。
- M1 的量化结论只允许是「M1b 相对 M1a 消除 14 个终点前停顿气泡（实测）」。
  不写频率、功耗、面积，也不写对 M0 的加速比。
