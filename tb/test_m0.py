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
