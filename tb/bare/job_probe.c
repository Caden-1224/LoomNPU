// ============================================================================
// job_probe.c —— 票 02：裸机 C 自己填描述符、发 VSTART、轮询 done、复用描述符
//
// 这个程序是「软件驱动命令流」这一层的判据，判四件事：
//   1. 描述符由 C 填、VSTART 由 C 发：仿真只预置程序/输入/权重/哨兵，不预填
//      描述符，也不预置 done——done 只能是硬件写的 1、软件清的 0、硬件再写的 1。
//   2. 同一个描述符地址用两次：第二次把 6 个字段全部重写（不同输入、权重、
//      输出与形状 K=260/R=2），第一个 job 的输出必须原样不动。
//   3. 第二个 job 整条数据通路都在旧 256 字边界之上：输入起点是区内字索引
//      510，首个 4-lane load 横跨 511/512——凡是把字地址、行步长或计数截到
//      低 8 位的实现，都会读到错的行、写出错的 y。
//   4. 行步长是完整的 K（260），不是 K 的低 8 位（4）。第二行的权重在
//      w_base + 260 起，误用 4 会让第二行算出 0。
//
// 与 probe.c 的分工：probe.c 证「C 能启动、能越过旧边界读写」，本程序证
// 「C 能驱动后端」。两者共用同一套交叉工具链与同一套装载器检查。
// ============================================================================

typedef unsigned int u32;

#define SECT(n) __attribute__((section(n)))

// ---- 哨兵：低页别名位置 ------------------------------------------------------
// 第二个 job 的各缓冲区若被截到低 8 位，就会撞进这些字（见 job.ld 的地址表）。
// 每个哨兵值互不相同：撞了就能指名道姓说是哪个缓冲区、哪一段。
//   510→254  511→255  512→0  769→1  1000→232  1002→234  1259→235
//   1260→236  1262→238  1290→10  1291→11
SECT(".alias.lo") volatile u32 alias_lo[12] = {
    0xA11A5001u, 0xA11A5002u, 0xA11A5003u, 0xA11A5004u,
    0xA11A5005u, 0xA11A5006u, 0xA11A5007u, 0xA11A5008u,
    0xA11A5009u, 0xA11A500Au, 0xA11A500Bu, 0xA11A500Cu,
};
SECT(".alias.mid") volatile u32 alias_mid[8] = {
    0xA11B6001u, 0xA11B6002u, 0xA11B6003u, 0xA11B6004u,
    0xA11B6005u, 0xA11B6006u, 0xA11B6007u, 0xA11B6008u,
};
SECT(".alias.top") volatile u32 alias_top[2] = {
    0xA11C7001u, 0xA11C7002u,
};

// ---- job A：低地址、K=4、R=1（沿用票 01/03 的先例，先证基本通路）------------
// in = [1,2,3,4]、w = [1,1,1,1] → y = [10]。
SECT(".jobA.in") volatile u32 in_a[4] = {1u, 2u, 3u, 4u};
SECT(".jobA.w")  volatile u32 w_a[4]  = {1u, 1u, 1u, 1u};
SECT(".jobA.out") volatile u32 out_a[1] = {0u};
SECT(".jobA.tail") volatile u32 tail_a[7] = {
    0xA11D8001u, 0xA11D8002u, 0xA11D8003u, 0xA11D8004u,
    0xA11D8005u, 0xA11D8006u, 0xA11D8007u,
};

// ---- 应用可见结果 -----------------------------------------------------------
// y[0] y[1] 由 C 从输出缓冲区读回后写入；done 是应用完成标志，与描述符的
// done 是两回事（票面要求独立）。
SECT(".appout") volatile u32 app_y[2] = {0u, 0u};
SECT(".appout") volatile u32 app_done = 0u;

// ---- 共享描述符：两个 job 用同一个地址 ---------------------------------------
// 六个字：in_base / w_base / out_base / K / R / done。初值全 0——仿真不替 C
// 预填，运行期的每个字段都必须是 C 写进去的。
SECT(".desc") volatile u32 desc[6] = {0u, 0u, 0u, 0u, 0u, 0u};
SECT(".descpad") volatile u32 desc_tail[4] = {
    0xA11E9001u, 0xA11E9002u, 0xA11E9003u, 0xA11E9004u,
};

