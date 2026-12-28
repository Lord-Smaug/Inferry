# Changelog

## 0.1.1 – 2026-12-28

- The pictures and links of the README also work on PyPI. The program is the same as in 0.1.0.

## 0.1.0 – 2026-12-28

The first public version.

- One OpenAI-compatible address for models in llama.cpp, Strata, faster-whisper, whisper.cpp, Ollama and any
  OpenAI-compatible server; Anthropic's `/messages` where the engine has it.
- A queue and a scheduler that give the GPU to one model at a time: batches, priorities, minimum residency, unloading
  when idle.
- Waiting clients are kept connected instead of getting an error.
- A dashboard with the queue, the GPU, model statistics and manual control; Prometheus metrics.
- A changed config is taken over on `SIGHUP` without cutting off requests. A stop lets the running requests finish.
- An engine that hangs no longer keeps the requests to other models waiting forever.
- The pause survives a restart.
- A client that leaves always stops the work done for it in the engine.
- An installer that needs no root, updates in place and removes cleanly; `inferry init` and `inferry service install`.
- Ready-made settings for OpenCode, Claude Code, Codex, Qwen Code, Pi and Zed, to copy from the dashboard.
- Keys for clients, for the dashboard and for the engines, kept in a separate file and replaceable without a restart.
- Listens on this machine only unless told otherwise. An open port without keys is reported, and requests under unknown
  domain names or from web pages of other sites are refused where no key is set.
- An address that tries out keys is shut out for a while (`key_guard`), and refused requests cannot flood the history.

Known limits: one GPU, one model on it at a time, Linux only.
