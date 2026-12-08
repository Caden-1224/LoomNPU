"""M3 命令流核的 cocotb 定向测试。

M3 复用 M2 的标量前端与解耦向量后端，本文件前 44 项测试与 test_m2.py
逐字相同：架构期望与精确周期数一字不改，是「挂 job FSM 没有扰动既有
通路」的强断言。H 节验证空 job 的提交/取数/上报；I 节验证定长单行 matvec、
VRED 内部归约，以及程序用 SW 写描述符的驱动提交形态；J 节验证 R=4/R=3
的行循环泛化（K=4）；K 节验证 K=8 块循环与背靠背双 job；L 节验证冲刷优先、
job 级标量重叠与 job 后向量通路复用。

唯一测试缝与 M0/M1/M2 相同：core_top 顶层接口 clk / rst 加上顶层数组
（regs / imem / dmem / pc / vregs）。测试只断言架构状态——程序执行后的
寄存器堆、向量寄存器、数据存储与精确周期数；job FSM 内部状态只用波形看。

周期口径（spec 锁死）：释放复位起数上升沿，到 regs/dmem 首次全部等于期望
终值。每个测试先跑 N-1 拍确认终值尚未齐全，再跑 1 拍确认齐全（两边夹逼，
防「跑够预算碰巧对」）。空 job 的 N-1 检查点是 x5=0、done=1；matvec 的
N-1 检查点是 done/x5=1、y 已写但 x6=0。周期推导逐条写在 docstring 里，
均为手工计算，不依赖 ISS。

驱动与观测的 helper 在 common.py（五个核共用），换核只改 Makefile 的 CORE。
M2 的 VLE32 / VSE32 经指令队列 → 逐 lane 后端 → ROB 按序退休；VMAC/VXOR
补齐计算通路；双向 memory barrier 保持标量与向量访存的 dmem 程序序。
M3 在此基础上增加命令流控制，不改变这些既有规则。

ponytail: 整文件复制 test_m2.py 是刻意近路：44 项必须与 M2 逐字一致，才能充当
「前端与向量后端时序未被命令流逻辑扰动」的强断言；天花板是 fixture 或期望
修正要两处同步，升级路径是抽共享测试模块。文中沿用 M1b 原文的「02 票」均指
M1 阶段的 02 票（M1a 流水线）；M2 的向量测试集中在 D/E/F/G 节，M3 的
命令流测试在 H–L 节。
"""

import cocotb

from common import boot_fresh as boot
from common import boot as boot_keep
from common import boot_fresh
from common import (
    check_dmem,
    check_regs,
    check_vregs,
    do_reset,
    read_reg,
    run_cycles,
)


# ---------------------------------------------------------------------------
# A. 复用 02 票的全部 fixture（架构期望不变，周期预算按 forwarding 重推）
# ---------------------------------------------------------------------------

@cocotb.test()
async def test_smoke(dut):
    """ADDI x1,x0,42 + JAL 自环（smoke.hex）：x1=42、x0=0。

    周期推导：d1 第 1 拍进 IF，无依赖，第 5 拍在 WB 写回；d2 是 JAL 自环，
    比 d1 年轻，不影响 d1。N = 1 + 4 = 5（与 M1a 相同）。
    """
    await boot(dut, "smoke.hex")

    await run_cycles(dut, 4)
    assert read_reg(dut, 1) == 0, "第 4 拍 x1 不应已写回"
    await run_cycles(dut, 1)
    check_regs(dut, {0: 0, 1: 42})


@cocotb.test()
async def test_arith_logic_imm(dut):
    """算术/逻辑/立即数定向测试（arith.hex，逐行期望见 hex/README.md）。

    周期推导：全部依赖由 forwarding 接住，没有 load-use。d4 SUB 的 x1 来自 d1
    （距离 3），由 MEM/WB→ID 旁路在 ID 锁存时取到新值，零停顿；d13 SLT
    的 x12 来自 d12（距离 1），EX/MEM→EX forwarding，零停顿。d13 在 edge17
    写 x13=1；d14 在 edge18 写 x14=0，与初值相同，不改变架构状态。
    按「状态首次齐全」口径 N = 13 + 4 = 17（M1a 为 23）。
    """
    await boot(dut, "arith.hex")

    await run_cycles(dut, 16)
    assert read_reg(dut, 13) == 0, "第 16 拍 x13 不应已写回"
    await run_cycles(dut, 1)
    check_regs(dut, {
        1: 20, 2: 12, 3: 32, 4: 0xFFFFFFF8,
        5: 4, 6: 28, 7: 24, 8: 0, 9: 1,
        10: 0x12345000, 11: 0xFFFFFFFF, 12: 1, 13: 1, 14: 0,
    })


@cocotb.test()
async def test_x0_write_discard(dut):
    """x0 写丢弃（x0.hex）：I-type 与 R-type 各写一次，regs[0] 恒 0。

    周期推导：d2 写 x2=3 在 edge6 让架构状态首次齐全，N = 2 + 4 = 6。
    d3/d4 对 x0 的写在 edge7/edge8 被写守卫丢弃；额外跑到 edge10 再复核
    一次，证明两条 x0 写都没有副作用。x0 不参与冒险，没有停顿。
    """
    await boot(dut, "x0.hex")

    await run_cycles(dut, 5)
    assert read_reg(dut, 2) == 0, "第 5 拍 x2 不应已写回"
    await run_cycles(dut, 1)
    check_regs(dut, {0: 0, 1: 7, 2: 3})

    await run_cycles(dut, 4)  # 跑到 edge10，覆盖两次 x0 写回尝试
    check_regs(dut, {0: 0, 1: 7, 2: 3})


@cocotb.test()
async def test_reset_initial_state(dut):
    """复位后确定性初始状态，且复位后的第一拍没有残影 writeback。

    先跑 12 拍让 arith.hex 的非零状态落地，再复位：pc=0、regs 全 0；
    随后第一拍（edge1）只允许取指，不允许任何 pipeline register 的旧内容
    写回——再查一遍 regs 全 0，pc 前进到 4。
    """
    await boot(dut, "arith.hex")
    await run_cycles(dut, 12)
    assert read_reg(dut, 1) == 20, "复位前应已执行程序"

    await do_reset(dut)
    assert int(dut.pc.value) == 0, "复位后 pc 必须为 0"
    for i in range(32):
        assert read_reg(dut, i) == 0, f"复位后 x{i} 必须为 0"

    await run_cycles(dut, 1)
    for i in range(32):
        assert read_reg(dut, i) == 0, f"复位后第一拍不应有残影写回（x{i}）"
    assert int(dut.pc.value) == 4, "复位后第一拍取指，pc 应前进到 4"


@cocotb.test()
async def test_raw_dependency_chain(dut):
    """背靠背 RAW 依赖链（raw.hex）：全部 forwarding，零停顿。

    周期推导：d1→d2→d3→d4 三对距离 1 的依赖分别由 EX/MEM→EX 接住；
    d4 写 x3=9 在 edge8。N = 4 + 4 = 8（M1a 为 17）。
    """
    await boot(dut, "raw.hex")

    await run_cycles(dut, 7)
    assert read_reg(dut, 3) == 0, "第 7 拍 x3 不应已写回"
    await run_cycles(dut, 1)
    check_regs(dut, {1: 3, 2: 6, 3: 9})


@cocotb.test()
async def test_lw_sw_roundtrip(dut):
    """LW/SW 往返（lwsw.hex）：dmem[4]=42、x3=42，imem 不被改写。

    周期推导：d3 SW 的 x1（距离 2）与 x2（距离 1）都由 forwarding 接住，dmem[4]
    在 edge6 写入；d4 LW 的地址 x2 来自 d2（距离 2），MEM/WB→EX forwarding；
    x3 在 edge8 写回。N = 4 + 4 = 8（M1a 为 11）。
    """
    await boot(dut, "lwsw.hex")

    await run_cycles(dut, 7)
    assert read_reg(dut, 3) == 0, "第 7 拍 x3 不应已写回"
    await run_cycles(dut, 1)
    check_regs(dut, {3: 42})
    check_dmem(dut, {4: 42})
    # Harvard 独立性：SW 只写 dmem，不能碰到同一字索引的指令 ROM。
    # imem[4] 是 PC=16 的 JAL 指令 0000006F；若共享存储会被 42 覆盖。
    assert int(dut.imem[4].value) == 0x0000006F, "SW 不应改写指令 ROM"


@cocotb.test()
async def test_lw_sw_multiple_words(dut):
    """多字往返（lwsw_multi.hex）：索引 0 / 2 / 100 互不串位。

    周期推导：三个 SW 的数据/地址依赖与三条 LW 的地址依赖都由 forwarding 接住，
    无停顿。最后写回的 d12（LW x9）在 edge16 生效。N = 12 + 4 = 16
    （M1a 为 25）。
    """
    await boot(dut, "lwsw_multi.hex")

    await run_cycles(dut, 15)
    assert read_reg(dut, 9) == 0, "第 15 拍 x9 不应已写回"
    await run_cycles(dut, 1)
    check_dmem(dut, {0: 11, 100: 22, 2: 33})
    check_regs(dut, {7: 11, 8: 22, 9: 33})


@cocotb.test()
async def test_lw_negative_offset(dut):
    """负偏移 LW（lwsw_neg.hex）：x3=20，LW x4,-4(x3) 读回 dmem[4]=77。

    周期推导：d3 SW 的 x2（距离 1）由 forwarding 接住；d5 LW 的 x3 来自 d4
    （距离 1），EX/MEM→EX forwarding，x4 在 edge9 写回。N = 5 + 4 = 9（M1a 为 15）。
    """
    await boot(dut, "lwsw_neg.hex")

    await run_cycles(dut, 8)
    assert read_reg(dut, 4) == 0, "第 8 拍 x4 不应已写回"
    await run_cycles(dut, 1)
    check_regs(dut, {4: 77})
    check_dmem(dut, {4: 77})


@cocotb.test()
async def test_sw_does_not_write_register(dut):
    """SW 无写回副作用（sw_nowrite.hex）：x16 保持 99，dmem[4]=5。

    周期推导：d4 SW 的 x2 来自 d3（距离 1），EX/MEM→EX forwarding，零停顿；
    SW 在 MEM 级写 dmem，dmem[4] 在 edge7 生效（比同序号寄存器写回早一拍）。
    N = 7（M1a 为 10）。
    """
    await boot(dut, "sw_nowrite.hex")

    await run_cycles(dut, 6)
    assert int(dut.dmem[4].value) == 0, "第 6 拍 dmem[4] 不应已写入"
    await run_cycles(dut, 1)
    assert read_reg(dut, 16) == 99, f"SW 误写 x16={read_reg(dut, 16)}"
    check_regs(dut, {1: 5, 2: 0})
    check_dmem(dut, {4: 5})


@cocotb.test()
async def test_beq_taken_and_not_taken(dut):
    """BEQ 两方向（beq.hex）：相等 +8 跳过 x3=111；不等顺序执行到 x7=777。

    周期推导：d3 BEQ 的 x1/x2 全由 forwarding 接住，零停顿，EX 在 edge4 决议
    taken，edge5 冲刷（+2）；目标从 edge6 重新取指。第二次 BEQ 的 x6 来自
    前一条 ADDI（距离 1），forwarding 后不 taken、零惩罚。d8 ADDI x7 在 edge14
    写回。N = 8 + 4 + 2 = 14（M1a 为 20）。
    """
    await boot(dut, "beq.hex")

    await run_cycles(dut, 13)
    assert read_reg(dut, 7) == 0, "第 13 拍 x7 不应已写回"
    await run_cycles(dut, 1)
    check_regs(dut, {3: 0, 4: 222, 5: 5, 6: 6, 7: 777})


@cocotb.test()
async def test_bne_taken_and_not_taken(dut):
    """BNE 两方向（bne.hex）：不等 +8 跳过 x3=111；相等顺序执行到 x5=555。

    周期推导：d3 BNE 的 x1/x2 由 forwarding 接住，零停顿，EX 在 edge4 决议
    taken，edge5 冲刷（+2）；目标从 edge6 取指。第二次 BNE（x1,x1）
    不 taken；d6 ADDI x5 在 edge12 写回。N = 6 + 4 + 2 = 12（M1a 为 15）。
    """
    await boot(dut, "bne.hex")

    await run_cycles(dut, 11)
    assert read_reg(dut, 5) == 0, "第 11 拍 x5 不应已写回"
    await run_cycles(dut, 1)
    check_regs(dut, {3: 0, 4: 222, 5: 555})


@cocotb.test()
async def test_jal_link_value(dut):
    """JAL 链接值 = PC+4（jal_link.hex）：PC=4 的 JAL x2,+8 写 x2=8。

    周期推导：JAL 的链接值走正常写回路径，edge6 写 x2=8；JAL 在 edge4
    冲刷（+2）并跳到 PC=12，目标自环不再改架构状态。N = 2 + 4 = 6
    （与 M1a 相同）。
    """
    await boot(dut, "jal_link.hex")

    await run_cycles(dut, 5)
    assert read_reg(dut, 2) == 0, "第 5 拍 x2 不应已写回"
    await run_cycles(dut, 1)
    check_regs(dut, {1: 0, 2: 8})


@cocotb.test()
async def test_loop_accumulate(dut):
    """循环累加（loop.hex）：5 轮后 x1=5、x2=0；M1b 精确周期 N=28。

    周期推导（终点 = 最后写回指令，第 16 条动态指令「第 5 轮 ADDI x2」）：
      理想 = 16 + 4 = 20；
      每条依赖都由 forwarding 接住，没有数据停顿；
      4 次 taken BNE × 2 = 8 拍冲刷惩罚（第 5 次不 taken）。
      N = 20 + 8 = 28。
    对账：M1a = 42，差 14 = 终点前消除的 14 个停顿气泡（M1a 共 17 个，
    末条 BNE 的 3 个在终点之后，不计入）。
    之后自环 JAL 只反复冲刷、不再写回，跑 10 拍复核架构状态不变（排空）。
    """
    await boot(dut, "loop.hex")

    await run_cycles(dut, 27)
    assert read_reg(dut, 2) == 1, "第 27 拍 x2 还是第 4 轮的值"
    assert read_reg(dut, 1) == 5
    await run_cycles(dut, 1)
    check_regs(dut, {1: 5, 2: 0})

    await run_cycles(dut, 10)  # 排空：自环不再产生写回
    check_regs(dut, {1: 5, 2: 0})


# ---------------------------------------------------------------------------
# B. 02 票新增的 hazard/flush fixture：M1b 下只剩 load-use 与冲刷
# ---------------------------------------------------------------------------

@cocotb.test()
async def test_raw_distance2(dut):
    """RAW 距离 2（raw_d2.hex）：生产者与消费者隔 1 条无关指令，零停顿。

    PC=0  ADDI x1,x0,7
    PC=4  ADDI x2,x0,0   （无关）
    PC=8  ADD  x3,x1,x1  （消费者，距生产者 2）

    周期推导：d3 在 EX 时 d1 已在 MEM/WB，由 MEM/WB→EX forwarding 取 x1=7；
    d3 在 edge7 写回 x3=14。N = 3 + 4 = 7（M1a 为 9）。
    """
    await boot(dut, "raw_d2.hex")

    await run_cycles(dut, 6)
    assert read_reg(dut, 3) == 0, "第 6 拍 x3 不应已写回"
    await run_cycles(dut, 1)
    check_regs(dut, {3: 14})


@cocotb.test()
async def test_raw_distance3(dut):
    """RAW 距离 3（raw_d3.hex）：生产者在 MEM/WB，ID 旁路接住，零停顿。

    PC=0  ADDI x1,x0,7
    PC=4  ADDI x2,x0,0
    PC=8  ADDI x4,x0,1
    PC=12 ADD  x3,x1,x1  （消费者，距生产者 3）

    周期推导：d4 在 ID 那一拍生产者在 MEM/WB；下一拍消费者进 EX 时生产者
    已离开流水线，EX 入口两条 forwarding 路径都接不到，改由 ID 的 MEM/WB→ID 旁路
    在锁存时取 x1=7。d4 在 edge8 写回 x3=14。N = 4 + 4 = 8（M1a 为 9：
    M1a 在这里停 1 拍，M1b 用旁路消掉）。
    """
    await boot(dut, "raw_d3.hex")

    await run_cycles(dut, 7)
    assert read_reg(dut, 3) == 0, "第 7 拍 x3 不应已写回"
    await run_cycles(dut, 1)
    check_regs(dut, {3: 14})


