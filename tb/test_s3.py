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

import json
import os

import cocotb

from common import (
    BARE_STACK_BOTTOM,
    HEX_DIR,
    bare_word,
    boot_bare,
    check_dmem,
    read_dmem,
    run_cycles,
    run_until,
)

# ============================================================================
# 票 02：C 提交并复用 M3 描述符（tb/bare/job_probe.c，布局 job.ld）
#
# 判据与票 01 不同：那里证明的是「镜像能越过旧边界」，这里证明的是「软件能驱动
# 后端」——描述符由 C 填、VSTART 由 C 发、done 由硬件写，然后同一个描述符地址
# 被重写一次，第二个 job 整条通路（输入、权重、输出、计数）都在旧 256 字边界之上。
#
# 下面的字索引全部来自 job.ld 的地址表（字节地址减 0x10000 再除以 4），不手写
# 地址：布局脚本与测试写的是同一张表的两面。
# ============================================================================
JOB_PREFIX = "bare_job"

JOB_A_IN, JOB_A_W, JOB_A_OUT = 64, 68, 72        # job A：K=4、R=1，合计 10
APP_Y0, APP_Y1, APP_DONE = 100, 101, 102        # C 发布的应用可见结果
DESC = 300                                      # 描述符基址：in/w/out/K/R/done
DESC_TAIL = 306                                 # 描述符之后 4 个哨兵字
IN_B, W_B, OUT_B, OUT_B_TAIL = 510, 770, 1290, 1292

DESC_IN, DESC_W, DESC_OUT, DESC_K, DESC_R, DESC_DONE = (
    DESC, DESC + 1, DESC + 2, DESC + 3, DESC + 4, DESC + 5)

# 描述符里 C 应写进去的字段值（字节地址；K=260、R=2 是第二个 job 的形状）。
EXPECT_DESC = {DESC_IN: 0x0001_07F8, DESC_W: 0x0001_0C08, DESC_OUT: 0x0001_1428,
               DESC_K: 260, DESC_R: 2, DESC_DONE: 1}

# 第两个 job 的结果：行内点积 1×3+3×4+2×5 = 25；第二行 1×7+3×6+2×11 = 47。
JOB_B_RESULT = (25, 47)
JOB_A_RESULT = 10                                # 第一个 job 的输出，不能被重写覆盖

# 哨兵字集合：低页别名位置（510/512/769/1000..1292 截到低 8 位会落进来）、
# 两个 job 的尾部与描述符之后。它们的值互不相同，谁被踩了一眼就能认出来。
SENTINEL_WORDS = (list(range(0, 12)) + list(range(73, 80)) + list(range(232, 240))
                  + [254, 255] + list(range(DESC_TAIL, DESC_TAIL + 4))
                  + list(range(OUT_B_TAIL, OUT_B_TAIL + 4)))

# 超时上界：job B 有 ceil(260/4)=65 个 chunk、两行，约 650 条向量微操作，
# 每条几拍；2 万拍是很宽的上界，实测 N 记在 DEVNOTES。
JOB_CYCLE_CAP = 20000

# 逐拍取样的字：done、job A 输出、job B 两个输出、应用可见结果与标志。
# 顺序判据要靠它们：每次 done 置 1 的那一刻，对应输出必须已经齐了。
WATCH = (DESC_DONE, JOB_A_OUT, OUT_B, OUT_B + 1, APP_Y0, APP_Y1, APP_DONE)
W_DONE, W_A, W_B0, W_B1, W_Y0, W_Y1, W_APP = range(len(WATCH))


async def _sample_dmem(dut, words, out, limit):
    """逐拍把一组 dmem 字的当前值追加到 out（一个采样一行），最多 limit 行。

    顺序判据要靠它：done 被写 1、软件清 0、硬件再写 1，三次都是 dmem 里的字，
    终态只剩一个 1；只有逐拍取样才能证明中间那次 0 真的发生过。
    用上限自然退出而不是 cancel：cancel 会让挂起的 await 抛 CancelledError，
    cocotb 会为此报 FutureWarning，而这里本来就不需要中断。
    """
    while len(out) < limit:
        out.append([read_dmem(dut, w) for w in words])
        await run_cycles(dut, 1)


def _fold(values):
    """折叠相邻重复值，把逐拍取样变成「状态序列」。"""
    return [v for i, v in enumerate(values) if i == 0 or v != values[i - 1]]


