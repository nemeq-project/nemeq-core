"""Ошибки Subur browser worker (G22-R2, #390).

Код машиночитаем: вызывающий (tool/UI) различает `forbidden_origin`,
`ssrf_denied`, `captcha_required`, `read_only` и т. п. Текст detail не
содержит query/пути, чтобы не утекать в журналы и ответы.
"""

from __future__ import annotations


class BrowserError(Exception):
    def __init__(self, code: str, detail: str = "", *, http_status: int = 403) -> None:
        super().__init__(detail or code)
        self.code = code
        self.detail = detail
        self.http_status = http_status

    def __str__(self) -> str:
        return self.detail or self.code
