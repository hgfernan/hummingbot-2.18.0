#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
File: scripts/async_csv.py
Created: 2026-12-13 00:26:09
Purpose: A class to store CSV records asynchronolously

@author: @hgfernan
"""

# import os  # path
import csv  # class DictWriter
import asyncio

from pathlib import Path
from typing import Any, Dict, List, Union

from hummingbot.core.utils.async_utils import safe_ensure_future

CsvRow = Dict[str, Any]


class AsyncCsv:
    """
    Asynchronous writing of the lines of a CSV file
    """

    def __init__(self, file_path: Union[str, Path], fieldnames=List[str]):
        self.csv_path = Path(file_path)
        self.csv_path.parent.mkdir(parents=True, exist_ok=True)

        self._line_count = 0
        self._file_lock = asyncio.Lock()
        self._fieldnames = fieldnames

        # Write header once if the file does not exist
        if not self.csv_path.exists():
            with self.csv_path.open(mode="w", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(f, fieldnames=self._fieldnames)
                writer.writeheader()

    @property
    def line_count(self) -> int:
        """
        Number of CSV lines written
        """
        return self._line_count

    def record_line(self, row: CsvRow):
        """
        Schedule the background write without blocking on_tick()
        """
        safe_ensure_future(self._append_row_async(row))

    async def _append_row_async(self, row: CsvRow):
        # Lock ensures ticks write in order if disk I/O ever lags
        async with self._file_lock:
            await asyncio.to_thread(self._write_row_sync, row)

    def _write_row_sync(self, row: CsvRow):
        with self.csv_path.open(mode="a", newline="", encoding="utf-8") as f:
            csv.DictWriter(f=f, fieldnames=self._fieldnames).writerow(row)
            self._line_count += 1