@cocotb.test()
async def test_load_use(dut):
    """load-use（load_use.hex）：LW 结果被紧跟的 ADD 消费，停 1 拍。

    PC=0  ADDI x1,x0,42
    PC=4  ADDI x2,x0,64
    PC=8  SW   x1,0(x2)   -> dmem[16]=42
    PC=12 LW   x3,0(x2)   -> x3=42
    PC=16 ADD  x4,x3,x0   （LW 结果距离 1）

    周期推导：d3 SW 的数据/地址依赖由 forwarding 接住；d4 LW 无冒险，edge8 写 x3；
    d5 ADD 在 ID 命中 EX 段的 LW（id_load_use），停 1 拍，等 d4 进 MEM/WB
    后由 MEM/WB→EX forwarding 接住，edge10 写 x4=42。N = 5 + 4 + 1 = 10
    （M1a 为 15）。
    """
    await boot(dut, "load_use.hex")

    await run_cycles(dut, 9)
    assert read_reg(dut, 4) == 0, "第 9 拍 x4 不应已写回"
    await run_cycles(dut, 1)
    check_regs(dut, {3: 42, 4: 42})
    check_dmem(dut, {16: 42})


@cocotb.test()
async def test_branch_operand_dep_taken(dut):
    """分支操作数依赖 + taken（branch_dep.hex）：先 forwarding、再比较。

    程序见 tb/hex/README.md：PC=8 的 BEQ x1,x2 目标 PC=16，PC=12 被跳过。

    周期推导：d3 BEQ 的 x1/x2 分别来自 d1（距离 2）与 d2（距离 1），
    forwarding 后零停顿；EX 在 edge4 决议 taken，edge5 冲刷（+2）。目标从 edge6
    取指，实际执行第 4 条（取指槽位 d5）在 edge10 写回 x4=222。
    N = 4 + 4 + 2 = 10（M1a 为 13）。
    """
    await boot(dut, "branch_dep.hex")

    await run_cycles(dut, 9)
    assert read_reg(dut, 4) == 0, "第 9 拍 x4 不应已写回"
    await run_cycles(dut, 1)
    check_regs(dut, {3: 0, 4: 222})


@cocotb.test()
async def test_branch_operand_dep_not_taken(dut):
    """分支操作数依赖 + not-taken（branch_dep_nt.hex）：不跳则顺序执行。

    PC=4 改为 ADDI x2,x0,6，BEQ x1,x2,+8 不成立：PC=12 与 PC=16 都执行。

    周期推导：d3 BEQ 依赖 forwarding、零停顿，EX 在 edge4 判定不 taken、零冲刷；
    d4 ADDI x3 在 edge8、d5 ADDI x4 在 edge9 写回。N = 5 + 4 = 9
    （M1a 为 12）。
    """
    await boot(dut, "branch_dep_nt.hex")

    await run_cycles(dut, 8)
    assert read_reg(dut, 4) == 0, "第 8 拍 x4 不应已写回"
    await run_cycles(dut, 1)
    check_regs(dut, {3: 111, 4: 222})


@cocotb.test()
async def test_sw_store_data_dep(dut):
    """SW 存储数据依赖（sw_data_dep.hex）：store data 来自前一条指令。

    PC=0  ADDI x2,x0,16  （地址）
    PC=4  ADDI x1,x0,42  （store data，距离 1）
    PC=8  SW   x1,0(x2)  -> dmem[4]=42
    PC=12 LW   x3,0(x2)  -> x3=42
    PC=16 JAL  x0,0

    周期推导：d3 SW 的 x1 来自 d2（距离 1），EX 入口 forwarding 后随 EX/MEM 带到
    MEM，edge6 写 dmem[4]；d4 LW 的 x2 来自 d1（距离 3），ID 旁路接住，
    x3 在 edge8 写回。N = 4 + 4 = 8（M1a 为 11）。
    """
    await boot(dut, "sw_data_dep.hex")

    await run_cycles(dut, 7)
    assert read_reg(dut, 3) == 0, "第 7 拍 x3 不应已写回"
    await run_cycles(dut, 1)
    check_regs(dut, {3: 42})
    check_dmem(dut, {4: 42})


@cocotb.test()
async def test_jal_link_dep(dut):
    """JAL 链接值被后续指令消费（jal_link_dep.hex）。

    PC=0  JAL x2,+8       -> x2=4（链接值 0+4），跳到 PC=8
    PC=4  ADDI x1,x0,99   -> 被跳过
    PC=8  ADD x3,x2,x0    （消费链接值）
    PC=12 JAL x0,0

    周期推导：JAL 在 EX 决议 taken，edge3 冲刷（+2），目标从 edge4 取指；
    目标在 ID 那一拍 JAL 已在 MEM/WB，MEM/WB→ID 旁路取 x2=4，零停顿。
    x3 在 edge8 写回。N = 2 + 4 + 2 = 8（M1a 为 9：M1a 的 1 拍停顿被
    旁路消掉）。
    """
    await boot(dut, "jal_link_dep.hex")

    await run_cycles(dut, 7)
    assert read_reg(dut, 3) == 0, "第 7 拍 x3 不应已写回"
    await run_cycles(dut, 1)
    check_regs(dut, {1: 0, 3: 4})


@cocotb.test()
async def test_flush_kills_side_effects(dut):
    """flush 副作用探针（flush_probe.hex）：错误路径不得写寄存器或 dmem。

    程序见 tb/hex/README.md：PC=8 的 BEQ x1,x2 目标 PC=20，跳过 PC=12/16；
    错误路径是一条 ADDI x3 与一条 SW，目标是 ADDI x4。SW 故意存 x1=1：
    存被杀的 x3 即使漏杀也写 0，架构上看不出差别。

    周期推导：d3 BEQ 由 forwarding 接住、零停顿，EX 在 edge4 决议 taken，edge5
    冲刷（+2），ID 与 IF 里的两条错误路径指令被杀死；目标从 edge6 取指，
    实际执行第 4 条在 edge10 写回 x4=222。N = 4 + 4 + 2 = 10（M1a 为 13）。
    """
    await boot(dut, "flush_probe.hex")

    await run_cycles(dut, 9)
    assert read_reg(dut, 4) == 0, "第 9 拍 x4 不应已写回"
    await run_cycles(dut, 1)
    check_regs(dut, {1: 1, 2: 1, 3: 0, 4: 222})
    assert int(dut.dmem[0].value) == 0, "错误路径的 SW 不得写 dmem"


@cocotb.test()
async def test_x0_source_no_stall(dut):
    """x0 作为源寄存器不触发停顿/forwarding（x0_nostall.hex）。

    PC=0  ADDI x0,x0,99   （写 x0 被丢弃）
    PC=4  ADD  x1,x0,x0   （读 x0）
    PC=8  ADDI x2,x0,7    （读 x0，让「无停顿」在架构状态上可见）
    PC=12 JAL  x0,0

    说明：本 fixture 比 02 票文字多一条 ADDI x2——若只写 x1=0，早写晚写
    架构状态都一样，精确周期断言没有观测量。x2=7 让停顿与否可区分。
    周期推导：x0 不参与冒险，三条都无停顿，d3 在 edge7 写回 x2=7。
    N = 3 + 4 = 7（与 M1a 相同；若误把 x0 写者当生产者触发停顿，N 会变大）。
    """
    await boot(dut, "x0_nostall.hex")

    await run_cycles(dut, 6)
    assert read_reg(dut, 2) == 0, "第 6 拍 x2 不应已写回"
    await run_cycles(dut, 1)
    check_regs(dut, {0: 0, 1: 0, 2: 7})


# ---------------------------------------------------------------------------
# C. M1b 新增定向 fixture：forwarding 优先级、两条路径与 load-use 三形态
# ---------------------------------------------------------------------------

@cocotb.test()
async def test_forwarding_priority(dut):
    """forwarding newest-first（fwd_priority.hex）：连续两条写同一 rd，取新值。

    PC=0  ADDI x1,x0,1
    PC=4  ADDI x1,x0,2   （覆盖前一条）
    PC=8  ADD  x2,x1,x0

    周期推导：d3 在 EX 时，d2（值 2）在 EX/MEM、d1（值 1）在 MEM/WB，
    两条路径同时命中 x1；EX/MEM 更年轻，必须取 2。零停顿，d3 在 edge7
    写回 x2=2。N = 3 + 4 = 7（若优先级反了会拿到 1）。
    """
    await boot(dut, "fwd_priority.hex")

    await run_cycles(dut, 6)
    assert read_reg(dut, 2) == 0, "第 6 拍 x2 不应已写回"
    await run_cycles(dut, 1)
    check_regs(dut, {1: 2, 2: 2})


@cocotb.test()
async def test_forwarding_memwb_path(dut):
    """MEM/WB→EX 路径单独生效（fwd_d2.hex）：距离 2，零停顿。

    PC=0  ADDI x1,x0,9
    PC=4  ADDI x2,x0,1   （无关，保证消费者只依赖距离 2 的生产者）
    PC=8  ADD  x3,x1,x1

    周期推导：d3 在 EX 时 d1 在 MEM/WB，由 MEM/WB→EX forwarding 取 x1=9；
    d3 在 edge7 写回 x3=18。N = 3 + 4 = 7。
    """
    await boot(dut, "fwd_d2.hex")

    await run_cycles(dut, 6)
    assert read_reg(dut, 3) == 0, "第 6 拍 x3 不应已写回"
    await run_cycles(dut, 1)
    check_regs(dut, {3: 18})


@cocotb.test()
async def test_load_use_store_data(dut):
    """load-use（LW→SW 存储数据）+ 两字往返（lw_sw.hex）。

    PC=0  ADDI x1,x0,42
    PC=4  ADDI x2,x0,16      （基址）
    PC=8  SW   x1,0(x2)      -> dmem[4]=42
    PC=12 LW   x3,0(x2)      -> x3=42
    PC=16 SW   x3,4(x2)      （store data 紧跟 LW，停 1 拍）-> dmem[5]=42
    PC=20 LW   x4,4(x2)      -> x4=42
    PC=24 JAL  x0,0

    周期推导：d3 SW 的依赖由 forwarding 接住，edge6 写 dmem[4]；d4 LW 在 edge8
    写 x3；d5 SW 在 ID 命中 EX 段的 LW，停 1 拍后由 MEM/WB→EX forwarding 拿到
    x3=42，edge9 写 dmem[5]；d6 LW 的地址 x2 已写回，MEM 级读到新值，
    edge11 写 x4=42。N = 6 + 4 + 1 = 11（无那 1 拍会是 10）。
    """
    await boot(dut, "lw_sw.hex")

    await run_cycles(dut, 10)
    assert read_reg(dut, 4) == 0, "第 10 拍 x4 不应已写回"
    await run_cycles(dut, 1)
    check_regs(dut, {3: 42, 4: 42})
    check_dmem(dut, {4: 42, 5: 42})


@cocotb.test()
async def test_load_use_branch(dut):
    """load-use（LW→分支比较）+ taken flush（lw_branch.hex）。

    PC=0  ADDI x1,x0,42
    PC=4  ADDI x2,x0,16
    PC=8  SW   x1,0(x2)      -> dmem[4]=42
    PC=12 LW   x3,0(x2)      -> x3=42
    PC=16 BEQ  x3,x1,+8      （比较紧跟 LW，停 1 拍；taken，跳到 PC=24）
    PC=20 ADDI x5,x0,111     （错误路径探针，必须为 0）
    PC=24 ADDI x4,x0,222     （目标）
    PC=28 JAL  x0,0

    周期推导：d4 LW 在 edge8 写 x3；d5 BEQ 在 ID 命中 EX 段的 LW，停 1 拍，
    等 d4 进 MEM/WB 后由 forwarding 拿到 x3=42 再比较；EX 在 edge8 决议 taken，
    edge8 的冲刷沿杀死 IF/ID 与 ID/EX 里的错误路径指令（目标在下一拍重新
    取指）；目标 ADDI x4 在 edge13 写回。N = 6 + 4 + 1 + 2 = 13。
    """
    await boot(dut, "lw_branch.hex")

    await run_cycles(dut, 12)
    assert read_reg(dut, 4) == 0, "第 12 拍 x4 不应已写回"
    await run_cycles(dut, 1)
    check_regs(dut, {3: 42, 4: 222, 5: 0})
    check_dmem(dut, {4: 42})


# ---------------------------------------------------------------------------
# D. M2 02 票：VLE32 定向（指令队列 / 记分板 / ROB 全链路）与向量状态复位
# ---------------------------------------------------------------------------

@cocotb.test()
async def test_vle_basic(dut):
    """VLE32 单条（vle_basic.hex）：4 个连续字进 vregs[1]，前端照常前进。

    时序模型：VLE 宽装载 **1 拍搬 4 字**（同拍完成），计算/存储仍 4 拍。
      e2 发射（队列压入 + scoreboard[1] 置位 + 预算 1）
      c3 后端 B_IDLE 看到队头，四条 lane 同拍组合读出 dmem[0..3]，
         be_wide_load=1 → e3 同拍压 ROB + 弹出
      c4 ROB 队头 done → e4 写 vregs[1] 并清 scoreboard[1]
    N = 4：跑 3 拍 vregs[1] 仍为 0（e3 只压 ROB），第 4 拍终值齐全。
    """
    await boot(dut, "vle_basic.hex")
    for i, v in enumerate([1, 2, 3, 4]):
        dut.dmem[i].value = v

    await run_cycles(dut, 3)
    check_vregs(dut, {1: 0})
    await run_cycles(dut, 1)
    check_vregs(dut, {
        0: 0, 1: 0x00000004000000030000000200000001,
        2: 0, 3: 0, 4: 0, 5: 0, 6: 0, 7: 0,
    })
    check_regs(dut, {i: 0 for i in range(32)})
    check_dmem(dut, {0: 1, 1: 2, 2: 3, 3: 4})


@cocotb.test()
async def test_vle_offset(dut):
    """VLE32 偏移 + 标量基址冒险（vle_offset.hex）：基址来自 ADDI，ID 停 2 拍。

    dmem 预置 [6..9] = {10,20,30,40}；程序：
      PC=0  01000093  ADDI x1, x0, 16
      PC=4  0080810B  VLE32 v2, 8(x1)   （字索引 (16+8)>>2 = 6）
      PC=8  0000006F  JAL x0, 0

    逐拍推导：
      ADDI：c1 IF / c2 ID / c3 EX / c4 MEM / e5 WB（x1=16）
      VLE ：c2 IF；c3 ID 时 ADDI 在 ID/EX → vec_addr_hazard 停 1，e3 冻结
            c4 ID 时 ADDI 在 EX/MEM → 再停 1，e4 冻结
            c5 ID 时 ADDI 在 MEM/WB，ID 旁路取 x1=16，算字索引 6 → e5 发射
      后端：c6 一拍完成（宽装载同拍读 dmem[6..9]）→ e6 压 ROB
      退休：e7 写 vregs[2]。N = 7：跑 6 拍 vregs[2] 仍 0，第 7 拍齐。
    """
    await boot(dut, "vle_offset.hex")
    for i, v in enumerate([10, 20, 30, 40]):
        dut.dmem[6 + i].value = v

    await run_cycles(dut, 6)
    check_vregs(dut, {2: 0})
    await run_cycles(dut, 1)
    check_vregs(dut, {
        0: 0, 1: 0,
        2: 0x000000280000001E000000140000000A,
        3: 0, 4: 0, 5: 0, 6: 0, 7: 0,
    })
    check_regs(dut, {1: 16})
    check_dmem(dut, {6: 10, 7: 20, 8: 30, 9: 40})


