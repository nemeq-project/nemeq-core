# T8.1/T3.2 stand + T10 — стенд

Владелец: Гоблин (исполнение), Верста/Умману (T10).
- T8.1: на `c-nemeq` `deploy.sh --check` и `--deploy`; юниты `nemeq-proto-*` active; MCP control/data UDS и Idu UDS с правами/группой; alpha/beta не тронуты; `deploy.sh --check` манифест.
- T3.2: real smoke start/stop/kill -9/wait_down с уникальным test-prefix; `cgroup.procs` пуст; без wildcard-очистки.
- T10: `nemeq-proto-idu.service` active; Golem→Idu→Xray e2e; grant без/с поддельным/просроченным; F17.
Критерии: логи команд/exit codes; UDS `stat`; units; e2e ответ; артефакты в `/root/status_goblin.md`.
