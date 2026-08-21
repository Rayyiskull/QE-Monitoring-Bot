"""
bot.py — QE Report Telegram Bot
=================================
Bot untuk pelaporan Quality Enhancement (Preventif/Relokasi)
fiber optic network.

Command:
  /lapor              — Buat tiket QE baru (semua user)
  /status <kode>      — Cek status tiket & kelola lewat tombol (semua user;
                         aksi admin seperti Lanjut/Approve/Reject, isi
                         kebutuhan material, upload BOQ/KML, progress, dst,
                         semuanya lewat tombol di kartu ini)
  /batal              — Batalkan percakapan aktif (semua user)
  /undo <kode>         — Balikin status tiket 1 langkah ke belakang (admin only)
"""

import asyncio
import logging
import random
import string
from datetime import datetime, time, timedelta, timezone
from functools import wraps

# Server VPS biasanya jalan di UTC. Semua jam yang ditampilkan ke user
# (broadcast, /status, dsb) harus dikonversi ke WIB (UTC+7) supaya sesuai
# dengan jam asli di Telegram.
WIB = timezone(timedelta(hours=7))


def to_wib(dt: datetime | None) -> datetime | None:
    """Konversi datetime dari DB (UTC naive, lihat datetime.utcnow() di db.py) ke WIB."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(WIB)

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReactionTypeEmoji,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    Update,
)
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

from telegram.error import ChatMigrated

from config import ADMIN_USER_IDS, BOT_TOKEN, BROADCAST_GROUP_ID, PHOTO_GROUP_ID

# Diisi otomatis lewat _post_init() pas bot start — dipakai buat mention
# "@<username>" di kartu grup & deep link "https://t.me/<username>?start=isi_<KODE>".
BOT_USERNAME: str | None = None

# Pesan error PALING TERAKHIR pas gagal kirim kartu ke BROADCAST_GROUP_ID —
# diisi di _kirim_kartu_baru(), dibaca lagi di handler pembuatan tiket biar
# admin langsung tau ALASAN gagalnya lewat DM (bukan cuma "gagal kirim"
# doang tanpa detail, yang bikin harus buka log server buat tau kenapa).
_LAST_BROADCAST_ERROR: str | None = None


async def _post_init(app) -> None:
    global BOT_USERNAME
    me = await app.bot.get_me()
    BOT_USERNAME = me.username
    logger.info("Bot username: @%s", BOT_USERNAME)

    # Kalau JobQueue gak nyala (package 'python-telegram-bot[job-queue]' /
    # APScheduler belum keinstall di server), reminder tiket nyangkut DAN
    # rekap/notifikasi pagi ke grup broadcast diam-diam gak pernah jalan —
    # sebelumnya cuma kelihatan di log server yang jarang dicek. Sekarang
    # kirim juga peringatan langsung ke DM tiap admin pas bot start biar
    # gak ketauannya telat/gak ketauan sama sekali.
    if app.job_queue is None:
        logger.warning(
            "JobQueue tidak tersedia — reminder tiket nyangkut & notifikasi pagi "
            "otomatis DIMATIKAN. Install dengan: "
            "pip install 'python-telegram-bot[job-queue]' --break-system-packages"
        )
        peringatan = (
            "⚠️ *Reminder otomatis nonaktif*\n\n"
            "Package `python-telegram-bot[job-queue]` belum terinstall di server, jadi "
            "reminder tiket nyangkut (>48 jam) dan rekap notifikasi pagi ke grup broadcast "
            "*TIDAK JALAN* sama sekali.\n\n"
            "Cara benerin — di server, jalankan:\n"
            "`pip install \"python-telegram-bot[job-queue]\" --break-system-packages`\n"
            "lalu restart bot."
        )
        for admin_id in ADMIN_USER_IDS:
            try:
                await app.bot.send_message(chat_id=admin_id, text=peringatan, parse_mode="Markdown")
            except Exception:
                pass

    # Cek akses ke BROADCAST_GROUP_ID/PHOTO_GROUP_ID juga di sini (BUKAN
    # ditimpa terpisah lewat `app.post_init = ...` di main()) — soalnya
    # Application cuma nyimpen SATU post_init callback; nimpa di main()
    # bikin _post_init ini gak pernah jalan sama sekali (BOT_USERNAME
    # gak pernah keisi, makanya kartu tiket selalu jatuh ke fallback
    # "bot ini" alih-alih nge-tag @username bot beneran).
    await _cek_akses_grup(app)


try:
    # Opsional: isi di config.py kalau grup foto sudah dijadikan Public Group,
    # misal PHOTO_GROUP_USERNAME = "namagrupfoto" (tanpa @ dan tanpa https://t.me/).
    # Kalau diisi, link foto/dokumen di CSV bisa dibuka SIAPA SAJA
    # tanpa perlu jadi member grup. Kalau kosong/tidak ada, fallback ke link
    # privat (t.me/c/...) yang cuma bisa dibuka anggota grup.
    from config import PHOTO_GROUP_USERNAME
except ImportError:
    PHOTO_GROUP_USERNAME = ""
from db import (
    DocumentType,
    QEType,
    Ticket,
    TicketStatus,
    get_session,
    init_db,
)

# ── Logging ───────────────────────────────────────────────────
logging.basicConfig(
    format="%(asctime)s | %(name)s | %(levelname)s | %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)


# ── States ConversationHandler /lapor ────────────────────────
(
    ST_TIPE,
    ST_STO,             # pilih STO dari daftar tetap (tombol)
    ST_DATA_TEMPLATE,   # user isi template Nama Pemohon/No.HP/Keterangan/Feedback to
    ST_DATA_KONFIRM,    # konfirmasi data pelapor sebelum lanjut
    ST_LOKASI,
    ST_LOKASI_TEKS,     # fallback: user ketik lokasi manual
    ST_DOKUMEN_JENIS,
    ST_DOKUMEN_UPLOAD,
    ST_SUMBER_LAPORAN,  # diisi kalau user skip upload surat (opsional)
    ST_FOTO,
    ST_KONFIRMASI,
) = range(11)

# Callback data prefix
CB_TIPE         = "tipe"
CB_STO          = "sto"
CB_DOKUMEN      = "dok"
CB_KONFIRM      = "konfirm"
CB_DATA_KONFIRM = "datakonfirm"
CB_SELESAI_DOK  = "selesaidok"
CB_SELESAI_FOTO = "selesaifoto"
CB_SKIP_FOTO    = "skipfoto"
CB_BATAL        = "batal"
DOK_TIDAK_ADA   = "tidak_ada"   # value dok_val khusus buat "tidak ada surat"

# Daftar STO tetap — user cuma boleh pilih dari sini (bukan free-text lagi).
STO_LIST = [
    "SOR", "BJA", "MJY", "PNL", "CWD",
    "RCK", "CCL", "SMD", "TAS", "KAD",
    "RGA", "MJL", "JTW", "BDK", "NJG",
]

# Callback data prefix — tombol admin monitoring tiket (di grup broadcast)
CB_LANJUT  = "lanjut"    # need_boq_kml -> ongoing_pengajuan
CB_LANJUT_BOQ = "lanjutboq"  # waiting_survey -> need_boq_kml (finalisasi draft kebutuhan material)
CB_MULAI_ISI = "mulaiisi"    # tombol "✍️ Isi/Update Tiket" -> aktifin mode isi via DM
CB_APPROVE = "approve"   # ongoing_pengajuan -> approved
CB_REJECT  = "reject"    # ongoing_pengajuan -> rejected (minta alasan)
CB_CLOSE   = "close"     # approved -> closed
CB_LIHAT   = "lihat"     # daftar /status -> tampilkan kartu 1 tiket
CB_DETAIL  = "detail"    # kartu ringkas -> tampilkan detail lengkap (ganti pesan)
CB_RINGKAS = "ringkas"   # kartu detail -> kembali ke kartu ringkas (ganti pesan)
CB_STMENU  = "stmenu"    # /status -> kembali ke menu kategori
CB_STCAT   = "stcat"     # /status -> pilih kategori + halaman (stcat:<key>:<page>)
CB_STBATAL = "stbatal"   # /status -> batal/tutup
CB_NOOP    = "noop"      # tombol dekoratif (indikator halaman), gak ngapa-ngapain
CB_KONFIRM_TEKS   = "konfteks"    # konfirmasi update kebutuhan_material/catatan_survey
CB_KONFIRM_UPLOAD = "konfupload"  # konfirmasi upload dokumen survey/foto progress
CB_LIHAT_DOK      = "lihatdok"    # preview file yang udah keupload di suatu field
CB_HAPUS_DOK      = "hapusdok"    # minta konfirmasi hapus semua file di suatu field
CB_HAPUS_DOK_YA   = "hapusdokya"  # konfirmasi jadi hapus (Ya/Batal)
CB_ISI_MODE       = "isimode"     # mode isi-via-DM: pilih tambah (append) atau timpa (overwrite) draf teks berikutnya
CB_ISI_DOKTARGET  = "isidoktarget"  # mode isi-via-DM: pilih target upload dokumen (boq/kml) berikutnya
CB_ISI_KEMBALI    = "isikembali"  # tombol "🔙 Kembali" di kartu isi-via-DM — keluar dari mode isi, balik ke kartu Detail Lengkap tiket
CB_UNDO           = "undo"        # konfirmasi /undo <kode> — balikin status tiket 1 langkah ke belakang

# Key pendek dipakai di callback_data (field asli ada titik/underscore
# panjang) <-> nama kolom Ticket asli, dipakai bareng di fitur preview &
# hapus-upload-ulang dokumen (item TODO #4). "dokumen" & "foto" (dari
# laporan awal /lapor) ditambahin KHUSUS buat preview di kartu Detail
# Lengkap (lihat _field_dokumen_lihat) — dua field itu TIDAK bisa
# diupload-ulang lewat mode isi-via-DM (lihat _field_dokumen_manageable),
# cuma bisa DILIHAT.
DOKFIELD_KEY_KE_KOLOM = {
    "dokumen": "dokumen_file_ids",
    "foto": "foto_file_ids",
    "boq": "boq_file_ids",
    "kml": "kml_file_ids",
    "progress": "progress_file_ids",
}
DOKFIELD_LABEL = {
    "dokumen": "Dokumen Laporan Awal",
    "foto": "Foto Lokasi Awal",
    "boq": "Dokumen BOQ",
    "kml": "Dokumen KML",
    "progress": "Foto Progress Lapangan",
}

# Label dokumen dipakai di tempat yang cuma punya nama KOLOM (bukan
# field_key pendek) di tangan, misal pas forward upload ke grup foto atau
# caption konfirmasi upload — lihat _kirim_upload_ke_grup_foto,
# teknisi_upload_reply, cb_konfirm_upload.
_KOLOM_KE_LABEL_DOKUMEN = {
    "boq_file_ids": "Dokumen BOQ",
    "kml_file_ids": "Dokumen KML",
    "progress_file_ids": "Foto Progress Lapangan",
}

# Berapa lama sesi upload dianggap "sudah dikonfirmasi" — dalam window ini,
# upload berikutnya ke field yang SAMA di tiket yang SAMA gak perlu konfirmasi
# ulang (biar gak nanya berkali-kali pas orang kirim banyak foto sekaligus).
UPLOAD_CONFIRM_SESSION_TTL = timedelta(minutes=10)

FIELD_LABEL = {
    "kebutuhan_material": "Kebutuhan Material (RAB)",
    "catatan_survey": "Catatan Progress",
}

MENU_LAPOR_TEXT   = "📋 Buat Laporan QE Baru"
MENU_STATUS_TEXT  = "📊 Cek Status"       # admin only — lihat keyboard_menu_utama
MENU_BANTUAN_TEXT = "🆘 Bantuan"          # admin only — lihat keyboard_menu_utama


def _tambah_tombol_batal(rows: list) -> list:
    """Tempel tombol batal di baris paling bawah keyboard manapun — label
    dibikin pendek ("❌ Batal", bukan "❌ Batalkan Laporan") biar tombolnya
    gak terlalu dominan/gampang kepencet gak sengaja pas lagi buru-buru
    mencet tombol lain di dekatnya. Tetap minta konfirmasi Ya/Tidak dulu
    sebelum beneran batal (lihat cb_batal_tanya/cb_batal_konfirmasi)."""
    return rows + [[InlineKeyboardButton("❌ Batal", callback_data=f"{CB_BATAL}:tanya")]]

# ── Template pengisian data pelapor ─────────────────────────────
# STO tidak lagi bagian dari template ini — dipilih lewat tombol (lihat
# keyboard_sto() / ST_STO) SEBELUM template ini dikirim.
TEMPLATE_DATA_PELAPOR = (
    "Nama Pemohon:\n"
    "No. Handphone:\n"
    "Keterangan:\n"
    "Feedback to:"
)

# Regex untuk parsing template (case-insensitive, boleh ada spasi ekstra).
# Feedback to opsional (boleh dikosongkan di baris terakhir).
import re as _re
_TEMPLATE_PATTERN = _re.compile(
    r"nama\s*pemohon\s*:\s*(?P<nama>.*?)\s*\n"
    r"no\.?\s*handphone\s*:\s*(?P<kontak>.*?)\s*\n"
    r"keterangan\s*:\s*(?P<keterangan>.*?)\s*\n"
    r"feedback\s*to\s*:\s*(?P<feedback_to>.*)",
    _re.IGNORECASE | _re.DOTALL,
)

KONTAK_MIN_DIGIT = 8
KONTAK_MAX_DIGIT = 15


# ─────────────────────────────────────────────────────────────
# HELPER — Role-Based Access Control
# ─────────────────────────────────────────────────────────────

def admin_only(func):
    """
    Decorator: tolak akses jika user bukan admin.
    Cek berdasarkan ADMIN_USER_IDS di .env.
    """
    @wraps(func)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE, *args, **kwargs):
        user_id = update.effective_user.id
        if user_id not in ADMIN_USER_IDS:
            await update.message.reply_text(
                "⛔ *Akses Ditolak*\n\n"
                "Command ini hanya untuk admin/helpdesk.\n"
                "Hubungi supervisor jika butuh akses.",
                parse_mode="Markdown",
            )
            logger.warning(
                "Unauthorized access attempt: user_id=%s username=%s command=%s",
                user_id,
                update.effective_user.username,
                update.message.text,
            )
            return
        return await func(update, context, *args, **kwargs)
    return wrapper


# ─────────────────────────────────────────────────────────────
# HELPER — Utilities
# ─────────────────────────────────────────────────────────────

def build_photo_link(chat_id: int, message_id: int) -> str:
    """
    Bikin link permanen ke pesan (foto/dokumen) di grup Telegram, berdasarkan
    message_id hasil kirim ke grup — BUKAN file_id.

    Keuntungan dibanding cara lama (resolve file_id -> getFile -> redirect):
    - Link ini TIDAK PERNAH EXPIRE (beda dengan file_path Telegram yang cuma
      valid ~1 jam), jadi aman disimpan permanen di DB / CSV / Google Sheets.
    - Bisa langsung diklik dari CSV export atau Sheets, tanpa perlu lewat
      bot sama sekali.
    - Kalau PHOTO_GROUP_USERNAME diisi (grup foto dijadikan Public Group),
      link https://t.me/username/msg_id ini bisa dibuka SIAPA SAJA. Kalau
      tidak diisi, fallback ke link privat t.me/c/... (cuma bisa dibuka
      anggota grup foto).
    """
    if PHOTO_GROUP_USERNAME:
        return f"https://t.me/{PHOTO_GROUP_USERNAME}/{message_id}"
    return f"https://t.me/c/{abs(int(chat_id))}/{message_id}"


# Penanda mulai/selesai batch file di grup foto, biar walau discroll cepat
# tetap jelas kelihatan batas file-file punya tiket/upload yang mana —
# emoji + garis tebal (bukan ASCII dash biasa yang lebarnya beda-beda tiap
# device/font). Dipakai baik utk laporan awal pemohon maupun upload
# dokumen survey/foto progress dari teknisi.
GARIS_MULAI   = "🟢━━━━━━━━━━━━━━🟢"
GARIS_SELESAI = "🔴━━━━━━━━━━━━━━🔴"


async def _kirim_upload_ke_grup_foto(
    bot, kode: str, field: str, file_id: str, is_document: bool,
) -> str | None:
    """Forward 1 file upload teknisi (dokumen survey / foto progress lapangan)
    ke PHOTO_GROUP_ID biar tersimpan permanen di sana juga (bukan cuma
    file_id mentah yang expire), lengkap dengan caption penanda tiket +
    field-nya. Return link permanen (t.me/...) kalau berhasil, None kalau
    gagal (gak fatal, upload ke DB tetap jalan)."""
    label_field = _KOLOM_KE_LABEL_DOKUMEN.get(field, "Dokumen")
    caption = f"{'📂' if is_document else '📸'} {label_field} — tiket `{kode}`"
    try:
        if is_document:
            sent = await bot.send_document(
                chat_id=PHOTO_GROUP_ID, document=file_id, caption=caption, parse_mode="Markdown",
            )
        else:
            sent = await bot.send_photo(
                chat_id=PHOTO_GROUP_ID, photo=file_id, caption=caption, parse_mode="Markdown",
            )
        return build_photo_link(PHOTO_GROUP_ID, sent.message_id)
    except Exception as exc:
        logger.error("Gagal forward upload teknisi tiket %s ke grup foto: %s", kode, exc)
        return None


def generate_kode_tiket(jenis_dokumen: DocumentType | None) -> str:
    """
    Generate kode tiket unik dengan prefix berdasarkan jenis dokumen:
      - surat_permohonan (ada Surat Permohonan resmi) -> INC-XXXXXXXX
      - surat_pelaporan (Surat Permintaan) / tidak ada surat -> INK-XXXXXXXX
    Kalau tidak ada surat sama sekali (jenis_dokumen None), laporan otomatis
    dianggap tidak resmi/informal -> tetap prefix INK.
    Contoh: INC-A3F7K9Q2
    """
    prefix = "INC" if jenis_dokumen == DocumentType.surat_permohonan else "INK"
    angka  = "".join(random.choices(string.digits, k=8))
    return f"{prefix}-{angka}"


def label_tipe(tipe: QEType) -> str:
    return {"preventif": "🔧 Preventif", "relokasi": "🚛 Relokasi"}.get(tipe.value, tipe.value)


def label_dokumen(dok: DocumentType | None) -> str:
    if dok is None:
        return "🚫 Tidak Ada Surat"
    return {
        "surat_permohonan": "📄 Surat Permohonan",
        "surat_pelaporan":  "📋 Surat Permintaan",
    }.get(dok.value, dok.value)


def label_status(status: TicketStatus) -> str:
    return {
        "waiting_survey":    "🕵️ Waiting Survey",
        "need_boq_kml":      "📎 Need BOQ & KML",
        "ongoing_pengajuan": "⏳ Ongoing Pengajuan",
        "approved":          "✅ Approved",
        "rejected":          "❌ Rejected",
        "closed":            "🏁 Closed",
    }.get(status.value, status.value)


def label_status_judul(status: TicketStatus) -> str:
    """Label status polos huruf besar buat judul kartu/notifikasi, mis.
    'WAITING SURVEY', 'NEED BOQ & KML' — tanpa emoji, format formal."""
    return {
        "waiting_survey":    "WAITING SURVEY",
        "need_boq_kml":      "NEED BOQ & KML",
        "ongoing_pengajuan": "ONGOING PENGAJUAN",
        "approved":          "APPROVED",
        "rejected":          "REJECTED",
        "closed":            "CLOSED",
    }.get(status.value, status.value.upper())


def label_status_tampilan(t: "Ticket") -> str:
    """Label status yang ditampilkan ke user. `waiting_survey` (perlu TEKS
    kebutuhan material) dan `need_boq_kml` (kebutuhan material sudah, perlu
    DOKUMEN survey) SEKARANG status ASLI di DB (bukan lagi derived dari isi
    kebutuhan_material) — jadi cukup delegasikan ke label_status()."""
    return label_status(t.status)


def _cara_isi(kode: str) -> str:
    """Instruksi ringkas buat mengarahkan teknisi/admin mengisi tiket lewat
    DM bot, dipakai di kartu broadcast GRUP. Underscore di @QualEN_bot
    di-escape (\\_) supaya gak dibaca parser sebagai pembuka entity italic.
    PENTING: hasil fungsi ini TIDAK BOLEH ditaruh di dalam entity lain
    (mis. dibungkus _..._ / *...*) — legacy Telegram Markdown TIDAK
    mengizinkan escape char di dalam entity yang lagi kebuka, jadi kalau
    dinested tetap bakal BadRequest "can't find end of the entity"
    walaupun sudah di-escape di sini. Taruh sebagai teks polos aja."""
    return f"Kirim /status {kode} di @QualEN\\_bot"


def _deteksi_field_input(tiket: "Ticket", jenis_pesan: str) -> tuple[str, str] | None:
    """Tentuin field mana yang dituju kalau user kirim pesan berjenis
    `jenis_pesan` ('teks'/'dokumen'/'foto') buat tiket ini SEKARANG,
    berdasarkan status tiket saat ini. Return (field, label) atau None
    kalau jenis pesan itu gak relevan/gak diterima di status ini."""
    if tiket.status in (TicketStatus.waiting_survey, TicketStatus.need_boq_kml, TicketStatus.ongoing_pengajuan):
        if jenis_pesan == "teks":
            return ("kebutuhan_material", "Kebutuhan Material")
        # Dokumen BOQ/KML di status need_boq_kml/ongoing_pengajuan SEKARANG
        # ditangani terpisah di dm_isi_input (butuh pilih target BOQ/KML
        # dulu lewat tombol, lihat CB_ISI_DOKTARGET) — jadi gak dipetain
        # di sini lagi.
        return None
    if tiket.status == TicketStatus.approved:
        if jenis_pesan == "teks":
            return ("catatan_survey", "Catatan Progress")
        if jenis_pesan in ("dokumen", "foto"):
            return ("progress_file_ids", "Foto Progress Lapangan")
    return None


def _field_dokumen_manageable(tiket: "Ticket", untuk_hapus: bool = False) -> list[str]:
    """Field-key (lihat DOKFIELD_KEY_KE_KOLOM) yang bisa di-preview (dan,
    kalau untuk_hapus=True, di-hapus/upload-ulang) untuk tiket ini SEKARANG:
      - boq & kml (Dokumen BOQ / Dokumen KML, dua field terpisah): preview
        bisa dari status need_boq_kml SAMPAI approved. TAPI hapus & upload
        ulang SENGAJA dibatasi cuma sampai ongoing_pengajuan — begitu status
        udah approved, jalur upload dokumen ke bot udah dialihkan ke
        progress_file_ids (foto/dokumen progress lapangan), jadi kalau
        boq_file_ids/kml_file_ids dihapus di status ini gak ada jalur
        upload ulang otomatis buat gantiin (perlu lewat admin manual/DB
        langsung).
      - progress (Foto Progress Lapangan): cuma relevan pas status approved,
        preview & hapus keduanya diperbolehkan (upload ulang tetap ke field
        yang sama karena itu satu-satunya field dokumen di status ini).
    Return list KOSONG kalau gak ada field yang relevan di status ini."""
    keys = []
    if tiket.status in (TicketStatus.need_boq_kml, TicketStatus.ongoing_pengajuan):
        keys.append("boq")
        keys.append("kml")
    elif tiket.status == TicketStatus.approved and not untuk_hapus:
        keys.append("boq")   # preview-only
        keys.append("kml")   # preview-only
    if tiket.status == TicketStatus.approved:
        keys.append("progress")
    return keys


def _field_dokumen_lihat(tiket: "Ticket") -> list[str]:
    """SEMUA field dokumen (lihat DOKFIELD_KEY_KE_KOLOM) yang ADA ISINYA
    untuk tiket ini, apa pun status tiketnya SEKARANG — dipakai buat tombol
    "🔍 Lihat" di kartu Detail Lengkap (format_kartu_tiket_detail), biar
    admin/teknisi bisa langsung liat foto/dokumen apa aja yang dilaporkan
    tanpa perlu masuk mode isi-via-DM dulu. Beda dari
    _field_dokumen_manageable (yang scope-nya cuma field yang BISA
    diupload-ulang/dihapus sesuai status) — di sini murni buat LIHAT,
    jadi semua 4 field dokumen (dokumen/foto/survey/progress) dicek."""
    return [
        key for key, kolom in DOKFIELD_KEY_KE_KOLOM.items()
        if _hitung_file(getattr(tiket, kolom, None)) > 0
    ]


def _baris_kelola_dokumen_isi_target(tiket: "Ticket", kode: str, field_key: str) -> list[list[InlineKeyboardButton]]:
    """Baris tombol "➕ Tambah" / "♻️ Edit (Hapus & Upload Ulang)" / "🔍
    Lihat" KHUSUS buat SATU field dokumen (boq/kml) yang lagi aktif
    dipilih (dok_target) di mode isi-via-DM. Beda dari
    _baris_kelola_dokumen_isi (generic, nampilin SEMUA field manageable
    sekaligus) — ini baru nongol SETELAH user pilih targetnya lewat
    tombol "📎 Upload BOQ"/"📎 Upload KML" (lihat _tombol_pilih_dok_target),
    biar urutannya: pilih BOQ/KML dulu -> baru muncul prompt lanjutannya
    (Tambah/Edit/Kembali, sama kayak mode isi-via-DM biasa) buat field itu
    doang. "➕ Tambah" & "♻️ Edit" SELALU muncul begitu target dipilih
    (Tambah = tinggal kirim file baru langsung; Edit = hapus semua file
    lama dulu baru upload ulang) — "🔍 Lihat" nyusul TAMBAHAN kalau field
    itu udah ada isinya."""
    kolom  = DOKFIELD_KEY_KE_KOLOM[field_key]
    jumlah = _hitung_file(getattr(tiket, kolom))
    label  = DOKFIELD_LABEL[field_key]

    baris_atas = [InlineKeyboardButton("➕ Tambah", callback_data=f"{CB_ISI_DOKTARGET}:{kode}:{field_key}")]
    if field_key in set(_field_dokumen_manageable(tiket, untuk_hapus=True)):
        baris_atas.append(
            InlineKeyboardButton("♻️ Edit (Hapus & Upload Ulang)", callback_data=f"{CB_HAPUS_DOK}:{kode}:{field_key}"),
        )
    rows = [baris_atas]
    if jumlah > 0:
        rows.append(
            [InlineKeyboardButton(f"🔍 Lihat {label} ({jumlah})", callback_data=f"{CB_LIHAT_DOK}:{kode}:{field_key}")],
        )
    return rows


def _baris_kelola_dokumen_isi(tiket: "Ticket", kode: str) -> list[list[InlineKeyboardButton]]:
    """Baris tombol "🔍 Lihat" + "🗑️ Hapus & Upload Ulang" untuk field
    dokumen yang MANAGEABLE lewat mode isi-via-DM sesuai status tiket
    SEKARANG (survey/BoQ&KML, foto progress lapangan — lihat
    _field_dokumen_manageable) DAN udah ada isinya. Dipakai di
    _tampilan_isi_dm biar tombol "🔍 Lihat" / "🗑️ Hapus & Upload Ulang"
    (kyk yang di kebutuhan material ada "➕ Tambah"/"♻️ Edit") tetap
    keliatan tiap kartu isi di-refresh, bukan cuma sekali pas sesi
    dimulai (lihat _mulai_sesi_dm_isi)."""
    rows: list[list[InlineKeyboardButton]] = []
    field_hapus_ok = set(_field_dokumen_manageable(tiket, untuk_hapus=True))
    for field_key in _field_dokumen_manageable(tiket):
        kolom = DOKFIELD_KEY_KE_KOLOM[field_key]
        jumlah = _hitung_file(getattr(tiket, kolom))
        if jumlah == 0:
            continue
        label = DOKFIELD_LABEL[field_key]
        rows.append([
            InlineKeyboardButton(f"🔍 Lihat {label} ({jumlah})", callback_data=f"{CB_LIHAT_DOK}:{kode}:{field_key}"),
        ])
        if field_key in field_hapus_ok:
            rows.append([
                InlineKeyboardButton(f"✏️ Edit (Hapus & Upload Ulang) {label}", callback_data=f"{CB_HAPUS_DOK}:{kode}:{field_key}"),
            ])
    return rows


async def _tolak_input_grup(context: ContextTypes.DEFAULT_TYPE, msg, kode: str) -> None:
    """Reply TEKS/DOKUMEN/FOTO ke kartu tiket di GRUP BROADCAST gak diproses
    lagi — grup sekarang cuma buat notifikasi. Kasih tau reply-nya diabaikan
    + arahkan ke DM bot, react 🚫 ke pesannya."""
    try:
        await context.bot.set_message_reaction(
            chat_id=msg.chat_id, message_id=msg.message_id, reaction=[ReactionTypeEmoji("🚫")],
        )
    except Exception:
        pass
    try:
        await msg.reply_text(
            f"🚫 Pesan ini tidak diproses karena grup ini hanya digunakan untuk notifikasi. "
            f"{_cara_isi(kode)} untuk mengisi tiket `{kode}`.",
            parse_mode="Markdown",
        )
    except Exception:
        pass


def _ringkas_draft(nilai: str | None, maks: int = 150) -> str:
    """Tampilan singkat draf teks yang sudah tersimpan, buat ditunjukkan
    balik ke user sebelum dia isi/edit lagi."""
    nilai = (nilai or "").strip()
    if not nilai:
        return "_(belum diisi)_"
    nilai = nilai[:maks] + "…" if len(nilai) > maks else nilai
    return _escape_markdown(nilai)


def _tombol_pilih_dok_target(kode: str, tiket: "Ticket", dok_target: str | None) -> list[InlineKeyboardButton]:
    """Tombol "📎 Upload BOQ" / "📎 Upload KML" — pilih field dokumen tujuan
    buat upload BERIKUTNYA di mode isi-via-DM (status need_boq_kml/
    ongoing_pengajuan, lihat CB_ISI_DOKTARGET/cb_isi_doktarget). Beda dari
    tombol Tambah/Edit teks yang sekali-pakai per pesan, target dokumen ini
    PERSISTEN sampai diganti ke target lain atau sesi berakhir — soalnya
    upload dokumen biasanya beberapa file sekaligus buat target yang sama.
    Tombol yang lagi aktif dikasih penanda ▶️, dan ✅ kalau field itu udah
    ada isinya."""
    def _label(field_key: str, teks: str) -> str:
        sudah_ada = bool(getattr(tiket, DOKFIELD_KEY_KE_KOLOM[field_key]))
        tanda = "▶️" if dok_target == field_key else ("✅" if sudah_ada else "📎")
        return f"{tanda} Upload {teks}"

    return [
        InlineKeyboardButton(_label("boq", "BOQ"), callback_data=f"{CB_ISI_DOKTARGET}:{kode}:boq"),
        InlineKeyboardButton(_label("kml", "KML"), callback_data=f"{CB_ISI_DOKTARGET}:{kode}:kml"),
    ]


def _tampilan_isi_dm(
    tiket: "Ticket", kode: str, dok_target: str | None = None,
) -> tuple[str, "InlineKeyboardMarkup | None"]:
    """Bangun (teks, keyboard) buat mode isi-via-DM — ringkas: draf field
    teks yang relevan (kalau ada) + tombol "➕ Tambah"/"♻️ Edit" buat pilih
    mode pesan berikutnya, dan tombol Finalisasi kalau sudah siap lanjut.
    Dipakai tiap kali sesi isi dibuka & tiap habis simpan, biar tampilannya
    konsisten di semua tahap. `dok_target` (kalau ada) nunjukkin field
    dokumen (boq/kml) yang lagi aktif dipilih di sesi SEKARANG, biar
    tombolnya keliatan lagi 'nyala' pas kartu di-refresh."""
    rows: list[list[InlineKeyboardButton]] = []

    def _tombol_mode() -> list[InlineKeyboardButton]:
        return [
            InlineKeyboardButton("➕ Tambah", callback_data=f"{CB_ISI_MODE}:{kode}:tambah"),
            InlineKeyboardButton("♻️ Edit", callback_data=f"{CB_ISI_MODE}:{kode}:edit"),
        ]

    if tiket.status == TicketStatus.waiting_survey:
        ada_draft = bool((tiket.kebutuhan_material or "").strip())
        teks = f"📝 *Kebutuhan Material* (draf): {_ringkas_draft(tiket.kebutuhan_material)}"
        if ada_draft:
            rows.append(_tombol_mode())
            rows.append([InlineKeyboardButton("✅ Finalisasi & Lanjut ke BoQ/KML", callback_data=f"{CB_LANJUT_BOQ}:{kode}")])
        else:
            teks += "\nKirim teks untuk mengisi."
    elif tiket.status == TicketStatus.need_boq_kml:
        ada_boq, ada_kml = bool(tiket.boq_file_ids), bool(tiket.kml_file_ids)
        if ada_boq and ada_kml:
            teks = "✅ Kebutuhan material, dokumen BOQ & KML lengkap."
        elif dok_target:
            teks = f"📎 Kirim dokumen {'BOQ' if dok_target == 'boq' else 'KML'} sekarang di chat ini."
        else:
            kurang = " & ".join(k for k, ada in (("BOQ", ada_boq), ("KML", ada_kml)) if not ada)
            teks = f"📎 Pilih tombol *Upload {kurang}* di bawah, lalu kirim dokumennya di chat ini."
        # Tombol Tambah/Edit buat kebutuhan_material (teks) SENGAJA gak
        # ditampilin lagi di sini — di status ini fokusnya upload BOQ/KML,
        # nunjukkin Tambah/Edit teks BARENGAN sama Tambah/Edit dokumen
        # bikin bingung & keliatan dobel/redundan (2 pasang tombol serupa).
        # Kebutuhan material tetap BISA diedit kapan aja lewat /status <kode>
        # -> tombol "✍️ Isi/Update Tiket" pas status masih waiting_survey,
        # atau kirim teks langsung di sini (default mode = timpa/edit).
        rows.append(_tombol_pilih_dok_target(kode, tiket, dok_target))
        if dok_target:
            rows.extend(_baris_kelola_dokumen_isi_target(tiket, kode, dok_target))
    elif tiket.status == TicketStatus.ongoing_pengajuan:
        if dok_target:
            teks = f"⏳ Menunggu Approve/Reject admin. Kirim dokumen {'BOQ' if dok_target == 'boq' else 'KML'} sekarang di chat ini."
        else:
            teks = "⏳ Menunggu Approve/Reject admin. Kebutuhan material & dokumen BOQ/KML masih bisa diperbarui."
        # (lihat catatan di branch need_boq_kml di atas — tombol Tambah/Edit
        # teks sengaja gak ditampilin lagi di sini biar gak dobel sama
        # Tambah/Edit dokumen BOQ/KML.)
        rows.append(_tombol_pilih_dok_target(kode, tiket, dok_target))
        if dok_target:
            rows.extend(_baris_kelola_dokumen_isi_target(tiket, kode, dok_target))
    elif tiket.status == TicketStatus.approved:
        ada_draft = bool((tiket.catatan_survey or "").strip())
        teks = f"📝 *Catatan Progress* (draf): {_ringkas_draft(tiket.catatan_survey)}"
        teks += "\nKirim teks/foto untuk mengisi." if not ada_draft else ""
        if ada_draft:
            rows.append(_tombol_mode())
        rows.extend(_baris_kelola_dokumen_isi(tiket, kode))
    else:
        teks = f"Tiket berstatus *{label_status(tiket.status)}* — tidak ada input yang diperlukan."

    # Tombol "🔙 Kembali" SELALU ada di kartu isi-via-DM — keluar dari mode
    # isi & balik nunjukin kartu Detail Lengkap tiket, biar user gampang
    # cek ringkasan/status tiket abis isi/upload tanpa perlu ketik ulang
    # /status <kode> dari awal.
    rows.append([InlineKeyboardButton("🔙 Kembali ke Ringkasan Tiket", callback_data=f"{CB_ISI_KEMBALI}:{kode}")])

    return teks, (InlineKeyboardMarkup(rows) if rows else None)


async def _ganti_kartu_isi(
    context: ContextTypes.DEFAULT_TYPE, sesi: dict, chat_id: int,
    text: str, kb: "InlineKeyboardMarkup | None",
    teks_lama_pengganti: str | None = None,
) -> None:
    """Tampilkan kartu mode isi-via-DM TERBARU sebagai PESAN BARU, sambil
    'nyegel' kartu lama (message_id di sesi["kartu_pesan_id"], kalau ada):
    - Copot tombolnya (biar gak bisa dipencet lagi / gak spam command dari
      kartu basi).
    - Kalau dikasih teks_lama_pengganti (dipakai abis berhasil simpan
      input), ganti juga ISI kartu lama itu jadi teks ringkas kayak
      "✅ Tersimpan." — biar keliatan itu cuma riwayat langkah yang udah
      kelar, bukan draf aktif. Kalau None (mis. pas buka ulang sesi lewat
      /isi), teksnya dibiarkan apa adanya, cuma tombolnya yang dicopot.
    Kartu baru dikirim terpisah supaya riwayat isi tiket tetap kebaca
    berurutan di chat, bukan satu bubble yang keedit berulang-ulang.
    Simpan message_id kartu baru balik ke sesi."""
    pesan_id_lama = sesi.get("kartu_pesan_id")
    if pesan_id_lama:
        try:
            if teks_lama_pengganti is not None:
                await context.bot.edit_message_text(
                    chat_id=chat_id, message_id=pesan_id_lama,
                    text=teks_lama_pengganti, parse_mode="Markdown",
                )
            else:
                await context.bot.edit_message_reply_markup(
                    chat_id=chat_id, message_id=pesan_id_lama, reply_markup=None,
                )
        except Exception:
            pass  # pesan lama gak bisa diedit (kadaluarsa/dihapus) -> gak masalah, lanjut kirim kartu baru
    sent = await context.bot.send_message(
        chat_id=chat_id, text=text, parse_mode="Markdown", reply_markup=kb,
    )
    sesi["kartu_pesan_id"] = sent.message_id


def _escape_markdown(text: str) -> str:
    """Escape karakter spesial legacy Markdown (_ * ` [) biar aman diselipkan
    ke tengah teks yang dikirim dengan parse_mode="Markdown". Tanpa ini,
    username/nama Telegram yang mengandung salah satu karakter ini (paling
    sering underscore) bisa bikin entity jadi ganjil/nggak ketutup -> Telegram
    lempar BadRequest "can't find end of the entity"."""
    if not text:
        return text
    for ch in ("_", "*", "`", "["):
        text = text.replace(ch, f"\\{ch}")
    return text


def _nama_user(user) -> str:
    """Format nama tampilan user Telegram (dipakai buat kolom *_by / jejak edit).
    Di-escape dulu karena hasilnya diselipkan ke teks parse_mode="Markdown"."""
    if user.username:
        return _escape_markdown(f"@{user.username}")
    return _escape_markdown(user.first_name or f"User#{user.id}")


def _catat_riwayat(tiket: "Ticket", keterangan: str) -> None:
    """Tambah 1 baris riwayat status ke tiket.riwayat_status (append-only).
    Dipanggil PERSIS sebelum session.commit() di tiap transisi status, jadi
    ikut kesimpan bareng perubahan status itu."""
    baris = f"{to_wib(datetime.utcnow()).strftime('%d-%m %H:%M')} — {keterangan}"
    tiket.riwayat_status = f"{tiket.riwayat_status}\n{baris}" if tiket.riwayat_status else baris


PESAN_NOTIF_PELAPOR = {
    TicketStatus.ongoing_pengajuan: (
        "⏳ Tiket Anda `{kode}` telah masuk tahap *Ongoing Pengajuan* "
        "dan sedang diproses oleh admin."
    ),
    TicketStatus.approved: (
        "✅ Tiket Anda `{kode}` telah *Disetujui*.\n\n"
        "Proses lapangan sedang berjalan.\n"
        "{catatan_progress}"
        "\nKami akan menginformasikan kembali jika ada perkembangan lebih lanjut."
    ),
    TicketStatus.rejected: "❌ Tiket Anda `{kode}` *Ditolak*. Alasan: {catatan}",
    TicketStatus.closed: (
        "🏁 Tiket Anda `{kode}` telah *Selesai (Closed)*.\n"
        "{catatan_progress}"
        "\nTerima kasih atas laporan Anda."
    ),
}


async def _notify_pelapor(bot, tiket: "Ticket") -> None:
    """DM ringkas ke pelapor tiap status tiketnya berubah, best-effort — kalau
    pelapor belum pernah /start bot ini atau udah blokir bot, gagal kirim
    diabaikan diam-diam (jangan sampai gagal notif nge-block alur utama)."""
    template = PESAN_NOTIF_PELAPOR.get(tiket.status)
    if not template:
        return
    try:
        # Catatan progress (catatan_survey) disertakan di notif approved & closed
        catatan_progress = ""
        if tiket.catatan_survey and tiket.status in (TicketStatus.approved, TicketStatus.closed):
            catatan_progress = f"\ud83d\udcd3 *Catatan teknisi:* {_escape_markdown(tiket.catatan_survey[:300])}"
            if len(tiket.catatan_survey) > 300:
                catatan_progress += "\u2026"
            catatan_progress += "\n"

        teks = template.format(
            kode=tiket.kode_tiket,
            catatan=_escape_markdown(tiket.alasan_tolak) or "-",
            catatan_progress=catatan_progress,
        )
        await bot.send_message(chat_id=tiket.telegram_user_id, text=teks, parse_mode="Markdown")
    except Exception as exc:
        logger.info("Gagal notif pelapor tiket %s (kemungkinan belum /start bot): %s", tiket.kode_tiket, exc)


async def _notify_pelapor_progress(bot, tiket: "Ticket", catatan_baru: str) -> None:
    """DM ringkas ke pelapor tiap kali teknisi UPDATE catatan progress lapangan
    (catatan_survey), terpisah dari _notify_pelapor yang cuma jalan pas STATUS
    tiket berubah. Best-effort, sama seperti _notify_pelapor."""
    cuplikan = catatan_baru[:300] + ("…" if len(catatan_baru) > 300 else "")
    cuplikan = _escape_markdown(cuplikan)
    try:
        await bot.send_message(
            chat_id=tiket.telegram_user_id,
            text=(
                f"📓 Update progress tiket Anda `{tiket.kode_tiket}`:\n\n"
                f"{cuplikan}"
            ),
            parse_mode="Markdown",
        )
    except Exception as exc:
        logger.info(
            "Gagal notif progress pelapor tiket %s (kemungkinan belum /start bot): %s",
            tiket.kode_tiket, exc,
        )


def _tombol_aksi_status(status: TicketStatus, kode: str) -> list[list[InlineKeyboardButton]]:
    """Tombol aksi status (Lanjut/Approve/Reject/Closed) sesuai status tiket
    saat ini — dipakai bareng di kartu ringkas maupun kartu detail."""
    rows: list[list[InlineKeyboardButton]] = []
    if status == TicketStatus.need_boq_kml:
        rows.append([InlineKeyboardButton("▶️ Lanjut Tiket", callback_data=f"{CB_LANJUT}:{kode}")])
    elif status == TicketStatus.ongoing_pengajuan:
        rows.append([
            InlineKeyboardButton("✅ Approve", callback_data=f"{CB_APPROVE}:{kode}"),
            InlineKeyboardButton("❌ Reject",  callback_data=f"{CB_REJECT}:{kode}"),
        ])
    elif status == TicketStatus.approved:
        rows.append([InlineKeyboardButton("🏁 Closed", callback_data=f"{CB_CLOSE}:{kode}")])
    # rejected & closed: tidak ada aksi status lanjutan (rejected tetap rejected permanen)

    # Tombol buat isi/update kebutuhan material, dokumen survey, atau foto
    # progress — TIDAK muncul di kartu grup broadcast (kartu itu sekarang
    # murni notifikasi tanpa tombol sama sekali), tapi muncul di sini karena
    # fungsi ini cuma dipakai buat kartu yang dibuka lewat /status atau
    # /cari (DM/chat pribadi). Tap tombol ini otomatis aktifin mode isi via
    # DM (lihat cb_mulai_isi()) — gak perlu ketik command /isi manual lagi.
    if status in (TicketStatus.waiting_survey, TicketStatus.need_boq_kml, TicketStatus.approved):
        rows.append([InlineKeyboardButton("✍️ Isi/Update Tiket", callback_data=f"{CB_MULAI_ISI}:{kode}")])
    return rows


def _baris_lihat_dokumen_ringkas(tiket: "Ticket") -> list[list[InlineKeyboardButton]]:
    """Baris tombol "🔍 Lihat <field> (n)" di kartu RINGKAS
    (keyboard_admin_tiket) — cuma buat field BOQ/KML/Progress yang RELEVAN
    sama status tiket SEKARANG dan UDAH ADA isinya, biar admin bisa
    langsung preview dari kartu ringkas tanpa perlu buka Detail Lengkap
    dulu. Sengaja gak include field "dokumen"/"foto" (lampiran awal dari
    pelapor) biar kartu ringkas gak penuh tombol.

    Status *ongoing_pengajuan* SENGAJA dikasih tombol "✏️ Edit <field>"
    juga (satu baris bareng "🔍 Lihat") — soalnya status ini SATU-SATUNYA
    yang gak dapat tombol "✍️ Isi/Update Tiket" (lihat _tombol_aksi_status),
    jadi butuh jalan pintas edit sendiri di sini. Status lain (need_boq_kml/
    approved) UDAH punya tombol Isi/Update Tiket buat itu, jadi Lihat-only
    biar gak dobel; closed sengaja gak bisa diedit sama sekali (riwayat
    final). Tap "✏️ Edit" -> _mulai_sesi_dm_isi konfirmasi Hapus & Upload
    Ulang, PERSIS alur Tambah/Edit yang sama kayak di kartu isi BOQ/KML."""
    field_relevan = {
        TicketStatus.need_boq_kml:      ["boq", "kml"],
        TicketStatus.ongoing_pengajuan: ["boq", "kml"],
        TicketStatus.approved:          ["boq", "kml", "progress"],
        TicketStatus.closed:            ["boq", "kml", "progress"],
    }.get(tiket.status, [])
    field_edit_ok = set(_field_dokumen_manageable(tiket, untuk_hapus=True)) if tiket.status == TicketStatus.ongoing_pengajuan else set()

    rows = []
    for field_key in field_relevan:
        kolom  = DOKFIELD_KEY_KE_KOLOM[field_key]
        jumlah = _hitung_file(getattr(tiket, kolom))
        if jumlah == 0:
            continue
        label = DOKFIELD_LABEL[field_key]
        baris = [InlineKeyboardButton(
            f"🔍 Lihat {label} ({jumlah})", callback_data=f"{CB_LIHAT_DOK}:{tiket.kode_tiket}:{field_key}",
        )]
        if field_key in field_edit_ok:
            baris.append(InlineKeyboardButton(
                f"✏️ Edit {label}", callback_data=f"{CB_HAPUS_DOK}:{tiket.kode_tiket}:{field_key}",
            ))
        rows.append(baris)
    return rows


def keyboard_admin_tiket(
    tiket: "Ticket", kategori_key: str | None = None, page: int = 0,
) -> InlineKeyboardMarkup | None:
    """Tombol di kartu RINGKAS: aksi status + baris "🔍 Lihat" VIEW-ONLY buat
    dokumen (BOQ/KML/Progress) yang udah ADA isinya (biar admin bisa cek
    cepat tanpa buka Detail Lengkap dulu — lihat
    _baris_lihat_dokumen_ringkas) + '📋 Detail Lengkap' [+ '⬅️ Daftar' kalau
    dibuka dari daftar /status, biar bisa balik ke daftar tanpa pesan
    baru]. kategori_key/page (kalau ada) ikut dibawa ke tombol Detail juga,
    biar pas balik dari detail -> ringkas, tombol Daftar-nya masih ada.
    Update kebutuhan material / catatan progress TIDAK pakai tombol — cukup
    reply TEKS langsung ke kartu ini (bot ngerti field mana yang dimaksud
    dari status tiket saat ini), biar gak nambah pesan prompt/konfirmasi
    yang bikin grup makin rame."""
    kode = tiket.kode_tiket
    rows = _tombol_aksi_status(tiket.status, kode)
    rows.extend(_baris_lihat_dokumen_ringkas(tiket))
    detail_cb = f"{CB_DETAIL}:{kode}:{kategori_key}:{page}" if kategori_key else f"{CB_DETAIL}:{kode}"
    baris_nav = [InlineKeyboardButton("📋 Detail Lengkap", callback_data=detail_cb)]
    if kategori_key:
        baris_nav.append(InlineKeyboardButton("⬅️ Daftar", callback_data=f"{CB_STCAT}:{kategori_key}:{page}"))
    rows.append(baris_nav)
    return InlineKeyboardMarkup(rows) if rows else None


def _baris_lihat_dokumen(tiket: "Ticket") -> list[list[InlineKeyboardButton]]:
    """Baris tombol "🔍 Lihat <field> (n)" untuk semua field dokumen yang
    ADA ISINYA di tiket ini. Dipakai di kartu Detail Lengkap
    (keyboard_admin_tiket_detail, /status) — SELALU view-only, gak ada
    tombol Edit/Tambah di sini sama sekali. Aksi edit dokumen (BOQ/KML)
    sekarang SELALU lewat kartu RINGKAS: tombol "✍️ Isi/Update Tiket"
    (status waiting_survey/need_boq_kml/approved) atau tombol "✏️ Edit"
    di sebelah "🔍 Lihat" (status ongoing_pengajuan — lihat
    _baris_lihat_dokumen_ringkas). Detail Lengkap dijaga tetap murni buat
    LIHAT biar gak ada 2 tempat beda buat aksi yang sama."""
    rows = []
    for field_key in _field_dokumen_lihat(tiket):
        kolom = DOKFIELD_KEY_KE_KOLOM[field_key]
        jumlah = _hitung_file(getattr(tiket, kolom))
        label = DOKFIELD_LABEL[field_key]
        rows.append([InlineKeyboardButton(
            f"🔍 Lihat {label} ({jumlah})", callback_data=f"{CB_LIHAT_DOK}:{tiket.kode_tiket}:{field_key}",
        )])
    return rows


def _kartu_status_detail(tiket: "Ticket", is_admin: bool) -> tuple[str, "InlineKeyboardMarkup | None"]:
    """Bangun (teks, keyboard) kartu Detail Lengkap 1 tiket — sama persis
    kayak yang dikirim `/status <kode>`. Difaktorin jadi helper terpisah
    biar bisa dipakai ulang di tempat lain juga, misal tombol "🔙 Kembali"
    di kartu isi-via-DM (cb_isi_kembali) yang perlu balik nunjukin
    ringkasan tiket abis user isi/upload, tanpa perlu nyuruh ketik ulang
    `/status <kode>` dari awal."""
    if is_admin:
        kb = keyboard_admin_tiket_detail(tiket)
    else:
        rows_nonadmin = _baris_lihat_dokumen(tiket)
        if tiket.status in (TicketStatus.waiting_survey, TicketStatus.need_boq_kml, TicketStatus.approved):
            rows_nonadmin.append([InlineKeyboardButton("✍️ Isi/Update Tiket", callback_data=f"{CB_MULAI_ISI}:{tiket.kode_tiket}")])
        kb = InlineKeyboardMarkup(rows_nonadmin) if rows_nonadmin else None
    return format_kartu_tiket_detail(tiket), kb


def keyboard_admin_tiket_detail(
    tiket: "Ticket", kategori_key: str | None = None, page: int = 0,
) -> InlineKeyboardMarkup:
    """Tombol di kartu DETAIL LENGKAP: aksi status + tombol "🔍 Lihat" buat
    tiap dokumen/foto yang udah ada isinya (biar bisa langsung diliat di
    Telegram tanpa masuk mode isi-via-DM dulu) + '🔙 Kembali' ke kartu
    ringkas [+ '⬅️ Daftar' kalau dibuka dari daftar /status]."""
    kode = tiket.kode_tiket
    rows = _tombol_aksi_status(tiket.status, kode)
    rows.extend(_baris_lihat_dokumen(tiket))
    ringkas_cb = f"{CB_RINGKAS}:{kode}:{kategori_key}:{page}" if kategori_key else f"{CB_RINGKAS}:{kode}"
    baris_nav = [InlineKeyboardButton("🔙 Kembali", callback_data=ringkas_cb)]
    if kategori_key:
        baris_nav.append(InlineKeyboardButton("⬅️ Daftar", callback_data=f"{CB_STCAT}:{kategori_key}:{page}"))
    rows.append(baris_nav)
    return InlineKeyboardMarkup(rows)


def _hitung_file(raw: str | None) -> int:
    return len([x for x in (raw or "").split(",") if x.strip()])


_KODE_DARI_KARTU_PATTERN = _re.compile(r"\b(IN[CK]-[A-Z0-9]+)\b")


def _ekstrak_kode_dari_kartu(text: str | None) -> str | None:
    """Ambil kode_tiket dari teks kartu tiket (dipakai buat cocokin reply upload
    walau kartu itu dikirim di luar grup broadcast, misal dari tombol /status).

    PENTING: Telegram MEMBUANG karakter markdown (backtick/asterisk) dari
    message.text yang diterima balik lewat webhook/polling saat pesan dikirim
    dengan parse_mode="Markdown" — jadi text yang sampai di sini SUDAH BERSIH
    dari backtick, bukan raw string yang kita kirim. Makanya di sini nyari
    pola kode tiket asli (prefix INC-/INK-) langsung, bukan nyari backtick."""
    if not text:
        return None
    m = _KODE_DARI_KARTU_PATTERN.search(text)
    return m.group(1) if m else None


def _cari_tiket_dari_reply(reply_msg) -> "Ticket | None":
    """Cocokkan pesan yang di-reply teknisi/admin ke sebuah kartu tiket:
    coba dulu via broadcast_message_id (kartu asli di grup broadcast),
    fallback ke ekstraksi kode_tiket dari teks kartu itu sendiri (dipakai
    kalau kartunya dibuka ulang lewat tombol /status, jadi message_id-nya
    beda dari yang tersimpan di broadcast_message_id)."""
    if not reply_msg:
        return None
    session = get_session()
    try:
        tiket = (
            session.query(Ticket)
            .filter_by(broadcast_message_id=reply_msg.message_id)
            .first()
        )
        if not tiket:
            kode_fallback = _ekstrak_kode_dari_kartu(reply_msg.text)
            if kode_fallback:
                tiket = session.query(Ticket).filter_by(kode_tiket=kode_fallback).first()
        return tiket
    finally:
        session.close()


async def _kirim_kartu_baru(bot, tiket: "Ticket") -> int | None:
    """
    Kirim KARTU BARU ke grup broadcast — TAPI SENGAJA CUMA buat 2 milestone
    status: waiting_survey (tiket baru dibuat) dan approved (siap progress
    lapangan). Status di antaranya (need_boq_kml, ongoing_pengajuan) DAN
    status akhir (rejected, closed) TIDAK memicu kirim/update kartu ke
    grup lagi — grup broadcast sekarang cuma buat 2 pengumuman penting itu
    aja, biar gak berisik tiap kali ada progress kecil (upload dokumen,
    approve/reject, dst). Progress detail tetap bisa dipantau kapan aja
    lewat `/status <kode>` di DM.

    Kalau status tiket SEKARANG bukan salah satu dari 2 itu, function ini
    cuma return None (no-op) — TIDAK ngirim, TIDAK hapus kartu lama, TIDAK
    ubah tiket.broadcast_message_id, biar kartu terakhir yang sempat
    ke-broadcast (biasanya kartu waiting_survey) tetap apa adanya nongkrong
    di grup sampai giliran approved baru diganti/update kartu barunya.

    Kartu di grup broadcast TANPA TOMBOL SAMA SEKALI — murni pesan
    informasi. Aksi admin (Lanjut Tiket/Approve/Reject/Closed) dan detail
    lengkap dilakukan lewat kartu `/status <kode>` (tombol-tombolnya ada
    di situ), bukan di kartu grup ini.

    Return message_id kartu baru (buat disimpan ke tiket.broadcast_message_id),
    atau None kalau di-skip (status gak relevan) ATAU gagal kirim kartu baru.
    """
    if tiket.status not in (TicketStatus.waiting_survey, TicketStatus.approved):
        return None

    global _LAST_BROADCAST_ERROR
    old_id = tiket.broadcast_message_id

    try:
        sent = await bot.send_message(
            chat_id=BROADCAST_GROUP_ID,
            text=format_kartu_tiket(tiket),
            parse_mode="Markdown",
        )
    except ChatMigrated as exc:
        pesan = (
            f"Grup broadcast sudah di-upgrade jadi supergroup — ID lama "
            f"`{BROADCAST_GROUP_ID}` di config sudah TIDAK BERLAKU LAGI. "
            f"ID barunya: `{exc.new_chat_id}`. Update BROADCAST_GROUP_ID di "
            f"config/.env ke ID baru itu, lalu restart bot."
        )
        logger.error("Grup broadcast %s migrasi ke supergroup, ID baru: %s", BROADCAST_GROUP_ID, exc.new_chat_id)
        _LAST_BROADCAST_ERROR = pesan
        return None
    except Exception as exc:
        logger.error("Gagal kirim kartu baru tiket %s: %s", tiket.kode_tiket, exc, exc_info=True)
        _LAST_BROADCAST_ERROR = str(exc)
        return None

    if old_id:
        try:
            await bot.delete_message(chat_id=BROADCAST_GROUP_ID, message_id=old_id)
        except Exception:
            pass  # kartu lama mungkin sudah dihapus/kadaluarsa duluan, abaikan

    return sent.message_id


async def _refresh_kartu_dan_simpan(bot, session, tiket: "Ticket") -> int | None:
    """Shortcut buat pola yang berulang di banyak handler: kirim kartu baru
    ke grup, simpan message_id-nya ke tiket kalau berhasil, lalu commit.
    Dipakai tiap kali status/isi tiket berubah dan kartunya perlu di-refresh.
    Return message_id baru (atau None kalau gagal kirim — DB tetap gak
    berubah, biar broadcast_message_id lama masih valid buat referensi)."""
    new_msg_id = await _kirim_kartu_baru(bot, tiket)
    if new_msg_id is not None:
        tiket.broadcast_message_id = new_msg_id
        session.commit()
    return new_msg_id


def format_kartu_tiket(t: "Ticket") -> str:
    """
    Kartu RINGKAS di grup broadcast QE — CUMA info yang benar-benar perlu
    dilihat sekilas: identitas tiket (kode/tipe/STO), keterangan singkat
    (apa yang perlu dikerjakan/diperbaiki), dan checklist progress sesuai
    status saat ini SAJA. Info detail kayak nama pemohon, no HP, lokasi,
    dokumen awal, riwayat status, dll SENGAJA gak ditampilin di sini — itu
    ada di tombol "📋 Detail Lengkap" -> format_kartu_tiket_detail().

    Checklist-nya SENGAJA nunjukkin per-field mana yang udah/belum ada
    (BOQ & KML dipisah, bukan digabung jadi 1 status), DAN kalau field
    teksnya (kebutuhan_material/catatan_survey) udah keisi, langsung
    ditampilin cuplikannya di sini juga — biar bisa keliatan progress-nya
    tanpa perlu buka Detail Lengkap / mode Isi-Update-Tiket dulu.
    """

    def _ringkas(teks: str | None, maks: int = 100) -> str:
        teks = (teks or "-").strip() or "-"
        teks = teks[:maks] + "…" if len(teks) > maks else teks
        return _escape_markdown(teks)

    def _cek_dok(file_ids: str | None) -> str:
        n = _hitung_file(file_ids)
        return f"✅ {n} file" if n else "❌ belum ada"

    progress_lines: list[str] = []
    cara_isi = _cara_isi(t.kode_tiket)

    if t.status == TicketStatus.waiting_survey:
        judul = "🆕 TIKET BARU"
        if (t.kebutuhan_material or "").strip():
            progress_lines.append(f"📝 *Kebutuhan Material:* {_ringkas(t.kebutuhan_material, 200)}")
            footer = f"\n✏️ Masih bisa diperbarui. {cara_isi}."
        else:
            footer = f"\n📩 Mohon lengkapi kebutuhan material. {cara_isi}."

    elif t.status in (TicketStatus.need_boq_kml, TicketStatus.ongoing_pengajuan):
        judul = "🔔 UPDATE TIKET"
        progress_lines.append(f"📄 *BOQ:* {_cek_dok(t.boq_file_ids)}")
        progress_lines.append(f"🗺️ *KML:* {_cek_dok(t.kml_file_ids)}")
        if t.status == TicketStatus.ongoing_pengajuan:
            footer = "\n⏳ _Menunggu Approve/Reject dari admin._"
        elif not (t.boq_file_ids and t.kml_file_ids):
            kurang = " & ".join(
                k for k, ada in (("BOQ", bool(t.boq_file_ids)), ("KML", bool(t.kml_file_ids))) if not ada
            )
            footer = f"\n📩 Mohon unggah dokumen {kurang}. {cara_isi}."
        else:
            footer = f"\n✅ Data telah lengkap. {cara_isi} untuk melanjutkan ke tahap berikutnya."

    elif t.status == TicketStatus.approved:
        judul = "🔔 UPDATE TIKET"
        progress_lines.append(f"🚧 *Progress:* {_cek_dok(t.progress_file_ids)}")
        if (t.catatan_survey or "").strip():
            progress_lines.append(f"📝 *Catatan Progress:* {_ringkas(t.catatan_survey, 200)}")
        footer = f"\n📩 Mohon lengkapi foto/catatan progress. {cara_isi}."

    elif t.status == TicketStatus.rejected:
        judul = "🔔 UPDATE TIKET"
        progress_lines.append(f"📝 Alasan: {_ringkas(t.alasan_tolak, 100)}")
        footer = ""

    elif t.status == TicketStatus.closed:
        judul = "🔔 UPDATE TIKET"
        progress_lines.append(
            f"📄 BOQ {_hitung_file(t.boq_file_ids)} · 🗺️ KML {_hitung_file(t.kml_file_ids)} · "
            f"🚧 Progress {_hitung_file(t.progress_file_ids)} file"
        )
        footer = ""

    else:
        judul = "🔔 UPDATE TIKET"
        footer = ""

    progress_block = "\n".join(progress_lines)
    isi_bawah = "\n".join(x for x in (progress_block, footer.lstrip("\n")) if x)
    dibuka = to_wib(t.created_at)
    return (
        f"{judul} — *{label_status_judul(t.status)}*\n"
        f"🎫 *Tiket {t.kode_tiket}*\n\n"
        f"{label_tipe(t.tipe_qe)} · {_escape_markdown(t.sto)}\n"
        f"📝 {_ringkas(t.keterangan, 140)}\n"
        f"🕒 Dibuka {dibuka.strftime('%d-%m-%Y %H:%M')} WIB\n"
        f"{'─' * 24}\n"
        f"{isi_bawah}"
    )


def format_kartu_tiket_detail(t: "Ticket") -> str:
    """Detail LENGKAP tiket — ditampilkan sebagai pesan terpisah saat tombol
    '📋 Detail Lengkap' di kartu ringkas (format_kartu_tiket) ditekan."""
    extra = ""
    if t.status == TicketStatus.rejected and t.alasan_tolak:
        extra = f"\n📝 *Alasan Ditolak* : {_escape_markdown(t.alasan_tolak)}"
    elif t.status == TicketStatus.closed and t.alasan_tolak:
        extra = f"\n📝 *Catatan*        : {_escape_markdown(t.alasan_tolak)}"

    sumber_line = ""
    if t.jenis_dokumen is None:
        sumber_line = f"🗣️ *Sumber Laporan* : {_escape_markdown(t.sumber_laporan) or '-'}\n"

    # Footer instruksi cuma ditampilkan di status yang MEMANG lagi butuh
    # sesuatu dari teknisi — di status lain (mis. ongoing_pengajuan, yang
    # lagi nunggu approve/reject admin) footer ini dihapus supaya nggak
    # bikin bingung. Update kebutuhan material / catatan progress cukup
    # reply TEKS ke kartu ini langsung, gak perlu tombol.
    cara_isi = _cara_isi(t.kode_tiket)
    if t.status == TicketStatus.waiting_survey:
        footer = f"\n\n📩 Mohon lengkapi daftar kebutuhan material. {cara_isi}."
    elif t.status == TicketStatus.need_boq_kml:
        if not (t.boq_file_ids and t.kml_file_ids):
            kurang = " & ".join(
                k for k, ada in (("BOQ", bool(t.boq_file_ids)), ("KML", bool(t.kml_file_ids))) if not ada
            )
            footer = f"\n\n📩 Mohon unggah dokumen {kurang}. {cara_isi}."
        else:
            footer = (
                "\n\n✅ _Data sudah lengkap — tekan \"Lanjut Tiket\" untuk melanjutkan._"
                f"\nUntuk mengubah kebutuhan material atau dokumen BOQ/KML: {cara_isi}."
            )
    elif t.status == TicketStatus.approved:
        footer = (
            f"\n\n📩 Mohon unggah foto progress lapangan atau perbarui catatan progress. "
            f"{cara_isi}."
        )
    else:
        footer = ""

    def _ringkas(teks: str | None, maks: int = 200) -> str:
        teks = (teks or "-").strip() or "-"
        return teks[:maks] + "…" if len(teks) > maks else teks

    def _jejak_edit(updated_at, updated_by) -> str:
        if not updated_at:
            return ""
        siapa = f" oleh {updated_by}" if updated_by else ""
        return f"\n     _diedit terakhir{siapa}, {to_wib(updated_at).strftime('%d-%m-%Y %H:%M')} WIB_"

    # Kebutuhan Material ditampilkan di SEMUA status begitu tiket sudah
    # melewati waiting_survey (isinya adalah bagian permanen dari riwayat
    # tiket — kartu Detail Lengkap harus selalu menunjukkan detail penuh,
    # bukan menyembunyikannya begitu status berpindah ke tahap berikutnya).
    kebutuhan_line = ""
    if t.status != TicketStatus.waiting_survey or t.kebutuhan_material:
        kebutuhan_line = (
            f"🧾 *Kebutuhan Material* : {_ringkas(t.kebutuhan_material)}"
            f"{_jejak_edit(t.kebutuhan_material_updated_at, t.kebutuhan_material_updated_by)}\n"
        )

    dok_boq_kml_line = ""
    if t.status in (TicketStatus.need_boq_kml, TicketStatus.ongoing_pengajuan,
                     TicketStatus.approved, TicketStatus.rejected, TicketStatus.closed):
        dok_boq_kml_line = (
            f"📄 *Dokumen BOQ* : {_hitung_file(t.boq_file_ids)} file\n"
            f"🗺️ *Dokumen KML* : {_hitung_file(t.kml_file_ids)} file\n"
        )

    # Catatan progress cuma relevan (dan cuma ditampilin) pas status approved
    # — ini bukan lagi soal "survei", tapi update progress pengerjaan lapangan.
    catatan_line = ""
    if t.status == TicketStatus.approved:
        catatan_line = (
            f"📓 *Catatan Progress* : {_ringkas(t.catatan_survey)}"
            f"{_jejak_edit(t.catatan_survey_updated_at, t.catatan_survey_updated_by)}\n"
        )

    riwayat_block = ""
    if t.riwayat_status:
        baris_riwayat = t.riwayat_status.strip().split("\n")[-5:]  # 5 terakhir aja, biar kartu gak kepanjangan
        riwayat_block = "\n📜 *Riwayat:*\n" + "\n".join(f"  • {b}" for b in baris_riwayat)

    return (
        f"🎫 *TIKET QE* `{t.kode_tiket}`\n"
        f"{'═' * 28}\n"
        f"🏷️ *Tipe*         : {label_tipe(t.tipe_qe)}\n"
        f"🏢 *STO*          : {_escape_markdown(t.sto)}\n"
        f"👤 *Nama Pemohon* : {_escape_markdown(t.nama_pemohon)}\n"
        f"📞 *No. HP*       : {_escape_markdown(t.no_hp)}\n"
        f"📝 *Keterangan*   : {_escape_markdown(t.keterangan)}\n"
        f"📍 *Lokasi*       : {_escape_markdown(t.lokasi_display())}\n"
        f"📂 *Dokumen*      : {label_dokumen(t.jenis_dokumen)} ({_hitung_file(t.dokumen_file_ids)} file)\n"
        f"🖼️ *Foto Lokasi* : {_hitung_file(t.foto_file_ids)} file\n"
        f"{sumber_line}"
        f"{kebutuhan_line}"
        f"{dok_boq_kml_line}"
        f"{catatan_line}"
        f"🚧 *Foto Progress*  : {_hitung_file(t.progress_file_ids)} file\n"
        f"🔖 *Status*       : {label_status_tampilan(t)}"
        f"{extra}\n"
        f"{'═' * 28}\n"
        f"⏰ {to_wib(t.created_at).strftime('%d-%m-%Y %H:%M')} WIB"
        f"{riwayat_block}"
        f"{footer}"
    )


async def cb_lihat_detail(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Tombol '📋 Detail Lengkap' — ganti tampilan kartu yang lagi aktif jadi
    detail lengkap. Di grup broadcast: hapus kartu lama + kirim baru (biar
    posisinya bump ke bawah). Di luar grup (mis. daftar /status): EDIT pesan
    yang sama di tempat, biar seluruh alur (daftar -> ringkas -> detail ->
    balik) tetap 1 pesan aja, gak numpuk."""
    query = update.callback_query
    parts = query.data.split(":")
    kode = parts[1]
    kategori_key = parts[2] if len(parts) > 2 and parts[2] != "None" else None
    page = int(parts[3]) if len(parts) > 3 else 0
    await query.answer()
    is_admin = query.from_user.id in ADMIN_USER_IDS
    await _ganti_tampilan_kartu(context, query.message, kode, ke_detail=True, is_admin=is_admin, kategori_key=kategori_key, page=page)


async def cb_kembali_ringkas(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Tombol '🔙 Kembali' di kartu detail — balik ke kartu ringkas."""
    query = update.callback_query
    parts = query.data.split(":")
    kode = parts[1]
    kategori_key = parts[2] if len(parts) > 2 and parts[2] != "None" else None
    page = int(parts[3]) if len(parts) > 3 else 0
    await query.answer()
    is_admin = query.from_user.id in ADMIN_USER_IDS
    await _ganti_tampilan_kartu(context, query.message, kode, ke_detail=False, is_admin=is_admin, kategori_key=kategori_key, page=page)


async def _ganti_tampilan_kartu(
    context: ContextTypes.DEFAULT_TYPE, pesan_lama, kode: str, ke_detail: bool,
    is_admin: bool = True, kategori_key: str | None = None, page: int = 0,
) -> None:
    """Ganti tampilan `pesan_lama` (ringkas <-> detail). Kalau ini kartu di
    grup broadcast (dilacak lewat tiket.broadcast_message_id), hapus yang
    lama + kirim baru (biar bump ke posisi paling bawah/baru di grup).
    Di chat lain (mis. daftar /status pribadi), EDIT pesan yang sama di
    tempat — gak perlu delete/kirim baru karena gak ada kebutuhan "bump
    posisi" di situ, dan biar seluruh alur tetap 1 pesan.

    is_admin=False cuma dikasih tombol toggle ringkas/detail (+ balik ke
    daftar kalau kategori_key ada), tanpa tombol aksi status — non-admin
    memang gak boleh trigger perubahan status."""
    session = get_session()
    try:
        tiket: Ticket | None = session.query(Ticket).filter_by(kode_tiket=kode).first()
        if not tiket:
            try:
                await context.bot.edit_message_text(
                    chat_id=pesan_lama.chat_id, message_id=pesan_lama.message_id,
                    text=f"❌ Tiket `{kode}` tidak ditemukan (mungkin sudah berubah).",
                    parse_mode="Markdown",
                )
            except Exception:
                pass
            return

        if ke_detail:
            teks = format_kartu_tiket_detail(tiket)
            if is_admin:
                kb = keyboard_admin_tiket_detail(tiket, kategori_key, page)
            else:
                baris = [InlineKeyboardButton("🔙 Kembali", callback_data=f"{CB_RINGKAS}:{kode}:{kategori_key}:{page}" if kategori_key else f"{CB_RINGKAS}:{kode}")]
                if kategori_key:
                    baris.append(InlineKeyboardButton("⬅️ Daftar", callback_data=f"{CB_STCAT}:{kategori_key}:{page}"))
                rows_detail_nonadmin = _baris_lihat_dokumen(tiket)
                rows_detail_nonadmin.append(baris)
                kb = InlineKeyboardMarkup(rows_detail_nonadmin)
        else:
            teks = format_kartu_tiket(tiket)
            if is_admin:
                kb = keyboard_admin_tiket(tiket, kategori_key, page)
            else:
                baris = [InlineKeyboardButton("📋 Detail Lengkap", callback_data=f"{CB_DETAIL}:{kode}:{kategori_key}:{page}" if kategori_key else f"{CB_DETAIL}:{kode}")]
                if kategori_key:
                    baris.append(InlineKeyboardButton("⬅️ Daftar", callback_data=f"{CB_STCAT}:{kategori_key}:{page}"))
                rows_nonadmin = [baris]
                rows_nonadmin.extend(_baris_lihat_dokumen_ringkas(tiket))
                if tiket.status in (TicketStatus.waiting_survey, TicketStatus.need_boq_kml, TicketStatus.approved):
                    rows_nonadmin.append([InlineKeyboardButton("✍️ Isi/Update Tiket", callback_data=f"{CB_MULAI_ISI}:{kode}")])
                kb = InlineKeyboardMarkup(rows_nonadmin)

        # Grup broadcast SAMA SEKALI TANPA TOMBOL (lihat _kirim_kartu_baru) —
        # dipaksa None di sini juga buat jaga-jaga kalau _ganti_tampilan_kartu
        # ini dipicu di dalam grup itu sendiri (mis. /status dijalankan
        # langsung di grup, bukan di DM).
        if pesan_lama.chat_id == BROADCAST_GROUP_ID:
            kb = None

        # Kartu di grup broadcast: delete+kirim baru biar bump ke bawah.
        # Chat lain (daftar /status pribadi dll): edit di tempat, 1 pesan aja.
        if pesan_lama.chat_id == BROADCAST_GROUP_ID:
            try:
                sent = await context.bot.send_message(
                    chat_id=pesan_lama.chat_id, text=teks, parse_mode="Markdown", reply_markup=kb,
                )
            except Exception as exc:
                logger.error("Gagal kirim kartu pengganti tiket %s: %s", kode, exc)
                return
            try:
                await context.bot.delete_message(chat_id=pesan_lama.chat_id, message_id=pesan_lama.message_id)
            except Exception:
                pass
            if tiket.broadcast_message_id == pesan_lama.message_id:
                tiket.broadcast_message_id = sent.message_id
                session.commit()
        else:
            try:
                await context.bot.edit_message_text(
                    chat_id=pesan_lama.chat_id, message_id=pesan_lama.message_id,
                    text=teks, parse_mode="Markdown", reply_markup=kb,
                )
            except Exception as exc:
                logger.error("Gagal edit kartu tiket %s: %s", kode, exc)
    finally:
        session.close()


def ringkasan_tiket(data: dict) -> str:
    """Format ringkasan data tiket dari context.user_data untuk konfirmasi."""
    lokasi_str = data.get("lokasi_display", "-")
    sumber_line = ""
    if data.get("jenis_dokumen") is None:
        sumber_line = f"🗣️ *Sumber Laporan* : {data.get('sumber_laporan', '-')}\n"
    return (
        f"📋 *Ringkasan Laporan QE*\n"
        f"{'─' * 30}\n"
        f"🏷️ *Tipe QE*      : {data.get('tipe_label', '-')}\n"
        f"🏢 *STO*          : {data.get('sto', '-')}\n"
        f"👤 *Nama Pemohon* : {data.get('nama', '-')}\n"
        f"📞 *No. HP*       : {data.get('kontak', '-')}\n"
        f"📝 *Keterangan*   : {data.get('keterangan', '-')}\n"
        f"↩️ *Feedback to*  : {data.get('feedback_to') or '-'}\n"
        f"📍 *Lokasi*       : {lokasi_str}\n"
        f"📂 *Dokumen*      : {data.get('dok_label', '-')} ({len(data.get('dokumen_file_ids', []))} file)\n"
        f"{sumber_line}"
        f"🖼️ *Foto*         : {len(data.get('foto_file_ids', []))} file\n"
        f"{'─' * 30}\n"
        f"Kirim laporan ini?"
    )


def keyboard_tipe_qe() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(_tambah_tombol_batal([
        [InlineKeyboardButton("🔧 Preventif", callback_data=f"{CB_TIPE}:preventif")],
        [InlineKeyboardButton("🚛 Relokasi",  callback_data=f"{CB_TIPE}:relokasi")],
    ]))


def keyboard_sto() -> InlineKeyboardMarkup:
    """Tombol pilihan STO dari STO_LIST, disusun 3 kolom per baris."""
    rows = []
    for i in range(0, len(STO_LIST), 3):
        rows.append([
            InlineKeyboardButton(kode, callback_data=f"{CB_STO}:{kode}")
            for kode in STO_LIST[i:i + 3]
        ])
    return InlineKeyboardMarkup(_tambah_tombol_batal(rows))


def keyboard_jenis_dokumen() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(_tambah_tombol_batal([
        [InlineKeyboardButton("📄 Surat Permohonan", callback_data=f"{CB_DOKUMEN}:surat_permohonan")],
        [InlineKeyboardButton("📋 Surat Permintaan",  callback_data=f"{CB_DOKUMEN}:surat_pelaporan")],
        [InlineKeyboardButton("🚫 Tidak Ada Surat",   callback_data=f"{CB_DOKUMEN}:{DOK_TIDAK_ADA}")],
    ]))


def keyboard_konfirmasi() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(_tambah_tombol_batal([
        [
            InlineKeyboardButton("✅ Ya, Kirim", callback_data=f"{CB_KONFIRM}:ya"),
            InlineKeyboardButton("✏️ Ulangi",   callback_data=f"{CB_KONFIRM}:ulangi"),
        ],
    ]))


def keyboard_share_lokasi() -> ReplyKeyboardMarkup:
    """Keyboard dengan tombol native share location Telegram."""
    return ReplyKeyboardMarkup(
        [[KeyboardButton("📍 Bagikan Lokasi Saya", request_location=True)]],
        one_time_keyboard=True,
        resize_keyboard=True,
        input_field_placeholder="Bagikan lokasi atau ketik teks...",
    )


def keyboard_dokumen_upload_status() -> InlineKeyboardMarkup:
    """Tombol setelah tiap dokumen diterima: lanjut kirim lagi atau selesai."""
    return InlineKeyboardMarkup(_tambah_tombol_batal([
        [InlineKeyboardButton("✅ Selesai, Lanjut", callback_data=f"{CB_SELESAI_DOK}:ya")],
    ]))


def keyboard_foto_upload_status() -> InlineKeyboardMarkup:
    """Tombol setelah tiap foto diterima: lanjut kirim lagi atau selesai."""
    return InlineKeyboardMarkup(_tambah_tombol_batal([
        [InlineKeyboardButton("✅ Selesai, Lanjut", callback_data=f"{CB_SELESAI_FOTO}:ya")],
    ]))


def keyboard_foto_awal() -> InlineKeyboardMarkup:
    """Tombol di awal langkah foto (belum ada foto sama sekali): skip atau batal."""
    return InlineKeyboardMarkup(_tambah_tombol_batal([
        [InlineKeyboardButton("⏭️ Tidak Ada Foto Tambahan", callback_data=f"{CB_SKIP_FOTO}:ya")],
    ]))


def keyboard_menu_utama(is_admin: bool = False) -> ReplyKeyboardMarkup:
    """Tombol menu utama, selalu tampil di keyboard bawah — pengganti ketik
    command manual. Baris '📊 Cek Status' sendirian di ATAS cuma buat admin
    (/cari sengaja gak dikasih tombol — butuh ngetik kata kunci, gak ada
    gunanya jadi tombol). Baris 📋 Lapor + 🆘 Bantuan selalu ada buat semua
    user."""
    baris = []
    if is_admin:
        baris.append([KeyboardButton(MENU_STATUS_TEXT)])
    baris.append([KeyboardButton(MENU_LAPOR_TEXT), KeyboardButton(MENU_BANTUAN_TEXT)])
    return ReplyKeyboardMarkup(baris, resize_keyboard=True)


# ─────────────────────────────────────────────────────────────
# /lapor — Alur pelaporan QE (ConversationHandler)
# ─────────────────────────────────────────────────────────────

async def lapor_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Entry point /lapor (bisa dipicu command /lapor ATAU tombol menu utama)."""
    context.user_data.clear()
    await update.message.reply_text(
        "📡 *QE Report Bot*\n\n"
        "Silakan pilih *Tipe QE* yang akan dilaporkan:",
        parse_mode="Markdown",
        reply_markup=keyboard_tipe_qe(),
    )
    return ST_TIPE


async def cb_batal_tanya(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Tombol '❌ Batal' ditekan -> tampilkan konfirmasi Ya/Tidak."""
    query = update.callback_query
    await query.answer()
    await query.message.reply_text(
        "⚠️ *Yakin ingin membatalkan laporan ini?*\n"
        "Semua data yang sudah diisi akan hilang.",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup([
            [
                InlineKeyboardButton("✅ Ya, Batalkan", callback_data=f"{CB_BATAL}:ya"),
                InlineKeyboardButton("↩️ Tidak, Lanjutkan", callback_data=f"{CB_BATAL}:tidak"),
            ]
        ]),
    )
    # Tetap di state yang sama sampai user pilih Ya/Tidak
    return None


async def cb_batal_konfirmasi(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Tombol Ya/Tidak pada konfirmasi pembatalan."""
    query = update.callback_query
    await query.answer()
    pilihan = query.data.split(":", 1)[1]

    if pilihan == "ya":
        context.user_data.clear()
        await query.edit_message_text("❌ Laporan dibatalkan.")
        await query.get_bot().send_message(
            chat_id=query.message.chat_id,
            text="Ketik /lapor atau tap tombol menu untuk membuat laporan baru.",
            reply_markup=keyboard_menu_utama(query.from_user.id in ADMIN_USER_IDS),
        )
        return ConversationHandler.END

    await query.edit_message_text("↩️ Dibatalkan. Silakan lanjutkan mengisi laporan.")
    return None

async def lapor_tipe(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Terima pilihan tipe QE."""
    query = update.callback_query
    await query.answer()
    tipe_val = query.data.split(":", 1)[1]
    tipe = QEType(tipe_val)
    context.user_data["tipe"] = tipe
    context.user_data["tipe_label"] = label_tipe(tipe)

    await query.edit_message_text(
        f"✅ Tipe: *{label_tipe(tipe)}*\n\n"
        f"Silakan pilih *STO*:",
        parse_mode="Markdown",
        reply_markup=keyboard_sto(),
    )
    return ST_STO


async def lapor_sto(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Terima pilihan STO dari tombol (STO_LIST), lalu kirim template data pelapor."""
    query = update.callback_query
    await query.answer()
    sto = query.data.split(":", 1)[1]
    context.user_data["sto"] = sto

    await query.edit_message_text(
        f"✅ STO: *{sto}*\n\n"
        f"Silakan isi data pelapor dengan menyalin *(copy)* template di bawah ini, "
        f"lalu lengkapi tiap baris (jangan ubah format-nya):",
        parse_mode="Markdown",
    )
    await query.get_bot().send_message(
        chat_id=query.message.chat_id,
        text=f"```\n{TEMPLATE_DATA_PELAPOR}\n```",
        parse_mode="Markdown",
    )
    return ST_DATA_TEMPLATE


def _kirim_ulang_template(alasan: str):
    return (
        f"❗ {alasan}\n\n"
        f"Mohon salin ulang template di bawah, isi tiap baris tanpa mengubah "
        f"format-nya (`Nama Pemohon:`, `No. Handphone:`, `Keterangan:`, "
        f"`Feedback to:`):\n\n"
        f"```\n{TEMPLATE_DATA_PELAPOR}\n```"
    )


def keyboard_data_konfirmasi() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(_tambah_tombol_batal([
        [
            InlineKeyboardButton("✅ Data Benar, Lanjut", callback_data=f"{CB_DATA_KONFIRM}:ya"),
            InlineKeyboardButton("✏️ Isi Ulang",          callback_data=f"{CB_DATA_KONFIRM}:ulangi"),
        ],
    ]))


async def lapor_data_template(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """
    Terima & parse template STO/Nama Pemohon/No. HP/Keterangan/Feedback to sekaligus.
    Kalau format tidak sesuai template, user diminta mengisi ulang.
    """
    context.user_data.pop("_confirm_batal", None)
    teks = update.message.text.strip()
    match = _TEMPLATE_PATTERN.search(teks)

    if not match:
        await update.message.reply_text(
            _kirim_ulang_template(
                "Format tidak sesuai template. Pastikan ada 4 baris: "
                "Nama Pemohon, No. Handphone, Keterangan, dan Feedback to."
            ),
            parse_mode="Markdown",
        )
        return ST_DATA_TEMPLATE

    nama        = match.group("nama").strip()
    kontak      = match.group("kontak").strip()
    keterangan  = match.group("keterangan").strip()
    feedback_to = match.group("feedback_to").strip()

    if len(nama) < 2:
        await update.message.reply_text(
            _kirim_ulang_template("Nama Pemohon belum diisi / terlalu pendek."),
            parse_mode="Markdown",
        )
        return ST_DATA_TEMPLATE

    digits = "".join(c for c in kontak if c.isdigit())
    if not (KONTAK_MIN_DIGIT <= len(digits) <= KONTAK_MAX_DIGIT):
        await update.message.reply_text(
            _kirim_ulang_template(
                f"No. Handphone tidak valid — harus {KONTAK_MIN_DIGIT}\u2013{KONTAK_MAX_DIGIT} digit angka "
                f"(contoh: 08123456789 atau +6281234567890). Anda memasukkan {len(digits)} digit."
            ),
            parse_mode="Markdown",
        )
        return ST_DATA_TEMPLATE

    if len(keterangan) < 10:
        await update.message.reply_text(
            _kirim_ulang_template("Keterangan terlalu singkat, isi lebih lengkap."),
            parse_mode="Markdown",
        )
        return ST_DATA_TEMPLATE

    # Simpan sementara — belum final sebelum dikonfirmasi user
    # (sto sudah tersimpan lebih dulu dari step pilih STO / lapor_sto)
    context.user_data["nama"]        = nama
    context.user_data["kontak"]      = kontak
    context.user_data["keterangan"]  = keterangan
    context.user_data["feedback_to"] = feedback_to or None

    await update.message.reply_text(
        f"📋 *Konfirmasi Data Pelapor*\n"
        f"{'─' * 28}\n"
        f"🏢 *STO*          : {context.user_data.get('sto', '-')}\n"
        f"👤 *Nama Pemohon* : {nama}\n"
        f"📞 *No. HP*       : {kontak}\n"
        f"📝 *Keterangan*   : {keterangan}\n"
        f"↩️ *Feedback to*  : {feedback_to or '-'}\n"
        f"{'─' * 28}\n"
        f"Apakah data di atas sudah benar?",
        parse_mode="Markdown",
        reply_markup=keyboard_data_konfirmasi(),
    )
    return ST_DATA_KONFIRM


async def lapor_data_konfirmasi(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Tangani tombol konfirmasi data pelapor (ya / isi ulang)."""
    query = update.callback_query
    await query.answer()
    pilihan = query.data.split(":", 1)[1]

    if pilihan == "ulangi":
        # STO TIDAK dihapus — itu dipilih via tombol terpisah, bukan bagian
        # template teks ini, jadi tetap dipertahankan saat isi ulang.
        for k in ("nama", "kontak", "keterangan", "feedback_to"):
            context.user_data.pop(k, None)
        await query.edit_message_text(
            "✏️ Silakan isi ulang, salin template di bawah:",
        )
        await query.get_bot().send_message(
            chat_id=query.message.chat_id,
            text=f"```\n{TEMPLATE_DATA_PELAPOR}\n```",
            parse_mode="Markdown",
        )
        return ST_DATA_TEMPLATE

    await query.edit_message_text("✅ Data pelapor dikonfirmasi.")
    await query.get_bot().send_message(
        chat_id=query.message.chat_id,
        text=(
            "Sekarang, bagikan *lokasi/titik gangguan*.\n\n"
            "Tekan tombol di bawah untuk berbagi lokasi GPS, "
            "atau *ketik deskripsi lokasi* jika tidak bisa berbagi GPS:"
        ),
        parse_mode="Markdown",
        reply_markup=keyboard_share_lokasi(),
    )
    return ST_LOKASI


async def lapor_lokasi_native(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Terima lokasi dari Telegram location share (lat/lon)."""
    context.user_data.pop("_confirm_batal", None)
    loc = update.message.location
    context.user_data["latitude"]  = loc.latitude
    context.user_data["longitude"] = loc.longitude
    context.user_data["lokasi_display"] = f"📍 {loc.latitude:.6f}, {loc.longitude:.6f}"

    await update.message.reply_text(
        f"📍 Lokasi diterima: `{loc.latitude:.6f}, {loc.longitude:.6f}`",
        parse_mode="Markdown",
        reply_markup=ReplyKeyboardRemove(),
    )
    await update.message.reply_text(
        "Pilih jenis dokumen yang dilampirkan:",
        reply_markup=keyboard_jenis_dokumen(),
    )
    return ST_DOKUMEN_JENIS

async def lapor_lokasi_teks(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Terima lokasi dalam bentuk teks (fallback)."""
    context.user_data.pop("_confirm_batal", None)
    teks = update.message.text.strip()
    if len(teks) < 5:
        await update.message.reply_text(
            "❗ Deskripsi lokasi terlalu singkat. "
            "Mohon tulis lebih detail atau gunakan tombol share lokasi."
        )
        return ST_LOKASI

    context.user_data["lokasi_teks"]    = teks
    context.user_data["latitude"]       = None
    context.user_data["longitude"]      = None
    context.user_data["lokasi_display"] = f"📝 {teks}"

    await update.message.reply_text(
        f"📝 Lokasi dicatat: _{teks}_\n\n"
        f"Pilih *jenis dokumen* yang dilampirkan:",
        parse_mode="Markdown",
        reply_markup=ReplyKeyboardRemove(),
    )
    # Langsung ke pilih dokumen — pakai inline keyboard
    await update.message.reply_text(
        "Pilih jenis dokumen:",
        reply_markup=keyboard_jenis_dokumen(),
    )
    return ST_DOKUMEN_JENIS


async def lapor_dokumen_jenis_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Terima pilihan jenis dokumen dari inline keyboard (termasuk opsi 'Tidak Ada Surat')."""
    query = update.callback_query
    await query.answer()
    dok_val = query.data.split(":", 1)[1]

    if dok_val == DOK_TIDAK_ADA:
        context.user_data["jenis_dokumen"] = None
        context.user_data["dok_label"] = label_dokumen(None)
        await query.edit_message_text(
            "🚫 *Tidak Ada Surat*\n\n"

            "Mohon isi *sumber/asal permintaan laporan ini*:",
            parse_mode="Markdown",
        )
        return ST_SUMBER_LAPORAN

    dok = DocumentType(dok_val)
    context.user_data["jenis_dokumen"] = dok
    context.user_data["dok_label"] = label_dokumen(dok)

    await query.edit_message_text(
        f"📂 *{label_dokumen(dok)}*\n\n"
        f"Kirim dokumennya sekarang (foto atau file PDF).\n"
        f"Bisa kirim *lebih dari 1 file* satu per satu, nanti muncul tombol "
        f"*Selesai* setelah file pertama diterima.",
        parse_mode="Markdown",
    )
    return ST_DOKUMEN_UPLOAD


async def lapor_sumber_laporan(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Terima teks sumber/asal permintaan laporan (dipakai kalau tidak ada surat)."""
    context.user_data.pop("_confirm_batal", None)
    teks = update.message.text.strip()

    if len(teks) < 5:
        await update.message.reply_text(
            "❗ Mohon jelaskan sumber permintaan laporan ini lebih lengkap "
            "(minimal 5 karakter) — dari siapa/instansi apa permintaan ini berasal."
        )
        return ST_SUMBER_LAPORAN

    context.user_data["sumber_laporan"] = teks
    return await _lanjut_ke_foto(context, update.message.reply_text)

async def _hapus_tombol_sebelumnya(context: ContextTypes.DEFAULT_TYPE, bot, chat_id: int) -> None:
    """
    Hapus tombol inline dari pesan bot SEBELUMNYA (kalau ada), supaya di chat
    tidak menumpuk banyak tombol 'Selesai' dari pesan² lama — cuma tombol di
    pesan TERBARU yang aktif/terlihat, biar user tidak bingung mesti pencet
    yang mana.
    """
    msg_id = context.user_data.pop("_last_kb_msg_id", None)
    if not msg_id:
        return
    try:
        await bot.edit_message_reply_markup(chat_id=chat_id, message_id=msg_id, reply_markup=None)
    except Exception:
        pass  # pesan sudah lama/dihapus/tidak bisa diedit — abaikan saja


def _simpan_kb_terakhir(context: ContextTypes.DEFAULT_TYPE, message) -> None:
    """Catat pesan (yang barusan dikirim dengan inline keyboard) supaya bisa dibersihkan nanti."""
    context.user_data["_last_kb_msg_id"] = message.message_id


async def lapor_dokumen_upload(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Terima file dokumen (bisa lebih dari satu) — simpan tiap file_id ke list."""
    context.user_data.pop("_confirm_batal", None)
    file_id = None

    if update.message.document:
        file_id = update.message.document.file_id
    elif update.message.photo:
        # Ambil resolusi tertinggi biar dokumen tetap terbaca saat dibuka nanti
        file_id = update.message.photo[-1].file_id

    if not file_id:
        await update.message.reply_text(
            "❗ Tolong kirim file dokumen (foto atau PDF), atau tap tombol Selesai."
        )
        return ST_DOKUMEN_UPLOAD

    context.user_data.setdefault("dokumen_file_ids", []).append(file_id)
    total = len(context.user_data["dokumen_file_ids"])

    await _hapus_tombol_sebelumnya(context, update.get_bot(), update.effective_chat.id)
    sent = await update.message.reply_text(
        f"✅ Dokumen ke-{total} diterima.\n\n"
        f"Kirim dokumen lain kalau masih ada, atau tap tombol di bawah kalau sudah selesai:",
        reply_markup=keyboard_dokumen_upload_status(),
    )
    _simpan_kb_terakhir(context, sent)
    return ST_DOKUMEN_UPLOAD


async def _lanjut_ke_foto(context: ContextTypes.DEFAULT_TYPE, kirim_pesan) -> int:
    """Helper bersama: tampilkan prompt langkah foto (dipanggil dari command/tombol)."""
    total_dok = len(context.user_data.get("dokumen_file_ids", []))
    sent = await kirim_pesan(
        f"✅ {total_dok} dokumen diterima.\n\n"
        "📸 *Foto tambahan* (opsional) — kirim foto kondisi lokasi (boleh lebih dari 1), "
        "atau tap tombol di bawah:",
        parse_mode="Markdown",
        reply_markup=keyboard_foto_awal(),
    )
    _simpan_kb_terakhir(context, sent)
    return ST_FOTO


async def lapor_dokumen_selesai(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Handler /selesai (command) pada langkah upload dokumen — wajib minimal 1 file."""
    if not context.user_data.get("dokumen_file_ids"):
        await update.message.reply_text(
            "❗ Belum ada dokumen yang dikirim. Kirim minimal 1 file dulu."
        )
        return ST_DOKUMEN_UPLOAD
    await _hapus_tombol_sebelumnya(context, update.get_bot(), update.effective_chat.id)
    return await _lanjut_ke_foto(context, update.message.reply_text)


async def lapor_dokumen_selesai_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Tombol '✅ Selesai, Lanjut' pada langkah upload dokumen."""
    query = update.callback_query
    await query.answer()
    # Langsung hapus tombol di pesan yang barusan ditekan
    try:
        await query.edit_message_reply_markup(reply_markup=None)
    except Exception:
        pass
    context.user_data.pop("_last_kb_msg_id", None)

    if not context.user_data.get("dokumen_file_ids"):
        await query.message.reply_text(
            "❗ Belum ada dokumen yang dikirim. Kirim minimal 1 file dulu."
        )
        return ST_DOKUMEN_UPLOAD
    return await _lanjut_ke_foto(
        context,
        lambda *a, **kw: query.get_bot().send_message(chat_id=query.message.chat_id, text=a[0], **kw),
    )


async def lapor_foto(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Terima foto tambahan opsional (bisa lebih dari satu) — simpan tiap file_id."""
    context.user_data.pop("_confirm_batal", None)
    if update.message.photo:
        # Ambil resolusi tertinggi
        file_id = update.message.photo[-1].file_id
        context.user_data.setdefault("foto_file_ids", []).append(file_id)
        total = len(context.user_data["foto_file_ids"])
        await _hapus_tombol_sebelumnya(context, update.get_bot(), update.effective_chat.id)
        sent = await update.message.reply_text(
            f"📸 Foto ke-{total} diterima. Kirim foto lain kalau masih ada, "
            f"atau tap tombol di bawah kalau sudah selesai:",
            reply_markup=keyboard_foto_upload_status(),
        )
        _simpan_kb_terakhir(context, sent)
        return ST_FOTO

    await update.message.reply_text(
        "❗ Tolong kirim foto, atau tap tombol Selesai / Tidak Ada Foto Tambahan."
    )
    return ST_FOTO


async def _ke_ringkasan_konfirmasi(context: ContextTypes.DEFAULT_TYPE, kirim_pesan) -> int:
    sent = await kirim_pesan(
        ringkasan_tiket(context.user_data),
        parse_mode="Markdown",
        reply_markup=keyboard_konfirmasi(),
    )
    _simpan_kb_terakhir(context, sent)
    return ST_KONFIRMASI


async def lapor_foto_selesai(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Handler /selesai (command) pada langkah foto — lanjut ke ringkasan konfirmasi."""
    await _hapus_tombol_sebelumnya(context, update.get_bot(), update.effective_chat.id)
    await update.message.reply_text(
        f"✅ {len(context.user_data.get('foto_file_ids', []))} foto diterima."
    )
    return await _ke_ringkasan_konfirmasi(context, update.message.reply_text)


async def lapor_foto_selesai_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Tombol '✅ Selesai, Lanjut' pada langkah foto."""
    query = update.callback_query
    await query.answer()
    try:
        await query.edit_message_reply_markup(reply_markup=None)
    except Exception:
        pass
    context.user_data.pop("_last_kb_msg_id", None)

    await query.message.reply_text(
        f"✅ {len(context.user_data.get('foto_file_ids', []))} foto diterima."
    )
    return await _ke_ringkasan_konfirmasi(
        context,
        lambda *a, **kw: query.get_bot().send_message(chat_id=query.message.chat_id, text=a[0], **kw),
    )


async def lapor_skip_foto(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Handler /skip (command) pada langkah foto — tidak ada foto tambahan sama sekali."""
    context.user_data["foto_file_ids"] = []
    await _hapus_tombol_sebelumnya(context, update.get_bot(), update.effective_chat.id)
    await update.message.reply_text("⏭️ Foto dilewati.")
    return await _ke_ringkasan_konfirmasi(context, update.message.reply_text)


async def lapor_skip_foto_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Tombol '⏭️ Tidak Ada Foto Tambahan' pada langkah foto."""
    query = update.callback_query
    await query.answer()
    try:
        await query.edit_message_reply_markup(reply_markup=None)
    except Exception:
        pass
    context.user_data.pop("_last_kb_msg_id", None)

    context.user_data["foto_file_ids"] = []
    await query.message.reply_text("⏭️ Foto dilewati.")
    return await _ke_ringkasan_konfirmasi(
        context,
        lambda *a, **kw: query.get_bot().send_message(chat_id=query.message.chat_id, text=a[0], **kw),
    )


async def lapor_konfirmasi(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Proses konfirmasi akhir — simpan tiket ke DB (file_id saja) dan broadcast."""
    query = update.callback_query
    await query.answer()
    pilihan = query.data.split(":", 1)[1]

    if pilihan == "ulangi":
        context.user_data.clear()
        await query.edit_message_text(
            "🔄 Laporan dibatalkan. Ketik /lapor untuk mulai ulang."
        )
        return ConversationHandler.END

    # ── Simpan ke database ────────────────────────────────────
    ud   = context.user_data
    user = update.effective_user
    kode = generate_kode_tiket(ud["jenis_dokumen"])

    dokumen_ids = ud.get("dokumen_file_ids", [])
    foto_ids    = ud.get("foto_file_ids", [])

    # ── Penanda mulai/selesai broadcast per tiket, biar di grup foto
    # jelas kelihatan batas file-file punya tiket yang mana — walau
    # discroll cepat tetap gampang ke-notice karena emoji + garis tebal
    # (bukan ASCII dash/^ yang lebarnya beda-beda tiap device/font).

    if dokumen_ids or foto_ids:
        try:
            await update.get_bot().send_message(
                chat_id=PHOTO_GROUP_ID,
                text=f"{GARIS_MULAI}\n📁 *MULAI TIKET* `{kode}`\n{GARIS_MULAI}",
                parse_mode="Markdown",
            )
        except Exception as exc:
            logger.error("Gagal kirim penanda mulai tiket %s ke grup foto: %s", kode, exc)

    # ── Kirim dokumen & foto ke grup khusus foto DULU, supaya kita dapat
    # message_id-nya dan bisa bikin link permanen (t.me/...). Link ini
    # TIDAK EXPIRE — beda dari file_id mentah yang kita simpan sebelumnya,
    # dan bisa langsung diklik dari CSV export / Google Sheets tanpa lewat
    # bot sama sekali.
    dokumen_links: list[str] = []
    dokumen_last_error: str | None = None
    for i, doc_id in enumerate(dokumen_ids, start=1):
        try:
            sent = await update.get_bot().send_document(
                chat_id=PHOTO_GROUP_ID,
                document=doc_id,
                caption=f"📂 Dokumen {i}/{len(dokumen_ids)} — {kode}",
            )
        except Exception as exc1:
            try:
                sent = await update.get_bot().send_photo(
                    chat_id=PHOTO_GROUP_ID,
                    photo=doc_id,
                    caption=f"📂 Dokumen {i}/{len(dokumen_ids)} — {kode}",
                )
            except Exception as exc2:
                dokumen_last_error = f"{exc1} | fallback foto: {exc2}"
                logger.error("Gagal kirim dokumen %s ke grup foto: %s", doc_id, dokumen_last_error)
                continue
        dokumen_links.append(build_photo_link(PHOTO_GROUP_ID, sent.message_id))

    foto_links: list[str] = []
    foto_last_error: str | None = None
    for i, foto_id in enumerate(foto_ids, start=1):
        try:
            sent = await update.get_bot().send_photo(
                chat_id=PHOTO_GROUP_ID,
                photo=foto_id,
                caption=f"📸 Foto kondisi lokasi {i}/{len(foto_ids)} — {kode}",
            )
        except Exception as exc:
            foto_last_error = str(exc)
            logger.error("Gagal kirim foto %s ke grup foto: %s", foto_id, exc)
            continue
        foto_links.append(build_photo_link(PHOTO_GROUP_ID, sent.message_id))

    if dokumen_ids or foto_ids:
        try:
            await update.get_bot().send_message(
                chat_id=PHOTO_GROUP_ID,
                text=f"{GARIS_SELESAI}\n🏁 *SELESAI TIKET* `{kode}`\n{GARIS_SELESAI}",
                parse_mode="Markdown",
            )
        except Exception as exc:
            logger.error("Gagal kirim penanda selesai tiket %s ke grup foto: %s", kode, exc)

    # dokumen_path/foto_path sekarang berisi LINK PERMANEN (t.me/...),
    # dipisah koma kalau lebih dari 1 file — bukan file_id mentah lagi.
    # Kalau pengiriman ke grup gagal semua, fallback simpan file_id supaya
    # data tidak hilang (tetap bisa di-resolve lewat getFile lama).
    dokumen_path = ",".join(dokumen_links) if dokumen_links else (",".join(dokumen_ids) or None)
    foto_path    = ",".join(foto_links) if foto_links else (",".join(foto_ids) or None)

    # Kalau ada file yang seharusnya terkirim tapi GAGAL SEMUA ke PHOTO_GROUP_ID,
    # kabari admin langsung (jangan cuma kecatat diam-diam di log) — supaya
    # ketauan dari awal kalau bot kehilangan akses ke grup foto, bukan pas
    # ditemukan manual belakangan.
    if (dokumen_ids and not dokumen_links) or (foto_ids and not foto_links):
        alasan = dokumen_last_error or foto_last_error or "tidak diketahui"
        for admin_id in ADMIN_USER_IDS:
            try:
                await update.get_bot().send_message(
                    chat_id=admin_id,
                    text=(
                        f"⚠️ *Peringatan*: gagal kirim dokumen/foto tiket `{kode}` "
                        f"ke grup foto (PHOTO_GROUP_ID).\n\n"
                        f"Alasan dari Telegram: `{alasan}`\n\n"
                        f"Cek apakah bot masih jadi member/admin di grup foto tersebut, "
                        f"dan apakah bot punya izin kirim media (bukan cuma kirim teks)."
                    ),
                    parse_mode="Markdown",
                )
            except Exception:
                pass

    session = get_session()
    try:
        tiket = Ticket(
            kode_tiket       = kode,
            tipe_qe          = ud["tipe"],
            sto              = ud["sto"],
            nama_pemohon     = ud["nama"],
            no_hp            = ud["kontak"],
            keterangan       = ud["keterangan"],
            feedback_to      = ud.get("feedback_to"),
            latitude         = ud.get("latitude"),
            longitude        = ud.get("longitude"),
            lokasi_teks      = ud.get("lokasi_teks"),
            jenis_dokumen    = ud["jenis_dokumen"],
            sumber_laporan   = ud.get("sumber_laporan"),
            dokumen_path     = dokumen_path,
            foto_path        = foto_path,
            # file_id mentah (BUKAN link) disimpan terpisah — bisa dipakai
            # buat download/ZIP lewat Bot API kalau dibutuhkan nanti.
            # dokumen_path/foto_path di atas tetap link t.me buat diklik
            # langsung dari CSV/Sheets.
            dokumen_file_ids = ",".join(dokumen_ids) if dokumen_ids else None,
            foto_file_ids    = ",".join(foto_ids) if foto_ids else None,
            status           = TicketStatus.waiting_survey,
            telegram_user_id = user.id,
        )
        session.add(tiket)
        session.commit()
        logger.info("Tiket baru dibuat: %s oleh user_id=%s", kode, user.id)
    except Exception as exc:
        session.rollback()
        logger.error("Gagal simpan tiket: %s", exc, exc_info=True)
        for admin_id in ADMIN_USER_IDS:
            try:
                await update.get_bot().send_message(
                    chat_id=admin_id,
                    text=(
                        f"🛑 *Gagal simpan tiket* `{kode}`\n\n"
                        f"`{type(exc).__name__}: {exc}`"
                    ),
                    parse_mode="Markdown",
                )
            except Exception:
                pass
        await query.edit_message_text(
            "❌ Terjadi kesalahan saat menyimpan laporan. Silakan coba lagi dengan /lapor."
        )
        return ConversationHandler.END
    finally:
        session.close()

    # ── Konfirmasi ke pelapor (DM pribadi — ini chat privat /lapor) ────
    await query.edit_message_text(
        f"✅ *Laporan berhasil dikirim!*\n\n"
        f"🎫 *Kode Tiket*: `{kode}`\n\n"
        f"Simpan kode ini untuk cek status via:\n"
        f"`/status {kode}`\n\n"
        f"ℹ️ Update selanjutnya (upload survey, dokumen, dll) akan dilakukan "
        f"lewat DM pribadi ke bot ini — bukan di grup.",
        parse_mode="Markdown",
    )
    await query.get_bot().send_message(
        chat_id=query.message.chat_id,
        text="Butuh lapor lagi? Tap tombol di bawah.",
        reply_markup=keyboard_menu_utama(query.from_user.id in ADMIN_USER_IDS),
    )

    # ── Notifikasi tiket baru -> grup monitoring QE (BUKAN DM pelapor) ─
    # Pakai kartu standar (format_kartu_tiket, lewat _refresh_kartu_dan_simpan)
    # — kartu yang SAMA yang dipakai tiap kali status tiket berubah — supaya
    # format "tiket baru" dan "update tiket" konsisten dan tidak ada dua
    # logic pemformatan kartu yang terpisah. Kartu ini otomatis diganti kartu
    # baru tiap status berubah, jadi grup selalu cuma punya SATU pesan aktif
    # per tiket (tidak menumpuk).
    session2 = get_session()
    try:
        tiket_baru = session2.query(Ticket).filter_by(kode_tiket=kode).first()
        new_msg_id = await _refresh_kartu_dan_simpan(update.get_bot(), session2, tiket_baru) if tiket_baru else None
    finally:
        session2.close()

    if new_msg_id is None:
        logger.error("Gagal kirim kartu tiket %s ke grup broadcast %s", kode, BROADCAST_GROUP_ID)
        detail = f"\n\n*Detail:* {_LAST_BROADCAST_ERROR}" if _LAST_BROADCAST_ERROR else ""
        for admin_id in ADMIN_USER_IDS:
            try:
                await update.get_bot().send_message(
                    chat_id=admin_id,
                    text=(
                        f"🛑 *Gagal kirim kartu tiket* `{kode}` ke grup broadcast "
                        f"(`BROADCAST_GROUP_ID={BROADCAST_GROUP_ID}`).{detail}"
                    ),
                    parse_mode="Markdown",
                )
            except Exception:
                pass

    context.user_data.clear()
    return ConversationHandler.END

async def lapor_batal(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Batalkan percakapan aktif — pakai konfirmasi 2 langkah biar tidak
    kepencet tidak sengaja saat sedang mengisi data:
      - Ketik /batal pertama kali -> diminta konfirmasi.
      - Ketik /batal lagi -> laporan benar-benar dibatalkan.
    Kalau user lanjut mengisi data seperti biasa, laporan tetap jalan.
    """
    if context.user_data.get("_confirm_batal"):
        context.user_data.clear()
        await update.message.reply_text(
            "❌ Laporan dibatalkan.",
            reply_markup=ReplyKeyboardRemove(),
        )
        return ConversationHandler.END

    context.user_data["_confirm_batal"] = True
    await update.message.reply_text(
        "⚠️ Yakin ingin membatalkan laporan ini? Semua data yang sudah "
        "diisi akan hilang.\n\n"
        "Ketik /batal sekali lagi untuk *konfirmasi pembatalan*, "
        "atau lanjutkan mengisi data seperti biasa untuk tetap melanjutkan laporan.",
        parse_mode="Markdown",
    )
    # Return None -> percakapan tetap di state saat ini (tidak berubah)
    return None


# ─────────────────────────────────────────────────────────────
# /status — Cek status tiket (semua user) / menu monitoring (admin)
# ─────────────────────────────────────────────────────────────

FILTER_STATUS_KEYWORDS = {
    "waiting":  TicketStatus.waiting_survey,
    "needboq":  TicketStatus.need_boq_kml,
    "ongoing":  TicketStatus.ongoing_pengajuan,
    "approved": TicketStatus.approved,
    "rejected": TicketStatus.rejected,
    "closed":   TicketStatus.closed,
}

# Urutan tampil di menu kategori — key pendek dipakai di callback_data.
STATUS_KATEGORI = [
    ("waiting",  TicketStatus.waiting_survey,    "🕵️ Waiting Survey"),
    ("needboq",  TicketStatus.need_boq_kml,      "📎 Need BOQ & KML"),
    ("ongoing",  TicketStatus.ongoing_pengajuan, "⏳ Ongoing Pengajuan"),
    ("approved", TicketStatus.approved,          "✅ Approved"),
    ("rejected", TicketStatus.rejected,          "❌ Rejected"),
    ("closed",   TicketStatus.closed,            "🏁 Closed"),
]
STATUS_KATEGORI_STATUS = {key: status for key, status, _ in STATUS_KATEGORI}
STATUS_KATEGORI_LABEL  = {key: label for key, _, label in STATUS_KATEGORI}

PAGE_SIZE_STATUS = 10  # jumlah tiket per halaman di daftar kategori


def _format_umur(created_at: datetime, now: datetime) -> str:
    total_jam = int((now - created_at).total_seconds() // 3600)
    if total_jam < 24:
        return f"{total_jam} jam"
    hari = total_jam // 24
    sisa_jam = total_jam % 24
    if sisa_jam == 0:
        return f"{hari} hari"
    return f"{hari} hari {sisa_jam} jam"


def _singkat_nama(nama: str, maks: int = 16) -> str:
    """Singkat nama_pemohon biar label tombol Telegram (limit ~64 karakter)
    gak kepotong random di tengah/ke luar layar pas namanya panjang —
    dipotong bersih + '…' kalau ngelewatin `maks`. Label tombol Telegram
    BUKAN pesan yang di-parse Markdown, jadi tidak perlu _escape_markdown()
    di sini (beda dengan teks isi pesan)."""
    nama = (nama or "").strip()
    if len(nama) <= maks:
        return nama
    return nama[: maks - 1].rstrip() + "…"


def _apakah_lengkap(t: "Ticket", base_key: str) -> bool:
    """Cek lengkap/belum-nya inputan tiket 1 kategori (dipakai buat sortir
    "Belum Lengkap" / "Lengkap" di daftar /status). Logikanya SAMA persis
    dengan yang ditampilin _indikator_kelengkapan, cuma dibalikin bool
    biar bisa dipakai buat key sortir. Kategori tanpa konsep
    lengkap/belum (rejected/closed) selalu dianggap "lengkap" (gak
    ngefek karena tombol sortir ini emang gak dimunculin buat kategori
    itu — lihat _baris_sortir_status)."""
    if base_key == "waiting":
        return bool((t.kebutuhan_material or "").strip())
    if base_key in ("needboq", "ongoing"):
        return bool(t.boq_file_ids) and bool(t.kml_file_ids)
    if base_key == "approved":
        return bool(t.progress_file_ids)
    return True


def _pisah_kategori_sortir(kategori_key: str) -> tuple[str, str]:
    """Pecah `kategori_key` mentah dari callback_data jadi (base_key,
    kode_sortir). Kode sortir ditumpangin di kategori_key sendiri (mis.
    "waiting-b") — BUKAN parameter callback_data terpisah — biar semua
    tempat lain yang udah nge-passthrough kategori_key apa adanya (kartu
    ringkas/detail, tombol "⬅️ Daftar", dst.) otomatis ikut bawa sortir
    yang aktif TANPA perlu diubah satu-satu. Key kategori asli
    (waiting/needboq/ongoing/approved/rejected/closed) semuanya alnum
    tanpa "-", jadi aman dipisah pakai "-" sebagai separator.

    Kode sortir:
      "u" = urut umur, paling LAMA duluan (default / kalau gak ada suffix)
      "b" = urut umur, paling BARU duluan
      "i" = belum lengkap duluan (lalu paling lama duluan)
      "l" = udah lengkap duluan (lalu paling lama duluan)
    """
    if "-" in kategori_key:
        base, _, kode = kategori_key.partition("-")
        if kode in ("u", "b", "i", "l"):
            return base, kode
        return base, "u"
    return kategori_key, "u"


def _urutkan_daftar_status(daftar: list["Ticket"], base_key: str, sort_kode: str) -> list["Ticket"]:
    if sort_kode == "b":
        return sorted(daftar, key=lambda t: t.created_at, reverse=True)
    if sort_kode == "i":
        return sorted(daftar, key=lambda t: (_apakah_lengkap(t, base_key), t.created_at))
    if sort_kode == "l":
        return sorted(daftar, key=lambda t: (not _apakah_lengkap(t, base_key), t.created_at))
    return sorted(daftar, key=lambda t: t.created_at)  # "u" default


# Kategori yang punya konsep "lengkap/belum" (masih butuh inputan) — cuma
# kategori ini yang dikasih tombol sortir Belum Lengkap/Lengkap; rejected &
# closed statusnya final jadi gak relevan.
_KATEGORI_PUNYA_KELENGKAPAN = ("waiting", "needboq", "ongoing", "approved")


def _baris_sortir_status(base_key: str, sort_aktif: str) -> list[list[InlineKeyboardButton]]:
    """Baris tombol sortir di atas daftar tiket 1 kategori: toggle
    lama/baru selalu ada, toggle belum-lengkap/lengkap cuma muncul di
    kategori yang relevan. Tombol yang lagi aktif ditandain "• " di
    depan labelnya. Ganti sortir SELALU balik ke halaman 0 (page lama
    bisa jadi gak valid lagi kalau urutannya berubah total)."""
    def tombol(kode: str, label: str) -> InlineKeyboardButton:
        prefix = "• " if sort_aktif == kode else ""
        target = base_key if kode == "u" else f"{base_key}-{kode}"
        return InlineKeyboardButton(f"{prefix}{label}", callback_data=f"{CB_STCAT}:{target}:0")

    rows = [[tombol("u", "⏳ Terlama"), tombol("b", "🆕 Terbaru")]]
    if base_key in _KATEGORI_PUNYA_KELENGKAPAN:
        rows.append([tombol("i", "❌ Belum Lengkap"), tombol("l", "✅ Lengkap")])
    return rows


def _indikator_kelengkapan(t: "Ticket", kategori_key: str) -> str:
    """Indikator kelengkapan ringkas di daftar /status per kategori, biar
    admin langsung tahu dari daftarnya doang (gak perlu buka detail
    satu-satu) mana tiket yang masih butuh inputan dan mana yang udah
    lengkap tinggal nunggu aksi finalisasi/lanjut berikutnya. Cuma
    dipasang di kategori yang memang masih ada input yang bisa BELUM
    lengkap (waiting/needboq/ongoing/approved) — rejected & closed status
    final, gak relevan.

    Kategori needboq/ongoing SENGAJA nunjukkin BOQ & KML terpisah (bukan
    1 ceklis gabungan) — biar keliatan dari daftarnya doang persis yang
    mana yang masih kurang."""
    if kategori_key == "waiting":
        return " · ❌" if not (t.kebutuhan_material or "").strip() else " · ✅"
    if kategori_key in ("needboq", "ongoing"):
        boq = "✅" if t.boq_file_ids else "❌"
        kml = "✅" if t.kml_file_ids else "❌"
        return f" · BOQ{boq} KML{kml}"
    if kategori_key == "approved":
        return " · ❌" if not t.progress_file_ids else " · ✅"
    return ""


async def _teks_kb_menu_status() -> tuple[str, InlineKeyboardMarkup]:
    """Menu utama /status (admin): kategori yang masih perlu ditindak
    (waiting/ongoing/approved) nunjukin jumlah + udah nunggu paling lama
    berapa lama, biar admin langsung tahu mana yang paling butuh perhatian.
    Rejected & Closed cuma nunjukin jumlah (gak relevan diburu-buru/dilihat
    umurnya, dan biasanya jumlahnya banyak) — digabung 1 baris biar ringkas."""
    now = datetime.utcnow()
    session = get_session()
    try:
        rows = []
        total_open = 0
        baris_kecil = []  # rejected & closed, digabung berdampingan 1 baris
        for key, status, label in STATUS_KATEGORI:
            q = session.query(Ticket).filter(Ticket.status == status)
            count = q.count()
            if status != TicketStatus.closed:
                total_open += count

            if status in (TicketStatus.rejected, TicketStatus.closed):
                baris_kecil.append(
                    InlineKeyboardButton(f"{label} ({count})", callback_data=f"{CB_STCAT}:{key}:0")
                )
                continue
            if count == 0:
                teks_tombol = f"{label} — kosong"
            else:
                tertua = q.order_by(Ticket.created_at.asc()).first()
                teks_tombol = f"{label} ({count}) — menunggu paling lama {_format_umur(tertua.created_at, now)}"
            rows.append([InlineKeyboardButton(teks_tombol, callback_data=f"{CB_STCAT}:{key}:0")])
        if baris_kecil:
            rows.append(baris_kecil)
    finally:
        session.close()

    rows.append([InlineKeyboardButton("❌ Batal", callback_data=CB_STBATAL)])

    teks = (
        f"📋 *Monitoring Tiket*\n"
        f"_Pilih kategori untuk lihat daftarnya_\n\n"
        f"Total tiket open (belum closed): *{total_open}*"
    )
    return teks, InlineKeyboardMarkup(rows)


_SORT_LABEL_TEKS = {
    "u": "paling lama duluan",
    "b": "paling baru duluan",
    "i": "belum lengkap duluan",
    "l": "udah lengkap duluan",
}


async def _teks_kb_halaman_status(kategori_key: str, page: int, *, judul_prefix: str = "") -> tuple[str, InlineKeyboardMarkup]:
    """Daftar tiket 1 kategori, dipaginasi (10/halaman). Sortir default
    paling-lama-duluan, tapi bisa diganti lewat tombol sortir di atas
    daftar (lihat _baris_sortir_status) — sortir aktif ditumpangin di
    `kategori_key` sendiri (lihat _pisah_kategori_sortir), jadi tetap
    kebawa otomatis pas pindah halaman atau buka kartu tiket lalu balik
    lagi ke daftar ini.

    `judul_prefix` opsional (mis. "☀️ ") ditempel di depan judul — dipakai
    _notifikasi_pagi biar bisa reuse fungsi & tampilan ini PERSIS SAMA
    dengan /status, tapi tetap kebedain sumbernya notifikasi pagi vs
    /status manual. Default "" -> perilaku/tampilan /status TIDAK
    berubah sama sekali."""
    base_key, sort_kode = _pisah_kategori_sortir(kategori_key)
    session = get_session()
    try:
        status = STATUS_KATEGORI_STATUS.get(base_key)
        if status is None:
            q = session.query(Ticket)
            label_kategori = base_key
        else:
            q = session.query(Ticket).filter(Ticket.status == status)
            label_kategori = STATUS_KATEGORI_LABEL.get(base_key, base_key)

        total = q.count()
        daftar = _urutkan_daftar_status(q.all(), base_key, sort_kode)

        if total == 0:
            rows = [
                [InlineKeyboardButton("⬅️ Kembali", callback_data=CB_STMENU)],
            ]
            return f"{judul_prefix}{label_kategori}\n\n✅ Tidak ada tiket di kategori ini.", InlineKeyboardMarkup(rows)

        total_halaman = max(1, -(-total // PAGE_SIZE_STATUS))  # ceil div
        page = max(0, min(page, total_halaman - 1))
        awal = page * PAGE_SIZE_STATUS
        chunk = daftar[awal:awal + PAGE_SIZE_STATUS]

        now = datetime.utcnow()
        rows = _baris_sortir_status(base_key, sort_kode)
        for t in chunk:
            sub = _indikator_kelengkapan(t, base_key)
            label = f"{t.kode_tiket} — {_singkat_nama(t.nama_pemohon)} · ⏳{_format_umur(t.created_at, now)}{sub}"
            rows.append([InlineKeyboardButton(label, callback_data=f"{CB_LIHAT}:{t.kode_tiket}:{kategori_key}:{page}")])
    finally:
        session.close()

    # Baris navigasi cuma muncul kalau memang ada lebih dari 1 halaman —
    # kalau cuma 1 halaman, gak perlu nampilin indikator "1/1" segala.
    if total_halaman > 1:
        nav = []
        if page > 0:
            nav.append(InlineKeyboardButton("◀️", callback_data=f"{CB_STCAT}:{kategori_key}:{page - 1}"))
        nav.append(InlineKeyboardButton(f"{page + 1}/{total_halaman}", callback_data=CB_NOOP))
        if page < total_halaman - 1:
            nav.append(InlineKeyboardButton("▶️", callback_data=f"{CB_STCAT}:{kategori_key}:{page + 1}"))
        rows.append(nav)
    rows.append([InlineKeyboardButton("⬅️ Kembali", callback_data=CB_STMENU)])

    teks = (
        f"{judul_prefix}{label_kategori} ({total} tiket)\n"
        f"_Diurutkan: {_SORT_LABEL_TEKS[sort_kode]} — tap untuk lihat detail_"
    )
    return teks, InlineKeyboardMarkup(rows)


async def cb_status_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Tombol 'Kembali' dari daftar kategori -> balik ke menu utama (edit pesan yang sama)."""
    query = update.callback_query
    if query.from_user.id not in ADMIN_USER_IDS:
        await query.answer("⛔ Khusus admin.", show_alert=True)
        return
    await query.answer()
    teks, kb = await _teks_kb_menu_status()
    await query.edit_message_text(teks, parse_mode="Markdown", reply_markup=kb)


async def cb_status_kategori(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Pilih kategori (atau ganti halaman) -> edit pesan yang sama, gak spam pesan baru."""
    query = update.callback_query
    if query.from_user.id not in ADMIN_USER_IDS:
        await query.answer("⛔ Khusus admin.", show_alert=True)
        return
    await query.answer()
    _, kategori_key, page_str = query.data.split(":", 2)
    teks, kb = await _teks_kb_halaman_status(kategori_key, int(page_str))
    await query.edit_message_text(teks, parse_mode="Markdown", reply_markup=kb)


async def cb_status_batal(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Tombol Batal -> tutup menu (edit jadi teks polos, tombol dicabut)."""
    query = update.callback_query
    await query.answer()
    await query.edit_message_text("❌ Menu monitoring ditutup. Ketik /status lagi kapan aja.")


async def cb_noop(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Tombol dekoratif (indikator halaman) — cuma jawab callback biar gak 'loading' terus di app."""
    await update.callback_query.answer()


async def cb_lihat_tiket(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Tombol di daftar /status ditekan -> EDIT pesan daftar yang sama jadi
    kartu ringkas tiket (bukan kirim pesan baru), biar seluruh alur (daftar
    -> ringkas -> detail -> balik) tetap dalam SATU pesan aja, gak numpuk.
    Ada tombol '⬅️ Daftar' buat balik ke halaman daftar asalnya."""
    query = update.callback_query
    await query.answer()
    parts = query.data.split(":")
    kode = parts[1]
    kategori_key = parts[2] if len(parts) > 2 else None
    page = int(parts[3]) if len(parts) > 3 else 0

    session = get_session()
    try:
        tiket: Ticket | None = session.query(Ticket).filter_by(kode_tiket=kode).first()
        if not tiket:
            await query.edit_message_text(f"❌ Tiket `{kode}` tidak ditemukan (mungkin sudah berubah).", parse_mode="Markdown")
            return

        is_admin = query.from_user.id in ADMIN_USER_IDS
        if is_admin:
            kb = keyboard_admin_tiket(tiket, kategori_key, page)
        else:
            baris = [InlineKeyboardButton("📋 Detail Lengkap", callback_data=f"{CB_DETAIL}:{kode}:{kategori_key}:{page}" if kategori_key else f"{CB_DETAIL}:{kode}")]
            if kategori_key:
                baris.append(InlineKeyboardButton("⬅️ Daftar", callback_data=f"{CB_STCAT}:{kategori_key}:{page}"))
            rows_nonadmin = [baris]
            if tiket.status in (TicketStatus.waiting_survey, TicketStatus.need_boq_kml, TicketStatus.approved):
                rows_nonadmin.append([InlineKeyboardButton("✍️ Isi/Update Tiket", callback_data=f"{CB_MULAI_ISI}:{kode}")])
            kb = InlineKeyboardMarkup(rows_nonadmin)
        await query.edit_message_text(text=format_kartu_tiket(tiket), parse_mode="Markdown", reply_markup=kb)
    finally:
        session.close()


async def cmd_status_tombol(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Tombol menu utama '📊 Cek Status' (cuma tampil buat admin — lihat
    keyboard_menu_utama) -> LANGSUNG ke menu kategori, sama persis kayak
    ketik `/status` tanpa argumen. Handler TERPISAH dari cmd_status (bukan
    reuse langsung) karena teks tombol ("📊 Cek Status") bukan command,
    jadi gak bisa di-parse pakai `update.message.text.split()` kayak
    cmd_status buat bedain argumen kode/kategori — tombol ini emang
    sengaja gak punya argumen sama sekali."""
    if update.effective_user.id not in ADMIN_USER_IDS:
        return
    teks, kb = await _teks_kb_menu_status()
    await update.message.reply_text(teks, parse_mode="Markdown", reply_markup=kb)


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    - `/status` (admin, tanpa argumen) -> menu kategori (jumlah + tiket tertua tiap kategori).
    - `/status waiting|ongoing|approved|rejected|closed|all` (admin) -> langsung ke daftar kategori itu.
    - `/status <KODE>` (semua user) -> detail 1 tiket.
    """
    parts = update.message.text.split(maxsplit=1)
    arg = parts[1].strip() if len(parts) > 1 else ""
    is_admin = update.effective_user.id in ADMIN_USER_IDS

    if not arg:
        if is_admin:
            teks, kb = await _teks_kb_menu_status()
            await update.message.reply_text(teks, parse_mode="Markdown", reply_markup=kb)
            return
        await update.message.reply_text(
            "ℹ️ Format: `/status <KODE_TIKET>`",
            parse_mode="Markdown",
        )
        return

    arg_lower = arg.lower()
    if is_admin and (arg_lower == "all" or arg_lower in FILTER_STATUS_KEYWORDS):
        teks, kb = await _teks_kb_halaman_status(arg_lower, 0)
        await update.message.reply_text(teks, parse_mode="Markdown", reply_markup=kb)
        return

    kode = arg.upper()
    session = get_session()
    try:
        tiket: Ticket | None = (
            session.query(Ticket).filter_by(kode_tiket=kode).first()
        )
    finally:
        session.close()

    if not tiket:
        await update.message.reply_text(
            f"❌ Tiket `{kode}` tidak ditemukan.",
            parse_mode="Markdown",
        )
        return

    is_admin = update.effective_user.id in ADMIN_USER_IDS
    teks, kb = _kartu_status_detail(tiket, is_admin)
    await update.message.reply_text(teks, parse_mode="Markdown", reply_markup=kb)


MAX_HASIL_CARI = 15  # batas jumlah tombol hasil pencarian


async def cmd_cari(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """`/cari <kata kunci>` (admin) — cari tiket dari nama pemohon, STO, atau
    keterangan (bukan cuma by kode_tiket persis kayak /status)."""
    if update.effective_user.id not in ADMIN_USER_IDS:
        await update.message.reply_text("⛔ Khusus admin.")
        return

    parts = update.message.text.split(maxsplit=1)
    kata_kunci = parts[1].strip() if len(parts) > 1 else ""
    if not kata_kunci:
        await update.message.reply_text(
            "ℹ️ Format: `/cari <kata kunci>` — cari dari nama pemohon, STO, kode tiket, atau keterangan.",
            parse_mode="Markdown",
        )
        return

    like = f"%{kata_kunci}%"
    session = get_session()
    try:
        hasil = (
            session.query(Ticket)
            .filter(
                Ticket.nama_pemohon.ilike(like)
                | Ticket.sto.ilike(like)
                | Ticket.kode_tiket.ilike(like)
                | Ticket.keterangan.ilike(like)
            )
            .order_by(Ticket.created_at.desc())
            .limit(MAX_HASIL_CARI)
            .all()
        )
    finally:
        session.close()

    if not hasil:
        await update.message.reply_text(f"❌ Tidak ada tiket yang cocok dengan \"{kata_kunci}\".")
        return

    now = datetime.utcnow()
    rows = [
        [InlineKeyboardButton(
            f"{label_status_tampilan(t)} · {t.kode_tiket} · {t.nama_pemohon}",
            callback_data=f"{CB_LIHAT}:{t.kode_tiket}",
        )]
        for t in hasil
    ]
    teks = f"🔎 *Hasil pencarian* \"{kata_kunci}\" ({len(hasil)}{'+' if len(hasil) == MAX_HASIL_CARI else ''})"
    await update.message.reply_text(teks, parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(rows))


# ─────────────────────────────────────────────────────────────
# Command Admin — RBAC protected
# ─────────────────────────────────────────────────────────────

# Status sebelumnya di alur kerja normal, dipakai buat /undo — benerin
# salah pencet/salah input (baik dari teknisi maupun admin sendiri) tanpa
# harus utak-atik DB manual. waiting_survey sengaja gak ada di map ini
# (itu status paling awal, gak ada yang bisa dibalikin lagi).
REVERT_KE_STATUS_SEBELUMNYA: dict[TicketStatus, TicketStatus] = {
    TicketStatus.need_boq_kml:      TicketStatus.waiting_survey,
    TicketStatus.ongoing_pengajuan: TicketStatus.need_boq_kml,
    TicketStatus.approved:          TicketStatus.ongoing_pengajuan,
    TicketStatus.closed:            TicketStatus.approved,
    TicketStatus.rejected:          TicketStatus.ongoing_pengajuan,
}


@admin_only
async def cmd_undo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin: `/undo <KODE>` — balikin STATUS tiket satu langkah ke
    belakang di alur kerja (mis. salah pencet Approve, atau teknisi salah
    Finalisasi terlalu cepat). Cuma balikin status — kebutuhan material,
    dokumen survey, catatan progress yang udah keisi TIDAK dihapus (edit
    manual lewat /isi kalau memang perlu dikoreksi juga). Minta konfirmasi
    Ya/Tidak dulu karena bisa mentrigger notifikasi ulang ke pelapor."""
    parts = update.message.text.split(maxsplit=1)
    if len(parts) < 2:
        await update.message.reply_text("Format: `/undo <KODE_TIKET>`", parse_mode="Markdown")
        return
    kode = parts[1].strip().upper()

    session = get_session()
    try:
        tiket: Ticket | None = session.query(Ticket).filter_by(kode_tiket=kode).first()
    finally:
        session.close()

    if not tiket:
        await update.message.reply_text(f"❌ Tiket `{kode}` tidak ditemukan.", parse_mode="Markdown")
        return

    status_sebelumnya = REVERT_KE_STATUS_SEBELUMNYA.get(tiket.status)
    if not status_sebelumnya:
        await update.message.reply_text(
            f"ℹ️ Tiket `{kode}` berstatus *{label_status(tiket.status)}* — ini status paling "
            f"awal, tidak ada status sebelumnya yang bisa dibalikin.",
            parse_mode="Markdown",
        )
        return

    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Ya, balikin", callback_data=f"{CB_UNDO}:{kode}:ya"),
        InlineKeyboardButton("❌ Tidak", callback_data=f"{CB_UNDO}:{kode}:tidak"),
    ]])
    await update.message.reply_text(
        f"⚠️ Balikin status tiket `{kode}` dari *{label_status(tiket.status)}* ke "
        f"*{label_status(status_sebelumnya)}*?\n\n"
        f"_Cuma status yang dibalikin — kebutuhan material/dokumen/catatan yang sudah "
        f"terisi tidak dihapus._",
        parse_mode="Markdown",
        reply_markup=kb,
    )


async def cb_undo_konfirmasi(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Tombol Ya/Tidak pada konfirmasi /undo."""
    query = update.callback_query
    _, kode, jawaban = query.data.split(":")

    if query.from_user.id not in ADMIN_USER_IDS:
        await query.answer("⛔ Hanya admin yang bisa melakukan ini.", show_alert=True)
        return

    if jawaban == "tidak":
        await query.answer()
        await query.edit_message_text(f"↩️ Undo status tiket `{kode}` dibatalkan.", parse_mode="Markdown")
        return

    session = get_session()
    try:
        tiket: Ticket | None = session.query(Ticket).filter_by(kode_tiket=kode).first()
        if not tiket:
            await query.answer("Tiket tidak ditemukan.", show_alert=True)
            return
        status_sebelumnya = REVERT_KE_STATUS_SEBELUMNYA.get(tiket.status)
        if not status_sebelumnya:
            await query.answer("Status tiket ini sudah berubah, tidak bisa dibalikin lagi.", show_alert=True)
            return

        nama_admin = _nama_user(query.from_user)
        status_lama = tiket.status
        tiket.status = status_sebelumnya
        tiket.updated_at = datetime.utcnow()
        if status_lama == TicketStatus.rejected:
            tiket.alasan_tolak = None
            tiket.rejected_at = None
        _catat_riwayat(
            tiket,
            f"↩️ Status dibalikin dari {label_status(status_lama)} ke "
            f"{label_status(status_sebelumnya)} (undo oleh {nama_admin})",
        )
        session.commit()

        await query.answer("✅ Status dibalikin.")
        await query.edit_message_text(
            f"↩️ Status tiket `{kode}` dibalikin dari *{label_status(status_lama)}* ke "
            f"*{label_status(status_sebelumnya)}*.",
            parse_mode="Markdown",
        )
        await _refresh_kartu_dan_simpan(context.bot, session, tiket)
    except Exception as exc:
        session.rollback()
        logger.error("Gagal undo status tiket %s: %s", kode, exc)
        await query.answer("❌ Gagal undo.", show_alert=True)
    finally:
        session.close()


# ─────────────────────────────────────────────────────────────
# Tombol admin di kartu tiket grup broadcast (Lanjut/Approve/Reject/Close)
# ─────────────────────────────────────────────────────────────

async def _tolak_akses_bukan_admin(query) -> bool:
    if query.from_user.id not in ADMIN_USER_IDS:
        await query.answer("⛔ Hanya admin yang bisa mengubah status tiket.", show_alert=True)
        return True
    return False


async def cb_lanjut_tiket(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if await _tolak_akses_bukan_admin(query):
        return
    kode = query.data.split(":", 1)[1]

    session = get_session()
    try:
        tiket: Ticket | None = session.query(Ticket).filter_by(kode_tiket=kode).first()
        if not tiket:
            await query.answer("Tiket tidak ditemukan.", show_alert=True)
            return
        if tiket.status != TicketStatus.need_boq_kml:
            await query.answer(f"Status tiket ini sudah {label_status(tiket.status)}.", show_alert=True)
            return
        if not (tiket.boq_file_ids and tiket.kml_file_ids):
            kurang = " & ".join(
                k for k, ada in (("BOQ", bool(tiket.boq_file_ids)), ("KML", bool(tiket.kml_file_ids))) if not ada
            )
            await query.answer(
                f"❗ Dokumen {kurang} belum diupload teknisi. Minta teknisi "
                f"lengkapi dulu sebelum lanjut.",
                show_alert=True,
            )
            return

        nama_admin = _nama_user(query.from_user)
        tiket.status     = TicketStatus.ongoing_pengajuan
        tiket.updated_at = datetime.utcnow()
        tiket.lanjut_by  = nama_admin
        _catat_riwayat(tiket, f"Lanjut Tiket → Ongoing Pengajuan (oleh {nama_admin})")
        session.commit()

        await query.answer("✅ Tiket lanjut ke Ongoing Pengajuan.")
        new_msg_id = await _refresh_kartu_dan_simpan(context.bot, session, tiket)
        await _notify_pelapor(context.bot, tiket)
    except Exception as exc:
        session.rollback()
        logger.error("Gagal lanjut tiket %s: %s", kode, exc)
        await query.answer("❌ Gagal update status.", show_alert=True)
    finally:
        session.close()


async def cb_lanjut_boq(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Tombol "✅ Finalisasi & Lanjut ke BoQ/KML" — dipicu MANUAL oleh
    teknisi/admin (BUKAN otomatis lagi) setelah kebutuhan material dirasa
    sudah final. Sebelum ini ditekan, kebutuhan material statusnya masih
    DRAFT — bisa diedit/diedit berkali-kali tanpa mindahin status tiket
    (lihat _simpan_teks_field_langsung, auto-transisi otomatis sudah
    dicabut). Siapa pun yang boleh mengisi tiket (bukan cuma admin) boleh
    menekan tombol ini."""
    query = update.callback_query
    kode = query.data.split(":", 1)[1]

    session = get_session()
    try:
        tiket: Ticket | None = session.query(Ticket).filter_by(kode_tiket=kode).first()
        if not tiket:
            await query.answer("Tiket tidak ditemukan.", show_alert=True)
            return
        if tiket.status != TicketStatus.waiting_survey:
            await query.answer(f"Status tiket ini sudah {label_status(tiket.status)}.", show_alert=True)
            return
        if not (tiket.kebutuhan_material or "").strip():
            await query.answer("❗ Isi dulu kebutuhan material sebelum finalisasi.", show_alert=True)
            return

        nama = _nama_user(query.from_user)
        tiket.status     = TicketStatus.need_boq_kml
        tiket.updated_at = datetime.utcnow()
        _catat_riwayat(tiket, f"Kebutuhan material difinalisasi → Need BOQ & KML (oleh {nama})")
        session.commit()

        await query.answer("✅ Kebutuhan material difinalisasi. Lanjut ke tahap Need BOQ & KML.")
        await _refresh_kartu_dan_simpan(context.bot, session, tiket)
        try:
            teks, kb = _tampilan_isi_dm(tiket, kode)
            await query.edit_message_text(
                f"✅ Tiket `{kode}` difinalisasi ke tahap Need BOQ & KML.\n\n{teks}",
                parse_mode="Markdown",
                reply_markup=kb,
            )
        except Exception:
            pass
    except Exception as exc:
        session.rollback()
        logger.error("Gagal finalisasi kebutuhan material tiket %s: %s", kode, exc)
        await query.answer("❌ Gagal memproses. Coba lagi.", show_alert=True)
    finally:
        session.close()


async def cb_mulai_isi(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Tombol "✍️ Isi/Update Tiket" di kartu /status atau /cari. Kalau
    ditekan dari luar chat pribadi (harusnya gak pernah kejadian, karena
    tombol ini cuma dikasih di kartu DM), arahkan ke DM biar sesi input
    tetap konsisten."""
    query = update.callback_query
    kode = query.data.split(":", 1)[1]
    if update.effective_chat.type != "private":
        await query.answer(
            f"Silakan hubungi bot ini melalui pesan pribadi (DM), lalu kirim /status {kode} "
            f"dan tap tombol \"✍️ Isi/Update Tiket\".",
            show_alert=True,
        )
        return
    await query.answer()
    await _mulai_sesi_dm_isi(update, context, kode)


async def cb_approve_tiket(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if await _tolak_akses_bukan_admin(query):
        return
    kode = query.data.split(":", 1)[1]

    session = get_session()
    try:
        tiket: Ticket | None = session.query(Ticket).filter_by(kode_tiket=kode).first()
        if not tiket:
            await query.answer("Tiket tidak ditemukan.", show_alert=True)
            return
        if tiket.status != TicketStatus.ongoing_pengajuan:
            await query.answer(f"Status tiket ini sudah {label_status(tiket.status)}.", show_alert=True)
            return

        nama_admin = _nama_user(query.from_user)
        tiket.status      = TicketStatus.approved
        tiket.updated_at  = datetime.utcnow()
        tiket.approved_by = nama_admin
        _catat_riwayat(tiket, f"Approve → Approved (oleh {nama_admin})")
        session.commit()

        await query.answer("✅ Tiket di-Approve.")
        new_msg_id = await _refresh_kartu_dan_simpan(context.bot, session, tiket)
        await _notify_pelapor(context.bot, tiket)
    except Exception as exc:
        session.rollback()
        logger.error("Gagal approve tiket %s: %s", kode, exc)
        await query.answer("❌ Gagal update status.", show_alert=True)
    finally:
        session.close()


async def cb_reject_tiket(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Tombol Reject -> minta admin balas (reply) pesan konfirmasi dengan alasan."""
    query = update.callback_query
    if await _tolak_akses_bukan_admin(query):
        return
    kode = query.data.split(":", 1)[1]

    session = get_session()
    try:
        tiket: Ticket | None = session.query(Ticket).filter_by(kode_tiket=kode).first()
        if not tiket:
            await query.answer("Tiket tidak ditemukan.", show_alert=True)
            return
        if tiket.status != TicketStatus.ongoing_pengajuan:
            await query.answer(f"Status tiket ini sudah {label_status(tiket.status)}.", show_alert=True)
            return
    finally:
        session.close()

    await query.answer()
    prompt = await query.get_bot().send_message(
        chat_id=query.message.chat_id,
        text=(
            f"✏️ *Reject tiket* `{kode}`\n\n"
            f"Balas *(reply)* pesan ini dengan alasan penolakannya:"
        ),
        parse_mode="Markdown",
        reply_to_message_id=query.message.message_id,
    )
    # Simpan pending reject di bot_data, keyed by message_id prompt ini —
    # ringan, nggak butuh ConversationHandler penuh cuma buat 1 balasan teks.
    context.bot_data.setdefault("pending_reject", {})[prompt.message_id] = {
        "kode": kode,
        "admin_id": query.from_user.id,
    }


async def terima_alasan_reject(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Handler untuk reply TEKS ke pesan bot. Dua kemungkinan:
      1. Reply ke prompt alasan reject (dari cb_reject_tiket) -> proses reject.
      2. Reply ke KARTU TIKET langsung -> tawarkan konfirmasi untuk update field
         teks yang relevan sesuai status tiket SAAT INI (cuma ada 1 field teks
         yang masuk akal per status, jadi gak ambigu):
           - waiting_survey / ongoing_pengajuan -> kebutuhan_material
           - approved                           -> catatan_survey (progress)
         Status lain (rejected/closed) -> reply teks diabaikan diam-diam.
         BELUM langsung ditulis ke DB — bot kirim prompt Ya/Batal dulu
         (lihat cb_konfirm_teks_edit), biar reply yang gak sengaja gak
         langsung nimpa isi sebelumnya.
    """
    msg = update.message
    if not msg.reply_to_message:
        return

    pending_reject = context.bot_data.get("pending_reject", {})
    info = pending_reject.pop(msg.reply_to_message.message_id, None)

    if info:
        if update.effective_user.id not in ADMIN_USER_IDS:
            await msg.reply_text("⛔ Hanya admin yang bisa mengisi alasan penolakan.")
            return

        kode   = info["kode"]
        alasan = (msg.text or "").strip()
        if not alasan:
            await msg.reply_text("❗ Alasan tidak boleh kosong. Reply lagi pesannya dengan teks alasan.")
            pending_reject[msg.reply_to_message.message_id] = info  # kembalikan biar bisa dicoba lagi
            return

        session = get_session()
        try:
            tiket: Ticket | None = session.query(Ticket).filter_by(kode_tiket=kode).first()
            if not tiket:
                await msg.reply_text(f"❌ Tiket `{kode}` tidak ditemukan.", parse_mode="Markdown")
                return
            tiket.status       = TicketStatus.rejected
            tiket.rejected_at  = datetime.utcnow()
            tiket.alasan_tolak = alasan
            tiket.updated_at   = datetime.utcnow()
            # Catat siapa yang reject
            nama_rejecter = _nama_user(update.effective_user)
            tiket.rejected_by = nama_rejecter
            _catat_riwayat(tiket, f"Reject: {_escape_markdown(alasan)} (oleh {nama_rejecter})")
            session.commit()

            await msg.reply_text(
                f"❌ Tiket `{kode}` di-*Reject*.",
                parse_mode="Markdown",
            )
            new_msg_id = await _refresh_kartu_dan_simpan(context.bot, session, tiket)
            await _notify_pelapor(context.bot, tiket)
        except Exception as exc:
            session.rollback()
            logger.error("Gagal simpan reject tiket %s: %s", kode, exc)
            await msg.reply_text("❌ Gagal menyimpan alasan reject. Coba lagi.")
        finally:
            session.close()

        return

    # Bukan reply reject -> cek apakah ini reply LANGSUNG ke kartu tiket.
    tiket_awal = _cari_tiket_dari_reply(msg.reply_to_message)
    if not tiket_awal:
        return  # bukan reply ke pesan bot yang kita kenali, abaikan diam-diam

    if update.effective_chat.id == BROADCAST_GROUP_ID:
        await _tolak_input_grup(context, msg, tiket_awal.kode_tiket)
        return

    if tiket_awal.status in (TicketStatus.waiting_survey, TicketStatus.need_boq_kml, TicketStatus.ongoing_pengajuan):
        field = "kebutuhan_material"
    elif tiket_awal.status == TicketStatus.approved:
        field = "catatan_survey"
    else:
        return  # rejected/closed -> gak ada field teks yang relevan, abaikan

    teks_baru = (msg.text or "").strip()
    if not teks_baru:
        return

    kode = tiket_awal.kode_tiket
    nama_pengedit = _nama_user(update.effective_user)
    label_field = FIELD_LABEL.get(field, field)

    def _cuplik(teks: str | None, maks: int = 250) -> str:
        teks = (teks or "").strip()
        return (teks[:maks] + "…") if len(teks) > maks else teks

    session_key = (kode, field)

    # ── Sudah ada prompt konfirmasi PENDING (belum dijawab) buat field ini?
    # Reply teks berikutnya ke field yang sama SEBELUM dijawab numpuk ke
    # antrian yang sama (gak nanya lagi) — teks TERBARU yang bakal disimpan
    # (karena field ini nature-nya replace, bukan nambah), prompt-nya
    # di-update biar preview-nya sesuai teks terakhir.
    antrian = context.bot_data.setdefault("pending_teks_queue", {})
    existing_queue = antrian.get(session_key)
    if existing_queue and existing_queue["user_id"] == update.effective_user.id:
        existing_queue["teks_baru"] = teks_baru
        existing_queue["nama_pengedit"] = nama_pengedit
        existing_queue["entries"].append((msg.chat_id, msg.message_id))
        try:
            preview = f"✏️ *Konfirmasi update {label_field}* — tiket `{kode}`\n\n"
            preview += (
                f"*Sebelumnya:*\n{_cuplik(existing_queue['nilai_lama'])}\n\n"
                if existing_queue["nilai_lama"] else "_Belum ada isi sebelumnya._\n\n"
            )
            preview += f"*Jadi:*\n{_cuplik(teks_baru)}\n\n"
            preview += "⚠️ Ini akan MENGGANTI isi di atas sepenuhnya. Simpan?"
            kb = InlineKeyboardMarkup([[
                InlineKeyboardButton("✅ Ya, simpan", callback_data=f"{CB_KONFIRM_TEKS}:ya"),
                InlineKeyboardButton("❌ Batal", callback_data=f"{CB_KONFIRM_TEKS}:batal"),
            ]])
            await context.bot.edit_message_text(
                chat_id=existing_queue["prompt_chat_id"],
                message_id=existing_queue["prompt_msg_id"],
                text=preview,
                parse_mode="Markdown",
                reply_markup=kb,
            )
        except Exception:
            pass
        return

    nilai_lama = getattr(tiket_awal, field) or None

    preview = f"✏️ *Konfirmasi update {label_field}* — tiket `{kode}`\n\n"
    preview += (
        f"*Sebelumnya:*\n{_cuplik(nilai_lama)}\n\n" if nilai_lama
        else "_Belum ada isi sebelumnya._\n\n"
    )
    preview += f"*Jadi:*\n{_cuplik(teks_baru)}\n\n"
    preview += "⚠️ Ini akan MENGGANTI isi di atas sepenuhnya. Simpan?"

    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Ya, simpan", callback_data=f"{CB_KONFIRM_TEKS}:ya"),
        InlineKeyboardButton("❌ Batal", callback_data=f"{CB_KONFIRM_TEKS}:batal"),
    ]])
    prompt = await msg.reply_text(preview, parse_mode="Markdown", reply_markup=kb)

    # Simpan pending edit, keyed by (kode, field) — baru benar-benar ditulis
    # ke DB kalau dikonfirmasi (lihat cb_konfirm_teks_edit).
    antrian[session_key] = {
        "kode": kode,
        "field": field,
        "teks_baru": teks_baru,
        "nilai_lama": nilai_lama,
        "nama_pengedit": nama_pengedit,
        "status_awal": tiket_awal.status,
        "prompt_chat_id": prompt.chat_id,
        "prompt_msg_id": prompt.message_id,
        "entries": [(msg.chat_id, msg.message_id)],
        "user_id": update.effective_user.id,
    }
    context.bot_data.setdefault("pending_teks_edit", {})[prompt.message_id] = {
        "session_key": session_key,
    }


async def cb_konfirm_teks_edit(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Tombol Ya/Batal di prompt konfirmasi update kebutuhan_material/catatan_survey.

    Gak ada teks "tersimpan"/"dibatalkan" lagi biar gak spam chat — cukup
    react 👍 (tersimpan) atau ❌ (dibatalkan) ke tiap pesan reply teks
    aslinya, lalu prompt konfirmasinya dihapus. Kalau reply beberapa kali
    sebelum dijawab, semua numpuk di satu antrian/prompt yang sama.
    """
    query = update.callback_query
    aksi = query.data.split(":", 1)[1]

    pending = context.bot_data.get("pending_teks_edit", {})
    info = pending.pop(query.message.message_id, None)
    if not info:
        await query.answer("⌛ Konfirmasi ini sudah kadaluarsa atau sudah diproses.", show_alert=True)
        return

    session_key = info["session_key"]
    antrian = context.bot_data.setdefault("pending_teks_queue", {})
    batch = antrian.pop(session_key, None)
    if not batch:
        await query.answer("⌛ Konfirmasi ini sudah kadaluarsa atau sudah diproses.", show_alert=True)
        return
    if query.from_user.id != batch["user_id"]:
        antrian[session_key] = batch
        pending[query.message.message_id] = info
        await query.answer("⛔ Cuma yang reply tadi yang bisa konfirmasi/batalkan ini.", show_alert=True)
        return

    async def _hapus_prompt():
        try:
            await context.bot.delete_message(chat_id=batch["prompt_chat_id"], message_id=batch["prompt_msg_id"])
        except Exception:
            pass

    async def _react_semua(emoji: str):
        for chat_id, msg_id in batch["entries"]:
            try:
                await context.bot.set_message_reaction(
                    chat_id=chat_id, message_id=msg_id, reaction=[ReactionTypeEmoji(emoji)],
                )
            except Exception:
                pass

    if aksi == "batal":
        await query.answer("Dibatalkan.")
        await _react_semua("❌")
        await _hapus_prompt()
        return

    kode          = batch["kode"]
    field         = batch["field"]
    teks_baru     = batch["teks_baru"]
    nama_pengedit = batch["nama_pengedit"]
    status_awal   = batch["status_awal"]
    now = datetime.utcnow()

    session = get_session()
    try:
        tiket: Ticket | None = session.query(Ticket).filter_by(kode_tiket=kode).first()
        if not tiket:
            await query.answer("Tiket tidak ditemukan.", show_alert=True)
            await _react_semua("❌")
            await _hapus_prompt()
            return
        if tiket.status != status_awal:
            await query.answer("Status tiket sudah berubah.", show_alert=True)
            await context.bot.send_message(
                chat_id=batch["prompt_chat_id"],
                text=(
                    f"⚠️ Status tiket `{kode}` telah berubah menjadi *{label_status(tiket.status)}* "
                    f"sejak reply Anda tadi — perubahan *dibatalkan* untuk menghindari kesalahan data. "
                    f"Silakan reply ulang ke kartu tiket jika masih relevan."
                ),
                parse_mode="Markdown",
            )
            await _react_semua("❌")
            await _hapus_prompt()
            return

        setattr(tiket, field, teks_baru)
        setattr(tiket, f"{field}_updated_at", now)
        setattr(tiket, f"{field}_updated_by", nama_pengedit)
        tiket.updated_at = now
        session.commit()

        await query.answer("✅ Tersimpan.")
        await _react_semua("👍")
        await _hapus_prompt()

        if tiket.broadcast_message_id:
            new_msg_id = await _refresh_kartu_dan_simpan(context.bot, session, tiket)

        # Catatan progress (catatan_survey) diupdate -> DM pelapor JUGA di
        # SINI, bukan cuma pas status berubah, karena pelapor pengen tau
        # progress lapangan real-time walau tiket masih approved (belum closed).
        if field == "catatan_survey":
            await _notify_pelapor_progress(context.bot, tiket, teks_baru)
    except Exception as exc:
        session.rollback()
        logger.error("Gagal simpan edit %s tiket %s (setelah konfirmasi): %s", field, kode, exc)
        try:
            await context.bot.send_message(
                chat_id=batch["prompt_chat_id"],
                text="❌ Gagal menyimpan. Coba reply ulang ke kartu tiket.",
            )
        except Exception:
            pass
    finally:
        session.close()


async def cb_close_tiket(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if await _tolak_akses_bukan_admin(query):
        return
    kode = query.data.split(":", 1)[1]

    session = get_session()
    try:
        tiket: Ticket | None = session.query(Ticket).filter_by(kode_tiket=kode).first()
        if not tiket:
            await query.answer("Tiket tidak ditemukan.", show_alert=True)
            return
        if tiket.status != TicketStatus.approved:
            await query.answer(f"Status tiket ini sudah {label_status(tiket.status)}.", show_alert=True)
            return

        nama_admin = _nama_user(query.from_user)
        tiket.status     = TicketStatus.closed
        tiket.updated_at = datetime.utcnow()
        tiket.closed_by  = nama_admin
        _catat_riwayat(tiket, f"Closed (selesai, oleh {nama_admin})")
        session.commit()

        await query.answer("🏁 Tiket ditutup (Closed).")
        new_msg_id = await _refresh_kartu_dan_simpan(context.bot, session, tiket)
        await _notify_pelapor(context.bot, tiket)
    except Exception as exc:
        session.rollback()
        logger.error("Gagal close tiket %s: %s", kode, exc)
        await query.answer("❌ Gagal update status.", show_alert=True)
    finally:
        session.close()


# ─────────────────────────────────────────────────────────────
# Upload teknisi — reply DOKUMEN survey / FOTO progress ke kartu tiket
# ─────────────────────────────────────────────────────────────

async def _simpan_teks_field_langsung(
    context: ContextTypes.DEFAULT_TYPE, kode: str, field: str, teks_baru: str,
    nama_pengedit: str, reply_chat_id: int, reply_msg_id: int,
) -> bool:
    """Simpan LANGSUNG (tanpa prompt Ya/Batal) update field teks
    (kebutuhan_material/catatan_survey) — dipakai dari mode isi-via-DM,
    yang emang udah eksplisit ('user mengaktifkan mode isi lewat tombol
    "✍️ Isi/Update Tiket" di /status <kode>' = niat jelas), beda sama
    reply spontan di grup yang butuh konfirmasi dulu."""
    now = datetime.utcnow()
    session = get_session()
    try:
        tiket: Ticket | None = session.query(Ticket).filter_by(kode_tiket=kode).first()
        if not tiket:
            return False

        setattr(tiket, field, teks_baru)
        setattr(tiket, f"{field}_updated_at", now)
        setattr(tiket, f"{field}_updated_by", nama_pengedit)
        tiket.updated_at = now
        session.commit()

        try:
            await context.bot.set_message_reaction(
                chat_id=reply_chat_id, message_id=reply_msg_id, reaction=[ReactionTypeEmoji("👍")],
            )
        except Exception:
            pass

        if tiket.broadcast_message_id:
            try:
                new_id = await _kirim_kartu_baru(context.bot, tiket)
            except Exception as exc:
                logger.error("Gagal refresh kartu tiket %s setelah edit %s: %s", kode, field, exc)
                new_id = None
            if new_id:
                tiket.broadcast_message_id = new_id
                session.commit()

        if field == "catatan_survey":
            await _notify_pelapor_progress(context.bot, tiket, teks_baru)
        return True
    except Exception as exc:
        session.rollback()
        logger.error("Gagal simpan %s tiket %s (mode DM): %s", field, kode, exc)
        return False
    finally:
        session.close()


async def dm_isi_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Pesan TEKS/DOKUMEN/FOTO di DM PRIBADI, ketika mode isi-via-DM aktif
    (lihat _mulai_sesi_dm_isi) — diproses LANGSUNG ke field yang relevan
    sesuai status tiket saat ini, react 👍 ke pesannya, kartu di grup
    di-refresh. Ini SATU-SATUNYA jalur input sekarang — reply di grup
    broadcast udah gak diproses lagi (lihat teknisi_upload_reply &
    terima_alasan_reject)."""
    sesi = context.user_data.get("dm_isi")
    if not sesi:
        return  # gak lagi dalam mode isi tiket, biarin handler lain yang urus

    msg = update.message
    if sesi["kadaluarsa"] < datetime.utcnow():
        context.user_data.pop("dm_isi", None)
        # Sesi udah gak aktif — copot tombol di kartu terakhir biar gak ada
        # yang mencet Tambah/Timpa/Finalisasi di kartu yang udah kadaluarsa.
        pesan_id = sesi.get("kartu_pesan_id")
        if pesan_id:
            try:
                await context.bot.edit_message_reply_markup(
                    chat_id=msg.chat_id, message_id=pesan_id, reply_markup=None,
                )
            except Exception:
                pass
        await msg.reply_text(
            f"⌛ Sesi isi tiket ini sudah kadaluarsa. Kirim `/status {sesi['kode']}` lagi lalu "
            f"tap tombol \"✍️ Isi/Update Tiket\" untuk mengaktifkan kembali.",
            parse_mode="Markdown",
        )
        return

    kode = sesi["kode"]
    if msg.text:
        jenis_pesan = "teks"
    elif msg.document:
        jenis_pesan = "dokumen"
    elif msg.photo:
        jenis_pesan = "foto"
    else:
        return

    session = get_session()
    try:
        tiket: Ticket | None = session.query(Ticket).filter_by(kode_tiket=kode).first()
    finally:
        session.close()

    if not tiket:
        context.user_data.pop("dm_isi", None)
        await msg.reply_text(f"❌ Tiket `{kode}` tidak ditemukan lagi.", parse_mode="Markdown")
        return

    if jenis_pesan == "dokumen" and tiket.status == TicketStatus.waiting_survey:
        if (tiket.kebutuhan_material or "").strip():
            await msg.reply_text(
                "❗ Kebutuhan material sudah terisi (draft), tapi belum difinalisasi. "
                "Tekan tombol \"✅ Finalisasi & Lanjut ke BoQ/KML\" dulu sebelum upload dokumen BOQ/KML.",
                parse_mode="Markdown",
            )
        else:
            await msg.reply_text(
                "❗ Isi dulu *TEKS* kebutuhan material sebelum upload dokumen BOQ/KML.",
                parse_mode="Markdown",
            )
        return

    # Dokumen BOQ/KML (status need_boq_kml/ongoing_pengajuan) dua field
    # terpisah sekarang — jadi butuh tau dulu target-nya (dipilih lewat
    # tombol "📎 Upload BOQ"/"📎 Upload KML", tersimpan di sesi["dok_target"])
    # sebelum dokumen yang dikirim bisa disimpan ke field yang benar.
    if jenis_pesan in ("dokumen", "foto") and tiket.status in (
        TicketStatus.need_boq_kml, TicketStatus.ongoing_pengajuan,
    ):
        if jenis_pesan == "foto":
            await msg.reply_text(
                "❗ Untuk BOQ/KML, kirim *dokumen* (file), bukan foto.",
                parse_mode="Markdown",
            )
            return
        target = sesi.get("dok_target")
        if target not in ("boq", "kml"):
            await msg.reply_text(
                "❗ Pilih dulu tombol *📎 Upload BOQ* atau *📎 Upload KML* di atas, "
                "baru kirim dokumennya.",
                parse_mode="Markdown",
            )
            return
        field  = DOKFIELD_KEY_KE_KOLOM[target]
        _label = DOKFIELD_LABEL[target]
    else:
        hasil = _deteksi_field_input(tiket, jenis_pesan)
        if not hasil:
            await msg.reply_text(
                f"ℹ️ Tiket `{kode}` berstatus *{label_status_tampilan(tiket)}* — pesan "
                f"{jenis_pesan} ini tidak relevan untuk diisi saat ini.",
                parse_mode="Markdown",
            )
            return
        field, _label = hasil

    # Extend sesi biar bisa lanjut kirim beberapa pesan lagi tanpa perlu
    # buka ulang mode isi (tap "✍️ Isi/Update Tiket" lagi). Jadwalkan ulang
    # job expiry juga, biar penanda "kadaluarsa" di kartu nongolnya TEPAT
    # 5 menit sejak pesan TERAKHIR ini, bukan dari sesi awal.
    sesi["kadaluarsa"] = datetime.utcnow() + DM_ISI_SESSION_TTL
    _jadwalkan_expiry_sesi_isi(context, msg.chat_id, update.effective_user.id, kode)

    if jenis_pesan == "teks":
        teks_baru = msg.text.strip()
        if not teks_baru:
            return
        mode = sesi.get("mode", "edit")
        if mode == "tambah":
            existing = (getattr(tiket, field) or "").strip()
            teks_baru = f"{existing}\n{teks_baru}" if existing else teks_baru
        sesi["mode"] = "edit"  # abis dipakai, balik ke default (edit) buat pesan berikutnya
        berhasil = await _simpan_teks_field_langsung(
            context, kode, field, teks_baru, _nama_user(update.effective_user), msg.chat_id, msg.message_id,
        )
    else:
        file_id = msg.document.file_id if msg.document else msg.photo[-1].file_id
        berhasil = await _terapkan_upload_file(context, kode, field, file_id, msg.chat_id, msg.message_id)

    if berhasil:
        session = get_session()
        try:
            tiket_terkini: Ticket | None = session.query(Ticket).filter_by(kode_tiket=kode).first()
        finally:
            session.close()
        if tiket_terkini:
            teks, kb = _tampilan_isi_dm(tiket_terkini, kode, sesi.get("dok_target"))
            await _ganti_kartu_isi(
                context, sesi, msg.chat_id, teks, kb,
                teks_lama_pengganti="✅ Tersimpan.",
            )


async def cb_isi_mode(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Tombol "➕ Tambah" / "♻️ Edit" di mode isi-via-DM — pilih apakah
    pesan teks BERIKUTNYA digabung ke draf yang sudah ada atau menggantinya.
    Berlaku sekali pakai per pesan (otomatis balik ke "edit" sesudahnya)."""
    query = update.callback_query
    _, kode, mode = query.data.split(":")
    sesi = context.user_data.get("dm_isi")
    kadaluarsa = bool(sesi) and sesi["kadaluarsa"] < datetime.utcnow()
    if not sesi or sesi.get("kode") != kode or kadaluarsa:
        if kadaluarsa:
            context.user_data.pop("dm_isi", None)
        await query.answer("Sesi isi tiket ini sudah tidak aktif. Kirim /status <kode> lagi lalu tap tombol \"✍️ Isi/Update Tiket\".", show_alert=True)
        # Copot tombol di kartu ini juga biar gak ketinggalan aktif dan
        # ketap-tap lagi (kartu lama yang tombolnya masih nyangkut).
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except Exception:
            pass
        return
    sesi["mode"] = mode
    sesi["kadaluarsa"] = datetime.utcnow() + DM_ISI_SESSION_TTL
    _jadwalkan_expiry_sesi_isi(context, query.message.chat_id, query.from_user.id, kode)
    await query.answer(
        "Pesan berikutnya akan ditambahkan ke draf." if mode == "tambah"
        else "Pesan berikutnya akan menimpa/mengganti draf."
    )


async def cb_isi_doktarget(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Tombol "📎 Upload BOQ" / "📎 Upload KML" di mode isi-via-DM — pilih
    field dokumen tujuan buat upload dokumen BERIKUTNYA (status
    need_boq_kml/ongoing_pengajuan). Beda dari tombol Tambah/Edit teks
    (sekali pakai), target ini PERSISTEN sampai diganti ke target lain atau
    sesi berakhir, karena upload dokumen biasanya beberapa file sekaligus
    buat target yang sama."""
    query = update.callback_query
    _, kode, target = query.data.split(":")
    sesi = context.user_data.get("dm_isi")
    kadaluarsa = bool(sesi) and sesi["kadaluarsa"] < datetime.utcnow()
    if not sesi or sesi.get("kode") != kode or kadaluarsa:
        if kadaluarsa:
            context.user_data.pop("dm_isi", None)
        await query.answer("Sesi isi tiket ini sudah tidak aktif. Kirim /status <kode> lagi lalu tap tombol \"✍️ Isi/Update Tiket\".", show_alert=True)
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except Exception:
            pass
        return

    sesi["dok_target"] = target
    sesi["kadaluarsa"] = datetime.utcnow() + DM_ISI_SESSION_TTL
    _jadwalkan_expiry_sesi_isi(context, query.message.chat_id, query.from_user.id, kode)

    label = "BOQ" if target == "boq" else "KML"
    await query.answer(f"Kirim dokumen {label} di chat ini.")

    # Refresh keyboard-nya biar tombol yang barusan dipilih langsung
    # keliatan nyala (▶️), bukan nunggu sampai dokumennya beneran dikirim.
    session = get_session()
    try:
        tiket: Ticket | None = session.query(Ticket).filter_by(kode_tiket=kode).first()
    finally:
        session.close()
    if tiket:
        _teks, kb = _tampilan_isi_dm(tiket, kode, target)
        try:
            await query.edit_message_reply_markup(reply_markup=kb)
        except Exception:
            pass


async def cb_isi_kembali(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Tombol "🔙 Kembali ke Ringkasan Tiket" di kartu isi-via-DM — keluar
    dari mode isi (sesi context.user_data["dm_isi"] di-drop, jadi pesan
    teks/dokumen/foto berikutnya di DM ini gak lagi otomatis diproses)
    terus tampilin kartu Detail Lengkap tiket (sama kayak `/status <kode>`)
    biar user gampang cek ringkasan/status abis isi/upload, tanpa perlu
    ketik ulang command dari awal."""
    query = update.callback_query
    _, kode = query.data.split(":")
    context.user_data.pop("dm_isi", None)

    session = get_session()
    try:
        tiket: Ticket | None = session.query(Ticket).filter_by(kode_tiket=kode).first()
    finally:
        session.close()

    if not tiket:
        await query.answer(f"❌ Tiket {kode} tidak ditemukan.", show_alert=True)
        return

    await query.answer()
    is_admin = query.from_user.id in ADMIN_USER_IDS
    teks, kb = _kartu_status_detail(tiket, is_admin)
    try:
        # Kartu isi terakhir langsung DIGANTI jadi kartu Detail Lengkap
        # (bukan dikirim kartu baru terpisah) biar gak numpuk 2 kartu buat
        # tiket yang sama pas user cuma mau balik liat ringkasannya.
        await query.edit_message_text(teks, parse_mode="Markdown", reply_markup=kb)
    except Exception:
        await query.message.reply_text(teks, parse_mode="Markdown", reply_markup=kb)


async def _terapkan_upload_file(
    context: ContextTypes.DEFAULT_TYPE, kode: str, field: str, file_id: str,
    reply_chat_id: int, reply_msg_id: int, refresh_card: bool = True,
) -> bool:
    """Commit 1 file_id ke field tujuan (boq_file_ids/kml_file_ids/progress_file_ids) +
    reaksi ke pesan upload + refresh kartu. Dipakai baik dari auto-accept
    (sesi masih aktif) maupun dari cb_konfirm_upload. Return True kalau sukses.

    refresh_card=False dipakai pas upload BANYAK file sekaligus dari satu
    batch konfirmasi — biar kartu cuma di-refresh (kirim ulang) SEKALI di
    akhir batch, bukan sekali per file (biar gak spam beberapa kartu baru
    berturut-turut)."""
    session = get_session()
    try:
        tiket: Ticket | None = session.query(Ticket).filter_by(kode_tiket=kode).first()
        if not tiket:
            return False

        existing = getattr(tiket, field) or ""
        ids_list = [x for x in existing.split(",") if x.strip()]
        ids_list.append(file_id)
        setattr(tiket, field, ",".join(ids_list))
        tiket.updated_at = datetime.utcnow()
        session.commit()

        # Forward ke grup foto juga biar tersimpan permanen di sana
        # (bukan cuma file_id mentah yang bisa expire).
        await _kirim_upload_ke_grup_foto(
            context.bot, kode, field, file_id, is_document=(field in ("boq_file_ids", "kml_file_ids")),
        )

        try:
            await context.bot.set_message_reaction(
                chat_id=reply_chat_id,
                message_id=reply_msg_id,
                reaction=[ReactionTypeEmoji("👍")],
            )
        except Exception:
            pass

        if refresh_card and tiket.broadcast_message_id:
            try:
                new_msg_id = await _kirim_kartu_baru(context.bot, tiket)
            except Exception as exc:
                logger.error("Gagal refresh kartu tiket %s setelah upload: %s", kode, exc)
                new_msg_id = None
            if new_msg_id:
                tiket.broadcast_message_id = new_msg_id
                session.commit()
        return True
    except Exception as exc:
        session.rollback()
        logger.error("Gagal simpan upload file tiket %s: %s", kode, exc)
        return False
    finally:
        session.close()


async def teknisi_upload_reply(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Reply FOTO -> progress_file_ids (status approved). Bukan reply ke kartu
    tiket manapun -> diabaikan diam-diam.

    Dokumen BOQ/KML (status need_boq_kml/ongoing_pengajuan) SENGAJA TIDAK
    bisa diupload lewat jalur reply ini lagi — sekarang ada 2 field terpisah
    (BOQ & KML) dan reply biasa gak bisa dipastikan itu dimaksudkan buat
    yang mana, jadi diarahkan ke mode isi-via-DM (tombol "✍️ Isi/Update
    Tiket") yang punya tombol pilih target BOQ/KML eksplisit.

    Upload PERTAMA ke suatu field di suatu tiket minta konfirmasi Ya/Batal
    dulu (lihat cb_konfirm_upload) biar reply/upload yang gak sengaja gak
    langsung nempel ke tiket. Upload BERIKUTNYA ke field yang sama dalam
    UPLOAD_CONFIRM_SESSION_TTL gak ditanya ulang, biar gak ganggu pas kirim
    banyak foto/dokumen sekaligus.
    """
    msg = update.message
    if not msg.reply_to_message or not (msg.photo or msg.document):
        return

    tiket_awal = _cari_tiket_dari_reply(msg.reply_to_message)
    if not tiket_awal:
        return  # bukan reply ke kartu tiket kita, abaikan diam-diam

    if update.effective_chat.id == BROADCAST_GROUP_ID:
        await _tolak_input_grup(context, msg, tiket_awal.kode_tiket)
        return

    kode = tiket_awal.kode_tiket

    session = get_session()
    try:
        tiket: Ticket | None = session.query(Ticket).filter_by(kode_tiket=kode).first()
        if not tiket:
            return

        if tiket.status == TicketStatus.waiting_survey:
            await msg.reply_text(
                "❗ Isi dulu daftar *kebutuhan material* (reply TEKS ke kartu "
                "tiket ini) sebelum upload dokumen BOQ/KML.",
                parse_mode="Markdown",
            )
            return
        elif tiket.status in (TicketStatus.need_boq_kml, TicketStatus.ongoing_pengajuan):
            await msg.reply_text(
                f"❗ Untuk upload dokumen BOQ/KML tiket `{kode}`, gunakan tombol "
                f"\"✍️ Isi/Update Tiket\" (buka lewat `/status {kode}`) — di sana ada "
                f"tombol terpisah buat pilih *Upload BOQ* atau *Upload KML*.",
                parse_mode="Markdown",
            )
            return
        elif tiket.status == TicketStatus.approved:
            field = "progress_file_ids"
        else:
            await msg.reply_text(
                f"❗ Tiket `{tiket.kode_tiket}` statusnya sudah "
                f"*{label_status(tiket.status)}*, tidak bisa upload file lagi.",
                parse_mode="Markdown",
            )
            return

        file_id     = msg.document.file_id if msg.document else msg.photo[-1].file_id
        status_awal = tiket.status
        jumlah_lama = _hitung_file(getattr(tiket, field))
    finally:
        session.close()

    label_field = _KOLOM_KE_LABEL_DOKUMEN.get(field, "Dokumen")

    # ── Cek sesi upload yang udah dikonfirmasi sebelumnya buat field ini ──
    sesi = context.bot_data.setdefault("upload_confirmed_session", {})
    session_key = (kode, field)
    now = datetime.utcnow()
    kadaluarsa = sesi.get(session_key)

    if kadaluarsa and kadaluarsa > now:
        sesi[session_key] = now + UPLOAD_CONFIRM_SESSION_TTL  # extend sesi
        await _terapkan_upload_file(context, kode, field, file_id, msg.chat_id, msg.message_id)
        return

    # ── Sudah ada prompt konfirmasi PENDING (belum dijawab) buat field ini?
    # Numpuk aja file baru ke antrian prompt yang sama, jangan bikin prompt
    # baru — biar kirim banyak dokumen sekaligus cuma nanya SEKALI.
    antrian = context.bot_data.setdefault("pending_upload_queue", {})
    existing_queue = antrian.get(session_key)
    if existing_queue and existing_queue["user_id"] == update.effective_user.id:
        existing_queue["files"].append((file_id, msg.chat_id, msg.message_id))
        return

    # Belum ada sesi/prompt aktif -> minta konfirmasi dulu sebelum disimpan.
    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Ya, upload", callback_data=f"{CB_KONFIRM_UPLOAD}:ya"),
        InlineKeyboardButton("❌ Batal", callback_data=f"{CB_KONFIRM_UPLOAD}:batal"),
    ]])
    prompt = await msg.reply_text(
        f"📎 *Konfirmasi upload {label_field}* — tiket `{kode}`\n\n"
        f"File ini akan ditambahkan ({jumlah_lama} file sudah ada sebelumnya). Lanjutkan?\n\n"
        f"_Jika mengirim beberapa file sekaligus, cukup dijawab sekali. Upload berikutnya ke "
        f"field yang sama dalam {int(UPLOAD_CONFIRM_SESSION_TTL.total_seconds() // 60)} "
        f"menit tidak akan ditanya ulang._",
        parse_mode="Markdown",
        reply_markup=kb,
    )
    antrian[session_key] = {
        "prompt_chat_id": prompt.chat_id,
        "prompt_msg_id": prompt.message_id,
        "field": field,
        "status_awal": status_awal,
        "files": [(file_id, msg.chat_id, msg.message_id)],
        "user_id": update.effective_user.id,
    }
    context.bot_data.setdefault("pending_upload_edit", {})[prompt.message_id] = {
        "kode": kode,
        "session_key": session_key,
    }


async def cb_konfirm_upload(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Tombol Ya/Batal di prompt konfirmasi upload dokumen survey/foto progress.

    Gak ada teks "tersimpan"/"dibatalkan" lagi biar gak spam chat — cukup
    react 👍 (diterima) atau ❌ (dibatalkan) ke tiap pesan upload aslinya,
    lalu prompt konfirmasinya dihapus. Kalau upload beberapa file sekaligus,
    semuanya diproses dari satu antrian yang numpuk di prompt yang sama.
    """
    query = update.callback_query
    aksi = query.data.split(":", 1)[1]

    pending = context.bot_data.get("pending_upload_edit", {})
    info = pending.pop(query.message.message_id, None)
    if not info:
        await query.answer("⌛ Konfirmasi ini sudah kadaluarsa atau sudah diproses.", show_alert=True)
        return

    session_key = info["session_key"]
    kode         = info["kode"]
    antrian      = context.bot_data.setdefault("pending_upload_queue", {})
    batch        = antrian.pop(session_key, None)
    if not batch:
        await query.answer("⌛ Konfirmasi ini sudah kadaluarsa atau sudah diproses.", show_alert=True)
        return
    if query.from_user.id != batch["user_id"]:
        antrian[session_key] = batch
        pending[query.message.message_id] = info
        await query.answer("⛔ Cuma yang upload tadi yang bisa konfirmasi/batalkan ini.", show_alert=True)
        return

    field       = batch["field"]
    status_awal = batch["status_awal"]
    files       = batch["files"]  # list of (file_id, reply_chat_id, reply_msg_id)

    async def _hapus_prompt():
        try:
            await context.bot.delete_message(chat_id=batch["prompt_chat_id"], message_id=batch["prompt_msg_id"])
        except Exception:
            pass

    if aksi == "batal":
        await query.answer("Dibatalkan.")
        for _fid, chat_id, msg_id in files:
            try:
                await context.bot.set_message_reaction(
                    chat_id=chat_id, message_id=msg_id, reaction=[ReactionTypeEmoji("❌")],
                )
            except Exception:
                pass
        await _hapus_prompt()
        return

    session = get_session()
    try:
        tiket: Ticket | None = session.query(Ticket).filter_by(kode_tiket=kode).first()
        if not tiket:
            await query.answer("Tiket tidak ditemukan.", show_alert=True)
            await _hapus_prompt()
            return
        if tiket.status != status_awal:
            await query.answer("Status tiket sudah berubah.", show_alert=True)
            await context.bot.send_message(
                chat_id=batch["prompt_chat_id"],
                text=(
                    f"⚠️ Status tiket `{kode}` telah berubah menjadi *{label_status(tiket.status)}* "
                    f"sejak upload tadi — perubahan dibatalkan untuk menghindari kesalahan data. "
                    f"Silakan reply ulang ke kartu tiket jika masih relevan."
                ),
                parse_mode="Markdown",
            )
            for _fid, chat_id, msg_id in files:
                try:
                    await context.bot.set_message_reaction(
                        chat_id=chat_id, message_id=msg_id, reaction=[ReactionTypeEmoji("❌")],
                    )
                except Exception:
                    pass
            await _hapus_prompt()
            return
    finally:
        session.close()

    # Tandai sesi upload utk field ini ter-konfirmasi, biar upload berikutnya
    # ke field yang sama gak nanya ulang dalam waktu dekat.
    sesi = context.bot_data.setdefault("upload_confirmed_session", {})
    sesi[session_key] = datetime.utcnow() + UPLOAD_CONFIRM_SESSION_TTL

    await query.answer(f"✅ {len(files)} file tersimpan.")
    label_field = _KOLOM_KE_LABEL_DOKUMEN.get(field, "Dokumen")
    pakai_pembatas = len(files) > 1
    if pakai_pembatas:
        try:
            await context.bot.send_message(
                chat_id=PHOTO_GROUP_ID,
                text=f"{GARIS_MULAI}\n📁 *MULAI* {label_field} — tiket `{kode}`\n{GARIS_MULAI}",
                parse_mode="Markdown",
            )
        except Exception as exc:
            logger.error("Gagal kirim penanda mulai upload tiket %s ke grup foto: %s", kode, exc)

    for file_id, chat_id, msg_id in files:
        await _terapkan_upload_file(context, kode, field, file_id, chat_id, msg_id, refresh_card=False)

    if pakai_pembatas:
        try:
            await context.bot.send_message(
                chat_id=PHOTO_GROUP_ID,
                text=f"{GARIS_SELESAI}\n🏁 *SELESAI* {label_field} — tiket `{kode}`\n{GARIS_SELESAI}",
                parse_mode="Markdown",
            )
        except Exception as exc:
            logger.error("Gagal kirim penanda selesai upload tiket %s ke grup foto: %s", kode, exc)

    await _hapus_prompt()

    session = get_session()
    try:
        tiket = session.query(Ticket).filter_by(kode_tiket=kode).first()
        if tiket and tiket.broadcast_message_id:
            new_msg_id = await _refresh_kartu_dan_simpan(context.bot, session, tiket)
    finally:
        session.close()


async def cb_lihat_dokumen(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Tombol '🔍 Lihat <field> (n)' — dipakai di beberapa kartu (ringkas,
    Detail Lengkap, mode isi-via-DM). Kirim ulang SEMUA file yang udah
    keupload di field itu (pakai file_id yang tersimpan, bukan cuma
    nunjukin jumlahnya doang) biar teknisi/admin bisa cek dulu sebelum
    nambah/hapus. Self-contained (ambil tiket dari DB pakai kode di
    callback_data), jadi aman dipanggil dari kartu mana pun."""
    query = update.callback_query
    await query.answer()
    _, kode, field_key = query.data.split(":", 2)
    kolom = DOKFIELD_KEY_KE_KOLOM.get(field_key)
    label = DOKFIELD_LABEL.get(field_key, field_key)
    if not kolom:
        return

    session = get_session()
    try:
        tiket: Ticket | None = session.query(Ticket).filter_by(kode_tiket=kode).first()
    finally:
        session.close()

    if not tiket:
        await query.message.reply_text(f"❌ Tiket `{kode}` tidak ditemukan lagi.", parse_mode="Markdown")
        return

    ids_list = [x for x in (getattr(tiket, kolom) or "").split(",") if x.strip()]
    if not ids_list:
        await query.message.reply_text(f"ℹ️ Belum ada {label} yang keupload.")
        return

    await query.message.reply_text(f"📂 *{label}* — tiket `{kode}` ({len(ids_list)} file):", parse_mode="Markdown")
    for file_id in ids_list:
        try:
            await context.bot.send_document(chat_id=query.message.chat_id, document=file_id)
        except Exception:
            # Bukan dokumen (mis. progress_file_ids bisa isi foto) -> coba foto.
            try:
                await context.bot.send_photo(chat_id=query.message.chat_id, photo=file_id)
            except Exception as exc:
                logger.error("Gagal kirim preview file %s tiket %s: %s", file_id, kode, exc)


async def cb_hapus_dokumen(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Tombol '🗑️ Hapus & Upload Ulang <field>' — minta konfirmasi Ya/Batal
    dulu (destruktif, ngosongin field-nya) sebelum benar-benar dieksekusi di
    cb_hapus_dokumen_konfirm."""
    query = update.callback_query
    _, kode, field_key = query.data.split(":", 2)
    label = DOKFIELD_LABEL.get(field_key, field_key)

    session = get_session()
    try:
        tiket: Ticket | None = session.query(Ticket).filter_by(kode_tiket=kode).first()
    finally:
        session.close()
    if not tiket or field_key not in _field_dokumen_manageable(tiket, untuk_hapus=True):
        await query.answer(
            "❗ Tidak bisa dihapus di status tiket saat ini — mungkin status "
            "sudah berubah sejak tombol ini dikirim.", show_alert=True,
        )
        return

    await query.answer()
    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Ya, hapus semua", callback_data=f"{CB_HAPUS_DOK_YA}:{kode}:{field_key}:ya"),
        InlineKeyboardButton("❌ Batal", callback_data=f"{CB_HAPUS_DOK_YA}:{kode}:{field_key}:batal"),
    ]])
    await query.message.reply_text(
        f"⚠️ Yakin ingin menghapus SEMUA *{label}* yang sudah keupload untuk tiket `{kode}`? "
        f"Ini tidak bisa dibatalkan — setelah ini kamu bisa upload ulang dari awal.",
        parse_mode="Markdown",
        reply_markup=kb,
    )


async def cb_hapus_dokumen_konfirm(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Eksekusi hapus (atau batal) dari prompt cb_hapus_dokumen. Status
    tiket TIDAK diubah sama sekali di sini — sengaja cuma ngosongin field
    dokumennya aja, biar tiket yang sudah Approved (mis. survey/BoQ&KML
    ternyata salah upload) gak perlu balik ke status sebelumnya cuma buat
    perbaiki file."""
    query = update.callback_query
    _, kode, field_key, aksi = query.data.split(":", 3)
    kolom = DOKFIELD_KEY_KE_KOLOM.get(field_key)
    label = DOKFIELD_LABEL.get(field_key, field_key)

    if aksi == "batal":
        await query.answer("Dibatalkan.")
        await query.edit_message_text(f"❌ Dibatalkan — {label} tiket `{kode}` tidak jadi dihapus.", parse_mode="Markdown")
        return

    if not kolom:
        await query.answer("Field tidak dikenal.", show_alert=True)
        return

    session = get_session()
    try:
        tiket: Ticket | None = session.query(Ticket).filter_by(kode_tiket=kode).first()
        if not tiket:
            await query.answer("Tiket tidak ditemukan.", show_alert=True)
            return
        if field_key not in _field_dokumen_manageable(tiket, untuk_hapus=True):
            await query.answer(
                "❗ Tidak bisa dihapus di status tiket saat ini — mungkin status "
                "sudah berubah sejak konfirmasi ini dikirim.", show_alert=True,
            )
            return

        nama_admin = _nama_user(query.from_user)
        setattr(tiket, kolom, None)
        tiket.updated_at = datetime.utcnow()
        _catat_riwayat(tiket, f"{label} dihapus & menunggu upload ulang (oleh {nama_admin})")
        session.commit()

        await query.answer("✅ Dihapus.")
        await query.edit_message_text(
            f"🗑️ *{label}* tiket `{kode}` sudah dihapus.",
            parse_mode="Markdown",
        )

        if tiket.broadcast_message_id:
            new_msg_id = await _refresh_kartu_dan_simpan(context.bot, session, tiket)
    except Exception as exc:
        session.rollback()
        logger.error("Gagal hapus %s tiket %s: %s", kolom, kode, exc)
        await query.answer("❌ Gagal menghapus.", show_alert=True)
        return
    finally:
        session.close()

    # Aktifin (atau perpanjang) sesi mode isi-via-DM buat tiket ini SEKARANG
    # JUGA — biar dokumen pengganti yang dikirim berikutnya di chat ini
    # langsung diproses otomatis, walau tombol "✏️ Edit" ini ditekan dari
    # kartu Detail Lengkap (/status) dan bukan dari dalam sesi isi yang
    # sudah aktif. Update callback query punya effective_chat/effective_user
    # yang sama kayak pesan biasa, jadi bisa langsung dipakai di sini.
    # field_key ("boq"/"kml") ikut dipassing sebagai dok_target biar dokumen
    # pengganti otomatis ke field yang sama yang barusan dihapus, gak perlu
    # tap tombol Upload BOQ/KML lagi.
    await _mulai_sesi_dm_isi(update, context, kode, dok_target=field_key)


# Tanggal (WIB) terakhir notifikasi pagi BERHASIL terkirim — guard biar gak
# dobel kirim kalau _notifikasi_pagi somehow kepanggil 2x di hari yang sama.
_notifikasi_pagi_terkirim_tanggal = None

async def _notifikasi_pagi(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Job harian jam 09:30 WIB (run_daily, lihat build_app) — broadcast
    rekap tiket yang belum selesai (status apa pun selain closed/rejected)
    ke grup, TEKS POLOS AJA (tanpa tombol): tiap kategori yang masih ada
    isinya ditampilin 1 baris "<label> (<jumlah>) — paling lama nunggu
    <umur>", diikuti ajakan buka /status buat detail & tindak lanjutnya.
    SATU pesan aja per hari, gak dipecah per kategori kayak sebelumnya —
    tujuannya cuma kasih gambaran ringkas tiap pagi, bukan buat langsung
    aksi dari sini. Kalau tidak ada tiket yang belum selesai, tidak
    mengirim apa-apa (menghindari notifikasi kosong/spam).

    Kalau di 1 kategori ada tiket yang inputannya UDAH LENGKAP (dicek
    pakai _apakah_lengkap — sama logikanya kayak indikator ✅/❌ di
    /status) tapi masih nyangkut di status itu (artinya tinggal direview
    admin buat dilanjutin, bukan nunggu inputan lagi), baris kategori itu
    dikasih baris tambahan nunjukin kode tiketnya (maks 3, sisanya
    diringkas "+n lagi") biar admin langsung tau mana yang tinggal
    ditindaklanjuti tanpa perlu buka /status dulu buat nyariin. Baris
    tambahan ini CUMA muncul kalau memang ada, gak dipasang default
    kosongan di tiap kategori.

    Sengaja CUMA jalan lewat jadwal run_daily jam 09:30 WIB persis — TIDAK
    ada job susulan/catch-up pas bot baru start/restart. Jadi kalau bot
    restart siang/sore (lewat jam 09:30), notifikasi pagi hari itu memang
    TIDAK dikirim lagi, baru jalan normal lagi besok jam 09:30."""
    global _notifikasi_pagi_terkirim_tanggal
    now = datetime.utcnow()
    tanggal_wib = to_wib(now).date()
    if _notifikasi_pagi_terkirim_tanggal == tanggal_wib:
        return

    urutan_status = [
        TicketStatus.waiting_survey, TicketStatus.need_boq_kml,
        TicketStatus.ongoing_pengajuan, TicketStatus.approved,
    ]
    kategori_key_by_status = {status: key for key, status in STATUS_KATEGORI_STATUS.items()}

    session = get_session()
    try:
        total_aktif = (
            session.query(Ticket)
            .filter(Ticket.status.notin_([TicketStatus.closed, TicketStatus.rejected]))
            .count()
        )
        if total_aktif == 0:
            return

        baris_kategori = []
        for status in urutan_status:
            tiket_kategori = session.query(Ticket).filter(Ticket.status == status).all()
            count = len(tiket_kategori)
            if count == 0:
                continue
            kategori_key = kategori_key_by_status[status]
            label = STATUS_KATEGORI_LABEL.get(kategori_key, status.value)
            tertua = min(tiket_kategori, key=lambda t: t.created_at)
            baris = f"• {label} ({count}) — paling lama nunggu {_format_umur(tertua.created_at, now)}"

            sudah_lengkap = [t for t in tiket_kategori if _apakah_lengkap(t, kategori_key)]
            if sudah_lengkap:
                kode_list = ", ".join(f"`{t.kode_tiket}`" for t in sudah_lengkap[:3])
                sisa = len(sudah_lengkap) - 3
                lebih = f" (+{sisa} lagi)" if sisa > 0 else ""
                baris += (
                    f"\n   ↳ {len(sudah_lengkap)} sudah lengkap, tinggal ditinjau: "
                    f"{kode_list}{lebih} — cek `/status <kode>`"
                )
            baris_kategori.append(baris)
    finally:
        session.close()

    if not baris_kategori:
        return

    teks = (
        f"☀️ *Rekap Tiket Pagi Ini* — {total_aktif} tiket masih open\n\n"
        + "\n".join(baris_kategori)
        + "\n\nDetail lengkap & tindak lanjut: /status"
    )

    try:
        await context.bot.send_message(
            chat_id=BROADCAST_GROUP_ID, text=teks, parse_mode="Markdown",
        )
    except Exception as exc:
        logger.error("Gagal kirim notifikasi pagi: %s", exc)
        # Gagal kirim ke grup broadcast biasanya karena BROADCAST_GROUP_ID
        # salah / bot dikick dari grup itu — kasih tau admin langsung lewat
        # DM juga, jangan cuma diam di log server. Guard TIDAK diupdate di
        # sini, jadi kalau job ini somehow kepanggil lagi hari yang sama
        # (mis. abis fix config), masih bisa coba kirim ulang.
        for admin_id in ADMIN_USER_IDS:
            try:
                await context.bot.send_message(
                    chat_id=admin_id,
                    text=f"⚠️ Gagal kirim notifikasi pagi ke grup broadcast: `{exc}`",
                    parse_mode="Markdown",
                )
            except Exception:
                pass
        return

    _notifikasi_pagi_terkirim_tanggal = tanggal_wib
    logger.info("Notifikasi pagi terkirim (%s tiket aktif).", total_aktif)


@admin_only
async def cmd_jobstatus(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin: `/jobstatus` — diagnostik JobQueue, buat cek langsung dari
    Telegram kenapa reminder/notifikasi pagi gak muncul, tanpa perlu akses
    log server."""
    jq = context.job_queue
    if jq is None:
        await update.message.reply_text(
            "❌ *JobQueue TIDAK aktif.*\n\n"
            "Reminder tiket nyangkut & notifikasi pagi otomatis gak akan pernah jalan. "
            "Ini biasanya karena package `python-telegram-bot[job-queue]` (APScheduler) "
            "belum terinstall di server.\n\n"
            "Cara benerin — di server, jalankan:\n"
            "`pip install \"python-telegram-bot[job-queue]\" --break-system-packages`\n"
            "lalu restart bot.",
            parse_mode="Markdown",
        )
        return

    baris = ["✅ *JobQueue aktif.* Jadwal saat ini:\n"]
    jobs = jq.jobs()
    if not jobs:
        baris.append("_(tidak ada job terjadwal — harusnya gak mungkin, cek build_app())_")
    for job in jobs:
        next_run = job.next_t
        if next_run:
            waktu = f"{to_wib(next_run).strftime('%d-%m-%Y %H:%M:%S')} WIB"
        else:
            waktu = "tidak terjadwal"
        baris.append(f"• `{job.name}` — jalan berikutnya: {waktu}")

    baris.append(
        f"\n_Notifikasi pagi terakhir terkirim: "
        f"{_notifikasi_pagi_terkirim_tanggal.strftime('%d-%m-%Y') if _notifikasi_pagi_terkirim_tanggal else 'belum pernah sejak bot ini nyala'}._"
    )
    await update.message.reply_text("\n".join(baris), parse_mode="Markdown")


STUCK_REMINDER_AFTER = timedelta(hours=48)  # tiket waiting_survey dianggap "nyangkut" kalau SEKIAN LAMA gak ada aktivitas (updated_at) sama sekali


async def _cek_tiket_nyangkut(context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Job periodik (dijadwalkan lewat JobQueue, tiap 30 menit) — cek tiket
    *waiting_survey* yang udah lebih dari STUCK_REMINDER_AFTER (48 jam)
    TANPA ada aktivitas sama sekali, terus reminder TEKS POLOS (gak ada
    tombol — gaya sama kayak _notifikasi_pagi) ke grup broadcast.

    SENGAJA cuma kategori waiting_survey — need_boq_kml & ongoing_pengajuan
    (yang berkaitan sama BOQ/KML, biasanya di tangan teknisi lapangan)
    gak usah diingetin di sini.

    Dasar "umur nyangkut"-nya pakai `updated_at` (aktivitas TERAKHIR —
    ke-update tiap kali kebutuhan_material/dokumen/dst diisi/diubah ATAU
    status-nya pindah, lihat kode di handler-handler terkait), BUKAN
    `created_at`. Jadi begitu ada progres di suatu tiket, jam nyangkutnya
    otomatis reset & mulai ngitung ulang 48 jam dari situ.

    Biar gak SPAM ngulang-ulang tiket yang SAMA PERSIS yang udah pernah
    diingetin dan belum ada perubahan sama sekali sejak itu: tiket cuma
    ikut masuk pesan reminder kalau belum PERNAH diingetin sebelumnya,
    ATAU ada aktivitas baru (updated_at) SETELAH reminder terakhir
    (stuck_reminder_sent_at) dikirim. Kalau kondisinya persis sama kayak
    reminder sebelumnya (gak ada apa-apa yang berubah), tiket itu gak
    diulang lagi — biar liat progres/detail lengkapnya, admin tinggal
    ketik /status.
    """
    now = datetime.utcnow()
    batas_umur = now - STUCK_REMINDER_AFTER

    session = get_session()
    try:
        kandidat = (
            session.query(Ticket)
            .filter(
                Ticket.status == TicketStatus.waiting_survey,
                Ticket.updated_at <= batas_umur,
            )
            .order_by(Ticket.updated_at.asc())
            .all()
        )
        untuk_diingatkan = [
            t for t in kandidat
            if not t.stuck_reminder_sent_at or t.stuck_reminder_sent_at < t.updated_at
        ]
        if not untuk_diingatkan:
            return

        baris_tiket = [
            f"• {t.kode_tiket} — {_singkat_nama(t.nama_pemohon)} · "
            f"sudah {_format_umur(t.updated_at, now)} tanpa progres"
            for t in untuk_diingatkan
        ]
        for t in untuk_diingatkan:
            t.stuck_reminder_sent_at = now
        session.commit()
    except Exception as exc:
        session.rollback()
        logger.error("Gagal cek tiket nyangkut: %s", exc)
        return
    finally:
        session.close()

    teks = (
        f"⏰ *Tiket Nyangkut — {STATUS_KATEGORI_LABEL['waiting']}* ({len(baris_tiket)} tiket)\n"
        f"_Belum ada progres lebih dari 48 jam_\n\n"
        + "\n".join(baris_tiket)
        + "\n\nDetail & tindak lanjut: /status"
    )
    try:
        await context.bot.send_message(
            chat_id=BROADCAST_GROUP_ID, text=teks, parse_mode="Markdown",
        )
    except Exception as exc:
        logger.error("Gagal kirim reminder tiket nyangkut: %s", exc)



# ─────────────────────────────────────────────────────────────
# /start — Pesan sambutan
# ─────────────────────────────────────────────────────────────

DM_ISI_SESSION_TTL = timedelta(minutes=5)  # sesi mode isi-via-DM aktif berapa lama sejak pesan terakhir — otomatis diperpanjang tiap kirim pesan baru, jadi bisa dipakai berulang selama masih aktif kirim


def _nama_job_expiry_isi(chat_id: int) -> str:
    return f"dmisi_expire_{chat_id}"


def _jadwalkan_expiry_sesi_isi(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, user_id: int, kode: str,
    delay: timedelta | None = None,
) -> None:
    """(Re)jadwalkan job run_once yang bakal PROAKTIF ubah kartu isi-via-DM
    jadi 'kadaluarsa' TEPAT pas sesi ini harusnya habis — beda dari
    pengecekan REAKTIF di dm_isi_input (baris `if sesi["kadaluarsa"] < ...`)
    yang cuma ketauan basi kalau user kebetulan kirim pesan lagi. Tanpa ini,
    kartu isi yang ditinggal >5 menit bakal keliatan masih aktif (tombol
    Tambah/Edit/Lihat masih nongol) padahal sebetulnya udah gak diproses lagi.

    Dipanggil tiap sesi dimulai/diperpanjang — job LAMA (kalau ada) dicopot
    dulu, biar gak numpuk beberapa job yang masing-masing nyoba edit kartu
    yang sama. `delay` default ke DM_ISI_SESSION_TTL penuh; dipakai custom
    (durasi SISA) pas job ini nge-reschedule dirinya sendiri karena ternyata
    sesi udah diperpanjang duluan sebelum dia sempat jalan."""
    jq = context.job_queue
    if jq is None:
        return  # JobQueue gak keinstall — fallback ke pengecekan reaktif doang di dm_isi_input
    nama_job = _nama_job_expiry_isi(chat_id)
    for job in jq.get_jobs_by_name(nama_job):
        job.schedule_removal()
    jq.run_once(
        _cek_sesi_isi_kadaluarsa,
        when=delay if delay is not None else DM_ISI_SESSION_TTL,
        chat_id=chat_id, user_id=user_id,
        name=nama_job,
        data={"kode": kode},
    )


async def _cek_sesi_isi_kadaluarsa(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Callback job run_once dari _jadwalkan_expiry_sesi_isi — jalan TEPAT
    pas sesi isi-via-DM harusnya habis. Karena dijadwalkan pakai
    chat_id=/user_id=, context.user_data di sini otomatis udah ke-scope ke
    user yang sesi-nya lagi dicek (fitur bawaan PTB JobQueue).

    Kalau sesi ternyata udah diperpanjang lagi (user masih aktif kirim
    pesan/tap tombol) SEBELUM job ini sempat jalan, job ini nge-reschedule
    dirinya sendiri buat waktu sisa yang benar — bukan diam aja — biar tetap
    proaktif ngecek pas sesi itu BENERAN habis nanti."""
    job = context.job
    kode = (job.data or {}).get("kode")
    sesi = context.user_data.get("dm_isi")
    if not sesi or sesi.get("kode") != kode:
        return  # sesi udah diganti/ditutup/beda tiket -> job ini basi, gak ngapa-ngapain

    sisa = sesi["kadaluarsa"] - datetime.utcnow()
    if sisa.total_seconds() > 0:
        _jadwalkan_expiry_sesi_isi(context, job.chat_id, job.user_id, kode, delay=sisa)
        return

    context.user_data.pop("dm_isi", None)
    pesan_id = sesi.get("kartu_pesan_id")
    if pesan_id:
        try:
            await context.bot.edit_message_text(
                chat_id=job.chat_id, message_id=pesan_id,
                text=(
                    f"⌛ *Sesi isi tiket* `{kode}` *sudah tidak aktif* "
                    f"(tidak ada pesan dalam {int(DM_ISI_SESSION_TTL.total_seconds() // 60)} menit terakhir).\n\n"
                    f"Kirim `/status {kode}` lagi lalu tap tombol \"✍️ Isi/Update Tiket\" untuk mengaktifkan kembali."
                ),
                parse_mode="Markdown",
            )
        except Exception:
            pass  # kartu udah kehapus/gak bisa diedit -> gak masalah, sesi tetap ditutup di atas


async def _mulai_sesi_dm_isi(
    update: Update, context: ContextTypes.DEFAULT_TYPE, kode: str, dok_target: str | None = None,
) -> None:
    """Aktifin mode 'isi tiket' di DM ini — dipicu dari tombol "✍️ Isi/Update
    Tiket" (di kartu /status atau /cari). Setelah aktif, pesan
    TEKS/DOKUMEN/FOTO berikutnya di DM ini (gak perlu reply) otomatis
    diproses ke field yang relevan sesuai status tiket saat itu — lihat
    dm_isi_input(). Pakai update.effective_message biar jalan baik dipicu
    dari pesan biasa maupun dari tap tombol (callback query).

    `dok_target` (opsional, "boq"/"kml") dipakai buat langsung nge-set
    target upload dokumen begitu sesi ini aktif — misalnya dari tombol
    "✏️ Edit (Hapus & Upload Ulang)" salah satu field, biar dokumen
    pengganti yang dikirim berikutnya langsung ke field yang benar tanpa
    perlu tap tombol Upload BOQ/KML lagi."""
    balas = update.effective_message.reply_text
    session = get_session()
    try:
        tiket: Ticket | None = session.query(Ticket).filter_by(kode_tiket=kode).first()
    finally:
        session.close()

    if not tiket:
        await balas(f"❌ Tiket `{kode}` tidak ditemukan.", parse_mode="Markdown")
        return

    # Kalau sebelumnya udah ada sesi isi aktif (baik utk tiket yang sama
    # atau beda), bawa kartu_pesan_id-nya ke sesi baru — kartu LAMA-nya
    # bakal dicopot tombolnya, terus dikirim kartu baru terpisah (lihat
    # _ganti_kartu_isi), bukan numpuk kartu baru sambil kartu lama masih
    # ada tombol aktifnya.
    sesi_lama = context.user_data.get("dm_isi")
    sesi = {
        "kode": kode,
        "kadaluarsa": datetime.utcnow() + DM_ISI_SESSION_TTL,
        "kartu_pesan_id": (sesi_lama or {}).get("kartu_pesan_id"),
    }
    if dok_target in ("boq", "kml"):
        sesi["dok_target"] = dok_target
    context.user_data["dm_isi"] = sesi

    # Tombol "🔍 Lihat" / "✏️ Edit (Hapus & Upload Ulang)" buat dokumen yang
    # udah ada isinya SEKARANG udah include langsung di dalam _tampilan_isi_dm
    # (lihat _baris_kelola_dokumen_isi) — jadi ikut nongol lagi tiap kartu
    # isi di-refresh abis simpan, bukan cuma sekali pas sesi ini dimulai.
    teks, kb = _tampilan_isi_dm(tiket, kode, sesi.get("dok_target"))
    await _ganti_kartu_isi(
        context, sesi, update.effective_chat.id,
        f"✉️ *Isi tiket* `{kode}` — {label_status_tampilan(tiket)}\n\n"
        f"{teks}\n\n"
        f"_Sesi aktif {int(DM_ISI_SESSION_TTL.total_seconds() // 60)} menit sejak pesan terakhir._",
        kb,
    )

    # Jadwalkan (ulang) job yang bakal PROAKTIF nandain kartu ini kadaluarsa
    # tepat waktu, gak nunggu user kirim pesan lagi — lihat
    # _jadwalkan_expiry_sesi_isi().
    _jadwalkan_expiry_sesi_isi(context, update.effective_chat.id, update.effective_user.id, kode)


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    is_admin = user.id in ADMIN_USER_IDS
    admin_info = "\n\n🔑 *Mode Admin aktif* — Anda punya akses penuh." if is_admin else ""

    await update.message.reply_text(
        f"👋 Halo, *{user.first_name}*!\n\n"
        f"Selamat datang di *QE Report Bot* 📡\n"
        f"Bot pelaporan Quality Enhancement jaringan fiber optik.\n\n"
        f"Tap tombol *{MENU_LAPOR_TEXT}* di bawah untuk mulai lapor, "
        f"atau ketik /status `<kode>` untuk cek status tiket."
        f"{admin_info}",
        parse_mode="Markdown",
        reply_markup=keyboard_menu_utama(is_admin),
    )


# ─────────────────────────────────────────────────────────────
# /help — Daftar command (beda untuk admin vs user biasa)
# ─────────────────────────────────────────────────────────────

async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    is_admin = update.effective_user.id in ADMIN_USER_IDS

    teks = (
        "🆘 *Bantuan — QE Report Bot*\n\n"
        "*Perintah umum:*\n"
        "/lapor — Buat tiket QE baru (Preventif/Relokasi)\n"
        "/status `<kode>` — Cek status tiket & kelola lewat tombol "
        "(isi kebutuhan material, upload BOQ/KML, progress, dst)\n"
        "/batal — Batalkan percakapan/laporan yang sedang berjalan\n"
        "/start — Pesan sambutan\n"
        "/help — Tampilkan bantuan ini\n"
    )

    if is_admin:
        teks += (
            "\n*Perintah admin:*\n"
            "/cari `<kata kunci>` — Cari tiket (kode/nama/STO)\n"
            "/undo `<kode>` — Balikin status tiket 1 langkah ke belakang (salah pencet/input, minta konfirmasi dulu)\n"
            "/jobstatus — Cek status JobQueue & jadwal reminder/notifikasi pagi\n"
        )
    else:
        teks += (
            "\n💡 Tap tombol *{}* untuk mulai lapor tanpa perlu ketik command."
        ).format(MENU_LAPOR_TEXT)

    await update.message.reply_text(teks, parse_mode="Markdown")


# ─────────────────────────────────────────────────────────────
# Fallback & error handler
# ─────────────────────────────────────────────────────────────

async def unknown_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Pesan tidak dikenal di luar conversation.

    PENTING: handler ini didaftarkan di group terpisah dari dm_isi_input
    (lihat build_app), jadi keduanya bisa sama-sama kepanggil untuk pesan
    yang SAMA. Kalau sesi mode isi-via-DM lagi aktif, dm_isi_input yang
    sudah membalas — handler ini WAJIB diam supaya tidak dobel balasan
    (satu bilang "tidak ada sesi aktif", satu lagi bilang "tersimpan")."""
    sesi = context.user_data.get("dm_isi")
    if sesi and sesi.get("kadaluarsa", datetime.min) >= datetime.utcnow():
        return

    teks = update.message.text or ""
    if teks.startswith("/"):
        await update.message.reply_text(
            "❓ Perintah tidak dikenal. Ketik /help untuk daftar perintah."
        )
    else:
        await update.message.reply_text(
            "ℹ️ Tidak ada sesi aktif untuk pesan ini. Ketik /status `<kode>` untuk membuka "
            "tiket lalu tap \"✍️ Isi/Update Tiket\", atau /help untuk daftar perintah.",
            parse_mode="Markdown",
        )


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.error("Unhandled exception: %s", context.error, exc_info=context.error)


# ─────────────────────────────────────────────────────────────
# Build Application
# ─────────────────────────────────────────────────────────────

def build_app():
    """Rakit semua handler dan kembalikan Application object."""
    app = ApplicationBuilder().token(BOT_TOKEN).post_init(_post_init).build()

    # Reminder tiket nyangkut — butuh JobQueue (extra 'python-telegram-bot[job-queue]',
    # yang nginstall APScheduler). Kalau belum keinstall, app.job_queue = None;
    # bot tetap jalan normal, cuma fitur reminder ini yang mati.
    if app.job_queue is not None:
        app.job_queue.run_repeating(
            _cek_tiket_nyangkut,
            interval=timedelta(minutes=30),
            first=timedelta(minutes=5),
            name="cek_tiket_nyangkut",
        )
        app.job_queue.run_daily(
            _notifikasi_pagi,
            time=time(hour=9, minute=30, tzinfo=WIB),
            name="notifikasi_pagi_930",
        )
        # Sengaja TIDAK ada job susulan/catch-up pas bot baru start/restart
        # lagi — notifikasi pagi cuma jalan tepat jam 09:30 WIB via
        # run_daily di atas, gak ada yang otomatis nembak ulang cuma
        # karena bot habis di-restart siang/sore.
    else:
        logger.warning(
            "JobQueue tidak tersedia — reminder tiket nyangkut otomatis DIMATIKAN. "
            "Install dengan: pip install 'python-telegram-bot[job-queue]' --break-system-packages"
        )

    # Tombol pembatalan (❌ Batalkan Laporan -> konfirmasi Ya/Tidak) tersedia
    # di SEMUA state — supaya user tidak perlu ingat command /batal.
    cancel_handlers = [
        CallbackQueryHandler(cb_batal_tanya, pattern=f"^{CB_BATAL}:tanya$"),
        CallbackQueryHandler(cb_batal_konfirmasi, pattern=f"^{CB_BATAL}:(ya|tidak)$"),
    ]

    # ── ConversationHandler /lapor ────────────────────────────
    conv_lapor = ConversationHandler(
        entry_points=[
            CommandHandler("lapor", lapor_start),
            MessageHandler(filters.Regex(f"^{_re.escape(MENU_LAPOR_TEXT)}$"), lapor_start),
        ],
        states={
            ST_TIPE: [
                CallbackQueryHandler(lapor_tipe, pattern=f"^{CB_TIPE}:"),
                *cancel_handlers,
            ],
            ST_STO: [
                CallbackQueryHandler(lapor_sto, pattern=f"^{CB_STO}:"),
                *cancel_handlers,
            ],
            ST_DATA_TEMPLATE: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, lapor_data_template),
                *cancel_handlers,
            ],
            ST_DATA_KONFIRM: [
                CallbackQueryHandler(lapor_data_konfirmasi, pattern=f"^{CB_DATA_KONFIRM}:"),
                *cancel_handlers,
            ],
            ST_LOKASI: [
                # Native location share
                MessageHandler(filters.LOCATION, lapor_lokasi_native),
                # Fallback: teks
                MessageHandler(filters.TEXT & ~filters.COMMAND, lapor_lokasi_teks),
                *cancel_handlers,
            ],
            # ST_LOKASI_TEKS tidak dipakai secara eksplisit — lapor_lokasi_teks
            # langsung menampilkan keyboard dokumen dan tetap di state yang benar.
            ST_DOKUMEN_JENIS: [
                CallbackQueryHandler(lapor_dokumen_jenis_callback, pattern=f"^{CB_DOKUMEN}:"),
                *cancel_handlers,
            ],
            ST_SUMBER_LAPORAN: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, lapor_sumber_laporan),
                *cancel_handlers,
            ],
            ST_DOKUMEN_UPLOAD: [
                CallbackQueryHandler(lapor_dokumen_selesai_callback, pattern=f"^{CB_SELESAI_DOK}:"),
                CommandHandler("selesai", lapor_dokumen_selesai),
                MessageHandler(filters.Document.ALL | filters.PHOTO, lapor_dokumen_upload),
                *cancel_handlers,
            ],
            ST_FOTO: [
                CallbackQueryHandler(lapor_skip_foto_callback, pattern=f"^{CB_SKIP_FOTO}:"),
                CallbackQueryHandler(lapor_foto_selesai_callback, pattern=f"^{CB_SELESAI_FOTO}:"),
                CommandHandler("skip", lapor_skip_foto),
                CommandHandler("selesai", lapor_foto_selesai),
                MessageHandler(filters.PHOTO, lapor_foto),
                MessageHandler(filters.TEXT & ~filters.COMMAND, lapor_foto),
                *cancel_handlers,
            ],
            ST_KONFIRMASI: [
                CallbackQueryHandler(lapor_konfirmasi, pattern=f"^{CB_KONFIRM}:"),
                *cancel_handlers,
            ],
        },
        fallbacks=[CommandHandler("batal", lapor_batal), *cancel_handlers],
        allow_reentry=True,
    )

    # ── Register handlers ─────────────────────────────────────
    app.add_handler(CommandHandler("start",  cmd_start))
    app.add_handler(CommandHandler("help",   cmd_help))

    # Mode isi-via-DM (lihat _mulai_sesi_dm_isi / dm_isi_input) — didaftarkan
    # di GROUP TERPISAH (bukan group 0 default) biar gak rebutan sama
    # ConversationHandler /lapor atau handler lain buat update yang sama.
    # dm_isi_input sendiri no-op kalau gak ada sesi aktif, jadi aman dobel-cek.
    app.add_handler(
        MessageHandler(
            filters.ChatType.PRIVATE & (filters.TEXT | filters.Document.ALL | filters.PHOTO) & ~filters.COMMAND,
            dm_isi_input,
        ),
        group=1,
    )

    app.add_handler(conv_lapor)
    app.add_handler(CommandHandler("status",  cmd_status))
    app.add_handler(CommandHandler("cari",    cmd_cari))
    app.add_handler(CommandHandler("undo",    cmd_undo))
    app.add_handler(CommandHandler("jobstatus", cmd_jobstatus))

    # Tombol menu utama (keyboard_menu_utama) buat '📊 Cek Status' (admin
    # only — handler-nya sendiri yang cek ADMIN_USER_IDS & no-op diam-diam
    # kalau bukan admin, jaga-jaga kalau tombolnya somehow masih
    # kepencet/ke-cache di HP pelapor biasa) serta '🆘 Bantuan' (reuse
    # langsung cmd_help — gak butuh argumen apa pun).
    app.add_handler(MessageHandler(filters.Regex(f"^{_re.escape(MENU_STATUS_TEXT)}$"), cmd_status_tombol))
    app.add_handler(MessageHandler(filters.Regex(f"^{_re.escape(MENU_BANTUAN_TEXT)}$"), cmd_help))

    # ── Tombol aksi admin di kartu tiket grup broadcast QE ─────
    app.add_handler(CallbackQueryHandler(cb_status_menu,     pattern=f"^{CB_STMENU}$"))
    app.add_handler(CallbackQueryHandler(cb_status_kategori, pattern=f"^{CB_STCAT}:"))
    app.add_handler(CallbackQueryHandler(cb_status_batal,    pattern=f"^{CB_STBATAL}$"))
    app.add_handler(CallbackQueryHandler(cb_noop,             pattern=f"^{CB_NOOP}$"))
    app.add_handler(CallbackQueryHandler(cb_lihat_tiket,   pattern=f"^{CB_LIHAT}:"))
    app.add_handler(CallbackQueryHandler(cb_lanjut_tiket,  pattern=f"^{CB_LANJUT}:"))
    app.add_handler(CallbackQueryHandler(cb_lanjut_boq,    pattern=f"^{CB_LANJUT_BOQ}:"))
    app.add_handler(CallbackQueryHandler(cb_mulai_isi,     pattern=f"^{CB_MULAI_ISI}:"))
    app.add_handler(CallbackQueryHandler(cb_isi_mode,      pattern=f"^{CB_ISI_MODE}:"))
    app.add_handler(CallbackQueryHandler(cb_isi_doktarget, pattern=f"^{CB_ISI_DOKTARGET}:"))
    app.add_handler(CallbackQueryHandler(cb_isi_kembali,   pattern=f"^{CB_ISI_KEMBALI}:"))
    app.add_handler(CallbackQueryHandler(cb_undo_konfirmasi, pattern=f"^{CB_UNDO}:"))
    app.add_handler(CallbackQueryHandler(cb_approve_tiket, pattern=f"^{CB_APPROVE}:"))
    app.add_handler(CallbackQueryHandler(cb_reject_tiket,  pattern=f"^{CB_REJECT}:"))
    app.add_handler(CallbackQueryHandler(cb_close_tiket,   pattern=f"^{CB_CLOSE}:"))
    app.add_handler(CallbackQueryHandler(cb_konfirm_teks_edit, pattern=f"^{CB_KONFIRM_TEKS}:"))
    app.add_handler(CallbackQueryHandler(cb_konfirm_upload,    pattern=f"^{CB_KONFIRM_UPLOAD}:"))
    app.add_handler(CallbackQueryHandler(cb_lihat_dokumen,        pattern=f"^{CB_LIHAT_DOK}:"))
    app.add_handler(CallbackQueryHandler(cb_hapus_dokumen_konfirm, pattern=f"^{CB_HAPUS_DOK_YA}:"))
    app.add_handler(CallbackQueryHandler(cb_hapus_dokumen,        pattern=f"^{CB_HAPUS_DOK}:"))
    app.add_handler(CallbackQueryHandler(cb_lihat_detail,      pattern=f"^{CB_DETAIL}:"))
    app.add_handler(CallbackQueryHandler(cb_kembali_ringkas,   pattern=f"^{CB_RINGKAS}:"))

    # ── Balasan (reply) di grup broadcast QE ───────────────────
    # HARUS didaftarkan SEBELUM unknown_message di bawah, supaya tidak
    # kena "tercegat" duluan oleh catch-all.
    app.add_handler(
        MessageHandler(filters.TEXT & filters.REPLY & ~filters.COMMAND, terima_alasan_reject)
    )
    app.add_handler(
        MessageHandler((filters.PHOTO | filters.Document.ALL) & filters.REPLY, teknisi_upload_reply)
    )

    app.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, unknown_message)
    )
    app.add_error_handler(error_handler)

    return app


# ─────────────────────────────────────────────────────────────
# Entrypoint
# ─────────────────────────────────────────────────────────────

async def _cek_akses_grup(app) -> None:
    """
    Dijalankan sekali saat bot start. Cek apakah bot BENAR-BENAR bisa akses
    BROADCAST_GROUP_ID & PHOTO_GROUP_ID (member/admin di grup itu, ID-nya
    benar, dsb). Kalau tidak, biasanya karena PERSIS INI yang bikin
    "kirim foto ke grup ga muncul" — Telegram nolak kirimannya, dan
    sebelumnya errornya cuma kecatat diam-diam di log.
    """
    bot = app.bot
    for label, chat_id in (("BROADCAST_GROUP_ID", BROADCAST_GROUP_ID), ("PHOTO_GROUP_ID", PHOTO_GROUP_ID)):
        try:
            chat = await bot.get_chat(chat_id)
            member = await bot.get_chat_member(chat_id, bot.id)
            status = member.status
            ok_status = status in ("administrator", "member", "creator")
            logger.info(
                "✅ %s (%s) OK — judul: %r, status bot: %s%s",
                label, chat_id, chat.title, status,
                "" if ok_status else "  ⚠️ status bot mencurigakan, cek lagi",
            )
        except Exception as exc:
            logger.error(
                "❌ %s (%s) GAGAL DIAKSES: %s\n"
                "   -> Kemungkinan penyebab: bot BELUM jadi member/admin di grup ini, "
                "atau nilai %s di .env salah (harus ID negatif grup, mis. -1001234567890).\n"
                "   -> Ini yang bikin kirim dokumen/foto ke grup ini gagal diam-diam.",
                label, chat_id, exc, label,
            )


def main() -> None:
    logger.info("Inisialisasi database...")
    init_db()
    logger.info("Database siap.")

    app = build_app()
    logger.info("QE Bot berjalan. Tekan Ctrl+C untuk berhenti.")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()