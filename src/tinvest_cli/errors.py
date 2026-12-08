from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .models import Instrument


class CliError(Exception):
    """Error that is shown to the user as-is, optionally with a hint."""

    def __init__(self, message: str, *, hint: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.hint = hint


class ConfigError(CliError):
    """Token or configuration could not be resolved."""


class ApiError(CliError):
    """The API answered with an error, or the request could not be delivered."""

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        code: str | None = None,
        hint: str | None = None,
        method: str | None = None,
    ) -> None:
        super().__init__(message, hint=hint)
        self.status = status
        self.code = code
        self.method = method


class InstrumentNotFound(CliError):
    def __init__(self, query: str) -> None:
        super().__init__(f"Инструмент «{query}» не найден", hint="Поиск по тикеру, названию или ISIN: ti find <запрос>")


class AmbiguousInstrument(CliError):
    def __init__(self, query: str, candidates: list[Instrument]) -> None:
        self.candidates = candidates
        shown = ", ".join(f"{i.ticker}_{i.class_code}" for i in candidates[:6])
        super().__init__(
            f"Запрос «{query}» подходит к нескольким инструментам ({len(candidates)})",
            hint=f"Уточните, добавив код класса: {shown}",
        )