async def _run_job_probe(dut, seed=None):
    """载入 job_probe 镜像、开取样器、跑到应用完成，返回 (N, before, samples, 哨兵快照)。"""
    await boot_bare(dut, prefix=JOB_PREFIX, seed=seed)
    # 哨兵快照必须在开跑之前取：之后的断言是「一个都没被动过」。
    pre = [read_dmem(dut, w) for w in SENTINEL_WORDS]
    samples = []
    cocotb.start_soon(_sample_dmem(dut, WATCH, samples, JOB_CYCLE_CAP))

    def finished():
        return read_dmem(dut, APP_DONE) == 1

    n, before = await run_until(dut, finished, JOB_CYCLE_CAP)
    return n, before, samples, pre


@cocotb.test()
async def test_job_reuse_descriptor(dut):
    """C 自己填描述符 → 发 VSTART → 轮询 done → 重写同一描述符再跑第二个 job。

    四条判据各自有独立的现象，不靠一个总开关断言：
      1. done 的取样序列必须是 0→1→0→1：1 是硬件写的，中间那个 0 只有软件能写
         （票面要求「软件把 done 清 0」可观察），最后一个 1 是第二个 job 的。
      2. 第二个 job 的结果 [25, 47]：整条通路在旧 256 字边界之上，行步长是全宽 K=260。
      3. 第一个 job 的输出仍是 10、两个 job 的哨兵一字未动：第二次提交没踩别人。
      4. 描述符六个字段全是 C 写的值（含 14 位字节地址）：推送靠真正的描述符，
         不是 RTL 里的固定值。
    """
    n, before, samples, pre = await _run_job_probe(dut)
    assert before is False, f"第 {n - 1} 拍就已经完成（应用标志先于结果？）"
    assert n <= JOB_CYCLE_CAP, f"N={n} 超过上界 {JOB_CYCLE_CAP}"
    # 完成那一拍也要有采样：取样器与 run_until 在同一拍被唤醒，谁先排到不确定
    samples.append([read_dmem(dut, w) for w in WATCH])
    cocotb.log.info(f"两个 job 完成周期 N={n}（上界 {JOB_CYCLE_CAP}），采样 {len(samples)} 拍")

    check_dmem(dut, EXPECT_DESC)

    # 3. 架构结果
    check_dmem(dut, {JOB_A_OUT: JOB_A_RESULT,
                     OUT_B + 0: JOB_B_RESULT[0], OUT_B + 1: JOB_B_RESULT[1],
                     APP_Y0: JOB_B_RESULT[0], APP_Y1: JOB_B_RESULT[1],
                     APP_DONE: 1})
    assert pre and len(set(pre)) == len(pre), f"哨兵初值不是互不相同的数据：{pre}"
    post = [read_dmem(dut, w) for w in SENTINEL_WORDS]
    clobbered = [(w, a, b) for w, a, b in zip(SENTINEL_WORDS, pre, post) if a != b]
    assert not clobbered, f"哨兵被踩（字, 初值, 现值）：{clobbered}"

    # 1. done 的取样序列：折叠相邻重复后必须是 0→1→0→1
    assert _fold([s[W_DONE] for s in samples]) == [0, 1, 0, 1], (
        f"done 序列 {_fold([s[W_DONE] for s in samples])}，预期 0→1→0→1")

    # 2. 每次 done 置 1 的那一刻，对应输出已经齐了（硬件写序：先结果、后 done 写回）
    rises = [i for i in range(1, len(samples))
             if samples[i][W_DONE] == 1 and samples[i - 1][W_DONE] == 0]
    assert len(rises) == 2, f"done 上升沿 {len(rises)} 次，预期 2 次"
    assert samples[rises[0]][W_A] == JOB_A_RESULT, (
        f"job A 的 done 置 1 时输出还是 {samples[rises[0]][W_A]}")
    assert tuple(samples[rises[1]][W_B0:W_B1 + 1]) == JOB_B_RESULT, (
        f"job B 的 done 置 1 时输出还是 {samples[rises[1]][W_B0:W_B1 + 1]}")

    # 3. 应用层发布：done 变 1 之后才读结果，结果齐了才写应用标志
    first_y = next(i for i, s in enumerate(samples) if s[W_Y0] or s[W_Y1])
    first_app = next(i for i, s in enumerate(samples) if s[W_APP] == 1)
    assert samples[first_y][W_DONE] == 1, "应用结果在第二个 job 的 done 之前就写了"
    assert first_y <= first_app, f"应用标志（第 {first_app} 拍）先于结果（第 {first_y} 拍）"
    assert (samples[first_app][W_Y0], samples[first_app][W_Y1]) == JOB_B_RESULT, (
        f"应用标志发布时结果还是 {samples[first_app][W_Y0:W_Y1 + 1]}")

    # 终态稳定
    await run_cycles(dut, 20)
    check_dmem(dut, EXPECT_DESC)