// ---- job B：整条通路都在旧 256 字边界之上 ------------------------------------
// 输入下标 0/2/259 = 1/3/2；第一行权重同下标 = 3/4/5 → 25；
// 第二行 = 7/6/11 → 47。其余元素为 0。
SECT(".jobB.in") volatile u32 in_b[260] = {
    [0] = 1u, [2] = 3u, [259] = 2u,
};
SECT(".jobB.w") volatile u32 w_b[520] = {
    [0] = 3u, [2] = 4u, [259] = 5u,          // 第一行
    [260] = 7u, [262] = 6u, [519] = 11u,     // 第二行（行步长 = K = 260）
};
SECT(".jobB.out") volatile u32 out_b[2] = {0u, 0u};
SECT(".jobB.tail") volatile u32 tail_b[4] = {
    0xA11FA001u, 0xA11FA002u, 0xA11FA003u, 0xA11FA004u,
};

extern u32 __bss_start, __bss_end;

// ---- 提交与轮询 -------------------------------------------------------------
// VSTART = custom-0（opcode 0x0B）、funct3=100、rd=x0、I-type、偏移 0，基址在
// rs1（这里钉死在 a0）：(0<<20)|(10<<15)|(4<<12)|(0<<7)|0x0B = 0x0005400B。
// 编码写成字面量而不是内联汇编助记符：这条指令没有 GNU 汇编助记符，写 .word
// 是唯一办法；装载器因此按「精确字模式」放行这一个编码（见 elf2img.py）。
static void vstart(volatile u32 *d)
{
    register u32 base __asm__("a0") = (u32)d;
    __asm__ volatile(".word 0x0005400B" : : "r"(base) : "memory");
}

// 填描述符：done 先清 0，再写其余字段，最后才是提交。顺序不能反——
// 若先提交后清 done，硬件可能已经写了 1，被自己的 0 覆盖成「没完成」。
// volatile 保证 6 条 SW 真的发出且不被合并/重排。
static void fill(volatile u32 *d, volatile u32 *in, volatile u32 *w,
                 volatile u32 *out, u32 k, u32 r)
{
    d[5] = 0u;
    d[0] = (u32)in;
    d[1] = (u32)w;
    d[2] = (u32)out;
    d[3] = k;
    d[4] = r;
}

// 轮询：每轮必须重新读 dmem。volatile 保证不会被提到循环外；硬件在 job
// 活动期间把标量 LW 钉在 ID，所以这个循环实际就是「等到 done=1」。
static void wait_done(volatile u32 *d)
{
    while (d[5] != 1u)
        ;
}

// ---- 入口：只有 sp 初始化用汇编（同 probe.c）--------------------------------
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

    // (1) 清 BSS（载入器不代劳）
    for (addr = (u32)&__bss_start; addr < (u32)&__bss_end; addr += 4u)
        *(volatile u32 *)addr = 0u;

    // (2) job A：K=4、R=1，走一遍最朴素的通路
    fill(desc, in_a, w_a, out_a, 4u, 1u);
    vstart(desc);
    wait_done(desc);

    // (3) 软件把 done 从 1 清成 0：证明描述符 done 是普通 dmem 字，不是粘性
    //     硬件标志；不清 0 的话第二个 job 的 done 无法与第一个区分。
    desc[5] = 0u;

    // (4) job B：同一块描述符、全部字段重写，形状 K=260、R=2
    fill(desc, in_b, w_b, out_b, 260u, 2u);
    vstart(desc);
    wait_done(desc);

    // (5) 看到 done=1 之后才读结果（顺序本身就是判据），再发布应用完成标志
    app_y[0] = out_b[0];
    app_y[1] = out_b[1];
    app_done  = 1u;

    // (6) 停机自环
    for (;;)
        ;
}
