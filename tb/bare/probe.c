// ============================================================================
// probe.c —— 双档（s3 / s3s）裸机 C 启动与内存映射探针（票 01）
//
// 这个程序不是「跑个 C 试试」，它是几件必须同时成立的硬件事实的判据：
//   1. 同一个 ELF 拆出的两份镜像，能在 s3s（纯标量）与 s3（命令流）上都跑通；
//   2. 取指/访存越过旧核的 256 字边界时不回绕（.text.hi 在 0x400 之后，
//      数据对相隔 0x400）；
//   3. C 启动（sp + BSS 清零）真的由程序自己做，载入器不清 BSS；
//   4. 结果先写、完成标志后写：两个都是可观察的架构状态，先后顺序可判。
//
// 因此这里刻意用 volatile / noinline / 独立 section 把编译器的优化「钉死」：
// 如果编译器把 MUL 折成立即数、把栈访问消掉，这个程序就不再是判据了。
// 反汇编里必须能看到真实的 mul、真实的 sp 相对 sw/lw、真实的调用与返回。
// ============================================================================

typedef unsigned int u32;

// ---- 数据镜像里的初值 ------------------------------------------------------
// 两个字在数据段内相隔 0x400：低字在 dmem 偏移 0x000，高字在偏移 0x400。
// 旧核 dmem[addr[9:2]] 会把高字的索引 256 截成 0，直接改写低字——所以
// 低字必须原样不变、高字必须 +1，任何截断都会立刻显形。
__attribute__((section(".data.low")))  volatile u32 low_word  = 0x11223344u;
__attribute__((section(".data.high"))) volatile u32 high_word = 0x55667788u;

// 运算的输入来自数据镜像（C 读常量），不是编译进指令流的立即数：
// 这样「取值靠 LW」也被这个程序覆盖到。
__attribute__((section(".data.in"))) volatile u32 in_a = 7u;
__attribute__((section(".data.in"))) volatile u32 in_b = 9u;

// ---- BSS：链接器不给初值，载入器不写 ---------------------------------------
// 载入器（testbench）会在释放复位前把 bss_word 写成非零垃圾；启动代码清零后
// C 必须读回 0。bss_word 读回非零就说明「BSS 清零」没做，或载入器越权清了。
volatile u32 bss_word;
volatile u32 result;
volatile u32 done_flag;

extern u32 __bss_start, __bss_end;

// ---- 0x400 之后的高位函数 --------------------------------------------------
// noinline 保证它真是一次调用/返回（jalr 链接 + 返回），而不是被折进调用者；
// section(".text.hi") 由链接脚本摆到 0x400。pad[] 是 volatile，强制出栈帧：
// 反汇编里能看到 addi sp,sp,-N 与 sp 相对的 sw/lw。
__attribute__((noinline, section(".text.hi")))
u32 compute(u32 a, u32 b)
{
    volatile u32 pad[2];   // 真实栈访问：编译器不能把 a/b 留在寄存器里糊过去

    pad[0] = a;
    pad[1] = b;
    return pad[0] * pad[1] + 2u;   // 7*9+2 = 65，这里必须有真正的 mul
}

// ---- 入口：只有 sp 初始化用汇编 -------------------------------------------
// C 函数的序言会在栈上保存 ra，所以「第一个 C 语句」执行前栈指针就必须是好的。
// 这不能靠 C 写（C 写 sp 需要先有条 C 语句），所以用 2 条指令的 naked 桩：
// 设定 ILP32 栈顶后跳进真正的 C 启动代码。桩本身也在白名单里被逐条检查。
#define STACK_TOP 0x0001ff00u   // dmem [0x10000,0x20000)，栈留给最高的 0x400 字节

void c_start(void);   // 桩跳过去的目标（定义在下面，同一 section）

__attribute__((section(".text.start"), naked))
void _entry(void)
{
    __asm__ volatile(
        "li   sp, %0\n"      // lui + addi，bst 立即数
        "j    c_start\n"
        :
        : "i"(STACK_TOP));
}

// ---- C 启动代码 + 主体 -----------------------------------------------------
__attribute__((section(".text.start")))
void c_start(void)
{
    u32 addr;
    u32 lo, hi;

    // (1) 清 BSS —— 这是启动代码的职责，载入器不许代劳
    for (addr = (u32)&__bss_start; addr < (u32)&__bss_end; addr += 4u)
        *(volatile u32 *)addr = 0u;

    // (2) 相隔 0x400 的两个字：都读、只改高字
    lo = low_word;
    hi = high_word + 1u;
    low_word  = lo;        // 原样写回，值必须仍是 0x11223344
    high_word = hi;        // 必须变成 0x55667789，而不是把 0x11223344 改掉

    // (3) 高位函数返回 65，调用者 +1 → 66（MUL / 栈 / 调用 / 返回全覆盖）
    result = 1u + compute(in_a, in_b);

    // (4) 先写结果，再单独发布完成标志：两条独立的 dmem 写
    done_flag = 1u;

    // (5) 停机自环。不返回、不 ecall，硬件只需保证 PC 停在这里继续取指。
    for (;;)
        ;
}
