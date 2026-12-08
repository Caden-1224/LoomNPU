#!/usr/bin/env python3
"""elf2img.py —— 裸机 ELF → imem / dmem 两份字镜像，并在「载入前」做拒绝检查。

为什么不用 `objcopy -O binary`：ELF 里 .text 与 .text.hi 之间隔着 0x400 的空洞，
objcopy 会把两个 section 首尾相接（丢掉空洞），镜像就整体错位——而「越过旧核
256 字边界」正是这张票要证明的东西，镜像错位会让判据失效。所以这里逐 section
取出字节，按 section 自己的地址摆进镜像，空洞保持 0。

检查分两层，缺一不可：
  1. 布局层：入口 = 0、4 字节对齐、落在 imem/dmem 区间内、section 互不重叠、
     数据段不压进栈保留区、容量不溢出。报告出错地址与 section 名。
  2. 指令层：对最终链接产物里的每一条实际指令查白名单。
     白名单查的是 objdump 关掉别名后的规范助记符（`-M no-aliases`），不是
     「按目标名字支票」：伪指令（ret/nop/li/mv/call）在这种反汇编里都还原成
     真实助记符，所以拿 alias 糊过检查的招式在这里会显形。
     压缩指令（低 2 位 != 11）、未知编码（objdump 吐 `<unknown>`）、
     白名单外的助记符（div/fence/csr*/ecall/…）一律拒绝。
     唯一的例外是 VSTART：它没有 GNU 助记符、软件只能写 `.word 编码`，
     所以按精确字模式放行（VSTART_MASK / VSTART_VALUE）。

白名单不是拍脑袋写的：它必须与 RTL 的标量译码逐条对齐（见 rtl/core_m3.sv 的
EXT_ISA 分支）。加了指令没加白名单 → 本脚本拒绝；加了白名单没加 RTL →
仿真跑到 <unknown> 当 NOP，结果错。两边必须同时改。
"""

import json
import os
import re
import subprocess
import sys

# ---- 存储布局（票 01 锁定，与 tb/bare/link.ld 一致）-------------------------
IMEM_BASE, IMEM_BYTES = 0x0000_0000, 0x0000_4000   # 16 KiB
DMEM_BASE, DMEM_BYTES = 0x0001_0000, 0x0001_0000   # 64 KiB
STACK_RESERVE = 0x400                              # 栈位于 dmem 最高的 0x400 字节

# s3 / s3s 两档实际支持的标量 ISA（EXT_ISA=1）。
# 每一项都能在 probe.c 的最终反汇编里指到具体地址，没有「以后可能用」的预留。
ALLOWED = {
    "addi", "add", "sub", "and", "or", "xor", "slt",   # 整数运算
    "andi", "slli",                                    # 标量 C 的掩码与地址缩放
    "xori", "srai", "sra",                              # 票 05：not / 右移（量化缩放）
    "lui", "auipc",                                    # 立即数装入
    "lw", "sw",                                        # 访存
    "beq", "bne", "bltu", "bgeu", "bge",                # 分支（有/无符号比较）
    "jal", "jalr",                                     # 调用/返回/循环
    "mul",                                              # RV32M 最小充分集
}

# 白名单 = RTL 译码 = 产物里真实会出现的指令。它是「受审的 ISA」，不是
# 「RV32I 全集」：ANDI/SLLI/BGE 是票 03 编译 int8 算子时编译器实际用到的
# （掩码、地址缩放、int 循环），随 core_m3 的 EXT_ISA 一并实现。后续票若
# 再拒某条指令，按同一模式补「译码 4 行 + 白名单 1 项」，而不是放宽检查。

# VSTART 是自定义指令，GNU 汇编没有助记符，所以软件只能写 `.word 编码`；
# objdump 对它吐 `<unknown>`，白名单查不到。放行的办法是比对「精确字模式」：
# 只认 opcode/funct3/rd 三个字段，rs1（描述符基址）和 imm 允许变化——
#   编码 = (imm<<20) | (rs1<<15) | (funct3=100<<12) | (rd=0<<7) | (opcode=0x0B)
# 白名单式的「只放 0x0005400B」不够：rs1 换寄存器或换成别的描述符地址就该同样
# 合法，而那些要拦的（别的 funct3、rd≠0、别的 opcode）与这三个字段无关。
VSTART_MASK = 0x7FFF      # opcode[6:0] | rd[11:7] | funct3[14:12]
VSTART_VALUE = 0x400B     # opcode 0x0B、rd 0、funct3 100

TOOL = {
    "readelf": "riscv64-linux-gnu-readelf",
    "objdump": "riscv64-linux-gnu-objdump",
    "objcopy": "riscv64-linux-gnu-objcopy",
    "nm": "riscv64-linux-gnu-nm",
}


class Reject(Exception):
    """镜像在任何仿真发生之前就被拒绝（带上出错地址与 section）。"""


def _run(*cmd):
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise Reject(f"命令失败: {' '.join(cmd)}\n{proc.stderr.strip()}")
    return proc.stdout


