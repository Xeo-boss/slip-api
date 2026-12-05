import os
import hashlib
import secrets
import sqlite3
import requests
from flask import Flask, request, jsonify
from flask_cors import CORS

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
app = Flask(__name__)
CORS(app)

DB_PATH = os.path.join(BASE_DIR, "transactions.db")

# ตั้งค่าผ่าน Environment Variables บน Render (ค่าเริ่มต้นคือโหมดทดสอบ)
TEST_MODE = os.environ.get("TEST_MODE", "true").lower() == "true"
SLIPOK_BRANCH_ID = os.environ.get("SLIPOK_BRANCH_ID", "")
SLIPOK_API_KEY = os.environ.get("SLIPOK_API_KEY", "")
EXPECTED_RECEIVER_NAME = os.environ.get("EXPECTED_RECEIVER_NAME", "")

def get_db_connection():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS transactions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            trans_ref VARCHAR(100) NOT NULL UNIQUE,
            amount DECIMAL(10, 2) NOT NULL,
            download_token VARCHAR(128) NOT NULL UNIQUE,
            is_used BOOLEAN NOT NULL DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    conn.commit()
    conn.close()

init_db()

def verify_slip_authenticity(image_bytes, filename, expected_amount):
    # โหมดทดสอบ: สร้างรหัสอ้างอิงจากลายนิ้วมือไฟล์รูป (รูปเดิมอัปโหลดซ้ำไม่ได้)
    if TEST_MODE:
        file_hash = hashlib.sha256(image_bytes).hexdigest()[:24]
        return True, f"TEST_{file_hash}", expected_amount, "ชำระเงินสำเร็จ (โหมดทดสอบ)"

    # โหมดใช้งานจริง: ส่งรูปสลิปตรงไปที่ API ตรวจสลิปธนาคาร (SlipOK)
    try:
        url = f"https://slipok.com{SLIPOK_BRANCH_ID}"
        headers = {"x-authorization": SLIPOK_API_KEY}
        files = {"files": (filename, image_bytes, "image/jpeg")}
        data = {"log": "true"}

        response = requests.post(url, headers=headers, files=files, data=data, timeout=15)
        res_json = response.json()

        if response.status_code != 200 or not res_json.get("success"):
            return False, None, 0.0, "สลิปไม่ถูกต้อง หรือไม่พบข้อมูลการโอนเงิน"

        slip_data = res_json.get("data", {})
        trans_ref = slip_data.get("transRef")
        amount = float(slip_data.get("amount", 0))
        receiver_name = slip_data.get("receiver", {}).get("displayName", "")

        if amount < expected_amount:
            return False, None, amount, f"ยอดเงินไม่ครบ {expected_amount:.2f} บาท"

        if EXPECTED_RECEIVER_NAME and EXPECTED_RECEIVER_NAME not in receiver_name:
            return False, None, amount, "ชื่อบัญชีผู้รับเงินไม่ตรงกับบัญชีของร้าน"

        return True, trans_ref, amount, "ชำระเงินสำเร็จ"

    except Exception:
        return False, None, 0.0, "ระบบตรวจสลิปขัดข้อง กรุณาลองใหม่อีกครั้ง"

@app.route('/', methods=['GET'])
def health_check():
    return jsonify({"status": "online", "service": "b3-backend", "test_mode": TEST_MODE}), 200

@app.route('/api/verify-payment', methods=['POST'])
def api_verify_payment():
    if 'slip_image' not in request.files:
        return jsonify({"status": "error", "message": "กรุณาอัปโหลดรูปสลิปโอนเงิน"}), 400

    slip_file = request.files['slip_image']
    if slip_file.filename == '':
        return jsonify({"status": "error", "message": "ไม่พบไฟล์รูปภาพสลิป"}), 400

    try:
        expected_amount = float(request.form.get('expected_amount', 20.00))
    except ValueError:
        expected_amount = 20.00

    image_bytes = slip_file.read()
    is_valid, trans_ref, actual_amount, msg = verify_slip_authenticity(
        image_bytes, slip_file.filename, expected_amount
    )

    if not is_valid or not trans_ref:
        return jsonify({"status": "error", "message": msg}), 400

    download_token = secrets.token_urlsafe(32)
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute('''
            INSERT INTO transactions (trans_ref, amount, download_token, is_used)
            VALUES (?, ?, ?, 0)
        ''', (trans_ref, actual_amount, download_token))
        conn.commit()

        return jsonify({
            "status": "success",
            "download_token": download_token,
            "message": "ชำระเงินสำเร็จ"
        }), 200

    except sqlite3.IntegrityError:
        return jsonify({
            "status": "error",
            "message": "สลิปนี้ถูกใช้งานไปแล้ว หรือยอดเงินไม่ครบ 20 บาท"
        }), 400
    finally:
        conn.close()

@app.route('/api/consume-token', methods=['POST'])
def api_consume_token():
    data = request.get_json(silent=True)
    if not data or not data.get('download_token'):
        return jsonify({"status": "error", "message": "ไม่พบรหัสยืนยันการดาวน์โหลด"}), 400

    token = str(data['download_token']).strip()
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute('SELECT id, is_used FROM transactions WHERE download_token = ?', (token,))
        row = cursor.fetchone()

        if not row:
            return jsonify({"status": "error", "message": "รหัสดาวน์โหลดไม่ถูกต้อง"}), 404

        if row['is_used'] == 1:
            return jsonify({"status": "error", "message": "สิทธิ์การดาวน์โหลดนี้ถูกใช้ไปแล้ว"}), 403

        cursor.execute('UPDATE transactions SET is_used = 1 WHERE id = ?', (row['id'],))
        conn.commit()

        return jsonify({"status": "ok"}), 200
    finally:
        conn.close()

if __name__ == '__main__':
    port = int(os.environ.get("PORT", 5000))
    app.run(host='0.0.0.0', port=port)
