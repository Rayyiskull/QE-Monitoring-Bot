# QE Report Bot

Telegram bot untuk pelaporan Quality Enhancement (Preventif/Relokasi) fiber optic network.

## Isi repo ini

- `bot.py` — kode bot utama
- `requirements.txt` — dependency Python
- `Manual_Book_QE_Report_Bot.docx` — dokumentasi lengkap (setup, alur kerja, command)

`db.py` dan `config.py` **tidak** disertakan di sini — keduanya spesifik ke server/kredensial kamu sendiri (token bot, ID grup, koneksi database). Cara bikin keduanya ada di manual book.

## Command

| Command | Keterangan |
|---|---|
| `/lapor` | Buat tiket QE baru (semua user) |
| `/status <kode>` | Cek status tiket & kelola lewat tombol |
| `/batal` | Batalkan percakapan aktif |
| `/undo <kode>` | Balikin status tiket 1 langkah (admin only) |

## Setup singkat

```bash
git clone https://github.com/<username>/<repo>.git
cd <repo>
pip install -r requirements.txt --break-system-packages
```

Lalu buat `config.py` dan `db.py` sesuai panduan di manual book, lalu jalankan:

```bash
python bot.py
```

Detail lengkap ada di `Manual_Book_QE_Report_Bot.docx`.
