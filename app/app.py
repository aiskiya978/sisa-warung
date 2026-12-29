import os
import sys
import time
import bcrypt
import base64
import mysql.connector
from dotenv import load_dotenv
from flask import Flask, render_template, request, redirect, url_for, session, flash
from werkzeug.utils import secure_filename

sys.path.append(os.path.dirname(os.path.abspath(__file__)))
from agent import analyze_and_propose_action, execute_approved_action

load_dotenv()

app = Flask(__name__)
app.secret_key = os.getenv("SECRET_KEY", "sisawarung_campusbite_secret_key")

if os.environ.get('VERCEL') or os.environ.get('VERCEL_ENV'):
    UPLOAD_FOLDER = '/tmp/uploads'
else:
    UPLOAD_FOLDER = os.path.join(app.root_path, 'static', 'uploads')

os.makedirs(UPLOAD_FOLDER, exist_ok=True)
app.config['UPLOAD_FOLDER'] = UPLOAD_FOLDER

ZONES = ['PGA', 'Sukabirus', 'Sukapura', 'Adhyaksa', 'Other']
ALLOWED_EXTENSIONS = {'png', 'jpg', 'jpeg', 'webp', 'gif'}

DB_CONFIG = {
    "host": os.getenv("DB_HOST", "127.0.0.1"),
    "port": int(os.getenv("DB_PORT", 3306)),
    "user": os.getenv("DB_USER", ""),
    "password": os.getenv("DB_PASSWORD", ""),
    "database": os.getenv("DB_NAME", "db_sisawarung")
}

def get_db():
    return mysql.connector.connect(**DB_CONFIG)

def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS

def encode_image_to_base64(image_file):
    if not image_file or image_file.filename == '':
        return None
    if not allowed_file(image_file.filename):
        return 'INVALID'
    mime_type = image_file.mimetype or 'image/jpeg'
    encoded = base64.b64encode(image_file.read()).decode('utf-8')
    return f"data:{mime_type};base64,{encoded}"

def hash_password(plain_password):
    return bcrypt.hashpw(plain_password.encode('utf-8'), bcrypt.gensalt()).decode('utf-8')

def verify_password(plain_password, stored_hash):
    if not stored_hash:
        return False
    if stored_hash.startswith(('$2b$', '$2a$', '$2y$')):
        return bcrypt.checkpw(plain_password.encode('utf-8'), stored_hash.encode('utf-8'))
    return plain_password == stored_hash


# --- AUTENTIKASI ---
@app.route('/register', defaults={'role': 'buyer'}, methods=['GET', 'POST'])
@app.route('/register/<role>', methods=['GET', 'POST'])
def register(role):
    if role not in ('buyer', 'seller'):
        role = 'buyer'

    if request.method == 'POST':
        role = request.form.get('role', role)
        if role not in ('buyer', 'seller'):
            role = 'buyer'

        name = request.form.get('name', '').strip()
        email = request.form.get('email', '').strip().lower()
        whatsapp = request.form.get('whatsapp_number', '').strip()
        password = request.form.get('password', '')
        confirm_password = request.form.get('confirm_password', '')

        if not name or not email or not password:
            flash('Semua kolom wajib harus diisi.', 'danger')
            return redirect(url_for('register', role=role))

        if password != confirm_password:
            flash('Konfirmasi password tidak cocok! Silakan ketik ulang password 2x dengan benar.', 'danger')
            return redirect(url_for('register', role=role))

        conn = get_db()
        cursor = conn.cursor(dictionary=True)

        cursor.execute("SELECT id FROM buyers WHERE email = %s", (email,))
        in_buyers = cursor.fetchone()
        cursor.execute("SELECT id FROM sellers WHERE email = %s", (email,))
        in_sellers = cursor.fetchone()

        if in_buyers or in_sellers:
            cursor.close()
            conn.close()
            flash('Email sudah terdaftar. Silakan login.', 'danger')
            return redirect(url_for('login'))

        hashed_pw = hash_password(password)

        if role == 'seller':
            address = request.form.get('address', '').strip()
            zone = request.form.get('zone', 'Other').strip()
            if not whatsapp or not address:
                cursor.close()
                conn.close()
                flash('Nomor WhatsApp dan alamat warung wajib diisi untuk penjual.', 'danger')
                return redirect(url_for('register', role='seller'))
            if zone not in ZONES:
                zone = 'Other'

            cursor.execute(
                """
                INSERT INTO sellers (name, email, whatsapp_number, address, zone, password)
                VALUES (%s, %s, %s, %s, %s, %s)
                """,
                (name, email, whatsapp, address, zone, hashed_pw)
            )
        else:
            cursor.execute(
                """
                INSERT INTO buyers (name, email, whatsapp_number, password)
                VALUES (%s, %s, %s, %s)
                """,
                (name, email, whatsapp if whatsapp else None, hashed_pw)
            )

        conn.commit()
        cursor.close()
        conn.close()

        flash('Registrasi berhasil! Silakan login.', 'success')
        return redirect(url_for('login'))

    return render_template('register.html', role=role, zones=ZONES)

