# Ollama 行为实测

> 本文件由 `scripts/probe_ollama.py` 生成，内容来自一次真实运行，不是手写的声明。
> 原始响应保存在 `docs/fixtures/ollama/`。

- 上游地址：`http://localhost:11434/v1`
- 模型：`qwen2.5:3b`
- 生成时间：2026-12-10 20:03:54

## 结论：上游不可达，本文件未生成任何已验证结论

本地没有运行 Ollama，因此下面的行为全部是**未验证**状态。
装好之后重跑 `python scripts/probe_ollama.py` 会覆盖本文件。

```
ollama serve
ollama pull qwen2.5:3b
python scripts/probe_ollama.py
```
