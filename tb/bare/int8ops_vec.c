// ============================================================================
// int8ops_vec.c —— 票 03 的 s3 实现：把一次 matvec 变成一条描述符 job
//
// 与 int8ops_scalar.c 同一个签名、同一套输入布局。这里不做算术：六个字填完
// 就是一次提交，硬件按「每行 VXOR → VLE 权重 → VLE 输入 → VMAC → VRED」
// 逐行算完并把 y[r] 写回 dmem，done 写 1。
//
// 为什么 kpad 进描述符、k 不进：硬件一次 VLE 取 4 个 lane，K 必须是 4 的倍数；
// 逻辑 K 只活在这一层的取整里（kpad = (k+3) & ~3）。尾部补 0 由调用方保证，
// 补的 0 参与乘加也不改变结果。
//
// 描述符在 .bss（C 启动代码清零），每次调用把六个字全部重写：done 先清 0，
// 再写五个字段，最后才提交——顺序反了会把硬件刚写的 1 覆盖成「没完成」。
// ============================================================================

#include "int8ops.h"

static volatile uint32_t desc[6];

// VSTART 编码与 job_probe.c 同一条字面量：custom-0（opcode 0x0B）、funct3=100、
// rd=x0、I-type、偏移 0，基址在 rs1（这里钉死在 a0）。这条指令没有 GNU 汇编
// 助记符，只能写 .word；装载器按精确字段模式放行这一个编码。
static void vstart(volatile uint32_t *d)
{
    register uint32_t base __asm__("a0") = (uint32_t)d;
    __asm__ volatile(".word 0x0005400B" : : "r"(base) : "memory");
}

void int8_matvec(const int32_t *x, const int32_t *w, int32_t *y, int k, int r)
{
    int kpad = (k + 3) & ~3;        // 硬件的 K 必须是 4 的倍数

    desc[5] = 0u;                   // done 先清 0（上一份 job 可能还留着 1）
    desc[0] = (uint32_t)x;
    desc[1] = (uint32_t)w;
    desc[2] = (uint32_t)y;
    desc[3] = (uint32_t)kpad;
    desc[4] = (uint32_t)r;

    vstart(desc);

    // ponytail: 忙等没有超时，也不查 job 是否被丢弃。单核仿真里 done 一定
    // 会来（票 02 逐拍追踪过 0→1→0→1）；真机上要加计数上界并返回错误码，
    // 升级路径与 int8_matvec 的签名一起改。
    while (desc[5] != 1u)           // 轮询：每轮真读 dmem（volatile + barrier）
        ;
}