@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        email = request.form.get('email', '').strip().lower()
        password = request.form.get('password', '')

        conn = get_db()
        cursor = conn.cursor(dictionary=True)

        cursor.execute("SELECT * FROM buyers WHERE email = %s", (email,))
        buyer = cursor.fetchone()
        if buyer and verify_password(password, buyer['password']):
            cursor.close()
            conn.close()
            session.clear()
            session['user_id'] = buyer['id']
            session['name'] = buyer['name']
            session['role'] = 'buyer'
            return redirect(url_for('catalog'))

        cursor.execute("SELECT * FROM sellers WHERE email = %s", (email,))
        seller = cursor.fetchone()
        if seller and verify_password(password, seller['password']):
            cursor.close()
            conn.close()
            session.clear()
            session['user_id'] = seller['id']
            session['name'] = seller['name']
            session['role'] = 'seller'
            return redirect(url_for('dashboard_seller'))

        cursor.close()
        conn.close()
        flash('Email atau password salah.', 'danger')

    return render_template('login.html')

@app.route('/logout')
def logout():
    session.clear()
    return redirect(url_for('catalog'))


# --- KATALOG & KERANJANG ---
@app.route('/', endpoint='index')
@app.route('/catalog', endpoint='catalog')
def catalog():
    selected_zone = request.args.get('zone', '').strip()

    conn = get_db()
    cursor = conn.cursor(dictionary=True)

    query = """
        SELECT f.*, s.name AS seller_name, s.zone AS seller_zone, s.address AS seller_address
        FROM foods f
        JOIN sellers s ON f.seller_id = s.id
        WHERE f.stock > 0
    """
    params = []
    if selected_zone and selected_zone in ZONES:
        query += " AND s.zone = %s"
        params.append(selected_zone)
    query += " ORDER BY f.is_featured DESC, f.id DESC"

    cursor.execute(query, tuple(params))
    foods = cursor.fetchall()

    for item in foods:
        if item['original_price'] > 0:
            item['discount_percent'] = round(
                ((item['original_price'] - item['discount_price']) / item['original_price']) * 100
            )
        else:
            item['discount_percent'] = 0

    raw_cart = session.get('cart', {})
    clean_cart = {}
    cart_total_items = 0
    cart_total_price = 0
    cart_details = []

    if raw_cart:
        ids = [int(k) for k in raw_cart.keys() if str(k).isdigit()]
        if ids:
            placeholders = ','.join(['%s'] * len(ids))
            cursor.execute(
                f"""
                SELECT f.*, s.name AS seller_name, s.zone AS seller_zone, s.address AS seller_address
                FROM foods f
                JOIN sellers s ON f.seller_id = s.id
                WHERE f.id IN ({placeholders}) AND f.stock > 0
                """,
                tuple(ids)
            )
            for f in cursor.fetchall():
                requested_qty = int(raw_cart.get(str(f['id']), 0))
                valid_qty = min(requested_qty, f['stock'])
                if valid_qty > 0:
                    clean_cart[str(f['id'])] = valid_qty
                    subtotal = f['discount_price'] * valid_qty
                    cart_total_items += valid_qty
                    cart_total_price += subtotal
                    cart_details.append({**f, 'qty': valid_qty, 'subtotal': subtotal})

    if session.get('role') == 'buyer':
        session['cart'] = clean_cart
        session.modified = True

    cursor.close()
    conn.close()

    return render_template(
        'catalog.html',
        foods=foods,
        zones=ZONES,
        selected_zone=selected_zone,
        cart_total_items=cart_total_items,
        cart_total_price=cart_total_price,
        cart_details=cart_details
    )

