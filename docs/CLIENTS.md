# Connecting programs

- **Address:** `http://127.0.0.1:9000/v1`, or the address your administrator gave you.
- **Key:** the one you were given. If Inferry runs without keys, write any text where a program insists on one.
- **Model:** name it in the `model` field. Inferry loads it; there is nothing to start. `GET /v1/models` lists the names.

## Coding tools

**Connect a client** in the dashboard writes the settings for OpenCode, Claude Code, Codex, Qwen Code, Pi and Zed: choose
the models and the default one, then copy the text or download the file. The window also says where the file goes. The key
is left out, and its place is marked. For tools without a settings file, **Other** lists the address and the model names.

The address in the settings is the one the dashboard is open at. For a tool on another computer, open the dashboard by
the server's network address first. The limits come from `context` and `max_output` of each model in `config.yaml`.

The same without a browser: `GET /api/connect` lists the tools and models, and
`GET /api/connect/opencode?models=small,large&default=small` returns the settings.

## Python

```python
import base64
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:9000/v1", api_key="local", timeout=900)

def b64(path):
    return base64.b64encode(open(path, "rb").read()).decode()

# Text
r = client.chat.completions.create(
    model="gemma-4-12b",
    messages=[{"role": "user", "content": "Explain TCP in three sentences"}],
)
print(r.choices[0].message.content)

# A picture, for a model that takes images
r = client.chat.completions.create(
    model="gemma-4-12b",
    messages=[{"role": "user", "content": [
        {"type": "image_url", "image_url": {"url": "data:image/png;base64," + b64("photo.png")}},
        {"type": "text", "text": "What is in this picture?"},
    ]}],
)
print(r.choices[0].message.content)

# Speech to text; response_format="srt" or "vtt" gives subtitles
with open("meeting.mp3", "rb") as f:
    r = client.audio.transcriptions.create(model="whisper-large-v3", file=f)
print(r.text)
```

## Good to know

- **The first answer may take a while.** One model fits on the GPU, the other requests wait. Set a timeout of 15 minutes
  or more; for a chat, `stream=True` is nicer.
- **Do not alternate between models without need.** Every switch takes time, so group the requests to one model.
- **Do not set `max_tokens` too low.** Many models think first. With a small limit `content` comes back empty and the
  thinking is in `reasoning_content`.

## Errors

| Error | Meaning |
|---|---|
| `401 invalid_api_key` | the key is missing or wrong |
| `404 model_not_found` | no such model; the message lists the names |
| `400 wrong_model` | the model does not fit the request, for example Whisper in a chat |
| `429 too_many_wrong_keys` | different wrong keys came from your address; wait a few minutes |
| `429 queue_full` | too many requests are waiting; try later |
| `502 engine_denied` | Inferry's own key for the engine is wrong, not yours; tell the administrator |
| `502 engine_disconnected` | the model broke off its answer; repeat the request |
| `503 model_load_failed` | the model failed to load three times; tell the administrator |
| `503 gpu_stuck` | an engine does not release the GPU; tell the administrator |
| `503 shutting_down` | Inferry is restarting; repeat the request in a few seconds |

After a long wait an error may come inside an answer with the status 200, so check for an `error` field too.
