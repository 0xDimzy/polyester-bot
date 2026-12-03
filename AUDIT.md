# Audit teknis: kenapa versi lama tidak pernah membeli

Dokumen ini menjelaskan temuan audit pada skrip lama dan perubahan yang
dilakukan di `bot.py`. Untuk cara menjalankan bot, lihat
[README.md](README.md) atau [INSTALASI.md](INSTALASI.md).

## Ringkasan: bukan API-nya yang salah

Setiap pemanggilan SDK di skrip lama sudah dicocokkan dengan source
`polyester-sdk 0.6.2`:

| Pemanggilan | Status |
| --- | --- |
| `AsyncPolyester(environment=..., api_url=..., ws_url=..., api_key_id=..., api_private_key=..., default_account_id=...)` | valid |
| `orders.create(symbol, side, order_type, tif, qty, price, post_only, client_order_id)` | valid |
| `orders.create(..., order_type="market", max_slippage_bps=...)` | valid |
| `orders.cancel(key=ClientOrderId(...), symbol=...)` | valid |
| `orders.get(key=..., include_execution_history=False)` | valid |
| `orders.list_open(limit=, page_token=)` → `.orders`, `.next_page_token` | valid |
| `orderbook.get(symbol=, depth=)` | valid |
| `balances.list()` → `AssetBalance.{asset_id,trading,funding,reserved,available}` (u128, skala 1e18) | valid |
| `catalogs.ledger_id_for_asset / base_quantity_scale_for_symbol / symbol_for_symbol_id` | valid |
| `fees.get_spot_fee_rates()` → `maker_fee_rate_percent` (persen → `×100` = bps) | valid |
| `Price.from_ticks(ticks, symbol=...)` | valid |

Tidak ada signature yang berubah. Masalahnya ada di **aritmatika harga dan
ukuran order**.

## Temuan utama

### 1. Syarat spread 40 bps vs spread nyata 1–12 bps → tidak ada order sama sekali

`plan_quotes()` lama memakai `half = (maker_bps + MIN_EDGE_BPS) / 10000`
= `(2 + 10) / 10000` = 20 bps, lalu:

```python
want_bid = ref * (1 - half)      # 20 bps di bawah mid
if want_bid > best_bid: ...      # baru dipasang kalau menembus best bid
```

Artinya bot hanya mau membeli kalau **spread > 2 × 20 bps = 40 bps**.

Snapshot book testnet (6 Nov 2026, BTC ≈ 76.164):

```
ARB-USDT   spread 11.83 bps
AVAX-USDT  spread  6.00 bps
BTC-USDT   spread  1.25 bps
ETH-USDT   spread  8.08 bps
SOL-USDT   spread  4.44 bps
... semua 25 market: 1.20 - 11.83 bps
```

Rumus lama dijalankan ulang terhadap 25 market itu: **0 dari 25 pair
menghasilkan order**. `buy` dan `sell` dua-duanya `None`, jadi tidak pernah ada
order beli (atau jual) yang dikirim ke API. Log-nya pun hanya muncul di siklus
1 dan tiap 10 siklus (level `DEBUG`), sehingga dari luar terlihat seperti bot
"diam / gak jalan" tanpa error.

### 2. Ukuran order bisa di bawah minimum → order tidak pernah dibuat

Semua pair punya `minNotionalQuote = 5` USDT. Skrip lama:

```python
notional = max(equity * 1.5 / 100, min_notional * 2)   # hanya untuk target
qty = floor_step(min(notional, quote_avail * 0.95) / px, step)
```

`max(..., min_notional*2)` cuma dipakai untuk menghitung *target inventory*,
bukan ukuran order. Kalau `equity × 1.5% < 5` (equity < ±333 USDT), `qty` jadi
terlalu kecil, `pair.ok_size()` gagal, dan order **tidak pernah dikirim** —
tanpa error, hanya baris log "margin ada tapi tidak ada order".

Sekarang `Pair.size()` menaikkan qty ke `min_qty` / `min_notional` bila perlu,
dan menolak order yang tetap tidak memenuhi syarat.

### 3. Saldo `funding` dianggap tidak ada (dan equity salah hitung)