@cocotb.test()
async def test_vle_two(dut):
    """两条 VLE32 背靠背（vle_two.hex）：第二条在第一条执行期间就已入队。

    dmem 预置 [0..3]={1,2,3,4}、[4..7]={5,6,7,8}；程序：
      PC=0  0000008B  VLE32 v1, 0(x0)
      PC=4  0100010B  VLE32 v2, 16(x0)
      PC=8  0000006F  JAL x0, 0

    逐拍推导：
      VLE1：c1 IF / c2 ID / e2 发射（队列 1 条、置 sb[1]）
      VLE2：c2 IF / c3 ID，vd=2 未占用、预算 1<4、rs1=x0 无冒险
            → e3 发射（队列 2 条、置 sb[2]）——第一条还在执行，队列已 2 条
      后端：宽装载每条 1 拍——VLE1 c3 完成（e3 压 ROB）、VLE2 c4 完成
            （e4 压 ROB）。单执行单元按序，第二条仍要等前一拍腾出。
      退休：VLE1 e4 写 vregs[1]；VLE2 e5 写 vregs[2]。
    N = 5：跑 4 拍 vregs[1] 已齐、vregs[2] 仍 0，第 5 拍全齐。
    """
    await boot(dut, "vle_two.hex")
    for i, v in enumerate([1, 2, 3, 4, 5, 6, 7, 8]):
        dut.dmem[i].value = v

    await run_cycles(dut, 4)
    check_vregs(dut, {1: 0x00000004000000030000000200000001, 2: 0})
    await run_cycles(dut, 1)
    check_vregs(dut, {
        0: 0, 1: 0x00000004000000030000000200000001,
        2: 0x00000008000000070000000600000005,
        3: 0, 4: 0, 5: 0, 6: 0, 7: 0,
    })
    check_regs(dut, {i: 0 for i in range(32)})
    check_dmem(dut, {0: 1, 4: 5, 7: 8})


# ---------------------------------------------------------------------------
# E. M2 03 票：VSE32 向量存储与双向 memory barrier（dmem 程序序）
# ---------------------------------------------------------------------------


@cocotb.test()
async def test_vse_basic(dut):
    """VSE32 单条（vse_basic.hex）：v4 的 4 个 lane 写进 dmem[8..11]。

    目的寄存器用 v4 而不是票面的 v1：VSE 是 S-type 布局，若地址误用 I-type
    立即数，rs2（向量源号）会混进偏移——v1 的 +1 字节在字对齐下不跨字，
    看不出错；v4 的 +4 会把字索引抬到 9，必然暴露。这是本测试的构造保证。

    dmem 预置 [0..3]={5,6,7,8}，目标区 [8..11]=0：
      PC=0  0000020B  VLE32 v4, 0(x0)
      PC=4  0240100B  VSE32 v4, 32(x0)   （字索引 32>>2 = 8）
      PC=8  0000006F  JAL x0, 0

    逐拍推导：
      VLE：c1 IF / c2 ID / e2 发射（sb[4] 置位、pending=1）
           c3 一拍完成（e3 压 ROB），e4 退休清 sb[4]
      VSE：c2 IF / c3 ID；vd 无（存储），查源 sb[v4]=1 → 停 c3/c4
           （e4 退休，c5 才看到 0）→ e5 发射（pending=1）
      后端：c6 启动，lane0 在启动拍 c6 写 dmem[8]（e6），lane1/2/3 在
            c7/c8/c9 写 dmem[9]/[10]/[11]（e7/e8/e9）
      e9 结果（is_store，result=0）压 ROB、队列弹出；e10 退休（不写 vregs）
    **周期口径陷阱：N = 最后一个 lane 的 dmem 写沿 e9，不是退休沿 e10**
    ——e8 时 dmem[11] 仍为 0，e9 四个字齐全。N = 9。
    """
    await boot(dut, "vse_basic.hex")
    for i, v in enumerate([5, 6, 7, 8]):
        dut.dmem[i].value = v

    await run_cycles(dut, 8)
    check_dmem(dut, {8: 5, 9: 6, 10: 7})
    assert int(dut.dmem[11].value) == 0, "第 8 拍 dmem[11] 不应已写入"
    await run_cycles(dut, 1)
    check_dmem(dut, {0: 5, 1: 6, 2: 7, 3: 8, 8: 5, 9: 6, 10: 7, 11: 8})
    check_vregs(dut, {
        0: 0, 1: 0, 2: 0, 3: 0,
        4: 0x00000008000000070000000600000005,
        5: 0, 6: 0, 7: 0,
    })
    check_regs(dut, {i: 0 for i in range(32)})


@cocotb.test()
async def test_barrier_scalar_after_vec(dut):
    """标量 SW 不得越过更早的向量访存（barrier_scalar_after_vec.hex）。

    预置 dmem[0..3]={1,2,3,4}、[4..7]={5,6,7,8}、[8..11]={7,7,7,7}；程序：
      PC=0  06300093  ADDI x1, x0, 99
      PC=4  0000008B  VLE32 v1, 0(x0)
      PC=8  0100010B  VLE32 v2, 16(x0)
      PC=12 0200018B  VLE32 v3, 32(x0)
      PC=16 02102023  SW x1, 32(x0)   （与 VLE3 同址，安全值）
      PC=20 0000006F  JAL x0, 0

    逐拍推导：
      ADDI：c1 IF / e5 WB（x1=99）
      VLE1/2/3：IF c2/c3/c4，ID c3/c4/c5，依次发射 e3/e4/e5
                （pending 1→2→3）
      后端：三条线都读 (x0)，无基址冒险，e3/e4/e5 依次入队；
            宽装载每条 1 拍——VLE1 c4 完成、VLE2 c5、VLE3 c6；
            退休 e5/e6/e7（pending 3→2→1→0，e7 清零）
      SW：c5 IF / c6 ID 起被 id_mem_barrier 停住（pending≠0；e7 清 0、
          c8 才看到）→ e8 发射 / EX c9 / MEM c10，dmem[8]=99 写 e10
      N = 10（SW 的 MEM 写沿）。
    **无 barrier 必错的推导**：SW 不停则 ID c6 / EX c7 / MEM c8，dmem[8]=99
    写 e8；VLE3 的 lane0 在 c12 读 dmem[8] 得 99 → v3 lane0=99 ≠ 7，断言
    失败。目标地址故意选在第三条 VLE 的范围（不是第一条），让 SW 的自然
    写沿早于向量读沿——这是「去掉 barrier 必红」的构造保证。
    """
    await boot(dut, "barrier_scalar_after_vec.hex")
    for i, v in enumerate([1, 2, 3, 4, 5, 6, 7, 8, 7, 7, 7, 7]):
        dut.dmem[i].value = v

    await run_cycles(dut, 9)
    assert int(dut.dmem[8].value) == 7, "第 9 拍 SW 不应已写 dmem[8]"
    check_vregs(dut, {
        1: 0x00000004000000030000000200000001,
        2: 0x00000008000000070000000600000005,
        3: 0x00000007000000070000000700000007,
    })
    await run_cycles(dut, 1)
    check_regs(dut, {1: 99})
    check_dmem(dut, {8: 99, 9: 7, 10: 7, 11: 7})


@cocotb.test()
async def test_barrier_vec_after_scalar(dut):
    """向量 VLE 不得越过仍在飞的标量 SW（barrier_vec_after_scalar.hex）。

    dmem 全零（boot 先清空）；程序：
      PC=0  03700093  ADDI x1, x0, 55
      PC=4  00102023  SW x1, 0(x0)     （dmem[0]=55）
      PC=8  0000008B  VLE32 v1, 0(x0)  （与 SW 同址）
      PC=12 0000006F  JAL x0, 0

    逐拍推导：
      ADDI：c1 IF / c2 ID / c3 EX / c4 MEM / e5 WB（x1=55）
      SW：c2 IF / c3 ID（store data 距离 1，EX forwarding）/ EX c4 / MEM c5，
          dmem[0]=55 写 e5
      VLE：c3 IF / c4 ID，记分板/预算/基址都无冲突 → e4 发射（pending=1）
      后端：c5 想启动，门看到 ex_mem 里是 SW（mem_write）→ 在 B_IDLE 等；
            c6 ex_mem 已是 bubble → 宽装载一拍读 dmem[0]=55（e5 已写）；
            e6 压 ROB，e7 退休写 v1
      N = 7：跑 6 拍 vregs[1] 仍 0，第 7 拍齐。
    **无门必错的推导**：后端 c5 起步则 lane0 在 c5 组合读 dmem[0]，而 SW 的
    写在 e5（c5 末）才生效 → 读到 0，v1 lane0=0 ≠ 55，断言失败。
    """
    await boot(dut, "barrier_vec_after_scalar.hex")

    await run_cycles(dut, 6)
    check_vregs(dut, {1: 0})
    await run_cycles(dut, 1)
    check_vregs(dut, {
        0: 0, 1: 0x00000000000000000000000000000037,
        2: 0, 3: 0, 4: 0, 5: 0, 6: 0, 7: 0,
    })
    check_regs(dut, {1: 55})
    check_dmem(dut, {0: 55})


@cocotb.test()
async def test_barrier_lw_after_vse(dut):
    """标量 LW 必须读到更早 VSE 写入的值（barrier_lw_after_vse.hex）。

    父 spec US20 的「VSE 后 LW 同址」探针：证明标量读方向也等向量访存退休，
    并覆盖 VSE 退休时的 pending 递减（is_mem）。

    预置 dmem[0..3]={11,22,33,44}；程序：
      PC=0  0000008B  VLE32 v1, 0(x0)     （v1 = 11,22,33,44）
      PC=4  0210100B  VSE32 v1, 32(x0)    （dmem[8..11] = 11,22,33,44）
      PC=8  02C02103  LW x2, 44(x0)       （读 lane3 的地址 dmem[11]）
      PC=12 0000006F  JAL x0, 0

    逐拍推导：
      VLE：c1 IF / c2 ID / e2 发射（sb[1]、pending=1）；c3 一拍完成；e4 退休
      VSE：c2 IF / c3 ID 起查源 sb[1] 停 c3；e4 发射（pending=1），
           后端 c5 被门挡（ex_mem 仍是 VLE 的 MEM），c6 启动，
           lane3 在 e9 写 dmem[11]=44；e10 退休（pending 清零）
      LW ：c3 IF；c6 进 ID，pending≠0 → id_mem_barrier 停到 c10
           （c11 才看到 0）→ e11 发射 / EX c12 / MEM c13 读 dmem[11]=44
           → x2 写回 e14
      N = 14：跑 13 拍 x2 仍 0，第 14 拍 44。
    **无 barrier 必错的推导**：LW 不停则 e9 发射 / EX c10 / MEM c11 读
    dmem[11]，而 VSE lane3 的写在 e12 才生效 → 读到 0，x2=0 ≠ 44。
    目标选最后一个 lane 的地址，让 LW 的自然读沿早于向量写沿。
    """
    await boot(dut, "barrier_lw_after_vse.hex")
    for i, v in enumerate([11, 22, 33, 44]):
        dut.dmem[i].value = v

    await run_cycles(dut, 13)
    check_regs(dut, {2: 0})
    await run_cycles(dut, 1)
    check_regs(dut, {2: 44})
    check_dmem(dut, {0: 11, 1: 22, 2: 33, 3: 44,
                     8: 11, 9: 22, 10: 33, 11: 44})
    check_vregs(dut, {1: 0x0000002C00000021000000160000000B})


@cocotb.test()
async def test_vregs_reset(dut):
    """向量状态复位无残影：vle_basic 跑完 → 复位 → 全清 → 重跑同拍数。

    dmem 预置 [0..3]={1,2,3,4}。第一遍按 test_vle_basic 的 N=4 口径验证
    vregs[1] 已写；do_reset 后断言 pc=0、regs 全 0、vregs 全 0（同沿复位
    队列/记分板/ROB 计数与后端 FSM）。再跑一遍同一程序，仍按 3/4 拍两边
    夹逼：若 scoreboard[1] 未清，第二条 VLE 会永久停在发射口；若队列/ROB
    计数残留，会出现幽灵条目——两种故障都会让 4 拍断言失败。
    """
    await boot(dut, "vle_basic.hex")
    for i, v in enumerate([1, 2, 3, 4]):
        dut.dmem[i].value = v

    await run_cycles(dut, 4)
    check_vregs(dut, {1: 0x00000004000000030000000200000001})

    await do_reset(dut)
    assert int(dut.pc.value) == 0, "复位后 pc 必须为 0"
    check_regs(dut, {i: 0 for i in range(32)})
    check_vregs(dut, {v: 0 for v in range(8)})

    # 复位不清 imem/dmem，同一程序应逐拍重演。
    await run_cycles(dut, 3)
    check_vregs(dut, {1: 0})
    await run_cycles(dut, 1)
    check_vregs(dut, {
        0: 0, 1: 0x00000004000000030000000200000001,
        2: 0, 3: 0, 4: 0, 5: 0, 6: 0, 7: 0,
    })


# ---------------------------------------------------------------------------
# F. M2 04 票：VMAC / VXOR 计算通路与 RAW/WAW 记分板定向
# ---------------------------------------------------------------------------

@cocotb.test()
async def test_vmac_single(dut):
    """VMAC 单条（vmac_single.hex）：v3 += v1*v2，4 lane 手算 + 精确周期。

    预置 dmem[0..3]={1,2,3,4}、[4..7]={5,6,7,8}、[8..11]={10,10,10,10}：
      PC=0  0000008B  VLE32 v1, 0(x0)
      PC=4  0100010B  VLE32 v2, 16(x0)
      PC=8  0200018B  VLE32 v3, 32(x0)
      PC=12 0020A18B  VMAC v3, v1, v2
      PC=16 0230180B  VSE32 v3, 48(x0)   （票面 0030180B 漏 imm[5]→bit25，
                        按汇编语义 48(x0) 修正；与 03 票同类票面坑）
      PC=20 0000006F  JAL x0, 0

    逐拍推导：
      VLE1/2/3 依次 e2/e3/e4 发射（置 sb[v1]/sb[v2]/sb[v3]），
      宽装载各 1 拍，退休 e4 / e5 / e6（对应 sb 位清）。
      VMAC：ID c5 起查三源 sb[v1]||sb[v2]||sb[v3]，停到 c7 才发射 e7；
            c8 启动，lanes c8–c11，e11 压 ROB，e12 退休：
            v3 = {10+1*5, 10+2*6, 10+3*7, 10+4*8} = {15,22,31,42}
            （32bit 乘加，本 fixture 不触发回绕）。
      VSE：ID c8 起查源 sb[v3] 停到 c13，e13 发射；c14 启动，
            lanes c14–c17 写 dmem[12..15]。
    **N = 17**（最后 lane 的 dmem 写沿 e17，不是 VSE 退休沿 e18）。
    若 VMAC 起步拍只初始化 lane 0 而其余 lane 沿用上一次 work 残留，
    v3 的 lane1..3 会错；若乘法宽度按 64bit 扩展而不截断，结果同样错。
    """
    await boot(dut, "vmac_single.hex")
    for i, v in enumerate([1, 2, 3, 4, 5, 6, 7, 8, 10, 10, 10, 10]):
        dut.dmem[i].value = v

    await run_cycles(dut, 16)
    check_dmem(dut, {12: 15, 13: 22, 14: 31})
    assert int(dut.dmem[15].value) == 0, "第 16 拍 dmem[15] 不应已写入"
    check_vregs(dut, {3: 0x0000002A0000001F000000160000000F})
    await run_cycles(dut, 1)
    check_vregs(dut, {
        0: 0,
        1: 0x00000004000000030000000200000001,
        2: 0x00000008000000070000000600000005,
        3: 0x0000002A0000001F000000160000000F,
        4: 0, 5: 0, 6: 0, 7: 0,
    })
    check_dmem(dut, {12: 15, 13: 22, 14: 31, 15: 42})
    check_regs(dut, {i: 0 for i in range(32)})


