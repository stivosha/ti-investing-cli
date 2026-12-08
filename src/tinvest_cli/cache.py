from __future__ import annotations

import json
import os
import time
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

from .models import Instrument

_FORMAT = 3  # 3: cards carry the colour of their icon; 2: the "for qualified investors" flag


class InstrumentCache:
    """On-disk cache of static instrument facts (ticker, name, currency).

    It turns the one-request-per-position portfolio view into a single request on repeat runs.
    """

    def __init__(self, path: Path | None, ttl_seconds: int = 30 * 86400) -> None:
        self._path = path
        self._ttl = ttl_seconds
        self._items: dict[str, dict] | None = None
        self._dirty = False

    def _load(self) -> dict[str, dict]:
        if self._items is None:
            self._items = {}
            if self._path is not None:
                try:
                    data = json.loads(self._path.read_text(encoding="utf-8"))
                    items = data.get("items")
                    if data.get("format") == _FORMAT and isinstance(items, dict):
                        self._items = items
                except (OSError, ValueError, AttributeError):
                    pass  # a missing or damaged cache is simply rebuilt
        return self._items

    def get(self, key: str) -> Instrument | None:
        entry = self._load().get(key)
        if not isinstance(entry, dict) or not isinstance(entry.get("data"), dict):
            return None
        if time.time() - entry.get("ts", 0) > self._ttl:
            return None
        data = dict(entry["data"])
        if data.get("first_candle"):
            try:
                data["first_candle"] = datetime.fromisoformat(data["first_candle"])
            except (TypeError, ValueError):
                data["first_candle"] = None
        try:
            return Instrument(**data)
        except TypeError:
            return None  # written by another version of the package

    def put(self, instrument: Instrument) -> None:
        data = asdict(instrument)
        if data.get("first_candle") is not None:
            data["first_candle"] = data["first_candle"].isoformat()
        entry = {"ts": time.time(), "data": data}
        # the ticker with its class code is a key too: that is how a user names one board of an instrument. The bare
        # ticker is kept for those that have an underscore of their own (GLDRUB_TOM), which reads as ticker_class
        for key in (instrument.uid, instrument.figi, instrument.full_ticker, instrument.ticker):
            if key:
                self._load()[key] = entry
        self._dirty = True

    def flush(self) -> None:
        if not (self._dirty and self._path is not None):
            return
        self._dirty = False
        tmp = self._path.with_name(self._path.name + ".tmp")
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            payload = {"format": _FORMAT, "items": self._items}
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self._path)
        except OSError:
            pass  # a read-only home must not break the output