`balances.list()` mengembalikan `funding` dan `trading` terpisah. Order spot
hanya memakai bucket **trading** (`available`). Skrip lama:

```python
"total": Decimal(bal.trading) / LEDGER_SCALE     # funding tidak dihitung
```

Dua akibat:

* equity terlalu kecil (kalau dana masih di funding), dan
* order beli ditolak `INSUFFICIENT_FUNDS` walaupun UI menunjukkan saldo.

Deposit baru masuk ke **funding**; harus ditransfer funding → trading dulu.
Bot versi baru menjumlahkan keduanya untuk equity dan memberi peringatan
eksplisit kalau ada dana nyangkut di funding.

### 4. Order post-only bisa kena `POST_ONLY_CROSS`

Harga dihitung dari book yang dibaca beberapa ratus ms sebelumnya. Kalau book
bergerak, order post-only ditolak `ERROR_CODE_POST_ONLY_CROSS`. Versi baru
mencoba ulang satu tick menjauh dari market.

### 5. Log alasan tidak terlihat

Alasan "dilewati" memakai level `DEBUG` hampir sepanjang waktu. Versi baru
mencatat alasan pertama per pair di level `INFO` dan menutup tiap siklus dengan
ringkasan `Alasan dilewati: ...`.

## Yang diubah di `bot.py`

* **Kuotasi di dalam spread**: join `best_bid` / `best_ask` (opsional
  `BOT_IMPROVE_TICKS=1` untuk maju satu tick). Tidak lagi menuntut edge 20 bps.
* **Syarat spread eksplisit**: `BOT_MIN_SPREAD_BPS` (default `0` = selalu
  kuotasi selama ada book). `BOT_PROFITABLE_ONLY=1` mengembalikan syarat
  `2×fee + BOT_MIN_EDGE_BPS` kalau memang mau cari profit, bukan volume.
* **Sizing aman**: menghormati `step_size`, `min_qty_base`,
  `min_notional_quote`, `max_order_notional_quote`, dan saldo yang benar-benar
  `available`.
* **Equity** = `trading + funding`, plus peringatan dana di funding.
* **Retry `POST_ONLY_CROSS`** satu tick.
* **Taker berkala** `BOT_TAKER_AFTER` (default 45 s, dulu 300 s): tiap pair
  mengambil likuiditas secara berkala, tidak menunggu maker kena lebih dulu,
  supaya volume tidak pernah berhenti. Set `0` kalau tidak mau mengambil
  likuiditas.
* **Isolasi error per pair**: satu pair error tidak mematikan akun.
* **Karantina policy**: pair yang ditolak `ERROR_CODE_POLICY_MARKET_DENY`
  dilewati sampai restart, tidak ditembak ulang tiap siklus.
* **Multi quote** `BOT_QUOTES=ALL`: quote diambil dari katalog (USDT, USDC,
  BTC, ...), bukan daftar hardcode. Ukuran order dikonversi ke satuan quote
  masing-masing pair.
* **Bootstrap quote** `BOT_BOOTSTRAP_QUOTE=1`: quote asset yang masih nol
  dibeli sekali dengan USDT supaya sisi beli pair itu jalan.
* **Ringkasan alasan** tiap siklus, jadi kelihatan kenapa order tidak dipasang.
* `sweep_expired` + `reconcile` tetap seperti aslinya (sudah benar).

## Catatan versi lanjutan

Enam bug yang baru ketahuan saat dipakai di akun sungguhan, bukan saat audit:

1. **Status katalog** — SDK (jalur Connect) mengembalikan `PAIR_STATUS_ENABLED`,
   bukan `ENABLED`. Filter allowlist yang ketat membuang 25/25 pair dan bot
   berhenti dengan "Tidak ada pair berquote". Sekarang status dinormalkan dan
   yang ditolak hanya `DISABLED/HALT/SUSPEND/DELIST/PAUSED/CLOSED/UNSPECIFIED`.