@cocotb.test()
async def test_vmac_source_order(dut):
    """VMAC 两源记分板定向（vmac_source_order.hex）：vs1/vs2 各被卡死一次。

    票面 4 个 fixture 里，VMAC 的停顿都由最后一个退休的生产者决定；若只查
    vd 也能碰巧跑绿（审查发现的覆盖缺口）。本探针把两个 VMAC 的「最后退休
    依赖」分别放在 vs2 与 vs1 上——漏查任一项都会在**值**上出错，而不是只
    表现在周期上：

    预置 dmem[0..3]={1,2,3,4}、[4..7]={5,6,7,8}、[8..11]={9,10,11,12}：
      PC=0  0000008B  VLE32 v1, 0(x0)      （VMAC1 的 vs1）
      PC=4  0100010B  VLE32 v2, 16(x0)     （VMAC1 的 vs2）
      PC=8  0020A20B  VMAC v4, v1, v2
      PC=12 0200018B  VLE32 v3, 32(x0)     （VMAC2 的 vs1）
      PC=16 0011A28B  VMAC v5, v3, v1
      PC=20 0250180B  VSE32 v5, 48(x0)
      PC=24 0000006F  JAL x0, 0

    逐拍推导（实跑校准）：
      VLE1/2：e2/e3 发射，宽装载各 1 拍，退休 e4/e5。
      VMAC1：ID c4 起查 sb[v1]/sb[v2]，等两者清位后 e6 发射；
             c7 启动、lanes c7–c10，e11 退休（v4 = v1*v2）。
      VLE3：c8 无依赖 → e8 发射，退休 e9。
      VMAC2：ID c9 起查 sb[v3]（e9 清）与 sb[v1]，停到 e12 发射；
             c13 启动、lanes c13–c16，e18 退休（v5 = v3*v1）。
      VSE：ID c14 起查源 sb[v5]，停到 e18 → e19 发射；c20 启动、
             lanes c20–c23 写 dmem[12..15]。
    **N = 23**（最后 lane 写沿 e23）。

    构造保证（漏查时值必错）：
      - 漏查 vs2 → VMAC1 在 e8 就发射，排在 VLE2 之后执行，lane0 的
        组合读落在 c11——VLE2 的退休写 e11 尚未生效，读到旧 v2=0。
      - 漏查 vs1 → VMAC2 在 e14 就发射，排在 VLE3 之后执行，lane0 的
        组合读恰在 VLE3 的退休沿 e21，读到旧 v3=0。
      - vd 项由 test_vmac_single 卡死（vd 的生产者最后退休，漏查则累加器
        读到旧 0）；WAW 由 test_waw_probe 卡死。
    """
    await boot(dut, "vmac_source_order.hex")
    for i, v in enumerate([1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12]):
        dut.dmem[i].value = v

    await run_cycles(dut, 22)
    check_dmem(dut, {12: 9, 13: 20, 14: 33})
    assert int(dut.dmem[15].value) == 0, "第 22 拍 dmem[15] 不应已写入"
    check_vregs(dut, {
        4: 0x00000020000000150000000C00000005,
        5: 0x00000030000000210000001400000009,
    })
    await run_cycles(dut, 1)
    check_vregs(dut, {
        0: 0,
        1: 0x00000004000000030000000200000001,
        2: 0x00000008000000070000000600000005,
        3: 0x0000000C0000000B0000000A00000009,
        4: 0x00000020000000150000000C00000005,
        5: 0x00000030000000210000001400000009,
        6: 0, 7: 0,
    })
    check_dmem(dut, {12: 9, 13: 20, 14: 33, 15: 48})
    check_regs(dut, {i: 0 for i in range(32)})


@cocotb.test()
async def test_vxor_zero(dut):
    """VXOR 清零惯用法（vxor_zero.hex）：v1 = v1^v1 → 0，再存回 dmem。

    预置 dmem[0..3]={7,8,9,10}；目标区 dmem[4..7] 预置哨兵 0x11111111
    ——票面只要求预置 [0..3]，但 VSE 写的是 0，若目标区初值也是 0，最后一个
    lane 的写沿在架构状态上不可观测，N 的两边夹逼就失去意义；哨兵只服务
    于周期断言，不改变终值期望：
      PC=0  0000008B  VLE32 v1, 0(x0)
      PC=4  0010B08B  VXOR v1, v1, v1
      PC=8  0010180B  VSE32 v1, 16(x0)
      PC=12 0000006F  JAL x0, 0

    逐拍推导（实跑校准）：
      VLE ：e2 发射（sb[1] 置），宽装载 1 拍，e4 退休（sb[1] 清）。
      VXOR：ID c4 起 vs1/vs2/vd 三处都命中 sb[1]（RAW+WAW），停到 e5 发射
            （sb[1] 重新置位）；c6 启动、lanes c6–c9，e10 退休（v1=0）。
      VSE ：ID c6 起查存储源 sb[1] 停到 e11 → e11 发射；c12 启动、
            lanes c12–c15 写 dmem[4..7] 全 0。
    **N = 15**（最后 lane 写沿 e15）。若 VXOR 未执行，VSE 写回 {7,8,9,10}，
    终值断言失败；若 RAW/WAW 停顿缺失，VSE 的写沿会提前到 e13–e16，
    第 17 拍的哨兵断言失败——结果碰巧仍对，这正是要靠周期卡死的地方。
    """
    await boot(dut, "vxor_zero.hex")
    for i, v in enumerate([7, 8, 9, 10]):
        dut.dmem[i].value = v
    for i in range(4, 8):
        dut.dmem[i].value = 0x11111111

    await run_cycles(dut, 14)
    check_dmem(dut, {4: 0, 5: 0, 6: 0})
    assert int(dut.dmem[7].value) == 0x11111111, "第 14 拍 dmem[7] 不应已写入"
    await run_cycles(dut, 1)
    check_vregs(dut, {v: 0 for v in range(8)})
    check_dmem(dut, {4: 0, 5: 0, 6: 0, 7: 0})
    check_regs(dut, {i: 0 for i in range(32)})


@cocotb.test()
async def test_vmac_raw_chain(dut):
    """背靠背 VMAC RAW 链（vmac_raw_chain.hex）：依赖链串行化的量化形状。

    boot 后直写 vregs[2]={1,2,3,4}、vregs[3]={1,1,1,1}（必须在 boot 之后：
    复位会清 vregs，boot 前写会被清掉）；dmem 全零：
      PC=0  0010B08B  VXOR v1, v1, v1   （累加器清零）
      PC=4  0031208B  VMAC v1, v2, v3
      PC=8  0031208B  VMAC v1, v2, v3
      PC=12 0010100B  VSE32 v1, 0(x0)
      PC=16 0000006F  JAL x0, 0

    逐拍推导：
      VXOR ：e2 发射（sb[1] 置），lanes c3–c6，e7 退休（sb[1] 清）。
      VMAC1：ID c3 起查 sb[v1]/sb[v2]/sb[v3] 停 5 拍（c3–c7，v1 清位后
             c8 才放行）→ e8 发射（sb[1] 重新置位）；lanes c9–c12，
             e12 压 ROB，e13 退休（v1={1,2,3,4}）。
      VMAC2：ID c4 起停 10 拍（c4–c13：sb[1] 在 e8 置位、e13 清位）→
             e14 发射；lanes c15–c18，e18 压 ROB，e19 退休
             （v1={2,4,6,8}）。
      VSE  ：ID c5 起停 15 拍（c5–c19）→ e20 发射；lanes c21–c24 写
             dmem[0..3]={2,4,6,8}。
    相邻两条 VMAC 的发射间隔 = 6 拍（4 lane + 1 退休 + 1 可见性）——
    这就是记分板代价的直接观测：解耦不等于依赖链加速，冲突指令仍在 ID 串行。
    **N = 24**（最后 lane 写沿 e24）。第 23 拍 dmem[3] 仍 0、v1 已退休；
    若记分板漏查 vs1/vs2/vd 任一位，VMAC2 提前发射，写沿整体前移，
    第 23 拍的 dmem[3]=0 断言失败。
    """
    await boot(dut, "vmac_raw_chain.hex")
    dut.vregs[2].value = 0x00000004000000030000000200000001
    dut.vregs[3].value = 0x00000001000000010000000100000001

    await run_cycles(dut, 23)
    check_vregs(dut, {1: 0x00000008000000060000000400000002})
    check_dmem(dut, {0: 2, 1: 4, 2: 6})
    assert int(dut.dmem[3].value) == 0, "第 23 拍 dmem[3] 不应已写入"
    await run_cycles(dut, 1)
    check_vregs(dut, {
        0: 0,
        1: 0x00000008000000060000000400000002,
        2: 0x00000004000000030000000200000001,
        3: 0x00000001000000010000000100000001,
        4: 0, 5: 0, 6: 0, 7: 0,
    })
    check_dmem(dut, {0: 2, 1: 4, 2: 6, 3: 8})
    check_regs(dut, {i: 0 for i in range(32)})


@cocotb.test()
async def test_waw_probe(dut):
    """WAW 探针（waw_probe.hex）：连续两条 VLE 写同一 vd 被挡在发射口。

    预置 dmem[0..3]={1,1,1,1}、[4..7]={9,9,9,9}：
      PC=0  0000008B  VLE32 v1, 0(x0)
      PC=4  0100008B  VLE32 v1, 16(x0)   （WAW：同 vd）
      PC=8  0210100B  VSE32 v1, 32(x0)
      PC=12 0000006F  JAL x0, 0
    票面写 PC=4 为 0100010B——那是 vd=2 的 VLE32，根本不构成 WAW（实跑
    dmem[8]=1 暴露：VSE 存的是第一条 VLE 的 v1）。按汇编语义修正为 0100008B。

    逐拍推导（实跑校准）：
      VLE1：e2 发射（sb[1] 置），宽装载 1 拍，e4 退休（sb[1] 清）。
      VLE2：ID c4 起 WAW 命中 sb[1] 停到 e5 → e5 发射（重新置位）；
            c6 启动，e7 退休（v1={9,9,9,9}，第二条赢）。
      VSE ：ID c6 起查存储源 sb[1] 停到 e8 → e8 发射；c9 启动、
            lanes c9–c12 写 dmem[8..11]={9,9,9,9}。
    **N = 12**（最后 lane 写沿 e12）。
    若 WAW 不挡：VLE2 提前到 e3 发射、e11 退休，VSE 提前到 e12 发射、
    e16 完成——架构终值碰巧仍对（退休按序，第二条 VLE 自然覆盖第一条），
    但第 17 拍的 dmem[11]=0 断言失败。本探针专门用周期卡死 WAW 停顿：
    **结果对但周期错 = WAW 停顿缺失**。
    """
    await boot(dut, "waw_probe.hex")
    for i, v in enumerate([1, 1, 1, 1, 9, 9, 9, 9]):
        dut.dmem[i].value = v

    await run_cycles(dut, 11)
    check_dmem(dut, {8: 9, 9: 9, 10: 9})
    assert int(dut.dmem[11].value) == 0, "第 11 拍 dmem[11] 不应已写入"
    await run_cycles(dut, 1)
    check_vregs(dut, {
        0: 0,
        1: 0x00000009000000090000000900000009,
        2: 0, 3: 0, 4: 0, 5: 0, 6: 0, 7: 0,
    })
    check_dmem(dut, {8: 9, 9: 9, 10: 9, 11: 9})
    check_regs(dut, {i: 0 for i in range(32)})


# ---------------------------------------------------------------------------
# G. M2 05 票：发射预算 / 冲刷 / MAC 循环 / 解耦重叠探针
# ---------------------------------------------------------------------------

@cocotb.test()
async def test_queue_full(dut):
    """发射预算满（queue_full.hex）：7 条独立 VLE 被 q+rob==4 挡住第 5 条。

    预置 dmem[0..27] = 1..28（字 i 的值 = i+1）；7 条 VLE 写 v1..v7，地址
    互不重叠：
      PC=0  0000008B  VLE32 v1, 0(x0)
      PC=4  0100010B  VLE32 v2, 16(x0)
      PC=8  0200018B  VLE32 v3, 32(x0)
      PC=12 0300020B  VLE32 v4, 48(x0)
      PC=16 0400028B  VLE32 v5, 64(x0)
      PC=20 0500030B  VLE32 v6, 80(x0)
      PC=24 0600038B  VLE32 v7, 96(x0)
      PC=28 0000006F  JAL x0, 0

    逐拍推导（预算 = q_count + rob_count；它同时守住队列与 ROB 不溢出）：
      VLE1/2/3/4：IF c1/c2/c3/c4，ID c2/c3/c4/c5，依次发射 e2/e3/e4/e5。
                  此时预算 4，第 5 条必须等。
      宽装载每条 1 拍：VLE1..VLE4 在 c3..c6 各占一拍完成，退休 e4..e7。
      预算满时 VLE5 停到 e7 之后才放行 → e8 发射；同样节奏 VLE6 e9、
      VLE7 e10。
    **N = 10**（VLE7 退休写 v7 的沿）。
    预算规则的覆盖边界：若只查 q_count，VLE5/6/7 的发射沿会各提前一拍
    （e7/e11/e15），但单后端已被前 4 条排满，执行/退休沿不变——所以本
    fixture 的 N=31 只能卡死「预算满会停」，区分不了 q 与 q+rob。合并预算
    的架构可观测性由补充 fixture `budget_combined.hex` 承担（7 条 VLE +
    13 条标量尾巴，N=32）：q-only 变异体会让最后一条标量提前一拍写回。
    """
    await boot(dut, "queue_full.hex")
    for i in range(28):
        dut.dmem[i].value = i + 1

    vregs_final = {
        1: 0x00000004000000030000000200000001,
        2: 0x00000008000000070000000600000005,
        3: 0x0000000C0000000B0000000A00000009,
        4: 0x000000100000000F0000000E0000000D,
        5: 0x00000014000000130000001200000011,
        6: 0x00000018000000170000001600000015,
        7: 0x0000001C0000001B0000001A00000019,
    }
    await run_cycles(dut, 9)
    check_vregs(dut, {k: v for k, v in vregs_final.items() if k != 7})
    assert int(dut.vregs[7].value) == 0, "第 9 拍 v7 不应已退休"
    await run_cycles(dut, 1)
    check_vregs(dut, vregs_final)
    check_dmem(dut, {i: i + 1 for i in range(28)})
    check_regs(dut, {i: 0 for i in range(32)})


@cocotb.test()
async def test_budget_combined(dut):
    """合并预算定向（budget_combined.hex）：q+rob==4 被架构状态卡死。

    queue_full 的 7 条 VLE 把单后端排满，q-only 变异体提前的发射沿被
    backend 的固定 4 lane 隐藏，N 不变。本补充 fixture 在 7 条 VLE 后面接
    13 条独立标量 ADDI，让「第 5 条早一拍发射」转化为「前端早一拍放行」，
    最终体现在最后一条标量的写回沿上——这是合并预算的可观测形状。

    预置 dmem[0..27] = 1..28；前 7 条 VLE 与 queue_full 完全相同：
      PC=0..24  VLE32 v1..v7, 偏移 0/16/.../96(x0)
      PC=28..76 ADDI x10..x22, x0, 1..13
      PC=80     JAL x0, 0

    逐拍推导（q+rob 合并预算，实跑校准）：
      VLE1..VLE4 发射 e2/e3/e4/e5（预算 4），各 1 拍完成、退休 e4..e7。
      VLE5/6/7 因预算满停到 e8/e9/e10 发射，v7 在 e10 退休。
      随后 13 条 ADDI 逐拍流入，x22=13 在 e24 写回。
    **N = 24**（x22 写回沿）。
    变异体对照（只看 q_count）：VLE5/6/7 会早一拍发射，ADDI 流整体提前
    一拍，x22 在 e23 写回。本测试在第 23 拍断言 x22==0——q-only 变异体
    会在此红，合并预算因此被真正卡死。
    """
    await boot(dut, "budget_combined.hex")
    for i in range(28):
        dut.dmem[i].value = i + 1

    vregs_final = {
        1: 0x00000004000000030000000200000001,
        2: 0x00000008000000070000000600000005,
        3: 0x0000000C0000000B0000000A00000009,
        4: 0x000000100000000F0000000E0000000D,
        5: 0x00000014000000130000001200000011,
        6: 0x00000018000000170000001600000015,
        7: 0x0000001C0000001B0000001A00000019,
    }
    regs_final = {i: i - 9 for i in range(10, 23)}
    await run_cycles(dut, 23)
    check_vregs(dut, vregs_final)
    check_regs(dut, {k: v for k, v in regs_final.items() if k != 22})
    assert read_reg(dut, 22) == 0, "第 23 拍 x22 不应已写回（q-only 变异体会红）"
    await run_cycles(dut, 1)
    check_regs(dut, regs_final)
    check_vregs(dut, vregs_final)
    check_dmem(dut, {i: i + 1 for i in range(28)})


