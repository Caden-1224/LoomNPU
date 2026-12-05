# M2 解耦向量后端周期观测

M2 = **M1b 标量前端 + 解耦（decoupled）向量后端**：向量指令在 ID 级发射进
深度 4 的 instruction queue 后，标量前端继续取指；后端单执行单元逐 lane 执行，
结果进深度 4 的 ROB 按序退休。VLEN=128（4×32bit lane），向量寄存器堆
v0–v7，共 4 条自定义指令。队列与 ROB 采用合并发射预算
`q_count + rob_count <= 4`，不是两个各自填满的 4 条目缓冲。

本文数据来自 Verilator 周期精确仿真：周期数由 cocotb 的两边夹逼断言实测，
发射沿、lane 窗口与退休沿由同一仿真的 VCD 复核。每个数字都可用文末命令重跑。
**这些数字不是频率、功耗、面积或加速比结论。**

## 1. 指令编码

opcode 固定为 custom-0 `7'b0001011`；字段复用 RV32I 的 I/S/R-type 布局，
**不是 RVV 1.0 兼容编码**。地址为字节地址，低 2 位按字对齐忽略。

| funct3 | 指令 | 布局与字段 | 语义 |
| --- | --- | --- | --- |
| `000` | VLE32 vd, imm(rs1) | I-type：`imm12[31:20]`、`rs1[19:15]`、`funct3[14:12]`、`vd[11:7]`、`opcode[6:0]` | `vd[i] = mem[rs1+imm+4i]` |
| `001` | VSE32 vs, imm(rs1) | S-type：`imm[11:5][31:25]`、`vs[24:20]`、`rs1[19:15]`、`funct3[14:12]`、`imm[4:0][11:7]`、`opcode[6:0]` | `mem[rs1+imm+4i] = vs[i]` |
| `010` | VMAC vd, vs1, vs2 | R-type：`funct7=0[31:25]`、`vs2[24:20]`、`vs1[19:15]`、`funct3[14:12]`、`vd[11:7]`、`opcode[6:0]` | `vd[i] += vs1[i] * vs2[i]`，32bit 回绕 |
| `011` | VXOR vd, vs1, vs2 | 同 R-type | `vd[i] = vs1[i] ^ vs2[i]`；`VXOR vd,vd,vd` 清零 |

lane i 打包在 `vregs[v][32*i +: 32]`，即 lane 0 在最低 32bit。v0 没有恒零
语义。逐行指令字与架构期望见 `tb/hex/README.md`。

## 2. 周期口径与前端等价性

**周期 N**：从释放复位起数上升沿，到 `regs + vregs + dmem` 首次全部等于
期望终值。测试先跑 N−1 拍确认尚未齐全，再跑 1 拍确认齐全。VSE 程序的 N
通常是最后一个 lane 的 dmem 写沿，而不是晚一拍的结果退休沿；计算程序的 N
则是 ROB 退休写 vregs 的沿。

M2 复用 M1b 的 26 项标量测试，其中 25 项有精确周期断言，另 1 项检查复位。
25 项的架构期望与 N 全部不变，证明挂载向量后端没有改变标量前端时序：

| fixture / 测试 | M1b N | M2 N | fixture / 测试 | M1b N | M2 N |
| --- | ---: | ---: | --- | ---: | ---: |
| smoke | 5 | 5 | loop | 28 | 28 |
| arith | 17 | 17 | raw_d2 | 7 | 7 |
| x0_write_discard | 6 | 6 | raw_d3 | 8 | 8 |
| raw | 8 | 8 | load_use | 10 | 10 |
| lwsw | 8 | 8 | branch_dep | 10 | 10 |
| lwsw_multi | 16 | 16 | branch_dep_nt | 9 | 9 |
| lwsw_neg | 9 | 9 | sw_data_dep | 8 | 8 |
| sw_nowrite | 7 | 7 | jal_link_dep | 8 | 8 |
| beq | 14 | 14 | flush_probe | 10 | 10 |
| bne | 12 | 12 | x0_nostall | 7 | 7 |
| jal_link | 6 | 6 | fwd_priority | 7 | 7 |
| lw_sw | 11 | 11 | fwd_d2 | 7 | 7 |
| lw_branch | 13 | 13 | | | |

