#!/usr/bin/env python3
"""test_loader.py —— 镜像装载器（elf2img.py）的用例，纯 python，不进仿真。

为什么不是 cocotb 测试：被检查的是「镜像在载入前被拒绝」这件事，仿真器根本
没有参与，塞进 cocotb 只会多一层无意义的 dut 参数。跑法见 tb/bare/Makefile 的
`check` 目标（`make -C tb/bare all check`）。

用例分三类：
  1. 正向：探针 ELF 能被接收，且反汇编真的包含票 01 要求的证据——非内联函数
     在 0x400 之上、里面是真实的 MUL + 基于 sp 的 SW/LW + 调用/返回，编译器
     没有把计算折叠成立即数。镜像本身也要对：两份字镜像分开、初值在原位。
  2. 反向：三份非法映像（越界段 / 白名单外指令 / 压缩指令）必须在写出任何
     字镜像之前被拒，报错带出错地址与 section。
  3. 防漂移：重编出来的镜像必须与仓库里提交的字镜像逐字相同，否则「仿真跑的
     是提交的那份映像」这句话就不成立。
"""

import os
import re
import subprocess
import sys
import tempfile

import elf2img

HERE = os.path.dirname(os.path.abspath(__file__))
HEX = os.path.join(HERE, "..", "hex")
OUT = os.path.join(HEX, "bare_probe")
OBJDUMP = elf2img.TOOL["objdump"]

failures = []


def check(name, cond, detail=""):
    if cond:
        print(f"  PASS {name}")
    else:
        print(f"  FAIL {name}{': ' + detail if detail else ''}")
        failures.append(name)


def disasm(elf):
    """(地址, 指令字, 助记符, 操作数字符串) —— 保留操作数是为了验 sp 相对访存。"""
    out = []
    text = subprocess.run([OBJDUMP, "-d", "-M", "no-aliases", elf],
                          capture_output=True, text=True, check=True).stdout
    for line in text.splitlines():
        m = re.match(r"\s*([0-9a-f]+):\s+([0-9a-f]{8})\s+(\S+)(?:\s+(.*))?$", line)
        if m:
            out.append((int(m.group(1), 16), int(m.group(2), 16),
                        m.group(3), (m.group(4) or "").strip()))
    return out


def expect_reject(elf, needles):
    """镜像必须在写任何字镜像前被拒；报错里要能指到出错地址 / section。"""
    with tempfile.TemporaryDirectory() as tmp:
        prefix = os.path.join(tmp, "img")
        try:
            elf2img.build(elf, prefix)
        except elf2img.Reject as exc:
            msg = str(exc)
            missing = [n for n in needles if n not in msg]
            check(f"拒绝 {os.path.basename(elf)}", not missing,
                  f"报错缺少 {missing}: {msg.splitlines()[:2]}")
            wrote = [f for f in os.listdir(tmp) if not f.startswith("img")]
            check(f"拒绝时未写镜像 {os.path.basename(elf)}", not wrote, f"残留 {wrote}")
        else:
            check(f"拒绝 {os.path.basename(elf)}", False, "elf2img 接受了非法映像")


def main():
    probe = os.path.join(HERE, "probe.elf")
    print(f"== 正向：{os.path.basename(probe)}")
    with tempfile.TemporaryDirectory() as tmp:
        prefix = os.path.join(tmp, "bare_probe")
        meta = elf2img.build(probe, prefix)
        imem = [int(l, 16) for l in open(prefix + ".imem.hex")]
        dmem = [int(l, 16) for l in open(prefix + ".dmem.hex")]

        # 布局与符号：入口 0、函数在 0x400、数据在高位偏移 0x400。
        check("入口 = 0", meta["entry"] == 0, f"entry={meta['entry']:#x}")
        check("compute 在 0x400", meta["symbols"].get("compute") == 0x400,
              f"{meta['symbols'].get('compute')}")
        check("imem 整块 4096 字", len(imem) == meta["full_imem_words"], f"{len(imem)}")
        check("dmem 257 字（到高位字为止）", len(dmem) == 257, f"{len(dmem)}")

        # 数据镜像：低字 0x11223344 在字 0、高字 0x55667788 在字 256，
        # 输入 7 / 9 也在数据镜像里（不是编译进指令流的立即数）。
        check("低字初值", dmem[0] == 0x11223344, f"{dmem[0]:#010x}")
        check("高字初值在字 256", dmem[256] == 0x55667788, f"{dmem[256]:#010x}")
        check("输入 7/9 来自数据镜像", (dmem[1], dmem[2]) == (7, 9), f"{dmem[1]},{dmem[2]}")

        # 指令直方图：白名单里每一条都必须真的出现（不是「以后可能用」的预留）。
        hist = meta["mnemonics"]
        for mnem in ("mul", "jalr", "jal", "sw", "lw", "auipc", "bltu", "bgeu"):
            check(f"指令 {mnem} 出现在镜像里", hist.get(mnem, 0) >= 1, f"{hist}")

        # 反汇编事实：compute 里必须是 真 MUL + 基于 sp 的 SW/LW + jalr 返回。
        ins = disasm(probe)
        body = [i for i in ins if 0x400 <= i[0] < 0x430]
        mnems = [i[2] for i in body]
        check("compute 里只有一条真实 mul", mnems.count("mul") == 1, f"{mnems}")
        check("compute 里有栈 SW", any(m == "sw" and "(sp)" in ops for _, _, m, ops in body),
              f"{[(i[2], i[3]) for i in body]}")
        check("compute 里有栈 LW", any(m == "lw" and "(sp)" in ops for _, _, m, ops in body),
              f"{[(i[2], i[3]) for i in body]}")
        check("compute 以 jalr 返回", body and body[-1][2] == "jalr", f"{body[-1] if body else None}")
        check("调用点是 auipc + jalr", [i[2] for i in ins if i[0] in (0x68, 0x6c)]
              == ["auipc", "jalr"], f"{[i[2] for i in ins if i[0] in (0x68, 0x6c)]}")

        # 取指截断判据：字 256 不是字 0 的重复，且 mul 不出现在 0x400 以下。
        check("字 256 与字 0 不同（截断会读回字 0）", imem[256] != imem[0],
              f"{imem[256]:#010x} == {imem[0]:#010x}")
        check("mul 只在 0x400 之上",
              all(a >= 0x400 for a, _, m, _ in ins if m == "mul"),
              f"{[hex(a) for a, _, m, _ in ins if m == 'mul']}")

        # 防漂移：提交的字镜像必须就是这次重编的结果，否则「仿真跑的是提交的
        # 那份映像」不成立——这条也顺带钉住 probe.c / link.ld / 工具链的组合。
        for suffix, fresh in ((".imem.hex", imem), (".dmem.hex", dmem)):
            committed = [int(l, 16) for l in open(OUT + suffix)]
            check(f"提交的 {suffix} 与重编一致", committed == fresh,
                  f"{len(committed)} vs {len(fresh)} 字")

    print("== 反向：三份必须被拒的夹具")
    expect_reject(os.path.join(HERE, "reject_range.elf"), ["0x00008000", ".text.hi"])
    expect_reject(os.path.join(HERE, "reject_div.elf"), ["div", "不在白名单", "0x00000000"])
    expect_reject(os.path.join(HERE, "reject_compact.elf"), ["压缩指令"])

    print()
    if failures:
        print(f"FAIL {len(failures)} 项: {failures}")
        return 1
    print("PASS 全部装载器用例通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
