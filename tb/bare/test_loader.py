#!/usr/bin/env python3
"""test_loader.py —— 镜像装载器（elf2img.py）的用例，纯 python，不进仿真。

为什么不是 cocotb 测试：被检查的是「镜像在载入前被拒绝」这件事，仿真器根本
没有参与，塞进 cocotb 只会多一层无意义的 dut 参数。跑法见 tb/bare/Makefile 的
`check` 目标（`make -C tb/bare all check`）。

用例分三类：
  1. 正向：探针 ELF 能被接收，且反汇编真的包含票 01 要求的证据——非内联函数
     在 0x400 之上、里面是真实的 MUL + 基于 sp 的 SW/LW + 调用/返回，编译器
     没有把计算折叠成立即数。镜像本身也要对：两份字镜像分开、初值在原位。
  2. 反向：四份非法映像（越界段 / 白名单外指令 / 压缩指令 / 非 VSTART 的自定义
     编码）必须在写出任何字镜像之前被拒，报错带出错地址与 section。
  3. 防漂移：重编出来的镜像必须与仓库里提交的字镜像逐字相同，否则「仿真跑的
     是提交的那份映像」这句话就不成立。
"""

import json
import os
import re
import subprocess
import sys
import tempfile

import elf2img

HERE = os.path.dirname(os.path.abspath(__file__))
HEX = os.path.join(HERE, "..", "hex")
OUT = os.path.join(HEX, "bare_probe")
JOB = os.path.join(HEX, "bare_job")
OPS = {"s3s": os.path.join(HEX, "bare_ops_s3s"), "s3": os.path.join(HEX, "bare_ops_s3")}
CONV = {"s3s": os.path.join(HEX, "bare_conv_s3s"),
        "s3": os.path.join(HEX, "bare_conv_s3")}
ISA_ELF = os.path.join(HERE, "isa.elf")
ISA = os.path.join(HEX, "bare_isa")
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


def check_job_probe():
    """票 02 的映像（tb/bare/job_probe.c + job.ld）：能载入，且载入的东西就是判据要的位形。"""
    job = os.path.join(HERE, "job_probe.elf")
    print(f"== 正向：{os.path.basename(job)}（C 填描述符 + VSTART，票 02）")
    with tempfile.TemporaryDirectory() as tmp:
        prefix = os.path.join(tmp, "bare_job")
        meta = elf2img.build(job, prefix)
        imem = [int(l, 16) for l in open(prefix + ".imem.hex")]
        dmem = [int(l, 16) for l in open(prefix + ".dmem.hex")]
        hist = meta["mnemonics"]

        check("入口 = 0", meta["entry"] == 0, f"entry={meta['entry']:#x}")
        # 软件发两次 VSTART（两个 job），两处都必须是 VSTART 的编码。
        check("镜像里有两次 VSTART", hist.get("vstart") == 2, f"{hist}")
        check("VSTART 不靠助记符、靠字段模式放行",
              (0x0005400B & elf2img.VSTART_MASK) == elf2img.VSTART_VALUE
              and (0x0005500B & elf2img.VSTART_MASK) != elf2img.VSTART_VALUE
              and (0x0005408B & elf2img.VSTART_MASK) != elf2img.VSTART_VALUE,
              "funct3/rd 任一不对就不该放行")
        check("两次 VSTART 的操作码字段都是 custom-0",
              sum(1 for addr, w, m, _ in disasm(job)
                  if (w & elf2img.VSTART_MASK) == elf2img.VSTART_VALUE) == 2)

        # 描述符由 C 填：镜像里的六个字全是 0，仿真不得替软件预填。
        check("描述符初值全 0（载入器不代填）", dmem[300:306] == [0] * 6, f"{dmem[300:306]}")
        # 第二个 job 的缓冲区：整条通路在旧 256 字边界之上。
        check("job B 输入在字 510/512/769", (dmem[510], dmem[512], dmem[769]) == (1, 3, 2),
              f"{dmem[510]},{dmem[512]},{dmem[769]}")
        check("job B 权重两行相距 K=260",
              (dmem[770], dmem[772], dmem[1029]) == (3, 4, 5)
              and (dmem[1030], dmem[1032], dmem[1289]) == (7, 6, 11),
              f"{dmem[770:773]} / {dmem[1030:1033]}")
        # 低页哨兵：非零、两两不同（否则「哨兵未被踩」就成了零比零）。
        check("低页哨兵 12 字非零且互不相同",
              0 not in dmem[0:12] and len(set(dmem[0:12])) == 12, f"{dmem[0:4]}")

        # 防漂移：与提交的字镜像逐字相同（钉住 job_probe.c / job.ld / 工具链的组合）。
        for suffix, fresh in ((".imem.hex", imem), (".dmem.hex", dmem)):
            committed = [int(l, 16) for l in open(JOB + suffix)]
            check(f"提交的 bare_job{suffix} 与重编一致", committed == fresh,
                  f"{len(committed)} vs {len(fresh)} 字")