`loop.hex` 两边都是 **28**：17 条动态指令、4 拍填充、4 次 taken×2 拍冲刷，
forwarding 消掉数据停顿。M2 没有把向量逻辑的等待强加给纯标量程序。

## 3. 向量 kernel 实测周期

| 程序 | 实测 N | 这个数证明了什么 |
| --- | ---: | --- |
| `vle_basic` | 7 | 单条 VLE：e2 发射、c3–c6 四个 lane、e7 退休写 vregs |
| `vle_offset` | 10 | 向量基址来自前一条 ADDI 时，ID 全停顿 2 拍后才允许发射 |
| `vle_two` | 11 | 第二条 VLE 在第一条执行期间 e3 已入队；后端按序接续，e11 退休 |
| `vse_basic` | 12 | VSE 的源 RAW 停 5 拍；N 取最后 lane 写 dmem 的 e12，不是退休 e13 |
| `vmac_single` | 26 | 三源 scoreboard 停顿 + 4 lane 乘加 + VSE 回存；结果 `{15,22,31,42}` |
| `vxor_zero` | 18 | `v1^v1=0` 的 RAW/WAW 停顿可观测；哨兵让最后一次零写入也能卡周期 |
| `vmac_raw_chain` | 24 | 相邻 VMAC 发射间隔 6 拍：依赖链不会被解耦自动加速 |
| `waw_probe` | 18 | 两条 VLE 写同一 vd 必须等前一条退休；终值虽对，周期不能提前 |
| `vmac_source_order` | 32 | vs1、vs2 分别作为最晚生产者时，漏查任一项都会读到旧值 |
| `queue_full` | 31 | 7 条独立 VLE 背靠背，合并预算满让第 5 条起排队 |
| `budget_combined` | 32 | 只看 q_count 的变异体会让尾部标量早一拍写回；合并预算被卡死 |
| `vec_flush` | 10 | taken 分支同拍的错误路径 VLE 不进队列；排空后无幽灵退休 |
| `mac_loop` | 55 | 两轮 dot-product + VSE + LW 回标量的完整闭环；x9 在 e55 写回 |
| `decouple_probe` | 16 | 8 条独立标量 ADDI 被向量窗口掩盖；串行化上界 22，省 6 拍 |
| `barrier_scalar_after_vec` | 19 | 三个 VLE 全部退休前，同址 SW 一直钉在 ID |
| `barrier_vec_after_scalar` | 10 | VLE 在 B_IDLE 等标量 SW 过 MEM，lane0 才读到新值 |
| `barrier_lw_after_vse` | 17 | VSE 退休前 LW 不能读；必须读到最后一个 lane 写入的 44 |

## 4. 解耦省拍账：16 对上界 22

`decouple_probe.hex` 先发射两条独立 VMAC，再执行 8 条独立标量 ADDI，最后
VSE 回存。实测 **N=16**。向量部分单独执行时 N_vec=14；若标量完全不能与
向量重叠，再串行接 8 条各 1 拍的 ADDI，上界为 `14 + 8 = 22`。

**22 − 16 = 6 拍**：串行化时间模型给 8 条独立 ADDI 各 1 拍，其中 6 拍被
向量 lane 窗口吸收，另外 2 拍把终点从向量部分单独运行的 e14 推到 e16。
逐拍形状如下（eN 为第 N 个上升沿，cN 为第 N 拍组合区间）：

| 拍 | 向量后端 | 标量写回沿 / 前端 |
| --- | --- | --- |
| e2 | VMAC1 发射 | VMAC1 在 ID，IF/ID 继续取指 |
| c3–c6 / e7 | VMAC1 lane0–3 / 退休写 v1 | x10 在 **e7** 写回 |
| e3 / c7–c10 / e11 | VMAC2 发射 / lane0–3 / 退休写 v4 | x11 **e8**、x12 **e9**、x13 **e10** |
| e12 | VSE 发射（sb[v1] 已清） | x14 **e11**、x15 **e12** |
| c13–c16 | VSE lane0–3，写 dmem[0..3] | x16 **e13**、x17 **e14** |
| e16 | dmem[3]=12，架构状态齐全 | 标量 PC 已连续推进到自环 |

