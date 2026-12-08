"""M0 / M1 / M2 / M3 / s3 / s3s 各档共用的 cocotb helper。

启动时钟、载入 hex、复位、数周期、读寄存器这些开场在每一档都完全相同；复制多份必然
漂移，而这里的相位坑（RisingEdge 之后要 ReadOnly 才能读到非阻塞更新的结果）
只要有一份写错，就会伪装成 RTL bug。所以一处实现、各档导入。

唯一测试缝仍是核顶层接口（clk / rst + 顶层存储数组）。
"""

import os

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ReadOnly, ReadWrite, RisingEdge, Timer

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


async def boot_fresh(dut, hex_name):
    """清空 dmem 后再走 boot，供 M1 的流水线测试使用。

    同一个仿真进程里多个 cocotb 测试共享顶层 dmem（RTL 按 M0 约定不复位它），
    前一个测试写过的字会残留。M1 的定向测试要从未污染的 dmem 出发，所以在
    载入程序前先清零；test_m0 的程序自己写 dmem，仍用 boot，行为不变。
    """
    for i in range(256):
        dut.dmem[i].value = 0
    await boot(dut, hex_name)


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


def check_vregs(dut, expected):
    """按 {vreg 号: 期望 128bit 值} 断言向量寄存器堆。"""
    for idx, want in expected.items():
        got = int(dut.vregs[idx].value)
        assert got == want, f"v{idx}={got:#034x}, want {want:#034x}"


# ---------------------------------------------------------------------------
# 裸机档（s3 / s3s）专用：镜像装载 + 逐拍夹逼
# ---------------------------------------------------------------------------

# 裸机镜像的固定布局（tb/bare/link.ld 与 elf2img.py 锁定）。
BARE_IMEM_WORDS = 4096          # imem [0x0000, 0x4000)：16 KiB
BARE_DMEM_BASE = 0x0001_0000    # dmem [0x10000, 0x20000)：64 KiB
BARE_STACK_TOP = 0x0001_FF00    # C 启动代码建的栈顶
BARE_STACK_BOTTOM = BARE_STACK_TOP - 0x400


def bare_word(addr):
    """字节地址 → dmem 字索引（RTL 用 addr[15:2]，即区内偏移除以 4）。"""
    return (addr - BARE_DMEM_BASE) // 4


def _read_words(path):
    # 缺文件 = 这份映像没有这一段：注入型夹具只有指令段，dmem 全靠 seed。
    if not os.path.exists(path):
        return []
    with open(path, encoding="ascii") as f:
        return [int(line.strip(), 16) for line in f if line.strip()]


def load_bare(dut, prefix="bare_probe", dmem_words=None):
    """把裸机镜像的两份 hex 分别写进 imem / dmem，长度由镜像决定。

    与 load_hex 的差别只有长度：裸机 imem 是整块 4096 字（elf2img 落满整片
    指令存储），dmem 只到最后一条非零字。载入器只写镜像里的字——BSS 与栈一概
    不碰，清零与建栈是启动代码的职责，票 01 要证明的正是这件事。

    dmem_words 给定时用它代替镜像文件：票 06 要把导出的模型数据段和当前样本
    拼成一份 dmem（规则仍是「只装载映像和图像」，不注入结果）。
    """
    for i, word in enumerate(_read_words(os.path.join(HEX_DIR, prefix + ".imem.hex"))):
        dut.imem[i].value = word
    words = (dmem_words if dmem_words is not None
             else _read_words(os.path.join(HEX_DIR, prefix + ".dmem.hex")))
    for i, word in enumerate(words):
        dut.dmem[i].value = word


async def boot_bare(dut, prefix="bare_probe", seed=None, start_clock=True, dmem_words=None):
    """裸机档开场：起时钟、载入两份镜像、写预置字（BSS 垃圾 / 哨兵）、复位。

    seed 的键是 dmem 字索引；写在这里而不是测试里，只因为顺序必须早于复位。
    start_clock=False 用于同一用例里复载第二份夹具：cocotb 的 Clock 协程随用例
    结束而终止，但同一用例内已经在跑，再 start 一次会和第一个 Clock 抢 clk。
    """
    if start_clock:
        cocotb.start_soon(Clock(dut.clk, 10, units="ns").start())
    # 复载时仿真已在推进：写信号必须落在可写相位，否则报
    # "scheduled during a read-only sync phase"（载入、seed、复位都算写）。
    await ReadWrite()
    load_bare(dut, prefix, dmem_words)
    for index, value in (seed or {}).items():
        dut.dmem[index].value = value
    await do_reset(dut)


def read_dmem(dut, index):
    """读一个 dmem 字（架构状态观测）。"""
    return int(dut.dmem[index].value)


async def run_until(dut, done, cap):
    """逐拍推进到 done() 首次为真，返回 (N, 前一拍的结果)。

    逐拍判定本身就是夹逼：N 是首个满足条件的拍，而返回的第二项是 N-1 拍的
    取样——调用方断言它为假，就等于断言「前一拍真的还没完成」，不是跑够预算
    碰巧对。超过 cap 拍仍不满足就判失败，超时必须有上界。
    """
    for n in range(1, cap + 1):
        before = done()
        await run_cycles(dut, 1)
        if done():
            dut._log.info(f"run_until: N={n}")
            return n, before
    raise AssertionError(f"{cap} 拍内没有到达终态")
