#!/usr/bin/env python3
"""Bot market-making / volume untuk Polyester Spot (testnet).

Versi hasil audit. Perbedaan utama dari skrip lama:

1. Kuotasi sekarang **di dalam spread** (join best bid / best ask, opsional
   improve 1 tick). Skrip lama memaksa harga minimal `fee + 10 bps` dari mid,
   artinya butuh spread > 2 x 20 bps = 40 bps. Spread nyata di testnet cuma
   1-12 bps, jadi `plan_quotes` selalu mengembalikan None dan TIDAK ADA order
   yang pernah dipasang (termasuk order beli). Itu akar masalahnya.
2. Ukuran order tidak lagi bisa jatuh di bawah `minNotionalQuote` (5 USDT di
   semua pair). Skrip lama memakai 1.5% equity apa adanya sehingga akun kecil
   diam-diam tidak pernah memasang order.
3. Equity dihitung dari `trading + funding`, dan bot memperingatkan kalau dana
   masih nyangkut di bucket funding (order spot hanya memakai `trading` /
   `available`).
4. Order yang ditolak `POST_ONLY_CROSS` dicoba ulang satu tick menjauh.
5. Ada ringkasan alasan "kenapa tidak ada order" tiap siklus, dan opsi
   `BOT_TAKER_AFTER` supaya volume tetap jalan saat maker tidak kena.
6. Auto-claim reward harian (`BOT_FAUCET=1`) lewat ClaimsService SDK: 1x per
   hari kalender UTC per akun root, jadwal mengikuti `resetAt`, selalu cek
   status dulu. Reward masuk Trading balance dan tidak dihitung sebagai profit
   di PnL / batas rugi.

Mode volume nonstop:
- Batas rugi / batas error default MATI (0). Akun yang berhenti karena error
  otomatis dijalankan ulang.
- SIGHUP diabaikan (terminal/SSH putus tidak mematikan bot).
- Timeout per langkah supaya request yang menggantung tidak membekukan bot.
- Taker berkala tiap `BOT_TAKER_AFTER` detik per pair; order sendiri di sisi
  lawan dibatalkan dulu supaya tidak match dengan diri sendiri.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import os
import signal
import time
from collections import Counter
from dataclasses import dataclass, field
from decimal import ROUND_DOWN, ROUND_UP, Decimal
from logging.handlers import RotatingFileHandler
from uuid import uuid4

from dotenv import load_dotenv

from polyester import (
    POLYESTER_TESTNET_ENVIRONMENT,
    AsyncPolyester,
    PolyesterApiError,
    PolyesterError,
)
from polyester.errors import PolyesterAuthError
from polyester.models import ClientOrderId
from polyester.types.money import Price

load_dotenv()


def _env_bool(name: str, default: str = "0") -> bool:
    return os.getenv(name, default).strip().lower() in {"1", "true", "yes", "on"}


def _dec(name: str, default: str) -> Decimal:
    return Decimal(os.getenv(name, default))


API_URL = os.getenv("POLYESTER_API_URL", "").strip()
WS_URL = os.getenv("POLYESTER_WS_URL", "").strip()

# Quote yang dikuotasi. "ALL" (atau kosong) = ambil semua quote yang ada di
# katalog, termasuk yang jarang dipakai seperti BTC. Contoh: USDT,USDC,BTC.
_QUOTES_RAW = [q.strip().upper() for q in os.getenv("BOT_QUOTES", "USDT,USDC").split(",") if q.strip()]
ALL_QUOTES = not _QUOTES_RAW or "ALL" in _QUOTES_RAW
QUOTES: list[str] = [] if ALL_QUOTES else _QUOTES_RAW
# Isi quote asset yang masih kosong (USDC/BTC) dari USDT supaya sisi beli pair
# berquote itu ikut jalan. Tanpa ini pair selain USDT tidak pernah membeli.
BOOTSTRAP_QUOTE = _env_bool("BOT_BOOTSTRAP_QUOTE", "1")
# Aset yang dianggap "kas" (bukan inventory yang mau ditimbun). BTC sengaja TIDAK
# masuk: BTC dipakai sebagai quote di ETH-BTC, tapi di BTC-USDT BTC tetap aset
# yang di-inventory-kan — kalau ikut jadi kas, pair BTC-USDT cuma bisa jual.
CASH = {q for q in ("USDT", "USDC") if ALL_QUOTES or q in QUOTES} or {"USDT"}
PAIRS_FILTER = [p.strip() for p in os.getenv("BOT_PAIRS", "").split(",") if p.strip()]
DRY_RUN = _env_bool("BOT_DRY_RUN", "0")
CANCEL_ON_START = _env_bool("BOT_CANCEL_ON_START", "1")
CYCLE_DELAY = float(os.getenv("BOT_CYCLE_DELAY", "8"))
ORDER_TTL = float(os.getenv("BOT_ORDER_TTL", "120"))
REPRICE_BPS = _dec("BOT_REPRICE_BPS", "5")
MIN_ORDER_AGE = float(os.getenv("BOT_MIN_ORDER_AGE", "15"))
ORDER_DELAY = float(os.getenv("BOT_ORDER_DELAY", "0.3"))
ORDER_PCT = _dec("BOT_ORDER_PCT", "3")

# --- inti perbaikan strategi -------------------------------------------------
# Butuh spread minimum berapa (bps) sebelum boleh kuotasi. 0 = selalu kuotasi
# asal ada book. Naikkan kalau hanya mau pair yang benar-benar menguntungkan.
MIN_SPREAD_BPS = _dec("BOT_MIN_SPREAD_BPS", "0")
# Kalau 1: syarat spread = 2*fee + MIN_EDGE_BPS (mode cari profit, bukan volume).
PROFITABLE_ONLY = _env_bool("BOT_PROFITABLE_ONLY", "0")
MIN_EDGE_BPS = _dec("BOT_MIN_EDGE_BPS", "1")
DEFAULT_MAKER_BPS = _dec("BOT_DEFAULT_MAKER_BPS", "10")
# 0 = join best bid/ask, 1 = maju satu tick ke tengah spread.
IMPROVE_TICKS = int(os.getenv("BOT_IMPROVE_TICKS", "0"))
# Kalau maker tidak kena selama N detik, ambil likuiditas (IOC di harga touch)
# supaya volume tetap jalan. 0 = matikan.
TAKER_AFTER = float(os.getenv("BOT_TAKER_AFTER", "45"))

INV_BAND = _dec("BOT_INV_BAND", "0.5")
QUOTE_MIN_PCT = _dec("BOT_QUOTE_MIN_PCT", "8")
QUOTE_TARGET_PCT = _dec("BOT_QUOTE_TARGET_PCT", "20")
REFILL_MAX_FRAC = _dec("BOT_REFILL_MAX_FRAC", "0.3")
REFILL_MAX_ORDERS = int(os.getenv("BOT_REFILL_MAX_ORDERS", "4"))
MAX_TAKER_SPREAD_BPS = _dec("BOT_MAX_TAKER_SPREAD_BPS", "60")
SLIPPAGE_BPS = int(os.getenv("BOT_SLIPPAGE_BPS", "100"))
MAX_DRAWDOWN_PCT = _dec("BOT_MAX_DRAWDOWN_PCT", "0")
MAX_ERRORS = int(os.getenv("BOT_MAX_ERRORS", "0"))
MAX_CYCLE_FAILS = int(os.getenv("BOT_MAX_CYCLE_FAILS", "0"))
MAX_CYCLES = int(os.getenv("BOT_MAX_CYCLES", "0"))

# --- faucet otomatis ---------------------------------------------------------
FAUCET = _env_bool("BOT_FAUCET", "1")
FAUCET_RETRY = float(os.getenv("BOT_FAUCET_RETRY", "900"))        # jeda kalau error sementara
# Opsional: ID subaccount tujuan reward (0 = default akun root).
FAUCET_SUBACCOUNT_ID = int(os.getenv("BOT_FAUCET_SUBACCOUNT_ID", "0") or 0)

# --- ketahanan 24/7 ----------------------------------------------------------
STEP_TIMEOUT = float(os.getenv("BOT_STEP_TIMEOUT", "90"))
RESTART_DELAY = float(os.getenv("BOT_RESTART_DELAY", "15"))
LOCK_FILE = os.getenv("BOT_LOCK_FILE", "bot.lock")

PREFIX = "bot-"
LEDGER_SCALE = Decimal(10) ** 18
PRICE_DIVISOR = Decimal(10) ** 9

log = logging.getLogger("bot")
# Harga acuan terakhir (symbol -> harga). Dipakai untuk menormalkan volume ke
# USDT saat pair berquote selain USDT (mis. ETH-BTC).
LAST_REFS: dict[str, tuple[Decimal, bool]] = {}


# ----------------------------------------------------------------------------
# Util
# ----------------------------------------------------------------------------
ACCT = contextvars.ContextVar("acct", default="-")
SKIP = contextvars.ContextVar("skip_level", default=logging.INFO)


class AcctFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.acct = ACCT.get()
        return True


def setup_logging() -> None:
    handlers = [logging.StreamHandler(),
                RotatingFileHandler("bot.log", maxBytes=10_000_000, backupCount=3, encoding="utf-8")]
    for h in handlers:
        h.addFilter(AcctFilter())
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s [%(acct)s] %(message)s",
        datefmt="%H:%M:%S",
        handlers=handlers,
    )


def fmt(value: Decimal, places: int = 6) -> str:
    s = format(Decimal(value).quantize(Decimal(1).scaleb(-places), rounding=ROUND_DOWN), "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s or "0"


def floor_step(value: Decimal, step: Decimal) -> Decimal:
    if step <= 0:
        return value
    return (value / step).to_integral_value(rounding=ROUND_DOWN) * step


def ceil_step(value: Decimal, step: Decimal) -> Decimal:
    if step <= 0:
        return value
    return (value / step).to_integral_value(rounding=ROUND_UP) * step


def real(price_obj) -> Decimal:
    return Decimal(int(price_obj.ticks)) / PRICE_DIVISOR


def err_text(e: Exception) -> str:
    code = getattr(e, "code", None)
    return f"{type(e).__name__}: {e}" + (f" [{code}]" if code else "")


def load_accounts() -> list[dict]:
    """Baca akun dari .env dengan suffix _1, _2, _3, ...

    Penomoran harus mulai dari 1 tanpa lompatan di awal. Entri yang cuma terisi
    sebagian dilewati (dengan peringatan) supaya salah ketik di satu akun tidak
    mematikan akun lain. `account_id` ganda dibuang: dua worker pada akun yang
    sama akan saling membatalkan order karena keduanya memakai prefix `bot-`.
    """
    accounts: list[dict] = []
    i = 1
    while True:
        key_id = os.getenv(f"POLYESTER_API_KEY_ID_{i}")
        private = os.getenv(f"POLYESTER_API_PRIVATE_KEY_{i}")
        account_id = os.getenv(f"POLYESTER_ACCOUNT_ID_{i}")
        if not any([key_id, private, account_id]):
            break
        if not all([key_id, private, account_id]):
            log.warning("Akun %d dilewati: kredensial tidak lengkap "
                        "(isi POLYESTER_API_KEY_ID_%d, POLYESTER_API_PRIVATE_KEY_%d, "
                        "POLYESTER_ACCOUNT_ID_%d).", i, i, i, i)
            i += 1
            continue
        accounts.append({
            "name": f"akun{i}",
            "api_key_id": key_id,
            "api_private_key": private,
            "account_id": account_id,
        })
        i += 1

    if not accounts:
        key_id = os.getenv("POLYESTER_API_KEY_ID")
        private = os.getenv("POLYESTER_API_PRIVATE_KEY")
        account_id = os.getenv("POLYESTER_ACCOUNT_ID")
        if all([key_id, private, account_id]):
            accounts.append({
                "name": "akun1",
                "api_key_id": key_id,
                "api_private_key": private,
                "account_id": account_id,
            })

    unique: list[dict] = []
    seen: dict[str, str] = {}
    for acc in accounts:
        first = seen.get(acc["account_id"])
        if first is not None:
            log.warning("Akun %s dilewati: account_id sama dengan %s (dua worker di satu "
                        "akun akan saling membatalkan order).", acc["name"], first)
            continue
        seen[acc["account_id"]] = acc["name"]
        unique.append(acc)
    return unique


# Status pair datang sebagai nama enum proto (`PAIR_STATUS_ENABLED`) lewat
# Connect/gRPC, tapi `ENABLED` lewat REST. Jangan pakai allowlist ketat: cukup
# tolak yang jelas-jelas mati, sisanya biarkan server yang menolak.
_DEAD_STATUS_MARKERS = ("DISABLED", "HALT", "SUSPEND", "DELIST", "PAUSED", "CLOSED", "UNSPECIFIED")


class Pair:
    def __init__(self, row: dict):
        self.symbol: str = row["symbol"]
        self.base, _, self.quote = self.symbol.partition("-")
        self.raw_status: str = str(row.get("status") or "").upper()
        self.status: str = (
            self.raw_status[len("PAIR_STATUS_"):]
            if self.raw_status.startswith("PAIR_STATUS_")
            else self.raw_status
        )
        self.tick = Decimal(str(row.get("tick_size") or "0"))
        self.tick_ticks = max(int(self.tick * PRICE_DIVISOR), 1)
        self.step = Decimal(str(row.get("step_size") or "0"))
        if self.step <= 0:
            scale = row.get("base_quantity_scale")
            self.step = Decimal(1).scaleb(-int(scale)) if scale is not None else Decimal("0.00000001")
        self.min_qty = Decimal(str(row.get("min_qty_base") or "0"))
        self.min_notional = Decimal(str(row.get("min_notional_quote") or "0"))
        self.max_qty = Decimal(str(row.get("max_limit_qty_base") or "0"))
        self.max_notional = Decimal(str(row.get("max_order_notional_quote") or "0"))

    def tradable(self) -> bool:
        """False kalau katalog bilang pair mati/tidak terdefinisi."""
        return not any(marker in self.status for marker in _DEAD_STATUS_MARKERS)

    def ok_size(self, qty: Decimal, price: Decimal) -> bool:
        return qty > 0 and qty >= self.min_qty and qty * price >= self.min_notional

    def size(self, notional: Decimal, price: Decimal, cap_qty: Decimal) -> Decimal:
        """Ukuran order yang valid: menghormati step, min qty, dan min notional."""
        if price <= 0 or cap_qty <= 0:
            return Decimal(0)
        cap_notional = cap_qty * price
        budget = min(notional, cap_notional)
        if self.max_notional > 0:
            budget = min(budget, self.max_notional)
        qty = floor_step(budget / price, self.step)
        if self.min_qty > 0 and qty < self.min_qty:
            qty = ceil_step(self.min_qty, self.step)
        if self.min_notional > 0 and qty * price < self.min_notional:
            qty = ceil_step(self.min_notional / price, self.step)
        if self.max_qty > 0 and qty > self.max_qty:
            qty = floor_step(self.max_qty, self.step)
        if qty > cap_qty or not self.ok_size(qty, price):
            return Decimal(0)
        if self.max_notional > 0 and qty * price > self.max_notional:
            return Decimal(0)
        return qty


@dataclass
class Live:
    """Order maker milik bot yang sedang hidup."""
    coid: str
    symbol: str
    side: str
    ticks: int
    qty: Decimal
    placed_at: float   # time.monotonic()


@dataclass
class Stats:
    started: float = field(default_factory=time.time)
    started_mono: float = field(default_factory=time.monotonic)
    placed: int = 0
    failed: int = 0
    fills: int = 0
    volume: Decimal = Decimal(0)
    refills: int = 0
    skipped: int = 0
    takers: int = 0
    live: dict = field(default_factory=dict)
    last_fill: dict = field(default_factory=dict)
    last_taker: dict = field(default_factory=dict)
    explained: set = field(default_factory=set)
    reasons: Counter = field(default_factory=Counter)
    # pair yang ditolak permanen oleh policy API key (symbol -> kode error)
    denied: dict = field(default_factory=dict)
    # sisi yang ditolak policy (symbol -> kode). Terpisah dari `denied` karena
    # sering hanya SATU sisi yang ditolak: WLD-USDT jual jalan, beli ditolak.
    denied_buy: dict = field(default_factory=dict)
    denied_sell: dict = field(default_factory=dict)
    # faucet
    faucet_claims: int = 0
    faucet_next: float = 0.0       # time.monotonic() kapan boleh claim lagi
    faucet_client: object = None
    faucet_off: bool = False

    def line(self) -> str:
        mins = (time.time() - self.started) / 60
        extra = f" ditolak-policy={len(self.denied)}" if self.denied else ""
        sides = len(self.denied_buy) + len(self.denied_sell)
        if sides:
            extra += f" ditolak-sisi={sides}"
        return (
            f"{mins:.1f} mnt | order dipasang={self.placed} aktif={len(self.live)} gagal={self.failed} "
            f"terisi={self.fills} volume={fmt(self.volume, 2)} taker={self.takers} "
            f"pendanaan={self.refills} dilewati={self.skipped} faucet={self.faucet_claims}{extra}"
        )


# ----------------------------------------------------------------------------
# Data: saldo, harga acuan, valuasi
# ----------------------------------------------------------------------------
async def fetch_balances(client, assets: set[str]) -> dict[str, dict[str, Decimal]]:
    """Saldo per aset.

    ``available`` = yang bisa dipakai order (bucket trading dikurangi reservasi).
    ``trading``+``funding`` = total kepemilikan; deposit baru masuk ke funding
    dan TIDAK bisa dipakai trading sampai ditransfer internal.
    """
    result = await client.balances.list()
    by_id = {b.asset_id: b for b in result.balances}
    out: dict[str, dict[str, Decimal]] = {}
    for asset in sorted(assets):
        ledger_id = client.catalogs.ledger_id_for_asset(asset)
        bal = by_id.get(ledger_id) if ledger_id is not None else None
        if bal is None:
            out[asset] = {"available": Decimal(0), "total": Decimal(0), "funding": Decimal(0)}
        else:
            trading = Decimal(bal.trading) / LEDGER_SCALE
            funding = Decimal(bal.funding) / LEDGER_SCALE
            out[asset] = {
                "available": Decimal(bal.available) / LEDGER_SCALE,
                "total": trading + funding,
                "funding": funding,
            }
    return out


async def fetch_refs(client) -> dict[str, tuple[Decimal, bool]]:
    res = await client.market_overview.list(limit=100)
    refs: dict[str, tuple[Decimal, bool]] = {}
    for m in res.markets:
        sym = getattr(m, "symbol", "")
        if not sym:
            continue
        last = real(m.last_price) if m.last_price and m.last_price.ticks else Decimal(0)
        idx = real(m.index_price) if m.index_price and m.index_price.ticks else Decimal(0)
        ref = last or idx
        if ref > 0:
            refs[sym] = (ref, True)
    LAST_REFS.update(refs)
    return refs


def price_in_usdt(asset: str, refs: dict) -> Decimal | None:
    if asset == "USDT":
        return Decimal(1)
    usdc = refs.get("USDC-USDT", (Decimal(1), True))[0]
    if asset == "USDC":
        return usdc
    if f"{asset}-USDT" in refs:
        return refs[f"{asset}-USDT"][0]
    if f"{asset}-USDC" in refs:
        return refs[f"{asset}-USDC"][0] * usdc
    if f"{asset}-BTC" in refs and "BTC-USDT" in refs:
        return refs[f"{asset}-BTC"][0] * refs["BTC-USDT"][0]
    return None


def portfolio_value(bal: dict, refs: dict, key: str = "total") -> tuple[Decimal, dict[str, Decimal]]:
    per_asset: dict[str, Decimal] = {}
    for asset, b in bal.items():
        px = price_in_usdt(asset, refs)
        if px is not None:
            per_asset[asset] = b[key] * px
    return sum(per_asset.values(), Decimal(0)), per_asset


# ----------------------------------------------------------------------------
# Faucet
# ----------------------------------------------------------------------------
_CLAIM_PERMANENT = {
    "SOCIAL_VERIFICATION_REQUIRED": "akun root belum punya X/Discord terverifikasi. Link salah satu di web app, lalu restart bot.",
    "PERMISSION_DENIED": "API key tidak punya policy READ_DAILY_CLAIMS / CLAIM_DAILY_REWARD (API Keys -> tab FUNDING -> Main Account Data).",
    "UNAUTHENTICATED": "autentikasi ditolak (API key salah/expired/disabled, atau jam server tidak sinkron).",
    "SUBACCOUNT_NOT_FOUND": "BOT_FAUCET_SUBACCOUNT_ID tidak ditemukan.",
    "SUBACCOUNT_INACTIVE": "subaccount tujuan tidak aktif.",
}


def get_claims_client(client):
    """Bikin ClaimsServiceClient lewat transport SDK (ikut tanda tangan API key)."""
    transport = None
    for obj in (getattr(client, "balances", None), getattr(client, "orders", None), client):
        cand = getattr(obj, "_transport", None) or getattr(obj, "transport", None)
        if cand is not None and hasattr(cand, "create_auth_client"):
            transport = cand
            break
    if transport is None:
        for v in vars(client).values():
            if hasattr(v, "create_auth_client"):
                transport = v
                break
    if transport is None:
        return None
    from polyester.gen.claims.v1.claims_connect import ClaimsServiceClient
    return transport.create_auth_client(ClaimsServiceClient)


def _claim_code(e: Exception) -> str:
    """Kode ErrorCode claims dari detail Connect (kosong kalau tidak ada)."""
    try:
        from polyester.gen.claims.v1 import claims_pb2 as pb
        for d in getattr(e, "details", None) or []:
            msg = d
            if hasattr(d, "Unpack"):
                msg = pb.ErrorDetail()
                if not d.Unpack(msg):
                    continue
            code = getattr(msg, "code", None)
            if isinstance(code, int) and code:
                return pb.ErrorCode.Name(code).replace("ERROR_CODE_", "")
    except Exception:
        pass
    return ""


def _reset_delay(msg) -> float:
    """Detik sampai hari UTC berikutnya (resetAt), minimal 60 dtk, + 30 dtk jeda aman."""
    now = time.time()
    try:
        if msg.HasField("reset_at") and msg.reset_at.seconds:
            d = msg.reset_at.seconds - now + 30
            if 60 <= d <= 90000:
                return d
    except Exception:
        pass
    nxt = (int(now // 86400) + 1) * 86400
    return max(nxt - now + 30, 60.0)


def _fmt_rewards(rewards) -> str:
    out = []
    try:
        items = list(rewards)
    except TypeError:
        items = [rewards]
    for r in items:
        try:
            a = r.amount_e18
            amt = ((int(getattr(a, "hi", 0)) << 64) | int(getattr(a, "lo", 0))) / 10 ** 18
            out.append(f"{amt:g} {r.asset_code or r.asset_id}")
        except Exception:
            out.append(str(r).replace("\n", " ").strip())
    return ", ".join(out) if out else "-"


async def claim_faucet(client, stats: Stats, account_id: str) -> bool:
    """Klaim reward harian (UTC) lewat ClaimsService. True = klaim baru sukses.

    Selalu cek status dulu dan hanya klaim kalau AVAILABLE, jadi aman diulang.
    Jadwal berikutnya mengikuti resetAt. Tidak pernah melempar error.
    """
    if not FAUCET or DRY_RUN or stats.faucet_off or time.monotonic() < stats.faucet_next:
        return False
    try:
        from polyester.gen.claims.v1 import claims_pb2 as pb
        if stats.faucet_client is None:
            stats.faucet_client = get_claims_client(client)
            if stats.faucet_client is None:
                stats.faucet_off = True
                log.warning("Faucet: transport SDK tidak ketemu, auto-claim dimatikan.")
                return False
            log.info("Faucet: ClaimsService siap (klaim harian UTC).")
        cc = stats.faucet_client

        st = await asyncio.wait_for(cc.get_daily_claim_status(pb.GetDailyClaimStatusRequest()),
                                    STEP_TIMEOUT)
        state = pb.DailyClaimState.Name(st.state).replace("CLAIM_", "")
        delay = _reset_delay(st)
        if state in ("CLAIMED", "UNAVAILABLE"):
            stats.faucet_next = time.monotonic() + delay
            log.info("Faucet: state %s, cek lagi setelah reset UTC (~%.1f jam).", state, delay / 3600)
            return False
        if state == "PROCESSING":
            stats.faucet_next = time.monotonic() + 60
            log.info("Faucet: klaim sedang diproses, cek lagi 1 mnt.")
            return False
        if state == "PAYOUT_DELAYED":
            stats.faucet_next = time.monotonic() + 900
            log.info("Faucet: payout tertunda (%s), dibayar otomatis. Cek lagi 15 mnt.",
                     st.payout_delay_reason)
            return False
        if state != "AVAILABLE":
            stats.faucet_next = time.monotonic() + FAUCET_RETRY
            log.warning("Faucet: state tidak dikenal (%s), tidak mengklaim.", state)
            return False

        req = pb.ClaimDailyRewardRequest()
        if FAUCET_SUBACCOUNT_ID:
            req.subaccount_id = FAUCET_SUBACCOUNT_ID
        res = await asyncio.wait_for(cc.claim_daily_reward(req), STEP_TIMEOUT)
        stats.faucet_claims += 1
        stats.faucet_next = time.monotonic() + _reset_delay(res)
        log.info("FAUCET berhasil di-claim: %s (masuk Trading balance). Berikutnya setelah reset UTC.",
                 _fmt_rewards(res.rewards))
        return True
    except asyncio.CancelledError:
        raise
    except Exception as e:
        code = _claim_code(e)
        text = f"{code} {err_text(e)}".upper()
        for key, msg in _CLAIM_PERMANENT.items():
            if key in text:
                stats.faucet_off = True
                log.warning("Faucet: %s Auto-claim dimatikan sampai restart. (%s)", msg, err_text(e))
                return False
        if "CLAIM_UNAVAILABLE" in text:
            stats.faucet_next = time.monotonic() + _reset_delay(st) if "st" in locals() else \
                time.monotonic() + FAUCET_RETRY
            log.info("Faucet: belum ada reward hari ini (CLAIM_UNAVAILABLE), tidak diulang cepat.")
            return False
        # rate limit / conflict / outcome tidak pasti / error sementara: JANGAN klaim buru-buru.
        # Siklus berikutnya selalu cek status dulu, jadi tidak ada risiko klaim ganda.
        stats.faucet_next = time.monotonic() + FAUCET_RETRY
        log.warning("Faucet error sementara: %s. Cek status lagi %.0f mnt.", err_text(e), FAUCET_RETRY / 60)
        return False


# ----------------------------------------------------------------------------
# Order
# ----------------------------------------------------------------------------
async def record_fill(client, stats: Stats, lv: Live) -> None:
    """Ambil status akhir order dan catat berapa yang terisi (qty, harga rata-rata, volume)."""
    try:
        res = await client.orders.get(key=ClientOrderId(lv.coid), include_execution_history=False)
    except PolyesterError as e:
        log.debug("get %s gagal: %s", lv.coid, err_text(e))
        return
    o = res.order
    if o is None:
        return
    scale = client.catalogs.base_quantity_scale_for_symbol(lv.symbol)
    cum = Decimal(0)
    if o.cum_qty is not None and scale is not None:
        cum = o.cum_qty.as_decimal(scale)
    if cum > 0:
        avg = real(o.avg_px) if o.avg_px is not None else Decimal(lv.ticks) / PRICE_DIVISOR
        stats.fills += 1
        # Volume selalu dicatat dalam USDT supaya pair berquote BTC/USDC tidak
        # mencampur satuan di ringkasan.
        qpx = price_in_usdt(lv.symbol.partition("-")[2], LAST_REFS) or Decimal(1)
        stats.volume += cum * avg * qpx
        stats.last_fill[lv.symbol] = time.monotonic()
        log.info("TERISI %s %s %s/%s @ %s (%s)", lv.symbol, lv.side.upper(), fmt(cum), fmt(lv.qty),
                 fmt(avg), o.status)
    else:
        log.info("Order %s %s selesai tanpa fill (%s)", lv.symbol, lv.side.upper(), o.status)


async def cancel_live(client, stats: Stats, bal: dict | None, coid: str) -> bool:
    """Batalkan satu order bot. Dana yang terkunci dikembalikan ke saldo lokal (bal)."""
    lv = stats.live.get(coid)
    if lv is None:
        return False
    if DRY_RUN:
        stats.live.pop(coid, None)
        return True
    try:
        await client.orders.cancel(key=ClientOrderId(coid), symbol=lv.symbol)
    except PolyesterApiError as e:
        # Biasanya sudah terisi/hilang; reconcile siklus berikutnya yang menyimpulkan.
        log.debug("cancel %s: %s", coid, err_text(e))
        return False
    stats.live.pop(coid, None)
    await record_fill(client, stats, lv)   # kalau sempat terisi sebagian, tetap tercatat
    if bal is not None:
        base, _, quote = lv.symbol.partition("-")
        if lv.side == "buy" and quote in bal:
            bal[quote]["available"] += lv.qty * Decimal(lv.ticks) / PRICE_DIVISOR
        elif lv.side == "sell" and base in bal:
            bal[base]["available"] += lv.qty
    return True


async def reconcile(client, stats: Stats) -> None:
    """Order yang sudah tidak terbuka padahal bukan kita batalkan = terisi."""
    own, _ = await list_own_open(client)
    open_ids = {o.client_order_id for o in own}
    for coid in [c for c in stats.live if c not in open_ids]:
        lv = stats.live.pop(coid)
        await record_fill(client, stats, lv)
    orphans = [o for o in own if o.client_order_id not in stats.live]
    if orphans and CANCEL_ON_START and not DRY_RUN:
        n = await cancel_own(client, orphans)
        log.info("Membatalkan %d order bot yang tidak dikenal.", n)


async def sweep_expired(client, stats: Stats) -> int:
    """Batalkan order yang sudah hidup >= BOT_ORDER_TTL detik (nanti dipasang ulang di harga baru)."""
    now, n = time.monotonic(), 0
    for coid, lv in list(stats.live.items()):
        if now - lv.placed_at >= ORDER_TTL:
            n += await cancel_live(client, stats, None, coid)
    if n:
        log.info("%d order kedaluwarsa (>= %ss) diganti.", n, fmt(Decimal(str(ORDER_TTL)), 0))
    return n


async def list_own_open(client) -> tuple[list, int]:
    """Order terbuka milik bot (berawalan 'bot-') dan jumlah order lain di akun."""
    own, foreign, token = [], 0, None
    while True:
        page = await client.orders.list_open(limit=100, page_token=token)
        for o in page.orders:
            if (o.client_order_id or "").startswith(PREFIX):
                own.append(o)
            else:
                foreign += 1
        token = page.next_page_token
        if not token:
            break
    return own, foreign


async def cancel_own(client, own: list) -> int:
    n = 0
    for o in own:
        sym = client.catalogs.symbol_for_symbol_id(o.symbol_id)
        try:
            await client.orders.cancel(key=ClientOrderId(o.client_order_id), symbol=sym)
            n += 1
        except PolyesterApiError as e:
            log.debug("cancel %s dilewati: %s", o.client_order_id, err_text(e))
    return n


_POLICY_MARKERS = ("POLICY", "PERMISSION", "DENY")


def _policy_deny(code: str) -> bool:
    """True kalau kode error berarti API key/subaccount tidak boleh pair ini."""
    return any(m in (code or "").upper() for m in _POLICY_MARKERS)


def deny_side(stats: Stats, pair: Pair, side: str, code: str) -> None:
    """Tandai satu sisi pair ditolak policy: jangan ditembak ulang tiap siklus.

    Bursa mengembalikan ini sebagai `PolyesterApiError` (bukan auth error), jadi
    dulu lolos dari karantina: WLD-USDT dicoba 2x tiap siklus selamanya
    (`gagal buy: ERROR_CODE_API_KEY_MARKET_DENY`). Dikarantina **per sisi**
    karena biasanya hanya satu arah yang ditolak — sisi lain tetap jalan.
    """
    bucket = stats.denied_buy if side == "buy" else stats.denied_sell
    if pair.symbol in bucket:
        return
    bucket[pair.symbol] = code or "DENY"
    log.warning(
        "%s %s: DITOLAK POLICY (%s) — API key tidak boleh trading pair ini. "
        "Sisi %s dilewati sampai bot di-restart. Aktifkan di app "
        "(API key → Permissions) kalau ingin dua sisi.",
        pair.symbol, side.upper(), bucket[pair.symbol], side.upper())


async def place_limit(client, stats: Stats, pair: Pair, side: str, qty: Decimal, ticks: int) -> bool:
    coid = f"{PREFIX}{uuid4().hex[:20]}"
    price = Price.from_ticks(ticks, symbol=pair.symbol)
    label = f"{pair.symbol} {side.upper():4s} qty={fmt(qty)} @ {fmt(real(price))}"
    if DRY_RUN:
        stats.placed += 1
        stats.live[coid] = Live(coid, pair.symbol, side, ticks, qty, time.monotonic())
        log.info("[DRY] %s", label)
        return True
    try:
        res = await client.orders.create(
            symbol=pair.symbol, side=side, order_type="limit", tif="gtc",
            qty=format(qty, "f"), price=price, post_only=True, client_order_id=coid,
        )
        stats.placed += 1
        stats.live[coid] = Live(coid, pair.symbol, side, ticks, qty, time.monotonic())
        log.info("OK   %s (%s)", label, res.status)
        return True
    except PolyesterApiError as e:
        code = str(getattr(e, "code", "") or "")
        if "POST_ONLY_CROSS" in code:
            # Harga book bergerak di antara baca dan kirim: mundur satu tick lalu coba sekali lagi.
            back = ticks - pair.tick_ticks if side == "buy" else ticks + pair.tick_ticks
            if back > 0:
                log.info("%s kena POST_ONLY_CROSS, coba ulang di %s", label,
                         fmt(Decimal(back) / PRICE_DIVISOR))
                return await place_limit(client, stats, pair, side, qty, back)
        if _policy_deny(code):
            deny_side(stats, pair, side, code)
        stats.failed += 1
        stats.reasons[f"gagal {side}: {code or 'error'}"] += 1
        log.warning("GAGAL %s -> %s", label, err_text(e))
        return False
    finally:
        await asyncio.sleep(ORDER_DELAY)


async def place_ioc(client, stats: Stats, pair: Pair, side: str, qty: Decimal, ticks: int) -> bool:
    """Ambil likuiditas sekarang juga: limit IOC di harga touch (bukan market buta)."""
    coid = f"{PREFIX}{uuid4().hex[:20]}"
    price = Price.from_ticks(ticks, symbol=pair.symbol)
    label = f"{pair.symbol} {side.upper():4s} qty={fmt(qty)} @ {fmt(real(price))} IOC"
    if DRY_RUN:
        log.info("[DRY] %s", label)
        return True
    try:
        res = await client.orders.create(
            symbol=pair.symbol, side=side, order_type="limit", tif="ioc",
            qty=format(qty, "f"), price=price, client_order_id=coid,
        )
        stats.takers += 1
        log.info("OK   %s (%s)", label, res.status)
        await record_fill(client, stats, Live(coid, pair.symbol, side, ticks, qty, time.monotonic()))
        stats.last_taker[pair.symbol] = time.monotonic()
        return True
    except PolyesterApiError as e:
        code = str(getattr(e, "code", "") or "")
        if _policy_deny(code):
            deny_side(stats, pair, side, code)
        stats.failed += 1
        log.warning("GAGAL %s -> %s", label, err_text(e))
        return False
    finally:
        await asyncio.sleep(ORDER_DELAY)


async def place_market_sell(client, stats: Stats, pair: Pair, qty: Decimal) -> bool:
    label = f"{pair.symbol} SELL qty={fmt(qty)} MARKET"
    if DRY_RUN:
        log.info("[DRY] %s", label)
        return True
    try:
        res = await client.orders.create(
            symbol=pair.symbol, side="sell", order_type="market", qty=format(qty, "f"),
            max_slippage_bps=SLIPPAGE_BPS, client_order_id=f"{PREFIX}{uuid4().hex[:20]}",
        )
        stats.refills += 1
        log.info("OK   %s (%s)", label, res.status)
        return True
    except PolyesterApiError as e:
        code = str(getattr(e, "code", "") or "")
        if _policy_deny(code):
            deny_side(stats, pair, "sell", code)
        stats.failed += 1
        log.warning("GAGAL %s -> %s", label, err_text(e))
        return False
    finally:
        await asyncio.sleep(ORDER_DELAY)


async def place_market_buy(client, stats: Stats, pair: Pair, qty: Decimal) -> bool:
    """Beli pakai market — dipakai untuk mengisi quote asset yang kosong."""
    label = f"{pair.symbol} BUY  qty={fmt(qty)} MARKET"
    if DRY_RUN:
        log.info("[DRY] %s", label)
        return True
    try:
        res = await client.orders.create(
            symbol=pair.symbol, side="buy", order_type="market", qty=format(qty, "f"),
            max_slippage_bps=SLIPPAGE_BPS, client_order_id=f"{PREFIX}{uuid4().hex[:20]}",
        )
        stats.refills += 1
        log.info("OK   %s (%s)", label, res.status)
        return True
    except PolyesterApiError as e:
        code = str(getattr(e, "code", "") or "")
        if _policy_deny(code):
            deny_side(stats, pair, "buy", code)
        stats.failed += 1
        log.warning("GAGAL %s -> %s", label, err_text(e))
        return False
    finally:
        await asyncio.sleep(ORDER_DELAY)


async def top_of_book(client, symbol: str):
    book = await client.orderbook.get(symbol=symbol, depth=1)
    bid = book.bids[0].price if book.bids else None
    ask = book.asks[0].price if book.asks else None
    return bid, ask


# ----------------------------------------------------------------------------
# Strategi
# ----------------------------------------------------------------------------
def plan_quotes(pair: Pair, bid, ask) -> tuple[int | None, int | None, str]:
    """Pasang harga di dalam spread: join touch atau maju `IMPROVE_TICKS` tick."""
    t = pair.tick_ticks
    bid_t, ask_t = int(bid.ticks), int(ask.ticks)
    if ask_t <= bid_t:
        return None, None, "book menyilang / kosong"
    step = max(0, IMPROVE_TICKS) * t
    buy_t, sell_t = bid_t + step, ask_t - step
    if buy_t >= sell_t or buy_t >= ask_t or sell_t <= bid_t:
        buy_t, sell_t = bid_t, ask_t
    return buy_t, sell_t, ""


def spread_bps(bid_d: Decimal, ask_d: Decimal) -> Decimal:
    mid = (bid_d + ask_d) / 2
    return (ask_d - bid_d) / mid * 10000 if mid > 0 else Decimal(0)


def explain(stats: Stats, key: str, msg: str, *args) -> None:
    """Alasan dilewati: INFO sekali per pair, DEBUG sisanya."""
    if key not in stats.explained:
        stats.explained.add(key)
        log.info(msg, *args)
    else:
        slog("[%s] " + msg, key, *args)


def slog(msg: str, *args) -> None:
    log.log(SKIP.get(), msg, *args)


async def report_pairs(client, pairs, maker_bps) -> None:
    """Tabel kelayakan saat start: spread vs syarat minimum."""
    log.info("Pemindaian pair (spread book vs syarat kuotasi):")
    viable = 0
    for pair in pairs:
        try:
            bid, ask = await top_of_book(client, pair.symbol)
        except PolyesterError as e:
            log.info("  %-12s error: %s", pair.symbol, err_text(e))
            continue
        if bid is None or ask is None:
            log.info("  %-12s orderbook satu sisi/kosong", pair.symbol)
            continue
        bid_d, ask_d = real(bid), real(ask)
        sp = spread_bps(bid_d, ask_d)
        fee = maker_bps.get(pair.symbol, DEFAULT_MAKER_BPS)
        need = 2 * fee + MIN_EDGE_BPS if PROFITABLE_ONLY else MIN_SPREAD_BPS
        ok = sp >= need and ask_d > bid_d
        viable += ok
        log.info("  %-12s bid=%-12s ask=%-12s spread=%6.2f bps | fee maker=%s bps | syarat=%s bps | %s",
                 pair.symbol, fmt(bid_d), fmt(ask_d), sp, fmt(fee, 2), fmt(need, 1),
                 "LAYAK" if ok else "DILEWATI")
    log.info("%d/%d pair akan dikuotasi (mode %s).", viable, len(pairs),
             "cari profit" if PROFITABLE_ONLY else "volume")


async def quote_pair(client, stats, pair, bal, refs, equity, targets, per_asset, maker_bps,
                     budget_usdt: Decimal | None = None) -> None:
    try:
        bid, ask = await top_of_book(client, pair.symbol)
    except PolyesterError as e:
        stats.skipped += 1
        stats.reasons["orderbook error"] += 1
        slog("%s: orderbook error %s", pair.symbol, err_text(e))
        return
    if bid is None or ask is None:
        stats.skipped += 1
        stats.reasons["book satu sisi"] += 1
        explain(stats, f"{pair.symbol}:book", "%s: orderbook satu sisi/kosong, lewati", pair.symbol)
        return

    bid_d, ask_d = real(bid), real(ask)
    sp = spread_bps(bid_d, ask_d)
    fee = maker_bps.get(pair.symbol, DEFAULT_MAKER_BPS)
    need = 2 * fee + MIN_EDGE_BPS if PROFITABLE_ONLY else MIN_SPREAD_BPS
    if sp < need:
        stats.skipped += 1
        stats.reasons["spread < syarat"] += 1
        explain(stats, f"{pair.symbol}:spread",
                "%s: spread %.2f bps < syarat %.2f bps, lewati", pair.symbol, sp, need)
        return

    buy_t, sell_t, why = plan_quotes(pair, bid, ask)
    if buy_t is None:
        stats.skipped += 1
        stats.reasons[why] += 1
        explain(stats, f"{pair.symbol}:plan", "%s: %s", pair.symbol, why)
        return

    mid = (bid_d + ask_d) / 2
    # Equity & min notional dihitung dalam USDT, tapi ukuran order harus dalam
    # satuan quote pair ini (ETH-BTC -> BTC, ETH-USDC -> USDC). Tanpa konversi
    # ini, order di pair berquote BTC jadi ~harga BTC kali terlalu besar.
    quote_px = price_in_usdt(pair.quote, refs)
    if quote_px is None or quote_px <= 0:
        stats.skipped += 1
        stats.reasons["harga quote tidak terbaca"] += 1
        explain(stats, f"{pair.symbol}:quotepx",
                "%s: harga %s tidak terbaca, ukuran order tidak bisa dihitung",
                pair.symbol, pair.quote)
        return
    # Anggaran per order: `budget_usdt` dari pair_budgets() supaya kas dibagi
    # rata ke semua pair berquote sama, bukan dihabiskan pair pertama.
    budget = budget_usdt if budget_usdt is not None else equity * ORDER_PCT / 100
    notional_usdt = max(budget, pair.min_notional * quote_px * Decimal("1.05"))
    notional = notional_usdt / quote_px          # satuan quote pair ini

    # --- pertahankan order yang masih wajar, batalkan yang sudah tidak pas ---
    keep: set[str] = set()
    now = time.monotonic()
    for lv in [v for v in stats.live.values() if v.symbol == pair.symbol]:
        px = Decimal(lv.ticks) / PRICE_DIVISOR
        want_t = buy_t if lv.side == "buy" else sell_t
        want = Decimal(want_t) / PRICE_DIVISOR
        drift = abs(px - want) / mid * 10000 if mid > 0 else Decimal(0)
        age = now - lv.placed_at
        passive = px < ask_d if lv.side == "buy" else px > bid_d
        if passive and age < ORDER_TTL and (drift <= REPRICE_BPS or age < MIN_ORDER_AGE):
            keep.add(lv.side)
        else:
            log.info("%s %s @ %s diganti (target %s, bergeser %.1f bps, umur %.0fs)", pair.symbol,
                     lv.side.upper(), fmt(px), fmt(want), drift, age)
            await cancel_live(client, stats, bal, lv.coid)

    # --- inventory ---
    target = targets.get(pair.base, Decimal(0))
    cur = per_asset.get(pair.base, Decimal(0))
    target = max(target, notional_usdt * 3)
    ratio = cur / target if target > 0 else Decimal(1)
    allow_buy = ratio < 1 + INV_BAND
    allow_sell = ratio > 1 - INV_BAND

    quote_bal = bal[pair.quote]
    base_bal = bal[pair.base]
    placed_any = False

    if "buy" not in keep and allow_buy and pair.symbol not in stats.denied_buy:
        px = Decimal(buy_t) / PRICE_DIVISOR
        qty = pair.size(notional, px, quote_bal["available"] * Decimal("0.98") / px)
        if qty > 0:
            if await place_limit(client, stats, pair, "buy", qty, buy_t):
                quote_bal["available"] -= qty * px
                placed_any = True
        else:
            stats.reasons["saldo quote kurang / min notional"] += 1
            explain(stats, f"{pair.symbol}:buyfund",
                    "%s: tidak bisa beli (quote available=%s, min notional=%s, min qty=%s)",
                    pair.symbol, fmt(quote_bal["available"], 2), fmt(pair.min_notional, 2),
                    fmt(pair.min_qty))

    if "sell" not in keep and allow_sell and pair.symbol not in stats.denied_sell:
        px = Decimal(sell_t) / PRICE_DIVISOR
        qty = pair.size(notional, px, base_bal["available"] * Decimal("0.995"))
        if qty > 0:
            if await place_limit(client, stats, pair, "sell", qty, sell_t):
                base_bal["available"] -= qty
                placed_any = True
        elif base_bal["available"] > 0:
            stats.reasons["saldo base kurang / min qty"] += 1

    # --- volume: ambil likuiditas berkala, tidak menunggu maker kena ---
    if TAKER_AFTER > 0:
        last_taker = stats.last_taker.get(pair.symbol, stats.started_mono)
        if time.monotonic() - last_taker >= TAKER_AFTER:
            await taker_hop(client, stats, pair, bid, ask, bid_d, ask_d, notional, ratio,
                            bal)

    if not placed_any and not keep and TAKER_AFTER <= 0:
        slog("%s: tidak ada order (inventory %.0f%% target, saldo quote %s, base %s)",
             pair.symbol, ratio * 100, fmt(quote_bal["available"], 2), fmt(base_bal["available"]))
        stats.skipped += 1


async def taker_hop(client, stats, pair, bid, ask, bid_d, ask_d, notional, ratio, bal) -> None:
    """Ambil likuiditas seukuran `notional` untuk memastikan ada transaksi."""
    if spread_bps(bid_d, ask_d) > MAX_TAKER_SPREAD_BPS:
        stats.reasons["spread terlalu lebar untuk taker"] += 1
        return
    # Arah utama mengikuti inventory; kalau saldonya tidak cukup, coba arah sebaliknya.
    sides = ("buy", "sell") if ratio < Decimal(1) else ("sell", "buy")
    # Sisi yang ditolak policy tidak perlu dicoba lagi.
    sides = tuple(s for s in sides
                  if pair.symbol not in (stats.denied_buy if s == "buy" else stats.denied_sell))
    if not sides:
        return
    for side in sides:
        if side == "buy":
            px, ticks = ask_d, int(ask.ticks)
            qty = pair.size(notional, px, bal[pair.quote]["available"] * Decimal("0.98") / px)
        else:
            px, ticks = bid_d, int(bid.ticks)
            qty = pair.size(notional, px, bal[pair.base]["available"] * Decimal("0.995"))
        if qty <= 0:
            continue
        # Jangan match dengan order sendiri: batalkan dulu order kita di sisi lawan.
        opposite = [v for v in stats.live.values() if v.symbol == pair.symbol and v.side != side]
        for lv in opposite:
            if not await cancel_live(client, stats, bal, lv.coid):
                return   # belum pasti batal, coba lagi siklus depan
        if opposite:
            await asyncio.sleep(ORDER_DELAY)
        if await place_ioc(client, stats, pair, side, qty, ticks):
            if side == "buy":
                bal[pair.quote]["available"] -= qty * px
            else:
                bal[pair.base]["available"] -= qty
        return
    stats.reasons["saldo kurang untuk taker"] += 1


async def refill_quote(client, stats, pairs, bal, refs, equity, per_asset, targets) -> None:
    """Pastikan tiap quote "kas" punya dana untuk sisi beli.

    Dua hal yang penting di sini:

    * Diukur dari saldo **trading** (bukan `available`). Dana yang sedang
      terkunci di order tetap milik kita — kalau diukur dari `available`,
      bot akan menjual inventori terus-menerus hanya karena ordernya terbuka.
    * Dicek **per quote asset**. Punya banyak BTC tidak membantu pair berquote
      USDT: itu bug lama yang membuat USDT habis (0,71) sementara total quote
      terlihat 33% equity sehingga pendanaan tidak pernah jalan.
    """
    by_symbol = {p.symbol: p for p in pairs}
    # Hanya quote kas utama (USDT, lalu USDC). Mengisi SEMUA quote ke
    # QUOTE_TARGET_PCT berarti menjual inventori berkali-kali hanya demi quote
    # yang pair-nya sedikit (USDC 2 pair, BTC 2 pair) — pemborosan fee taker.
    primary = next((q for q in ("USDT", "USDC") if q in QUOTES and q in bal), None)
    if primary is None:
        return
    for q in (primary,):
        qpx = price_in_usdt(q, refs)
        if qpx is None or qpx <= 0 or q not in bal:
            continue
        have = (bal[q]["total"] - bal[q]["funding"]) * qpx
        if have >= equity * QUOTE_MIN_PCT / 100:
            continue
        need = equity * QUOTE_TARGET_PCT / 100 - have
        if need <= 0:
            continue
        log.info("Kas %s tipis (%s USDT = %.1f%% equity). Perlu menambah ~%s USDT.",
                 q, fmt(have, 2), have / equity * 100 if equity else 0, fmt(need, 2))

        cands = []
        for asset, b in bal.items():
            if asset in CASH:
                continue
            px = price_in_usdt(asset, refs)
            if px is None or b["available"] <= 0:
                continue
            pair = by_symbol.get(f"{asset}-{q}")
            if pair is None:
                continue
            cands.append((b["available"] * px, asset, pair))
        cands.sort(key=lambda c: c[0], reverse=True)

        done = 0
        for value, asset, pair in cands:
            if need <= 1 or done >= REFILL_MAX_ORDERS:
                break
            bid, ask = await top_of_book(client, pair.symbol)
            if bid is None or ask is None:
                continue
            bid_d, ask_d = real(bid), real(ask)
            sp = spread_bps(bid_d, ask_d)
            if sp > MAX_TAKER_SPREAD_BPS:
                log.info("%s: spread %.0f bps terlalu lebar untuk jual cepat, coba aset lain",
                         pair.symbol, sp)
                continue
            sell_value = min(need, value * REFILL_MAX_FRAC)
            # `need` dan `value` dalam USDT; ukuran order harus dalam satuan quote.
            qty = pair.size(sell_value / qpx, bid_d, bal[asset]["available"])
            if qty <= 0:
                continue
            # Jangan jual ke order beli sendiri: batalkan dulu.
            own_buys = [v.coid for v in stats.live.values()
                        if v.symbol == pair.symbol and v.side == "buy"]
            if not all([await cancel_live(client, stats, bal, c) for c in own_buys]):
                continue
            if await place_market_sell(client, stats, pair, qty):
                proceeds = qty * bid_d
                need -= proceeds * qpx
                bal[asset]["available"] -= qty
                bal[pair.quote]["available"] += proceeds * Decimal("0.998")
                done += 1


def pair_budgets(bal, refs, equity, pairs) -> dict[str, Decimal]:
    """Anggaran per order (USDT) untuk tiap quote asset.

    Kalau semua pair memakai `ORDER_PCT` apa adanya, pair pertama menghabiskan
    kas dan pair terakhir tidak kebagian — persis yang terlihat di log
    (`quote available=0.71` lalu 8 pair terakhir "tidak bisa beli"). Anggaran
    dibagi rata ke jumlah pair berquote itu, dibatasi `ORDER_PCT`.
    """
    base = equity * ORDER_PCT / 100
    out: dict[str, Decimal] = {}
    for q in QUOTES:
        if q not in bal:
            continue
        qpx = price_in_usdt(q, refs)
        if qpx is None or qpx <= 0:
            continue
        n = sum(1 for p in pairs if p.quote == q)
        if n <= 0:
            continue
        cash = bal[q]["available"] * qpx
        out[q] = min(base, cash * Decimal("0.95") / n)
    return out


async def ensure_quote_balances(client, stats, pairs, bal, refs, equity) -> None:
    """Isi quote asset yang masih kosong (USDC, BTC, ...) memakai USDT.

    Kenapa perlu: sisi beli sebuah pair butuh saldo di quote-nya sendiri,
    sedangkan deposit dan reward faucet masuk sebagai USDT. Tanpa langkah ini
    pair berquote USDC/BTC akan "dilewati" terus walaupun spread-nya bagus.
    Beli sekali seukuran BOT_ORDER_PCT equity per quote asset, lalu siklus
    berikutnya pair itu sudah bisa dikuotasi dua sisi.
    """
    if DRY_RUN or not BOOTSTRAP_QUOTE:
        return
    usdt = bal.get("USDT", {}).get("available", Decimal(0))
    if usdt <= 0:
        return
    by_symbol = {p.symbol: p for p in pairs}
    budget_usdt = equity * ORDER_PCT / 100
    for q in QUOTES:
        if q == "USDT":
            continue
        if bal.get(q, {}).get("available", Decimal(0)) > 0:
            continue
        pair = by_symbol.get(f"{q}-USDT")
        if pair is None:
            continue
        if usdt < budget_usdt:
            return
        try:
            bid, ask = await top_of_book(client, pair.symbol)
        except PolyesterError as e:
            slog("Bootstrap %s: gagal baca book (%s)", q, err_text(e))
            continue
        if bid is None or ask is None:
            continue
        ask_d = real(ask)
        if spread_bps(real(bid), ask_d) > MAX_TAKER_SPREAD_BPS:
            continue
        qty = pair.size(budget_usdt, ask_d, usdt * Decimal("0.98") / ask_d)
        if qty <= 0:
            continue
        # Jangan match dengan order jual sendiri di pair sumber.
        own = [v.coid for v in stats.live.values() if v.symbol == pair.symbol and v.side == "sell"]
        if not all([await cancel_live(client, stats, bal, c) for c in own]):
            continue
        if await place_market_buy(client, stats, pair, qty):
            spent = qty * ask_d
            usdt -= spent
            bal["USDT"]["available"] -= spent
            bal[q]["available"] += qty
            log.info("Bootstrap %s: beli %s %s (%s USDT) supaya pair berquote %s bisa membeli.",
                     q, fmt(qty), q, fmt(spent, 2), q)


# ----------------------------------------------------------------------------
# Loop utama per akun
# ----------------------------------------------------------------------------
def load_pairs(client) -> list[Pair]:
    rows = (client.catalogs.spot_config or {}).get("pairs") or []
    pairs = []
    for r in rows:
        if not isinstance(r, dict) or not r.get("symbol"):
            continue
        p = Pair(r)
        if not p.tradable():
            log.info("%s dilewati: status katalog %s", p.symbol, p.raw_status or "-")
            continue
        pairs.append(p)
    if PAIRS_FILTER:
        pairs = [p for p in pairs if p.symbol in set(PAIRS_FILTER)]
    return pairs


async def load_maker_fees(client) -> dict[str, Decimal]:
    out: dict[str, Decimal] = {}
    try:
        res = await client.fees.get_spot_fee_rates()
        for r in res.fee_rates:
            if r.symbol and r.maker_fee_rate_percent:
                out[r.symbol] = Decimal(r.maker_fee_rate_percent) * 100
    except Exception as e:
        log.warning("Tarif fee tidak terbaca (%s), pakai default %s bps", err_text(e), DEFAULT_MAKER_BPS)
    return out


async def run_account(client, account_name: str, account_id: str = "") -> bool:
    """Jalankan bot untuk satu akun. True = berhenti disengaja, False = perlu restart."""
    ACCT.set(account_name)
    stats = Stats()
    await asyncio.wait_for(client.wait_for_catalogs(), STEP_TIMEOUT)

    all_pairs = load_pairs(client)
    if ALL_QUOTES:
        found = sorted({p.quote for p in all_pairs}, key=lambda q: (q != "USDT", q != "USDC", q))
        if found and found != QUOTES:
            QUOTES[:] = found
        log.info("BOT_QUOTES=ALL -> %d quote dipakai: %s", len(QUOTES), ", ".join(QUOTES) or "-")
    pairs = [p for p in all_pairs if p.quote in QUOTES]
    if not pairs:
        log.error("Tidak ada pair berquote %s.", "/".join(QUOTES) or "(kosong)")
        return False
    assets = {a for p in pairs for a in (p.base, p.quote)}
    maker_bps = await load_maker_fees(client)
    if maker_bps:
        vals = list(maker_bps.values())
        log.info("Fee maker terbaca untuk %d pair: %s - %s bps", len(vals), fmt(min(vals), 2),
                 fmt(max(vals), 2))
    else:
        log.warning("Fee maker tidak terbaca, memakai default %s bps.", DEFAULT_MAKER_BPS)
    log.info("Mulai. dry_run=%s | %d pair | quote=%s | order=%s%% equity | mode=%s | spread min=%s bps | faucet=%s",
             DRY_RUN, len(pairs), ",".join(QUOTES) or "-", ORDER_PCT,
             "profit" if PROFITABLE_ONLY else "volume",
             fmt(MIN_SPREAD_BPS, 1), "on" if FAUCET else "off")

    own, foreign = await list_own_open(client)
    if own:
        log.info("Ada %d order bot lama terbuka.%s", len(own), "" if CANCEL_ON_START else " (tidak dibatalkan)")
        if CANCEL_ON_START and not DRY_RUN:
            n = await cancel_own(client, own)
            log.info("Dibatalkan: %d order.", n)
            await asyncio.sleep(1)
    if foreign:
        log.info("Ada %d order lain di akun (bukan milik bot) -> tidak disentuh.", foreign)

    # Claim faucet SEBELUM cek equity: akun kosong tetap bisa start setelah claim.
    if await claim_faucet(client, stats, account_id):
        await asyncio.sleep(3)

    refs = await fetch_refs(client)
    bal = await fetch_balances(client, assets)
    equity0, per_asset0 = portfolio_value(bal, refs)
    if equity0 <= 0:
        log.error("Equity 0 / harga acuan tidak terbaca. Cek saldo dan catalog.")
        return False
    funding_idle = {a: b["funding"] for a, b in bal.items() if b["funding"] > 0}
    if funding_idle:
        log.warning("Dana di bucket FUNDING (tidak bisa dipakai order spot): %s. "
                    "Pindahkan funding -> trading (internal transfer) di aplikasi.",
                    ", ".join(f"{a}={fmt(v, 2)}" for a, v in sorted(funding_idle.items())))
    unvalued = [a for a in assets if a not in per_asset0]
    if unvalued:
        log.warning("Aset tanpa harga acuan (tidak dihitung): %s", ", ".join(sorted(unvalued)))
    targets = {a: v for a, v in per_asset0.items() if a not in CASH}
    log.info("Equity awal: %s USDT. Target inventory: %s", fmt(equity0, 2),
             ", ".join(f"{a}={fmt(v, 1)}" for a, v in sorted(targets.items(), key=lambda kv: -kv[1])[:8])
             or "-")
    tradable = sum((bal[q]["available"] * price_in_usdt(q, refs) for q in QUOTES if q in bal
                    and price_in_usdt(q, refs) is not None), Decimal(0))
    log.info("Saldo quote siap pakai: %s USDT.", fmt(tradable, 2))

    await report_pairs(client, pairs, maker_bps)

    prev_equity = equity0
    cycle = bad_cycles = fails = 0
    done = False   # True hanya untuk berhenti yang memang diminta lewat setting
    try:
        while MAX_CYCLES == 0 or cycle < MAX_CYCLES:
            cycle += 1
            SKIP.set(logging.INFO if cycle == 1 or cycle % 10 == 0 else logging.DEBUG)
            stats.reasons.clear()
            log.info("=== Siklus %d ===", cycle)
            try:
                placed0, failed0 = stats.placed, stats.failed

                claimed = await claim_faucet(client, stats, account_id)
                if claimed:
                    await asyncio.sleep(3)

                await asyncio.wait_for(reconcile(client, stats), STEP_TIMEOUT)
                if await asyncio.wait_for(sweep_expired(client, stats), STEP_TIMEOUT):
                    await asyncio.sleep(0.5)

                refs = await asyncio.wait_for(fetch_refs(client), STEP_TIMEOUT)
                bal = await asyncio.wait_for(fetch_balances(client, assets), STEP_TIMEOUT)
                equity, per_asset = portfolio_value(bal, refs)
                if claimed:
                    # Deposit faucet bukan profit: geser baseline supaya PnL / batas rugi tidak ketipu.
                    equity0 += equity - prev_equity
                    idle = {a: b["funding"] for a, b in bal.items() if b["funding"] > 0}
                    if idle:
                        log.warning("Dana faucet mungkin masuk ke FUNDING (tidak terpakai order): %s",
                                    ", ".join(f"{a}={fmt(v, 2)}" for a, v in sorted(idle.items())))
                prev_equity = equity
                pnl = equity - equity0
                pnl_pct = pnl / equity0 * 100
                quote_total = sum((per_asset.get(q, Decimal(0)) for q in QUOTES), Decimal(0))
                log.info("Equity %s USDT | PnL %+.2f (%+.2f%%) | quote %s (%.0f%%)",
                         fmt(equity, 2), pnl, pnl_pct, fmt(quote_total, 2),
                         quote_total / equity * 100 if equity else 0)
                if MAX_DRAWDOWN_PCT > 0 and pnl_pct <= -MAX_DRAWDOWN_PCT:
                    log.error("Batas rugi %s%% tercapai (%+.2f%%). Bot berhenti.", MAX_DRAWDOWN_PCT, pnl_pct)
                    done = True
                    break

                try:
                    await asyncio.wait_for(
                        refill_quote(client, stats, pairs, bal, refs, equity, per_asset, targets),
                        STEP_TIMEOUT)
                except (PolyesterError, asyncio.TimeoutError) as e:
                    log.warning("Pendanaan gagal: %s", err_text(e))

                try:
                    await asyncio.wait_for(
                        ensure_quote_balances(client, stats, pairs, bal, refs, equity),
                        STEP_TIMEOUT)
                except (PolyesterError, asyncio.TimeoutError) as e:
                    log.warning("Bootstrap quote gagal: %s", err_text(e))

                # Anggaran dibagi rata per quote asset, dihitung sekali per
                # siklus supaya pair terakhir tidak kehabisan kas.
                budgets = pair_budgets(bal, refs, equity, pairs)
                for pair in pairs:
                    if pair.symbol in stats.denied:
                        continue
                    try:
                        await asyncio.wait_for(
                            quote_pair(client, stats, pair, bal, refs, equity, targets,
                                       per_asset, maker_bps, budgets.get(pair.quote)),
                            STEP_TIMEOUT)
                    except PolyesterAuthError as e:
                        code = str(getattr(e, "code", "") or "")
                        if any(k in code for k in ("POLICY", "PERMISSION", "DENY")):
                            # Permanen untuk sesi ini: jangan tembak ulang tiap siklus.
                            stats.denied[pair.symbol] = code or "AUTH_DENIED"
                            log.warning(
                                "%s: DITOLAK POLICY (%s) — API key/subaccount tidak boleh "
                                "trading pair ini. Dilewati sampai bot di-restart. Aktifkan di "
                                "app (API key → Permissions / subaccount policy) atau batasi "
                                "lewat BOT_PAIRS.", pair.symbol, code)
                        else:
                            stats.failed += 1
                            log.warning("%s: auth error -> %s", pair.symbol, err_text(e))
                    except PolyesterError as e:
                        stats.failed += 1
                        log.warning("%s: error -> %s", pair.symbol, err_text(e))
                    except Exception as e:  # bug/edge case: jangan matikan seluruh akun
                        stats.failed += 1
                        stats.reasons["error internal"] += 1
                        log.warning("%s: error tak terduga -> %s", pair.symbol, err_text(e))

                if stats.denied and len(stats.denied) >= len(pairs):
                    log.error("Semua %d pair ditolak policy API key (%s). Bot berhenti — "
                              "periksa izin Spot trading / daftar market pada API key.",
                              len(pairs), ", ".join(sorted(stats.denied)[:5]))
                    break

                if stats.reasons:
                    top = ", ".join(f"{k}={v}" for k, v in stats.reasons.most_common(4))
                    log.info("Alasan dilewati: %s", top)

                if stats.failed > failed0 and stats.placed == placed0:
                    bad_cycles += 1
                    if MAX_ERRORS > 0 and bad_cycles >= MAX_ERRORS:
                        log.error("%d siklus beruntun semua order gagal. Bot berhenti.", bad_cycles)
                        break
                else:
                    bad_cycles = 0
                log.info("Ringkasan: %s", stats.line())
                fails = 0
            except asyncio.CancelledError:
                raise
            except PolyesterAuthError as e:
                log.error("Autentikasi ditolak: %s. Periksa API key/private key. Bot berhenti.", err_text(e))
                break
            except PolyesterError as e:
                fails += 1
                wait = getattr(e, "retry_after", None)
                wait = min(max(float(wait), 1.0), 120.0) if wait else min(60.0, 5.0 * 2 ** min(fails - 1, 6))
                log.warning("Siklus %d terganggu: %s | order yang ada dibiarkan, coba lagi %.0f detik "
                            "(gangguan beruntun %d%s)",
                            cycle, err_text(e), wait, fails, f"/{MAX_CYCLE_FAILS}" if MAX_CYCLE_FAILS else "")
                if MAX_CYCLE_FAILS > 0 and fails >= MAX_CYCLE_FAILS:
                    log.error("Gangguan beruntun mencapai batas. Bot berhenti.")
                    break
                await asyncio.sleep(wait)
                continue
            except Exception as e:   # timeout / error jaringan di luar SDK: jangan mati
                fails += 1
                log.warning("Siklus %d error: %s | coba lagi", cycle, err_text(e))
                if MAX_CYCLE_FAILS > 0 and fails >= MAX_CYCLE_FAILS:
                    break
                await asyncio.sleep(min(60.0, 5.0 * 2 ** min(fails - 1, 6)))
                continue
            await asyncio.sleep(CYCLE_DELAY)
        else:
            done = True   # BOT_MAX_CYCLES tercapai
    finally:
        if not DRY_RUN:
            try:
                for coid in list(stats.live):
                    await asyncio.wait_for(cancel_live(client, stats, None, coid), 10)
                own, _ = await asyncio.wait_for(list_own_open(client), 15)
                n = await asyncio.wait_for(cancel_own(client, own), 30)
                log.info("Cleanup: %d order bot dibatalkan.", n)
            except Exception as e:
                log.warning("Cleanup gagal: %s", err_text(e))
        try:
            refs = await asyncio.wait_for(fetch_refs(client), 15)
            bal = await asyncio.wait_for(fetch_balances(client, assets), 15)
            equity, _ = portfolio_value(bal, refs)
            log.info("SELESAI. Equity akhir %s USDT (awal %s) = %+.2f%% | %s",
                     fmt(equity, 2), fmt(equity0, 2), (equity - equity0) / equity0 * 100, stats.line())
        except Exception:
            pass
    return done


async def main() -> None:
    setup_logging()
    accounts = load_accounts()
    if not accounts:
        log.error("Tidak ada akun ditemukan. Isi POLYESTER_API_KEY_ID_1, "
                  "POLYESTER_API_PRIVATE_KEY_1, POLYESTER_ACCOUNT_ID_1 di .env")
        return

    log.info("Menjalankan %d akun secara paralel...", len(accounts))
    for acc in accounts:
        log.info("  %-6s account_id=%s key=%s…%s", acc["name"], acc["account_id"],
                 acc["api_key_id"][:6], acc["api_key_id"][-4:])
    if len({a["account_id"] for a in accounts}) != len(accounts):
        log.warning("Ada account_id yang sama di lebih dari satu worker; "
                    "mereka akan saling membatalkan order.")

    async def run_one(acc: dict):
        ACCT.set(acc["name"])
        delay = RESTART_DELAY
        while True:
            began = time.monotonic()
            try:
                kwargs = {
                    "environment": POLYESTER_TESTNET_ENVIRONMENT,
                    "api_key_id": acc["api_key_id"],
                    "api_private_key": acc["api_private_key"],
                    "default_account_id": acc["account_id"],
                }
                if API_URL:
                    kwargs["api_url"] = API_URL
                if WS_URL:
                    kwargs["ws_url"] = WS_URL
                async with AsyncPolyester(**kwargs) as client:
                    if await run_account(client, acc["name"], acc["account_id"]):
                        return
            except Exception as e:
                log.error("Akun %s error: %s", acc["name"], err_text(e))
            if time.monotonic() - began > 600:
                delay = RESTART_DELAY   # sempat jalan lama: reset jeda
            log.warning("Akun %s dijalankan ulang dalam %.0f detik.", acc["name"], delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 300.0)

    loop = asyncio.get_running_loop()
    task = asyncio.gather(*(run_one(acc) for acc in accounts))
    stopping = False

    def stop() -> None:
        nonlocal stopping
        if not stopping:
            stopping = True
            log.info("Sinyal berhenti diterima, membatalkan order...")
            task.cancel()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop)
        except NotImplementedError:   # Windows
            pass
    try:
        await task
    except asyncio.CancelledError:
        log.info("Bot dihentikan.")


def single_instance():
    """Cegah dua bot jalan bersamaan (mis. screen lama + service): saling membatalkan order."""
    try:
        import fcntl
    except ImportError:   # Windows
        return None
    f = open(LOCK_FILE, "a")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        raise SystemExit("Bot lain masih jalan di folder ini. Matikan dulu (cek: screen -ls, ps aux).")
    return f


if __name__ == "__main__":
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, signal.SIG_IGN)   # SSH/terminal putus: tetap jalan
    _lock = single_instance()
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nDihentikan oleh user.")
