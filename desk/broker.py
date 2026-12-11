"""Paper broker: per-agent cash accounts, honest fill model, SQLite persistence."""
import json, math, logging
from .config import (now_et, STOCK_SLIPPAGE_BPS, STOCK_COMMISSION, OPTION_FEE_PER_CONTRACT, OPTION_EXTRA_SLIP,
                     CRYPTO_TAKER_FEE, CRYPTO_EXTRA_SLIP_BPS)

log = logging.getLogger("broker")


class Position:
    __slots__ = ("symbol", "qty", "avg", "mult", "atype", "meta", "opened")

    def __init__(self, symbol, qty, avg, mult, atype, meta, opened):
        self.symbol, self.qty, self.avg, self.mult, self.atype, self.meta, self.opened = symbol, qty, avg, mult, atype, meta, opened


class Account:
    def __init__(self, con, name):
        self.con, self.name = con, name
        r = con.execute("SELECT cash FROM agents WHERE name=?", (name,)).fetchone()
        self.cash = r["cash"]
        self.positions = {}
        for p in con.execute("SELECT * FROM positions WHERE agent=?", (name,)):
            self.positions[p["symbol"]] = Position(p["symbol"], p["qty"], p["avg_price"], p["multiplier"], p["asset_type"],
                                                   json.loads(p["meta_json"] or "{}"), p["opened_ts"])

    def _save_pos(self, p):
        if abs(p.qty) < 1e-12:
            self.con.execute("DELETE FROM positions WHERE agent=? AND symbol=?", (self.name, p.symbol))
            self.positions.pop(p.symbol, None)
        else:
            self.con.execute("INSERT OR REPLACE INTO positions VALUES(?,?,?,?,?,?,?,?)",
                             (self.name, p.symbol, p.qty, p.avg, p.mult, p.atype, json.dumps(p.meta), p.opened))

    def fill(self, symbol, qty, price, fee, atype, mult=1.0, meta=None, reason="", ref_price=None):
        """qty>0 buy, qty<0 sell. price = executed price per unit (before fee). Fee in $ charged to cash."""
        ts = now_et().isoformat(timespec="seconds")
        p = self.positions.get(symbol)
        if p is None:
            p = Position(symbol, 0.0, 0.0, mult, atype, meta or {}, ts)
            self.positions[symbol] = p
        realized, closing = 0.0, 0
        fee_per_unit = fee / abs(qty) / mult
        if p.qty == 0 or (p.qty > 0) == (qty > 0):
            # opening / adding: fee folded into cost basis
            eff = price + fee_per_unit if qty > 0 else price - fee_per_unit
            newq = p.qty + qty
            p.avg = (p.avg * abs(p.qty) + eff * abs(qty)) / abs(newq)
            p.qty = newq
            if meta:
                p.meta = meta
            if abs(p.qty - qty) < 1e-12:
                p.opened = ts
        else:
            closing = 1
            closed = min(abs(qty), abs(p.qty))
            eff = price - fee_per_unit if qty < 0 else price + fee_per_unit  # exit price net of fee
            sign = 1 if p.qty > 0 else -1
            realized = (eff - p.avg) * closed * sign * p.mult
            p.qty += qty
            if abs(p.qty) < 1e-9:
                p.qty = 0.0
            leftover = abs(qty) - closed
            if leftover > 1e-12:  # flipped
                p.qty = math.copysign(leftover, qty); p.avg = price; p.opened = ts
        self.cash -= qty * price * mult + fee
        self.con.execute("INSERT INTO trades(ts,agent,symbol,side,qty,price,fee,notional,realized_pnl,closing,reason,ref_price)"
                         " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                         (ts, self.name, symbol, "BUY" if qty > 0 else "SELL", abs(qty), price, fee,
                          abs(qty) * price * mult, realized, closing, reason[:200], ref_price))
        self._save_pos(p)
        self.con.execute("UPDATE agents SET cash=? WHERE name=?", (self.cash, self.name))
        log.info("%s %s %s %.6g @ %.4f fee %.2f pnl %.2f | %s", self.name, "BUY" if qty > 0 else "SELL",
                 symbol, abs(qty), price, fee, realized, reason)
        return realized


# --------------------------------------------------------------------------------------------- fill models
def stock_fill_price(last, side):
    s = STOCK_SLIPPAGE_BPS / 1e4
    return last * (1 + s) if side > 0 else last * (1 - s)


def crypto_fill(bid, ask, side, qty):
    s = CRYPTO_EXTRA_SLIP_BPS / 1e4
    px = ask * (1 + s) if side > 0 else bid * (1 - s)
    return px, abs(qty) * px * CRYPTO_TAKER_FEE


def option_fill(q, side, contracts):
    px = q["ask"] + OPTION_EXTRA_SLIP if side > 0 else max(0.0, q["bid"] - OPTION_EXTRA_SLIP)
    return round(px, 2), OPTION_FEE_PER_CONTRACT * abs(contracts)
