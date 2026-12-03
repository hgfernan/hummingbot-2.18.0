#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
File: buy_sell_gclasses.py
Created: 2026-10-29 00:41:28
Purpose: Buy then sell with advantage, refactored with QuoteAccumulator

@author: @hgfernan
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
    Single source of truth for the buy-sell cycle state machine
    """

    READY_TO_BUY = "READY_TO_BUY"
    BUY_ORDER_OPEN = "BUY_ORDER_OPEN"
    READY_TO_SELL = "READY_TO_SELL"
    SELL_ORDER_OPEN = "SELL_ORDER_OPEN"
    FINISHED = "FINISHED"


class TickAction(str, Enum):
    """
    Action returned by QuoteAccumulator.on_tick() for BuySell to execute
    """

    BUY = "BUY"
    SELL = "SELL"
    WAIT = "WAIT"
    STOP = "STOP"


class OverallInfo(BaseModel):
    """
    Overall information snapshot (available and locked balances)
    """

    clock_ts: float = 0.0
    state: StrategyState = StrategyState.READY_TO_BUY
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


class QuoteAccumulator:
    """
    Pure trading logic for buy-sell cycles (no Hummingbot I/O or connector calls).
    Manages state transitions, cycle counts, order quantities, and target prices.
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
        self.buy_price: Decimal = Decimal("0")
        self.sell_price: Decimal = Decimal("0")
        self.last_bought_base: Decimal = Decimal("0")
        self.state: StrategyState = StrategyState.READY_TO_BUY

    @property
    def current_cycle(self) -> int:
        """
        1-based index of the active cycle
        """
        return self.cycle_count + 1

    def on_tick(self) -> TickAction:
        """
        Decide what action BuySell should take on the current tick
        """
        if self.state == StrategyState.FINISHED:
            return TickAction.WAIT

        if self.cycle_count >= self.n_cycles:
            self.state = StrategyState.FINISHED
            return TickAction.STOP

        match self.state:
            case StrategyState.READY_TO_BUY:
                return TickAction.BUY
            case StrategyState.READY_TO_SELL:
                return TickAction.SELL
            case StrategyState.BUY_ORDER_OPEN | StrategyState.SELL_ORDER_OPEN:
                return TickAction.WAIT

        return TickAction.WAIT

    def place_buy_order(self, mid_price: Decimal) -> Tuple[Decimal, Decimal]:
        """
        Compute buy base quantity from mid price and transition to BUY_ORDER_OPEN.
        Returns (base_amount, buy_price).
        """
        self.buy_price = mid_price
        base_amount: Decimal = self.amount_quote / self.buy_price
        self.state = StrategyState.BUY_ORDER_OPEN
        return base_amount, self.buy_price

    def place_sell_order(self) -> Tuple[Decimal, Decimal, Decimal]:
        """
        Compute fee-adjusted sell price for the last bought base quantity
        and transition to SELL_ORDER_OPEN.
        Returns (base_amount, sell_price, factor).
        """
        one: Decimal = Decimal("1")
        two: Decimal = Decimal("2")

        factor: Decimal = one - self.fee
        factor = (one + self.fee / two) / (factor * factor)

        self.sell_price = self.buy_price * factor
        self.state = StrategyState.SELL_ORDER_OPEN
        return self.last_bought_base, self.sell_price, factor

    def did_fill_order(
        self,
        clock_ts: float,
        event_ts: float,
        side: str,
        order_id: str,
        base_amount: Decimal,
        price: Decimal,
    ) -> TradeEvent:
        """
        Process a partial or full fill and build its TradeEvent record
        """
        desc: str = f"Fill {side} cycle #{self.current_cycle}"
        return TradeEvent(
            clock_ts=clock_ts,
            event_ts=event_ts,
            event_type="FILL",
            side=side,
            desc=desc,
            order_id=order_id,
            base_amount=base_amount,
            quote_amount=base_amount * price,
            price=price,
        )

    def did_complete_buy_order(
        self,
        clock_ts: float,
        event_ts: float,
        order_id: str,
        base_amount: Decimal,
        quote_amount: Decimal,
    ) -> TradeEvent:
        """
        Record bought base quantity, compute average price, and advance to READY_TO_SELL
        """
        avg_price: Optional[Decimal] = (
            quote_amount / base_amount if base_amount > Decimal("0") else None
        )
        desc: str = f"Filled Buy cycle #{self.current_cycle}"

        self.last_bought_base = base_amount
        self.state = StrategyState.READY_TO_SELL

        return TradeEvent(
            clock_ts=clock_ts,
            event_ts=event_ts,
            event_type="COMPLETED",
            side="Buy",
            desc=desc,
            order_id=order_id,
            base_amount=base_amount,
            quote_amount=quote_amount,
            price=avg_price,
        )

    def did_complete_sell_order(
        self,
        clock_ts: float,
        event_ts: float,
        order_id: str,
        base_amount: Decimal,
        quote_amount: Decimal,
    ) -> Tuple[TradeEvent, int]:
        """
        Compute average price, increment cycle count, and reset state to READY_TO_BUY.
        Returns (trade_event, completed_cycle_number).
        """
        avg_price: Optional[Decimal] = (
            quote_amount / base_amount if base_amount > Decimal("0") else None
        )
        completed_cycle: int = self.current_cycle
        desc: str = f"Filled Sell cycle #{completed_cycle}"

        self.cycle_count += 1
        self.state = StrategyState.READY_TO_BUY

        trade_event = TradeEvent(
            clock_ts=clock_ts,
            event_ts=event_ts,
            event_type="COMPLETED",
            side="Sell",
            desc=desc,
            order_id=order_id,
            base_amount=base_amount,
            quote_amount=quote_amount,
            price=avg_price,
        )
        return trade_event, completed_cycle


