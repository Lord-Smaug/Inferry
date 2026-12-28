# API

## Models

| Address | |
|---|---|
| `POST /v1/chat/completions` | chat |
| `POST /v1/completions`, `/v1/responses`, `/v1/embeddings`, `/v1/rerank` | the others of the OpenAI family |
| `POST /v1/messages`, `/v1/messages/count_tokens` | Anthropic's format |
| `POST /v1/audio/transcriptions`, `/v1/audio/translations` | `multipart/form-data` with a `file` |
| `GET /v1/models`, `/v1/models/<id>` | all models, loaded or not |

The body goes to the engine as it is, only `model` is replaced. What works depends on the engine. `extra_paths` in
`config.yaml` adds other `POST /v1/…` addresses.

**While a request waits.** A stream gets its 200 after a second and an SSE comment every 15 seconds. An answer without a
stream gets its 200 and blanks before the JSON after 15 seconds (`json_keepalive`), so an engine error after a long wait
comes inside the body and not as an HTTP status.

The errors are listed in [Connecting programs](CLIENTS.md#errors).

## State and control

| Address | |
|---|---|
| `GET /health` | whether Inferry runs, its version, the model in memory; needs no key |
| `GET /metrics` | numbers for Prometheus |
| `GET /api/state` | everything the dashboard shows |
| `POST /api/pause`, `/api/resume` | free the GPU and keep requests waiting; go on |
| `POST /api/models/<id>/load`, `/unload` | load or unload a model now |
| `POST /api/requests/<id>/cancel` | cancel a waiting or running request |
| `GET /api/connect`, `/api/connect/<tool>` | settings for [coding tools](CLIENTS.md#coding-tools) |

A `POST` here needs `Content-Type: application/json`. Everything under `/api` may still change between versions.

```bash
curl -X POST -H 'Content-Type: application/json' http://127.0.0.1:9000/api/pause
```