**这不是加速比。** 标量 ISA 没有 MUL，不存在公平的标量 dot-product 基线；
这里比较的是同一 M2 程序的「允许重叠」与「强行串行」时间模型。标量 / 向量
两档同 kernel 对比属于后续档位二，M2 不宣称对任何基线的加速比。

重叠也不是无条件收益：ID 停顿会冻结整个前端。只有紧跟**无停顿发射**的
向量指令之后的独立标量算术能被掩盖；把标量放在 RAW 链后面，仍要等
scoreboard 放行。

## 5. 三类停顿形状

### 5.1 RAW 链：4 lane + 1 退休 + 1 可见性

`vmac_raw_chain` 的 scoreboard bit1 与发射沿：

| 事件 | 沿 | 说明 |
| --- | --- | --- |
| VXOR v1 发射 / 退休 | e2 / e7 | 置位 / 清位 |
| VMAC1 发射 / lane 窗口 / 退休 | e8 / c9–c12 / e13 | 重新置位，累加器写成 `{1,2,3,4}` |
| VMAC2 发射 / lane 窗口 / 退休 | e14 / c15–c18 / e19 | 写成 `{2,4,6,8}` |
| VSE 发射 / lane 写回 | e20 / c21–c24 | N=24 |

相邻 VMAC 发射间隔 **14 − 8 = 6 拍**：4 个 lane 周期、1 拍完成到退休、
1 拍退休到 ID 可见。最后 1 拍来自同步时序：清 scoreboard 的退休沿之后，
ID 要到下一拍才看到清位。依赖链的串行化是正确性代价，不是解耦要消除的东西。

### 5.2 双向 memory barrier

**标量→向量方向（`barrier_vec_after_scalar`，N=10）**：SW 在 c5 的 EX/MEM
段，后端在 c5 的 B_IDLE 看到 `mem_write`，不启动 VLE；c6 SW 已离开，
VLE lane0 才在 e5 已写入的 dmem[0] 上读到 55。否则 c5 组合读会拿到旧 0。

**向量→标量方向（`barrier_scalar_after_vec`，N=19）**：

| VLE | 发射 | lane 窗口 | 退休 / pending |
| --- | --- | --- | --- |
| v1 | e3 | c4–c7 | e8，3→2 |
| v2 | e4 | c8–c11 | e12，2→1 |
| v3 | e5 | c12–c15 | e16，1→0 |

SW 从 c6 起停在 ID；e16 pending 清 0 后，c17 才放行，e17 发射、e19 写
dmem[8]=99。没有 barrier 时 SW 会在 e8 写同址，VLE3 的 lane0 在 c12 就会
读到错误的 99。

**VSE→标量读方向（`barrier_lw_after_vse`，N=17）**：LW 在 ID 停 c9–c13，
VSE 在 e13 退休；LW e14 发射、c16 读 dmem[11]、e17 写 x2=44。barrier 覆盖
标量 LW 与 SW 两个方向，不只是防止同拍双写。

### 5.3 合并预算满：队列弹出不等于释放预算

`queue_full` 的发射与退休：

| 指令 | 发射沿 | lane 窗口 | 退休沿 | ID 停顿 |
| --- | --- | --- | --- | --- |
| VLE1–4 | e2 / e3 / e4 / e5 | c3–c6 / c7–c10 / c11–c14 / c15–c18 | e7 / e11 / e15 / e19 | 无 |
| VLE5 | e8 | c19–c22 | e23 | c6–c7，2 拍 |
| VLE6 | e12 | c23–c26 | e27 | c9–c11，3 拍 |
| VLE7 | e16 | c27–c30 | e31 | c13–c15，3 拍 |