@cocotb.test()
async def test_job_descriptor_not_prefilled(dut):
    """把描述符先写成垃圾，C 必须全部覆盖——证明跑的是 C 填的描述符。

    与上一条的区别只在种子里：镜像里的描述符本来就是 0，读回 0 也能迁就到
    「没人写过」。这里预先塞六个垃圾字（含一个非零 done），任何字段没被 C
    重写就会原样留下来，一眼可见。
    """
    poison = {DESC + i: 0xBADD_0000 + i for i in range(6)}
    poison[DESC_DONE] = 1              # 上一份 job 留下的 done：C 必须先清 0
    n, before, samples, _ = await _run_job_probe(dut, seed=poison)
    assert before is False, f"第 {n - 1} 拍就已经完成"
    check_dmem(dut, EXPECT_DESC)
    check_dmem(dut, {APP_DONE: 1, APP_Y0: JOB_B_RESULT[0], APP_Y1: JOB_B_RESULT[1]})
    # 种子里的 1 → C 清 0 → job A 写 1 → C 清 0 → job B 写 1：五个状态一个不能少
    samples.append([read_dmem(dut, DESC_DONE)])
    folded = _fold([s[W_DONE] for s in samples])
    assert folded == [1, 0, 1, 0, 1], (
        f"种子里的 done=1 没被软件先清 0（或最后没被硬件写回 1）：{folded}")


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



# ============================================================================
# 票 03：双档 int8 dot / matvec（tb/bare/ops_probe.c，布局 ops.ld）
#
# 一份 C 程序、两份映像：s3s 链 int8ops_scalar.c（MUL 循环），s3 链
# int8ops_vec.c（六字描述符 + VSTART）。所以两档跑的是同一组断言，只有前缀
# 不同——判据是「两边都等于宿主整数算出的值」，不是「两边相等」。
#
# 契约（两档必须一致）：元素在 dmem 里是符号扩展的 32 位字，不做 packed；
# 逻辑 K 与物理 kpad 分开，kpad = (K+3) & ~3，行步长是 kpad 而不是 K。
# 第二个用例（R=3）专门抓「拿逻辑 K 当行步长」：行步长少 3 个字，第二、三行
# 会读到上一行的补零区，结果会明显错。
#
# 字索引全部来自 ops.ld 的地址表（字节地址减 0x10000 再除以 4），且经 ELF 符号
# 核对——测试不手写地址。
# ============================================================================

OPS_PREFIX_VEC = "bare_ops_s3"
OPS_PREFIX_SCALAR = "bare_ops_s3s"
OPS_CAP = 4000                    # 周期上界：标量档最慢，实测 N 记在 DEVNOTES

OPS_X = [-128, 127, -3, 2, -1]                       # int8 语义的输入
OPS_W5 = [1, -1, -2, 4, 5]                           # K=5 的权重
OPS_WMV = [(1, -1, -2, 4, 5), (-1, 0, 3, -2, 1), (0, 1, 0, 0, -7)]
KPAD = 8                                             # (5+3) & ~3

# 三个预期值在票面里是手算的常数，测试里仍用宿主整数重算一遍：两边对不上
# 就说明票面的数据或测试的布局理解有一个是错的。
EXPECT_DOT, EXPECT_MV, EXPECT_DOT4 = -246, [-246, 114, 134], -241


def _golden_dot(x, w, k):
    return sum(x[i] * w[i] for i in range(k))


def _symbols(prefix):
    """从 ELF 符号表取缓冲区地址，换成 dmem 字索引。"""
    with open(os.path.join(HEX_DIR, prefix + ".json"), encoding="utf-8") as f:
        meta = json.load(f)
    return {name: bare_word(addr) for name, addr in meta["symbols"].items()}


