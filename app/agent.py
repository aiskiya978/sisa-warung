import os
import csv
import json
import urllib.request
import urllib.parse
from datetime import datetime, timezone, timedelta

# Zona waktu WIB (UTC+7)
WIB = timezone(timedelta(hours=7))


def get_wib_now():
    return datetime.now(WIB)


def get_impact_log_path():
    # Otomatis pakai /tmp jika di Vercel (read-only filesystem), atau folder lokal jika di laptop
    if os.environ.get('VERCEL') or os.environ.get('VERCEL_ENV'):
        return '/tmp/impact_log.csv'
    base_dir = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base_dir, 'impact_log.csv')


# ==============================================================================
# TAHAP A: TOOLS READ-ONLY (TASK DECOMPOSITION UNTUK ANALISIS PASAR)
# ==============================================================================

def cek_profil_warung(cursor, seller_id):
    cursor.execute(
        "SELECT id, name, whatsapp_number, address, zone FROM sellers WHERE id = %s",
        (seller_id,)
    )
    return cursor.fetchone()


def cek_kompetitor_zona(cursor, zone, exclude_food_id):
    cursor.execute(
        """
        SELECT f.id, f.title, f.original_price, f.discount_price, f.stock, s.name AS warung_name
        FROM foods f
        JOIN sellers s ON f.seller_id = s.id
        WHERE s.zone = %s AND f.stock > 0 AND f.id != %s
        """,
        (zone, exclude_food_id)
    )
    return cursor.fetchall()


def cek_potensi_pembeli(cursor, zone):
    cursor.execute("SELECT COUNT(*) AS total_buyers FROM buyers")
    buyers_row = cursor.fetchone()
    total_buyers = buyers_row['total_buyers'] if buyers_row else 0

    cursor.execute(
        """
        SELECT COUNT(*) AS completed_orders
        FROM orders o
        JOIN foods f ON o.food_id = f.id
        JOIN sellers s ON f.seller_id = s.id
        WHERE s.zone = %s AND o.status = 'completed'
        """,
        (zone,)
    )
    orders_row = cursor.fetchone()
    completed_orders = orders_row['completed_orders'] if orders_row else 0

    return {
        'total_buyers': total_buyers,
        'completed_orders_in_zone': completed_orders
    }


# ==============================================================================
# REASONING ENGINE: MENYUSUN KEPUTUSAN & MENYIMPAN STATUS PENDING (HITL)
# ==============================================================================

