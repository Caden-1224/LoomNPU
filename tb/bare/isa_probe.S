/* ============================================================================
   isa_probe.S —— 定向验收：票 03 为编译器补的三条基础指令的语义与流水线依赖。

   为什么单独一份汇编而不是靠 C 产物：C 编译出来的 andi/slli/bge 只覆盖"常见"
   情形（掩码 -4、移位 4、循环里的有符号比较），边角值（移位 0 / 31、INT32_MIN
   与 0 比较、相等即跳）编译器不会自己生成。这三条指令的语义由 RV32I 定义，本
   文件把定义逐条钉成可观测的字。

   结果写进 dmem 字 256..265（0x10400 起），字 266 是完成标志；测试端等标志置
   1 后逐字比对。

   ponytail: 地址直接写 0x10400 而不是引用符号/链接脚本段——这份夹具的全部
   价值就是「几十条指令、一眼看完」，加 .data 段与重定位反而让地址从哪来变得
   难查。改动请连 `tb/test_s3.py` 的 ISA_EXPECT 一起改。两档（s3 / s3s）跑同一份映像，期望值也相同——这同时是 EXT_ISA
   门控在标量档上行为一致的证据。
   ============================================================================ */
    .section .text.start, "ax"
    .globl  _entry
_entry:
    /* --- andi：掩码，含负数立即数（~3 = -4）与低三位 --- */
    addi    a0, zero, 37
    andi    a1, a0, -4              /* 37 & ~3 = 36 */
    andi    a2, a0, 7               /* 37 & 7  = 5  */

    /* --- slli：移位量 0 与 31（只有 instr[24:20] 参与，不会读成 32） --- */
    slli    a3, a0, 0               /* 37 */
    slli    a4, a0, 31              /* 37 << 31 = 0x80000000 */

    /* --- RAW 连发：slli 的源紧接上一条 andi 的目的，走 EX/MEM 前递 --- */
    addi    t1, zero, -3
    slli    t2, t1, 4               /* -3 << 4 = -48 */
    andi    t3, t2, -16             /* -48 & -16 = -48 */

    /* --- bge 边界 1：INT32_MIN >= 0 按有符号比较为假（按无符号会误跳） --- */
    lui     s0, 0x80000
    addi    s1, zero, 0
    addi    s2, zero, 1
    bge     s0, s1, L_bad_unsigned
    j       L_neg_done
L_bad_unsigned:
    addi    s2, zero, 0
L_neg_done:

    /* --- bge 边界 2：相等即跳（>= 含等号） --- */
    addi    s3, zero, 5
    addi    s4, zero, 0
    bge     s3, s3, L_eq_taken
    j       L_eq_done
L_eq_taken:
    addi    s4, zero, 1
L_eq_done:

    /* --- bge 边界 3：-1 >= 1 为假，不许跳 --- */
    addi    s5, zero, -1
    addi    s6, zero, 1
    addi    s7, zero, 1
    bge     s5, s6, L_bad_neg
    j       L_neg2_done
L_bad_neg:
    addi    s7, zero, 0
L_neg2_done:

    /* --- 依赖：bge 的比较值来自上一条 sub 的目的（前递进分支比较） --- */
    addi    t4, zero, 2
    addi    t5, zero, 3
    sub     t6, t5, t4              /* 1 */
    addi    s8, zero, 5
    addi    a5, zero, 0
    bge     s8, t6, L_fwd_taken     /* 5 >= 1 -> taken */
    j       L_fwd_done
L_fwd_taken:
    addi    a5, zero, 1
L_fwd_done:

    /* --- xori：编译器把 ReLU 写成无分支时用 not（= xori -1） --- */
    addi    a6, zero, 0x55
    xori    a7, a6, -1              /* ~85 = 0xFFFFFFAA = -86 */

    /* --- srai：负数右移高位补 1（-8 >>> 2 = -2；-1 >>> 31 = -1） --- */
    addi    s9, zero, -8
    srai    s9, s9, 2
    addi    s10, zero, -1
    srai    s10, s10, 31

    /* --- sra：变量移位量来自寄存器（-16 >>> 1 = -8） --- */
    addi    s11, zero, -16
    addi    t4, zero, 1
    sra     t5, s11, t4

    /* --- 结果落到 dmem 字 256 起，最后写完成标志 --- */
    li      t0, 0x10400
    sw      a1, 0(t0)               /* 256: 36 */
    sw      a2, 4(t0)               /* 257: 5 */
    sw      a3, 8(t0)               /* 258: 37 */
    sw      a4, 12(t0)              /* 259: 0x80000000 */
    sw      t2, 16(t0)              /* 260: -48 */
    sw      t3, 20(t0)              /* 261: -48 */
    sw      s2, 24(t0)              /* 262: 1 */
    sw      s4, 28(t0)              /* 263: 1 */
    sw      s7, 32(t0)              /* 264: 1 */
    sw      a5, 36(t0)              /* 265: 1 */
    sw      a7, 44(t0)              /* 267: -86 */
    sw      s9, 48(t0)              /* 268: -2 */
    sw      s10, 52(t0)             /* 269: -1 */
    sw      t5, 56(t0)              /* 270: -8 */
    addi    t1, zero, 1
    sw      t1, 60(t0)              /* 271: done */
1:  j       1b
