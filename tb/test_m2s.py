"""m2s 纯标量档（core_m2.sv，VECTOR_EN=0）的 cocotb 定向测试。

唯一测试缝仍是 core_top 顶层：clk / rst + regs / imem / dmem / pc。
m2s 不观测 vregs——向量后端在 elaboration 期被 generate 剥离，vregs 只是为
保持层次化观测接口稳定而保留的声明，不构成这一档的架构状态。

前 26 项直接从 test_m1b 导入，而不是复制：cocotb 1.9.2 会发现模块命名空间
中的 Test 实例。导入项在 m2s 上原样通过，等价于「M1b 标量前端逐拍不变」的
强断言；每项自带 N-1 / N 两边夹逼，loop.hex 的 N=28 也包含在内。

本文件新增的两项只观察标量架构状态、dmem 哨兵与精确周期：custom-0 在
m2s 必须和未知 opcode 一样顺序流过，不发射、不停顿、不写 dmem。
"""

import cocotb

from test_m1b import *  # noqa: F401,F403 — 复用 26 项逐拍等价断言
from common import boot as boot_keep_mem
from common import check_dmem, check_regs, read_reg, run_cycles


# ---------------------------------------------------------------------------
# VECTOR_EN=0 的译码边界：custom-0 与未知 opcode 等价
# ---------------------------------------------------------------------------

@cocotb.test()
async def test_scalar_nop_baseline(dut):
    """scalar_nop.hex：普通 NOP 孪生基准，N=10。

    预置 dmem[0..3]={0xAAAAAAAA,0xBBBBBBBB,0xCCCCCCCC,0xDDDDDDDD}。
    d1 建基址、d2 LW 读字 0、d3/d5 NOP、d4 写 x3=7、d6 ADD x4=x3+x3。
    d2→d6 的距离为 4，x3→x4 距离 2，全部 forwarding/寄存器堆可见，无停顿。
    d6 是第 6 条动态指令，WB 写回沿 N=6+4=10；e9 时 x4 仍为 0。
    N 后再跑 10 拍，确认自环没有迟到副作用、四个哨兵不变。
    """
    sentinels = [0xAAAAAAAA, 0xBBBBBBBB, 0xCCCCCCCC, 0xDDDDDDDD]
    for i, value in enumerate(sentinels):
        dut.dmem[i].value = value
    await boot_keep_mem(dut, "scalar_nop.hex")

    await run_cycles(dut, 9)
    assert read_reg(dut, 4) == 0, "第 9 拍 x4 不应已写回"
    await run_cycles(dut, 1)
    check_regs(dut, {0: 0, 1: 0, 2: 0xAAAAAAAA, 3: 7, 4: 14})
    check_dmem(dut, dict(enumerate(sentinels)))

    await run_cycles(dut, 10)
    check_regs(dut, {1: 0, 2: 0xAAAAAAAA, 3: 7, 4: 14})
    check_dmem(dut, dict(enumerate(sentinels)))


@cocotb.test()
async def test_vec_nop_flow(dut):
    """vec_nop.hex：m2s 下 custom-0 按未知 opcode 流过，N=10。

    与 scalar_nop 同一骨架，只把两条 NOP 换成 VLE32 v1,0(x2) 与
    VSE32 v1,0(x0)。x2 是前一条 LW 的目的寄存器：若译码门缺失，VLE 的
    id_uses_rs1=1 会撞上 id_ex 中的 LW，产生一格幻影 load-use，N 变为 11。
    若向量后端泄漏，VSE 会把复位的 v1=0 写进 dmem[0..3]，哨兵红。
    因此值断言与 N=10 的夹逼分别卡死「后端剥离」与「源字段门」两种缺陷。
    """
    sentinels = [0xAAAAAAAA, 0xBBBBBBBB, 0xCCCCCCCC, 0xDDDDDDDD]
    for i, value in enumerate(sentinels):
        dut.dmem[i].value = value
    await boot_keep_mem(dut, "vec_nop.hex")

    await run_cycles(dut, 9)
    assert read_reg(dut, 4) == 0, "第 9 拍 x4 不应已写回"
    check_dmem(dut, dict(enumerate(sentinels)))
    await run_cycles(dut, 1)
    check_regs(dut, {0: 0, 1: 0, 2: 0xAAAAAAAA, 3: 7, 4: 14})
    check_dmem(dut, dict(enumerate(sentinels)))

    await run_cycles(dut, 10)
    check_regs(dut, {1: 0, 2: 0xAAAAAAAA, 3: 7, 4: 14})
    check_dmem(dut, dict(enumerate(sentinels)))