@cocotb.test()
async def test_vec_flush(dut):
    """taken 冲刷杀死错误路径向量指令（vec_flush.hex）：队列无幽灵条目。

    预置 dmem[0..3] = {9,9,9,9}（错误路径 VLE 若漏杀会读到非零，vregs[1]
    不再全 0，污染可见）：
      PC=0  00100093  ADDI x1, x0, 1
      PC=4  00100113  ADDI x2, x0, 1
      PC=8  00208663  BEQ x1, x2, +12   （taken → PC20）
      PC=12 0000008B  VLE32 v1, 0(x0)   （错误路径）
      PC=16 0010180B  VSE32 v1, 16(x0)  （错误路径）
      PC=20 0DE00193  ADDI x3, x0, 222
      PC=24 0000006F  JAL x0, 0

    逐拍推导（M2 前端 = M1b 固化，与 flush_probe 同构）：
      d1/d2 ADDI 的 x1/x2 由 forwarding 接住，零停顿；BEQ 是第 3 条：
      IF c3 / ID c4 / EX c5，e5 决议 taken 并冲刷。
      c5 时错误路径 VLE 正在 ID：vec_issue 被 ex_taken 抑制，绝不进队列、
      不置记分板；错误路径 VSE 只出现在 IF，随 e5 冲刷一起消失。
      契约出处：02 票锁定的「冲刷优先于发射」（RTL 的
      `vec_issue = id_is_vec && !id_stall && !ex_taken`；与 M1「flush
      优先于 stall」同源），错误路径向量指令不得进队列/置记分板。
      目标 PC20 从 c6 取指，ID c7 / EX c8 / MEM c9 / WB e10 → x3=222。
    **N = 10**（票面参考 13 是 M1a 全停顿档的值；M2 固化 M1b 规则，
    与 test_flush_kills_side_effects 的 N=10 同源，实跑校准后记录）。
    跑完 N 拍后再多跑 10 拍：若冲刷漏杀、幽灵条目在 N 之后才退休，
    这 10 拍里 vregs[1]/dmem[4..7] 会变非零——只断言 N 拍状态会漏检。
    """
    await boot(dut, "vec_flush.hex")
    for i in range(4):
        dut.dmem[i].value = 9

    await run_cycles(dut, 9)
    assert read_reg(dut, 3) == 0, "第 9 拍 x3 不应已写回"
    check_vregs(dut, {v: 0 for v in range(8)})
    assert int(dut.dmem[4].value) == 0, "第 9 拍错误路径 VSE 不应写 dmem"
    await run_cycles(dut, 1)
    check_regs(dut, {1: 1, 2: 1, 3: 222})
    check_vregs(dut, {v: 0 for v in range(8)})
    check_dmem(dut, {0: 9, 1: 9, 2: 9, 3: 9,
                     4: 0, 5: 0, 6: 0, 7: 0})

    await run_cycles(dut, 10)  # 排空：任何幽灵条目都该在这 10 拍内退休
    check_regs(dut, {1: 1, 2: 1, 3: 222})
    check_vregs(dut, {v: 0 for v in range(8)})
    assert int(dut.dmem[4].value) == 0, "冲刷后不得有迟到 VSE 写 dmem"


@cocotb.test()
async def test_mac_loop(dut):
    """dot-product kernel 的 M2 形态（mac_loop.hex）：两轮循环 + 回标量。

    预置 dmem[0..3]={1,2,3,4}、[4..7]={5,6,7,8}（A 的两个 4 元 chunk）；
    dmem[8..11]={1,1,1,1}、[12..15]={2,2,2,2}（B 的两个 chunk）。程序：
      PC=0  ADDI x1,x0,0     A 指针
      PC=4  ADDI x2,x0,32    B 指针
      PC=8  ADDI x4,x0,2     循环计数
      PC=12 ADDI x5,x0,64    输出指针
      PC=16 VXOR v3,v3,v3    累加器清零
      PC=20 VLE32 v1,0(x1)   循环头
      PC=24 VLE32 v2,0(x2)
      PC=28 VMAC v3,v1,v2
      PC=32 ADDI x1,x1,16
      PC=36 ADDI x2,x2,16
      PC=40 ADDI x4,x4,-1
      PC=44 BNE x4,x0,-24    回 PC20
      PC=48 VSE32 v3,0(x5)
      PC=52 LW x6,0(x5)
      PC=56 LW x7,4(x5)
      PC=60 LW x8,8(x5)
      PC=64 LW x9,12(x5)
      PC=68 JAL x0,0

    期望手算：acc = {1*1+5*2, 2*1+6*2, 3*1+7*2, 4*1+8*2} = {11,14,17,20}；
    vregs[3] = 0x00000014000000110000000E0000000B；dmem[16..19] 相同；
    x6..x9 = 11/14/17/20；x1=32、x2=64、x4=0、x5=64。

    票面 PC=44 的 BNE 编码 `FE411EE3` 按 B-type 位序解出来是
    `BNE x2,x4,-4`（不是注释声称的字段），按汇编语义修正为 `FE0214E3`；
    PC=48 的 VSE `0002900B` 的 vs 字段也是 0，按 v3 修正为 `0032900B`。
    两处都是编码算术错，语义以本 docstring 的汇编为准。

    逐拍 trace（实跑校准；e1 = 复位释放后第一个沿）：
      第一轮：
        VXOR v3    发射 e6、lanes c7–c10、退休 e11
        VLE32 v1   发射 e7、宽装载 1 拍、退休 e12
        VLE32 v2   发射 e8、宽装载 1 拍、退休 e13
        VMAC v3    在 ID 等 sb[v1]/sb[v2] 清位 → 发射 e14、lanes c14–c17、
                   退休 e19
        BNE        e19 附近决议 taken 并冲刷；第一轮取进 ID 的 VSE 被杀死，
                   pc 回 20
      第二轮：
        VLE32 v1   发射 e21、退休 e23
        VLE32 v2   发射 e22、退休 e24
        VMAC v3    停到 e25 → 发射 e25、lanes c25–c28、退休 e30
        BNE        not taken，顺序落到 VSE
        VSE32 v3   发射 e31、lanes c32–c35（dmem[16..19] 写沿 e32–e35）、
                   退休 e36
      收尾：
        LW x6..x9 在 ID 被 pending_vec_mem 钉住（VSE 退休 e36 后放行），
        依次在 e40/e41/e42/e43 写回。
    **N = 43**（x9=20 的写回沿）。
    若 loop 控制错（BNE 编码/偏移/指针更新），架构状态先红；若 barrier 缺失，
    LW 会提前读到 VSE 未写的旧值（x6..x9 错）；若记分板缺失，两轮 VMAC 的
    RAW 会读到旧 v1/v2（acc 错）。
    """
    await boot(dut, "mac_loop.hex")
    for i, v in enumerate([1, 2, 3, 4, 5, 6, 7, 8, 1, 1, 1, 1, 2, 2, 2, 2]):
        dut.dmem[i].value = v

    vregs_final = {
        0: 0,
        1: 0x00000008000000070000000600000005,
        2: 0x00000002000000020000000200000002,
        3: 0x00000014000000110000000E0000000B,
        4: 0, 5: 0, 6: 0, 7: 0,
    }
    regs_final = {1: 32, 2: 64, 4: 0, 5: 64,
                  6: 11, 7: 14, 8: 17, 9: 20}
    dmem_final = {16: 11, 17: 14, 18: 17, 19: 20}
    await run_cycles(dut, 42)
    check_vregs(dut, vregs_final)
    check_dmem(dut, dmem_final)
    check_regs(dut, {k: v for k, v in regs_final.items() if k != 9})
    assert read_reg(dut, 9) == 0, "第 42 拍 x9 不应已写回"
    await run_cycles(dut, 1)
    check_regs(dut, regs_final)
    check_vregs(dut, vregs_final)
    check_dmem(dut, dmem_final)


@cocotb.test()
async def test_decouple_probe(dut):
    """解耦重叠探针（decouple_probe.hex）：标量被向量 lane 窗口掩盖。

    boot 后直写 vregs（复位清 vregs，必须在 boot 之后）：v1={1,2,3,4}、
    v2={1,1,1,1}、v3={5,6,7,8}、v4=0、v5={2,2,2,2}、v6={1,1,1,1}。
    票面预置把 v1/v2 写反了（v1={1,1,1,1}、v2={1,2,3,4}），按期望
    {6,8,10,12}=1..4 + 1×{5..8} 与 VMAC 语义校正为上面的映射。
      PC=0  0031208B  VMAC v1, v2, v3
      PC=4  0062A20B  VMAC v4, v5, v6   （与上一条完全独立）
      PC=8..36 8 条 ADDI x10..x17 = 1..8
      PC=40 0010100B  VSE32 v1, 0(x0)
      PC=44 0000006F  JAL x0, 0

    逐拍推导：
      VMAC1：IF c1 / ID c2 / e2 发射（sb[v1] 置）；lanes c3–c6，
             e6 完成、e7 退休（sb[v1] 清）。
      VMAC2：IF c2 / ID c3 / e3 发射（独立，无停顿）；lanes c7–c10，
             e10 完成、e11 退休。
      8 条 ADDI：IF c3..c10，向量已入队，标量不等——x10..x17 分别在
             e7..e14 写回。这些写回沿全部落在向量执行窗口内。
      VSE：IF c11 / ID c12；sb[v1] 早在 e7 已清 → 无停顿，e12 发射；
           后端在 VMAC2 之后空闲，c13 启动 lanes c13–c16，dmem 写
           e13–e16。
    **N = 16**（最后 lane 的 dmem 写沿 e16）。
    **串行化上界（docstring 必写）**：向量部分单独跑（VMAC1/VMAC2/VSE）
    时 VSE 停到 c8 才发射，lanes c11–c14，N_vec=14；若标量完全不能与
    向量重叠，再串行接 8 条 ADDI 各 1 拍 → 上界 14+8=22。实测 16 < 22，
    省 6 拍。这是 M2 唯一的量化收益声明口径——**它是重叠省拍账，不是
    性能对比声明**（标量 ISA 无 MUL，不存在公平的标量 dot-product 基线；
    两档对比是档位二的事）。
    教学点：ID 停顿会冻结整个前端，所以只有放在「无停顿发射的向量指令」
    后面的独立标量才能被掩盖；把标量放在会 RAW 停顿的向量链后面得不到
    任何重叠。
    """
    await boot(dut, "decouple_probe.hex")
    dut.vregs[1].value = 0x00000004000000030000000200000001
    dut.vregs[2].value = 0x00000001000000010000000100000001
    dut.vregs[3].value = 0x00000008000000070000000600000005
    dut.vregs[4].value = 0
    dut.vregs[5].value = 0x00000002000000020000000200000002
    dut.vregs[6].value = 0x00000001000000010000000100000001

    vregs_final = {
        1: 0x0000000C0000000A0000000800000006,
        2: 0x00000001000000010000000100000001,
        3: 0x00000008000000070000000600000005,
        4: 0x00000002000000020000000200000002,
        5: 0x00000002000000020000000200000002,
        6: 0x00000001000000010000000100000001,
        7: 0,
    }
    regs_final = {10: 1, 11: 2, 12: 3, 13: 4,
                  14: 5, 15: 6, 16: 7, 17: 8}
    await run_cycles(dut, 15)
    check_vregs(dut, {1: vregs_final[1], 4: vregs_final[4]})
    check_dmem(dut, {0: 6, 1: 8, 2: 10})
    assert int(dut.dmem[3].value) == 0, "第 15 拍 dmem[3] 不应已写入"
    check_regs(dut, regs_final)
    await run_cycles(dut, 1)
    check_vregs(dut, vregs_final)
    check_dmem(dut, {0: 6, 1: 8, 2: 10, 3: 12})
    check_regs(dut, regs_final)


# ---------------------------------------------------------------------------
# H. M3：VSTART 提交、描述符取数与空 job 完成上报
# ---------------------------------------------------------------------------

@cocotb.test()
async def test_empty_job(dut):
    """空 job（empty_job.hex）：VSTART 取完 6 字描述符后写 done=1。

    描述符位于字 0..5，boot_fresh 已清零；done 是字 5：
      PC=0  0000400B  VSTART 0(x0)
      PC=4  01402283  LW x5, 20(x0)     （读 done）
      PC=8  FE028EE3  BEQ x5, x0, -4    （done=0 时轮询）
      PC=12 0000006F  JAL x0, 0

    逐拍推导：
      c1 VSTART 在 IF；c2 ID 时队列/ROB 全空、无标量访存或基址冒险，e2 发射；
      job_active 在 e2 置位，描述符取数沿为 e3..e8；
      J_FLAG 在 c9 看到排空，done 写沿 F=e9，job_active 同沿落；
      LW 从 c3 起被 job_active 钉在 ID，c10 才放行：id_ex 沿 e10、EX 拍 c11、
      EX/MEM 沿 e11、MEM 拍 c12 读 done=1、mem_wb 沿 e12、WB 拍 c13，
      所以 x5 写沿 e13；
      BEQ 在 c11 命中 load-use 停 1 拍，c12 放行、c13 EX not taken。
    N=13：e8 时 done 尚未写，e9 写 done=1；e12 时 x5 仍为 0，e13 时 x5=1。
    再跑 10 拍确认 done 与其余架构状态没有迟到变化。
    """
    await boot(dut, "empty_job.hex")

    await run_cycles(dut, 8)
    check_regs(dut, {i: 0 for i in range(32)})
    check_vregs(dut, {v: 0 for v in range(8)})
    check_dmem(dut, {i: 0 for i in range(256)})

    await run_cycles(dut, 1)
    check_regs(dut, {i: 0 for i in range(32)})
    check_dmem(dut, {5: 1, **{i: 0 for i in range(256) if i != 5}})

    await run_cycles(dut, 3)
    check_regs(dut, {i: 0 for i in range(32)})
    check_vregs(dut, {v: 0 for v in range(8)})
    check_dmem(dut, {5: 1, **{i: 0 for i in range(256) if i != 5}})

    await run_cycles(dut, 1)
    check_regs(dut, {i: (1 if i == 5 else 0) for i in range(32)})
    check_vregs(dut, {v: 0 for v in range(8)})
    check_dmem(dut, {i: (1 if i == 5 else 0) for i in range(256)})

    await run_cycles(dut, 10)
    check_regs(dut, {i: (1 if i == 5 else 0) for i in range(32)})
    check_vregs(dut, {v: 0 for v in range(8)})
    check_dmem(dut, {i: (1 if i == 5 else 0) for i in range(256)})


