"""M0 单周期核的 cocotb 定向测试。

唯一测试缝（seam）是 core_top 顶层接口：clk / rst 加上顶层存储数组。
测试只断言架构状态——程序跑完后的寄存器堆、数据存储与周期数；
`dut.regs[i]` / `dut.dmem[i]` 只是观测钩子，不是被测行为。

ponytail: testbench 与 RTL 内部数组名（regs/dmem）直接耦合，这是 M0 的
已知天花板——升级路径：需要稳定观测接口时，在 core_top 外再加一层
debug/observation wrapper，而不是把 debug 端口塞进核里。
"""

import os

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ReadOnly, RisingEdge, Timer

HEX_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "hex")


def load_hex(dut, name):
    """把 hex 程序逐字写入指令 ROM（必须在释放复位前完成）。"""
    with open(os.path.join(HEX_DIR, name), encoding="ascii") as f:
        words = [int(line.strip(), 16) for line in f if line.strip()]
    for i, word in enumerate(words):
        dut.imem[i].value = word


async def do_reset(dut):
    """复位：rst 高电平保持 2 个上升沿，随后释放并稳定 1ns。"""
    await Timer(1, units="ns")  # 从 ReadOnly 相位回到可写相位
    dut.rst.value = 1
    await RisingEdge(dut.clk)
    await ReadOnly()
    await RisingEdge(dut.clk)
    await ReadOnly()
    await Timer(1, units="ns")
    dut.rst.value = 0
    await Timer(1, units="ns")


async def run_cycles(dut, n):
    """跑 n 个时钟周期（周期数由 testbench 数，RTL 里没有计数器）。"""
    for _ in range(n):
        await RisingEdge(dut.clk)
        await ReadOnly()  # 等 always_ff 的非阻塞更新落定再读信号


def read_reg(dut, index):
    """读寄存器堆（架构状态观测）。"""
    return int(dut.regs[index].value)


@cocotb.test()
async def test_smoke(dut):
    """ADDI x1,x0,42 + JAL 自环：x1=42、x0=0、pc 停在 4。"""
    cocotb.start_soon(Clock(dut.clk, 10, units="ns").start())
    load_hex(dut, "smoke.hex")
    await do_reset(dut)
    await run_cycles(dut, 2)

    assert read_reg(dut, 1) == 42, f"x1={read_reg(dut, 1):#x}, want 42"
    assert read_reg(dut, 0) == 0, "x0 必须恒为零"
    assert int(dut.pc.value) == 4, f"pc={int(dut.pc.value)}, want 4"

@cocotb.test()
async def test_arith_logic_imm(dut):
    """算术/逻辑/立即数定向测试（arith.hex，逐行期望见下）。

    PC=0  ADDI x1,x0,20    -> x1=20
    PC=4  ADDI x2,x0,12    -> x2=12
    PC=8  ADD  x3,x1,x2    -> x3=32
    PC=12 SUB  x4,x2,x1    -> x4=0xFFFFFFF8（12-20=-8，覆盖负结果）
    PC=16 AND  x5,x1,x2    -> x5=4    (10100 & 01100)
    PC=20 OR   x6,x1,x2    -> x6=28   (10100 | 01100)
    PC=24 XOR  x7,x1,x2    -> x7=24   (10100 ^ 01100)
    PC=28 SLT  x8,x1,x2    -> x8=0    (20 < 12 为假)
    PC=32 SLT  x9,x2,x1    -> x9=1    (12 < 20 为真)
    PC=36 LUI  x10,0x12345 -> x10=0x12345000
    PC=40 ADDI x11,x0,-1   -> x11=0xFFFFFFFF
    PC=44 ADDI x12,x0,1    -> x12=1
    PC=48 SLT  x13,x11,x12 -> x13=1（有符号：-1 < 1）
    PC=52 SLT  x14,x1,x1   -> x14=0（相等）
    PC=56 JAL  x0,0        -> 自环
    """
    cocotb.start_soon(Clock(dut.clk, 10, units="ns").start())
    load_hex(dut, "arith.hex")
    await do_reset(dut)
    await run_cycles(dut, 15)

    assert read_reg(dut, 1) == 20
    assert read_reg(dut, 2) == 12
    assert read_reg(dut, 3) == 32
    assert read_reg(dut, 4) == 0xFFFFFFF8, f"SUB 负结果 x4={read_reg(dut, 4):#x}"
    assert read_reg(dut, 5) == 4
    assert read_reg(dut, 6) == 28
    assert read_reg(dut, 7) == 24
    assert read_reg(dut, 8) == 0
    assert read_reg(dut, 9) == 1
    assert read_reg(dut, 10) == 0x12345000
    assert read_reg(dut, 11) == 0xFFFFFFFF
    assert read_reg(dut, 12) == 1
    assert read_reg(dut, 13) == 1, "SLT 必须按有符号比较（-1 < 1）"
    assert read_reg(dut, 14) == 0, "SLT 相等应得 0"


