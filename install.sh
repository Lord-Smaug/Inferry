#!/bin/sh
# Installs Inferry for the user who runs it. No root, nothing outside your home folder.
#
#   from a release:   curl -fsSL https://github.com/Lord-Smaug/Inferry/releases/latest/download/install.sh | sh
#   from a checkout:  sh install.sh
#
# Running it again updates Inferry. Your config, keys and history are never touched.
#
#   --service      also start Inferry in the background, as a systemd service of yours
#   --uninstall    remove the program and the service; the config and the history stay
#   --help         this text
#
# With options after a pipe:  curl ... | sh -s -- --service
#
# What goes where:
#   ~/.local/share/inferry/versions/<version>-<time>   the program with its Python packages; the last two are kept
#   ~/.local/share/inferry/current                     a link to the one in use
#   ~/.local/bin/inferry                               the command
#   ~/.config/inferry                                  config.yaml, llama-models.ini, keys.env, and the history in var
#
# Settings: INFERRY_DATA_DIR, INFERRY_BIN_DIR, INFERRY_PYTHON (a Python 3.12 or newer),
# INFERRY_RELEASE_URL (another folder with the files of this release).
set -eu

# Filled in when a release is made, see tools/release.sh. In a checkout they stay as they are.
REPO='@REPO@'
VERSION='@VERSION@'
WHEEL_SHA256='@WHEEL_SHA256@'
CONSTRAINTS_SHA256='@CONSTRAINTS_SHA256@'

DATA_DIR=${INFERRY_DATA_DIR:-${XDG_DATA_HOME:-$HOME/.local/share}/inferry}
BIN_DIR=${INFERRY_BIN_DIR:-$HOME/.local/bin}
CONFIG_DIR=${XDG_CONFIG_HOME:-$HOME/.config}/inferry
LINK=$BIN_DIR/inferry

say() { printf '%s\n' "$*"; }
die() { printf 'inferry installer: %s\n' "$*" >&2; exit 1; }

usage() {
  cat <<'EOF'
Usage: install.sh [--service] [--uninstall] [--help]

  --service      also start Inferry in the background, as a systemd service of yours
  --uninstall    remove the program and the service; the config and the history stay

Running it again updates Inferry. Your config, keys and history are never touched.
EOF
}

# The command is ours only if it is a link into our own folder.
ours() { [ -L "$LINK" ] && [ "$(readlink "$LINK")" = "$DATA_DIR/current/bin/inferry" ]; }

service_unit() { [ -f "${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/inferry.service" ]; }

find_python() {
  python='' no_venv=''
  for p in ${INFERRY_PYTHON:+"$INFERRY_PYTHON"} python3 python3.14 python3.13 python3.12; do
    command -v "$p" >/dev/null 2>&1 || continue
    "$p" -c 'import sys; sys.exit(sys.version_info < (3, 12))' 2>/dev/null || continue
    if "$p" -c 'import ensurepip, venv' 2>/dev/null; then python=$p; return; fi
    no_venv=${no_venv:-$p}
  done
}

make_venv() {
  if [ -n "$python" ]; then
    "$python" -m venv "$1"
  else                                   # uv brings its own Python
    uv venv --quiet --seed --python 3.12 "$1"
  fi
}

fetch() {
  if command -v curl >/dev/null 2>&1; then
    curl -fsSL --connect-timeout 15 --speed-limit 1 --speed-time 60 --retry 2 -o "$2" "$1"
  elif command -v wget >/dev/null 2>&1; then
    wget -q -T 60 -O "$2" "$1"
  else
    die "neither curl nor wget is installed"
  fi || die "cannot download $1"
}

check_sum() {
  [ "$(sha256sum "$1" | cut -d' ' -f1)" = "$2" ] || die "the checksum of ${1##*/} is wrong; nothing was installed"
}

uninstall() {
  if ours; then
    if service_unit; then "$LINK" service remove; fi
    rm -f "$LINK"
  elif service_unit; then
    die "$LINK is not from this installer, but there is a service; remove it first: inferry service remove"
  fi
  rm -rf "$DATA_DIR/versions" "$DATA_DIR/current"
  rmdir "$DATA_DIR" 2>/dev/null || true
  say "Inferry is removed."
  if [ -d "$CONFIG_DIR" ]; then say "Your config, keys and history are still in $CONFIG_DIR"; fi
}

