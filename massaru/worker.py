"""Minimal epishu worker (nemeq-core#105).

``python -m massaru.worker <epishu-id>`` — процесс, который живёт до сигнала.
Это минимальный runtime для контракта ``run``/``stop``/``wait_down``:
рабочий цикл, SIGTERM/SIGINT — чистый выход 0. Сессия/модель подключаются
позже (T3.x); здесь важно только то, что процесс наблюдаем в cgroup и
корректно умирает по сигналу.
"""

from __future__ import annotations

import signal
import sys
import time

_STOP = False


def _handle(_signum, _frame) -> None:
    global _STOP
    _STOP = True


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1 or not args[0]:
        print("usage: python -m massaru.worker <epishu-id>", file=sys.stderr)
        return 2

    for name in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(name, _handle)
        except ValueError:
            # Не главный поток — обработчики не ставим; цикл всё равно
            # остановится внешним SIGKILL на стенде.
            pass

    while not _STOP:
        time.sleep(0.05)
    return 0


if __name__ == "__main__":
    sys.exit(main())
