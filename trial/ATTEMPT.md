# 独立模型试做记录（Order #22658）

- **试做模型**：Google Gemini Pro（通过独立隔离对话上下文执行单次盲测）。
- **时间界限**：输入副本于 `2026-12-27T13:09:27Z` 准备完毕，答卷于 `2026-12-27T13:14:45Z` 收录完成。
- **盲测隔离边界**：独立子代理仅获得 `task.md` 与 `starter/` 下 5 个起始文件（`engine.py`、`test_base.py`、`sample.json`、`SEED.txt`、`README.md`），未提供 `solution/`、`tests/`、`RUBRIC.md`、`BLOCKING.md` 或任何隐藏测试用例。
- **原始答卷产物**：本目录 `engine.py`（SHA-256: `37430bb39ad67a0cd821c1b361a3dd16de7c3179f9214b9d160de4901b7f1889`）、`test.py`（12 项自测含 20 组随机差分校验与性能基准）、`notes.md` 均原样保留；`answer.patch` 由 `diff -u starter/engine.py trial/engine.py` 生成。
- **独立判分结果**（由根目录 `python3 verify.py --all` 实跑独立 Oracle `tests/oracle.py` 与 6 项性能门控得出）：
  - 基础回归 `starter/test_base.py`：**8/8 PASS**
  - 独立自测 `trial/test.py`：**12/12 PASS**
  - 隐藏 40 项评测套件：**40/40 PASS（`60.00/60.00`）**（`core 16/16` 含 6/6 性能门控、`edge 18/18`、`legacy 6/6`）
  - 6 项性能门控实测加速比（vs `starter`）：`72.3x`、`110.0x`、`83.4x`、`221.7x`、`171.3x`、`132.5x`（耗时 `3.98–9.55 ms`，全部远低于 `250 ms` 预算与 `>= 15.0x` 门槛）
  - 阻断项（B0–B4）：**0 项**
  - 综合评分：自动化 **60.00/60.00** + 结构化审阅 **40.00/40.00** = **100.00/100.00**（详见 `review.json`）。
- **复现命令**：`python3 verify.py --all`；原始重放日志见 `trial/replay.stdout`、`trial/replay.stderr`、`trial/replay.exit` 与 `evidence/report.json`。
