"""GPU, RAM and CPU readings for the dashboard and for the free-VRAM check."""

from __future__ import annotations

import os
import time
from collections import deque
from pathlib import Path


class Hardware:
    HISTORY = 300

    def __init__(self, gpu_index: int = 0):
        self.history: deque[dict] = deque(maxlen=self.HISTORY)
        self.static: dict = {"cpu_threads": os.cpu_count()}
        self.error: str | None = None
        self._nv = self._gpu = None
        self._cpu_prev: tuple[int, int] | None = None
        try:
            import pynvml
            pynvml.nvmlInit()
            self._nv, self._gpu = pynvml, pynvml.nvmlDeviceGetHandleByIndex(gpu_index)
            self.static["gpu"] = pynvml.nvmlDeviceGetName(self._gpu)
        except Exception as e:  # noqa: BLE001 - no NVIDIA driver, no such card: the router works without the readings
            self.error = str(e)

    def free_vram_mib(self) -> int | None:
        try:
            return self._nv.nvmlDeviceGetMemoryInfo(self._gpu).free >> 20 if self._gpu else None
        except self._nv.NVMLError:
            return None

    def sample(self) -> dict:
        s: dict = {"t": time.time()}
        if self._gpu:
            nv = self._nv

            def read(fn):
                try:
                    return fn()
                except nv.NVMLError:
                    return None
            mem = read(lambda: nv.nvmlDeviceGetMemoryInfo(self._gpu))
            if mem:
                s["vram_used"], s["vram_total"] = mem.used, mem.total
            s["gpu"] = read(lambda: nv.nvmlDeviceGetUtilizationRates(self._gpu).gpu)
            s["temp"] = read(lambda: nv.nvmlDeviceGetTemperature(self._gpu, nv.NVML_TEMPERATURE_GPU))
            s["power"] = read(lambda: nv.nvmlDeviceGetPowerUsage(self._gpu) / 1000)
            s["power_limit"] = read(lambda: nv.nvmlDeviceGetEnforcedPowerLimit(self._gpu) / 1000)
        try:
            info = dict(line.split(":", 1) for line in Path("/proc/meminfo").read_text().splitlines())
            total, avail = (int(info[k].split()[0]) * 1024 for k in ("MemTotal", "MemAvailable"))
            s["ram_total"], s["ram_used"] = total, total - avail
            ticks = [int(x) for x in Path("/proc/stat").read_text().split("\n", 1)[0].split()[1:9]]
            now = (sum(ticks), ticks[3] + ticks[4])
            if self._cpu_prev and now[0] > self._cpu_prev[0]:
                s["cpu"] = round(100 * (1 - (now[1] - self._cpu_prev[1]) / (now[0] - self._cpu_prev[0])), 1)
            self._cpu_prev = now
        except (OSError, KeyError, ValueError):
            pass
        self.history.append(s)
        return s

    def processes(self) -> list[dict]:
        """Who holds GPU memory, largest first."""
        if not self._gpu:
            return []
        used: dict[int, int] = {}
        for fn in (self._nv.nvmlDeviceGetComputeRunningProcesses, self._nv.nvmlDeviceGetGraphicsRunningProcesses):
            try:
                for p in fn(self._gpu):
                    used[p.pid] = max(used.get(p.pid, 0), p.usedGpuMemory or 0)
            except self._nv.NVMLError:
                pass
        out = []
        for pid, mem in sorted(used.items(), key=lambda x: -x[1]):
            try:
                name = Path(f"/proc/{pid}/comm").read_text().strip()
            except OSError:
                name = "?"
            out.append({"pid": pid, "name": name, "mem": mem})
        return out