async def _check_int8_ops(dut, prefix):
    """载入一份算子映像、预置输入与权重、跑到应用完成，逐条核对。"""
    sym = _symbols(prefix)
    golden_dot = _golden_dot(OPS_X, OPS_W5, 5)
    golden_mv = [_golden_dot(OPS_X, row, 5) for row in OPS_WMV]
    golden_dot4 = _golden_dot(OPS_X, OPS_W5, 4)
    assert (golden_dot, golden_mv, golden_dot4) == (EXPECT_DOT, EXPECT_MV, EXPECT_DOT4)
    assert len(set(golden_mv)) == 3, "三行结果相同就抓不到行步长错误"

    # 种子：只写带符号输入、权重与补零区（镜像里这些字本来就是 0，显式写一遍
    # 才不会让「程序自带了向量」蒙混过去）。
    seed = {}
    for i in range(KPAD):
        seed[sym["ops_x"] + i] = OPS_X[i] & 0xFFFFFFFF if i < len(OPS_X) else 0
        seed[sym["ops_w5"] + i] = OPS_W5[i] & 0xFFFFFFFF if i < len(OPS_W5) else 0
    for r, row in enumerate(OPS_WMV):
        for i in range(KPAD):
            seed[sym["ops_wmv"] + r * KPAD + i] = row[i] & 0xFFFFFFFF if i < len(row) else 0

    await boot_bare(dut, prefix=prefix, seed=seed)
    pre = {w: read_dmem(dut, w) for w in seed}

    def finished():
        return read_dmem(dut, sym["ops_app_done"]) == 1

    n, before = await run_until(dut, finished, OPS_CAP)
    assert before is False, f"{prefix}: 第 {n - 1} 拍就已经完成"
    assert n <= OPS_CAP, f"{prefix}: N={n} 超过上界 {OPS_CAP}"
    cocotb.log.info(f"{prefix}: int8 ops 完成 N={n}（上界 {OPS_CAP}）")

    # 结果断言的是完整 32 位模式（负数即二补数全宽），不是只看低 8 位。
    expected = {
        sym["ops_dot_out"] + 1: golden_dot & 0xFFFFFFFF,     # 0xFFFFFF0A
        sym["ops_mv_out"] + 1: golden_mv[0] & 0xFFFFFFFF,
        sym["ops_mv_out"] + 2: golden_mv[1] & 0xFFFFFFFF,    # 114
        sym["ops_mv_out"] + 3: golden_mv[2] & 0xFFFFFFFF,    # 134
        sym["ops_dot4_out"] + 1: golden_dot4 & 0xFFFFFFFF,   # 0xFFFFFF0F
        sym["ops_app_done"]: 1,
    }
    check_dmem(dut, expected)

    # 哨兵：结果字两侧各一个，写成 y[r+1] / y[-1] 会留下痕迹。
    check_dmem(dut, {sym["ops_dot_out"]: 0xA11A0001, sym["ops_dot_out"] + 2: 0xA11A0002,
                     sym["ops_mv_out"]: 0xA11B0001, sym["ops_mv_out"] + 4: 0xA11B0002,
                     sym["ops_dot4_out"]: 0xA11C0001, sym["ops_dot4_out"] + 2: 0xA11C0002,
                     sym["ops_app_pad"]: 0xA11D0001, sym["ops_app_pad"] + 1: 0xA11D0002})

    # 输入与权重一字未改（算子只读调用方的缓冲区，不在 kernel 里重排/复制权重）。
    changed = [(w, v, read_dmem(dut, w)) for w, v in pre.items() if read_dmem(dut, w) != v]
    assert not changed, f"{prefix}: 输入/权重被改写（字, 初值, 现值）：{changed}"

    # 完成之后稳定：再跑 20 拍，迟到的硬件写不能改结果或踩哨兵。
    await run_cycles(dut, 20)
    check_dmem(dut, expected)


@cocotb.test()
async def test_int8_ops_vector(dut):
    """s3：点积 / matvec / 无 padding 的点积全部走描述符 job。"""
    await _check_int8_ops(dut, OPS_PREFIX_VEC)


# 票 03 定向验收：为编译器补的三条基础指令（andi / slli / bge）的语义与依赖。
# 纯汇编映像（`tb/bare/isa_probe.S`），C 编译器不会自己生成这些边角值。
ISA_PREFIX = "bare_isa"
ISA_DONE = 271                     # 完成标志写在 dmem 字 271（0x10400 + 60）
ISA_CAP = 300                      # 几十条指令的程序，实测 N 记在 DEVNOTES
# 期望值逐条对应 isa_probe.S 的注释；负数按二补数全宽比较。
ISA_EXPECT = {
    256: 36,                       # 37 & ~3
    257: 5,                        # 37 & 7
    258: 37,                       # 37 << 0
    259: 0x80000000,               # 37 << 31（只取 instr[24:20]）
    260: (-48) & 0xFFFFFFFF,       # -3 << 4
    261: (-48) & 0xFFFFFFFF,       # -48 & -16
    262: 1,                        # INT32_MIN >= 0 为假 -> 不跳
    263: 1,                        # 5 >= 5 -> 跳
    264: 1,                        # -1 >= 1 为假 -> 不跳
    265: 1,                        # 5 >= (3-2) 前递进分支 -> 跳
    267: (-86) & 0xFFFFFFFF,       # xori -1（not）
    268: (-2) & 0xFFFFFFFF,        # -8 >>> 2（算术右移，高位补 1）
    269: (-1) & 0xFFFFFFFF,        # -1 >>> 31（全 1）
    270: (-8) & 0xFFFFFFFF,        # -16 >>> 1（变量移位量来自寄存器）
}


