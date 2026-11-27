"""M0 / M1 三个核共用的 cocotb helper。

三个测试文件的启动时钟、载入 hex、复位、数周期、读寄存器完全相同；复制三份必然
漂移，而这里的相位坑（RisingEdge 之后要 ReadOnly 才能读到非阻塞更新的结果）
只要有一份写错，就会伪装成 RTL bug。所以一处实现、三处导入。

唯一测试缝仍是核顶层接口（clk / rst + 顶层存储数组）。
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


async def boot(dut, hex_name):
    """每个定向测试的固定开场：启动时钟、载入 hex、复位。"""
    cocotb.start_soon(Clock(dut.clk, 10, units="ns").start())
    load_hex(dut, hex_name)
    await do_reset(dut)
