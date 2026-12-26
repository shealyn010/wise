# 经验检索实验（与生产代码隔离）

这里的代码只做离线实验：`wisp/` 不导入它，CI 不跑它，也没有给 Wise 增加依赖。结论见 `docs/lessons-recall-experiment.md`。

- `variants.py`：用本机 Ollama 的 `qwen3.5:9b` 给每条经验生成等价问法（模拟“写经验时多写几种触发词”）。
- `encode.py`：用本机缓存的 `bge-small-zh` 算向量，记录耗时和内存。要用装了 torch、transformers 的 Python 运行，不是 Wise 的环境。
- `compare.py`：各方案的检索和指标，用 Wise 的环境运行。
- `heldout2.json`：新的独立保留集，已用于 2026-12-26 的对比；再选方案或参数要写新的。
- `frozen.json`：在旧数据上选定的参数；`results.json`：新保留集上的结果。
- `open_problems.py`：复现 5 个遗留问题。
