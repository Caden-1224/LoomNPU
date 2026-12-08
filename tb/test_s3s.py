"""s3s 裸机纯标量档（同一份 rtl/core_m3.sv，elab 期 VECTOR_EN=0 / EXT_ISA=1）。

纯标量是产品边界不是测试阉割：向量与命令流分支不实例化，custom-0 在这里没有
译码，等价于未知 opcode 按 NOP 流过。要证的就是这个等价性——

  1. 同一份裸机 ELF 的两份镜像在 s3s 上跑出与 s3 相同的架构结果：`test_s3` 的
     两个用例直接导入本模块，跑的仍是那套断言（取指/访存越过字 256、BSS 由启动
     代码清零、栈哨兵不动）。
  2. 测试专用 custom-0 探针与它的 NOP 孪生程序痕迹完全相同：
       探针：lw a1,0(a0)      ← VSTART 紧跟 LW（描述符基址取自 LW 的目的寄存器）
             vse32 v0,12(a2)  ← 一条指向哨兵区的向量存储
       孪生：这两处各换成单条 NOP（注入的机器字，与正式 C 映像的白名单分开）。
     完成周期与实际写过的 dmem 字必须逐字相同——说明它们在 s3s 里没有任何副作用，
     而不只是「没崩」。测试不读 vregs：没有向量后端就没有向量状态可读。
"""

import cocotb

from common import bare_word, boot_bare, read_dmem, run_until
from test_s3 import (CYCLE_CAP, CONV_PREFIX_SCALAR, ISA_PREFIX,  # noqa: F401
                     MLP_PREFIX_SCALAR, _check_int8_conv, _check_int8_mlp,
                     _check_mnist_mlp,
                     _check_int8_ops, _check_isa_update, OPS_PREFIX_SCALAR,
                     test_bare_boot, test_high_word_not_aliased)

# 探针的完成协议（见 tb/hex/custom0_vstart.hex）：
#   lui/addi → a0 = 0x10400；lw a1,0(a0) 取描述符基址；addi a2,a0,12 后
#   vse32 v0,0(a2) 向量写（目标在哨兵区）；sw zero,8(a0) 结果字=0；
#   sw a3,4(a0) 完成字=1。
DONE = bare_word(0x0001_0404)
RESULT = bare_word(0x0001_0408)
SENTINEL = 259                  # .bss 首字：向量写错地址就会踩到这里
SENTINEL_VALUE = 0x5A5A_A5A5


async def _run_fixture(dut, name, start_clock):
    """跑一份 custom-0 夹具，返回 (首次完成周期, dmem 前 300 字快照)。"""
    await boot_bare(dut, prefix=name, start_clock=start_clock,
                    seed={DONE: 0, RESULT: 1, SENTINEL: SENTINEL_VALUE})

    def finished():
        return read_dmem(dut, DONE) == 1 and read_dmem(dut, RESULT) == 0

    n, before = await run_until(dut, finished, CYCLE_CAP)
    assert before is False, f"{name}: 第 {n - 1} 拍就已经完成"
    return n, [read_dmem(dut, i) for i in range(300)]


@cocotb.test()
async def test_custom0_is_nop(dut):
    """custom-0 探针 vs NOP 孪生：周期相同、dmem 逐字相同、哨兵未被踩。"""
    vc, vs = await _run_fixture(dut, "custom0_vstart", start_clock=True)
    nc, ns = await _run_fixture(dut, "nop_twin", start_clock=False)
    diff = [i for i, (a, b) in enumerate(zip(vs, ns)) if a != b]
    assert (vc, vs) == (nc, ns), (
        f"custom-0 与 NOP 孪生不等价：周期 {vc} vs {nc}，差异字 {diff[:8]}"
    )
    assert vs[SENTINEL] == SENTINEL_VALUE, (
        f"哨兵被踩：{vs[SENTINEL]:#010x}（预期 {SENTINEL_VALUE:#010x}）"
    )
    assert vs[RESULT] == 0 and vs[DONE] == 1
    cocotb.log.info(f"custom-0 与 NOP 孪生均为 {vc} 拍完成，dmem 逐字一致")


@cocotb.test()
async def test_int8_ops_scalar(dut):
    """s3s：同一套算子断言，实现换成 MUL 循环（同一份 ops_probe.c）。"""
    await _check_int8_ops(dut, OPS_PREFIX_SCALAR)



@cocotb.test()
async def test_isa_extended_decode_scalar(dut):
    """s3s：同一份汇编映像在纯标量档上也给出同样的 andi/slli/bge 结果。"""
    await _check_isa_update(dut, ISA_PREFIX)


@cocotb.test()
async def test_int8_conv_scalar(dut):
    """s3s：同一份卷积核链标量 dot（MUL），输出与 s3 逐位置相同。"""
    await _check_int8_conv(dut, CONV_PREFIX_SCALAR)


@cocotb.test()
async def test_int8_mlp_scalar(dut):
    """s3s：同一份推理逻辑链标量 dot，两层原始和与 logits 逐值相同。"""
    await _check_int8_mlp(dut, MLP_PREFIX_SCALAR)


@cocotb.test()
async def test_mnist_mlp_scalar(dut):
    """s3s：同一份真实 MNIST 模型，两张留出样本只用标量 mul。"""
    await _check_mnist_mlp(dut, MLP_PREFIX_SCALAR)


@cocotb.test()
async def test_int8_mlp_tie_scalar(dut):
    """s3s：并列被打破后类别变 7——两档对同一组 logits 给出同一类别。"""
    await _check_int8_mlp(dut, MLP_PREFIX_SCALAR, b2_class7=6)
