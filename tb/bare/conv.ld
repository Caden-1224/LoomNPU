/* ============================================================================
   conv.ld —— 票 04（最小二维卷积）的布局脚本

   与 link.ld / job.ld / ops.ld 同一套 imem / dmem 区间。这里钉的是卷积用到的
   四块缓冲区地址（字索引 = (地址 - 0x10000) / 4）：

     字 64..75    3×4 int8 输入（行主序，每个元素一个 32 位字）
     字 80..87    2×3 核（6 个元素 + 尾部两个零 = kpad 8 字）
     字 88..95    复用窗口缓冲区（8 字 = kpad；镜像里放哨兵，程序每窗口先清零）
     字 100..105  2×2 输出：哨兵 / 结果 ×4 / 哨兵
     字 256       应用完成标志（旧 256 字边界之上）
     字 257..258  标志之后的哨兵

   窗口缓冲区特意在镜像里放哨兵而不是零：kernel 每窗口先把它清成 0 再填窗口，
   如果清 0 被省掉或少清尾部，跑完的窗口内容会露出来（期望尾部必须是 0）。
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

  .conv.in   0x10100 : { *(.conv.in) } > dmem        /* 字 64..75  */
  .conv.kern 0x10140 : { *(.conv.kern) } > dmem      /* 字 80..87  */
  .conv.win  0x10160 : { *(.conv.win) } > dmem       /* 字 88..95  */
  .conv.out  0x10190 : { *(.conv.out) } > dmem       /* 字 100..105 */

  .appflag   0x10400 : { *(.appflag) } > dmem        /* 字 256 */
  .apppad    0x10404 : { *(.apppad) } > dmem         /* 字 257..258 */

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
  ASSERT(ADDR(.conv.in)   == 0x10100, "卷积输入不在字 64")
  ASSERT(ADDR(.conv.kern) == 0x10140, "卷积核不在字 80")
  ASSERT(ADDR(.conv.win)  == 0x10160, "窗口缓冲区不在字 88")
  ASSERT(ADDR(.conv.out)  == 0x10190, "卷积输出不在字 100")
  ASSERT(ADDR(.conv.in) + SIZEOF(.conv.in)   <= ADDR(.conv.kern), "输入压到核")
  ASSERT(ADDR(.conv.kern) + SIZEOF(.conv.kern) <= ADDR(.conv.win), "核压到窗口")
  ASSERT(ADDR(.conv.win) + SIZEOF(.conv.win)  <= ADDR(.conv.out), "窗口压到输出")
  ASSERT(ADDR(.appflag) == 0x10400, "应用完成标志不在旧边界之上")

  /DISCARD/ : {
    *(.eh_frame) *(.eh_frame_hdr) *(.comment) *(.note*) *(.riscv.attributes)
  }
}