@app.route('/cart/add/<int:food_id>', methods=['POST'])
def add_to_cart(food_id):
    if session.get('role') != 'buyer':
        flash('Silakan login sebagai pembeli terlebih dahulu.', 'warning')
        return redirect(url_for('login'))

    conn = get_db()
    cursor = conn.cursor(dictionary=True)
    cursor.execute("SELECT id, title, stock FROM foods WHERE id = %s", (food_id,))
    food = cursor.fetchone()
    cursor.close()
    conn.close()

    if not food or food['stock'] <= 0:
        flash('Stok makanan sudah habis.', 'danger')
        return redirect(url_for('catalog'))

    cart = session.get('cart', {})
    key = str(food_id)
    current_qty = int(cart.get(key, 0))

    if current_qty + 1 > food['stock']:
        flash(f"Maksimal pembelian untuk {food['title']} adalah {food['stock']} porsi sesuai stok tersedia.", 'warning')
        return redirect(url_for('catalog'))

    cart[key] = current_qty + 1
    session['cart'] = cart
    session.modified = True
    return redirect(url_for('catalog'))

@app.route('/cart/update/<int:food_id>/<action>', methods=['POST'])
def update_cart(food_id, action):
    if session.get('role') != 'buyer':
        return redirect(url_for('login'))

    cart = session.get('cart', {})
    key = str(food_id)
    if key not in cart:
        return redirect(url_for('catalog'))

    if action == 'dec':
        if cart[key] > 1:
            cart[key] -= 1
        else:
            del cart[key]
    elif action == 'inc':
        conn = get_db()
        cursor = conn.cursor(dictionary=True)
        cursor.execute("SELECT stock FROM foods WHERE id = %s", (food_id,))
        food = cursor.fetchone()
        cursor.close()
        conn.close()

        if food and cart[key] + 1 <= food['stock']:
            cart[key] += 1
        else:
            flash('Jumlah sudah mencapai batas maksimal stok.', 'warning')

    session['cart'] = cart
    session.modified = True
    return redirect(url_for('catalog'))

@app.route('/cart/clear', methods=['POST'])
def clear_cart():
    session.pop('cart', None)
    return redirect(url_for('catalog'))


@app.route('/checkout', methods=['POST'])
def checkout():
    if session.get('role') != 'buyer':
        return redirect(url_for('login'))

    cart = session.get('cart', {})
    if not cart:
        return redirect(url_for('catalog'))

    conn = get_db()
    cursor = conn.cursor(dictionary=True)

    orders_created = 0
    for food_id_str, qty in cart.items():
        if not str(food_id_str).isdigit():
            continue
        food_id = int(food_id_str)
        qty = int(qty)

        cursor.execute("SELECT * FROM foods WHERE id = %s", (food_id,))
        food = cursor.fetchone()
        if food and food['stock'] >= qty and qty > 0:
            total_price = food['discount_price'] * qty
            new_stock = food['stock'] - qty
            cursor.execute(
                """
                INSERT INTO orders (food_id, buyer_id, quantity, total_price, status)
                VALUES (%s, %s, %s, %s, 'pending')
                """,
                (food_id, session['user_id'], qty, total_price)
            )
            cursor.execute("UPDATE foods SET stock = %s WHERE id = %s", (new_stock, food_id))
            orders_created += 1

    conn.commit()
    cursor.close()
    conn.close()

    session.pop('cart', None)
    if orders_created > 0:
        flash('Pesanan berhasil dibuat! Silakan ambil dan bayar di warung.', 'success')
        return redirect(url_for('my_orders'))

    flash('Stok item di keranjang sudah habis sebelum checkout.', 'warning')
    return redirect(url_for('catalog'))