def sections(elf):
    """解析 readelf -SW 的 section 表（只保留 PROGBITS / NOBITS）。"""
    out = []
    for line in _run(TOOL["readelf"], "-SW", elf).splitlines():
        toks = re.sub(r"^\s*\[\s*\d+\]\s*", "", line).split()
        kind = next((t for t in toks if t in ("PROGBITS", "NOBITS")), None)
        if kind is None:
            continue
        i = toks.index(kind)
        name = toks[i - 1] if i > 0 else ""
        addr, off, size = (int(toks[i + 1], 16), int(toks[i + 2], 16), int(toks[i + 3], 16))
        flags = toks[i + 5] if len(toks) > i + 5 else ""
        out.append({"name": name, "kind": kind, "addr": addr, "off": off,
                    "size": size, "flags": flags})
    return out


def symbols(elf):
    """解析 nm 的已定义符号（含 A 类绝对符号，如 __stack_top）。"""
    syms = {}
    for line in _run(TOOL["nm"], "-n", "--defined-only", elf).splitlines():
        parts = line.split()
        if len(parts) == 3:
            syms.setdefault(parts[2], int(parts[0], 16))
    return syms


def entries(elf):
    """解析 ELF 头里的入口地址。"""
    head = _run(TOOL["readelf"], "-hW", elf)
    m = re.search(r"Entry point address:\s*(0x[0-9a-fA-F]+)", head)
    if not m:
        raise Reject("ELF 头里没有入口地址")
    return int(m.group(1), 16)


def instructions(elf):
    """(地址, 指令字, 助记符)；助记符取关掉别名后的规范名。

    宽度必须两种都收：objdump 把压缩指令打成 4 个十六进制字符
    （`4: 7111 c.addi16sp sp,-256`）。只匹配 8 位会把整条压缩指令从
    列表里悄悄漏掉，压缩检查就形同虚设——reject_compact 用例就是撞出来的。
    """
    out = []
    for line in _run(TOOL["objdump"], "-d", "-M", "no-aliases", elf).splitlines():
        m = re.match(r"\s*([0-9a-f]+):\s+([0-9a-f]{8}|[0-9a-f]{4})\s+(\S+)", line)
        if m:
            out.append((int(m.group(1), 16), int(m.group(2), 16), m.group(3)))
    return out


def _in(addr, base, length):
    return base <= addr and addr + 1 <= base + length


def _span_in(addr, size, base, length):
    return base <= addr and addr + size <= base + length


def _section_of(addr, secs):
    for s in secs:
        if s["size"] and s["addr"] <= addr < s["addr"] + s["size"]:
            return s["name"] or "<无名 section>"
    return "<无 section>"


def check_layout(elf, syms):
    """入口/对齐/区间/重叠/栈保留/容量。不合法就抛 Reject（含地址与 section）。"""
    errs = []
    entry = entries(elf)
    if entry != IMEM_BASE:
        errs.append(f"入口 {entry:#010x} != {IMEM_BASE:#010x}（硬件复位直接从 PC=0 取指）")

    stack_top = syms.get("__stack_top")
    stack_bottom = syms.get("__stack_bottom")
    if stack_top is None or stack_bottom is None:
        errs.append("缺少 __stack_top / __stack_bottom 符号，无法证栈保留区")
        stack_bottom = DMEM_BASE + DMEM_BYTES - STACK_RESERVE
    if stack_bottom != stack_top - STACK_RESERVE:
        errs.append(f"栈保留区 {stack_bottom:#010x}..{stack_top:#010x} 不是 {STACK_RESERVE:#x} 字节")

    placed = []   # (区间起点, 区间终点, 名字)
    for s in sections(elf):
        if "A" not in s["flags"]:
            continue
        name, addr, size = s["name"], s["addr"], s["size"]
        if size == 0:
            continue
        where = f"{name}({addr:#010x}, {size:#x}B)"
        if addr % 4 or size % 4:
            errs.append(f"{where} 不是 4 字节对齐")
        if s["kind"] == "NOBITS" or (addr < DMEM_BASE):
            in_imem = _span_in(addr, size, IMEM_BASE, IMEM_BYTES)
            in_dmem = _span_in(addr, size, DMEM_BASE, DMEM_BYTES)
            if in_imem:
                if s["kind"] == "NOBITS" and name != ".bss":
                    errs.append(f"{where} 是 NOBITS，不能放进只读指令镜像")
            elif in_dmem:
                if addr + size > stack_bottom:
                    errs.append(f"{where} 压进栈保留区（上限 {stack_bottom:#010x}）")
            else:
                errs.append(f"{where} 不在 imem[0,{IMEM_BYTES:#x}) 或 "
                            f"dmem[{DMEM_BASE:#x},{DMEM_BASE + DMEM_BYTES:#x}) 内")
        for lo, hi, other in placed:
            if addr < hi and lo < addr + size:
                errs.append(f"{where} 与 {other} 重叠")
        placed.append((addr, addr + size, where))

    if errs:
        raise Reject("布局检查失败（镜像未载入）:\n  " + "\n  ".join(errs))
    return {"entry": entry, "stack_top": stack_top, "stack_bottom": stack_bottom}


