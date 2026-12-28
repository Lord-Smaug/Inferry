# How it works

## When models change

The rules, strongest first:

1. A running request is never interrupted for another model.
2. A freshly loaded model first serves the batch it was loaded for. Only a model with a higher priority or
   `max_residency_s` cuts that short.
3. After loading, a model stays for at least `min_residency_s`.
4. When another model is wanted, the current one takes its own new requests for `grace_s` more, or gives way after
   `linger_s` without work. A waiting model with a lower priority waits for an idle moment, but no longer than
   `max_queue_wait_s`.
5. If nobody waits, the model is unloaded after `idle_unload_s` without requests.

The dashboard names the rule in force and the time left.

By default a second model waits up to a minute after the first one was loaded, because of `min_residency_s`. Lower it if
your models load fast.

## When an engine hangs

Nothing loads next to an engine that may still hold VRAM. If it stays silent or refuses to unload for `stuck_timeout_s`
(5 minutes), the waiting requests get a 503 `gpu_stuck` with the reason instead of waiting forever. With
`stop_service_if_unload_fails: true` Inferry then stops the engine, if it started it itself, and that frees the GPU. A
server that cannot answer health checks while it works needs a longer `stuck_timeout_s`.

## The code

A plain Python package without a build step, with three dependencies: aiohttp, PyYAML and nvidia-ml-py.

| File in `inferry/` | |
|---|---|
| `scheduler.py` | decides which model gets the GPU and when; pure logic without a network or a clock of its own |
| `runtime.py` | carries the decisions out: loads, unloads, watches the engines, takes over a new config |
| `engines.py`, `services.py` | how each engine loads and unloads; starting and stopping its process |
| `api.py`, `access.py`, `forms.py` | the HTTP side: requests on their way, the dashboard's data, keys and who may come in |
| `config.py` | `config.yaml` into checked values |
| `clients.py` | settings for coding tools |
| `store.py`, `usage.py`, `hardware.py` | the history, token counts, GPU and memory readings |
| `install.py`, `templates/` | `inferry init` and `inferry service` |
| `web/` | the dashboard: plain HTML, CSS and JavaScript |

## Tests

```bash
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]' && bash tests/run.sh
```

They need no GPU and no models: the whole gateway runs against fake engines. `tools/release.sh` runs them too and then
builds the files of a release.
