/* ============================================================================
   job.ld —— 票 02（C 提交并复用描述符）的布局脚本

   与 link.ld 同一套 imem / dmem 区间，但这里的判据不是「越过旧 256 字边界」，
   而是「第二个 job 的每个缓冲区都在旧边界之上，且低页别名位置有哨兵」。
   所以每个缓冲区都有自己的固定地址，不靠「段内声明顺序」碰运气：
   地址写死在这里，C 侧的数组靠 section 名挂到这些地址上。

   dmem 字索引 = (地址 - 0x10000) / 4。下表就是票面的验收位形：
     字 0..11     低页别名哨兵（510/512/769/1000..1290 截到 8bit 会落进这里）
     字 64..79    job A：输入 4、权重 4、输出 1、尾部哨兵
     字 100..102  应用可见结果 y[0] y[1] 与应用完成标志（独立于描述符 done）
     字 232..239  别名哨兵（权重行 1000..1002 / 1260..1262 / 1259 / 1519 的低页）
     字 254..255  别名哨兵（输入 510、511 的低页）
     字 300..305  共享描述符（两个 job 用同一个地址，第二次重写全部字段）
     字 306..309  描述符之后的哨兵
     字 510..769  第二个 job 的输入：首块 4 个 lane 横跨 511/512
     字 770..1289 两行权重，行主序，行步长 = K = 260
     字 1290..1295 第二个 job 的输出与尾部哨兵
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

  /* 低页别名哨兵：12 个字，值互不相同。 */
  .alias.lo 0x10000 : { *(.alias.lo) } > dmem

  .jobA.in   0x10100 : { *(.jobA.in) } > dmem     /* 字 64 */
  .jobA.w    0x10110 : { *(.jobA.w) } > dmem      /* 字 68 */
  .jobA.out  0x10120 : { *(.jobA.out) } > dmem    /* 字 72 */
  .jobA.tail 0x10124 : { *(.jobA.tail) } > dmem   /* 字 73..79 */

  .app 0x10190 : { *(.appout) } > dmem            /* 字 100..102 */

  .alias.mid 0x103A0 : { *(.alias.mid) } > dmem   /* 字 232..239 */
  .alias.top 0x103F8 : { *(.alias.top) } > dmem   /* 字 254..255 */

  .desc    0x104B0 : { *(.desc) } > dmem          /* 字 300..305 */
  .descpad 0x104C8 : { *(.descpad) } > dmem       /* 字 306..309 */

  .jobB.in   0x107F8 : { *(.jobB.in) } > dmem     /* 字 510，K=260 */
  .jobB.w    0x10C08 : { *(.jobB.w) } > dmem      /* 字 770，两行各 260 */
  .jobB.out  0x11428 : { *(.jobB.out) } > dmem    /* 字 1290 */
  .jobB.tail 0x11430 : { *(.jobB.tail) } > dmem   /* 字 1292..1295 */

  /* BSS：镜像里不出现，由 C 启动代码清零（与票 01 同一约定）。 */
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
  ASSERT(ADDR(.jobA.in) == 0x10100, "job A 输入不在字 64")
  ASSERT(ADDR(.app) == 0x10190, "应用结果不在字 100")
  ASSERT(ADDR(.alias.mid) == 0x103A0, "别名哨兵 mid 不在字 232")
  ASSERT(ADDR(.desc) == 0x104B0, "描述符不在字 300")
  ASSERT(ADDR(.jobB.in) == 0x107F8, "job B 输入不在字 510")
  ASSERT(ADDR(.jobB.w) == 0x10C08, "job B 权重不在字 770")
  ASSERT(ADDR(.jobB.out) == 0x11428, "job B 输出不在字 1290")

  /DISCARD/ : {
    *(.eh_frame) *(.eh_frame_hdr) *(.comment) *(.note*) *(.riscv.attributes)
  }
}
