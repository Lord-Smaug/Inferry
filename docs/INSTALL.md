# Install

You need Linux with Python 3.12 or newer, and at least one [engine](ENGINES.md): Inferry does not run models itself. An NVIDIA
card is needed for the GPU readings only. Without one Inferry works, but shows no VRAM and cannot wait for free VRAM.

## With the installer

As your own user, without root:

```bash
curl -fsSL https://github.com/Lord-Smaug/Inferry/releases/latest/download/install.sh | sh
```

It checks the download against its checksum, puts Inferry into a folder of its own with its Python packages, and writes a
first config. If your system has no Python 3.12, install [uv](https://docs.astral.sh/uv/) first: the installer then lets it
bring one.

From a checkout of the repository the same script installs that checkout:

```bash
sh install.sh
```

| Option | |
|---|---|
| `--service` | also start Inferry in the background, see below |
| `--uninstall` | remove the program and the service |

After a pipe, options are written like this: `curl … | sh -s -- --service`

## What goes where

| Folder | |
|---|---|
| `~/.config/inferry` | yours: `config.yaml`, `llama-models.ini`, `keys.env`, and the history in `var` |
| `~/.local/bin/inferry` | the command |
| `~/.local/share/inferry` | the program: the version in use and the one before |

`XDG_CONFIG_HOME` and `XDG_DATA_HOME` are respected. `INFERRY_DATA_DIR` and `INFERRY_BIN_DIR` choose other folders for the
program and the command, `INFERRY_PYTHON` another Python.

## Update

Run the installer again. Your config, keys and history stay as they are, and if something fails, so does the installed
version. A service goes on with the version before until you restart it:

```bash
systemctl --user restart inferry
```

## Run in the background

```bash
inferry service install
```

This writes a systemd service of your user and starts it. Run it again after a change of your `PATH`, because the engines are
looked up there.

| | |
|---|---|
| State | `systemctl --user status inferry` |
| Log | `journalctl --user -u inferry` |
| Take over a changed config | `systemctl --user reload inferry` |
| Start at boot, before you log in | `loginctl enable-linger` |
| Remove the service | `inferry service remove` |

For a service of the whole machine, adapt [examples/inferry.service](../examples/inferry.service).

## Remove

```bash
curl -fsSL https://github.com/Lord-Smaug/Inferry/releases/latest/download/install.sh | sh -s -- --uninstall
```

`~/.config/inferry` stays. Delete it yourself if you do not need it any more.
