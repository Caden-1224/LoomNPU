"""s3 裸机档（rtl/core_m3.sv：VECTOR_EN=1 / EXT_ISA=1，16 KiB imem / 64 KiB dmem）。

这一档的判据不是「跑个 C 程序」，而是四条硬件事实同时成立：

  1. 取指与访存越过旧核的 256 字边界不回绕：`.text.hi`（函数 compute）在字 256、
     `.data.high` 在 dmem 字 256。若地址仍被截到 8 位，compute 会读回 imem[0]，
     高位字会改写低位字——两者的结果值都会错，不靠看 PC 断言。
  2. C 启动（建栈 + 清 BSS）是程序自己做的：载入器只写镜像里的字，BSS 字在
     释放复位前被写成垃圾，栈保留区底部放哨兵。
  3. 结果先写、完成标志后写，两条独立的 dmem 写，先后顺序可判（完成标志是最后
     到达终值的那一拍）。
  4. 同一份 ELF 拆出的两份镜像，在 s3s（向量与命令流在 elab 期剥掉）上跑出同样
     的架构结果——test_s3s 直接复用本文件的用例。

周期口径：释放复位起数上升沿，到 result=66 且 done_flag=1 首次同时成立。N 由
run_until 逐拍给出（它同时返回 N-1 拍的取样，用来钉死「前一拍还没完成」），之后
再跑 20 拍确认状态稳定、哨兵未被动过。实测 N 记在 DEVNOTES。
"""

import cocotb

from common import (
    BARE_STACK_BOTTOM,
    bare_word,
    boot_bare,
    check_dmem,
    read_dmem,
    run_cycles,
    run_until,
)

# 镜像符号（tb/hex/bare_probe.json，由 elf2img.py 从 ELF 里取，不手写地址）：
#   low_word 0x10000  in_a 0x10004  in_b 0x10008  high_word 0x10400
#   done_flag 0x10404  result 0x10408  bss_word 0x1040c（.bss 0x10404..0x10410）
LOW_WORD = bare_word(0x0001_0000)
IN_A = bare_word(0x0001_0004)
IN_B = bare_word(0x0001_0008)
HIGH_WORD = bare_word(0x0001_0400)
DONE = bare_word(0x0001_0404)
RESULT = bare_word(0x0001_0408)
BSS = bare_word(0x0001_040C)
RESULT_SENTINEL = bare_word(0x0001_0410)
STACK_SENTINEL = bare_word(BARE_STACK_BOTTOM)

# 初值与终值（探针 C 源码：7×9+2=65 由高位函数算，调用者 +1 → 66）。
LOW_INIT = 0x11223344
HIGH_INIT = 0x55667788
HIGH_FINAL = 0x55667789
RESULT_FINAL = 66

# 预置哨兵：三个值互不相同，谁被踩了一眼就能认出来是哪一个。
BSS_GARBAGE = 0xDEADBEEF     # 载入器写脏，必须由启动代码清成 0
STACK_GARBAGE = 0x5EED5EED   # 栈保留区最低一字：栈溢出/错位会踩它
RESULT_GARBAGE = 0xCAFEBABE  # 结果区之后一字：结果写错地址会踩它

# 超时上界：整条路径约 40 条指令，逐级流水 + 一次调用 6 拍，200 拍是很宽的上界。
CYCLE_CAP = 200


async def _run_probe(dut):
    """载入镜像、布置哨兵与 BSS 垃圾、复位，跑到完成，返回 (N, N-1 取样)。"""
    await boot_bare(
        dut,
        seed={
            BSS: BSS_GARBAGE,
            STACK_SENTINEL: STACK_GARBAGE,
            RESULT_SENTINEL: RESULT_GARBAGE,
            DONE: 0,
            RESULT: 0,
        },
    )

    def finished():
        return read_dmem(dut, DONE) == 1 and read_dmem(dut, RESULT) == RESULT_FINAL

    n, before = await run_until(dut, finished, CYCLE_CAP)
    # 夹逼：N-1 拍必须还没完成（完成标志最后发布，是终态里最晚的一份）。
    assert before is False, f"第 {n - 1} 拍就已经完成，完成标志的先后顺序不成立"
    assert n <= CYCLE_CAP, f"N={n} 超过上界 {CYCLE_CAP}"
    return n


def _check_arch(dut):
    """核对全部可观察的架构结果：数据、BSS、结果区与栈哨兵。"""
    check_dmem(
        dut,
        {
            LOW_WORD: LOW_INIT,               # 低字原样写回，没被高位字改写
            IN_A: 7,                          # 输入来自数据镜像，不是立即数
            IN_B: 9,
            HIGH_WORD: HIGH_FINAL,            # 高位字 +1，写在 dmem 字 256
            DONE: 1,                          # 应用完成标志
            RESULT: RESULT_FINAL,             # 7×9+2+1
            BSS: 0,                           # 启动代码清的，不是载入器清的
            RESULT_SENTINEL: RESULT_GARBAGE,  # 结果写错地址会踩它
            STACK_SENTINEL: STACK_GARBAGE,    # 栈溢出/错位会踩它
        },
    )


@cocotb.test()
async def test_bare_boot(dut):
    """同一份 ELF 的两份镜像：从复位跑到 C 启动、真实 MUL、栈访问、调用返回。"""
    n = await _run_probe(dut)
    cocotb.log.info(f"首次完成周期 N={n}（上界 {CYCLE_CAP}）")
    _check_arch(dut)

    # 终态稳定：再跑 20 拍，自环不能有迟到副作用，哨兵不能被迟到写踩到。
    await run_cycles(dut, 20)
    _check_arch(dut)


@cocotb.test()
async def test_high_word_not_aliased(dut):
    """`.data.high` 在 dmem 字 256：旧 8 位索引会把高字与低字折叠成一个字。

    这条单独列出来是因为它的读法不同：不等终态，只要看到「高字已经 +1 而低字
    仍是初值」就说明两个地址是两个字，截断后的核会低字变成 0x55667789。
    """
    await boot_bare(dut, seed={BSS: BSS_GARBAGE, DONE: 0, RESULT: 0})
    await run_cycles(dut, CYCLE_CAP)
    check_dmem(dut, {LOW_WORD: LOW_INIT, HIGH_WORD: HIGH_FINAL})
