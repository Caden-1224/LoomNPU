# 双档裸机 C 探针（票 01、票 02）：一个 ELF → imem/dmem 两份镜像 + 载入前检查。
# 交叉工具链只在 WSL 里，所以从仓库根用 `make -C tb/bare all check` 调起来。
#
# 为什么映像由 elf2img.py 摆位而不是 `objcopy -O binary`：ELF 里 .text 与
# .text.hi 之间隔着 0x400 的空洞，objcopy 会把两段首尾相接，镜像整体错位——
# 而「越过旧核 256 字边界」正是这一票的判据，错位会让判据失效。
#
# -fno-pie / -mno-relax 是必须的，不是口味：默认 PIE 下 ld 会为 __bss_start
# 之类的符号生成 R_RISCV_HI20（pi 变体）重定位，裸机链接直接报
# "can not be used when making a shared object"。
# 注意用 := 而不是 ?=：make 自带 CC=cc 的默认值，`CC ?=` 永远不会生效，
# 报错会是宿主 gcc 不认 -mabi=ilp32——这条踩过一次。
CROSS   ?= riscv64-linux-gnu-
CC      := $(CROSS)gcc
OBJDUMP := $(CROSS)objdump
PYTHON  ?= python3

CFLAGS  := -march=rv32im -mabi=ilp32 -mcmodel=medlow -fno-pic -fno-pie -no-pie \
           -mno-relax -ffreestanding -nostdlib -O1 -Wall -Wextra \
           -fno-builtin -fno-asynchronous-unwind-tables -fno-unwind-tables
LDLINK  := -T link.ld -Wl,--no-relax -Wl,--build-id=none   # link.ld 丢弃 .note*，别让 ld 为 build-id 发无谓警告
OUT     := ../hex/bare_probe
# 票 02：C 自己填描述符、发 VSTART、轮询 done。
# 注意 OUT_JOB 这行不能把注释写在赋值后面：make 会砍掉注释但留下前面的空白，
# 于是 $(OUT_JOB).json 变成 "...bare_job<空格>.json"，同一规则被当成两个目标
# 各跑一遍，而报错只是一句不起眼的 "Nothing to be done"。
OUT_JOB := ../hex/bare_job

# 票 03：同一份 ops_probe.c 链两份算子实现——s3s 用标量 MUL（int8ops_scalar.c），
# s3 用描述符 job（int8ops_vec.c）。两份映像同一套布局脚本 ops.ld，因此输入/
# 权重/输出的字索引在两档上完全一样，测试只换前缀。
OUT_OPS_S3S := ../hex/bare_ops_s3s
OUT_OPS_S3  := ../hex/bare_ops_s3
# 票 03 定向验收：票 03 补的 andi/slli/bge 的语义与依赖（纯汇编，无 C 启动）。
OUT_ISA     := ../hex/bare_isa
# 票 06：真实 MNIST 模型导出（训练要用数据集，回归只读产物）。
# 数据集不放仓库：下载 MNIST 原始 idx.gz 到任意目录，然后
#   make -C tb/bare mnist MNIST_DIR=/path/to/idx
# 产物就是 tb/hex/mnist_model.json + mnist.dmem.hex，已提交，回归不重训。
MNIST_DIR ?=
# 票 04：同一份卷积核链两份 dot 实现（s3s 标量 / s3 描述符），布局见 conv.ld。
OUT_CONV_S3S := ../hex/bare_conv_s3s
OUT_CONV_S3  := ../hex/bare_conv_s3
# 票 05：784 → 16 → 10 量化 MLP，同一份推理链两份 dot，布局见 mlp.ld。
OUT_MLP_S3S := ../hex/bare_mlp_s3s
OUT_MLP_S3  := ../hex/bare_mlp_s3

# 四份「必须被拒」的夹具。每一份都来自同一套工具链，只换一个变量：
#   reject_range   —— 坏的链接脚本把 .text.hi 摆到 imem 之外；
#   reject_div     —— 手写汇编里的 div，不在 s3/s3s 的标量 ISA 内；
#   reject_compact —— 误用 -march=rv32imc，编译器真的产出压缩指令；
#   reject_custom  —— .word 发一个 funct3=101 的自定义操作，模拟「编码猜错」。
REJECTS := reject_range.elf reject_div.elf reject_compact.elf reject_custom.elf

.PHONY: all check dump clean mnist

all: $(OUT).json $(OUT_JOB).json $(OUT_OPS_S3S).json $(OUT_OPS_S3).json \
     $(OUT_ISA).json $(OUT_CONV_S3S).json $(OUT_CONV_S3).json \
     $(OUT_MLP_S3S).json $(OUT_MLP_S3).json $(REJECTS)

probe.elf: probe.c link.ld
	$(CC) $(CFLAGS) $(LDLINK) -Wl,-Map=probe.map -o $@ probe.c

job_probe.elf: job_probe.c job.ld
	$(CC) $(CFLAGS) -T job.ld -Wl,--no-relax -Wl,-Map=job_probe.map -o $@ job_probe.c

ops_scalar.elf: ops_probe.c int8ops_scalar.c int8ops.h ops.ld
	$(CC) $(CFLAGS) -T ops.ld -Wl,--no-relax -Wl,--build-id=none -Wl,-Map=ops_scalar.map -o $@ \
	      ops_probe.c int8ops_scalar.c

ops_vec.elf: ops_probe.c int8ops_vec.c int8ops.h ops.ld
	$(CC) $(CFLAGS) -T ops.ld -Wl,--no-relax -Wl,--build-id=none -Wl,-Map=ops_vec.map -o $@ \
	      ops_probe.c int8ops_vec.c

