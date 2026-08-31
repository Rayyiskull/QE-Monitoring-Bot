# QE Report Bot

Telegram bot untuk pelaporan Quality Enhancement (Preventif/Relokasi) fiber optic network.

## Isi repo ini

- `bot QE.py` — kode bot utama
- `requirements.txt` — dependency Python
- `Manual_Book_QE_Report_Bot.docx` — dokumentasi lengkap (setup, alur kerja, command)

`config` **tidak** disertakan di sini — keduanya spesifik ke server/kredensial sendiri (token bot, ID grup, koneksi database). Cara bikinnya ada di manual book.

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

Lalu buat `config` sesuai panduan di manual book, lalu jalankan:

```bash
python bot QE.py
```

Detail lengkap ada di `Manual_Book_QE_Report_Bot.docx`.