# ---------------------------------------------------------------------------
# MUL：两档共享的公平标量点积基线（EX 单周期、低 32 位回绕）
# ---------------------------------------------------------------------------

@cocotb.test()
async def test_mul_basic(dut):
    """mul_basic.hex：7×9=63，N=7。

    x1/x2 分别距离 MUL 2/1 条，由 MEM/WB→ID 与 EX/MEM→EX forwarding
    接住，零停顿。d3 MUL 在 e7 写回 x3；e6 时仍为 0。
    """
    await boot_keep_mem(dut, "mul_basic.hex")
    await run_cycles(dut, 6)
    assert read_reg(dut, 3) == 0, "第 6 拍 x3 不应已写回"
    await run_cycles(dut, 1)
    check_regs(dut, {1: 7, 2: 9, 3: 63})


@cocotb.test()
async def test_mul_neg(dut):
    """mul_neg.hex：(-3)×(-5)=15、(-3)×(-4)=12，N=9。

    低 32 位位模式与符号解释无关；两次 MUL 都零停顿，d5 在 e9 写 x5。
    """
    await boot_keep_mem(dut, "mul_neg.hex")
    await run_cycles(dut, 8)
    assert read_reg(dut, 5) == 0, "第 8 拍 x5 不应已写回"
    await run_cycles(dut, 1)
    check_regs(dut, {1: 0xFFFFFFFD, 2: 0xFFFFFFFB, 3: 15, 4: 0xFFFFFFFC, 5: 12})


@cocotb.test()
async def test_mul_wrap(dut):
    """mul_wrap.hex：0x10000×0x10001 低 32 位=0x10000，N=7。

    Python golden：(0x10000 * 0x10001) & 0xFFFFFFFF = 65536。刻意选非零
    回绕值，避免「MUL 未执行」与「MUL 算对」不可区分。全部 forwarding。
    """
    assert ((0x10000 * 0x10001) & 0xFFFFFFFF) == 0x10000
    await boot_keep_mem(dut, "mul_wrap.hex")
    await run_cycles(dut, 6)
    assert read_reg(dut, 3) == 0, "第 6 拍 x3 不应已写回"
    await run_cycles(dut, 1)
    check_regs(dut, {1: 0x10000, 2: 0x10001, 3: 0x10000})


@cocotb.test()
async def test_mul_raw(dut):
    """mul_raw.hex：MUL→ADD→MUL 距离 1 链，42→84→504，N=9。

    两对 RAW 都由 EX/MEM→EX forwarding 接住，零停顿；d5 在 e9 写 x5。
    """
    await boot_keep_mem(dut, "mul_raw.hex")
    await run_cycles(dut, 8)
    assert read_reg(dut, 5) == 0, "第 8 拍 x5 不应已写回"
    await run_cycles(dut, 1)
    check_regs(dut, {1: 6, 2: 7, 3: 42, 4: 84, 5: 504})


@cocotb.test()
async def test_mul_load_use(dut):
    """mul_load_use.hex：LW→MUL 停 1 拍，9×9=81，N=8。

    load-use 只看 id_ex.mem_read，与消费者是 ALU 还是 MUL 无关；d3 的
    WB 沿为 3+4+1=8。e7 时 x3 仍为 0。
    """
    dut.dmem[0].value = 9
    await boot_keep_mem(dut, "mul_load_use.hex")
    await run_cycles(dut, 7)
    assert read_reg(dut, 3) == 0, "第 7 拍 x3 不应已写回"
    await run_cycles(dut, 1)
    check_regs(dut, {1: 0, 2: 9, 3: 81})


