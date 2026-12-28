# Engines

| `type` | Loading and unloading | Tested |
|---|---|---|
| `llamacpp` | `llama-server` in router mode: `/models/load`, `/models/unload` | on a GPU, build 10715 |
| `strata` | [Strata](https://github.com/Niko1221/Strata): `/load`, `/unload` | on a GPU, 0.1.78 and 0.1.96 |
| `faster-whisper` | a server of your own around the library: `/load`, `/unload` | on a GPU, Whisper Large v3 |
| `whispercpp` | its process is started and stopped | on the CPU, whisper-server 1.9.6 |
| `ollama` | `keep_alive` | on the CPU |
| `openai` | its process is started and stopped | on the CPU, a plain `llama-server` |

Send programs to Inferry only. A request sent straight to an engine may load a model behind the scheduler's back. Inferry
notices and clears it, but the two can still collide.

An engine either runs on its own, or Inferry starts and stops it as a process:

```yaml
    service:
      type: process
      command: [llama-server, --port, "8090"]
```

## llama.cpp

One `llama-server` in router mode holds many models. Their files and options are in `llama-models.ini`; a section name there
is the model's `id` or `upstream` in `config.yaml`.

```yaml
backends:
  llamacpp:
    type: llamacpp
    url: http://127.0.0.1:8090
    service:
      type: process
      command: [llama-server, --models-preset, llama-models.ini, --no-models-autoload,
                --host, 127.0.0.1, --port, "8090"]
      log: var/llama-server.log
models:
  - {id: small, backend: llamacpp}
  - {id: large, backend: llamacpp}
```

`--no-models-autoload` matters: without it `llama-server` loads models by itself.

## Strata

One server holds one model. A second model needs a second server with its own port, and a backend of its own.

```yaml
backends:
  strata:
    type: strata
    url: http://127.0.0.1:8081
models:
  - {id: big-model, backend: strata, min_residency_s: 300}
```

## faster-whisper

faster-whisper is a library without a server, and Inferry does not bring one. The `faster-whisper` type expects a server
that answers:

- `GET /health`: `{"loaded": true, "busy": false}`; while it works, optionally `audio_total` and `audio_done` in seconds.
- `POST /load`: returns 200 once the model is ready.
- `POST /unload`: returns 200 once the VRAM is free, or 409 while a request runs.
- `POST /v1/audio/transcriptions` and `/v1/audio/translations`, as in the OpenAI API.

## whisper.cpp

`whisper-server` cannot unload a model, so its process is started and stopped instead. It must run with
`--inference-path /v1/audio/transcriptions`. Inferry changes its default language from English to automatic detection.
It does not stream.

```yaml
backends:
  whispercpp:
    type: whispercpp
    url: http://127.0.0.1:8092
    service:
      type: process
      command: [whisper-server, -m, /path/to/ggml-large-v3.bin, --host, 127.0.0.1, --port, "8092",
                --inference-path, /v1/audio/transcriptions, --convert]
```

`--convert` needs ffmpeg and lets it take webm, m4a and the like.

## Ollama

```yaml
backends:
  ollama: {type: ollama, url: "http://127.0.0.1:11434"}
models:
  - {id: embeddings, backend: ollama, upstream: nomic-embed-text, gpu: false, max_concurrent: 4}
```

A model with `gpu: false` runs on the CPU. It is served beside the GPU model and never waits for the GPU.

## Any other OpenAI-compatible server

It holds one model, and Inferry starts and stops its process. `health_path` must answer below 400 once the model is ready.

```yaml
backends:
  other:
    type: openai
    url: http://127.0.0.1:8100
    health_path: /health
    service: {type: process, command: [/path/to/server, --port, "8100"]}
```