@cocotb.test()
async def test_vstart_after_vec(dut):
    """VSTART 等向量侧排空（vstart_after_vec.hex）：不得与在飞 VLE 交错。

    预置 dmem[0..3]={1,2,3,4}；描述符在字 8..13，done 是字 13：
      PC=0  0000008B  VLE32 v1, 0(x0)
      PC=4  0200400B  VSTART 32(x0)
      PC=8  03402283  LW x5, 52(x0)
      PC=12 FE028EE3  BEQ x5, x0, -4
      PC=16 0000006F  JAL x0, 0

    逐拍推导（实跑校准）：
      VLE 在 e2 发射，宽装载 1 拍完成，e4 退休写 vregs[1] 并清 scoreboard；
      VSTART 因 q_count+rob_count!=0 停到 c5 才发射 E0=e5；
      取数沿 e6..e11，done 写沿 F=E0+7=e12；
      LW 从 c6 起被钉住，c13 放行，x5 写沿 e16；
      BEQ load-use 停 1 拍后 not taken。
    N=16：c15 时 v1 已退休、done=1，但轮询 LW 尚未写回 x5；c16 全部到齐。
    若 VSTART 不等待向量排空，done 与轮询写回会提前，N 的两边夹逼必红。
    """
    await boot(dut, "vstart_after_vec.hex")
    for i, v in enumerate([1, 2, 3, 4]):
        dut.dmem[i].value = v

    await run_cycles(dut, 11)
    check_regs(dut, {i: 0 for i in range(32)})
    check_vregs(dut, {
        0: 0, 1: 0x00000004000000030000000200000001,
        2: 0, 3: 0, 4: 0, 5: 0, 6: 0, 7: 0,
    })
    check_dmem(dut, {
        i: (i + 1 if i < 4 else 0) for i in range(256)
    })

    await run_cycles(dut, 1)
    check_regs(dut, {i: 0 for i in range(32)})
    check_dmem(dut, {
        i: (i + 1 if i < 4 else 1 if i == 13 else 0)
        for i in range(256)
    })

    await run_cycles(dut, 4)
    check_vregs(dut, {
        0: 0, 1: 0x00000004000000030000000200000001,
        2: 0, 3: 0, 4: 0, 5: 0, 6: 0, 7: 0,
    })
    check_dmem(dut, {
        i: (i + 1 if i < 4 else 1 if i == 13 else 0)
        for i in range(256)
    })

    await run_cycles(dut, 1)
    check_regs(dut, {i: (1 if i == 5 else 0) for i in range(32)})
    check_vregs(dut, {
        0: 0, 1: 0x00000004000000030000000200000001,
        2: 0, 3: 0, 4: 0, 5: 0, 6: 0, 7: 0,
    })
    check_dmem(dut, {
        i: (i + 1 if i < 4 else 1 if i == 13 else 0)
        for i in range(256)
    })


# ---------------------------------------------------------------------------
# I. M3 02：定长单行 matvec（micro-op 序列 + VRED 内部归约）
# ---------------------------------------------------------------------------

@cocotb.test()
async def test_matvec_1x4(dut):
    """硬件自主完成 1×4 matvec（matvec_1x4.hex）：逐 lane 部分积再跨 lane 求和。

    预置 dmem[0..3]=x={1,2,3,4}，[4..7]=W={5,6,7,8}，dmem[8]=y[0]=0，
    dmem[9..11]=0x11111111 哨兵，描述符字 16..21={0,16,32,4,1,0}：
      PC=0  0400400B  VSTART 64(x0)
      PC=4  05402283  LW x5, 84(x0)      （done）
      PC=8  FE028EE3  BEQ x5, x0, -4
      PC=12 02002303  LW x6, 32(x0)      （y[0]）
      PC=16 0000006F  JAL x0, 0

    golden：y[0] = sum(w[c]*x[c] for c in range(4)) = 70，与手算
    1*5 + 2*6 + 3*7 + 4*8 = 5+12+21+32 = 70 交叉核对。VMAC 只产生逐 lane
    部分积 {5,12,21,32}，必须再由 VRED 跨 lane 求和才是点积。

    逐拍推导：VSTART E0=e2，取数 e3..e8；四条 micro-op 压入 e9..e12，
    后端按队列背压启动 e10（VLE x，1 拍 e10）、e11（VLE W，1 拍）、
    e12（VMAC，4 拍 e12..e15）、e16（VRED，4 拍 e16..e19）。
    VRED 的 work[31:0] 在 lane 拍依次累积 5→17→38→70，完成沿 e23 单字写
    dmem[8]；done 写沿 F=e25；LW x5 在 c26 放行、e29 写回；BEQ load-use
    停 1 拍后 not taken；LW x6 在 e32 写回。
    N=32：e22 时 y 尚未写，e23 单字写 y=70；c31 时 x6 仍 0，e32 写回。
    再跑 10 拍核对哨兵与迟到写。
    """
    await boot(dut, "matvec_1x4.hex")
    x_values = [1, 2, 3, 4]
    w_values = [5, 6, 7, 8]
    for i, value in enumerate(x_values):
        dut.dmem[i].value = value
    for i, value in enumerate(w_values):
        dut.dmem[4 + i].value = value
    for i in range(9, 12):
        dut.dmem[i].value = 0x11111111
    descriptor = [0, 16, 32, 4, 1, 0]
    for i, value in enumerate(descriptor):
        dut.dmem[16 + i].value = value

    expected_y = sum(w * x for w, x in zip(w_values, x_values))
    partial_products = [w * x for w, x in zip(w_values, x_values)]
    assert expected_y == 70
    packed_partial = sum(value << (32 * i) for i, value in enumerate(partial_products))

    await run_cycles(dut, 22)
    check_regs(dut, {i: 0 for i in range(32)})
    check_vregs(dut, {
        0: 0, 1: 0x00000008000000070000000600000005,
        2: 0x00000004000000030000000200000001,
        3: packed_partial, 4: 0, 5: 0, 6: 0, 7: 0,
    })
    check_dmem(dut, {
        **{i: x_values[i] for i in range(4)},
        **{4 + i: w_values[i] for i in range(4)},
        **{i: 0x11111111 for i in range(9, 12)},
        **{16 + i: value for i, value in enumerate(descriptor)},
        8: 0, 21: 0,
    })

    await run_cycles(dut, 1)
    check_dmem(dut, {8: expected_y, 9: 0x11111111, 10: 0x11111111,
                     11: 0x11111111, 21: 0})

    await run_cycles(dut, 6)
    check_regs(dut, {5: 1, **{i: 0 for i in range(32) if i != 5}})
    assert read_reg(dut, 6) == 0, "第 28 拍 x6 不应已写回"

    await run_cycles(dut, 1)
    check_regs(dut, {5: 1, **{i: 0 for i in range(32) if i != 5}})
    assert read_reg(dut, 6) == 0, "第 29 拍 x6 不应已写回"
    await run_cycles(dut, 3)
    check_regs(dut, {5: 1, 6: expected_y,
                     **{i: 0 for i in range(32) if i not in (5, 6)}})

    await run_cycles(dut, 10)
    check_regs(dut, {5: 1, 6: expected_y,
                     **{i: 0 for i in range(32) if i not in (5, 6)}})
    check_vregs(dut, {
        0: 0, 1: 0x00000008000000070000000600000005,
        2: 0x00000004000000030000000200000001,
        3: packed_partial, 4: 0, 5: 0, 6: 0, 7: 0,
    })
    check_dmem(dut, {8: expected_y, 9: 0x11111111, 10: 0x11111111,
                     11: 0x11111111, 21: 1})


@cocotb.test()
async def test_matvec_sw_desc(dut):
    """驱动提交形态：全部数据与描述符由程序 SW 写入，硬件自主算 y[0]=10。

    testbench 只 boot_fresh，不预置 dmem。程序逐行：
      PC=0..12   ADDI x1..x4 = 1..4
      PC=16..44  SW 写 x 到字 0..3、W={1,1,1,1} 到字 4..7
      PC=48/52   ADDI x7=16、x8=32
      PC=56..76  SW 写描述符字 16..21={0,16,32,4,1,0}
      PC=80      0400400B  VSTART 64(x0)
      PC=84      05402283  LW x5, 84(x0)
      PC=88      FE028EE3  BEQ x5, x0, -4
      PC=92      02002303  LW x6, 32(x0)
      PC=96      0000006F  JAL x0, 0

    golden：y[0] = sum(w*x for w,x in zip([1,1,1,1],[1,2,3,4])) = 10。
    前 20 条指令无停顿；VSTART 在 ID 看到最后一条 SW 位于 id_ex/ex_mem，
    按 mem_gate_open 停 2 拍后于 e24 发射。取数 e25..e30；micro-op 发射沿
    e31/e37/e43/e49/e55，VRED 完成沿 e59 写 y[0]，done 写沿 F=e61。
    LW x5 在 c62 放行，e65 写回；BEQ load-use 停 1 拍；LW x6 在 e68 写回。
    N=68：e67 时 x6=0，e68 时 x6=10。再跑 10 拍检查无迟到写。
    """
    # 对拍字面量数据，而不是把 golden 只写在注释里。
    expected_y = sum(w * x for w, x in zip([1] * 4, [1, 2, 3, 4]))
    assert expected_y == 10
    descriptor = [0, 16, 32, 4, 1, 0]
    expected_dmem = {
        **{i: i + 1 for i in range(4)},
        **{4 + i: 1 for i in range(4)},
        **{16 + i: value for i, value in enumerate(descriptor)},
        8: 0, 21: 0,
    }
    expected_regs = {
        1: 1, 2: 2, 3: 3, 4: 4, 5: 0, 6: 0, 7: 16, 8: 32,
        **{i: 0 for i in range(32) if i not in (1, 2, 3, 4, 5, 6, 7, 8)},
    }
    expected_vregs = {
        0: 0, 1: 0x00000001000000010000000100000001,
        2: 0x00000004000000030000000200000001,
        3: 0x00000004000000030000000200000001,
        4: 0, 5: 0, 6: 0, 7: 0,
    }

    await boot_fresh(dut, "matvec_sw_desc.hex")

    await run_cycles(dut, 44)
    check_regs(dut, expected_regs)
    check_dmem(dut, expected_dmem)

    await run_cycles(dut, 1)
    expected_dmem[8] = expected_y
    check_dmem(dut, expected_dmem)
    check_vregs(dut, expected_vregs)

    await run_cycles(dut, 2)
    expected_dmem[21] = 1
    check_dmem(dut, expected_dmem)
    assert read_reg(dut, 5) == 0, "第 47 拍 x5 不应已写回"

    await run_cycles(dut, 4)
    expected_regs[5] = 1
    check_regs(dut, expected_regs)
    assert read_reg(dut, 6) == 0, "第 51 拍 x6 不应已写回"

    await run_cycles(dut, 3)
    expected_regs[6] = expected_y
    check_regs(dut, expected_regs)

    await run_cycles(dut, 10)
    check_regs(dut, expected_regs)
    check_vregs(dut, expected_vregs)
    check_dmem(dut, expected_dmem)


# ---------------------------------------------------------------------------
# J. M3 03：行循环泛化（R=4 / R=3，K=4）
# ---------------------------------------------------------------------------

@cocotb.test()
async def test_matvec_4x4(dut):
    """硬件自主完成 4×4 matvec（matvec_4x4.hex）：逐行重置 acc 并写 y[r]。

    预置 dmem[0..3]=x={1,2,3,4}，[4..19]=W 行主序：
    row0={1,2,3,4}、row1={5,6,7,8}、row2={9,10,11,12}、row3={13,14,15,16}；
    y=dmem[20..23]=0，描述符字 28..33={0,16,80,4,4,0}：
      PC=0  0700400B  VSTART 112(x0)
      PC=4  08402283  LW x5, 132(x0)     （done）
      PC=8  FE028EE3  BEQ x5, x0, -4
      PC=12 05002303  LW x6, 80(x0)      （y0）
      PC=16 05402383  LW x7, 84(x0)      （y1）
      PC=20 05802403  LW x8, 88(x0)      （y2）
      PC=24 05C02483  LW x9, 92(x0)      （y3）
      PC=28 0000006F  JAL x0, 0

    golden：逐行 sum(W[r][c]*x[c]) = {30,70,110,150}，与手算
    1+4+9+16 / 5+12+21+32 / 9+20+33+48 / 13+28+45+64 交叉核对。
    vregs[3..6] 是四行各自的逐 lane 部分积（{1,4,9,16} / {5,12,21,32} /
    {9,20,33,48} / {13,28,45,64}），不是归约和。

    逐拍推导（实跑校准）：E0=e2，取数 e3..e8；生成块四行一组共享一次
    VLE x，每组 = 1×(VLE x) + 4×(VLE W + VMAC) + 4×VRED = 4×(1+1+4)+16
    = 40 拍。四个 VRED 完成并写 y 的沿为 e50/e54/e58/e62；done 写沿 F=e64；
    LW x5 在 c65 放行→e68 写回；BEQ load-use 停 1 拍；LW x6..x9 写沿
    e71/e72/e73/e74。N=74：e61 时 y3 尚未写，e62 写 y3；e63 时 done=0、
    e64 done=1；e73 时 x8=110、x9=0，e74 时 x9=150。再跑 10 拍查迟到写。
    """
    await boot(dut, "matvec_4x4.hex")
    x_values = [1, 2, 3, 4]
    w_rows = [
        [1, 2, 3, 4],
        [5, 6, 7, 8],
        [9, 10, 11, 12],
        [13, 14, 15, 16],
    ]
    for i, value in enumerate(x_values):
        dut.dmem[i].value = value
    for r, row in enumerate(w_rows):
        for c, value in enumerate(row):
            dut.dmem[4 + 4 * r + c].value = value
    for i in range(20, 24):
        dut.dmem[i].value = 0
    descriptor = [0, 16, 80, 4, 4, 0]
    for i, value in enumerate(descriptor):
        dut.dmem[28 + i].value = value

    expected_y = [sum(w * x for w, x in zip(row, x_values)) for row in w_rows]
    assert expected_y == [30, 70, 110, 150]
    last_partial = [w * x for w, x in zip(w_rows[-1], x_values)]
    packed_partial = sum(value << (32 * i) for i, value in enumerate(last_partial))
    expected_dmem = {
        **{i: value for i, value in enumerate(x_values)},
        **{4 + 4 * r + c: value for r, row in enumerate(w_rows)
           for c, value in enumerate(row)},
        **{20 + r: value for r, value in enumerate(expected_y)},
        **{28 + i: value for i, value in enumerate(descriptor)},
    }
    expected_dmem[33] = 1
    expected_regs = {
        5: 1, 6: expected_y[0], 7: expected_y[1], 8: expected_y[2], 9: expected_y[3],
        **{i: 0 for i in range(32) if i not in (5, 6, 7, 8, 9)},
    }
    # 四行一组时累加器是 v3..v6（acc = 3 + g_row），各自保存本行的逐 lane
    # 部分积——VRED 只把其中一个累加器跨 lane 求和写 y。
    row_partials = [sum(value << (32 * i) for i, value in enumerate(
        [w * x for w, x in zip(row, x_values)])) for row in w_rows]
    expected_vregs = {
        0: 0, 1: 0x000000100000000F0000000E0000000D,
        2: 0x00000004000000030000000200000001,
        3: row_partials[0], 4: row_partials[1],
        5: row_partials[2], 6: row_partials[3], 7: 0,
    }

    await run_cycles(dut, 49)
    check_regs(dut, {i: 0 for i in range(32)})
    check_vregs(dut, expected_vregs)
    check_dmem(dut, {**expected_dmem, 20: 0, 21: 0, 22: 0, 23: 0, 33: 0})

    await run_cycles(dut, 1)
    check_dmem(dut, {**expected_dmem, 21: 0, 22: 0, 23: 0, 33: 0})

    await run_cycles(dut, 4)
    check_dmem(dut, {**expected_dmem, 22: 0, 23: 0, 33: 0})

    await run_cycles(dut, 4)
    check_dmem(dut, {**expected_dmem, 23: 0, 33: 0})
    assert int(dut.dmem[33].value) == 0, "第 58 拍 done 不应已写"

    await run_cycles(dut, 4)
    check_dmem(dut, {**expected_dmem, 33: 0})
    assert int(dut.dmem[33].value) == 0, "第 62 拍 done 不应已写"

    await run_cycles(dut, 2)
    check_dmem(dut, expected_dmem)
    check_regs(dut, {i: 0 for i in range(32)})

    await run_cycles(dut, 4)
    check_regs(dut, {5: 1, **{i: 0 for i in range(32) if i != 5}})

    await run_cycles(dut, 3)
    check_regs(dut, {5: 1, 6: 30,
                     **{i: 0 for i in range(32) if i not in (5, 6)}})

    await run_cycles(dut, 1)
    check_regs(dut, {5: 1, 6: 30, 7: 70,
                     **{i: 0 for i in range(32) if i not in (5, 6, 7)}})

    await run_cycles(dut, 1)
    check_regs(dut, {5: 1, 6: 30, 7: 70, 8: 110,
                     **{i: 0 for i in range(32) if i not in (5, 6, 7, 8)}})
    assert read_reg(dut, 9) == 0, "第 73 拍 x9 不应已写回"

    await run_cycles(dut, 1)
    check_regs(dut, expected_regs)

    await run_cycles(dut, 10)
    check_regs(dut, expected_regs)
    check_vregs(dut, expected_vregs)
    check_dmem(dut, expected_dmem)