@app.route('/my-orders')
def my_orders():
    if session.get('role') != 'buyer':
        return redirect(url_for('login'))

    conn = get_db()
    cursor = conn.cursor(dictionary=True)

    cursor.execute(
        """
        SELECT o.*, f.title, f.discount_price,
               s.id AS seller_id, s.name AS warung_name, s.address AS warung_address,
               s.zone AS warung_zone, s.whatsapp_number AS seller_phone
        FROM orders o
        JOIN foods f ON o.food_id = f.id
        JOIN sellers s ON f.seller_id = s.id
        WHERE o.buyer_id = %s AND o.status = 'pending'
        ORDER BY o.id DESC
        """,
        (session['user_id'],)
    )
    pending_rows = cursor.fetchall()

    grouped_pending = {}
    for row in pending_rows:
        sid = row['seller_id']
        if sid not in grouped_pending:
            grouped_pending[sid] = {
                'warung_name': row['warung_name'],
                'warung_address': row['warung_address'],
                'warung_zone': row['warung_zone'],
                'seller_phone': row['seller_phone'],
                'items': [],
                'total_bayar': 0
            }
        grouped_pending[sid]['items'].append(row)
        grouped_pending[sid]['total_bayar'] += row['total_price']

    cursor.execute(
        """
        SELECT o.*, f.title, s.name AS warung_name, s.zone AS warung_zone
        FROM orders o
        JOIN foods f ON o.food_id = f.id
        JOIN sellers s ON f.seller_id = s.id
        WHERE o.buyer_id = %s AND o.status = 'completed'
        ORDER BY o.id DESC
        """,
        (session['user_id'],)
    )
    history_orders = cursor.fetchall()

    cursor.close()
    conn.close()
    return render_template('my_orders.html', grouped_pending=grouped_pending, history_orders=history_orders)


# --- DASHBOARD PENJUAL ---
@app.route('/dashboard/seller', methods=['GET', 'POST'])
def dashboard_seller():
    if session.get('role') != 'seller':
        return redirect(url_for('catalog'))

    seller_id = session['user_id']
    conn = get_db()
    cursor = conn.cursor(dictionary=True)

    cursor.execute("SELECT * FROM sellers WHERE id = %s", (seller_id,))
    seller_info = cursor.fetchone()

    if request.method == 'POST':
        title = request.form.get('title', '').strip()
        description = request.form.get('description', '').strip()

        try:
            original_price = int(request.form.get('original_price', 0))
            discount_price = int(request.form.get('discount_price', 0))
            stock = int(request.form.get('stock', 1))
        except ValueError:
            cursor.close()
            conn.close()
            flash('Harga dan stok harus berupa angka yang valid.', 'danger')
            return redirect(url_for('dashboard_seller'))

        if not title or original_price <= 0 or discount_price < 0:
            cursor.close()
            conn.close()
            flash('Nama makanan dan harga wajib diisi dengan benar.', 'danger')
            return redirect(url_for('dashboard_seller'))

        if discount_price > original_price:
            cursor.close()
            conn.close()
            flash('Harga diskon tidak boleh lebih besar dari harga asli.', 'danger')
            return redirect(url_for('dashboard_seller'))

        if stock < 1:
            cursor.close()
            conn.close()
            flash('Stok minimal adalah 1 porsi.', 'danger')
            return redirect(url_for('dashboard_seller'))

        image_result = encode_image_to_base64(request.files.get('image'))
        if image_result == 'INVALID':
            cursor.close()
            conn.close()
            flash('Format gambar harus PNG, JPG, JPEG, WEBP, atau GIF.', 'danger')
            return redirect(url_for('dashboard_seller'))
        image_filename = image_result

        cursor.execute(
            """
            INSERT INTO foods (seller_id, title, description, original_price, discount_price, stock, image)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            """,
            (seller_id, title, description, original_price, discount_price, stock, image_filename)
        )
        conn.commit()
        new_food_id = cursor.lastrowid

        analyze_and_propose_action(conn, new_food_id, seller_id)

        cursor.close()
        conn.close()
        flash('Produk berhasil ditambahkan! Asisten AI telah menyiapkan rekomendasi promosi di bawah.', 'success')
        return redirect(url_for('dashboard_seller'))

    cursor.execute(
        """
        SELECT a.*, f.title AS food_title, f.original_price, f.discount_price, f.stock
        FROM agent_actions a
        JOIN foods f ON a.food_id = f.id
        WHERE a.seller_id = %s AND a.status = 'PENDING'
        ORDER BY a.created_at DESC
        """,
        (seller_id,)
    )
    pending_actions = cursor.fetchall()

    cursor.execute(
        """
        SELECT f.*, s.name AS warung_name, s.zone
        FROM foods f
        JOIN sellers s ON f.seller_id = s.id
        WHERE f.seller_id = %s
        ORDER BY f.id DESC
        """,
        (seller_id,)
    )
    my_foods = cursor.fetchall()
    for item in my_foods:
        if item['original_price'] > 0:
            item['discount_percent'] = round(
                ((item['original_price'] - item['discount_price']) / item['original_price']) * 100
            )
        else:
            item['discount_percent'] = 0

    cursor.execute(
        """
        SELECT o.*, f.title, b.name AS buyer_name, b.whatsapp_number AS buyer_phone
        FROM orders o
        JOIN foods f ON o.food_id = f.id
        JOIN buyers b ON o.buyer_id = b.id
        WHERE f.seller_id = %s AND o.status = 'pending'
        ORDER BY o.id DESC
        """,
        (seller_id,)
    )
    pending_orders = cursor.fetchall()

    cursor.execute(
        """
        SELECT o.*, f.title, b.name AS buyer_name, b.whatsapp_number AS buyer_phone
        FROM orders o
        JOIN foods f ON o.food_id = f.id
        JOIN buyers b ON o.buyer_id = b.id
        WHERE f.seller_id = %s AND o.status = 'completed'
        ORDER BY o.id DESC
        """,
        (seller_id,)
    )
    completed_orders = cursor.fetchall()

    cursor.close()
    conn.close()
    return render_template(
        'dashboard_seller.html',
        seller_info=seller_info,
        pending_actions=pending_actions,
        my_foods=my_foods,
        pending_orders=pending_orders,
        completed_orders=completed_orders
    )

