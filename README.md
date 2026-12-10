# 面向多智能体协作的共享任务状态与断点恢复中间件

本仓库是《高级分布式系统》课程大作业的代码与报告。中间件用一个共享任务板管理多个 Agent 的子任务。主 Agent 登记子任务，Worker 通过租约领取任务并按单元提交检查点。Worker 失联后，租约到期，其他 Worker 可以接管并从已确认的位置继续。任务板用递增代次拒绝旧执行者的迟到写入，用完成状态保证每个任务只有一个最终结果。

代码不依赖真实 LLM。Mock Agent 用确定性摘要和睡眠模拟推理，因此故障注入可以重复执行，结果也可以逐份校验。接入真实模型时，替换 Mock Agent 的 `process` 回调即可，任务板的状态机、租约和检查点逻辑不需要改变。

## 目录

- `agentboard/` 中间件实现
- `experiments/` 实验脚手架
- `tests/` 单元测试
- `results/` 实验原始数据、汇总和日志
- `report/` 论文 LaTeX 源码，编译产物在 `report/build/`
- `Makefile` 与 `pyproject.toml` 运行入口和依赖声明

## 环境

Python 3.10 及以上。中间件运行时只用标准库，测试需要 pytest。

## 运行

```bash
# 单元测试
python3 -m pytest

# 完整实验，结果写入 results/
make suite
```

也可以分步运行实验。

```bash
python3 -m experiments.failover --mode both
python3 -m experiments.stale_submit
```

## 结果文件

- `results/raw.jsonl` 原始运行记录
- `results/summary.json` 汇总指标
- `results/summary.txt` 可读摘要
- `results/suite.log` 实验日志

## 论文

- 源码 `report/main_cn.tex`
- PDF `report/build/main_cn.pdf`
- 编译说明 `report/README.md`
- 在 `report/` 下执行 `make` 重新编译

## 复现说明

- 实验参数在 `Makefile` 的 `suite` 目标中。
- Mock Agent 用确定性摘要和睡眠模拟推理，不依赖真实模型。
- 代码基线与随机种子见论文附录 B。
- 实验环境、故障注入方式和结果见论文第 7 节。

## 许可证

MIT，见 `LICENSE`。