async def _check_isa_update(dut, prefix):
    """载入汇编映像、等完成标志，逐字核对边角语义。

    两档跑同一份映像不是省事：EXT_ISA 在 s3s 上同样打开，若门控只改了向量档的
    译码路径，这里会先炸。
    """
    await boot_bare(dut, prefix=prefix)
    done = lambda: read_dmem(dut, ISA_DONE) == 1
    n, before = await run_until(dut, done, ISA_CAP)
    assert before is False, f"{prefix}: 第 {n - 1} 拍就已经置位完成标志"
    cocotb.log.info(f"{prefix}: ISA 边角用例完成 N={n}（上界 {ISA_CAP}）")
    check_dmem(dut, ISA_EXPECT)
    await run_cycles(dut, 20)
    check_dmem(dut, ISA_EXPECT)     # 完成之后稳定


@cocotb.test()
async def test_isa_extended_decode(dut):
    """s3：andi / slli / bge 在向量档译码路径上的语义与依赖。"""
    await _check_isa_update(dut, ISA_PREFIX)


# 票 04 定向验收：最小二维卷积（单通道 / 单核 / stride=1 / valid / 互相关）。
CONV_PREFIX_VEC = "bare_conv_s3"
CONV_PREFIX_SCALAR = "bare_conv_s3s"
CONV_CAP = 3000                    # 4 个窗口 × 一次 dot 的量级，实测记在 DEVNOTES
CONV_KPAD = 8                      # 核 2×3 = 6 个元素，物理 8 字
CONV_IN = [[1, 2, 3, 4],
           [0, -1, 2, 1],
           [3, 1, 0, -2]]
CONV_KERN = [[1, -2, 3],
             [4, 0, -1]]
EXPECT_CONV = [[4, 3], [20, 4]]    # 票面给定的 2×2 输出


def _golden_conv(inp, kern):
    """按二维索引直接取窗口算互相关：不调用目标 dot，也不复用其取窗代码。

    权重原序（不翻转）——误翻转核会让 (0,1) 由 3 变别的值；行列互换会让输出
    形状变成 3×2 而不是 2×2。
    """
    ih, iw = len(inp), len(inp[0])
    kh, kw = len(kern), len(kern[0])
    oh, ow = ih - kh + 1, iw - kw + 1
    assert oh > 0 and ow > 0, "至少要有一个合法窗口"
    return [[sum(inp[r + kr][c + kc] * kern[kr][kc]
                 for kr in range(kh) for kc in range(kw))
             for c in range(ow)] for r in range(oh)]