class BuySellConfig(StrategyV2ConfigBase):
    """
    Configuration parameters for the buying and selling.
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
            "prompt": lambda mi: "Amount of the starting order to buy (in quote asset)",
            "prompt_on_new": True,
        },
    )

    n_cycles: int = Field(
        10,
        json_schema_extra={
            "prompt": lambda mi: "Number of buy and sell cycles to execute",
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


class BuySell(StrategyV2Base):
    """
    Hummingbot interface layer: handles connector communication, order placement,
    event reception, logging, and CSV persistence.
    """

    def __init__(
        self,
        connectors: Dict[str, ConnectorBase],
        config: BuySellConfig,
    ):
        super().__init__(connectors, config)
        self.config = config
        self.connector_name = self.config.connector_name
        self.trading_pair = self.config.trading_pair

        fields: List[str] = self.trading_pair.split("-")
        self.base_name: str = fields[0]
        self.quote_name: str = fields[1]

        self.connector = self.connectors[self.connector_name]

        self.quote_accumulator = QuoteAccumulator(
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

    def place_buy_order(self, desc: str) -> None:
        """
        Fetch mid price, delegate buy sizing to QuoteAccumulator, and place the limit order
        """
        mid_price: Decimal = self.connector.get_mid_price(self.trading_pair)
        base_amount, buy_price = self.quote_accumulator.place_buy_order(mid_price)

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
                quote_amount=self.quote_accumulator.amount_quote,
                price=buy_price,
            )
        )

    def place_sell_order(self, desc: str) -> None:
        """
        Delegate sell price/quantity calculation to QuoteAccumulator and place the limit order
        """
        base_amount, sell_price, factor = self.quote_accumulator.place_sell_order()
        self.logger().info("factor %f, sell_price %f", factor, sell_price)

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
                quote_amount=base_amount * sell_price,
                price=sell_price,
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
            state=self.quote_accumulator.state,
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
        Main strategy loop: delegate state decision to QuoteAccumulator
        """
        action: TickAction = self.quote_accumulator.on_tick()
        cycle: int = self.quote_accumulator.current_cycle

        match action:
            case TickAction.STOP:
                self.save_all_csv()
                HummingbotApplication.main_application().stop()

            case TickAction.BUY:
                self.logger().info("Will start cycle count #%02d", cycle)
                self.overall_infos.append(
                    self.get_overall_info(f"Before cycle #{cycle}")
                )
                msg = f"Cycle #{cycle} buy placed"
                self.place_buy_order(desc=msg)
                self.logger().info(msg)

            case TickAction.SELL:
                self.logger().info("Second step of cycle count #%02d", cycle)
                self.overall_infos.append(
                    self.get_overall_info(f"Before 2nd step of cycle #{cycle}")
                )
                msg = f"Cycle #{cycle} sell placed"
                self.place_sell_order(desc=msg)
                self.logger().info(msg)

            case TickAction.WAIT:
                pass

    def did_fill_order(self, event: OrderFilledEvent) -> None:
        """
        Monitor partial and full order fills
        """
        msg = (
            f"{event.trade_type.name} {round(event.amount, 8)} "
            f"{event.trading_pair} at {round(event.price, 2)}"
        )
        self.logger().info(msg)
        self.notify_hb_app_with_timestamp(msg)

        trade_event: TradeEvent = self.quote_accumulator.did_fill_order(
            clock_ts=self.get_timestamp(),
            event_ts=event.timestamp,
            side=event.trade_type.name.capitalize(),
            order_id=event.order_id,
            base_amount=event.amount,
            price=event.price,
        )
        self.trade_events.append(trade_event)
        self.overall_infos.append(self.get_overall_info(trade_event.desc))

    def did_complete_buy_order(self, event: BuyOrderCompletedEvent) -> None:
        """
        Monitor the completion of the buy order and log the trade history
        """
        trading_pair: str = f"{event.base_asset}-{event.quote_asset}"
        msg = (
            f"Buy completed {event.order_type.name} {trading_pair}: "
            f"base {event.base_asset_amount} quote {event.quote_asset_amount}"
        )
        self.logger().info(msg)
        self.notify_hb_app_with_timestamp(msg)

        trade_event: TradeEvent = self.quote_accumulator.did_complete_buy_order(
            clock_ts=self.get_timestamp(),
            event_ts=event.timestamp,
            order_id=event.order_id,
            base_amount=event.base_asset_amount,
            quote_amount=event.quote_asset_amount,
        )
        self.trade_events.append(trade_event)
        self.overall_infos.append(self.get_overall_info(trade_event.desc))

    def did_complete_sell_order(self, event: SellOrderCompletedEvent) -> None:
        """
        Monitor the completion of the sell order and log the trade history
        """
        trading_pair: str = f"{event.base_asset}-{event.quote_asset}"
        msg = (
            f"Sell completed {event.order_type.name} {trading_pair}: "
            f"base {event.base_asset_amount} quote {event.quote_asset_amount}"
        )
        self.logger().info(msg)
        self.notify_hb_app_with_timestamp(msg)

        trade_event, completed_cycle = self.quote_accumulator.did_complete_sell_order(
            clock_ts=self.get_timestamp(),
            event_ts=event.timestamp,
            order_id=event.order_id,
            base_amount=event.base_asset_amount,
            quote_amount=event.quote_asset_amount,
        )
        self.logger().info("Buy sell cycle #%d completed", completed_cycle)
        self.trade_events.append(trade_event)
        self.overall_infos.append(self.get_overall_info(trade_event.desc))