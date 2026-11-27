"""M1a 五级流水线核（全停顿）的 cocotb 定向测试。

唯一测试缝（seam）与 M0 相同：core_top 顶层接口 clk / rst 加上顶层存储数组。
测试只断言架构状态——程序执行后的寄存器堆、数据存储与精确周期数；
stall / bubble / flush 是内部实现，只用波形看，不在测试里断言。

周期口径（spec 锁死）：释放复位起数上升沿，到 regs/dmem 首次全部等于期望
终值——即最后一条「改变架构状态」的指令其写回生效沿。每个测试先跑 N-1 拍
确认终值尚未齐全，再跑 1 拍确认齐全（两边夹逼，防「跑够预算碰巧对」）。
周期推导逐条写在 docstring 里，均为手工计算，不依赖 ISS。

驱动与观测的 helper 在 common.py（三个核共用），换核只改 Makefile 的 CORE。
"""

import cocotb

from common import boot as boot_core
from common import do_reset, read_reg, run_cycles


async def boot(dut, hex_name):
    """清空 dmem 后再走公共 boot。

    同一个仿真进程里多个 cocotb 测试共享顶层 dmem（RTL 按 M0 约定不复位它），
    前一个测试写过的字会残留。定向测试要从未污染的 dmem 出发，所以在载入
    程序前先清零——这是 testbench 的初始化，与 RTL 行为无关。
    """
    for i in range(256):
        dut.dmem[i].value = 0
    await boot_core(dut, hex_name)


def check_regs(dut, expected):
    """按 {寄存器号: 期望值} 断言寄存器堆。"""
    for idx, want in expected.items():
        got = read_reg(dut, idx)
        assert got == want, f"x{idx}={got:#010x}, want {want:#010x}"


def check_dmem(dut, expected):
    """按 {字索引: 期望值} 断言数据存储。"""
    for idx, want in expected.items():
        got = int(dut.dmem[idx].value)
        assert got == want, f"dmem[{idx}]={got:#010x}, want {want:#010x}"


# ---------------------------------------------------------------------------
# A. 复用 M0 的 12 个 fixture（架构期望不变，周期预算按流水线重推）
# ---------------------------------------------------------------------------

@cocotb.test()
async def test_smoke(dut):
    """ADDI x1,x0,42 + JAL 自环（smoke.hex）：x1=42、x0=0。

    周期推导：d1 ADDI 第 1 拍进 IF，无停顿，第 5 拍（edge5）在 WB 写回 x1。
    d2 JAL 比 d1 年轻，它的 taken/flush 不影响 d1 写回。N = 1 + 4 = 5。
    """
    await boot(dut, "smoke.hex")

    await run_cycles(dut, 4)
    assert read_reg(dut, 1) == 0, "第 4 拍 x1 不应已写回"
    await run_cycles(dut, 1)
    check_regs(dut, {0: 0, 1: 42})


@cocotb.test()
async def test_arith_logic_imm(dut):
    """算术/逻辑/立即数定向测试（arith.hex，逐行期望见 hex/README.md）。

    周期推导：d3 ADD 读 x2（d2，距离 1）→ ID 停 3 拍，d3 在 edge10 写回；
    d4..d12 依次顺延到 edge11..19；d13 SLT 读 x12（距离 1）→ 停 3 拍，edge23
    写 x13=1。d14 SLT x14,x1,x1 虽在 edge24 写回，但值 0 与初值相同，不改变
    架构状态。按「状态首次齐全」口径 N = 23（13 + 4 + 3 + 3）。
    """
    await boot(dut, "arith.hex")

    await run_cycles(dut, 22)
    assert read_reg(dut, 13) == 0, "第 22 拍 x13 不应已写回"
    await run_cycles(dut, 1)
    check_regs(dut, {
        1: 20, 2: 12, 3: 32, 4: 0xFFFFFFF8,
        5: 4, 6: 28, 7: 24, 8: 0, 9: 1,
        10: 0x12345000, 11: 0xFFFFFFFF, 12: 1, 13: 1, 14: 0,
    })


