# T7 — runtime bridge (Гоблин)

Файлы: `nemeq-harness/src/nemeq_harness/runtime_bridge.py`, `tests/test_runtime_bridge.py`.
Назначение: единственный мост между session-host/worker и control plane; без ключей провайдера, без прямого Idu.

Контракт:
- UDS `/run/nemeq-proto/runtime.sock` (путь из env/config); AF_UNIX SOCK_STREAM; JSON frame с length prefix.
- Методы: `healthz`, `resume(session_id, epoch, generation)`, `turn(session_id, text, step_id, turn_id, request_id)`, `stop(session_id)`.
- Один writer на session; concurrent turn → 409/busy; идемпотентность по `request_id`; graceful SIGTERM.
- turn вызывает `SessionHost`/T5.1b worker; checkpoint/lease — через переданные зависимости, не напрямую.
- Ошибки: typed JSON `{code, message}`; неизвестный метод → 404; malformed frame → 400; после stop → 409.
- Healthz не трогает модель; no provider keys в env.

Критерии/тесты:
- subprocess start bridge на temp UDS, healthz 200, turn через stub, stop, повторный stop.
- malformed/oversized frame; unknown method; concurrent turn; restart без stale socket; SIGTERM cleanup.
- Мутанты: no session serialization, ignore request_id, no SIGTERM cleanup, healthz calls model.
- Stand: owner проверяет UDS права/healthz после деплоя; T4.1/T4.2 не дублировать.
