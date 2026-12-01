"""Метрики gateway в формате Prometheus.

Правила (MET-02/03):
  * без ПД и промптов;
  * лейблы — только provider/model/kind/status/reason, без session_id/request_id;
  * `_total` только у счётчиков; единицы в имени (`_seconds`);
  * гистограмма — `_bucket`, `_sum`, `_count`.
"""

from __future__ import annotations

import threading

PREFIX = "nq_idu_"
BUCKETS = (0.1, 0.5, 1.0, 2.0, 5.0, 10.0, 30.0, 60.0, 120.0, 300.0)


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _labels(pairs: dict[str, str]) -> str:
    if not pairs:
        return ""
    body = ",".join(f'{k}="{_escape(str(v))}"' for k, v in sorted(pairs.items()))
    return "{" + body + "}"


class Metrics:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counters: dict[tuple[str, tuple], float] = {}
        self._gauges: dict[tuple[str, tuple], float] = {}
        self._hist: dict[tuple[str, tuple], tuple[list[int], float, int]] = {}

    def inc(self, name: str, labels: dict[str, str] | None = None, value: float = 1.0) -> None:
        key = (name, tuple(sorted((labels or {}).items())))
        with self._lock:
            self._counters[key] = self._counters.get(key, 0.0) + value

    def gauge(self, name: str, value: float, labels: dict[str, str] | None = None) -> None:
        key = (name, tuple(sorted((labels or {}).items())))
        with self._lock:
            self._gauges[key] = value

    def observe(self, name: str, value: float, labels: dict[str, str] | None = None) -> None:
        key = (name, tuple(sorted((labels or {}).items())))
        with self._lock:
            counts, total, count = self._hist.get(key, ([0] * len(BUCKETS), 0.0, 0))
            counts = list(counts)
            for i, bound in enumerate(BUCKETS):
                if value <= bound:
                    counts[i] += 1
            self._hist[key] = (counts, total + value, count + 1)

    def render(self) -> str:
        with self._lock:
            counters = dict(self._counters)
            gauges = dict(self._gauges)
            hist = {k: (list(v[0]), v[1], v[2]) for k, v in self._hist.items()}

        lines: list[str] = []

        for (name, labels), value in sorted(counters.items()):
            metric = name if name.endswith("_total") else name + "_total"
            lines.append(f"# TYPE {metric} counter")
            lines.append(f"{metric}{_labels(dict(labels))} {value:g}")

        for (name, labels), value in sorted(gauges.items()):
            lines.append(f"# TYPE {name} gauge")
            lines.append(f"{name}{_labels(dict(labels))} {value:g}")

        for (name, labels), (counts, total, count) in sorted(hist.items()):
            lines.append(f"# TYPE {name} histogram")
            for bound, c in zip(BUCKETS, counts):
                lab = dict(labels)
                lab["le"] = f"{bound:g}"
                lines.append(f"{name}_bucket{_labels(lab)} {c}")
            lab = dict(labels)
            lab["le"] = "+Inf"
            lines.append(f"{name}_bucket{_labels(lab)} {count}")
            lines.append(f"{name}_sum{_labels(dict(labels))} {total:g}")
            lines.append(f"{name}_count{_labels(dict(labels))} {count}")

        return "\n".join(lines) + ("\n" if lines else "")
