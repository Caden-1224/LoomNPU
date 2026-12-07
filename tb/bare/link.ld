/* ============================================================================
   link.ld —— 双档裸机的哈佛存储布局（票 01 锁定）

   imem [0x0000_0000, 0x0000_4000) 16 KiB：只放指令，复位时 PC=0
   dmem [0x0001_0000, 0x0002_0000) 64 KiB：已初始化数据/常量/BSS/栈

   两处刻意的地址约束，都是为了给「越过旧核 256 字边界」留下判据：
     .text.hi  固定在 0x400（字索引 256）——旧取指截断会把它读成 imem[0]；
     .data.high 固定在 0x10400（dmem 偏移 0x400）——旧访存截断会改写低字。
   ============================================================================ */

ENTRY(_entry)

MEMORY
{
  imem (rx) : ORIGIN = 0x00000000, LENGTH = 16K
  dmem (rw) : ORIGIN = 0x00010000, LENGTH = 64K
}

SECTIONS
{
  /* 入口必须在 0：硬件复位后直接取 PC=0 的指令，没有向量表。 */
  .text 0x0 : {
    *(.text.start)
    *(.text)
  } > imem

  /* 高位函数区：字索引 256 起。 */
  .text.hi 0x400 : {
    *(.text.hi)
  } > imem

  /* 已初始化数据与常量（C 侧读常量走 dmem，不进指令镜像）。 */
  .data 0x10000 : {
    *(.data.low)
    *(.data.in)
    *(.rodata)
    *(.rodata.*)
  } > dmem

  /* 与 .data 相隔 0x400 的高位字。 */
  .data.high 0x10400 : {
    *(.data.high)
  } > dmem

  /* BSS：镜像里不出现，载入器不许写，由 C 启动代码清零。 */
  .bss (NOLOAD) : {
    . = ALIGN(4);
    __bss_start = .;
    *(.sbss)
    *(.sbss.*)
    *(.scommon)
    *(.bss)
    *(.bss.*)
    *(COMMON)
    . = ALIGN(4);
    __bss_end = .;
  } > dmem

  /* 栈保留区：最高的 0x400 字节归栈，数据段不许压进来。 */
  __stack_top    = 0x0001ff00;
  __stack_bottom = __stack_top - 0x400;

  ASSERT(__bss_end <= __stack_bottom, "数据段压进栈保留区")
  ASSERT(ADDR(.text) + SIZEOF(.text) <= 0x400, ".text 越过 0x400，与高位函数重叠")
  ASSERT(ADDR(.text.hi) == 0x400, ".text.hi 不在 0x400")
  ASSERT(ADDR(.data) == 0x10000, "数据段不在 0x10000")
  ASSERT(ADDR(.data.high) == 0x10400, "高位字不在 0x10400（与低字相隔不是 0x400）")

  /DISCARD/ : {
    *(.eh_frame)
    *(.eh_frame_hdr)
    *(.comment)
    *(.note*)
    *(.riscv.attributes)
  }
}