@app.route('/order/complete/<int:order_id>', methods=['POST'])
def complete_order(order_id):
    if session.get('role') != 'seller':
        return redirect(url_for('catalog'))

    conn = get_db()
    cursor = conn.cursor()
    cursor.execute(
        """
        UPDATE orders o
        JOIN foods f ON o.food_id = f.id
        SET o.status = 'completed'
        WHERE o.id = %s AND f.seller_id = %s
        """,
        (order_id, session['user_id'])
    )
    conn.commit()
    cursor.close()
    conn.close()
    flash('Pesanan ditandai sudah diambil!', 'success')
    return redirect(url_for('dashboard_seller'))


@app.route('/food/edit/<int:food_id>', methods=['POST'])
def edit_food(food_id):
    if session.get('role') != 'seller':
        return redirect(url_for('catalog'))

    seller_id = session['user_id']
    conn = get_db()
    cursor = conn.cursor(dictionary=True)

    cursor.execute("SELECT * FROM foods WHERE id = %s AND seller_id = %s", (food_id, seller_id))
    food = cursor.fetchone()
    if not food:
        cursor.close()
        conn.close()
        flash('Produk tidak ditemukan atau Anda tidak memiliki akses.', 'danger')
        return redirect(url_for('dashboard_seller'))

    title = request.form.get('title', '').strip()
    description = request.form.get('description', '').strip()
    try:
        original_price = int(request.form.get('original_price', 0))
        discount_price = int(request.form.get('discount_price', 0))
        stock = int(request.form.get('stock', 0))
    except ValueError:
        cursor.close()
        conn.close()
        flash('Harga dan stok harus berupa angka yang valid.', 'danger')
        return redirect(url_for('dashboard_seller'))

    if not title or original_price <= 0 or discount_price <= 0:
        cursor.close()
        conn.close()
        flash('Nama makanan dan harga wajib diisi dengan benar.', 'danger')
        return redirect(url_for('dashboard_seller'))

    if discount_price > original_price:
        cursor.close()
        conn.close()
        flash('Harga diskon tidak boleh lebih mahal dari harga asli.', 'danger')
        return redirect(url_for('dashboard_seller'))

    if stock < 0:
        cursor.close()
        conn.close()
        flash('Stok tidak boleh kurang dari 0.', 'danger')
        return redirect(url_for('dashboard_seller'))

    image_result = encode_image_to_base64(request.files.get('image'))
    if image_result == 'INVALID':
        cursor.close()
        conn.close()
        flash('Format gambar harus PNG, JPG, JPEG, WEBP, atau GIF.', 'danger')
        return redirect(url_for('dashboard_seller'))
    image_filename = image_result if image_result is not None else food['image']

    cursor.execute(
        """
        UPDATE foods
        SET title = %s, description = %s, original_price = %s, discount_price = %s, stock = %s, image = %s
        WHERE id = %s AND seller_id = %s
        """,
        (title, description, original_price, discount_price, stock, image_filename, food_id, seller_id)
    )
    conn.commit()
    cursor.close()
    conn.close()

    flash('Perubahan produk makanan berhasil disimpan!', 'success')
    return redirect(url_for('dashboard_seller'))

