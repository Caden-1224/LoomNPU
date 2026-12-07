# reject_div.S —— 拒绝夹具：s3/s3s 的标量 ISA 只有 MUL，没有 div。
#
# 这份映像唯一的存在意义就是「失败得干净」：elf2img.py 必须在载入任何字之前
# 拒绝它，并报出出错地址与 section。它不是生产映像，也不该进任何白名单。
    .section .text.start, "ax"
    .globl  _entry
_entry:
    div     a0, a1, a2
    j       _entry
