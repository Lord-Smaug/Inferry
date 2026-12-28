# Configuration

Everything is in `config.yaml`. Inferry takes the first one it finds: `--config FILE`, `$INFERRY_CONFIG`, `config.yaml`
in the current folder, `~/.config/inferry/config.yaml`, `/etc/inferry/config.yaml`. `inferry init` writes a first one
and never replaces a file that is there.

All options with their defaults are in [examples/config.full.yaml](../examples/config.full.yaml). An unknown option is an
error, so check the file after a change:

```bash
inferry --check
```

## The parts

```yaml
default_model: small         # answers when a program names no model

backends:                    # the engines, see ENGINES.md
  llamacpp:
    type: llamacpp
    url: http://127.0.0.1:8090

models:                      # what programs can ask for
  - id: small
    backend: llamacpp
    aliases: [gpt-4o-mini]   # other names for it
    idle_unload_s: null      # any option of `scheduler` can be set for one model
```

- `server`: the address, the keys, how long requests may wait.
- `scheduler`: when models change. The rules are in [How it works](HOW_IT_WORKS.md).
- `backends`: one entry for each engine server.
- `models`: a model's `id` is its name for programs, `upstream` its name in the engine if that is another one.

Paths count from the folder of `config.yaml`.

## Changing it

```bash
systemctl --user reload inferry
```

Without the service, send the process `SIGHUP`. Running requests finish, waiting ones keep their places, and a loaded model
stays in memory unless its own settings changed. A config with a mistake is not used; the reason is in Events on the
dashboard. `host`, `port`, `data_dir`, `max_body_mib` and `gpu_index` need a restart, and so do changes in the files of
an engine that Inferry starts, such as `llama-models.ini`.

On a stop or restart the running requests get up to `drain_timeout_s` (5 minutes) to finish. Those still waiting then
get a 503 with `Retry-After`. The pause survives a restart.

## Keys and the network

By default Inferry listens on this machine only and asks for no key. To open it to the network, set a key first:

1. In `keys.env`, next to `config.yaml`, uncomment `INFERRY_API_KEY` and write your key there. A good one comes from
   `openssl rand -hex 32`.
2. In `config.yaml`:

```yaml
server:
  host: 0.0.0.0
  api_keys: {any: INFERRY_API_KEY}
```

Clients send the key as `Authorization: Bearer …` or `X-Api-Key`, which is what any OpenAI or Anthropic client does with
its `api_key`. It protects `/v1`, the dashboard and `/metrics`; only `/health` and the empty dashboard page stay open. One
key can serve everybody; the dashboard then shows each client's program and address. With a key for each
(`{opencode: KEY_OPENCODE, webui: KEY_WEBUI}`) it shows these names, and a key can be withdrawn from one client alone.
With `admin_key_env` the dashboard and `/metrics` take that key only.

`host: 0.0.0.0` without a key works too, but then anyone on the network can use the models and the dashboard. Inferry says
so in its log and in Events.

## Keys of the engines

If an engine asks for a key, name it in the backend:

```yaml
backends:
  strata:
    type: strata
    url: http://127.0.0.1:8081
    api_key_env: STRATA_KEY
```

Inferry sends it with every request to that engine. Clients never see it, and their own keys never reach the engine. An
engine that Inferry starts itself (`service: {type: process}`) gets its key from Inferry: `LLAMA_API_KEY` for llama.cpp,
`STRATA_API_KEY` for Strata, or the variable in `key_env`. An engine that runs on its own needs
the same key in its own settings: `--api-key-file` for `llama-server`, `api_key` in a Strata profile. Keep engines on
127.0.0.1 in any case.

## Where keys are kept

`config.yaml` holds only the names of keys. A variable in the environment goes before `keys.env`. After a change in
`keys.env` reload Inferry; the change of an engine's key unloads its model.
