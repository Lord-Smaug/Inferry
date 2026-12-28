#!/bin/sh
# Checks everything and builds the files of a release into dist/:  sh tools/release.sh
# Needs the development packages: .venv/bin/pip install -e '.[dev]'
set -eu
repo=Lord-Smaug/Inferry
cd "$(dirname "$0")/.."
version=$(sed -n 's/^__version__ = "\(.*\)"$/\1/p' inferry/__init__.py)
bin=$PWD/.venv/bin
python=$bin/python

"$bin/ruff" check .
"$bin/shellcheck" install.sh tools/*.sh tests/*.sh
bash tests/run.sh
"$bin/inferry" --config inferry/templates/config.yaml --check
"$bin/inferry" --config examples/config.full.yaml --check

rm -rf dist build
"$python" -m build --outdir dist .
wheel=dist/inferry-$version-py3-none-any.whl

# The versions this release was made with: an installation next year gets the same ones.
venv=$(mktemp -d) try=$(mktemp -d)
trap 'rm -rf "$venv" "$try"' EXIT
"$python" -m venv "$venv"
"$venv/bin/pip" install --quiet --disable-pip-version-check "$wheel"
"$venv/bin/pip" freeze --exclude inferry > dist/constraints.txt

sum() { sha256sum "$1" | cut -d' ' -f1; }
sed -e "s|^REPO='@REPO@'|REPO='$repo'|" -e "s|^VERSION='@VERSION@'|VERSION='$version'|" \
    -e "s|^WHEEL_SHA256='.*|WHEEL_SHA256='$(sum "$wheel")'|" \
    -e "s|^CONSTRAINTS_SHA256='.*|CONSTRAINTS_SHA256='$(sum dist/constraints.txt)'|" install.sh > dist/install.sh
(cd dist && sha256sum -- * > SHA256SUMS)

# The text of the release: how to install it, and its part of the changelog.
{
  # shellcheck disable=SC2016  # these are Markdown's quotes
  printf '```bash\ncurl -fsSL https://github.com/%s/releases/download/v%s/install.sh | sh\n```\n\n' "$repo" "$version"
  awk -v v="$version" '/^## / { on = ($2 == v); next } on' CHANGELOG.md
} > dist/notes.md
[ "$(awk 'NR > 4 && NF' dist/notes.md | wc -l)" -gt 0 ] || { echo "CHANGELOG.md says nothing about $version" >&2; exit 1; }

# The installer of this release, tried out in an empty home folder.
(
  unset XDG_CONFIG_HOME XDG_DATA_HOME INFERRY_CONFIG INFERRY_BIN_DIR INFERRY_DATA_DIR
  export HOME="$try" INFERRY_RELEASE_URL="file://$PWD/dist"
  sh dist/install.sh
  "$HOME/.local/bin/inferry" --config "$HOME/.config/inferry/config.yaml" --check
  sh dist/install.sh --uninstall
) > dist/install.log 2>&1 || { cat dist/install.log >&2; exit 1; }
rm dist/install.log
mkdir -p build
mv dist/notes.md build/notes.md

cat <<EOF

Ready. On GitHub: Releases, Draft a new release, tag v$version.
  attach:  every file in dist/
  text:    build/notes.md
EOF