@cocotb.test()
async def test_x0_write_discard(dut):
    """x0 写丢弃：I-type 与 R-type 各写一次 x0，regs[0] 仍为 0。"""
    cocotb.start_soon(Clock(dut.clk, 10, units="ns").start())
    load_hex(dut, "x0.hex")
    await do_reset(dut)
    await run_cycles(dut, 5)

    assert read_reg(dut, 0) == 0, "x0 写入必须被丢弃"
    assert read_reg(dut, 1) == 7
    assert read_reg(dut, 2) == 3


@cocotb.test()
async def test_reset_initial_state(dut):
    """reset 后确定性初始状态：先跑出非零寄存器，再复位，regs 全 0、pc=0。"""
    cocotb.start_soon(Clock(dut.clk, 10, units="ns").start())
    load_hex(dut, "arith.hex")
    await do_reset(dut)
    await run_cycles(dut, 15)
    assert read_reg(dut, 1) == 20, "复位前应已执行程序"

    await do_reset(dut)
    assert int(dut.pc.value) == 0, "复位后 pc 必须为 0"
    for i in range(32):
        assert read_reg(dut, i) == 0, f"复位后 x{i} 必须为 0"


@cocotb.test()
async def test_raw_dependency_chain(dut):
    """背靠背 RAW 依赖链：单周期下无需停顿，x1=3、x2=6、x3=9。"""
    cocotb.start_soon(Clock(dut.clk, 10, units="ns").start())
    load_hex(dut, "raw.hex")
    await do_reset(dut)
    await run_cycles(dut, 5)

    assert read_reg(dut, 1) == 3
    assert read_reg(dut, 2) == 6
    assert read_reg(dut, 3) == 9

@cocotb.test()
async def test_lw_sw_roundtrip(dut):
    """LW/SW 往返：x1=42 存到 dmem[4]，再读回 x3；寄存器与数据存储双断言。

    PC=0  ADDI x1,x0,42   -> x1=42
    PC=4  ADDI x2,x0,16   -> x2=16（字节地址，字索引 4）
    PC=8  SW   x1,0(x2)   -> dmem[4]=42
    PC=12 LW   x3,0(x2)   -> x3=42
    PC=16 JAL  x0,0
    """
    cocotb.start_soon(Clock(dut.clk, 10, units="ns").start())
    load_hex(dut, "lwsw.hex")
    await do_reset(dut)
    await run_cycles(dut, 5)

    assert read_reg(dut, 3) == 42, f"LW 读回 x3={read_reg(dut, 3)}"
    assert int(dut.dmem[4].value) == 42, f"dmem[4]={int(dut.dmem[4].value)}"


@cocotb.test()
async def test_lw_sw_multiple_words(dut):
    """多字往返：索引 0 / 2 / 100 三个字互不串位（lwsw_multi.hex）。

    x1=11 -> dmem[0]，x2=22 -> dmem[100]（字节地址 400），x3=33 -> dmem[2]（字节地址 8）；
    LW 依次读回 x7=11、x8=22、x9=33。
    """
    cocotb.start_soon(Clock(dut.clk, 10, units="ns").start())
    load_hex(dut, "lwsw_multi.hex")
    await do_reset(dut)
    await run_cycles(dut, 13)

    assert int(dut.dmem[0].value) == 11
    assert int(dut.dmem[100].value) == 22
    assert int(dut.dmem[2].value) == 33
    assert read_reg(dut, 7) == 11
    assert read_reg(dut, 8) == 22
    assert read_reg(dut, 9) == 33


@cocotb.test()
async def test_lw_negative_offset(dut):
    """负偏移 LW：x3=20，LW x4,-4(x3) 读回 dmem[4]=77，验证符号扩展。

    PC=0  ADDI x1,x0,77
    PC=4  ADDI x2,x0,16
    PC=8  SW   x1,0(x2)   -> dmem[4]=77
    PC=12 ADDI x3,x2,4    -> x3=20
    PC=16 LW   x4,-4(x3)  -> addr=16 -> dmem[4]=77
    """
    cocotb.start_soon(Clock(dut.clk, 10, units="ns").start())
    load_hex(dut, "lwsw_neg.hex")
    await do_reset(dut)
    await run_cycles(dut, 6)

    assert read_reg(dut, 4) == 77, f"负偏移 LW 得到 x4={read_reg(dut, 4)}"
    assert int(dut.dmem[4].value) == 77


