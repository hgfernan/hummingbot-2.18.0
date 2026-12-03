#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
File: sell_buy_gclasses.py
Created: 2026-11-27
Purpose: Sell then buy with advantage, delegating trading logic to BaseAccumulator

@author: Gemini
"""

import csv
import datetime
import os
from decimal import Decimal
from enum import Enum
from typing import Dict, List, Optional, Sequence, Tuple

from pydantic import BaseModel, Field

from hummingbot import data_path
from hummingbot.client.hummingbot_application import HummingbotApplication
from hummingbot.connector.connector_base import ConnectorBase
from hummingbot.core.data_type.common import MarketDict, OrderType
from hummingbot.core.event.events import (
    BuyOrderCompletedEvent,
    OrderFilledEvent,
    SellOrderCompletedEvent,
)
from hummingbot.strategy.strategy_v2_base import StrategyV2Base, StrategyV2ConfigBase


class StrategyState(str, Enum):
    """
    Single source of truth for the sell-buy cycle state machine
    """

    READY_TO_SELL = "READY_TO_SELL"
    SELL_ORDER_OPEN = "SELL_ORDER_OPEN"
    READY_TO_BUY = "READY_TO_BUY"
    BUY_ORDER_OPEN = "BUY_ORDER_OPEN"
    FINISHED = "FINISHED"


class OverallInfo(BaseModel):
    """
    Overall information snapshot (available and locked balances)
    """

    clock_ts: float = 0.0
    state: StrategyState = StrategyState.READY_TO_SELL
    price: Decimal = Decimal("0")
    base_available: Decimal = Decimal("0")
    base_locked: Decimal = Decimal("0")
    quote_available: Decimal = Decimal("0")
    quote_locked: Decimal = Decimal("0")
    desc: str = ""


class TradeEvent(BaseModel):
    """
    All information about a trade event
    """

    clock_ts: float = 0.0
    event_ts: float = 0.0
    event_type: str = ""  # "PLACED", "FILL", or "COMPLETED"
    side: str = ""
    desc: str = ""
    order_id: str = ""
    base_amount: Decimal = Decimal("0")
    quote_amount: Decimal = Decimal("0")
    price: Optional[Decimal] = None


class BaseAccumulator:
    """
    Pure trading logic and state machine for accumulating base asset
    through sequential sell-then-buy cycles.
    """

    def __init__(
        self,
        amount_quote: Decimal,
        n_cycles: int,
        fee: Decimal = Decimal("0.001"),
    ):
        self.amount_quote: Decimal = amount_quote
        self.n_cycles: int = n_cycles
        self.fee: Decimal = fee

        self.cycle_count: int = 0
        self.sell_price: Decimal = Decimal("0")
        self.buy_price: Decimal = Decimal("0")
        self.factor: Decimal = Decimal("0")
        self.last_sold_quote: Decimal = Decimal("0")
        self.state: StrategyState = StrategyState.READY_TO_SELL

    @property
    def current_cycle(self) -> int:
        return self.cycle_count + 1

    def has_completed_all_cycles(self) -> bool:
        return self.cycle_count >= self.n_cycles

    def mark_finished(self) -> None:
        self.state = StrategyState.FINISHED

    def place_sell_order(self, mid_price: Decimal) -> Tuple[Decimal, Decimal, Decimal]:
        """
        Compute sell order parameters and advance state to SELL_ORDER_OPEN.
        Returns (base_amount, quote_amount, sell_price).
        """
        self.sell_price = mid_price
        base_amount: Decimal = self.amount_quote / self.sell_price
        self.state = StrategyState.SELL_ORDER_OPEN
        return base_amount, self.amount_quote, self.sell_price

    def place_buy_order(self) -> Tuple[Decimal, Decimal, Decimal]:
        """
        Compute buy order parameters from the last sell proceeds and advance
        state to BUY_ORDER_OPEN.
        Returns (base_amount, quote_amount, buy_price).
        """
        one: Decimal = Decimal("1")
        two: Decimal = Decimal("2")

        factor: Decimal = one - self.fee
        self.factor = (one + self.fee / two) / (factor * factor)

        self.buy_price = self.sell_price / self.factor
        base_amount: Decimal = self.last_sold_quote / self.buy_price
        self.state = StrategyState.BUY_ORDER_OPEN
        return base_amount, self.last_sold_quote, self.buy_price

    def did_fill_order(self, amount: Decimal, price: Decimal) -> Decimal:
        """
        Process a partial or full fill and return the filled quote amount.
        """
        return amount * price

    def did_complete_sell_order(
        self, base_amount: Decimal, quote_amount: Decimal
    ) -> Optional[Decimal]:
        """
        Process a completed sell order, record quote proceeds, and advance
        state to READY_TO_BUY. Returns the average execution price.
        """
        avg_price: Optional[Decimal] = (
            quote_amount / base_amount if base_amount > Decimal("0") else None
        )
        self.last_sold_quote = quote_amount
        self.state = StrategyState.READY_TO_BUY
        return avg_price

    def did_complete_buy_order(
        self, base_amount: Decimal, quote_amount: Decimal
    ) -> Tuple[Optional[Decimal], int]:
        """
        Process a completed buy order, increment cycle count, and reset
        state to READY_TO_SELL. Returns (avg_price, completed_cycle_number).
        """
        avg_price: Optional[Decimal] = (
            quote_amount / base_amount if base_amount > Decimal("0") else None
        )
        completed_cycle: int = self.current_cycle
        self.cycle_count += 1
        self.state = StrategyState.READY_TO_SELL
        return avg_price, completed_cycle


class SellBuyConfig(StrategyV2ConfigBase):
    """
    Configuration parameters for selling and buying.
    """

    script_file_name: str = os.path.basename(__file__)

    connector_name: str = Field(
        "binance_paper_trade",
        json_schema_extra={
            "prompt": lambda mi: "Exchange where this app will place orders",
            "prompt_on_new": True,
        },
    )

    trading_pair: str = Field(
        "ETH-USDT",
        json_schema_extra={
            "prompt": lambda mi: "Trading pair where the bot will place orders",
            "prompt_on_new": True,
        },
    )

    amount_quote: Decimal = Field(
        Decimal("25"),
        json_schema_extra={
            "prompt": lambda mi: "Amount of the starting order to sell (in quote asset)",
            "prompt_on_new": True,
        },
    )

    n_cycles: int = Field(
        10,
        json_schema_extra={
            "prompt": lambda mi: "Number of sell and buy cycles to execute",
            "prompt_on_new": True,
        },
    )

    def update_markets(self, markets: MarketDict) -> MarketDict:
        """
        Update markets information
        """
        markets[self.connector_name] = markets.get(self.connector_name, set()) | {
            self.trading_pair
        }
        return markets


class SellBuy(StrategyV2Base):
    """
    Hummingbot adapter that manages exchange communication and delegates
    trading calculations and state transitions to BaseAccumulator.
    """

    def __init__(
        self,
        connectors: Dict[str, ConnectorBase],
        config: SellBuyConfig,
    ):
        super().__init__(connectors, config)
        self.config = config
        self.connector_name = self.config.connector_name
        self.trading_pair = self.config.trading_pair

        fields: List[str] = self.trading_pair.split("-")
        self.base_name: str = fields[0]
        self.quote_name: str = fields[1]

        self.connector = self.connectors[self.connector_name]

        self.base_accumulator = BaseAccumulator(
            amount_quote=self.config.amount_quote,
            n_cycles=self.config.n_cycles,
        )

        self.trade_events: List[TradeEvent] = []
        self.overall_infos: List[OverallInfo] = []

        self.logger().info("Started")

    def get_timestamp(self) -> float:
        """
        Get time from Epoch in seconds
        """
        return datetime.datetime.now(tz=datetime.timezone.utc).timestamp()

    def place_sell_order(self, desc: str) -> None:
        """
        Query mid price, delegate calculation to BaseAccumulator, and place limit sell
        """
        mid_price: Decimal = self.connector.get_mid_price(self.trading_pair)
        base_amount, quote_amount, sell_price = self.base_accumulator.place_sell_order(
            mid_price
        )

        order_id: str = self.sell(
            self.connector_name,
            self.trading_pair,
            base_amount,
            OrderType.LIMIT,
            sell_price,
        )

        now: float = self.get_timestamp()
        self.trade_events.append(
            TradeEvent(
                clock_ts=now,
                event_ts=now,
                event_type="PLACED",
                side="Sell",
                desc=desc,
                order_id=order_id,
                base_amount=base_amount,
                quote_amount=quote_amount,
                price=sell_price,
            )
        )

    def place_buy_order(self, desc: str) -> None:
        """
        Delegate buy calculation to BaseAccumulator and place limit buy
        """
        base_amount, quote_amount, buy_price = self.base_accumulator.place_buy_order()
        self.logger().info(
            "factor %f, buy_price %f", self.base_accumulator.factor, buy_price
        )

        order_id: str = self.buy(
            self.connector_name,
            self.trading_pair,
            base_amount,
            OrderType.LIMIT,
            buy_price,
        )

        now: float = self.get_timestamp()
        self.trade_events.append(
            TradeEvent(
                clock_ts=now,
                event_ts=now,
                event_type="PLACED",
                side="Buy",
                desc=desc,
                order_id=order_id,
                base_amount=base_amount,
                quote_amount=quote_amount,
                price=buy_price,
            )
        )

    def get_overall_info(self, desc: str) -> OverallInfo:
        """
        Compute available/locked balances and get current mid price
        """
        base_total: Decimal = self.connector.get_balance(self.base_name)
        base_available: Decimal = self.connector.get_available_balance(self.base_name)
        base_locked: Decimal = base_total - base_available

        quote_total: Decimal = self.connector.get_balance(self.quote_name)
        quote_available: Decimal = self.connector.get_available_balance(self.quote_name)
        quote_locked: Decimal = quote_total - quote_available

        return OverallInfo(
            clock_ts=self.get_timestamp(),
            state=self.base_accumulator.state,
            price=self.connector.get_mid_price(self.trading_pair),
            base_available=base_available,
            base_locked=base_locked,
            quote_available=quote_available,
            quote_locked=quote_locked,
            desc=desc,
        )

    def save_csv(self, csv_name: str, data: Sequence[BaseModel]) -> bool:
        """
        Save a BaseModel list as a CSV file
        """
        if len(data) <= 0:
            msg = f"Empty data list. Can't create CSV file '{csv_name}'"
            self.logger().error(msg)
            return False

        field_names: List[str] = list(data[0].model_dump().keys())

        with open(csv_name, "w", encoding="utf-8", newline="") as csv_file:
            writer = csv.DictWriter(csv_file, fieldnames=field_names)
            writer.writeheader()
            for row in data:
                writer.writerow(row.model_dump())

        return True

    def save_all_csv(self) -> bool:
        """
        Save overall info and trade events as CSV files
        """
        result: bool = True
        suffix: str = (
            datetime.datetime.now(tz=datetime.timezone.utc).strftime("%Y%m%d_%H%M%S")
            + ".csv"
        )

        overall_csv = os.path.join(data_path(), "overall_info-" + suffix)
        if not self.save_csv(csv_name=overall_csv, data=self.overall_infos):
            result = False

        events_csv = os.path.join(data_path(), "trade_events-" + suffix)
        if not self.save_csv(csv_name=events_csv, data=self.trade_events):
            result = False

        return result

    def on_tick(self) -> None:
        """
        Main strategy loop
        """
        if self.base_accumulator.state == StrategyState.FINISHED:
            return

        if self.base_accumulator.has_completed_all_cycles():
            self.base_accumulator.mark_finished()
            self.save_all_csv()
            HummingbotApplication.main_application().stop()
            return

        next_cycle: int = self.base_accumulator.current_cycle

        match self.base_accumulator.state:
            case StrategyState.READY_TO_SELL:
                self.logger().info("Will start cycle count #%02d", next_cycle)
                self.overall_infos.append(
                    self.get_overall_info(f"Before cycle #{next_cycle}")
                )
                msg = f"Cycle #{next_cycle} sell placed"
                self.place_sell_order(desc=msg)
                self.logger().info(msg)

            case StrategyState.READY_TO_BUY:
                self.logger().info("Second step of cycle count #%02d", next_cycle)
                self.overall_infos.append(
                    self.get_overall_info(f"Before 2nd step of cycle #{next_cycle}")
                )
                msg = f"Cycle #{next_cycle} buy placed"
                self.place_buy_order(desc=msg)
                self.logger().info(msg)

            case StrategyState.SELL_ORDER_OPEN | StrategyState.BUY_ORDER_OPEN:
                pass

    def did_fill_order(self, event: OrderFilledEvent) -> None:
        """
        Monitor partial and full order fills
        """
        quote_amount: Decimal = self.base_accumulator.did_fill_order(
            event.amount, event.price
        )

        msg = (
            f"{event.trade_type.name} {round(event.amount, 8)} "
            f"{event.trading_pair} at {round(event.price, 2)}"
        )
        self.logger().info(msg)
        self.notify_hb_app_with_timestamp(msg)

        side: str = event.trade_type.name.capitalize()
        desc: str = f"Fill {side} cycle #{self.base_accumulator.current_cycle}"
        self.trade_events.append(
            TradeEvent(
                clock_ts=self.get_timestamp(),
                event_ts=event.timestamp,
                event_type="FILL",
                side=side,
                desc=desc,
                order_id=event.order_id,
                base_amount=event.amount,
                quote_amount=quote_amount,
                price=event.price,
            )
        )

        self.overall_infos.append(self.get_overall_info(desc))

    def did_complete_sell_order(self, event: SellOrderCompletedEvent) -> None:
        """
        Monitor the completion of the sell order and log the trade history
        """
        trading_pair: str = f"{event.base_asset}-{event.quote_asset}"
        base_amount: Decimal = event.base_asset_amount
        quote_amount: Decimal = event.quote_asset_amount

        avg_price: Optional[Decimal] = self.base_accumulator.did_complete_sell_order(
            base_amount, quote_amount
        )

        msg = (
            f"Sell completed {event.order_type.name} {trading_pair}: "
            f"base {base_amount} quote {quote_amount}"
        )
        self.logger().info(msg)
        self.notify_hb_app_with_timestamp(msg)

        desc: str = f"Filled Sell cycle #{self.base_accumulator.current_cycle}"
        self.trade_events.append(
            TradeEvent(
                clock_ts=self.get_timestamp(),
                event_ts=event.timestamp,
                event_type="COMPLETED",
                side="Sell",
                desc=desc,
                order_id=event.order_id,
                base_amount=base_amount,
                quote_amount=quote_amount,
                price=avg_price,
            )
        )

        self.overall_infos.append(self.get_overall_info(desc))

    def did_complete_buy_order(self, event: BuyOrderCompletedEvent) -> None:
        """
        Monitor the completion of the buy order and log the trade history
        """
        trading_pair: str = f"{event.base_asset}-{event.quote_asset}"
        base_amount: Decimal = event.base_asset_amount
        quote_amount: Decimal = event.quote_asset_amount

        avg_price, completed_cycle = self.base_accumulator.did_complete_buy_order(
            base_amount, quote_amount
        )

        msg = (
            f"Buy completed {event.order_type.name} {trading_pair}: "
            f"base {base_amount} quote {quote_amount}"
        )
        self.logger().info(msg)
        self.logger().info("Sell buy cycle #%d completed", completed_cycle)
        self.notify_hb_app_with_timestamp(msg)

        desc: str = f"Filled Buy cycle #{completed_cycle}"
        self.trade_events.append(
            TradeEvent(
                clock_ts=self.get_timestamp(),
                event_ts=event.timestamp,
                event_type="COMPLETED",
                side="Buy",
                desc=desc,
                order_id=event.order_id,
                base_amount=base_amount,
                quote_amount=quote_amount,
                price=avg_price,
            )
        )

        self.overall_infos.append(self.get_overall_info(desc))