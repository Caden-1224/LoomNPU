/* ============================================================================
   int8ops.h —— 票 03 的算子接口：int8 点积 / 矩阵向量乘（int32 累加）

   数据布局（两档完全相同，由调用方负责）：
     · 逻辑元素是有符号 int8，但在 dmem 里每个元素占一个 32 位字（符号扩展），
       不做 packed int8——这是票 03 明写的边界。
     · 物理步长 kpad = (k + 3) & ~3。输入尾部补 0 到 kpad 字；每一行权重从
       w + r*kpad 起算，行尾同样补 0 到 kpad 字。
     · 接口只认逻辑 K：标量实现只乘前 K 项，向量实现把 kpad 写进描述符
       （硬件按 4 的倍数分块取数）。

   语义：
     y[r] = Σ_{i<K} x[i] * w[r*kpad + i]，int32 回绕（不饱和、无标志）。
     点积就是 r = 1 的特例——没有第三份内核。

   两档同签名、不同实现文件（由 tb/bare/Makefile 选）：
     int8ops_scalar.c —— s3s：MUL + 加法循环；
     int8ops_vec.c    —— s3：填六字描述符 + VSTART + 轮询 done。

   边界：只处理非空、4 字节对齐、互不重叠、能装进 64 KiB dmem 的缓冲区；
   不加 bias / 激活 / 缩放（那是后面模型票的事）。
   ============================================================================ */
#ifndef INT8OPS_H
#define INT8OPS_H

#include <stdint.h>

void int8_matvec(const int32_t *x, const int32_t *w, int32_t *y, int k, int r);

#endif