2. **Policy market** — API key bisa dibatasi per market. Karantina versi
   pertama hanya menangkap `PolyesterAuthError`, sedangkan bursa mengirim
   `PolyesterApiError` ber-code `ERROR_CODE_API_KEY_MARKET_DENY`. Hasilnya pair
   itu dicoba **2x tiap siklus selamanya** dan muncul sebagai
   `gagal buy: ERROR_CODE_API_KEY_MARKET_DENY=1` di setiap ringkasan. Sekarang
   deteksinya di level `place_limit` / `place_ioc` / `place_market_*` dan
   dikarantina **per sisi** — biasanya hanya satu arah yang ditolak
   (`WLD-USDT`: jual jalan, beli ditolak), jadi mengarantina seluruh pair akan
   membuang volume yang masih bisa didapat.
3. **Taker bisa match dengan order sendiri** — lihat bagian di bawah, ini yang
   paling merugikan.
4. **`run_account()` berhenti karena satu request menggantung** — dulu satu
   `await` yang tidak pernah selesai membekukan seluruh worker tanpa error.
   Sekarang tiap langkah dibungkus `asyncio.wait_for(..., BOT_STEP_TIMEOUT)`.
5. **Notional USDT dipakai mentah sebagai satuan quote** — muncul begitu quote
   diperluas ke BTC. Lihat bagian di bawah.
6. **Kas habis di pair pertama + pendanaan buta per-quote** — muncul di log VPS
   saat 19 pair berquote USDT memperebutkan kas 33% equity. Lihat bagian 6.

### 3. Taker memangsa order sendiri (wash trade)

`taker_hop()` lama mengirim IOC di sisi lawan **tanpa membatalkan order
post-only kita yang sedang berdiri di sisi itu**. Urutannya:

```
book: bid 100.0  |  ask 100.1
kita punya: BUY post-only @ 100.0   (menunggu kena)
taker_hop() kirim: SELL IOC @ 100.0  ← match dengan BUY kita sendiri
```

Akibatnya volume tercatat, tapi itu **transaksi dengan diri sendiri**: kena fee
di dua sisi sekaligus (maker 10 bps di order yang berdiri, taker 15 bps di IOC),
tidak ada pihak lain yang terlibat, dan dari sisi bursa pola seperti ini justru
yang dicari sistem anti-wash-trading. `refill_quote()` punya masalah sama:
`market sell` bisa menghantam order beli kita sendiri.

Perbaikan: sebelum mengirim IOC, order kita di sisi lawan dibatalkan dulu
(`cancel_live`), tunggu `ORDER_DELAY`, baru kirim. Kalau pembatalan belum pasti
berhasil, taker **dibatalkan** untuk siklus itu — lebih baik kehilangan satu
putaran volume daripada wash trade. Arah taker juga sekarang mencoba sisi
sebaliknya kalau saldo sisi utama tidak cukup.

### 4. Faucet mengacaukan PnL

Reward harian masuk ke **trading balance**, jadi equity naik mendadak. Tanpa
penyesuaian, kenaikan itu terbaca sebagai profit dan — lebih berbahaya — kalau
`BOT_MAX_DRAWDOWN_PCT` diisi, `equity0` yang basi membuat batas rugi salah
hitung. Sekarang setelah klaim berhasil, `equity0` digeser sebesar perubahan
equity pada siklus itu, sehingga deposit faucet netral terhadap PnL.

Catatan teknis integrasinya: `ClaimsServiceClient` tidak diekspos langsung oleh
`AsyncPolyester`. Klien dibuat lewat transport SDK yang sudah membawa tanda
tangan API key:

```python
transport.create_auth_client(ClaimsServiceClient)
```

`transport` dicari dari `client.balances` / `client.orders` / `client` (atribut
`_transport` atau `transport`) yang punya `create_auth_client`. Kalau tidak
ketemu, auto-claim dimatikan dengan peringatan — trading tetap jalan.

### 5. Notional USDT dipakai mentah sebagai satuan quote

Selama bot hanya mengkuotasi pair berquote USDT, `equity * ORDER_PCT / 100`
kebetulan sudah dalam satuan yang benar. Begitu quote diperluas ke USDC dan BTC
(`BOT_QUOTES=ALL`), angka USDT itu dipakai apa adanya sebagai jumlah **quote**:

```
equity 2.000 USDT, ORDER_PCT 3%  ->  notional = 60
ETH-BTC, harga 0,0294 BTC/ETH
qty = 60 / 0,0294 = 2.041 ETH  ->  2.041 x 0,0294 = 0,06 BTC = 4.560 USDT
```

Untuk ETH-BTC selisihnya "cuma" ~76x. Untuk pair yang harganya dinyatakan
hampir 1 BTC, hasilnya jadi ~60 BTC — pasti ditolak `INSUFFICIENT_FUNDS`, atau
lebih buruk: lolos sebagian dan menghabiskan saldo.

Perbaikan: anggaran tetap dihitung dalam USDT, lalu dibagi
`price_in_usdt(pair.quote, refs)` sebelum masuk `Pair.size()`:

```python
notional_usdt = max(equity * ORDER_PCT / 100, pair.min_notional * quote_px * 1.05)
notional      = notional_usdt / quote_px      # satuan quote pair ini
```

`min_notional_quote` juga dikalikan `quote_px` karena nilainya memang dalam
satuan quote (`ETH-BTC` = `0,0001` BTC, bukan 0,0001 USDT). `refill_quote()`
kena bug yang sama (jual aset untuk menambah quote) dan sudah diperbaiki dengan
cara serupa. Volume di `record_fill()` dinormalkan ke USDT supaya ringkasan
tidak mencampur satuan BTC dan USDT.

**Catatan operasional:** memperluas quote belum cukup. Sisi beli butuh saldo di
quote pair itu sendiri, sedangkan deposit dan reward faucet masuk sebagai USDT —
tanpa langkah tambahan, pair berquote BTC/USDC tetap "dilewati" walau
spread-nya bagus. `ensure_quote_balances()` (`BOT_BOOTSTRAP_QUOTE=1`) membeli
quote yang masih nol sekali seukuran `BOT_ORDER_PCT` equity, memakai market buy
di `{quote}-USDT`, setelah membatalkan order jual sendiri di pair itu.

### 6. Kas habis di pair pertama, dan pendanaan buta per-quote

Gejala dari log VPS: `quote available=0.71` lalu 8 pair terakhir
"tidak bisa beli", padahal ringkasan equity mencetak `quote 592 (33%)`.

Dua sebab terpisah:

1. **Ukuran order tidak pernah menyesuaikan kas.** `notional = equity ×
   ORDER_PCT / 100` dipakai untuk *setiap* pair. Dengan 19 pair berquote USDT
   dan `ORDER_PCT=3`, kebutuhan sisi beli = 57% equity, sedangkan kas hanya
   33%. Pair pertama menghabiskan USDT, pair ke-12 dan seterusnya dapat nol.
2. **`refill_quote()` menjumlahkan semua quote dan memakai `available`.**
   592 USDT (sebagian berupa BTC/USDC) dianggap aman karena di atas 8% equity,
   padahal USDT tinggal 0,71 — dan USDC/BTC tidak bisa dipakai membeli pair
   berquote USDT. Memakai `available` juga salah arah: dana yang terkunci di
   order tetap milik kita, jadi angka itu selalu rendah saat order terbuka.

Perbaikan: `pair_budgets()` menghitung anggaran per order per quote asset
(`min(ORDER_PCT, kas × 0,95 / jumlah pair berquote itu)`), dan `refill_quote()`
sekarang dicek **per quote kas** memakai saldo **trading** (`total − funding`),
bukan `available`. Efeknya di tes: kas 120 USDT untuk 4 pair → 4/4 pair tetap
dapat order beli, 28,50 USDT masing-masing, total 113,99.

## Mode volume nonstop: apa yang membuatnya tidak berhenti

Versi awal berhenti sendiri pada kondisi yang justru normal di testnet (rugi
tipis, error sesekali, katalog sempat gagal). Untuk farming volume itu salah:
yang dibutuhkan bot yang tetap hidup. Yang diubah:

