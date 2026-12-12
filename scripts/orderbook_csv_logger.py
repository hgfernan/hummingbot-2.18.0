#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
File: orderbook_csv_logger.py
Created: 2026-12-12 22:07:50
Purpose: Studying OrderBookCsvLogger

@author: Gemini
"""

import os  # path
import csv  # class writer
import asyncio

from pathlib import Path
from typing import Dict, Union
from datetime import datetime, timezone

from pydantic import Field

from hummingbot.core.data_type.common import MarketDict
from hummingbot.connector.connector_base import ConnectorBase
from hummingbot.core.utils.async_utils import safe_ensure_future
from hummingbot.strategy.strategy_v2_base import StrategyV2Base, StrategyV2ConfigBase
from hummingbot.client.hummingbot_application import HummingbotApplication


class DataRecorder:
    def __init__(self, file_path: Union[str, Path], connector: ConnectorBase, trading_pair: str):
        self.csv_path = Path(file_path)
        self.csv_path.parent.mkdir(parents=True, exist_ok=True)

        self.connector = connector
        self.trading_pair = trading_pair

        self._line_count = 0
        self._file_lock = asyncio.Lock()

        # Write header once if the file does not exist
        if not self.csv_path.exists():
            with self.csv_path.open(mode="w", newline="", encoding="utf-8") as f:
                writer = csv.writer(f)
                writer.writerow(["timestamp_utc", "best_bid", "best_bid_vol", "best_ask", "best_ask_vol"])

    @property
    def line_count(self) -> int:
        return self._line_count

    def record_tick(self):
        order_book = self.connector.get_order_book(self.trading_pair)

        # Snapshot the top-of-book synchronously while on the tick
        bid_df, ask_df = order_book.snapshot
        if bid_df.empty or ask_df.empty:
            return

        best_bid = bid_df.iloc[0]["price"]
        best_bid_vol = bid_df.iloc[0]["amount"]
        best_ask = ask_df.iloc[0]["price"]
        best_ask_vol = ask_df.iloc[0]["amount"]
        timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")

        row = [timestamp, best_bid, best_bid_vol, best_ask, best_ask_vol]

        # Schedule the background write without blocking on_tick()
        safe_ensure_future(self._append_row_async(row))

    async def _append_row_async(self, row: list):
        # Lock ensures ticks write in order if disk I/O ever lags
        async with self._file_lock:
            await asyncio.to_thread(self._write_row_sync, row)

    def _write_row_sync(self, row: list):
        with self.csv_path.open(mode="a", newline="", encoding="utf-8") as f:
            csv.writer(f).writerow(row)
            self._line_count += 1


class OrderBookCsvLoggerConfig(StrategyV2ConfigBase):
    script_file_name: str = os.path.basename(__file__)
    exchange: str = Field(default="binance_paper_trade")
    trading_pairs: list = Field(default=["ETH-USDT", "BTC-USDT"])

    def update_markets(self, markets: MarketDict) -> MarketDict:
        # Convert trading_pairs list to a set for consistency with the new pattern
        trading_pairs_set = set(self.trading_pairs) if hasattr(self, "trading_pairs") else set()
        markets[self.exchange] = markets.get(self.exchange, set()) | trading_pairs_set
        return markets


class OrderBookCsvLogger(StrategyV2Base):
    exchange = "binance_paper_trade"
    trading_pair = "BTC-USDT"
    markets = {exchange: {trading_pair}}

    def __init__(self, connectors: Dict[str, ConnectorBase], config: OrderBookCsvLoggerConfig):
        super().__init__(connectors)
        self.max_lines = 20
        self.recorder = DataRecorder(
            file_path="data/order_book_log.csv",
            connector=self.connectors[self.exchange],
            trading_pair=self.trading_pair,
        )

    def on_tick(self):
        if self.recorder.line_count > self.max_lines:
            HummingbotApplication.main_application().stop()
            return

        self.recorder.record_tick()

    async def on_stop(self):
        self.logger().info("Shutting down custom script and cleaning up resources...")

        # Add custom cleanup logic here (e.g., closing external connections, saving state)
        await super().on_stop()