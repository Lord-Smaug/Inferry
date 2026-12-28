# Troubleshooting

The reason is almost always in **Events** on the dashboard, and in the log: `journalctl --user -u inferry`, or the terminal
Inferry runs in.

## It does not start

| Message | |
|---|---|
| `there is no config at …` | make one with `inferry init` |
| `unknown keys: …` | a typo in `config.yaml`, or an option in the wrong place; compare [config.full.yaml](../examples/config.full.yaml) |
| `cannot listen on …` | another program has the port, perhaps a second Inferry; change `server.port` |
| `no key found for …` | `config.yaml` names a key that is neither in `keys.env` nor in the environment |
| `the service is installed but does not run` | `journalctl --user -u inferry` says why |

## A model does not load

| Message | |
|---|---|
| `the program … is not found` | the engine is not on the `PATH`. Write its full path into `command`, or run `inferry service install` again after you have changed the `PATH` |
| `llama-server could not load the model` | see `~/.config/inferry/var/llama-server.log`; often a wrong path or too little memory |
| `llama-server does not list a model named …` | the `id` or `upstream` is not a section in `llama-models.ini`; after a change there restart Inferry |
| `the server at … is not running` | Inferry does not start this engine, so start it yourself or give it a `service` |
| `… MiB of VRAM free, … needed` | another program holds VRAM; Inferry waits for it. See `min_free_vram_mib` |
| `the engine does not accept the key` | the key in `api_key_env` is not the engine's |

After three failures the waiting requests get a 503 `model_load_failed`.

## Requests wait for a long time

The dashboard names the reason and the time left. Common ones:

- **Two programs take turns with different models.** Every change costs a load. Give both the same model, or group the requests.
- **The GPU is paused.** The button says **Resume**. The pause survives a restart.
- **`gpu_stuck`.** An engine does not release the GPU, so nothing else may load. Restart that engine. How Inferry deals with it:
  [When an engine hangs](HOW_IT_WORKS.md#when-an-engine-hangs).

## A program gives up too early

It has a timeout of its own. The first answer includes loading a model, so set 15 minutes or more. The settings from
**Connect a client** have that already.

## The dashboard asks for a key, or programs get a 401

The key is missing or wrong; it is in `keys.env`. After ten different wrong keys the address is shut out for ten minutes with a
429, see [Guessing keys](SECURITY.md#guessing-keys).
