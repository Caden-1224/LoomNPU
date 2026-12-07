// ============================================================================
// mlp_probe.c —— 票 05：量化 MLP 核上推理（784 → 16 → 10）
//
// 同一份推理逻辑链两份 dot 实现：int8ops_scalar.c（s3s）与 int8ops_vec.c（s3）。
// 这里钉住的是「训练之前就能验收的目标侧数值契约与输出协议」：
//
//   第一层  raw[r] = Σ_{i<784} in[i] * w1[r*784 + i]      （03 的 matvec，K=784, R=16）
//          biased[r] = raw[r] + b1[r]                     （int32，先加 bias！）
//          hidden[r] = min(127, max(0, biased[r]) >> shift[r])   （ReLU → 右移 → 饱和）
//   第二层  raw2[c] = Σ_{i<16} hidden[i] * w2[c*16 + i]   （K=16, R=10）
//          logits[c] = raw2[c] + b2[c]
//          类别 = argmax(logits)，并列取最小类别号（严格大于才换冠军）
//
// 三个刻意的选择：
//   1. 顺序不能换：先 ReLU 再加 bias 会在 fixture 第 0 行错成 4（票面点名）。
//      右移作用在非负值上，就是截断；先移再 ReLU 对负数会得到 -1 之类的脏值。
//   2. 隐藏激活由这里写进 dmem（.mlp.hid），下一层从那个地址读——不是把寄存器
//      值递过去。06 的整模型跑同一份代码，只是数据段换成导出的参数。
//   3. fixture 参数用指定初始化器（designated initializer）只写非零项：镜像里
//      其余项自然是 0，这正是票面「未指定的补零、下标从 0 开始」。
// ============================================================================

#include "int8ops.h"

typedef unsigned int u32;
#define SECT(n) __attribute__((section(n)))
#define IN   784
#define HID  16
#define OUT  10

// ---- fixture 数据（镜像里就是这些字；06 会整段替换成导出的模型）--------------
// 输入：首项 7、末项 3，其余 0。
SECT(".mlp.in") const int32_t mlp_in[IN] = {[0] = 7, [IN - 1] = 3};

// 第一层权重：行 0..3 首项 -2 / 1 / 20 / 2，行 3 末项另为 -1，其余 0。
SECT(".mlp.w1") const int32_t mlp_w1[HID * IN] = {
    [0 * IN + 0] = -2, [1 * IN + 0] = 1, [2 * IN + 0] = 20,
    [3 * IN + 0] = 2, [3 * IN + IN - 1] = -1,
};
// 第一层 bias：8 / 2 / 120 / 0，其余 0。
SECT(".mlp.b1") const int32_t mlp_b1[HID] = {8, 2, 120, 0};
// 导出的每神经元右移量（0..31）：前四行取 1，其余 0（它们的 biased 是 0，结果仍是 0）。
SECT(".mlp.shift") const int32_t mlp_shift[HID] = {1, 1, 1, 1};

// 第二层权重：类别 2 的第 1、2 项各 1；类别 7 的第 2 项 1。
SECT(".mlp.w2") const int32_t mlp_w2[OUT * HID] = {
    [2 * HID + 1] = 1, [2 * HID + 2] = 1, [7 * HID + 2] = 1,
};
// 第二层 bias：类别 0 的 -1、类别 2 的 1、类别 7 的 5。
SECT(".mlp.b2") const int32_t mlp_b2[OUT] = {[0] = -1, [2] = 1, [7] = 5};

// ---- 结果区（运行期写；地址由 mlp.ld 钉死）----------------------------------
SECT(".mlp.pre")    int32_t mlp_pre = (int32_t)0xA05E0001u;
SECT(".mlp.l1raw")  int32_t mlp_l1_raw[HID];
SECT(".mlp.l1bias") int32_t mlp_l1_biased[HID];
SECT(".mlp.hid")    int32_t mlp_hidden[HID];
SECT(".mlp.l2raw")  int32_t mlp_l2_raw[OUT];
SECT(".mlp.logits") int32_t mlp_logits[OUT];
SECT(".mlp.cls")    int32_t mlp_class;
SECT(".mlp.post")   int32_t mlp_post[2] = {(int32_t)0xA05E0002u, (int32_t)0xA05E0003u};

SECT(".appflag") volatile u32 mlp_app_done;
SECT(".apppad")  u32 mlp_app_pad[2] = {0xA05E0004u, 0xA05E0005u};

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

// 两层推理。参数全是缓冲区指针——所以 06 的「真实部署」不需要另写一份推理逻辑，
// 只是把指针换成导出的参数地址。
void mlp_forward(const int32_t *x, const int32_t *w1, const int32_t *b1,
                 const int32_t *shift, const int32_t *w2, const int32_t *b2,
                 int32_t *l1raw, int32_t *l1bias, int32_t *hid,
                 int32_t *l2raw, int32_t *logits)
{
    // 第一层：16 行 × 784 列，一次 matvec 调用（R=16, K=784）
    int8_matvec(x, w1, l1raw, IN, HID);

    for (int i = 0; i < HID; i++) {
        int32_t v = l1raw[i] + b1[i];   // 先加 bias：顺序反了第 0 行会错成 4
        l1bias[i] = v;                  // 中间量留给顶层 dmem 观测
        if (v < 0) v = 0;               // ReLU
        v >>= shift[i];                 // 非负值右移 = 截断（floor 在这里无害）
        if (v > 127) v = 127;           // 饱和到 int8 上限
        hid[i] = v;
    }

    // 第二层：10 类 × 16 个隐藏激活（K=16, R=10）
    int8_matvec(hid, w2, l2raw, HID, OUT);

    for (int i = 0; i < OUT; i++)
        logits[i] = l2raw[i] + b2[i];
}

// argmax：严格大于才换冠军，所以并列时保留最小类别号；有符号比较（logits 里有 -1）。
static int argmax10(const int32_t *v, int n)
{
    int best = 0;
    for (int i = 1; i < n; i++)
        if (v[i] > v[best])
            best = i;
    return best;
}

__attribute__((section(".text.start")))
void c_start(void)
{
    u32 addr;

    for (addr = (u32)&__bss_start; addr < (u32)&__bss_end; addr += 4u)
        *(volatile u32 *)addr = 0u;

    mlp_forward(mlp_in, mlp_w1, mlp_b1, mlp_shift, mlp_w2, mlp_b2,
                mlp_l1_raw, mlp_l1_biased, mlp_hidden, mlp_l2_raw, mlp_logits);

    mlp_class = (int32_t)argmax10(mlp_logits, OUT);

    mlp_app_done = 1u;      // 最后一笔：完成标志

    for (;;)
        ;
}