async def _check_int8_conv(dut, prefix):
    sym = _symbols(prefix)
    golden = _golden_conv(CONV_IN, CONV_KERN)
    assert golden == EXPECT_CONV, f"宿主 golden 与票面不一致：{golden}"
    flat = [v for row in golden for v in row]

    # 种子：只写输入与核（核尾部两个字显式写 0，证明「补零是调用方契约」）。
    seed = {}
    for i, v in enumerate(v for row in CONV_IN for v in row):
        seed[sym["conv_in"] + i] = v & 0xFFFFFFFF
    for i in range(CONV_KPAD):
        seed[sym["conv_kern"] + i] = (CONV_KERN[i // 3][i % 3] & 0xFFFFFFFF
                                      if i < 6 else 0)

    await boot_bare(dut, prefix=prefix, seed=seed)
    pre = {w: read_dmem(dut, w) for w in seed}

    def finished():
        return read_dmem(dut, sym["conv_app_done"]) == 1

    n, before = await run_until(dut, finished, CONV_CAP)
    assert before is False, f"{prefix}: 第 {n - 1} 拍就已经完成"
    cocotb.log.info(f"{prefix}: int8 卷积完成 N={n}（上界 {CONV_CAP}）")

    # 结果：哨兵 / out[0][0..1] / out[1][0..1] / 哨兵（行主序，输出行宽 ow=2）。
    expected = {sym["conv_out"] + 1 + i: v & 0xFFFFFFFF for i, v in enumerate(flat)}
    expected[sym["conv_out"]] = 0xC0DE1001
    expected[sym["conv_out"] + 5] = 0xC0DE1002
    expected[sym["conv_app_done"]] = 1
    check_dmem(dut, expected)

    # 窗口缓冲区：只剩最后一个窗口（输入右下 2×3）+ 被清 0 的尾部。第四个窗口
    # 若没清 0 就会留着前一个窗口的元素（镜像初值是哨兵，一眼能看出）。
    last_win = [CONV_IN[1 + kr][1 + kc] & 0xFFFFFFFF for kr in range(2) for kc in range(3)]
    check_dmem(dut, {sym["conv_win"] + i: v for i, v in
                     enumerate(last_win + [0, 0])})

    # 应用标志之后、输入与核：一字未改。
    check_dmem(dut, {sym["conv_app_pad"]: 0xC0DE2001, sym["conv_app_pad"] + 1: 0xC0DE2002})
    changed = [(w, v, read_dmem(dut, w)) for w, v in pre.items() if read_dmem(dut, w) != v]
    assert not changed, f"{prefix}: 输入/核被改写（字, 初值, 现值）：{changed}"

    # 完成之后稳定。
    await run_cycles(dut, 20)
    check_dmem(dut, expected)


# ---------------------------------------------------------------------------
# 票 05：量化 MLP 核上推理（784 → 16 → 10）
#
# fixture 的稀疏描述与 tb/bare/mlp_probe.c 同源，但 golden 在宿主侧独立重算：
# 两层 matvec 用 Python 的整数累加，激活/饱和/argmax 也照契约重写一遍。测试
# 从不调用目标侧的取窗或推理代码。
# ---------------------------------------------------------------------------
MLP_PREFIX_VEC = "bare_mlp_s3"
MLP_PREFIX_SCALAR = "bare_mlp_s3s"
MLP_CAP = 400000               # 标量档 16×784 次乘加，实测 N 记在 DEVNOTES
MLP_IN, MLP_HID, MLP_OUT = 784, 16, 10
MLP_IN_DATA = {0: 7, MLP_IN - 1: 3}          # 首项 7、末项 3，其余 0
MLP_W1 = {(0, 0): -2, (1, 0): 1, (2, 0): 20, (3, 0): 2,
          (3, MLP_IN - 1): -1}
MLP_B1 = [8, 2, 120, 0] + [0] * (MLP_HID - 4)
MLP_SHIFT = [1] * 4 + [0] * (MLP_HID - 4)
MLP_W2 = {(2, 1): 1, (2, 2): 1, (7, 2): 1}
MLP_B2 = [-1, 0, 1, 0, 0, 0, 0, 5, 0, 0]


def _golden_mlp(b2):
    """独立整数 golden：顺序照契约（raw → +bias → ReLU → >>s → 饱和）。"""
    inp = [MLP_IN_DATA.get(i, 0) for i in range(MLP_IN)]
    raw = [sum(inp[i] * MLP_W1.get((r, i), 0) for i in range(MLP_IN))
           for r in range(MLP_HID)]
    biased = [raw[r] + MLP_B1[r] for r in range(MLP_HID)]
    hid = [min(127, max(0, biased[r]) >> MLP_SHIFT[r]) for r in range(MLP_HID)]
    raw2 = [sum(hid[i] * MLP_W2.get((c, i), 0) for i in range(MLP_HID))
            for c in range(MLP_OUT)]
    logits = [raw2[c] + b2[c] for c in range(MLP_OUT)]
    # 并列取最小类别号：(logit, -c) 取最大，等价于严格大于才换冠军。
    best = max(range(MLP_OUT), key=lambda c: (logits[c], -c))
    return raw, biased, hid, raw2, logits, best


async def _check_int8_mlp(dut, prefix, b2_class7=5):
    """载入 MLP 映像、等到完成标志，逐值核对整组结果（不是只看类别）。"""
    raw, biased, hid, raw2, logits, best = _golden_mlp(MLP_B2[:7] + [b2_class7] + MLP_B2[8:])
    assert raw[:4] == [-14, 7, 140, 11], f"宿主 golden 第一层原始和：{raw[:4]}"
    assert biased[:4] == [-6, 9, 260, 11], f"宿主 golden 加 bias：{biased[:4]}"
    assert hid == [0, 4, 127, 5] + [0] * 12, f"宿主 golden 激活：{hid}"
    assert logits == [-1, 0, 132, 0, 0, 0, 0, 132 if b2_class7 == 5 else 133, 0, 0], logits
    assert best == (2 if b2_class7 == 5 else 7), f"宿主 golden 类别：{best}"

    sym = _symbols(prefix)
    seed = {}
    if b2_class7 != MLP_B2[7]:
        seed[sym["mlp_b2"] + 7] = b2_class7 & 0xFFFFFFFF
    await boot_bare(dut, prefix, seed)

    done = lambda: read_dmem(dut, sym["mlp_app_done"]) == 1
    n, before = await run_until(dut, done, MLP_CAP)
    assert before is False, f"{prefix}: 第 {n - 1} 拍就已经置位完成标志"
    cocotb.log.info(f"{prefix}: 量化 MLP 完成 N={n}（上界 {MLP_CAP}），"
                    f"类别 {read_dmem(dut, sym['mlp_class'])}")

    expect = {sym["mlp_pre"]: 0xA05E0001}
    for name, vals in (("mlp_l1_raw", raw), ("mlp_l1_biased", biased),
                       ("mlp_hidden", hid), ("mlp_l2_raw", raw2),
                       ("mlp_logits", logits)):
        for i, v in enumerate(vals):
            expect[sym[name] + i] = v & 0xFFFFFFFF
    expect[sym["mlp_class"]] = best
    expect[sym["mlp_post"]] = 0xA05E0002
    expect[sym["mlp_post"] + 1] = 0xA05E0003
    expect[sym["mlp_app_done"]] = 1
    expect[sym["mlp_app_pad"]] = 0xA05E0004
    expect[sym["mlp_app_pad"] + 1] = 0xA05E0005
    check_dmem(dut, expect)

    # 输入与参数表：跑完一字未改（fixture 是镜像里的数据，不是工作区）。
    pre = {sym["mlp_in"]: 7, sym["mlp_in"] + MLP_IN - 1: 3,
           sym["mlp_in"] + 1: 0, sym["mlp_in"] + 400: 0,
           sym["mlp_w1"]: -2 & 0xFFFFFFFF,
           sym["mlp_w1"] + 3 * MLP_IN + MLP_IN - 1: (-1) & 0xFFFFFFFF,
           sym["mlp_b1"] + 2: 120, sym["mlp_b2"]: (-1) & 0xFFFFFFFF,
           sym["mlp_b2"] + 7: b2_class7}
    changed = [(w, v, read_dmem(dut, w)) for w, v in pre.items()
               if read_dmem(dut, w) != (v & 0xFFFFFFFF)]
    assert not changed, f"{prefix}: 输入/参数被改写（字, 初值, 现值）：{changed}"

    # 完成之后稳定（最后一笔写的就是完成标志，不会再改结果）。
    await run_cycles(dut, 20)
    check_dmem(dut, expect)


@cocotb.test()
async def test_int8_mlp_vector(dut):
    """s3：784 → 16 → 10 整条推理，两层的 matvec 都走描述符 job。"""
    await _check_int8_mlp(dut, MLP_PREFIX_VEC)


@cocotb.test()
async def test_int8_mlp_tie_vector(dut):
    """s3：把类别 7 的 bias 改成 6，只有它一项 logit 变 133，类别必须变 7。"""
    await _check_int8_mlp(dut, MLP_PREFIX_VEC, b2_class7=6)


# ---------------------------------------------------------------------------
# 票 06：真实 MNIST 模型与固定留出样本（回归只读导出产物，不重新训练）
#
# cocotb 只装两份东西：0205 的程序映像（imem）与「模型数据段 + 当前图像」拼成的
# dmem。描述符、激活、logits 一律由 core_top 自己算。golden 用整数参考重算，
# 不调用导出脚本的浮点路径。
# ---------------------------------------------------------------------------
MNIST_DMEM = "mnist"          # tb/hex/mnist.dmem.hex：模型参数 + 哨兵
MNIST_CAP = 400000            # 784×16 两层，实测 N 记在 DEVNOTES


def _mnist_json(name):
    with open(os.path.join(HEX_DIR, name), encoding="utf-8") as f:
        return json.load(f)


def _golden_mnist(model, pixels):
    """独立整数 golden：raw → +bias → ReLU → >>shift → 饱和 → 第二层 → argmax。"""
    w1, b1, w2, b2 = model["w1"], model["b1"], model["w2"], model["b2"]
    shift = model["shift"]
    raw = [sum(pixels[k] * w1[r][k] for k in range(len(pixels))) for r in range(len(w1))]
    biased = [raw[r] + b1[r] for r in range(len(w1))]
    hid = [min(127, max(0, v) >> shift) for v in biased]
    raw2 = [sum(hid[i] * w2[c][i] for i in range(len(hid))) for c in range(len(w2))]
    logits = [raw2[c] + b2[c] for c in range(len(w2))]
    best = max(range(len(logits)), key=lambda c: (logits[c], -c))  # 并列取最小类别号
    return raw, biased, hid, raw2, logits, best


async def _check_mnist_mlp(dut, prefix):
    """两张留出样本逐值对拍：两层累加、隐藏激活、logits、类别与哨兵。"""
    model = _mnist_json("mnist_model.json")
    samples = _mnist_json("mnist_samples.json")["samples"]
    assert len({s["label"] for s in samples}) == 2, "留出样本标签必须互不相同"
    with open(os.path.join(HEX_DIR, MNIST_DMEM + ".dmem.hex"), encoding="ascii") as f:
        base = [int(line.strip(), 16) for line in f if line.strip()]
    sym = _symbols(prefix)
    assert len(model["w1"][0]) == MLP_IN and len(model["w2"]) == MLP_OUT

    for at, sample in enumerate(samples):
        pixels = sample["pixels_0to127"]
        assert len(pixels) == MLP_IN and max(pixels) <= 127
        raw, biased, hid, raw2, logits, best = _golden_mnist(model, pixels)
        words = list(base)
        for k, v in enumerate(pixels):
            words[sym["mlp_in"] + k] = v
        # 同一用例内第二次载入不再起时钟：Clock 协程已经在这个用例里跑着了。
        await boot_bare(dut, prefix, dmem_words=words, start_clock=(at == 0))

        # 票 07 的窗口终点：结果与「应用完成标志」在同一拍首次齐全。app_done 是
        # 目标代码的最后一笔写，但这里不假设它——三个字都查，终点才算数。
        done = lambda: (read_dmem(dut, sym["mlp_app_done"]) == 1
                        and read_dmem(dut, sym["mlp_class"]) == best
                        and read_dmem(dut, sym["mlp_post"]) == 0xA05E0002)
        n, before = await run_until(dut, done, MNIST_CAP)
        assert before is False, f"{prefix}: 样本 {sample['index']} 第 {n - 1} 拍已齐全"
        got = read_dmem(dut, sym["mlp_class"])
        cocotb.log.info(
            f"{prefix}: 样本 {sample['index']} 真值 {sample['label']} 预测 {got} "
            f"N={n}（上界 {MNIST_CAP}）")

        expect = {sym["mlp_pre"]: 0xA05E0001}
        for name, vals in (("mlp_l1_raw", raw), ("mlp_l1_biased", biased),
                           ("mlp_hidden", hid), ("mlp_l2_raw", raw2),
                           ("mlp_logits", logits)):
            for i, v in enumerate(vals):
                expect[sym[name] + i] = v & 0xFFFFFFFF
        expect[sym["mlp_class"]] = best
        expect[sym["mlp_post"]] = 0xA05E0002
        expect[sym["mlp_post"] + 1] = 0xA05E0003
        expect[sym["mlp_app_done"]] = 1
        expect[sym["mlp_app_pad"]] = 0xA05E0004
        expect[sym["mlp_app_pad"] + 1] = 0xA05E0005
        check_dmem(dut, expect)
        # 预测与真值只记录、不当作断言：票面要求「即使不符也如实报告」，RTL 与
        # golden 的一致性才是判据（上面已经逐值比对）。

        # 输入与模型参数：跑完一字未改。
        pre = {sym["mlp_in"] + k: v for k, v in enumerate(pixels)}
        changed = [(w, v, read_dmem(dut, w)) for w, v in pre.items()
                   if read_dmem(dut, w) != (v & 0xFFFFFFFF)]
        assert not changed, f"{prefix}: 图像被改写（字, 初值, 现值）：{changed}"

        await run_cycles(dut, 20)
        check_dmem(dut, expect)


@cocotb.test()
async def test_mnist_mlp_vector(dut):
    """s3：真实 MNIST 模型，两张固定留出样本走完整 C 推理路径。"""
    await _check_mnist_mlp(dut, MLP_PREFIX_VEC)


@cocotb.test()
async def test_int8_conv_vector(dut):
    """s3：每个窗口一次描述符 job（VSTART），卷积本身在 C 里。"""
    await _check_int8_conv(dut, CONV_PREFIX_VEC)
