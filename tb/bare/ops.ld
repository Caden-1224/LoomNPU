/* ============================================================================
   ops.ld —— 票 03（int8 dot / matvec）的布局脚本

   与 link.ld / job.ld 同一套 imem / dmem 区间。这里判的是算子缓冲区：
   每个缓冲区有固定地址（不靠段内声明顺序碰运气），首个输入在字 64，
   应用完成标志在旧 256 字边界之上的字 256。

   dmem 字索引 = (地址 - 0x10000) / 4：
     字 64..71    算子输入 x（8 字 = kpad）
     字 72..79    点积权重 w5（8 字 = kpad，尾部三个零）
     字 80..82    点积输出：哨兵 / 结果 / 哨兵
     字 88..111   三行 matvec 权重（3 × 8，行步长 = kpad）
     字 112..116  matvec 输出：哨兵 / 结果 ×3 / 哨兵
     字 120..122  K=4（无 padding）输出：哨兵 / 结果 / 哨兵
     字 256      应用完成标志（旧 256 字边界之上）
     字 257..258 应用标志之后的哨兵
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

  .ops.x       0x10100 : { *(.ops.x) } > dmem        /* 字 64..71  */
  .ops.w5      0x10120 : { *(.ops.w5) } > dmem       /* 字 72..79  */
  .ops.dot     0x10140 : { *(.ops.dot) } > dmem      /* 字 80..82  */
  .ops.wmv     0x10160 : { *(.ops.wmv) } > dmem      /* 字 88..111 */
  .ops.mv      0x101C0 : { *(.ops.mv) } > dmem       /* 字 112..116 */
  .ops.dot4    0x101E0 : { *(.ops.dot4) } > dmem     /* 字 120..122 */

  .appflag     0x10400 : { *(.appflag) } > dmem      /* 字 256 */
  .apppad      0x10404 : { *(.apppad) } > dmem       /* 字 257..258 */

  /* BSS：镜像里不出现，由 C 启动代码清零（描述符落在这里）。 */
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
  ASSERT(ADDR(.ops.x) == 0x10100, "算子输入不在字 64")
  ASSERT(ADDR(.ops.w5) == 0x10120, "点积权重不在字 72")
  ASSERT(ADDR(.ops.dot) == 0x10140, "点积输出不在字 80")
  ASSERT(ADDR(.ops.wmv) == 0x10160, "matvec 权重不在字 88")
  ASSERT(ADDR(.ops.mv) == 0x101C0, "matvec 输出不在字 112")
  ASSERT(ADDR(.ops.dot4) == 0x101E0, "K=4 输出不在字 120")
  ASSERT(ADDR(.ops.wmv) + SIZEOF(.ops.wmv) <= ADDR(.ops.mv), "wmv 压到 mv 输出")
  ASSERT(ADDR(.appflag) == 0x10400, "应用完成标志不在旧边界之上")

  /DISCARD/ : {
    *(.eh_frame) *(.eh_frame_hdr) *(.comment) *(.note*) *(.riscv.attributes)
  }
}