@cocotb.test()
async def test_x0_write_discard(dut):
    """x0 写丢弃（x0.hex）：I-type 与 R-type 各写一次，regs[0] 恒 0。

    周期推导：架构状态在 d2 写 x2=3（edge6）时首次齐全，N = 2 + 4 = 6。
    d3/d4 对 x0 的写分别在 edge7/edge10 被写守卫丢弃，不影响终点；
    额外跑到 edge10 再复核一次 x0 与 x1/x2，证明两条 x0 写都没有副作用。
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

    先跑 12 拍让 x1=20 等非零状态落地，再复位：pc=0、regs 全 0；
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
    """背靠背 RAW 依赖链（raw.hex）：全停顿规则下距离 1 停 3 拍。

    周期推导：d1 ADDI edge5 写 x1；d2 等 d1 离开 WB（停 3 拍）edge9 写 x1=3；
    d3 等 d2 停 3 拍 edge13 写 x2=6；d4 等 d3 停 3 拍 edge17 写 x3=9。
    N = 4 + 4 + 3×3 = 17。
    """
    await boot(dut, "raw.hex")

    await run_cycles(dut, 16)
    assert read_reg(dut, 3) == 0, "第 16 拍 x3 不应已写回"
    await run_cycles(dut, 1)
    check_regs(dut, {1: 3, 2: 6, 3: 9})


@cocotb.test()
async def test_lw_sw_roundtrip(dut):
    """LW/SW 往返（lwsw.hex）：dmem[4]=42、x3=42，imem 不被改写。

    周期推导：d3 SW 读 x2（d2，距离 1）停 3 拍，MEM 级 edge9 写 dmem[4]；
    d4 LW 无冒险，edge11 写回 x3=42。N = 4 + 4 + 3 = 11。
    """
    await boot(dut, "lwsw.hex")

    await run_cycles(dut, 10)
    assert read_reg(dut, 3) == 0, "第 10 拍 x3 不应已写回"
    await run_cycles(dut, 1)
    check_regs(dut, {3: 42})
    check_dmem(dut, {4: 42})
    # Harvard 独立性：SW 只写 dmem，不能碰到同一字索引的指令 ROM。
    # imem[4] 是 PC=16 的 JAL 指令 0000006F；若共享存储会被 42 覆盖。
    assert int(dut.imem[4].value) == 0x0000006F, "SW 不应改写指令 ROM"


@cocotb.test()
async def test_lw_sw_multiple_words(dut):
    """多字往返（lwsw_multi.hex）：索引 0 / 2 / 100 互不串位。

    周期推导：d5/d7/d9 三个 SW 各等其地址 ADDI（距离 1）停 3 拍；
    三条 LW 的源寄存器都已写回并离开 WB，无额外停顿。最后写回的 d12（LW x9）
    在 edge25 生效。N = 12 + 4 + 3×3 = 25。
    """
    await boot(dut, "lwsw_multi.hex")

    await run_cycles(dut, 24)
    assert read_reg(dut, 9) == 0, "第 24 拍 x9 不应已写回"
    await run_cycles(dut, 1)
    check_dmem(dut, {0: 11, 100: 22, 2: 33})
    check_regs(dut, {7: 11, 8: 22, 9: 33})


@cocotb.test()
async def test_lw_negative_offset(dut):
    """负偏移 LW（lwsw_neg.hex）：x3=20，LW x4,-4(x3) 读回 dmem[4]=77。

    周期推导：d3 SW 等 d2 停 3 拍（MEM edge9 写 dmem[4]）；
    d5 LW 等 d4（x3，距离 1）停 3 拍，edge15 写回 x4=77。
    N = 5 + 4 + 3 + 3 = 15。
    """
    await boot(dut, "lwsw_neg.hex")

    await run_cycles(dut, 14)
    assert read_reg(dut, 4) == 0, "第 14 拍 x4 不应已写回"
    await run_cycles(dut, 1)
    check_regs(dut, {4: 77})
    check_dmem(dut, {4: 77})


@cocotb.test()
async def test_sw_does_not_write_register(dut):
    """SW 无写回副作用（sw_nowrite.hex）：x16 保持 99，dmem[4]=5。

    周期推导：d4 SW 读 x2（d3，距离 1）停 3 拍；SW 在 MEM 级写 dmem，
    没有 WB 级，所以 dmem[4] 在 edge10 生效（比同序号的寄存器写回早一拍）。
    N = 10。
    """
    await boot(dut, "sw_nowrite.hex")

    await run_cycles(dut, 9)
    assert int(dut.dmem[4].value) == 0, "第 9 拍 dmem[4] 不应已写入"
    await run_cycles(dut, 1)
    assert read_reg(dut, 16) == 99, f"SW 误写 x16={read_reg(dut, 16)}"
    check_regs(dut, {1: 5, 2: 0})
    check_dmem(dut, {4: 5})


@cocotb.test()
async def test_beq_taken_and_not_taken(dut):
    """BEQ 两方向（beq.hex）：相等 +8 跳过 x3=111；不等顺序执行到 x7=777。

    周期推导：d3 BEQ 等 d2（距离 1）停 3 拍，EX 在 edge8 决议 taken
    （2 拍冲刷惩罚）；d8（PC=28 的 BEQ）等 d7 停 3 拍，edge17 决议不 taken、
    零惩罚；d9 ADDI x7 在 edge20 写回。d9 按实际执行排第 8（d4 被冲刷不计），
    N = 8 + 4 + 3 + 3 + 2 = 20。
    """
    await boot(dut, "beq.hex")

    await run_cycles(dut, 19)
    assert read_reg(dut, 7) == 0, "第 19 拍 x7 不应已写回"
    await run_cycles(dut, 1)
    check_regs(dut, {3: 0, 4: 222, 7: 777})


@cocotb.test()
async def test_bne_taken_and_not_taken(dut):
    """BNE 两方向（bne.hex）：不等 +8 跳过 x3=111；相等顺序执行到 x5=555。

    周期推导：d3 BNE 等 d2 停 3 拍，edge8 决议 taken（+2）；d6（PC=20）
    edge12 决议不 taken、无停顿；d7 ADDI x5 在 edge15 写回。d7 按实际执行
    排第 6（d4 被跳过），N = 6 + 4 + 3 + 2 = 15。
    """
    await boot(dut, "bne.hex")

    await run_cycles(dut, 14)
    assert read_reg(dut, 5) == 0, "第 14 拍 x5 不应已写回"
    await run_cycles(dut, 1)
    check_regs(dut, {3: 0, 4: 222, 5: 555})


@cocotb.test()
async def test_jal_link_value(dut):
    """JAL 链接值 = PC+4（jal_link.hex）：PC=4 的 JAL x2,+8 写 x2=8。

    周期推导：JAL 的链接值走正常写回路径，edge6 写 x2=8；
    x1 的目标值 0 与初值相同，不改变终点。N = 2 + 4 = 6。
    """
    await boot(dut, "jal_link.hex")

    await run_cycles(dut, 5)
    assert read_reg(dut, 2) == 0, "第 5 拍 x2 不应已写回"
    await run_cycles(dut, 1)
    check_regs(dut, {1: 0, 2: 8})


@cocotb.test()
async def test_loop_accumulate(dut):
    """循环累加（loop.hex）：5 轮后 x1=5、x2=0；M1a 精确周期 N=42。

    周期推导（终点 = 最后写回指令，第 16 条动态指令「第 5 轮 ADDI x2」）：
      理想 = 16 + 4 = 20；
      首轮 ADDI x1 等初始化 ADDI x1（距离 2）停 2；
      每轮 BNE 等本轮 ADDI x2（距离 1）停 3 × 5 轮 = 15，其中末轮 3 拍
        发生在终点之后，因此终点前停顿 = 2 + 3×4 = 14；
      4 次 taken（第 5 次 BNE 不 taken）× 2 = 8。
      N = 20 + 14 + 8 = 42。
    之后自环 JAL 只会反复冲刷、不再写回，跑 10 拍复核架构状态不变（排空）。
    """
    await boot(dut, "loop.hex")

    await run_cycles(dut, 41)
    assert read_reg(dut, 2) == 1, "第 41 拍 x2 还是第 4 轮的值"
    assert read_reg(dut, 1) == 5
    await run_cycles(dut, 1)
    check_regs(dut, {1: 5, 2: 0})

    await run_cycles(dut, 10)  # 排空：自环不再产生写回
    check_regs(dut, {1: 5, 2: 0})


# ---------------------------------------------------------------------------
# B. M1 新增定向 fixture：把停顿与冲刷规则逐格卡死
# ---------------------------------------------------------------------------

@cocotb.test()
async def test_raw_distance2(dut):
    """RAW 距离 2（raw_d2.hex）：生产者与消费者隔 1 条无关指令，停 2 拍。

    PC=0  ADDI x1,x0,7
    PC=4  ADDI x2,x0,0   （无关）
    PC=8  ADD  x3,x1,x1  （消费者，距生产者 2）

    周期推导：生产者 edge5 写 x1；消费者在 ID 遇到 MEM/WB 里的生产者，
    停 2 拍（MEM/WB 两段），edge9 写回 x3=14。N = 3 + 4 + 2 = 9。
    """
    await boot(dut, "raw_d2.hex")

    await run_cycles(dut, 8)
    assert read_reg(dut, 3) == 0, "第 8 拍 x3 不应已写回"
    await run_cycles(dut, 1)
    check_regs(dut, {3: 14})


@cocotb.test()
async def test_raw_distance3(dut):
    """RAW 距离 3（raw_d3.hex）：隔 2 条无关指令，只停 1 拍。

    PC=0  ADDI x1,x0,7
    PC=4  ADDI x2,x0,0
    PC=8  ADDI x4,x0,1
    PC=12 ADD  x3,x1,x1  （消费者，距生产者 3）

    周期推导：消费者进 ID 时生产者恰在 WB，停 1 拍等它写回，edge9 写回 x3=14。
    N = 4 + 4 + 1 = 9。
    """
    await boot(dut, "raw_d3.hex")

    await run_cycles(dut, 8)
    assert read_reg(dut, 3) == 0, "第 8 拍 x3 不应已写回"
    await run_cycles(dut, 1)
    check_regs(dut, {3: 14})


@cocotb.test()
async def test_load_use(dut):
    """load-use（load_use.hex）：LW 结果被紧跟的 ADD 消费。

    PC=0  ADDI x1,x0,42
    PC=4  ADDI x2,x0,64
    PC=8  SW   x1,0(x2)   -> dmem[16]=42
    PC=12 LW   x3,0(x2)   -> x3=42
    PC=16 ADD  x4,x3,x0   （LW 结果距离 1）

    周期推导：d3 SW 等 d2 停 3 拍（dmem 写 edge9）；d4 LW 无冒险；
    d5 ADD 等 d4 停 3 拍（M1a 无 forwarding，按全停顿处理），edge15 写回 x4=42。
    N = 5 + 4 + 3 + 3 = 15。
    """
    await boot(dut, "load_use.hex")

    await run_cycles(dut, 14)
    assert read_reg(dut, 4) == 0, "第 14 拍 x4 不应已写回"
    await run_cycles(dut, 1)
    check_regs(dut, {3: 42, 4: 42})
    check_dmem(dut, {16: 42})


@cocotb.test()
async def test_branch_operand_dep_taken(dut):
    """分支操作数依赖 + taken（branch_dep.hex）：比较必须用停顿后的新值。

    程序见 tb/hex/README.md：PC=8 的 BEQ x1,x2 目标 PC=16，PC=12 被跳过。

    周期推导：d3 BEQ 读 x2（d2，距离 1）停 3 拍后再比较；edge8 决议 taken
    （+2 冲刷）；目标 d5 在 edge13 写回 x4=222。d5 按实际执行排第 4
    （d4 被冲刷不计），N = 4 + 4 + 3 + 2 = 13。
    """
    await boot(dut, "branch_dep.hex")

    await run_cycles(dut, 12)
    assert read_reg(dut, 4) == 0, "第 12 拍 x4 不应已写回"
    await run_cycles(dut, 1)
    check_regs(dut, {3: 0, 4: 222})


@cocotb.test()
async def test_branch_operand_dep_not_taken(dut):
    """分支操作数依赖 + not-taken（branch_dep_nt.hex）：不跳则顺序执行。

    PC=4 改为 ADDI x2,x0,6，BEQ x1,x2,+8 不成立：PC=12 与 PC=16 都执行。

    周期推导：d3 BEQ 仍停 3 拍，但不 taken、零冲刷；d5 在 edge12 写回
    x4=222。N = 5 + 4 + 3 = 12。
    """
    await boot(dut, "branch_dep_nt.hex")

    await run_cycles(dut, 11)
    assert read_reg(dut, 4) == 0, "第 11 拍 x4 不应已写回"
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

    周期推导：d3 SW 等 d2（store data，距离 1）停 3 拍，MEM 级 edge9 写
    dmem[4]；d4 LW 无冒险，edge11 写回 x3=42。N = 4 + 4 + 3 = 11。
    """
    await boot(dut, "sw_data_dep.hex")

    await run_cycles(dut, 10)
    assert read_reg(dut, 3) == 0, "第 10 拍 x3 不应已写回"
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

    周期推导：JAL edge3 决议 taken（+2）；目标 d3 在 ID 等 d1 写回（edge5）
    停 1 拍，edge9 写回 x3=4。N = 2 + 4 + 1 + 2 = 9。
    """
    await boot(dut, "jal_link_dep.hex")

    await run_cycles(dut, 8)
    assert read_reg(dut, 3) == 0, "第 8 拍 x3 不应已写回"
    await run_cycles(dut, 1)
    check_regs(dut, {1: 0, 3: 4})


@cocotb.test()
async def test_flush_kills_side_effects(dut):
    """flush 副作用探针（flush_probe.hex）：错误路径不得写寄存器或 dmem。

    程序见 tb/hex/README.md：PC=8 的 BEQ x1,x2 目标 PC=20，跳过 PC=12/16；
    错误路径是一条 ADDI x3 与一条 SW，目标是 ADDI x4。SW 故意存 x1=1：
    存被杀的 x3 即使漏杀也写 0，架构上看不出差别。

    周期推导：d3 BEQ 等 d2 停 3 拍，edge8 决议 taken（+2），ID 与 IF 里的
    两条错误路径指令被冲刷；目标 d6 在 edge13 写回 x4=222。d6 按实际执行
    排第 4（d4/d5 被冲刷不计），N = 4 + 4 + 3 + 2 = 13。
    """
    await boot(dut, "flush_probe.hex")

    await run_cycles(dut, 12)
    assert read_reg(dut, 4) == 0, "第 12 拍 x4 不应已写回"
    await run_cycles(dut, 1)
    check_regs(dut, {1: 1, 2: 1, 3: 0, 4: 222})
    assert int(dut.dmem[0].value) == 0, "错误路径的 SW 不得写 dmem"


@cocotb.test()
async def test_x0_source_no_stall(dut):
    """x0 作为源寄存器不触发停顿（x0_nostall.hex）。

    PC=0  ADDI x0,x0,99   （写 x0 被丢弃）
    PC=4  ADD  x1,x0,x0   （读 x0）
    PC=8  ADDI x2,x0,7    （读 x0，让「无停顿」在架构状态上可见）
    PC=12 JAL  x0,0

    说明：本 fixture 比 02 票文字多一条 ADDI x2——若只写 x1=0，早写晚写
    架构状态都一样，精确周期断言没有观测量。x2=7 让停顿与否可区分。
    周期推导：x0 不参与冒险，三条都无停顿，d3 在 edge7 写回 x2=7。
    N = 3 + 4 = 7；若误把 x0 写者当生产者，d2 会停 3 拍，N 将是 10。
    """
    await boot(dut, "x0_nostall.hex")

    await run_cycles(dut, 6)
    assert read_reg(dut, 2) == 0, "第 6 拍 x2 不应已写回"
    await run_cycles(dut, 1)
    check_regs(dut, {0: 0, 1: 0, 2: 7})