isa.elf: isa_probe.S link.ld
	$(CC) $(CFLAGS) $(LDLINK) -Wl,-Map=isa.map -o $@ isa_probe.S

conv_scalar.elf: conv_probe.c int8ops_scalar.c int8ops.h conv.ld
	$(CC) $(CFLAGS) -T conv.ld -Wl,--no-relax -Wl,--build-id=none -Wl,-Map=conv_scalar.map -o $@ \
	      conv_probe.c int8ops_scalar.c

conv_vec.elf: conv_probe.c int8ops_vec.c int8ops.h conv.ld
	$(CC) $(CFLAGS) -T conv.ld -Wl,--no-relax -Wl,--build-id=none -Wl,-Map=conv_vec.map -o $@ \
	      conv_probe.c int8ops_vec.c

mlp_scalar.elf: mlp_probe.c int8ops_scalar.c int8ops.h mlp.ld
	$(CC) $(CFLAGS) -T mlp.ld -Wl,--no-relax -Wl,--build-id=none -Wl,-Map=mlp_scalar.map -o $@ \
	      mlp_probe.c int8ops_scalar.c

mlp_vec.elf: mlp_probe.c int8ops_vec.c int8ops.h mlp.ld
	$(CC) $(CFLAGS) -T mlp.ld -Wl,--no-relax -Wl,--build-id=none -Wl,-Map=mlp_vec.map -o $@ \
	      mlp_probe.c int8ops_vec.c

reject_custom.elf: reject_custom.S link.ld
	$(CC) $(CFLAGS) $(LDLINK) -o $@ reject_custom.S

reject_range.elf: probe.c bad_range.ld
	$(CC) $(CFLAGS) -T bad_range.ld -Wl,--no-relax -o $@ probe.c

reject_div.elf: reject_div.S link.ld
	$(CC) $(CFLAGS) $(LDLINK) -o $@ reject_div.S

reject_compact.elf: probe.c link.ld
	$(CC) $(CFLAGS) -march=rv32imc $(LDLINK) -o $@ probe.c

$(OUT).json: probe.elf elf2img.py
	$(PYTHON) elf2img.py probe.elf $(OUT)

$(OUT_JOB).json: job_probe.elf elf2img.py
	$(PYTHON) elf2img.py job_probe.elf $(OUT_JOB)

$(OUT_OPS_S3S).json: ops_scalar.elf elf2img.py
	$(PYTHON) elf2img.py ops_scalar.elf $(OUT_OPS_S3S)

$(OUT_OPS_S3).json: ops_vec.elf elf2img.py
	$(PYTHON) elf2img.py ops_vec.elf $(OUT_OPS_S3)

$(OUT_ISA).json: isa.elf elf2img.py
	$(PYTHON) elf2img.py isa.elf $(OUT_ISA)

$(OUT_CONV_S3S).json: conv_scalar.elf elf2img.py
	$(PYTHON) elf2img.py conv_scalar.elf $(OUT_CONV_S3S)

$(OUT_CONV_S3).json: conv_vec.elf elf2img.py
	$(PYTHON) elf2img.py conv_vec.elf $(OUT_CONV_S3)

$(OUT_MLP_S3S).json: mlp_scalar.elf elf2img.py
	$(PYTHON) elf2img.py mlp_scalar.elf $(OUT_MLP_S3S)

$(OUT_MLP_S3).json: mlp_vec.elf elf2img.py
	$(PYTHON) elf2img.py mlp_vec.elf $(OUT_MLP_S3)

check: all
	$(PYTHON) test_loader.py

mnist: $(OUT_MLP_S3S).json
	@test -n "$(MNIST_DIR)" || { echo "需要 MNIST_DIR=<idx.gz 所在目录>" >&2; exit 2; }
	$(PYTHON) mnist_export.py --data-dir $(MNIST_DIR) --base-dmem $(OUT_MLP_S3S).dmem.hex

dump: probe.elf
	$(OBJDUMP) -d -M no-aliases $<

dump-job: job_probe.elf
	$(OBJDUMP) -d -M no-aliases $<

dump-ops: ops_vec.elf
	$(OBJDUMP) -d -M no-aliases $<

clean:
	rm -f probe.elf probe.map job_probe.elf job_probe.map \
	      ops_scalar.elf ops_scalar.map ops_vec.elf ops_vec.map $(REJECTS) \
	      isa.elf isa.map conv_scalar.elf conv_scalar.map \
	      conv_vec.elf conv_vec.map mlp_scalar.elf mlp_scalar.map \
	      mlp_vec.elf mlp_vec.map \
	      $(OUT).imem.hex $(OUT).dmem.hex $(OUT).json \
	      $(OUT_JOB).imem.hex $(OUT_JOB).dmem.hex $(OUT_JOB).json \
	      $(OUT_OPS_S3S).imem.hex $(OUT_OPS_S3S).dmem.hex $(OUT_OPS_S3S).json \
	      $(OUT_OPS_S3).imem.hex $(OUT_OPS_S3).dmem.hex $(OUT_OPS_S3).json \
	      $(OUT_ISA).imem.hex $(OUT_ISA).dmem.hex $(OUT_ISA).json \
	      $(OUT_CONV_S3S).imem.hex $(OUT_CONV_S3S).dmem.hex $(OUT_CONV_S3S).json \
	      $(OUT_CONV_S3).imem.hex $(OUT_CONV_S3).dmem.hex $(OUT_CONV_S3).json \
	      $(OUT_MLP_S3S).imem.hex $(OUT_MLP_S3S).dmem.hex $(OUT_MLP_S3S).json \
	      $(OUT_MLP_S3).imem.hex $(OUT_MLP_S3).dmem.hex $(OUT_MLP_S3).json