@cocotb.test()
async def test_sw_does_not_write_register(dut):
    """SW 无写回副作用：S-type 的 [11:7] 是 imm[4:0]，不是 rd。

    SW x1,16(x2) 的指令位 [11:7] 恰为非零（10000）。若实现误把它当 rd，
    x16 会被污染；正确实现下 x16 保持 99，且 dmem[4]=5。
    """
    cocotb.start_soon(Clock(dut.clk, 10, units="ns").start())
    load_hex(dut, "sw_nowrite.hex")
    await do_reset(dut)
    await run_cycles(dut, 5)

    assert read_reg(dut, 16) == 99, f"SW 误写 x16={read_reg(dut, 16)}"
    assert int(dut.dmem[4].value) == 5

@cocotb.test()
async def test_beq_taken_and_not_taken(dut):
    """BEQ 两方向：相等跳 +8 跳过 x3=111；不等顺序执行到 x7=777。

    PC=0  ADDI x1,x0,1
    PC=4  ADDI x2,x0,1
    PC=8  BEQ  x1,x2,+8   -> 跳 PC=16，跳过 PC=12
    PC=12 ADDI x3,x0,111  -> 不执行
    PC=16 ADDI x4,x0,222
    PC=20 ADDI x5,x0,5
    PC=24 ADDI x6,x0,6
    PC=28 BEQ  x5,x6,+8   -> 不跳，顺序执行 PC=32
    PC=32 ADDI x7,x0,777
    PC=36 JAL  x0,0
    """
    cocotb.start_soon(Clock(dut.clk, 10, units="ns").start())
    load_hex(dut, "beq.hex")
    await do_reset(dut)
    await run_cycles(dut, 10)

    assert read_reg(dut, 3) == 0, "BEQ 相等应跳过 x3=111"
    assert read_reg(dut, 4) == 222
    assert read_reg(dut, 7) == 777, "BEQ 不等应顺序执行 x7=777"


@cocotb.test()
async def test_bne_taken_and_not_taken(dut):
    """BNE 两方向：不等跳 +8 跳过 x3=111；相等顺序执行到 x5=555。"""
    cocotb.start_soon(Clock(dut.clk, 10, units="ns").start())
    load_hex(dut, "bne.hex")
    await do_reset(dut)
    await run_cycles(dut, 8)

    assert read_reg(dut, 3) == 0, "BNE 不等应跳过 x3=111"
    assert read_reg(dut, 4) == 222
    assert read_reg(dut, 5) == 555, "BNE 相等应顺序执行 x5=555"


@cocotb.test()
async def test_jal_link_value(dut):
    """JAL 链接值 = PC+4：PC=4 的 JAL x2,+8 写 x2=8，并跳到 PC=12 跳过 x1=99。"""
    cocotb.start_soon(Clock(dut.clk, 10, units="ns").start())
    load_hex(dut, "jal_link.hex")
    await do_reset(dut)
    await run_cycles(dut, 4)

    assert read_reg(dut, 1) == 0, "JAL 应跳过 PC=8 的 ADDI x1,99"
    assert read_reg(dut, 2) == 8, f"JAL 链接值 x2={read_reg(dut, 2)}，期望 4+4=8"


@cocotb.test()
async def test_loop_accumulate(dut):
    """循环累加（loop.hex）：5 轮 acc++，x1=5、x2=0；BNE -8 后向分支覆盖。"""
    cocotb.start_soon(Clock(dut.clk, 10, units="ns").start())
    load_hex(dut, "loop.hex")
    await do_reset(dut)
    await run_cycles(dut, 17)

    assert read_reg(dut, 1) == 5, f"acc x1={read_reg(dut, 1)}"
    assert read_reg(dut, 2) == 0, f"counter x2={read_reg(dut, 2)}"

@cocotb.test()
async def test_cpi_baseline(dut):
    """CPI=1 精确周期断言（基线程序 loop.hex，动态 17 条指令）。

    手算轨迹：
      第 16 周期末：执行完第 16 条（第 5 轮 ADDI x2,x2,-1），
                     pc 应停在 16（最后一条 BNE 的地址），x1=5、x2=0。
      第 17 周期末：执行完第 17 条（BNE 不跳转），pc 应到 20（自环入口）。
    早一个周期 pc 还没到自环、晚一个周期已在自环空转——两边都卡死，
    直接证明每周期恰好退休一条指令，而不是“跑够预算后结果碰巧对”。
    """
    cocotb.start_soon(Clock(dut.clk, 10, units="ns").start())
    load_hex(dut, "loop.hex")
    await do_reset(dut)

    await run_cycles(dut, 16)
    assert int(dut.pc.value) == 16, f"16 周期末 pc={int(dut.pc.value)}，期望 16"
    assert read_reg(dut, 1) == 5
    assert read_reg(dut, 2) == 0

    await run_cycles(dut, 1)
    assert int(dut.pc.value) == 20, f"17 周期末 pc={int(dut.pc.value)}，期望 20"
    assert read_reg(dut, 1) == 5
    assert read_reg(dut, 2) == 0