| Mekanisme | Efek |
| --- | --- |
| `BOT_MAX_DRAWDOWN_PCT=0`, `BOT_MAX_ERRORS=0`, `BOT_MAX_CYCLE_FAILS=0` | batas rugi & batas error mati; bot tidak berhenti sendiri |
| Loop restart per akun (`BOT_RESTART_DELAY` 15 s → 2× sampai 300 s) | worker yang error dijalankan ulang; jeda di-reset kalau sempat jalan > 10 menit |
| `asyncio.wait_for` per langkah (`BOT_STEP_TIMEOUT=90`) | request menggantung jadi `TimeoutError` yang ditangani, bukan freeze |
| `except Exception` di level siklus | error jaringan di luar `PolyesterError` tidak mematikan worker |
| `SIGHUP` diabaikan | SSH/terminal putus tidak mematikan bot |
| `SIGINT`/`SIGTERM` → `task.cancel()` | berhenti rapi: order dibatalkan dulu, lalu equity akhir dicetak |
| File lock `bot.lock` (`fcntl.flock`) | instance kedua menolak start — dua worker di satu akun saling membatalkan order |
| `RotatingFileHandler` 10 MB × 3 | `bot.log` tidak tumbuh tanpa batas saat jalan berhari-hari |

`run_account()` sekarang mengembalikan `bool`: `True` = berhenti karena memang
diminta (`BOT_MAX_CYCLES` tercapai atau batas rugi aktif tercapai), `False` =
perlu didaur ulang oleh loop restart.

## Batasan katalog testnet (snapshot 6 Nov 2026)

* 25 pair: 20 USDT, 3 USDC, 2 BTC.
* `minNotionalQuote = 5` untuk semua pair berquote USDT/USDC, tapi **0,0001**
  untuk pair berquote BTC (`ETH-BTC`, `XRP-BTC`) — satuannya mengikuti quote.
* `ETH-BTC` dan `XRP-BTC` hidup; `BTC-USDC` berstatus `DISABLED`.
* `minNotionalQuote = 5` untuk semua pair.
* `minQtyBase` bervariasi: `ARB=1`, `BONK=100000`, `BTC=0.00001`.
* `SHIB`/`BONK` punya `baseQuantityScale = 0` (qty integer).
* `maxOpenOrdersPerPair = 200`, `maxOpenOrdersTotal = 1000`.
* `BTC-USDC` dan `WLD-USDT` berstatus `PAIR_STATUS_DISABLED` (dan book-nya kosong).
* Fee testnet: maker 0,1% (10 bps), taker 0,15% (15 bps). Dengan spread 1–12 bps,
  setiap round-trip maker kira-kira rugi 10–15 bps. Ini konsekuensi jadwal fee,
  bukan bug — bot ini optimize volume, bukan profit.

## Uji offline

```bash
python tests/test_offline.py
```

Menjalankan `run_account()` dengan client palsu (tanpa jaringan, tanpa SDK) dan
memastikan order beli **dan** jual benar-benar dipasang, ukurannya di atas
minimum, harganya di dalam spread, plus regresi rumus lama (0 kuotasi),
karantina policy, dan dua akun jalan paralel. Hasil saat ini: **10/10 lulus**.

Catatan: karena `run_account()` sekarang mengembalikan `bool` (perlu daur ulang
atau tidak), tes menangkap objek `Stats` lewat subclass sementara agar asersi
seperti `stats.denied` tetap bisa diperiksa. Kalau nanti signature-nya berubah
lagi, tes ini yang pertama gagal — itu memang tujuannya.

Validasi encoding memakai kode SDK asli (butuh SDK terpasang, tidak mengirim
order, tidak butuh kredensial):

```bash
python tests/validate_sdk_encoding.py
```

Skrip ini mengambil katalog publik testnet, membentuk order beli post-only untuk
setiap pair seperti yang dilakukan bot, lalu meng-encode-nya lewat
`polyester.codecs.orders`. Hasil saat audit: **21 pair ter-encode, 0 gagal**
(`limit_gtc`, `post_only=True`, `price_ticks` dan `base_qty_scaled` sesuai).
Dari situ juga terlihat bahwa SDK hanya menolak qty/harga yang jumlah desimalnya
melebihi scale pair; keselarasan tick/step yang sebenarnya tetap divalidasi
server.
