/* bad_range.ld —— 拒绝夹具用的「坏链接脚本」：.text.hi 被摆到 imem 之外。
 *
 * 与 link.ld 的差别只有两处，两处都是故意的：
 *   1. .text.hi 在 0x8000 —— imem 只有 [0x0, 0x4000)，这个地址不在任何存储区；
 *   2. 没有地址 ASSERT —— 夹具要证明的是 elf2img.py 的区间检查能拦住它，
 *      而不是链接器自己先报错。链接成功、镜像非法，才是这条用例的价值。
 */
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

  .text.hi 0x8000 : {
    *(.text.hi)
  }

  .data 0x10000 : {
    *(.data.low)
    *(.data.in)
    *(.rodata)
    *(.rodata.*)
  } > dmem

  .data.high 0x10400 : {
    *(.data.high)
  } > dmem

  .bss (NOLOAD) : {
    . = ALIGN(4);
    __bss_start = .;
    *(.sbss) *(.sbss.*) *(.scommon) *(.bss) *(.bss.*) *(COMMON)
    . = ALIGN(4);
    __bss_end = .;
  } > dmem

  __stack_top    = 0x0001ff00;
  __stack_bottom = __stack_top - 0x400;

  /DISCARD/ : {
    *(.eh_frame)
    *(.eh_frame_hdr)
    *(.comment)
    *(.note*)
    *(.riscv.attributes)
  }
}
