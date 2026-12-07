// ============================================================================
// ops_probe.c —— 票 03：同一算子接口在两档上跑 dot / matvec / 无 padding 的 dot
//
// 判据（两档跑同一份程序，只差链接哪个 int8ops 实现）：
//   1. 逻辑 K=5、物理 kpad=8 的点积：x=[-128,127,-3,2,-1]、w=[1,-1,-2,4,5]
//      各补三个零 → 期望 -246。点积走 R=1 的 matvec 路径，没有第三份内核。
//   2. 同一输入、R=3 的非方阵 matvec：三行权重每行补到 8 字 → [-246,114,134]。
//      行间结果互不相同，能抓「第二块漏算」「逻辑 K 当行步长」「累加器没清零」。
//   3. 用前四项另跑 K=4（kpad=4，无 padding）→ -241。
//
// 输入与权重不是烘在程序里的：镜像里全是 0 字，仿真在复位前把测试向量写进来。
// 这样「算子读的是调用方的缓冲区」可证伪——程序自带向量的话，镜像检查先失败。
//
// 输出缓冲区首尾各一个哨兵，紧邻结果字：写成 y[r+1] 或 y[-1] 会立刻踩到。
// ============================================================================

#include "int8ops.h"

typedef unsigned int u32;
#define SECT(n) __attribute__((section(n)))

// 输入与权重（镜像里是 0，由仿真预置）。kpad=8：尾部三个零也在其中。
SECT(".ops.x")  int32_t ops_x[8];
SECT(".ops.w5") int32_t ops_w5[8];

// 三个输出缓冲区：下标 0 与最后一个字是哨兵，中间是结果。
SECT(".ops.dot")  int32_t ops_dot_out[3]  = {(int32_t)0xA11A0001u, 0,
                                            (int32_t)0xA11A0002u};
SECT(".ops.wmv")  int32_t ops_wmv[24];                       // 3 行 × kpad 8
SECT(".ops.mv")   int32_t ops_mv_out[5]   = {(int32_t)0xA11B0001u, 0, 0, 0,
                                            (int32_t)0xA11B0002u};
SECT(".ops.dot4") int32_t ops_dot4_out[3] = {(int32_t)0xA11C0001u, 0,
                                            (int32_t)0xA11C0002u};

// 应用完成标志：放在旧 256 字边界之上（字 256），与算子输出缓冲区分开。
// 后面紧跟两个哨兵：任何写到标志之后的字都会留下痕迹。
SECT(".appflag") volatile u32 ops_app_done;
SECT(".apppad")  u32 ops_app_pad[2] = {0xA11D0001u, 0xA11D0002u};

extern u32 __bss_start, __bss_end;

#define STACK_TOP 0x0001ff00u

void c_start(void);

__attribute__((section(".text.start"), naked))
void _entry(void)
{
    __asm__ volatile(
        "li   sp, %0\n"
        "j    c_start\n"
        :
        : "i"(STACK_TOP));
}

__attribute__((section(".text.start")))
void c_start(void)
{
    u32 addr;

    // 清 BSS（载入器不代劳；向量实现里的描述符就落在这里）
    for (addr = (u32)&__bss_start; addr < (u32)&__bss_end; addr += 4u)
        *(volatile u32 *)addr = 0u;

    // (1) 点积 = R=1 的 matvec，逻辑 K=5 → 描述符里的 K 是 kpad=8
    int8_matvec(ops_x, ops_w5, &ops_dot_out[1], 5, 1);

    // (2) 非方阵 matvec，R=3：第二行权重在 wmv+8，第三行在 wmv+16
    int8_matvec(ops_x, ops_wmv, &ops_mv_out[1], 5, 3);

    // (3) 逻辑 K=4 → kpad=4，没有 padding；权重只用到 ops_w5 的前四项
    int8_matvec(ops_x, ops_w5, &ops_dot4_out[1], 4, 1);

    ops_app_done = 1u;

    for (;;)
        ;
}