def analyze_and_propose_action(conn, food_id, seller_id):
    """
    Dipanggil otomatis setelah penjual menambahkan menu sisa.
    Melakukan investigasi 3 sumber data, menyusun alasan (reasoning),
    dan menyimpan draf aksi dengan status PENDING di tabel agent_actions.
    """
    cursor = conn.cursor(dictionary=True)

    # Ambil detail makanan yang baru diinput
    cursor.execute("SELECT * FROM foods WHERE id = %s AND seller_id = %s", (food_id, seller_id))
    food = cursor.fetchone()
    if not food:
        cursor.close()
        return None

    # 1. Jalankan 3 Tools Read-Only (Task Decomposition)
    seller = cek_profil_warung(cursor, seller_id)
    if not seller:
        cursor.close()
        return None

    zone = seller['zone']
    competitors = cek_kompetitor_zona(cursor, zone, food_id)
    demand = cek_potensi_pembeli(cursor, zone)

    # 2. Kalkulasi metrik waktu, diskon, dan kompetisi harga
    now_wib = get_wib_now()
    hour_wib = now_wib.hour
    time_str = now_wib.strftime('%H:%M')

    orig_price = food['original_price']
    disc_price = food['discount_price']
    stock = food['stock']
    discount_pct = round(((orig_price - disc_price) / orig_price) * 100) if orig_price > 0 else 0

    is_closing_rush = (hour_wib >= 19 or hour_wib < 4)

    if competitors:
        avg_comp_price = round(sum(c['discount_price'] for c in competitors) / len(competitors))
        comp_count = len(competitors)
    else:
        avg_comp_price = None
        comp_count = 0

    # 3. Reasoning & Penentuan Saran Harga (Dynamic Pricing)
    suggested_price = None
    reasons = []

    if is_closing_rush:
        reasons.append(f"Waktu sudah pukul {time_str} WIB (jam kritis menjelang tutup warung) dengan sisa {stock} porsi.")
    else:
        reasons.append(f"Menu diposting pukul {time_str} WIB dengan stok {stock} porsi di area {zone}.")

    if comp_count > 0:
        reasons.append(f"Terdeteksi {comp_count} menu aktif lain di area {zone} dengan rata-rata harga Rp {avg_comp_price:,}.".replace(",", "."))
        if disc_price > avg_comp_price and discount_pct < 40:
            raw_suggest = max(int(avg_comp_price * 0.9), int(orig_price * 0.5))
            suggested_price = (raw_suggest // 500) * 500
            if suggested_price >= disc_price:
                suggested_price = None
            else:
                reasons.append(
                    f"Harga Rp {disc_price:,} (diskon {discount_pct}%) masih di atas rata-rata zona. "
                    f"Disarankan turun ke Rp {suggested_price:,} agar segera diserbu mahasiswa.".replace(",", ".")
                )
        else:
            reasons.append(
                f"Harga Rp {disc_price:,} (diskon {discount_pct}%) sudah sangat kompetitif di area {zone}.".replace(",", ".")
            )
    else:
        reasons.append(f"Belum ada kompetitor aktif di area {zone} saat ini—peluang besar menjadi pilihan utama.")
        if is_closing_rush and stock >= 5 and discount_pct < 35:
            raw_suggest = int(orig_price * 0.6)
            suggested_price = (raw_suggest // 500) * 500
            if suggested_price < disc_price:
                reasons.append(
                    f"Karena stok cukup banyak ({stock} porsi) di jam malam, disarankan promo kilat Rp {suggested_price:,}.".replace(",", ".")
                )
            else:
                suggested_price = None

    reasons.append(
        f"Tercatat {demand['total_buyers']} akun mahasiswa terdaftar & {demand['completed_orders_in_zone']} transaksi sukses di area {zone}."
    )

    reasoning_text = " ".join(reasons)

    # 4. Susun Draf Pesan Siaran Telegram (Siap di-copy ke grup WhatsApp mahasiswa)
    final_price_preview = suggested_price if suggested_price else disc_price
    final_disc_pct = round(((orig_price - final_price_preview) / orig_price) * 100) if orig_price > 0 else discount_pct
    default_app_url = "https://" + "sisa-warung.vercel.app"
    app_url = os.environ.get('APP_BASE_URL', default_app_url)

    wa_clean = ''.join(filter(str.isdigit, seller.get('whatsapp_number') or ''))
    if wa_clean.startswith('0'):
        wa_clean = '62' + wa_clean[1:]

    broadcast_message = (
        f"🚨 *FLASH DEAL SISA WARUNG — AREA {zone.upper()}* 🚨\n\n"
        f"🍱 *{food['title']}*\n"
        f"🏪 Warung: {seller['name']}\n"
        f"📍 Alamat: {seller['address']}\n"
        f"💰 Harga: ~Rp {orig_price:,}~ ➡️ *Rp {final_price_preview:,}* (Hemat {final_disc_pct}%!)\n"
        f"📦 Sisa Stok: *{stock} porsi*\n"
        f"💵 Pembayaran: *Bayar di Tempat (Cash on Pickup)*\n\n"
        f"👉 Pesan sekarang sebelum habis:\n{app_url}\n"
    ).replace(",", ".")

    if wa_clean:
        wa_link = "https://" + "wa.me/" + wa_clean
        broadcast_message += f"📲 Tanya penjual via WA: {wa_link}\n"

    broadcast_message += "\n_(Silakan teruskan/copy info ini ke grup WA kos atau kelasmu!)_"

    # 5. Simpan ke tabel agent_actions dengan status PENDING
    cursor.execute(
        """
        INSERT INTO agent_actions
        (food_id, seller_id, reasoning_text, suggested_price, broadcast_message, target_zone, status)
        VALUES (%s, %s, %s, %s, %s, %s, 'PENDING')
        """,
        (food_id, seller_id, reasoning_text, suggested_price, broadcast_message, zone)
    )
    conn.commit()
    action_id = cursor.lastrowid
    cursor.close()
    return action_id


# ==============================================================================
# TAHAP C: EKSEKUSI AKSI TERPROGRAM (SETELAH PERSETUJUAN PENJUAL)
# ==============================================================================

def update_food_priority(cursor, food_id, apply_suggested_price=False, suggested_price=None):
    badge_label = "Flash Deal AI" if (apply_suggested_price and suggested_price) else "Rekomendasi AI"

    if apply_suggested_price and suggested_price:
        cursor.execute(
            """
            UPDATE foods
            SET discount_price = %s, is_featured = 1, agent_badge = %s
            WHERE id = %s
            """,
            (suggested_price, badge_label, food_id)
        )
    else:
        cursor.execute(
            """
            UPDATE foods
            SET is_featured = 1, agent_badge = %s
            WHERE id = %s
            """,
            (badge_label, food_id)
        )


def trigger_telegram_webhook(message_text):
    bot_token = os.environ.get('TELEGRAM_BOT_TOKEN', '').strip()
    channel_id = os.environ.get('TELEGRAM_CHANNEL_ID', '').strip()

    if not bot_token or not channel_id:
        return False, "TELEGRAM_BOT_TOKEN atau TELEGRAM_CHANNEL_ID belum diatur di .env / Vercel."

    url = "https://" + "api.telegram.org/bot" + bot_token + "/sendMessage"
    payload = {
        'chat_id': channel_id,
        'text': message_text,
        'parse_mode': 'Markdown',
        'disable_web_page_preview': False
    }

    data = urllib.parse.urlencode(payload).encode('utf-8')
    req = urllib.request.Request(url, data=data, method='POST')

    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            result = json.loads(resp.read().decode('utf-8'))
            if result.get('ok'):
                return True, "Berhasil terkirim ke Channel Telegram."
            return False, f"Telegram menolak pesan: {result}"
    except Exception as e:
        return False, f"Gagal menghubungi Telegram API: {str(e)}"


def write_impact_report(action_data, food_data):
    log_path = get_impact_log_path()
    file_exists = os.path.exists(log_path)

    now_str = get_wib_now().strftime('%Y-%m-%d %H:%M:%S WIB')
    saved_portions = food_data['stock']
    potential_savings_rp = (food_data['original_price'] - food_data['discount_price']) * saved_portions

    with open(log_path, mode='a', newline='', encoding='utf-8') as f:
        writer = csv.writer(f)
        if not file_exists:
            writer.writerow([
                'timestamp', 'action_id', 'food_id', 'menu_title',
                'target_zone', 'saved_portions', 'student_savings_rp'
            ])
        writer.writerow([
            now_str,
            action_data['id'],
            food_data['id'],
            food_data['title'],
            action_data['target_zone'],
            saved_portions,
            potential_savings_rp
        ])
    return log_path


def execute_approved_action(conn, action_id, seller_id, apply_suggested_price=True):
    """
    Dijalankan saat penjual menekan tombol 'Setujui & Jalankan Agen'.
    Mengeksekusi 3 aksi terprogram:
    1. Update database foods (is_featured = 1, agent_badge, & harga baru jika ada)
    2. Kirim broadcast ke Telegram Channel via HTTP POST
    3. Tulis catatan penyelamatan pangan ke file impact_log.csv
    """
    cursor = conn.cursor(dictionary=True)
    cursor.execute(
        "SELECT * FROM agent_actions WHERE id = %s AND seller_id = %s AND status = 'PENDING'",
        (action_id, seller_id)
    )
    action = cursor.fetchone()
    if not action:
        cursor.close()
        return False, "Rekomendasi aksi tidak ditemukan atau sudah diproses."

    # 1. Update tabel foods
    update_food_priority(
        cursor,
        action['food_id'],
        apply_suggested_price=apply_suggested_price,
        suggested_price=action['suggested_price']
    )

    # Ambil data foods terbaru setelah diupdate untuk keperluan laporan
    cursor.execute("SELECT * FROM foods WHERE id = %s", (action['food_id'],))
    food = cursor.fetchone()

    # 2. Tembak Webhook Telegram Channel
    tg_ok, tg_msg = trigger_telegram_webhook(action['broadcast_message'])

    # 3. Tulis file laporan CSV
    if food:
        write_impact_report(action, food)

    # 4. Tandai status APPROVED di tabel agent_actions
    cursor.execute(
        "UPDATE agent_actions SET status = 'APPROVED', executed_at = NOW() WHERE id = %s",
        (action_id,)
    )
    conn.commit()
    cursor.close()

    if tg_ok:
        return True, "Agen AI berhasil memprioritaskan menu di katalog, menyiarkan ke Channel Telegram, dan mencatat laporan dampak!"
    return True, f"Menu berhasil diprioritaskan di katalog & dicatat ke CSV, namun info Telegram: {tg_msg}"