@cocotb.test()
async def test_matvec_3x4(dut):
    """硬件自主完成 3×4 matvec（matvec_3x4.hex）：R 不必是 4 的倍数。

    预置 dmem[0..3]=x={2,2,2,2}，[4..15]=W 行主序：
    row0={1,1,1,1}、row1={2,2,2,2}、row2={3,3,3,3}；y=dmem[16..18]=0，
    dmem[19]=0xDEADBEEF 哨兵；描述符字 24..29={0,16,64,4,3,0}：
      PC=0  0600400B  VSTART 96(x0)
      PC=4  07402283  LW x5, 116(x0)     （done）
      PC=8  FE028EE3  BEQ x5, x0, -4
      PC=12 04002303  LW x6, 64(x0)      （y0）
      PC=16 04402383  LW x7, 68(x0)      （y1）
      PC=20 04802403  LW x8, 72(x0)      （y2）
      PC=24 0000006F  JAL x0, 0

    golden：逐行 sum(W[r][c]*x[c]) = {8,16,24}；vregs[3]={6,6,6,6}。
    多写一行会同时破坏 dmem[19] 哨兵（值红）与 N（周期红），双重卡死。

    逐拍推导（实跑校准）：E0=e2，取数 e3..e8；R=3 不满一组，生成块仍走
    VLE x + 3×(VLE W + VMAC) + 3×VRED。三个 VRED 写 y 的沿为
    e41/e45/e49；done 写沿 F=e51；LW x5 在 c52 放行→e55 写回；
    LW x6..x8 写沿 e58/e59/e60。N=60：e48 时 y2 尚未写，e49 写 y2；
    e50 done=0、e51 done=1；e59 时 x7=16、x8=0，e60 时 x8=24。
    哨兵 dmem[19] 不得被写。
    """
    await boot(dut, "matvec_3x4.hex")
    x_values = [2, 2, 2, 2]
    w_rows = [[1, 1, 1, 1], [2, 2, 2, 2], [3, 3, 3, 3]]
    for i, value in enumerate(x_values):
        dut.dmem[i].value = value
    for r, row in enumerate(w_rows):
        for c, value in enumerate(row):
            dut.dmem[4 + 4 * r + c].value = value
    for i in range(16, 19):
        dut.dmem[i].value = 0
    dut.dmem[19].value = 0xDEADBEEF
    descriptor = [0, 16, 64, 4, 3, 0]
    for i, value in enumerate(descriptor):
        dut.dmem[24 + i].value = value

    expected_y = [sum(w * x for w, x in zip(row, x_values)) for row in w_rows]
    assert expected_y == [8, 16, 24]
    last_partial = [w * x for w, x in zip(w_rows[-1], x_values)]
    packed_partial = sum(value << (32 * i) for i, value in enumerate(last_partial))
    expected_dmem = {
        **{i: value for i, value in enumerate(x_values)},
        **{4 + 4 * r + c: value for r, row in enumerate(w_rows)
           for c, value in enumerate(row)},
        **{16 + r: value for r, value in enumerate(expected_y)},
        **{24 + i: value for i, value in enumerate(descriptor)},
        19: 0xDEADBEEF,
    }
    expected_dmem[29] = 1
    expected_regs = {
        5: 1, 6: expected_y[0], 7: expected_y[1], 8: expected_y[2],
        **{i: 0 for i in range(32) if i not in (5, 6, 7, 8)},
    }
    # R=3 时累加器是 v3..v5（acc = 3 + g_row），各存一行逐 lane 部分积。
    row_partials = [sum(value << (32 * i) for i, value in enumerate(
        [w * x for w, x in zip(row, x_values)])) for row in w_rows]
    expected_vregs = {
        0: 0, 1: 0x00000003000000030000000300000003,
        2: 0x00000002000000020000000200000002,
        3: row_partials[0], 4: row_partials[1], 5: row_partials[2],
        6: 0, 7: 0,
    }

    await run_cycles(dut, 40)
    check_regs(dut, {i: 0 for i in range(32)})
    check_vregs(dut, expected_vregs)
    check_dmem(dut, {**expected_dmem, 16: 0, 17: 0, 18: 0, 29: 0})

    await run_cycles(dut, 1)
    check_dmem(dut, {**expected_dmem, 17: 0, 18: 0, 29: 0})

    await run_cycles(dut, 4)
    check_dmem(dut, {**expected_dmem, 18: 0, 29: 0})

    await run_cycles(dut, 4)
    check_dmem(dut, {**expected_dmem, 29: 0})

    await run_cycles(dut, 2)
    check_dmem(dut, expected_dmem)
    check_regs(dut, {i: 0 for i in range(32)})

    await run_cycles(dut, 4)
    check_regs(dut, {5: 1, **{i: 0 for i in range(32) if i != 5}})

    await run_cycles(dut, 3)
    check_regs(dut, {5: 1, 6: 8,
                     **{i: 0 for i in range(32) if i not in (5, 6)}})

    await run_cycles(dut, 1)
    check_regs(dut, {5: 1, 6: 8, 7: 16,
                     **{i: 0 for i in range(32) if i not in (5, 6, 7)}})
    assert read_reg(dut, 8) == 0, "第 59 拍 x8 不应已写回"

    await run_cycles(dut, 1)
    check_regs(dut, expected_regs)

    await run_cycles(dut, 10)
    check_regs(dut, expected_regs)
    check_vregs(dut, expected_vregs)
    check_dmem(dut, expected_dmem)


# ---------------------------------------------------------------------------
# K. M3 04：块循环（K>4）+ 背靠背多 job
# ---------------------------------------------------------------------------

@cocotb.test()
async def test_matvec_2x8(dut):
    """硬件自主完成 2×8 matvec（matvec_2x8.hex）：acc 跨块保持、x 每行复位。

    预置 dmem[0..7]=x={1,2,3,4,5,6,7,8}，[8..23]=W 行主序（K=8）：
    row0={1,0,1,0,1,0,1,0}、row1={0,1,0,1,0,1,0,1}；y=dmem[24..25]=0，
    描述符字 32..37={0,32,96,8,2,0}：
      PC=0  0800400B  VSTART 128(x0)
      PC=4  09402283  LW x5, 148(x0)     （done）
      PC=8  FE028EE3  BEQ x5, x0, -4
      PC=12 06002303  LW x6, 96(x0)      （y0）
      PC=16 06402383  LW x7, 100(x0)     （y1）
      PC=20 0000006F  JAL x0, 0

    golden：逐行 sum(W[r][c]*x[c]) = {16,20}，与手算 1+3+5+7 / 2+4+6+8
    交叉核对。v1={0,1,0,1} 是最后一块权重，v2={5,6,7,8} 是最后一块输入；
    v3={0,8,0,12} 是 row1 两块逐 lane 部分积 {0,2,0,4}+{0,6,0,8}，不是归约和。
    两个卡死点：acc 若每块清零 → 只剩最后一块，y0=5+7=12；
    x 指针若行首未复位到 x[0]（从 x[4] 起）→ y1=6+8=14。

    逐拍推导（实跑校准）：E0=e2，取数 e3..e8；两块共享 x（每块一次
    VLE x），每块 2×(VLE W + VMAC)＝12 拍，加 2×VRED 8 拍。
    y0/y1 的写沿为 e43/e47；done 写沿 F=e49；LW x5 在 c50 放行→e53
    写回；LW x6/x7 写沿 e56/e57。N=57：e56 时 x6=16、x7=0，e57 时
    x7=20。再跑 10 拍检查无迟到写。
    """
    x_values = [1, 2, 3, 4, 5, 6, 7, 8]
    w_rows = [
        [1, 0, 1, 0, 1, 0, 1, 0],
        [0, 1, 0, 1, 0, 1, 0, 1],
    ]
    for i, value in enumerate(x_values):
        dut.dmem[i].value = value
    for r, row in enumerate(w_rows):
        for c, value in enumerate(row):
            dut.dmem[8 + 8 * r + c].value = value
    for i in range(24, 26):
        dut.dmem[i].value = 0
    descriptor = [0, 32, 96, 8, 2, 0]
    for i, value in enumerate(descriptor):
        dut.dmem[32 + i].value = value
    # boot_keep = common.boot：不清 dmem，保留本 fixture 在 boot 前的预置。
    await boot_keep(dut, "matvec_2x8.hex")

    expected_y = [sum(w * x for w, x in zip(row, x_values)) for row in w_rows]
    assert expected_y == [16, 20]
    last_partial = [
        w_rows[-1][c] * x_values[c] + w_rows[-1][4 + c] * x_values[4 + c]
        for c in range(4)
    ]
    packed_partial = sum(value << (32 * i) for i, value in enumerate(last_partial))
    expected_dmem = {
        **{i: value for i, value in enumerate(x_values)},
        **{8 + 8 * r + c: value for r, row in enumerate(w_rows)
           for c, value in enumerate(row)},
        **{24 + r: value for r, value in enumerate(expected_y)},
        **{32 + i: value for i, value in enumerate(descriptor)},
    }
    expected_dmem[37] = 1
    expected_regs = {
        5: 1, 6: expected_y[0], 7: expected_y[1],
        **{i: 0 for i in range(32) if i not in (5, 6, 7)},
    }
    # acc 跨块累加后按行停在 v3/v4（acc = 3 + g_row）。
    row_partials = [sum(value << (32 * i) for i, value in enumerate(
        [sum(row[c + 4 * b] * x_values[c + 4 * b] for b in range(2))
         for c in range(4)])) for row in w_rows]
    expected_vregs = {
        0: 0, 1: 0x00000001000000000000000100000000,
        2: 0x00000008000000070000000600000005,
        3: row_partials[0], 4: row_partials[1], 5: 0, 6: 0, 7: 0,
    }

    await run_cycles(dut, 42)
    check_regs(dut, {i: 0 for i in range(32)})
    check_vregs(dut, expected_vregs)
    check_dmem(dut, {**expected_dmem, 24: 0, 25: 0, 37: 0})

    await run_cycles(dut, 1)
    check_dmem(dut, {**expected_dmem, 25: 0, 37: 0})

    await run_cycles(dut, 4)
    check_dmem(dut, {**expected_dmem, 37: 0})

    await run_cycles(dut, 2)
    check_dmem(dut, expected_dmem)
    check_regs(dut, {i: 0 for i in range(32)})

    await run_cycles(dut, 4)
    check_regs(dut, {5: 1, **{i: 0 for i in range(32) if i != 5}})

    await run_cycles(dut, 3)
    check_regs(dut, {5: 1, 6: 16,
                     **{i: 0 for i in range(32) if i not in (5, 6)}})
    assert read_reg(dut, 7) == 0, "第 56 拍 x7 不应已写回"

    await run_cycles(dut, 1)
    check_regs(dut, expected_regs)

    await run_cycles(dut, 10)
    check_regs(dut, expected_regs)
    check_vregs(dut, expected_vregs)
    check_dmem(dut, expected_dmem)


@cocotb.test()
async def test_matvec_two_jobs(dut):
    """背靠背两个 job（matvec_two_jobs.hex）：第二次 VSTART 等第一次完成。

    testbench 预置两块互不重叠的输入/权重/输出/描述符：
      job A：x={1,1,1,1}（字 0..3），W={2,2,2,2}（4..7），yA=字 8，
              descA 字 16..21={0,16,32,4,1,0}（doneA=字 21，字节 84）
      job B：x={1,2,3,4}（24..27），W={1,1,1,1}（28..31），yB=字 32，
              descB 字 40..45={96,112,128,4,1,0}（doneB=字 45，字节 180）
    程序：
      PC=0  0400400B  VSTART 64(x0)      （job A）
      PC=4  0A00400B  VSTART 160(x0)     （job B）
      PC=8  0B402283  LW x5, 180(x0)     （doneB）
      PC=12 FE028EE3  BEQ x5, x0, -4
      PC=16 02002303  LW x6, 32(x0)      （yA）
      PC=20 08002383  LW x7, 128(x0)     （yB）
      PC=24 0000006F  JAL x0, 0

    golden：yA=2+2+2+2=8，yB=1+2+3+4=10。v1={1,1,1,1}、v2={1,2,3,4}、
    v3={1,2,3,4} 是 job B 的终值，符合 job scratch 契约。

    逐拍推导（实跑校准）：job A E0=e2，取数 e3..e8，VLE 各 1 拍、
    VMAC/VRED 各 4 拍，yA 写 e23，doneA 写沿 F_A=e25。VSTART2 从 c3 起
    被 job_active 钉到 c25 之后，c26 放行发射 E0'=e26；job B 取数
    e27..e32，yB 写 e47，doneB 写沿 F_B=e49。LW x5 在 c50 放行→e53
    写回；BEQ load-use 停 1 拍；LW x6/x7 写沿 e56/e57。N=57：e56 时
    x6=8、x7=0，e57 时 x7=10。再跑 10 拍。
    第二个 VSTART 若被忽略 → doneB 恒 0、测试超时；若不等 job A →
    N 变小（周期红）；若继承 job A 指针 → yB 值错。
    """
    inputs = {0: [1, 1, 1, 1], 24: [1, 2, 3, 4]}
    weights = {4: [2, 2, 2, 2], 28: [1, 1, 1, 1]}
    descriptors = {
        16: [0, 16, 32, 4, 1, 0],
        40: [96, 112, 128, 4, 1, 0],
    }
    for base, values in inputs.items():
        for i, value in enumerate(values):
            dut.dmem[base + i].value = value
    for base, values in weights.items():
        for i, value in enumerate(values):
            dut.dmem[base + i].value = value
    for index in (8, 32):
        dut.dmem[index].value = 0
    for base, values in descriptors.items():
        for i, value in enumerate(values):
            dut.dmem[base + i].value = value
    await boot_keep(dut, "matvec_two_jobs.hex")

    expected_y = {
        name: sum(w * x for w, x in zip(weights[w_base], inputs[in_base]))
        for name, in_base, w_base in (("A", 0, 4), ("B", 24, 28))
    }
    assert expected_y == {"A": 8, "B": 10}
    expected_dmem = {
        **{base + i: value for base, values in inputs.items()
           for i, value in enumerate(values)},
        **{base + i: value for base, values in weights.items()
           for i, value in enumerate(values)},
        **{base + i: value for base, values in descriptors.items()
           for i, value in enumerate(values)},
        8: expected_y["A"], 32: expected_y["B"], 21: 1, 45: 1,
    }
    expected_regs = {
        5: 1, 6: expected_y["A"], 7: expected_y["B"],
        **{i: 0 for i in range(32) if i not in (5, 6, 7)},
    }
    vregs_a = {
        0: 0, 1: 0x00000002000000020000000200000002,
        2: 0x00000001000000010000000100000001,
        3: 0x00000002000000020000000200000002,
        4: 0, 5: 0, 6: 0, 7: 0,
    }
    expected_vregs = {
        0: 0, 1: 0x00000001000000010000000100000001,
        2: 0x00000004000000030000000200000001,
        3: 0x00000004000000030000000200000001,
        4: 0, 5: 0, 6: 0, 7: 0,
    }

    await run_cycles(dut, 22)
    check_regs(dut, {i: 0 for i in range(32)})
    check_vregs(dut, vregs_a)
    check_dmem(dut, {**expected_dmem, 8: 0, 21: 0, 45: 0, 32: 0})

    await run_cycles(dut, 1)
    check_dmem(dut, {**expected_dmem, 21: 0, 45: 0, 32: 0})

    await run_cycles(dut, 2)
    check_dmem(dut, {**expected_dmem, 45: 0, 32: 0})

    await run_cycles(dut, 21)
    check_dmem(dut, {**expected_dmem, 45: 0, 32: 0})
    check_regs(dut, {i: 0 for i in range(32)})
    check_vregs(dut, expected_vregs)

    await run_cycles(dut, 1)
    check_dmem(dut, {**expected_dmem, 45: 0})
    check_regs(dut, {i: 0 for i in range(32)})
    check_vregs(dut, expected_vregs)

    await run_cycles(dut, 2)
    check_dmem(dut, expected_dmem)
    check_regs(dut, {i: 0 for i in range(32)})
    check_vregs(dut, expected_vregs)

    await run_cycles(dut, 4)
    check_regs(dut, {5: 1, **{i: 0 for i in range(32) if i != 5}})

    await run_cycles(dut, 3)
    check_regs(dut, {5: 1, 6: 8,
                     **{i: 0 for i in range(32) if i not in (5, 6)}})
    assert read_reg(dut, 7) == 0, "第 56 拍 x7 不应已写回"

    await run_cycles(dut, 1)
    check_regs(dut, expected_regs)

    await run_cycles(dut, 10)
    check_regs(dut, expected_regs)
    check_vregs(dut, expected_vregs)
    check_dmem(dut, expected_dmem)