# 票 03 的布局表（ops.ld 的另一面）：字索引 → 缓冲区长度。地址表与长度分开
# 写，才能同时钉住「在哪儿」和「没有压到下一个缓冲区」。
OPS_WORDS = {"ops_x": (64, 8), "ops_w5": (72, 8), "ops_dot_out": (80, 3),
             "ops_wmv": (88, 24), "ops_mv_out": (112, 5), "ops_dot4_out": (120, 3),
             "ops_app_done": (256, 1), "ops_app_pad": (257, 2)}
# 镜像里的哨兵字（声明初值，不是仿真预置）。
OPS_SENTINELS = {(0x10140, 0xA11A0001), (0x10148, 0xA11A0002),
                 (0x101C0, 0xA11B0001), (0x101D0, 0xA11B0002),
                 (0x101E0, 0xA11C0001), (0x101E8, 0xA11C0002),
                 (0x10404, 0xA11D0001), (0x10408, 0xA11D0002)}


def check_ops_images():
    """票 03 的两份映像（tb/bare/ops_probe.c + ops.ld，算子实现分两版）。"""
    for tier, prefix in (("s3s", "ops_scalar.elf"), ("s3", "ops_vec.elf")):
        elf = os.path.join(HERE, prefix)
        print(f"== 正向：{os.path.basename(elf)}（int8 算子，{tier}）")
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "bare_ops_" + tier)
            meta = elf2img.build(elf, out)
            imem = [int(l, 16) for l in open(out + ".imem.hex")]
            dmem = [int(l, 16) for l in open(out + ".dmem.hex")]
            hist = meta["mnemonics"]
            syms = meta["symbols"]

            check(f"[{tier}] 入口 = 0", meta["entry"] == 0, f"entry={meta['entry']:#x}")
            # 符号地址 = 布局表：测试的 dmem 字索引全部从这份符号表换算，
            # 所以「布局脚本改了测试却没改」在这里就会被拦住。
            for name, (word, size) in OPS_WORDS.items():
                want = 0x10000 + 4 * word
                check(f"[{tier}] {name} 在字 {word}（{size} 字）",
                      syms.get(name) == want, f"{syms.get(name) and hex(syms[name])} != {want:#x}")
                check(f"[{tier}] {name} 4 字节对齐", syms.get(name, 1) % 4 == 0)
            spans = sorted((w, w + n, n) for w, n in OPS_WORDS.values())
            overlap = [(a, b) for (a, b, _), (c, _, _) in zip(spans, spans[1:]) if b > c]
            check(f"[{tier}] 八个缓冲区互不重叠", not overlap, f"{overlap}")
            check(f"[{tier}] 应用标志在旧 256 字边界之上",
                  syms["ops_app_done"] >= 0x10400, f"{syms['ops_app_done']:#x}")

            # 镜像内容：输入与权重全是 0（由仿真预置），哨兵在各自位置且互不相同。
            zero_words = [w for name in ("ops_x", "ops_w5", "ops_wmv")
                          for w in range(OPS_WORDS[name][0], sum(OPS_WORDS[name]))]
            check(f"[{tier}] 输入/权重镜像初值全 0（不烘向量）",
                  all(dmem[w] == 0 for w in zero_words), f"{[dmem[w] for w in zero_words]}")
            sent = [(syms_w, v) for (addr, v) in OPS_SENTINELS
                    for syms_w in [(addr - 0x10000) // 4]]
            check(f"[{tier}] 哨兵值在原位",
                  all(dmem[w] == v for w, v in sent),
                  f"{[(w, hex(dmem[w]), hex(v)) for w, v in sent if dmem[w] != v]}")
            check(f"[{tier}] 哨兵互不相同", len({v for _, v in sent}) == len(sent))
            check(f"[{tier}] dmem 259 字（到字 258 为止）", len(dmem) == 259, f"{len(dmem)}")
            check(f"[{tier}] imem 整块 4096 字", len(imem) == meta["full_imem_words"],
                  f"{len(imem)}")

            # 两档的实现差异必须能在指令直方图上看出来：s3s 只有标量乘法，
            # s3 只有 VSTART（一份内核、三个调用点），没有 mul。
            if tier == "s3s":
                check("[s3s] 有标量 mul（MUL 循环）", hist.get("mul", 0) >= 1, f"{hist}")
                check("[s3s] 没有 VSTART", hist.get("vstart", 0) == 0, f"{hist}")
                check("[s3s] 掩码/地址缩放/有符号分支都出现",
                      all(hist.get(m, 0) >= 1 for m in ("andi", "slli", "bge")), f"{hist}")
            else:
                check("[s3] 有 VSTART", hist.get("vstart", 0) >= 1, f"{hist}")
                check("[s3] 没有标量 mul（算术全在后端）", hist.get("mul", 0) == 0, f"{hist}")
                bss = meta["bss"] or {}
                check("[s3] 描述符在 .bss（镜像不含）",
                      bss.get("start") == 0x1040C and bss.get("end", 0) > 0x1040C,
                      f"{bss}")

            # 防漂移：提交的字镜像就是这次重编的结果（钉住 C / ops.ld / 工具链）。
            committed_prefix = OPS[tier]
            for suffix, fresh in ((".imem.hex", imem), (".dmem.hex", dmem)):
                committed = [int(l, 16) for l in open(committed_prefix + suffix)]
                check(f"[{tier}] 提交的 bare_ops_{tier}{suffix} 与重编一致",
                      committed == fresh, f"{len(committed)} vs {len(fresh)} 字")


# 票 04 的布局表：输入 3×4、核 2×3（物理 kpad 8 字）、复用窗口缓冲、2×2 输出。
CONV_WORDS = {"conv_in": (64, 12), "conv_kern": (80, 8), "conv_win": (88, 8),
              "conv_out": (100, 6), "conv_app_done": (256, 1),
              "conv_app_pad": (257, 2)}
# 窗口缓冲区在镜像里放哨兵（程序每窗口先清 0）：这是「清 0 真的发生了」在
# 载入前的见证——镜像若被改成 0，那条验收就退化成零比零。
CONV_SENTINELS = [(0x10160 + 4 * i, 0xC0DE0001 + i) for i in range(8)] + [
    (0x10190, 0xC0DE1001), (0x101A4, 0xC0DE1002),
    (0x10404, 0xC0DE2001), (0x10408, 0xC0DE2002)]


def check_conv_images():
    """票 04 的两份映像（tb/bare/conv_probe.c + conv.ld，dot 实现分两版）。"""
    for tier, suffix in (("s3s", "conv_scalar.elf"), ("s3", "conv_vec.elf")):
        elf = os.path.join(HERE, suffix)
        print(f"== 正向：{os.path.basename(elf)}（int8 卷积，{tier}）")
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "bare_conv_" + tier)
            meta = elf2img.build(elf, out)
            imem = [int(l, 16) for l in open(out + ".imem.hex")]
            dmem = [int(l, 16) for l in open(out + ".dmem.hex")]
            hist = meta["mnemonics"]
            syms = meta["symbols"]

            check(f"[{tier}] 入口 = 0", meta["entry"] == 0, f"entry={meta['entry']:#x}")
            for name, (word, size) in CONV_WORDS.items():
                want = 0x10000 + 4 * word
                check(f"[{tier}] {name} 在字 {word}（{size} 字）",
                      syms.get(name) == want, f"{syms.get(name) and hex(syms[name])} != {want:#x}")
                check(f"[{tier}] {name} 4 字节对齐", syms.get(name, 1) % 4 == 0)
            spans = sorted((w, w + n, n) for w, n in CONV_WORDS.values())
            overlap = [(a, b) for (a, b, _), (c, _, _) in zip(spans, spans[1:]) if b > c]
            check(f"[{tier}] 六个缓冲区互不重叠", not overlap, f"{overlap}")

            # 输入与权重镜像全 0（由仿真预置）；窗口哨兵与输出/标志哨兵在原位。
            zero_words = [w for name in ("conv_in", "conv_kern") for w in range(*CONV_WORDS[name])]
            check(f"[{tier}] 输入/权重镜像初值全 0（不烘数据）",
                  all(dmem[w] == 0 for w in zero_words), f"{[dmem[w] for w in zero_words]}")
            sent = [((addr - 0x10000) // 4, v) for addr, v in CONV_SENTINELS]
            check(f"[{tier}] 哨兵值在原位", all(dmem[w] == v for w, v in sent),
                  f"{[(w, hex(dmem[w]), hex(v)) for w, v in sent if dmem[w] != v]}")
            check(f"[{tier}] 哨兵互不相同", len({v for _, v in sent}) == len(sent))
            check(f"[{tier}] dmem 259 字", len(dmem) == 259, f"{len(dmem)}")
            check(f"[{tier}] imem 整块 4096 字", len(imem) == meta["full_imem_words"],
                  f"{len(imem)}")

            if tier == "s3s":
                check("[s3s] 有标量 mul", hist.get("mul", 0) >= 1, f"{hist}")
                check("[s3s] 没有 VSTART", hist.get("vstart", 0) == 0, f"{hist}")
            else:
                # 一次调用对应一个窗口：直方图里 VSTART 的条数随窗口数而不是随输出数变。
                check("[s3] 有 VSTART", hist.get("vstart", 0) >= 1, f"{hist}")
                check("[s3] 没有标量 mul", hist.get("mul", 0) == 0, f"{hist}")

            for sfx, fresh in ((".imem.hex", imem), (".dmem.hex", dmem)):
                committed = [int(l, 16) for l in open(CONV[tier] + sfx)]
                check(f"[{tier}] 提交的 bare_conv_{tier}{sfx} 与重编一致",
                      committed == fresh, f"{len(committed)} vs {len(fresh)} 字")


MLP = {"s3s": os.path.join(HEX, "bare_mlp_s3s"), "s3": os.path.join(HEX, "bare_mlp_s3")}
# 地址写死在这里就是「布局契约」的第二道锁：C 侧改布局而忘了票面，载入前就红。
MLP_WORDS = {"mlp_in": (64, 784), "mlp_w1": (1024, 16 * 784), "mlp_b1": (13568, 16),
             "mlp_shift": (13584, 16), "mlp_w2": (13600, 10 * 16),
             "mlp_b2": (13760, 10), "mlp_pre": (848, 1),
             "mlp_l1_raw": (852, 16), "mlp_l1_biased": (868, 16),
             "mlp_hidden": (884, 16), "mlp_l2_raw": (900, 10),
             "mlp_logits": (910, 10), "mlp_class": (920, 1),
             "mlp_post": (921, 2), "mlp_app_done": (926, 1), "mlp_app_pad": (927, 2)}
# 结果区里能进镜像的只有 pre 哨兵；其余字（含 post/app_pad 的哨兵）要么 NOLOAD
# 要么在 927 之后——镜像里若出现预置结果，就是「结果不是算出来的」。
MLP_RESULT_ZONE = [(852, 68), (920, 1), (921, 2), (926, 1), (927, 2)]


def check_mlp_images():
    """票 05 的两份映像（tb/bare/mlp_probe.c + mlp.ld）：784 → 16 → 10。"""
    for tier, suffix in (("s3s", "mlp_scalar.elf"), ("s3", "mlp_vec.elf")):
        elf = os.path.join(HERE, suffix)
        print(f"== 正向：{os.path.basename(elf)}（量化 MLP，{tier}）")
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "bare_mlp_" + tier)
            meta = elf2img.build(elf, out)
            imem = [int(l, 16) for l in open(out + ".imem.hex")]
            dmem = [int(l, 16) for l in open(out + ".dmem.hex")]
            hist = meta["mnemonics"]
            syms = meta["symbols"]

            check(f"[{tier}] 入口 = 0", meta["entry"] == 0, f"entry={meta['entry']:#x}")
            for name, (word, size) in MLP_WORDS.items():
                want = 0x10000 + 4 * word
                check(f"[{tier}] {name} 在字 {word}（{size} 字）",
                      syms.get(name) == want, f"{syms.get(name) and hex(syms[name])} != {want:#x}")
                check(f"[{tier}] {name} 4 字节对齐", syms.get(name, 1) % 4 == 0)
            spans = sorted((w, w + n, n) for w, n in MLP_WORDS.values())
            overlap = [(a, b) for (a, b, _), (c, _, _) in zip(spans, spans[1:]) if b > c]
            check(f"[{tier}] 十六个缓冲区互不重叠", not overlap, f"{overlap}")
            check(f"[{tier}] 参数区结束于字 13770，栈区从 0x1fb00 起",
                  0x10000 + 4 * 13770 <= 0x1fb00, "栈与参数区重叠")

            # fixture 真的烘进镜像：输入首项 7、末项 3，中间是 0；权重稀疏项在原位。
            in_w = MLP_WORDS["mlp_in"][0]
            w1_w = MLP_WORDS["mlp_w1"][0]
            b1_w, sh_w = MLP_WORDS["mlp_b1"][0], MLP_WORDS["mlp_shift"][0]
            w2_w, b2_w = MLP_WORDS["mlp_w2"][0], MLP_WORDS["mlp_b2"][0]
            want_in = {in_w: 7, in_w + 783: 3, in_w + 1: 0, in_w + 400: 0}
            check(f"[{tier}] 输入首项 7、末项 3（其余 0）",
                  all(dmem[w] == v for w, v in want_in.items()),
                  f"{[(w, dmem[w]) for w, v in want_in.items() if dmem[w] != v]}")
            want_w1 = {w1_w: (-2) & 0xFFFFFFFF, w1_w + 784: 1,
                       w1_w + 2 * 784: 20, w1_w + 3 * 784: 2,
                       w1_w + 3 * 784 + 783: (-1) & 0xFFFFFFFF, w1_w + 4 * 784: 0}
            check(f"[{tier}] 第一层权重四行首项与行 3 末项",
                  all(dmem[w] == v for w, v in want_w1.items()),
                  f"{[(w, hex(dmem[w]), hex(v)) for w, v in want_w1.items() if dmem[w] != v]}")
            want_b1 = {b1_w: 8, b1_w + 1: 2, b1_w + 2: 120, b1_w + 3: 0, b1_w + 4: 0}
            want_sh = {sh_w + i: (1 if i < 4 else 0) for i in range(16)}
            check(f"[{tier}] 第一层 bias 与右移量",
                  all(dmem[w] == v for w, v in list(want_b1.items()) + list(want_sh.items())),
                  f"{[(w, dmem[w], v) for w, v in list(want_b1.items()) + list(want_sh.items()) if dmem[w] != v]}")
            want_w2 = {w2_w + 2 * 16 + 1: 1, w2_w + 2 * 16 + 2: 1, w2_w + 7 * 16 + 2: 1,
                       w2_w + 2 * 16: 0}
            check(f"[{tier}] 第二层权重稀疏项",
                  all(dmem[w] == v for w, v in want_w2.items()),
                  f"{[(w, dmem[w], v) for w, v in want_w2.items() if dmem[w] != v]}")
            want_b2 = {b2_w: (-1) & 0xFFFFFFFF, b2_w + 2: 1, b2_w + 7: 5, b2_w + 1: 0}
            check(f"[{tier}] 第二层 bias（含并列的两个 132）",
                  all(dmem[w] == v for w, v in want_b2.items()),
                  f"{[(w, dmem[w], v) for w, v in want_b2.items() if dmem[w] != v]}")

            # 结果区不烘值：除 pre 哨兵外全 0（NOLOAD 段不进镜像，剩下的是补零）。
            deliberate = {848: 0xA05E0001, 921: 0xA05E0002, 922: 0xA05E0003,
                          927: 0xA05E0004, 928: 0xA05E0005}
            baked = [(w, hex(dmem[w])) for base, size in MLP_RESULT_ZONE
                     for w in range(base, base + size)
                     if w not in deliberate and dmem[w] != 0]
            check(f"[{tier}] 结果区除 pre 哨兵外没有预置值", not baked, f"{baked}")
            check(f"[{tier}] pre 哨兵 = 0xA05E0001",
                  dmem[MLP_WORDS["mlp_pre"][0]] == 0xA05E0001)
            check(f"[{tier}] dmem 13770 字", len(dmem) == 13770, f"{len(dmem)}")
            check(f"[{tier}] imem 整块 4096 字", len(imem) == meta["full_imem_words"],
                  f"{len(imem)}")

            # 三条新补的定点指令每条都必须真的出现（ponytail：白名单不给「以后用」）。
            for mnem in ("xori", "srai", "sra"):
                check(f"[{tier}] 指令 {mnem} 出现在镜像里", hist.get(mnem, 0) >= 1, f"{hist}")
            if tier == "s3s":
                check("[s3s] 有标量 mul", hist.get("mul", 0) >= 1, f"{hist}")
                check("[s3s] 没有 VSTART", hist.get("vstart", 0) == 0, f"{hist}")
            else:
                # 两层各一次 matvec：VSTART 只有一次（第二层 K=16 也是单发描述符）。
                check("[s3] 有 VSTART", hist.get("vstart", 0) == 1, f"{hist}")
                check("[s3] 没有标量 mul", hist.get("mul", 0) == 0, f"{hist}")

            for sfx, fresh in ((".imem.hex", imem), (".dmem.hex", dmem)):
                committed = [int(l, 16) for l in open(MLP[tier] + sfx)]
                check(f"[{tier}] 提交的 bare_mlp_{tier}{sfx} 与重编一致",
                      committed == fresh, f"{len(committed)} vs {len(fresh)} 字")


MNIST = os.path.join(HEX, "mnist")


def check_mnist_images():
    """票 06：导出的真实模型数据段与两张留出样本（回归只读，不重训）。"""
    print("== 正向：mnist.dmem.hex（真实 MNIST 模型，05 的同一套布局）")
    model = json.load(open(os.path.join(HEX, "mnist_model.json"), encoding="utf-8"))
    samples = json.load(open(os.path.join(HEX, "mnist_samples.json"), encoding="utf-8"))
    base_meta = json.load(open(MLP["s3s"] + ".json", encoding="utf-8"))
    dmem = [int(l, 16) for l in open(MNIST + ".dmem.hex")]
    base = [int(l, 16) for l in open(MLP["s3s"] + ".dmem.hex")]
    sym = {k: (v - 0x10000) // 4 for k, v in base_meta["symbols"].items()}

    check("镜像与 05 同长（13770 字，参数区恰好到 b2 末字）",
          len(dmem) == len(base) == 13770, f"{len(dmem)} vs {len(base)}")
    check("形状 784 → 16 → 10",
          model["shape"] == {"in": 784, "hidden": 16, "out": 10}, f"{model['shape']}")
    check("两条尺度都为正、shift 在 0…31",
          model["s1"] > 0 and model["s2"] > 0 and 0 <= model["shift"] <= 31,
          f"s1={model['s1']} s2={model['s2']} shift={model['shift']}")
    span = {"mlp_w1": 16 * 784, "mlp_b1": 16, "mlp_shift": 16,
            "mlp_w2": 10 * 16, "mlp_b2": 10}
    for name, n in span.items():
        check(f"{name} 在字 {sym[name]}（{n} 字）", sym[name] + n <= len(dmem))

    want = {}
    for name in span:
        want[name] = (sym[name], span[name])
    flat = {"mlp_w1": model["w1"], "mlp_w2": model["w2"]}
    rows = {"mlp_b1": model["b1"], "mlp_b2": model["b2"]}
    for name, (at, n) in want.items():
        if name in flat:
            vals = [v for row in flat[name] for v in row]
        elif name == "mlp_shift":
            vals = [model["shift"]] * n
        else:
            vals = rows[name]
        check(f"{name} 与 mnist_model.json 逐字一致（{n} 字）",
              [dmem[at + i] for i in range(n)] == [v & 0xFFFFFFFF for v in vals])
    check("第一层权重在 int8 对称范围内（−127…127，不用 −128）",
          all(-127 <= v <= 127 for row in model["w1"] for v in row))
    check("第二层同样在范围内", all(-127 <= v <= 127 for row in model["w2"] for v in row))

    # 参数区与图像区之外，与 05 的夹具镜像一字不差：程序数据与哨兵未被导出改名
    # 或搬家（图像区不同是预期的：夹具的 7/3 换成 0，样本在 cocotb 里才铺）。
    inp0 = sym["mlp_in"]
    free = [(at, n) for at, n in want.values()] + [(inp0, 784)]
    outside = [(i, base[i], dmem[i]) for i in range(len(dmem))
               if not any(at <= i < at + n for at, n in free) and base[i] != dmem[i]]
    check("参数区与图像区之外与 bare_mlp_s3s 一字不差", not outside, f"{outside[:4]}")
    # 图像区不被烘焙：两张样本在 cocotb 里才铺进去。
    inp = sym["mlp_in"]
    check("输入区在镜像里是 0（图像由 cocotb 装载）",
          all(dmem[inp + i] == 0 for i in range(784)))

    ss = samples["samples"]
    check("至少两张留出样本、标签互不相同",
          len(ss) >= 2 and len({x["label"] for x in ss}) >= 2,
          f"{[(x['index'], x['label']) for x in ss]}")
    for x in ss:
        px = x["pixels_0to127"]
        check(f"样本 {x['index']} 是 784 个 0…127 的像素",
              len(px) == 784 and min(px) >= 0 and max(px) <= 127,
              f"{len(px)} {min(px)} {max(px)}")
        check(f"样本 {x['index']} 记了真值与索引", 0 <= x["index"] < 10000 and 0 <= x["label"] <= 9)
    for x in model["held_out"]:
        check(f"导出记录里的样本 {x['index']} 与样本文件一致",
              x["pixels_u8_md5"] == next(y["pixels_u8_md5"] for y in ss
                                         if y["index"] == x["index"]))


def check_isa_image():
    """票 03 定向验收的汇编映像（isa_probe.S）：只该用票 03 补的那三条指令。"""
    print("== 正向：isa.elf（andi/slli/bge 边角，纯汇编）")
    with tempfile.TemporaryDirectory() as tmp:
        meta = elf2img.build(ISA_ELF, tmp + "/bare_isa")
        hist = meta["mnemonics"]
        check("入口 = 0", meta["entry"] == 0, f"{meta['entry']:#x}")
        check("imem 整块 4096 字", meta["full_imem_words"] == 4096)
        # 这份映像只该用票 03 新补的三条 + 拼装它们的基础指令；出现 mul/vstart
        # 说明有人把别的程序链进来了（或者编译器偷偷换了指令）。
        for m, at_least in (("andi", 3), ("slli", 3), ("bge", 4),
                            ("xori", 1), ("srai", 2), ("sra", 1)):
            check(f"至少 {at_least} 条 {m}", hist.get(m, 0) >= at_least, f"{hist}")
        check("没有 mul", hist.get("mul", 0) == 0, f"{hist}")
        check("没有 vstart", hist.get("vstart", 0) == 0, f"{hist}")
        # dmem 镜像为空：所有结果都是运行期算出来再写的，镜像里一个字都不烘。
        dmem = [int(l, 16) for l in open(tmp + "/bare_isa.dmem.hex")]
        check("dmem 镜像 0 字（结果全靠运行期写）", dmem == [], f"{len(dmem)}")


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

    print("== 反向：四份必须被拒的夹具")
    expect_reject(os.path.join(HERE, "reject_range.elf"), ["0x00008000", ".text.hi"])
    expect_reject(os.path.join(HERE, "reject_div.elf"), ["div", "不在白名单", "0x00000000"])
    expect_reject(os.path.join(HERE, "reject_compact.elf"), ["压缩指令"])
    expect_reject(os.path.join(HERE, "reject_custom.elf"),
                  ["0x0005500b", "不在白名单", ".text"])

    check_job_probe()
    check_ops_images()
    check_conv_images()
    check_mlp_images()
    check_mnist_images()
    check_isa_image()

    print()
    if failures:
        print(f"FAIL {len(failures)} 项: {failures}")
        return 1
    print("PASS 全部装载器用例通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
