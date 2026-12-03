# Panduan Instalasi

Panduan langkah demi langkah, dari nol sampai bot jalan. Tidak perlu paham
Python — cukup ikuti perintahnya.

Kalau hanya butuh ringkasan cepat, lihat [README.md](README.md).

---

## 0. Ringkasan cepat

```bash
git clone https://github.com/0xDimzy/polyester-bot.git
cd polyester-bot
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env               # isi 3 nilai
python doctor.py
python bot.py
```

Sisanya di bawah ini adalah penjelasan tiap langkah + solusi kalau macet.

---

## 1. Pastikan Python 3.11 atau lebih baru

```bash
python --version
```

Kalau muncul `Python 3.11.x` / `3.12.x` / `3.13.x` → lanjut.
Kalau muncul `3.10` atau lebih kecil, atau `command not found`:

| OS | Cara memasang |
| --- | --- |
| Windows | unduh dari [python.org/downloads](https://www.python.org/downloads/), **centang "Add python.exe to PATH"** saat instalasi |
| macOS | `brew install python@3.12` (atau unduh dari python.org) |
| Ubuntu/Debian | `sudo apt update && sudo apt install python3 python3-venv python3-pip` |

Di macOS/Linux biasanya perintahnya `python3`, bukan `python`. Ganti saja di
semua perintah berikutnya.

---

## 2. Ambil kode

```bash
git clone https://github.com/0xDimzy/polyester-bot.git
cd polyester-bot
```

Tidak punya git? Buka halaman repo → tombol **Code** → **Download ZIP**, lalu
ekstrak dan masuk ke foldernya.

---

## 3. Buat virtual environment

Virtual environment = "kotak" terpisah untuk dependency bot, supaya tidak
mengacak-acak Python sistem.

```bash
python -m venv .venv
```

Aktifkan:

| Shell | Perintah |
| --- | --- |
| macOS / Linux / Codespace / Git Bash | `source .venv/bin/activate` |
| Windows PowerShell | `.venv\Scripts\Activate.ps1` |
| Windows CMD | `.venv\Scripts\activate.bat` |

Kalau berhasil, prompt terminal akan mulai dengan `(.venv)`.

> **Windows: `Activate.ps1 cannot be loaded`**
> Jalankan sekali: `Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass`
> lalu ulangi perintah aktivasinya.

---

## 4. Install dependency

```bash
pip install -r requirements.txt
```

Isinya cuma dua: `polyester-sdk` dan `python-dotenv`.

> ⚠️ **Jangan** `pip install polyester`. Paket itu bernama sama tapi isinya
> library R ↔ Python, dan akan merusak `import polyester`. Selalu lewat
> `requirements.txt`.

Cek hasilnya:

```bash
python -c "import polyester, dotenv; print('dependency OK')"
```

Kalau muncul `dependency OK`, lanjut.

<details>
<summary>Kalau `pip` tidak dikenali</summary>

Pakai `python -m pip install -r requirements.txt` (Windows: `py -m pip ...`).
</details>

---

## 5. Isi kredensial (`.env`)

```bash
cp .env.example .env          # Windows CMD: copy .env.example .env
```

Buka `.env` dengan editor, isi tiga nilai:

```env
POLYESTER_API_KEY_ID_1=...
POLYESTER_API_PRIVATE_KEY_1=...
POLYESTER_ACCOUNT_ID_1=...
```

**Dari mana?**

| Nilai | Lokasi di aplikasi Polyester |
| --- | --- |
| API key id + private key | sidebar **API** → buat key baru. Private key **hanya ditampilkan sekali** |
| Account ID | **Profile** → **Account ID** |

**Jangan lupa izinnya.** Di halaman API key → **Permissions**:

* aktifkan **Spot trading**;
* pilih market yang boleh ditradingkan (kalau tidak semua, bot akan
  mengarantina pair yang ditolak);
* set **maximum order size** yang cukup (bot memakai ±3% equity per order,
  `BOT_ORDER_PCT`).

**Kalau mau faucet harian otomatis ikut jalan** (default `BOT_FAUCET=1`), key
yang sama juga butuh izin klaim, dan letaknya di tab berbeda:

| Yang perlu | Di mana |
| --- | --- |
| policy `READ_DAILY_CLAIMS` + `CLAIM_DAILY_REWARD` | API key → tab **FUNDING** → **Main Account Data** |
| akun root sudah verifikasi X atau Discord | web app Polyester (bukan lewat bot) |

Kalau salah satu belum, bot tetap trading — hanya baris faucet yang
dimatikan sampai restart, dengan pesan langkah perbaikannya di log
(`Faucet: SOCIAL_VERIFICATION_REQUIRED` / `PERMISSION_DENIED`). Tidak mau
faucet sama sekali? Set `BOT_FAUCET=0`.

Kalau key-nya milik subaccount, ada dua lapis izin: policy API key **dan**
policy subaccount — keduanya harus mengizinkan.

> 🔒 `.env` berisi kunci rahasia. File ini sudah masuk `.gitignore`, jadi tidak
> akan ikut ter-commit. Jangan pernah kirim isinya ke orang lain atau ke chat.

**Saldo harus di bucket trading.** Deposit baru masuk ke *funding* dan tidak
bisa dipakai order. Pindahkan lewat menu transfer internal di aplikasi
(funding → trading). Bot akan memberi peringatan kalau mendeteksi dana di
funding.

**Pair mana yang ditradingkan?** Diatur `BOT_QUOTES`:

| Nilai | Artinya |
| --- | --- |
| `ALL` | semua quote yang ada di katalog (USDT, USDC, BTC) → semua pair hidup ikut |
| `USDT,USDC` | hanya pair berquote USDT dan USDC (default) |
| `USDT` | hanya USDT |

Pair yang statusnya `DISABLED`/`HALT` di katalog tetap dilewati — itu keputusan
bursa, bukan setelan bot. Dengan `ALL`, pair berquote BTC seperti `ETH-BTC` dan
`XRP-BTC` ikut dikuotasi; karena sisi beli butuh saldo BTC, bot membeli sedikit
BTC memakai USDT sekali di awal (`BOT_BOOTSTRAP_QUOTE=1`). Tidak mau bot
mengonversi dana sendiri? Set `BOT_BOOTSTRAP_QUOTE=0` — pair itu lalu hanya bisa
jual kalau Anda sudah punya BTC.

---

## 6. Cek koneksi & izin

```bash
python doctor.py
```

Yang perlu dipastikan dari outputnya:

* `pair : 25` — katalog terbaca;
* tabel saldo menampilkan `USDT`/aset Anda di kolom **trading**;
* daftar spread terisi (bukan `book satu sisi` semua);
* bagian akhir: `admissible: True`.

Lalu uji benar-benar mengirim satu order kecil:

```bash
python doctor.py --place
```

Harus muncul `OK status: accepted`, lalu `order dibatalkan`. Kalau di sini
sudah ditolak, bot juga akan ditolak — baca kode error yang dicetak
(`ERROR_CODE_...`) dan cocokkan dengan tabel di [README.md](README.md#kalau-ada-error).

---

## 7. Uji tanpa mengirim order

```bash
BOT_DRY_RUN=1 BOT_MAX_CYCLES=2 python bot.py
```

Windows PowerShell:

```powershell
$env:BOT_DRY_RUN="1"; $env:BOT_MAX_CYCLES="2"; python bot.py
```

Yang dicari: baris `21/21 pair akan dikuotasi`, lalu banyak `[DRY] ... BUY`.
Kalau `dipasang=0`, jangan lanjut — kirim isi `bot.log`.

Mode dry run juga **tidak** mengklaim faucet (sengaja: klaim itu aksi nyata),
jadi jangan heran kalau baris `FAUCET berhasil di-claim` baru muncul saat
dijalankan sungguhan.

---

## 8. Jalankan sungguhan

```bash
python bot.py
```

Biarkan berjalan. Log muncul di layar dan sekaligus ditulis ke `bot.log`
(rotasi otomatis: 10 MB per file, 3 file lama disimpan).

Berhenti kapan saja dengan `Ctrl+C` — bot akan membatalkan semua order-nya
sendiri sebelum keluar (butuh beberapa detik; jangan tutup jendela paksa).

Bedanya dengan versi lama: bot ini **tidak berhenti sendiri**. Batas rugi dan
batas error default-nya mati (`BOT_MAX_DRAWDOWN_PCT=0`, `BOT_MAX_ERRORS=0`,
`BOT_MAX_CYCLE_FAILS=0`), akun yang error dijalankan ulang otomatis, dan kalau
terminal/SSH putus (`SIGHUP`) bot tetap jalan. Jadi kalau ingin berhenti, ya
`Ctrl+C` — atau `systemctl stop` kalau dipasang sebagai service.

Kalau Anda lebih suka pengaman aktif, isi angkanya, misalnya:

```env
BOT_MAX_DRAWDOWN_PCT=3
BOT_MAX_ERRORS=10
```

---

## 9. Multi akun

Tambahkan blok `_2`, `_3`, ... di `.env`:

```env
POLYESTER_API_KEY_ID_1=...
POLYESTER_API_PRIVATE_KEY_1=...
POLYESTER_ACCOUNT_ID_1=...

POLYESTER_API_KEY_ID_2=...
POLYESTER_API_PRIVATE_KEY_2=...
POLYESTER_ACCOUNT_ID_2=...
```

Satu proses menjalankan semuanya paralel, log ditandai `[akun1]`, `[akun2]`.
Saat start bot mencetak `account_id` tiap worker — pastikan memang berbeda.

Aturannya:

1. Penomoran mulai dari `_1`, tidak boleh lompat di awal.
2. Satu `account_id` hanya sekali (kalau dobel, akun kedua dilewati — dua
   worker di akun yang sama akan saling membatalkan order).
3. Entri setengah terisi dilewati, akun lain tetap jalan.
4. Setiap API key punya izin sendiri.

Faucet ikut per akun: setiap akun root mengklaim reward hariannya sendiri, satu
kali per hari UTC, dan `Stats`-nya terpisah (`faucet=N` di ringkasan tiap
worker). Kalau reward mau dikirim ke subaccount, isi
`BOT_FAUCET_SUBACCOUNT_ID` — tapi izin klaimnya tetap diukur dari akun root.

Diagnosa per akun: `python doctor.py --account 2`.

---

## 10. Menjalankan 24/7 (opsional)

Bot ini sudah dibuat tahan putus: `SIGHUP` diabaikan, error jaringan tidak
mematikan worker, dan akun yang berhenti dijalankan ulang sendiri. Yang masih
kurang cuma "hidup lagi setelah reboot" — itu tugas sistem.

**Linux/VPS, cara tercepat: `install.sh`**

```bash
chmod +x install.sh
bash install.sh
```

Skrip ini mencari Python yang benar-benar punya `polyester` + `dotenv` (venv
Anda, atau `python3` sistem), menulis unit `polybot.service`, lalu
mengaktifkan dan menjalankannya. Selesai — tidak perlu edit file apa pun.

```bash
journalctl -u polybot -f          # lihat log
sudo systemctl stop polybot       # berhenti (order dibatalkan dulu)
sudo systemctl restart polybot    # mulai ulang
```

Kalau `install.sh` menolak dengan "Python dengan paket polyester tidak ketemu",
aktifkan venv dulu di terminal yang sama, lalu ulangi:

```bash
source .venv/bin/activate && bash install.sh
```

**Linux/macOS tanpa systemd:**

```bash
nohup .venv/bin/python bot.py >> bot.out 2>&1 &
tail -f bot.log
```

**Pakai screen/tmux** (lebih enak dilihat):

```bash
tmux new -s polyester
source .venv/bin/activate && python bot.py
# lepas: Ctrl+B lalu D   |   balik lagi: tmux attach -t polyester
```

**systemd manual** (kalau tidak mau pakai `install.sh`) — simpan sebagai
`/etc/systemd/system/polyester-bot.service`:

```ini
[Unit]
Description=Polyester testnet bot
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=0

[Service]
User=YOUR_USER
WorkingDirectory=/home/YOUR_USER/polyester-bot
ExecStart=/home/YOUR_USER/polyester-bot/.venv/bin/python bot.py
Restart=always
RestartSec=10
TimeoutStopSec=90

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now polyester-bot
sudo journalctl -u polyester-bot -f
```

> 🔒 **Jangan jalankan dua bot di folder yang sama.** Bot memakai file lock
> (`bot.lock`), jadi instance kedua langsung menolak start dengan pesan
> `Bot lain masih jalan di folder ini`. Ini disengaja: dua worker di satu akun
> akan saling membatalkan order. Kalau pesan itu muncul padahal Anda yakin
> tidak ada bot lain, hapus `bot.lock` setelah memastikan tidak ada proses
> `bot.py` yang hidup (`ps aux | grep bot.py`).

---

## 11. Checklist kalau gagal

| Gejala | Cek |
| --- | --- |
| `No module named polyester` | venv belum aktif, atau salah paket (harus `polyester-sdk`) |
| `No module named dotenv` | `pip install -r requirements.txt` belum dijalankan |
| `Tidak ada akun ditemukan` | `.env` tidak ada / salah nama file / variabel belum diisi |
| `UNAUTHENTICATED` | key id atau private key salah; cek juga jam komputer |
| `INSUFFICIENT_FUNDS` | saldo di funding, atau tidak ada di bucket trading |
| `ERROR_CODE_POLICY_MARKET_DENY` | izin market di API key belum mencakup pair itu |
| `Tidak ada pair berquote` | katalog gagal; jalankan `python doctor.py` |
| `dipasang=0` di dry run | kirim 20 baris terakhir `bot.log` |
| `Bot lain masih jalan di folder ini` | file lock aktif: ada proses `bot.py` lain (screen/tmux/service). Matikan dulu, atau hapus `bot.lock` kalau yakin tidak ada. Lock ini hanya jalan di Linux/macOS — Windows tidak punya `fcntl` |
| `Faucet: SOCIAL_VERIFICATION_REQUIRED` | akun root belum verifikasi X/Discord di web app; klaim dimatikan sampai restart |
| `Faucet: PERMISSION_DENIED` | policy `READ_DAILY_CLAIMS` + `CLAIM_DAILY_REWARD` belum aktif (API key → tab FUNDING) |
| `Faucet error sementara: ...` | normal — bot coba lagi sendiri tiap `BOT_FAUCET_RETRY` (15 menit), tidak mengganggu trading |
| `Akun X dijalankan ulang dalam N detik` | worker kena error dan sedang didaur ulang otomatis; lihat baris `WARNING` tepat di atasnya untuk penyebabnya |

Masih mentok? Sertakan hasil `python doctor.py --place` atau 20–30 baris
terakhir `bot.log` saat bertanya — dua itu hampir selalu cukup untuk menemukan
penyebabnya.