# ---------------------------------------------------------------------------
# L. M3 05：冲刷优先 / job 级解耦 / job 后向量复用
# ---------------------------------------------------------------------------

@cocotb.test()
async def test_job_flush(dut):
    """taken 分支冲刷槽里的 VSTART 不得启动 job（job_flush.hex）。

    预置 dmem[0..3]={1,1,1,1}、[4..7]={1,1,1,1}，dmem[8]=0x11111111 哨兵；
    描述符字 16..21={0,16,32,4,1,0}：
      PC=0  00000463  BEQ x0, x0, 8      （taken → PC8）
      PC=4  0400400B  VSTART 64(x0)      （错误路径，冲刷槽）
      PC=8  00100093  ADDI x1, x0, 1
      PC=12 0000006F  JAL x0, 0

    逐拍推导：BEQ IF c1 / ID c2 / EX c3；e3 taken 冲刷时 VSTART 正在 IF/ID。
    正确路径 ADDI IF c4 / ID c5 / EX c6 / MEM c7 / WB e8，所以 N=8。
    若 vstart_issue 漏掉 ex_taken 门，job 会在 e3 错误启动：首条微操作 e10、
    VRED 第 5 条完成 e29 写 y=4 覆盖哨兵，按 F=E0+9+4M（M=5）在 e31 置
    done=1。
    值断言与 N 后 100 拍复查双重卡死；vregs 也必须全 0。
    """
    for i in range(4):
        dut.dmem[i].value = 1
        dut.dmem[4 + i].value = 1
    dut.dmem[8].value = 0x11111111
    descriptor = [0, 16, 32, 4, 1, 0]
    for i, value in enumerate(descriptor):
        dut.dmem[16 + i].value = value
    await boot_keep(dut, "job_flush.hex")

    expected_regs = {1: 1, **{i: 0 for i in range(32) if i != 1}}
    expected_vregs = {v: 0 for v in range(8)}
    expected_dmem = {
        **{i: 1 for i in range(8)},
        8: 0x11111111,
        **{16 + i: value for i, value in enumerate(descriptor)},
    }

    await run_cycles(dut, 7)
    check_regs(dut, {i: 0 for i in range(32)})
    check_vregs(dut, expected_vregs)
    check_dmem(dut, expected_dmem)
    await run_cycles(dut, 1)
    check_regs(dut, expected_regs)
    check_vregs(dut, expected_vregs)
    check_dmem(dut, expected_dmem)

    await run_cycles(dut, 100)
    check_regs(dut, expected_regs)
    check_vregs(dut, expected_vregs)
    check_dmem(dut, expected_dmem)


@cocotb.test()
async def test_job_flush_stall(dut):
    """VSTART 在 ID 停顿时被更老分支冲刷（job_flush_stall.hex）：flush 优先。

    预置 dmem[0..3]={5,6,7,8}、[4..7]={1,1,1,1}，dmem[8]=0x11111111 哨兵；
    描述符字 16..21={0,16,32,4,1,0}：
      PC=0  0000008B  VLE32 v1, 0(x0)    （正确路径）
      PC=4  00000463  BEQ x0, x0, 8      （taken → PC12）
      PC=8  0400400B  VSTART 64(x0)      （错误路径，停顿时被冲刷）
      PC=12 00100093  ADDI x1, x0, 1
      PC=16 0000006F  JAL x0, 0

    逐拍推导：VLE e2 发射，lane c3..c6，e7 退休写 v1。BEQ EX c4 taken，
    e4 冲刷时 VSTART 正在 ID；虽然 c4 的 q_count+rob_count!=0 使启动停顿成立，
    ex_taken 仍优先杀死它。ADDI IF c5，WB e9，所以 N=9。若 stall 优先于 flush，
    VSTART 会继续等到向量排空再错误启动，哨兵/done/vregs 被污染。
    N 后再跑 100 拍复查，防止迟到启动。
    """
    for i, value in enumerate([5, 6, 7, 8]):
        dut.dmem[i].value = value
    for i in range(4):
        dut.dmem[4 + i].value = 1
    dut.dmem[8].value = 0x11111111
    descriptor = [0, 16, 32, 4, 1, 0]
    for i, value in enumerate(descriptor):
        dut.dmem[16 + i].value = value
    await boot_keep(dut, "job_flush_stall.hex")

    expected_regs = {1: 1, **{i: 0 for i in range(32) if i != 1}}
    expected_vregs = {
        0: 0, 1: 0x00000008000000070000000600000005,
        2: 0, 3: 0, 4: 0, 5: 0, 6: 0, 7: 0,
    }
    expected_dmem = {
        **{i: value for i, value in enumerate([5, 6, 7, 8])},
        **{4 + i: 1 for i in range(4)},
        8: 0x11111111,
        **{16 + i: value for i, value in enumerate(descriptor)},
    }

    await run_cycles(dut, 8)
    check_regs(dut, {i: 0 for i in range(32)})
    check_vregs(dut, expected_vregs)
    check_dmem(dut, expected_dmem)
    await run_cycles(dut, 1)
    check_regs(dut, expected_regs)
    check_vregs(dut, expected_vregs)
    check_dmem(dut, expected_dmem)

    await run_cycles(dut, 100)
    check_regs(dut, expected_regs)
    check_vregs(dut, expected_vregs)
    check_dmem(dut, expected_dmem)


@cocotb.test()
async def test_job_decouple(dut):
    """4×4 job 窗口完全吸收 8 条独立标量 ADDI（job_decouple.hex）。

    预置 x=dmem[0..3]={1,2,3,4}，W=dmem[4..19] 行主序
    {1..4}/{5..8}/{9..12}/{13..16}，y=dmem[20..23]=0，描述符字 28..33=
    {0,16,80,4,4,0}。程序在 VSTART 后连续发射 8 条独立 ADDI，再轮询 done、
    读 y0：
      PC=0  0700400B  VSTART 112(x0)
      PC=4..36  00A00513 / 00B00593 / 00C00613 / 00D00693 /
                00E00713 / 00F00793 / 01000813 / 01100893
                ADDI x10..x17, x0, 10..17
      PC=36 08402283  LW x5, 132(x0)     （done）
      PC=40 FE028EE3  BEQ x5, x0, -4
      PC=44 05002303  LW x6, 80(x0)      （y0）
      PC=48 0000006F  JAL x0, 0

    golden：逐行点积 y={30,70,110,150}；x10..x17=10..17；v3={13,28,45,64}。
    逐拍推导（实跑校准）：E0=e2；8 条 ADDI 无停顿，写沿 e6..e13，全部
    落在 job 窗口内。e13 时标量已全部写回而 done 仍为 0，是架构状态层面
    的重叠证据。y 写沿 e50/e54/e58/e62；done 写沿 F=e64；LW x5 在 c65
    放行、e68 写回；BEQ load-use 停 1 拍；LW x6 e71 写回。N=71：e70 时
    x6=0，e71 时 x6=30。

    省拍账：去掉 8 条 ADDI 的基线 N_base=71（x5 仍 c65 放行、x6 仍 e71
    写回）。8 拍标量工作被 job 窗口完全吸收，串行化上界 71+8=79，省 8 拍。
    这是重叠省拍账，不是性能对比声明。
    若 job_active 误进 id_stall 总门，ADDI 会停到 job 后，N 变为 79 以上。
    """
    x_values = [1, 2, 3, 4]
    w_rows = [
        [1, 2, 3, 4],
        [5, 6, 7, 8],
        [9, 10, 11, 12],
        [13, 14, 15, 16],
    ]
    for i, value in enumerate(x_values):
        dut.dmem[i].value = value
    for r, row in enumerate(w_rows):
        for c, value in enumerate(row):
            dut.dmem[4 + 4 * r + c].value = value
    for i in range(20, 24):
        dut.dmem[i].value = 0
    descriptor = [0, 16, 80, 4, 4, 0]
    for i, value in enumerate(descriptor):
        dut.dmem[28 + i].value = value
    await boot_keep(dut, "job_decouple.hex")

    expected_y = [sum(w * x for w, x in zip(row, x_values)) for row in w_rows]
    assert expected_y == [30, 70, 110, 150]
    last_partial = [w * x for w, x in zip(w_rows[-1], x_values)]
    packed_partial = sum(value << (32 * i) for i, value in enumerate(last_partial))
    scalar_regs = {10 + i: 10 + i for i in range(8)}
    expected_regs = {5: 1, 6: expected_y[0], **scalar_regs,
                     **{i: 0 for i in range(32) if i not in (5, 6, *scalar_regs)}}
    # 四行一组时累加器是 v3..v6（acc = 3 + g_row），各自保存本行的逐 lane
    # 部分积——VRED 只把其中一个累加器跨 lane 求和写 y。
    row_partials = [sum(value << (32 * i) for i, value in enumerate(
        [w * x for w, x in zip(row, x_values)])) for row in w_rows]
    expected_vregs = {
        0: 0, 1: 0x000000100000000F0000000E0000000D,
        2: 0x00000004000000030000000200000001,
        3: row_partials[0], 4: row_partials[1],
        5: row_partials[2], 6: row_partials[3], 7: 0,
    }
    expected_dmem = {
        **{i: value for i, value in enumerate(x_values)},
        **{4 + 4 * r + c: value for r, row in enumerate(w_rows)
           for c, value in enumerate(row)},
        **{20 + r: value for r, value in enumerate(expected_y)},
        **{28 + i: value for i, value in enumerate(descriptor)},
        33: 1,
    }

    await run_cycles(dut, 13)
    check_regs(dut, {**scalar_regs,
                     **{i: 0 for i in range(32) if i not in scalar_regs}})
    check_dmem(dut, {**expected_dmem, 33: 0, 20: 0, 21: 0, 22: 0, 23: 0})

    await run_cycles(dut, 50)
    check_dmem(dut, {**expected_dmem, 33: 0})
    assert int(dut.dmem[33].value) == 0, "第 63 拍 done 不应已写"

    await run_cycles(dut, 1)
    check_dmem(dut, expected_dmem)

    await run_cycles(dut, 4)
    check_regs(dut, {5: 1, **scalar_regs,
                     **{i: 0 for i in range(32) if i not in (5, *scalar_regs)}})
    assert read_reg(dut, 6) == 0, "第 68 拍 x6 不应已写回"
    check_vregs(dut, expected_vregs)

    await run_cycles(dut, 3)
    check_regs(dut, expected_regs)
    check_vregs(dut, expected_vregs)
    check_dmem(dut, expected_dmem)


@cocotb.test()
async def test_post_job_vec(dut):
    """job 结束后程序向量指令仍走完整 RAW / barrier 通路（post_job_vec.hex）。

    预置 x=dmem[0..3]={1,2,3,4}、W=dmem[4..7]={5,6,7,8}、y=dmem[8]=0，
    描述符字 16..21={0,16,32,4,1,0}：
      PC=0  0400400B  VSTART 64(x0)
      PC=4  05402283  LW x5, 84(x0)      （done）
      PC=8  FE028EE3  BEQ x5, x0, -4
      PC=12 0000028B  VLE32 v5, 0(x0)
      PC=16 0650100B  VSE32 v5, 96(x0)
      PC=20 06002383  LW x7, 96(x0)
      PC=24 0000006F  JAL x0, 0

    golden：y=70、done=1；v5={1,2,3,4}，job scratch 终值 v1={5,6,7,8}、
    v2={1,2,3,4}、v3={5,12,21,32}；dmem[24..27]={1,2,3,4}，x5=x7=1。
    逐拍推导（实跑校准）：y 写 e23、done 写 F=e25。LW x5 在 c26 放行、
    e29 写回；BEQ load-use 停 1 拍后 not taken；VLE v5 在 e30 发射、
    e31 退休。VSE 因 v5 的 RAW 停到 e32 发射，lane 写 e33..e36、e37 退休。
    LW x7 从 c33 起因 pending_vec_mem 停，c38 放行、e41 写回。
    N=41：e36 写齐四个 lane 但 x7 仍为 0，e41 时 x7=1。
    job 若弄脏 scoreboard / pending / barrier，这些停顿形状或最终值必红。
    """
    for i, value in enumerate([1, 2, 3, 4]):
        dut.dmem[i].value = value
    for i, value in enumerate([5, 6, 7, 8]):
        dut.dmem[4 + i].value = value
    dut.dmem[8].value = 0
    for i in range(24, 28):
        dut.dmem[i].value = 0
    descriptor = [0, 16, 32, 4, 1, 0]
    for i, value in enumerate(descriptor):
        dut.dmem[16 + i].value = value
    await boot_keep(dut, "post_job_vec.hex")

    expected_y = sum(w * x for w, x in zip([5, 6, 7, 8], [1, 2, 3, 4]))
    assert expected_y == 70
    packed_partial = sum(value << (32 * i)
                         for i, value in enumerate([5, 12, 21, 32]))
    expected_vregs = {
        0: 0,
        1: 0x00000008000000070000000600000005,
        2: 0x00000004000000030000000200000001,
        3: packed_partial,
        4: 0,
        5: 0x00000004000000030000000200000001,
        6: 0, 7: 0,
    }
    expected_dmem = {
        **{i: value for i, value in enumerate([1, 2, 3, 4])},
        **{4 + i: value for i, value in enumerate([5, 6, 7, 8])},
        8: expected_y,
        **{16 + i: value for i, value in enumerate(descriptor)},
        **{24 + i: value for i, value in enumerate([1, 2, 3, 4])},
        21: 1,
    }
    expected_regs = {
        5: 1, 7: 1,
        **{i: 0 for i in range(32) if i not in (5, 7)},
    }

    await run_cycles(dut, 22)
    check_vregs(dut, {**expected_vregs, 5: 0})
    check_dmem(dut, {**expected_dmem, 8: 0, 21: 0,
                     24: 0, 25: 0, 26: 0, 27: 0})

    await run_cycles(dut, 1)
    check_dmem(dut, {**expected_dmem, 21: 0, 24: 0, 25: 0, 26: 0, 27: 0})
    check_regs(dut, {i: 0 for i in range(32)})

    await run_cycles(dut, 2)
    check_dmem(dut, {**expected_dmem, 24: 0, 25: 0, 26: 0, 27: 0})
    check_regs(dut, {i: 0 for i in range(32)})

    await run_cycles(dut, 4)
    check_regs(dut, {5: 1, **{i: 0 for i in range(32) if i != 5}})

    await run_cycles(dut, 4)
    check_vregs(dut, expected_vregs)
    check_dmem(dut, {**expected_dmem, 25: 0, 26: 0, 27: 0})
    assert read_reg(dut, 7) == 0, "第 33 拍 x7 不应已写回"

    await run_cycles(dut, 4)
    check_dmem(dut, expected_dmem)
    assert read_reg(dut, 7) == 0, "第 37 拍 x7 不应已写回"

    await run_cycles(dut, 3)
    check_regs(dut, {5: 1, **{i: 0 for i in range(32) if i != 5}})
    assert read_reg(dut, 7) == 0, "第 40 拍 x7 不应已写回"

    await run_cycles(dut, 1)
    check_regs(dut, expected_regs)
    check_vregs(dut, expected_vregs)
    check_dmem(dut, expected_dmem)
