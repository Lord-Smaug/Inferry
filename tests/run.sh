#!/usr/bin/env bash
# The whole suite, in independent parts side by side. Exit code 1 if any part fails.
cd "$(dirname "$0")/.." || exit 1
py=.venv/bin/python
mapfile -t ids < <($py -m pytest --collect-only -q tests/test_gateway.py | grep '::')
parts=4; pids=(); out=$(mktemp -d); trap 'rm -rf "$out"' EXIT
$py -m pytest -q -p no:cacheprovider tests/test_scheduler.py >"$out/s" 2>&1 & pids+=($!)
$py -m pytest -q -p no:cacheprovider tests/test_install.py >"$out/u" 2>&1 & pids+=($!)
$py -m pytest -q -p no:cacheprovider tests/test_process.py >"$out/x" 2>&1 & pids+=($!)
for ((p = 0; p < parts; p++)); do
  mine=(); for ((i = p; i < ${#ids[@]}; i += parts)); do mine+=("${ids[i]}"); done
  $py -m pytest -q -p no:cacheprovider --durations=2 "${mine[@]}" >"$out/$p" 2>&1 & pids+=($!)
done
bad=0; for p in "${pids[@]}"; do wait "$p" || bad=1; done
cat "$out"/*; exit $bad