VLE1 在 e6 完成时只是从队列弹入 ROB：q=3、rob=1，总在飞仍是 4，所以
VLE5 在 c7 继续停；直到 e7 退休才释放一个预算槽。若只查 q_count，第 5 条
会早一拍发射。单后端饱和会隐藏这个发射沿差异，因此另有
`budget_combined`：7 条 VLE 后接 13 条独立 ADDI，真实 RTL 的最后一条标量
在 e32 写回；q-only 变异体会提前到 e31，被第 31 拍断言抓住。

## 6. `mac_loop`：波形校准的 55 拍

两轮 dot-product 的 acc = `{1×1+5×2, 2×1+6×2, 3×1+7×2, 4×1+8×2}`
= `{11,14,17,20}`。

| 阶段 | 关键沿 | 结果 |
| --- | --- | --- |
| 初始化 | VXOR e6 发射 / e11 退休 | v3=0 |
| 第一轮 | VLE1 e7/e15、VLE2 e8/e19 发射/退休 | 两个 chunk 就绪 |
| 第一轮 VMAC | c9–c19 停，e20 发射 / e25 退休 | 第一轮 RAW 等待 |
| 第一轮分支 | BNE e25 taken | 错误路径 VSE 被冲刷 |
| 第二轮 | VLE1 e27/e32、VLE2 e28/e36 发射/退休 | 第二组 chunk |
| 第二轮 VMAC | c29–c36 停，e37 发射 / e42 退休 | v3={11,14,17,20} |
| 收尾 VSE | e43 发射、e44–e47 写、e48 退休 | dmem[16..19]=acc |
| 回标量 | LW 停 c44–c48，e52/e53/e54/e55 写回 | x6..x9=11/14/17/20 |

N=55 由 VCD 逐沿校准；测试仍以架构状态卡 54/55 边界。本文只记录实测 55，
不把任何粗略量级或手算参考当作最终数据。

## 7. 测量环境与复现

- WSL2 Ubuntu-22.04，Linux `6.6.36.6-microsoft-standard-WSL2+`
- Verilator **5.028**（2024-08-21）
- cocotb **1.9.2**，Python **3.10.12**
- 测量日期：**2026-12-05**
- clean 回归：m0 **15/15**（1752.02 ns）、m1a **22/22**（3660.02 ns）、
  m1b **26/26**（3320.03 ns）、m2 **44/44**（7420.04 ns）；均 0 fail、
  0 skip，构建与仿真日志无 warning。

在仓库根目录执行（WSL 内）：

```bash
cd tb
rm -rf sim_build/m0 sim_build/m1a sim_build/m1b sim_build/m2
make CORE=m0     # 15/15
make CORE=m1a    # 22/22
make CORE=m1b    # 26/26
make CORE=m2     # 44/44
```

单条复跑示例：

```bash
make CORE=m2 TESTCASE=test_decouple_probe
make CORE=m2 TESTCASE=test_mac_loop
make CORE=m2 TESTCASE=test_vmac_raw_chain
make CORE=m2 TESTCASE=test_barrier_scalar_after_vec
make CORE=m1b TESTCASE=test_loop_accumulate
make CORE=m2 TESTCASE=test_loop_accumulate
```

每档使用独立的 `sim_build/<core>`。仿真生成 `dump.vcd`；队列计数、scoreboard、
ROB done/retire、lane 窗口与标量 PC 可在波形中复核，但这些内部信号不作为
测试断言。

## 8. 诚实边界

- 周期数仅是仿真口径；没有频率、功耗、面积、IPC 或上板性能结论。
- M2 唯一的量化收益声明是 `decouple_probe` 相对串行化时间模型的 6 拍重叠；
  不是加速比，也不与 M0/M1 的周期数做性能排名。
- 依赖链 RAW/WAW、memory barrier 与发射预算造成的停顿是保证正确性的代价；
  解耦消除的是无依赖标量空等向量完成的时间，不是所有停顿。
- 后端单执行单元、逐 lane 4 拍、全量 memory barrier 与合并预算都是明确简化；
  多 lane、多执行单元、地址重叠检测不在 M2 范围内。
