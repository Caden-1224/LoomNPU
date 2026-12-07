// ============================================================================
// conv_probe.c —— 票 04：最小二维卷积（单通道、单核、stride=1、valid）
//
// 同一份 C 卷积核链两份 dot 实现：int8ops_scalar.c（s3s，MUL）与
// int8ops_vec.c（s3，描述符 job）。卷积本身在两档上完全相同——它只调用
// int8_matvec(x, w, y, k, 1)，把「怎么乘」全留给 03 已经验收的那一层。
//
// 语义用模型库常见的互相关（cross-correlation）：权重原序、不翻转，
// out[r][c] = Σ_{kr,kc} in[r+kr][c+kc] * k[kr][kc]。
// 输出形状 = 输入 - 核 + 1，没有 padding、不换 stride、不含 bias/激活。
//
// 三个刻意写下来的实现选择：
//   1. 一块 kpad 字的窗口缓冲区，每窗口先清 0、再从输入拷当前窗口进来。不为
//      所有输出位置构造矩阵（票面禁止），也不在算子内部拷贝整行权重。
//   2. 窗口按核的行优先展平：win[kr*kw + kc]，传给 dot 的 K = kh*kw，所以
//      核的实际行宽只影响「怎么取窗口」，不影响 dot 的 K。
//   3. 输出索引用 out[r*ow + c]，ow 是输出行宽而不是输入行宽 iw。用 iw 会让
//      第二行输出落到错误位置（2×2 的输出会踩到哨兵），这是票面点名的失败模式。
// ============================================================================

#include "int8ops.h"

typedef unsigned int u32;
#define SECT(n) __attribute__((section(n)))

// 输入 3×4（镜像里是 0，由仿真预置）与 2×3 核（尾部两字补 0 = kpad 8）。
SECT(".conv.in")   int32_t conv_in[12];
SECT(".conv.kern") int32_t conv_kern[8];

// 复用窗口缓冲区：镜像里全是哨兵，程序每窗口先清 0 再填窗口。跑完只应剩下
// 最后一个窗口的内容 + 清 0 的尾部——「相邻窗口没有旧数据残留」由它作证。
SECT(".conv.win") int32_t conv_win[8] = {
    (int32_t)0xC0DE0001u, (int32_t)0xC0DE0002u, (int32_t)0xC0DE0003u,
    (int32_t)0xC0DE0004u, (int32_t)0xC0DE0005u, (int32_t)0xC0DE0006u,
    (int32_t)0xC0DE0007u, (int32_t)0xC0DE0008u};

// 输出 2×2，首尾哨兵紧邻结果字。
SECT(".conv.out") int32_t conv_out[6] = {(int32_t)0xC0DE1001u, 0, 0, 0, 0,
                                         (int32_t)0xC0DE1002u};

SECT(".appflag") volatile u32 conv_app_done;
SECT(".apppad")  u32 conv_app_pad[2] = {0xC0DE2001u, 0xC0DE2002u};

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

// 单通道 valid 互相关。窗口缓冲区由调用方提供（长度至少 kpad），输出行主序。
//
// ponytail: 不处理 ih<kh / iw<kw（票面把支持范围限定在「至少一个合法窗口」），
// 也不检查参数；这些检查在裸机上只会变成死代码，真要防御得先有错误码路径。
static void int8_conv2d(const int32_t *in, int ih, int iw,
                        const int32_t *kern, int kh, int kw,
                        int32_t *win, int32_t *out)
{
    int k = kh * kw;
    int kpad = (k + 3) & ~3;                 // 与 03 的尾块契约一致
    int oh = ih - kh + 1;
    int ow = iw - kw + 1;

    for (int r = 0; r < oh; r++) {
        for (int c = 0; c < ow; c++) {
            // 先清整块：上一窗口留在窗口缓冲区里的元素不能漏进这一窗口的 dot。
            for (int i = 0; i < kpad; i++)
                win[i] = 0;
            for (int kr = 0; kr < kh; kr++)
                for (int kc = 0; kc < kw; kc++)
                    win[kr * kw + kc] = in[(r + kr) * iw + (c + kc)];
            // 一个窗口 = 一次 dot（R=1），K 是核元素数，不是窗口的物理宽度。
            int8_matvec(win, kern, &out[r * ow + c], k, 1);
        }
    }
}

__attribute__((section(".text.start")))
void c_start(void)
{
    u32 addr;

    // 清 BSS（载入器不代劳；向量实现里的描述符就落在这里）
    for (addr = (u32)&__bss_start; addr < (u32)&__bss_end; addr += 4u)
        *(volatile u32 *)addr = 0u;

    int8_conv2d(conv_in, 3, 4, conv_kern, 2, 3, conv_win, &conv_out[1]);

    conv_app_done = 1u;

    for (;;)
        ;
}