@cocotb.test()
async def test_mul_store(dut):
    """mul_store.hex：MUL→SW 零停顿 + BEQ taken 冲刷，N=9。

    d3 MUL 的值由 EX/MEM→EX forwarding 送给 d4 SW；d4 在 MEM 的 e7 写
    dmem[0]=20。BEQ 读 x3/x4 均 forwarding，e8 决议 taken、冲刷 PC24 的
    错误路径 JAL。周期口径是 regs+dmem 首次齐全：d5 的 WB 沿为 5+4=9，
    因此 e7 时 dmem 已写入但 x4 仍为 0，e8 时 x4 仍为 0，e9 才写回。
    额外 10 拍后复查完整终态，覆盖 taken 冲刷之后的状态。
    """
    dut.dmem[0].value = 0
    await boot_keep_mem(dut, "mul_store.hex")
    await run_cycles(dut, 6)
    assert int(dut.dmem[0].value) == 0, "第 6 拍 dmem[0] 不应已写入"
    await run_cycles(dut, 1)
    check_regs(dut, {1: 5, 2: 4, 3: 20})
    check_dmem(dut, {0: 20})
    assert read_reg(dut, 4) == 0, "第 7 拍 x4 不应已写回"
    await run_cycles(dut, 1)
    assert read_reg(dut, 4) == 0, "第 8 拍 x4 不应已写回"
    await run_cycles(dut, 1)
    check_regs(dut, {1: 5, 2: 4, 3: 20, 4: 20})
    check_dmem(dut, {0: 20})
    await run_cycles(dut, 10)
    check_regs(dut, {1: 5, 2: 4, 3: 20, 4: 20})
    check_dmem(dut, {0: 20})


@cocotb.test()
async def test_dot16_scalar(dut):
    """16 元素点积的纯标量基线（dot16_scalar.hex）：N=182。

    预置 a[0..15]=1..16、b[0..15]=16..1；两档都把和写 dmem[32]，dmem[33]
    是 0x11111111 哨兵。golden=sum((i+1)*(16-i) for i in range(16))=816。
    动态指令数 134 = 4 条 prologue + 16×8 条循环体 + SW/JAL。前 15 轮
    BNE taken 各冲刷 2 拍，16 轮 LW x6→MUL 各停 1 拍，其余依赖全 forwarding。
    最后改变架构状态的是第 133 条动态指令 SW，MEM 写沿
    N = 133 + 3 + 16 + 15×2 = 182。架构状态探针实测 e182 首次 dmem[32]=816，
    e181 仍为 0，与手算一致。加速比只取同一 kernel 的周期数比，不报频率、
    功耗或面积；逐 lane 后端 MAC 吞吐也是 1 MAC/拍，并非 lane 并行。
    向量档 IPC 43/92≈0.47 反而低于本档 134/182≈0.74，IPC 不是卖点。
    """
    golden = sum((i + 1) * (16 - i) for i in range(16))
    assert golden == 816
    for i in range(40):
        dut.dmem[i].value = 0
    for i in range(16):
        dut.dmem[i].value = i + 1
        dut.dmem[16 + i].value = 16 - i
    dut.dmem[33].value = 0x11111111
    await boot_keep_mem(dut, "dot16_scalar.hex")

    await run_cycles(dut, 181)
    assert read_reg(dut, 3) == 816, "第 181 拍 acc 应已写回，但输出尚未存储"
    assert int(dut.dmem[32].value) == 0, "第 181 拍 dmem[32] 不应已写入"
    await run_cycles(dut, 1)
    check_regs(dut, {1: 64, 2: 128, 3: 816, 4: 0, 5: 16, 6: 1, 7: 16})
    check_dmem(dut, {32: 816, 33: 0x11111111, 36: 0, 37: 0, 38: 0, 39: 0})

    await run_cycles(dut, 10)
    check_regs(dut, {1: 64, 2: 128, 3: 816, 4: 0, 5: 16, 6: 1, 7: 16})
    check_dmem(dut, {32: 816, 33: 0x11111111, 36: 0, 37: 0, 38: 0, 39: 0})
