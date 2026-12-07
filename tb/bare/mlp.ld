/* ============================================================================
   mlp.ld —— 票 05（量化 MLP 核上推理）的布局脚本

   形状是真模型形状 784 → 16 → 10。逻辑 int8 元素在 dmem 里各占一个 32 位字
   （03 的契约），所以权重表很大：w1 = 16×784 字 ≈ 50 KiB，整个镜像 13770 字，
   仍在 64 KiB dmem 之内。

   结果布局（字索引，i 从 0 起）—— 06/07 复用这份协议：

     字 848      输出区前哨兵
     字 852..867 第一层「原始和」raw[0..15]（matvec 直接写）
     字 868..883 第一层「加 bias 后」biased[0..15]（ReLU 之前）
     字 884..899 隐藏激活 hidden[0..15]（目标侧写出，也是第二层输入）
     字 900..909 第二层「原始和」raw[0..9]
     字 910..919 logits[0..9]（raw + bias，同层共尺度）
     字 920     类别（argmax 结果，并列取最小类别号）
     字 921..922 输出区后哨兵
     字 926     应用完成标志（整个推理的最后一笔写）
     字 927..928 标志之后的哨兵

   fixture 数据（未指定的项由 C 的指定初始化器补 0）：
     字 64..847   输入 784 字
     字 1024..13567   w1 16 行 × 784
     字 13568..13583  b1 16
     字 13584..13599  每神经元右移量 shift 16
     字 13600..13759  w2 10 行 × 16
     字 13760..13769  b2 10
   ============================================================================ */

ENTRY(_entry)

MEMORY
{
  imem (rx) : ORIGIN = 0x00000000, LENGTH = 16K
  dmem (rw) : ORIGIN = 0x00010000, LENGTH = 64K
}

SECTIONS
{
  .text 0x0 : {
    *(.text.start)
    *(.text)
  } > imem

  /* 输入与模型参数：镜像里就是 fixture 本身（06 的导出直接覆盖这些段）。 */
  .mlp.in    0x10100 : { *(.mlp.in) } > dmem          /* 字 64..847  */
  .mlp.w1    0x11000 : { *(.mlp.w1) } > dmem          /* 字 1024..13567 */
  .mlp.b1    0x1D400 : { *(.mlp.b1) } > dmem          /* 字 13568..13583 */
  .mlp.shift 0x1D440 : { *(.mlp.shift) } > dmem       /* 字 13584..13599 */
  .mlp.w2    0x1D480 : { *(.mlp.w2) } > dmem          /* 字 13600..13759 */
  .mlp.b2    0x1D700 : { *(.mlp.b2) } > dmem          /* 字 13760..13769 */

  /* 结果区：运行期才写。NOLOAD 只表示「不进镜像」，地址仍由这里钉死。 */
  .mlp.pre     0x10D40 : { *(.mlp.pre) } > dmem          /* 字 848 */
  .mlp.l1raw   0x10D50 (NOLOAD) : { *(.mlp.l1raw) } > dmem   /* 字 852..867 */
  .mlp.l1bias  0x10D90 (NOLOAD) : { *(.mlp.l1bias) } > dmem  /* 字 868..883 */
  .mlp.hid     0x10DD0 (NOLOAD) : { *(.mlp.hid) } > dmem     /* 字 884..899 */
  .mlp.l2raw   0x10E10 (NOLOAD) : { *(.mlp.l2raw) } > dmem   /* 字 900..909 */
  .mlp.logits  0x10E38 (NOLOAD) : { *(.mlp.logits) } > dmem  /* 字 910..919 */
  .mlp.cls     0x10E60 (NOLOAD) : { *(.mlp.cls) } > dmem     /* 字 920 */
  .mlp.post  0x10E64 : { *(.mlp.post) } > dmem        /* 字 921..922 */

  .appflag   0x10E78 : { *(.appflag) } > dmem         /* 字 926 */
  .apppad    0x10E7C : { *(.apppad) } > dmem          /* 字 927..928 */

  .bss (NOLOAD) : {
    . = ALIGN(4);
    __bss_start = .;
    *(.sbss) *(.sbss.*) *(.scommon) *(.bss) *(.bss.*) *(COMMON)
    . = ALIGN(4);
    __bss_end = .;
  } > dmem

  __stack_top    = 0x0001ff00;
  __stack_bottom = __stack_top - 0x400;

  ASSERT(__bss_end <= __stack_bottom, "数据段压进栈保留区")
  ASSERT(ADDR(.text) + SIZEOF(.text) <= 0x400, ".text 越过 0x400")
  ASSERT(ADDR(.mlp.in)    == 0x10100, "输入不在字 64")
  ASSERT(ADDR(.mlp.pre)   == 0x10D40, "输出区前哨兵不在字 848")
  ASSERT(ADDR(.mlp.l1raw) == 0x10D50, "第一层原始和不在字 852")
  ASSERT(ADDR(.mlp.l1bias) == 0x10D90, "第一层加 bias 不在字 868")
  ASSERT(ADDR(.mlp.hid)   == 0x10DD0, "隐藏激活不在字 884")
  ASSERT(ADDR(.mlp.l2raw) == 0x10E10, "第二层原始和不在字 900")
  ASSERT(ADDR(.mlp.logits) == 0x10E38, "logits 不在字 910")
  ASSERT(ADDR(.mlp.cls)   == 0x10E60, "类别不在字 920")
  ASSERT(ADDR(.mlp.post)  == 0x10E64, "输出区后哨兵不在字 921")
  ASSERT(ADDR(.mlp.w1)    == 0x11000, "w1 不在字 1024")
  ASSERT(ADDR(.mlp.b1)    == 0x1D400, "b1 不在字 13568")
  ASSERT(ADDR(.mlp.shift) == 0x1D440, "shift 不在字 13584")
  ASSERT(ADDR(.mlp.w2)    == 0x1D480, "w2 不在字 13600")
  ASSERT(ADDR(.mlp.b2)    == 0x1D700, "b2 不在字 13760")
  ASSERT(ADDR(.mlp.in) + SIZEOF(.mlp.in) <= ADDR(.mlp.pre), "输入压到输出区")
  ASSERT(ADDR(.mlp.post) + SIZEOF(.mlp.post) <= ADDR(.mlp.w1), "输出区压到 w1")
  ASSERT(ADDR(.mlp.w2) + SIZEOF(.mlp.w2) <= ADDR(.mlp.b2), "w2 压到 b2")
  ASSERT(ADDR(.mlp.b2) + SIZEOF(.mlp.b2) <= __stack_bottom, "参数表压进栈保留区")

  /DISCARD/ : {
    *(.eh_frame) *(.eh_frame_hdr) *(.comment) *(.note*) *(.riscv.attributes)
  }
}
