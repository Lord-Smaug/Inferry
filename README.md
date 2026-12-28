<p align="center"><img src="https://raw.githubusercontent.com/Lord-Smaug/Inferry/HEAD/docs/media/logo.svg" width="128" alt=""></p>

<h1 align="center">Inferry</h1>

<h3 align="center">One GPU, all your local models, one address.</h3>
<p align="center">An OpenAI-compatible router that queues requests and loads the right model for each.</p>

<p align="center">
  <a href="#install"><b>Install</b></a> · <a href="#quick-start">Quick start</a> · <a href="#engines">Engines</a> ·
  <a href="#documentation">Documentation</a> · <a href="https://github.com/Lord-Smaug/Inferry/blob/HEAD/CHANGELOG.md">Changelog</a>
</p>

<p align="center">
  <a href="https://github.com/Lord-Smaug/Inferry/releases/latest"><img src="https://img.shields.io/github/v/release/Lord-Smaug/Inferry" alt="Latest release"></a>
  <a href="https://github.com/Lord-Smaug/Inferry/blob/HEAD/LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue" alt="MIT license"></a>
</p>

![The dashboard, with demo data](https://raw.githubusercontent.com/Lord-Smaug/Inferry/HEAD/docs/media/dashboard.png)

A program names a `model`. If that model is in VRAM, the request runs. If not, it waits in the queue while Inferry unloads
the current model and loads the right one. Waiting is not an error: the connection is kept alive until the answer comes.

- **Queues instead of failing.** Different programs may ask for different models at the same time.
- **Switches rarely.** Requests to the same model are served together, so models do not keep replacing each other.
- **Never loads two models at once.** The next one waits until the engine confirms that the previous one is gone.
- **Shows what is going on:** the queue, the reason for waiting, VRAM, load times, tokens.
- **Gives the GPU back.** An unused model is unloaded after 10 minutes. One button frees the GPU at once, for a game say,
  and keeps the requests waiting.
- **Sets up your coding tools.** Ready settings for OpenCode, Claude Code, Codex, Qwen Code, Pi and Zed.

Exactly one model holds the GPU at a time. Inferry cannot keep several small models in memory together yet; for that, look
at [llama-swap](https://github.com/mostlygeek/llama-swap).

## Install

Linux, as your own user, without root:

```bash
curl -fsSL https://github.com/Lord-Smaug/Inferry/releases/latest/download/install.sh | sh
```

The same command updates Inferry. You also need at least one of the [engines](#engines), and Python 3.12 or newer. An NVIDIA
card is needed for the VRAM readings only. Other ways to install, updating and removing: [docs/INSTALL.md](https://github.com/Lord-Smaug/Inferry/blob/HEAD/docs/INSTALL.md).

## Quick start

The first config runs two models in one `llama-server` from [llama.cpp](https://github.com/ggml-org/llama.cpp), which must
be on your `PATH`.

1. Write the paths of two GGUF files into `~/.config/inferry/llama-models.ini`.
2. Check the config, then start:

   ```bash
   inferry --check && inferry
   ```

3. Open the dashboard at http://127.0.0.1:9000/ and ask a model something:

   ```bash
   curl http://127.0.0.1:9000/v1/chat/completions -H 'Content-Type: application/json' -d '{"model": "small", "messages": [{"role": "user", "content": "Hello"}]}'
   ```

4. To keep Inferry running in the background: `inferry service install`

Now point your programs at `http://127.0.0.1:9000/v1`. For coding tools, **Connect a client** in the dashboard writes the
settings.

## Engines

| `type` | Loading and unloading | Tested |
|---|---|---|
| `llamacpp` | `llama-server` in router mode: `/models/load`, `/models/unload` | on a GPU, build 10715 |
| `strata` | [Strata](https://github.com/Niko1221/Strata): `/load`, `/unload` | on a GPU, 0.1.78 and 0.1.96 |
| `faster-whisper` | a server of your own around the library: `/load`, `/unload` | on a GPU, Whisper Large v3 |
| `whispercpp` | its process is started and stopped | on the CPU, whisper-server 1.9.6 |
| `ollama` | `keep_alive` | on the CPU |
| `openai` | its process is started and stopped | on the CPU, a plain `llama-server` |

Settings for each one: [docs/ENGINES.md](https://github.com/Lord-Smaug/Inferry/blob/HEAD/docs/ENGINES.md).

## Documentation

| | |
|---|---|
| [Install](https://github.com/Lord-Smaug/Inferry/blob/HEAD/docs/INSTALL.md) | installing, updating, removing, running as a service |
| [Configuration](https://github.com/Lord-Smaug/Inferry/blob/HEAD/docs/CONFIGURATION.md) | `config.yaml`, models, keys, opening Inferry to the network |
| [Engines](https://github.com/Lord-Smaug/Inferry/blob/HEAD/docs/ENGINES.md) | how to set up llama.cpp, Strata, Whisper, Ollama and others |
| [Connecting programs](https://github.com/Lord-Smaug/Inferry/blob/HEAD/docs/CLIENTS.md) | coding tools, examples in Python, what the errors mean |
| [API](https://github.com/Lord-Smaug/Inferry/blob/HEAD/docs/API.md) | every address Inferry answers |
| [How it works](https://github.com/Lord-Smaug/Inferry/blob/HEAD/docs/HOW_IT_WORKS.md) | when models change and why, and how the code is laid out |
| [Security](https://github.com/Lord-Smaug/Inferry/blob/HEAD/docs/SECURITY.md) | what is protected and what is not |
| [Troubleshooting](https://github.com/Lord-Smaug/Inferry/blob/HEAD/docs/TROUBLESHOOTING.md) | what to do when something does not work |

## Development

This repository is a published copy, so pull requests are not accepted. The license lets you change and share your own. How
to run the tests is in [docs/HOW_IT_WORKS.md](https://github.com/Lord-Smaug/Inferry/blob/HEAD/docs/HOW_IT_WORKS.md#tests).

## License

[MIT](https://github.com/Lord-Smaug/Inferry/blob/HEAD/LICENSE)