# Everything runs from this function, called on the last line: a download cut short installs nothing.
main() {
  service='' remove=''
  for arg in "$@"; do
    case $arg in
      --service) service=1 ;;
      --uninstall) remove=1 ;;
      --help|-h) usage; exit ;;
      *) usage >&2; exit 2 ;;
    esac
  done
  case $DATA_DIR$BIN_DIR in *"
"*) die "a folder name with a line break is not supported" ;; esac
  case $DATA_DIR in /*) ;; *) die "INFERRY_DATA_DIR must be an absolute path" ;; esac
  if [ -n "$remove" ]; then uninstall; exit; fi

  # ---- before anything is changed
  [ "$(uname -s)" = Linux ] || die "Inferry runs on Linux only"
  if [ -e "$LINK" ] || [ -L "$LINK" ]; then
    ours || die "$LINK exists and is not from this installer. Move it away, or set INFERRY_BIN_DIR."
  fi
  find_python
  if [ -z "$python" ] && ! command -v uv >/dev/null 2>&1; then
    [ -z "$no_venv" ] || die "$no_venv cannot make virtual environments. On Debian and Ubuntu: sudo apt install python3-venv"
    die "Python 3.12 or newer is needed. Install it, or install uv (https://docs.astral.sh/uv/), which brings its own."
  fi

  tmp=$(mktemp -d)
  new=''
  trap 'rm -rf "$tmp" ${new:+"$new"}' EXIT
  trap 'exit 1' HUP INT PIPE TERM

  # ---- the package: of this release, or of the checkout this script lies in
  case $REPO in
    @*)
      here=$(cd "$(dirname "$0")" && pwd)
      if [ ! -f "$here/install.sh" ] || [ ! -f "$here/inferry/__init__.py" ]; then
        die "this copy belongs to a checkout of the repository. Run it there, or take install.sh from a release."
      fi
      VERSION=$(sed -n 's/^__version__ = "\(.*\)"$/\1/p' "$here/inferry/__init__.py")
      mkdir "$tmp/source"                # a copy: the build leaves files behind
      cp -R "$here/inferry" "$here/pyproject.toml" "$here/README.md" "$here/LICENSE" "$tmp/source/"
      package=$tmp/source constraints=''
      ;;
    *)
      url=${INFERRY_RELEASE_URL:-https://github.com/$REPO/releases/download/v$VERSION}
      package=$tmp/inferry-$VERSION-py3-none-any.whl constraints=$tmp/constraints.txt
      say "Downloading Inferry $VERSION from $url"
      fetch "$url/${package##*/}" "$package"
      fetch "$url/constraints.txt" "$constraints"
      check_sum "$package" "$WHEEL_SHA256"
      check_sum "$constraints" "$CONSTRAINTS_SHA256"
      ;;
  esac

  # ---- a new folder beside the old one: whatever fails here, the installed version stays as it was
  say "Installing Inferry $VERSION"
  mkdir -p "$DATA_DIR/versions" "$BIN_DIR"
  new=$DATA_DIR/versions/$VERSION-$(date +%Y%m%d%H%M%S)
  make_venv "$new"
  "$new/bin/python" -m pip install --quiet --disable-pip-version-check --no-input \
    ${constraints:+-c "$constraints"} "$package" || die "the packages could not be installed; nothing was changed"
  "$new/bin/inferry" --version >/dev/null || die "the new version does not start; nothing was changed"

  # ---- switch over
  before=$(readlink "$DATA_DIR/current" || true)
  ln -sfn "$new" "$DATA_DIR/.current.new"
  mv -fT "$DATA_DIR/.current.new" "$DATA_DIR/current"
  installed=$new new=''
  ln -sfn "$DATA_DIR/current/bin/inferry" "$LINK"

  # The one before stays: a running server still reads its files.
  for old in "$DATA_DIR/versions"/*; do
    [ "$old" = "$installed" ] || [ "$old" = "$before" ] || rm -rf "$old"
  done

  "$LINK" init
  say ""
  say "Inferry $VERSION is installed: $LINK"
  case :$PATH: in
    *":$BIN_DIR:"*) ;;
    *) say "$BIN_DIR is not in your PATH. Add it, or call the command by its full name." ;;
  esac
  if [ -n "$service" ]; then
    "$LINK" --config "$CONFIG_DIR/config.yaml" service install
  elif service_unit; then
    say "The service still runs the version before. When it suits you: systemctl --user restart inferry"
  else
    say "1. Name your models in $CONFIG_DIR/llama-models.ini and config.yaml"
    say "2. Check:             inferry --check"
    say "3. Run:               inferry"
    say "   or in background:  inferry service install"
  fi
}

main "$@"