def check_instructions(elf):
    """对最终产物的每条实际指令查白名单（含压缩/未知编码拒绝）。"""
    secs = sections(elf)
    errs, seen = [], {}
    for addr, word, mnem in instructions(elf):
        if (word & 0b11) != 0b11:
            errs.append(f"{addr:#010x} [{_section_of(addr, secs)}] {word:#010x} 是压缩指令")
        elif (word & VSTART_MASK) == VSTART_VALUE:
            mnem = "vstart"     # 唯一放行的自定义编码，按字段模式精确比对
        elif mnem not in ALLOWED:
            errs.append(f"{addr:#010x} [{_section_of(addr, secs)}] {word:#010x} "
                        f"助记符 {mnem!r} 不在白名单")
        seen[mnem] = seen.get(mnem, 0) + 1
    if not seen:
        errs.append("镜像里没有任何指令（.text 是空的？）")
    if errs:
        raise Reject("指令白名单检查失败（镜像未载入）:\n  " + "\n  ".join(errs))
    return seen


def _section_bytes(elf, name, size, tmp):
    _run(TOOL["objcopy"], "-O", "binary", f"--only-section={name}", elf, tmp)
    with open(tmp, "rb") as f:
        got = f.read()
    if len(got) != size:
        raise Reject(f"section {name} 取字节得到 {len(got)}，section 表说 {size}")
    return got


def build(elf, out_prefix, tmp="/tmp/elf2img.bin"):
    """检查通过后写 imem.hex / dmem.hex / .json（逐 section 摆位，空洞补 0）。"""
    syms = symbols(elf)
    info = check_layout(elf, syms)
    mnem_hist = check_instructions(elf)

    imem = bytearray(IMEM_BYTES)
    dmem = bytearray(DMEM_BYTES)
    dmem_end = DMEM_BASE
    bss = None
    for s in sections(elf):
        if "A" not in s["flags"] or s["size"] == 0:
            continue
        if s["kind"] == "NOBITS":
            bss = {"start": s["addr"], "end": s["addr"] + s["size"], "section": s["name"]}
            continue
        raw = _section_bytes(elf, s["name"], s["size"], tmp)
        base = IMEM_BASE if _in(s["addr"], IMEM_BASE, IMEM_BYTES) else DMEM_BASE
        img = imem if base == IMEM_BASE else dmem
        off = s["addr"] - base
        img[off:off + s["size"]] = raw
        if base == DMEM_BASE:
            dmem_end = max(dmem_end, s["addr"] + s["size"])

    def words(buf):
        return [int.from_bytes(buf[i:i + 4], "little") for i in range(0, len(buf), 4)]

    imem_w = words(imem)
    # 边界取最后一个已装载 section 的末尾，而不是「最后一个非零字」：参数表里
    # 若最后一项恰好是 0，那一格也得进镜像——否则载入后留下的是 dmem 旧内容
    # （跨用例仿真时就是上一个用例的残留）。BSS / 栈仍不落盘。
    dmem_w = words(dmem)[:(dmem_end - DMEM_BASE + 3) // 4]

    os.makedirs(os.path.dirname(out_prefix) or ".", exist_ok=True)
    for suffix, ws in ((".imem.hex", imem_w), (".dmem.hex", dmem_w)):
        with open(out_prefix + suffix, "w", encoding="ascii", newline="\n") as f:
            f.writelines(f"{w:08X}\n" for w in ws)

    meta = {
        "elf": os.path.basename(elf),
        "entry": info["entry"],
        "imem_words": len(imem_w),
        "dmem_words": len(dmem_w),
        "full_imem_words": IMEM_BYTES // 4,
        "full_dmem_words": DMEM_BYTES // 4,
        "symbols": dict(sorted(syms.items())),
        "bss": bss,
        "stack": {"top": info["stack_top"], "bottom": info["stack_bottom"]},
        "mnemonics": dict(sorted(mnem_hist.items())),
    }
    with open(out_prefix + ".json", "w", encoding="ascii", newline="\n") as f:
        json.dump(meta, f, indent=2, sort_keys=True)
        f.write("\n")
    return meta


def main(argv):
    if len(argv) != 3:
        print(__doc__.strip().splitlines()[0], file=sys.stderr)
        print("用法: elf2img.py <elf> <输出前缀>", file=sys.stderr)
        return 2
    try:
        meta = build(argv[1], argv[2])
    except Reject as exc:
        print(f"REJECT {os.path.basename(argv[1])}\n{exc}", file=sys.stderr)
        return 1
    print(f"OK {meta['elf']}: 入口 {meta['entry']:#x}，"
          f"imem {meta['imem_words']}/{meta['full_imem_words']} 字，"
          f"dmem {meta['dmem_words']}/{meta['full_dmem_words']} 字")
    print("指令直方图: " + ", ".join(f"{k}×{v}" for k, v in meta["mnemonics"].items()))
    print("符号: " + ", ".join(f"{k}={v:#x}" for k, v in sorted(meta["symbols"].items())))
    if meta["bss"]:
        print(f"BSS {meta['bss']['section']} {meta['bss']['start']:#x}.."
              f"{meta['bss']['end']:#x}（镜像不含，启动代码清零）")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