@app.route('/food/delete/<int:food_id>', methods=['POST'])
def delete_food(food_id):
    if session.get('role') != 'seller':
        return redirect(url_for('catalog'))

    seller_id = session['user_id']
    conn = get_db()
    cursor = conn.cursor(dictionary=True)

    cursor.execute("SELECT * FROM foods WHERE id = %s AND seller_id = %s", (food_id, seller_id))
    food = cursor.fetchone()
    if not food:
        cursor.close()
        conn.close()
        flash('Produk tidak ditemukan atau Anda tidak memiliki akses.', 'danger')
        return redirect(url_for('dashboard_seller'))

    cursor.execute("SELECT COUNT(*) AS total FROM orders WHERE food_id = %s", (food_id,))
    order_count = cursor.fetchone()['total']

    if order_count > 0:
        cursor.execute("UPDATE foods SET stock = 0 WHERE id = %s AND seller_id = %s", (food_id, seller_id))
        conn.commit()
        flash('Produk memiliki riwayat pesanan, sehingga stok diatur ke 0 (disembunyikan dari katalog).', 'warning')
    else:
        if food['image'] and not food['image'].startswith('data:'):
            img_path = os.path.join(app.config['UPLOAD_FOLDER'], food['image'])
            if os.path.exists(img_path):
                os.remove(img_path)
        cursor.execute("DELETE FROM foods WHERE id = %s AND seller_id = %s", (food_id, seller_id))
        conn.commit()
        flash('Produk makanan berhasil dihapus.', 'success')

    cursor.close()
    conn.close()
    return redirect(url_for('dashboard_seller'))


# --- HUMAN-IN-THE-LOOP (HITL) AGEN AI ---
@app.route('/agent/approve/<int:action_id>', methods=['POST'])
def approve_agent_action(action_id):
    if session.get('role') != 'seller':
        return redirect(url_for('catalog'))

    seller_id = session['user_id']
    apply_price = request.form.get('apply_suggested_price') == '1'

    conn = get_db()
    success, message = execute_approved_action(
        conn, action_id, seller_id, apply_suggested_price=apply_price
    )
    conn.close()

    flash(message, 'success' if success else 'danger')
    return redirect(url_for('dashboard_seller'))

@app.route('/agent/reject/<int:action_id>', methods=['POST'])
def reject_agent_action(action_id):
    if session.get('role') != 'seller':
        return redirect(url_for('catalog'))

    seller_id = session['user_id']
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE agent_actions SET status = 'REJECTED' WHERE id = %s AND seller_id = %s AND status = 'PENDING'",
        (action_id, seller_id)
    )
    conn.commit()
    cursor.close()
    conn.close()

    flash('Rekomendasi Asisten AI diabaikan.', 'info')
    return redirect(url_for('dashboard_seller'))

if __name__ == '__main__':
    app.run(debug=True, port=5001)
