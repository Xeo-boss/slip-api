import os
import hashlib
import secrets
import sqlite3
import requests
from flask import Flask, request, jsonify
from flask_cors import CORS

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
app = Flask(__name__)

# เปิดรับการเชื่อมต่อข้ามโดเมน (จาก Netlify) แบบเต็มรูปแบบ
CORS(app, resources={r"/*": {"origins": "*"}}, supports_credentials=False)

# ==============================================================================
# ⚙️ การตั้งค่า Environment Variables จาก Render
# ==============================================================================
DB_PATH = os.path.join(BASE_DIR, "transactions.db")

TEST_MODE = os.environ.get("TEST_MODE", "true").strip().lower() == "true"
SLIPOK_BRANCH_ID = os.environ.get("SLIPOK_BRANCH_ID", "").strip()
SLIPOK_API_KEY = os.environ.get("SLIPOK_API_KEY", "").strip()
EXPECTED_RECEIVER_NAME = os.environ.get("EXPECTED_RECEIVER_NAME", "").strip()


# ==============================================================================
# 🗄️ จัดการฐานข้อมูล SQL (ตาราง transactions ตามสัญญากลางที่ 3)
# ==============================================================================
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


@app.after_request
def add_cors_headers(response):
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    return response


# ==============================================================================
# 🔍 ระบบตรวจสอบสลิปกับ SlipOK API (Production)
# ==============================================================================
def verify_slip_authenticity(image_bytes, filename, content_type, expected_amount):
    # โหมดทดสอบ (เมื่อ TEST_MODE=true)
    if TEST_MODE:
        file_hash = hashlib.sha256(image_bytes).hexdigest()[:24]
        return True, f"TEST_{file_hash}", expected_amount, "ชำระเงินสำเร็จ (โหมดทดสอบ)"

    # ตรวจสอบว่าตั้งค่า Branch ID และ API Key ใน Render ครบหรือยัง
    if not SLIPOK_BRANCH_ID or not SLIPOK_API_KEY:
        return False, None, 0.0, "ระบบหลังบ้านยังไม่ได้ตั้งค่า SLIPOK_BRANCH_ID หรือ SLIPOK_API_KEY"

    try:
        url = f"https://api.slipok.com/api/line/apikey/{SLIPOK_BRANCH_ID}"
        headers = {
            "x-authorization": SLIPOK_API_KEY
        }
        mime_type = content_type if content_type else "image/jpeg"
        files = {
            "files": (filename or "slip.jpg", image_bytes, mime_type)
        }
        # log=true เพื่อให้ SlipOK เช็กบัญชีผู้รับที่ผูกไว้กับสาขา และป้องกันสลิปซ้ำให้อัตโนมัติ
        data = {
            "log": "true"
        }

        response = requests.post(url, headers=headers, files=files, data=data, timeout=20)
        res_json = response.json()

        # กรณี SlipOK แจ้งว่าไม่ผ่าน (เช่น สลิปซ้ำ, ผิดบัญชี, สลิปปลอม, ธนาคารดีเลย์)
        if response.status_code != 200 or not res_json.get("success"):
            error_code = res_json.get("code")
            api_msg = res_json.get("message", "")

            if error_code == 1012:
                return False, None, 0.0, "สลิปนี้ถูกใช้งานไปแล้ว (ตรวจพบสลิปซ้ำในระบบ)"
            elif error_code == 1014:
                return False, None, 0.0, "บัญชีผู้รับเงินในสลิปไม่ตรงกับบัญชีของร้าน"
            elif error_code == 1010:
                return False, None, 0.0, api_msg or "สลิปจากธนาคารนี้ต้องรอตรวจสอบสักครู่ กรุณากดยืนยันอีกครั้งใน 1-2 นาที"
            elif error_code in (1006, 1007, 1008, 1011):
                return False, None, 0.0, "ไม่พบ QR Code ตรวจสอบสลิป หรือสลิปไม่ถูกต้อง"
            else:
                return False, None, 0.0, api_msg or "สลิปไม่ถูกต้อง หรือไม่สามารถตรวจสอบกับธนาคารได้"

        # ดึงข้อมูลจากสลิปที่ผ่านการตรวจสอบจากธนาคารแล้ว
        slip_data = res_json.get("data", {})
        trans_ref = str(slip_data.get("transRef", "")).strip()
        amount = float(slip_data.get("amount", 0))

        receiver_info = slip_data.get("receiver", {})
        receiver_display = str(receiver_info.get("displayName", ""))
        receiver_eng = str(receiver_info.get("name", ""))

        if not trans_ref:
            return False, None, 0.0, "ไม่พบเลขอ้างอิงรายการ (transRef) ในสลิป"

        # ตรวจสอบยอดเงินต้องไม่น้อยกว่า 20.00 บาท
        if amount < expected_amount:
            return False, None, amount, f"ยอดเงินไม่ครบ {expected_amount:.2f} บาท (ยอดที่โอนคือ {amount:.2f} บาท)"

        # ตรวจสอบชื่อบัญชีผู้รับเพิ่มเติม (หากมีการตั้งค่า EXPECTED_RECEIVER_NAME ใน Render)
        if EXPECTED_RECEIVER_NAME:
            target_name = EXPECTED_RECEIVER_NAME.lower()
            if (target_name not in receiver_display.lower()) and (target_name not in receiver_eng.lower()):
                return False, None, amount, "ชื่อบัญชีผู้รับเงินในสลิปไม่ตรงกับบัญชีของร้าน"

        return True, trans_ref, amount, "ชำระเงินสำเร็จ"

    except requests.Timeout:
        return False, None, 0.0, "การเชื่อมต่อระบบตรวจสลิปใช้เวลานานเกินไป กรุณากดยืนยันใหม่อีกครั้ง"
    except Exception:
        return False, None, 0.0, "ระบบตรวจสลิปขัดข้อง กรุณาลองใหม่อีกครั้ง"


# ==============================================================================
# 🔌 API Endpoints (ตรงตามสัญญากลางที่ 2)
# ==============================================================================
@app.route('/', methods=['GET'])
def health_check():
    return jsonify({
        "status": "online",
        "service": "b3-backend",
        "test_mode": TEST_MODE,
        "slipok_configured": bool(SLIPOK_BRANCH_ID and SLIPOK_API_KEY)
    }), 200


@app.route('/api/verify-payment', methods=['POST', 'OPTIONS'])
def api_verify_payment():
    if request.method == 'OPTIONS':
        return jsonify({"status": "ok"}), 200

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
        image_bytes,
        slip_file.filename,
        slip_file.content_type,
        expected_amount
    )

    if not is_valid or not trans_ref:
        return jsonify({
            "status": "error",
            "message": msg or "สลิปนี้ถูกใช้งานไปแล้ว หรือยอดเงินไม่ครบ 20 บาท"
        }), 400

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


@app.route('/api/consume-token', methods=['POST', 'OPTIONS'])
def api_consume_token():
    if request.method == 'OPTIONS':
        return jsonify({"status": "ok"}), 200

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
