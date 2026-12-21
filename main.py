from flask import Flask, render_template, request, redirect, url_for, session, jsonify, make_response
from supabase import create_client
from collections import defaultdict
from datetime import datetime
from functools import wraps
import os
import time
import requests
import urllib.parse
import base64
import json
from google import genai
from google.genai import types

app = Flask(__name__)

# تحديد الحد الأقصى لحجم البيانات المسموح به بـ 32 ميغابايت
app.config['MAX_CONTENT_LENGTH'] = 32 * 1024 * 1024

# إعداد متغيرات البيئة (يدعم الحروف الصغيرة والكبيرة مع إزالة الفراغات)
app.secret_key = (
    os.environ.get("flask_secret_key")
    or os.environ.get("FLASK_SECRET_KEY")
    or os.environ.get("SECRET_KEY")
    or "fallback_dev_key"
).strip()

supabase_url = (os.environ.get("supabase_url") or os.environ.get("SUPABASE_URL") or "").strip()
supabase_key = (os.environ.get("supabase_key") or os.environ.get("SUPABASE_KEY") or "").strip()
gemini_api_key = (os.environ.get("gemini_api_key") or os.environ.get("GEMINI_API_KEY") or "").strip()

# إعداد Supabase و Gemini
supabase = create_client(supabase_url, supabase_key)
client = genai.Client(api_key=gemini_api_key)

# --- المعالج التلقائي للعملة ---
@app.context_processor
def inject_currency():
    company_code = session.get('company_code')
    if company_code:
        try:
            res = supabase.table('settings').select("currency").eq("company_code", company_code).single().execute()
            if res.data:
                return dict(currency=res.data.get('currency', ''))
        except Exception:
            pass
    return dict(currency='da')

# --- الدوال المساعدة ---

def get_product_from_db(product_id):
    try:
        res = supabase.table("inventory").select("*").eq("id", product_id).single().execute()
        return res.data if res.data else None
    except Exception:
        return None

# --- دالة خاصة حصرياً بولايات موقع سهيلة (من جدول algeria_wilayas) ---
def get_souhila_wilayas_from_db():
    try:
        res = supabase.table("algeria_wilayas").select("*").order("id").execute()
        wilayas = res.data if res.data else []

        for w in wilayas:
            w['home_price'] = w.get('souhila_home_price', 0)
            w['office_price'] = w.get('souhila_office_price', 0)

        return wilayas
    except Exception as e:
        print("error fetching souhila wilayas:", e)
        return []

# --- دالة أسعار الشحن الخاصة بلوحة التحكم والتجار (من جدول shipping_rates) ---
def get_wilayas_from_db():
    try:
        res = supabase.table("shipping_rates").select("*").order("id").execute()
        return res.data if res.data else []
    except Exception as e:
        print("error fetching shipping rates:", e)
        return []

def send_telegram_alert(product_name, company_name, company_code=""):
    try:
        if company_code:
            res_settings = supabase.table("settings").select("telegram_token, telegram_chat_id").eq("company_code", company_code).execute()
            if res_settings.data:
                s = res_settings.data[0]
                token, chat_id = s.get('telegram_token'), s.get('telegram_chat_id')
                if token and chat_id:
                    message = (
                        f"🚨 تنبيه نفاذ المخزون!\n\n"
                        f"🏪 المحل / المتجر: {company_name}\n"
                        f"📦 المنتج الذي نفد: {product_name}\n\n"
                        f"⚠️ لقد نفذت كمية هذا المنتج تماماً من المخزون!"
                    )
                    url = f"https://api.telegram.org/bot{token}/sendMessage?chat_id={chat_id}&text={requests.utils.quote(message)}"
                    requests.get(url, timeout=15)
                    return
    except Exception as e:
        print("telegram error:", e)

def send_telegram_alert_by_token(token, chat_id, message):
    if not token or not chat_id:
        return False
    try:
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        params = {"chat_id": chat_id, "text": message}
        response = requests.get(url, params=params, timeout=15)
        return response.status_code == 200
    except Exception:
        return False

def send_telegram_receipt(bot_token: str, chat_id: str, caption: str, receipt_file) -> bool:
    if not bot_token or not chat_id or not receipt_file or not receipt_file.filename:
        return False

    try:
        receipt_file.stream.seek(0)
        url = f"https://api.telegram.org/bot{bot_token}/sendPhoto"
        files = {
            "photo": (
                receipt_file.filename,
                receipt_file.stream,
                receipt_file.mimetype or "image/jpeg",
            )
        }
        data = {
            "chat_id": str(chat_id),
            "caption": caption[:1024],
        }
        resp = requests.post(url, data=data, files=files, timeout=25)
        return resp.ok
    except Exception as e:
        print("telegram receipt error:", e)
        return False

def send_order_alert(token, chat_id, message, order_id):
    if not token or not chat_id:
        return False
    try:
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        keyboard = {
            "inline_keyboard": [[
                {"text": "✅ تم التحضير", "callback_data": f"status_done_{order_id}"},
                {"text": "❌ لم يتم التحضير", "callback_data": f"status_pending_{order_id}"}
            ]]
        }
        payload = {
            "chat_id": chat_id,
            "text": message,
            "reply_markup": keyboard
        }
        response = requests.post(url, json=payload, timeout=15)
        return response.status_code == 200
    except Exception:
        return False

def get_products_by_shop_name(shop_name):
    try:
        shop_name_decoded = urllib.parse.unquote(shop_name).strip()
        settings = supabase.table("settings").select("company_code").ilike("company_name", shop_name_decoded).execute()
        if not settings.data:
            return []
        company_code = settings.data[0]['company_code']
        products = supabase.table("inventory").select("*").eq("company_id_text", company_code).execute()
        return products.data
    except Exception:
        return []

def get_products_by_shop(shop_name):
    return get_products_by_shop_name(shop_name)

def get_wilayas():
    return get_wilayas_from_db()

def send_telegram_by_token(token, chat_id, message):
    return send_telegram_alert_by_token(token, chat_id, message)

def login_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'company_code' not in session:
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorated_function

# --- المسارات الأساسية ---

@app.route('/favicon.ico')
def favicon():
    return '', 204

@app.route('/')
def home():
    return redirect(url_for('login'))

@app.route('/go/<path:shop_hint>')
def smart_shop_entry(shop_hint):
    hint = urllib.parse.unquote(shop_hint).strip()
    try:
        shops = supabase.table("settings").select("company_code, company_name").execute().data or []
    except Exception:
        shops = []

    matched = next(
        (s for s in shops if (s.get("company_code") or "").lower() == hint.lower()
         or (s.get("company_name") or "").strip().lower() == hint.lower()),
        None
    )

    if not matched and shops and gemini_api_key:
        prompt = (
            f"Match the user hint '{hint}' to the closest shop from this JSON list:\n"
            f"{json.dumps(shops, ensure_ascii=False)}\n"
            f"Return ONLY the exact company_code, or NONE."
        )
        try:
            resp = client.models.generate_content(
                model="gemini-2.5-flash",
                contents=prompt
            )
            code = (resp.text or "").strip()
            matched = next((s for s in shops if s.get("company_code") == code), None)
        except Exception as e:
            print("ai shop match error:", e)

    if not matched:
        return "لم يتم العثور على المحل المطلوب.", 404

    session["current_shop_name"] = matched.get("company_name")
    session["current_store2_name"] = matched.get("company_name")
    session["company_code"] = matched.get("company_code")

    table_num = (request.args.get("table") or "").strip()
    if table_num:
        session["table_number"] = table_num

    return redirect(url_for('shop'))

@app.route('/qr-tables')
@login_required
def qr_tables():
    company_code = session.get('company_code')
    shop_name = company_code

    try:
        res = supabase.table("settings").select("company_name").eq("company_code", company_code).execute()
        if res.data and res.data[0].get("company_name"):
            shop_name = res.data[0]["company_name"]
    except Exception:
        pass

    base_url = request.host_url.rstrip('/')
    tables = []
    for num in range(1, 41):
        encoded_shop = urllib.parse.quote(str(shop_name).strip())
        target_url = f"{base_url}/go/{encoded_shop}?table={num}"
        qr_img_url = (
            "https://api.qrserver.com/v1/create-qr-code/"
            f"?size=220x220&data={urllib.parse.quote(target_url, safe='')}"
        )
        tables.append({
            "number": num,
            "url": target_url,
            "qr_url": qr_img_url
        })

    return render_template('qr_tables.html', shop_name=shop_name, tables=tables)

@app.route('/souhila')
def souhila_home():
    settings = {}
    try:
        settings_response = supabase.table('site_settings').select('*').execute()
        if settings_response.data:
            for item in settings_response.data:
                settings[item.get('key')] = item.get('value')
    except Exception:
        pass

    courses_res = supabase.table('souhila_courses').select('*').execute()
    courses = courses_res.data if courses_res.data else []

    return render_template('souhila.html', settings=settings, courses=courses)

@app.route('/souhila-checkout/<int:course_id>')
def souhila_checkout(course_id):
    rates = get_souhila_wilayas_from_db()
    course_res = supabase.table('souhila_courses').select('*').eq('id', course_id).single().execute()
    selected_course = course_res.data if course_res.data else None

    settings_res = supabase.table('site_settings').select('*').execute()
    settings = {item.get('key'): item.get('value') for item in settings_res.data} if settings_res.data else {}

    return render_template(
        'souhila_checkout.html',
        rates=rates,
        course=selected_course,
        settings=settings,
        payment_ccp=settings.get('payment_ccp', '007999990012345678'),
        payment_key=settings.get('payment_key', '42'),
        payment_holder=settings.get('payment_holder', 'سهيلة'),
    )

@app.route('/admin', methods=['GET', 'POST'])
def admin():
    msg = None

    if request.method == 'POST':
        form_type = request.form.get('form_type')

        try:
            if form_type == 'settings_update':
                phone = request.form.get('phone')
                whatsapp = request.form.get('whatsapp')
                email = request.form.get('email')
                map_url = request.form.get('map_url')
                telegram_token = request.form.get('telegram_token')
                telegram_chat_id = request.form.get('telegram_chat_id')
                payment_ccp = request.form.get('payment_ccp', '').strip()
                payment_key = request.form.get('payment_key', '').strip()
                payment_holder = request.form.get('payment_holder', '').strip()

                supabase.table('site_settings').upsert([
                    {'key': 'phone', 'value': phone},
                    {'key': 'whatsapp', 'value': whatsapp},
                    {'key': 'email', 'value': email},
                    {'key': 'map_url', 'value': map_url},
                    {'key': 'telegram_token', 'value': telegram_token},
                    {'key': 'telegram_chat_id', 'value': telegram_chat_id},
                    {'key': 'payment_ccp', 'value': payment_ccp},
                    {'key': 'payment_key', 'value': payment_key},
                    {'key': 'payment_holder', 'value': payment_holder},
                ], on_conflict='key').execute()

                msg = "تم حفظ التعديلات بنجاح!"

            elif form_type == 'add_course':
                title = (request.form.get('course_title') or '').strip()
                desc = (request.form.get('course_desc') or '').strip()
                raw_price = (request.form.get('course_price') or '0').replace(',', '.').strip()
                price = float(raw_price) if raw_price else 0.0

                image_file = request.files.get('course_image')
                image_url = ""
                upload_warning = ""

                if image_file and image_file.filename:
                    img_binary = image_file.read()
                    if len(img_binary) > 5 * 1024 * 1024:
                        msg = "حجم الصورة كبير جداً (الحد الأقصى 5MB)."
                    else:
                        ext = os.path.splitext(image_file.filename)[1].lower()
                        if ext not in ['.jpg', '.jpeg', '.png', '.webp', '.gif']:
                            ext = ".jpg"
                        path = f"courses/{int(time.time())}{ext}"
                        content_type = image_file.mimetype or "image/jpeg"
                        try:
                            supabase.storage.from_("products").upload(
                                path,
                                img_binary,
                                {"content-type": content_type, "x-upsert": "true"}
                            )
                            pub = supabase.storage.from_("products").get_public_url(path)
                            if isinstance(pub, dict):
                                image_url = pub.get("publicUrl") or pub.get("public_url") or ""
                            else:
                                image_url = str(pub or "")
                        except Exception as storage_err:
                            print("course image upload error:", storage_err)
                            encoded = base64.b64encode(img_binary).decode("utf-8")
                            image_url = f"data:{content_type};base64,{encoded}"
                            upload_warning = ""

                if not msg:
                    res_ins = supabase.table('souhila_courses').insert({
                        'title': title,
                        'description': desc,
                        'price': price,
                        'image': image_url,
                        'company_code': 'souhila'
                    }).execute()
                    if res_ins.data:
                        msg = "تمت إضافة الدورة بنجاح!" + upload_warning
                    else:
                        msg = "لم يتم حفظ الدورة (تحققي من صلاحيات RLS على جدول souhila_courses)."

            elif form_type == 'delete_course':
                course_id = request.form.get('course_id')
                supabase.table('souhila_courses').delete().eq('id', course_id).execute()
                msg = "formation supprimée avec succès !"

        except Exception as e:
            print(f"critical error in admin post: {e}")
            msg = f"erreur de sauvegarde: {str(e)}"

    settings_response = supabase.table('site_settings').select('*').execute()
    settings = {item.get('key'): item.get('value') for item in settings_response.data} if settings_response.data else {}

    courses_response = supabase.table('souhila_courses').select('*').execute()
    courses = courses_response.data if courses_response.data else []

    orders_response = supabase.table('orders_souhila').select('*').order('id', desc=True).execute()
    orders = orders_response.data if orders_response.data else []

    rates = get_souhila_wilayas_from_db()

    return render_template('admin.html', settings=settings, courses=courses, orders=orders, rates=rates, msg=msg)

@app.route('/delete_souhila_order/<int:order_id>', methods=['POST'])
def delete_souhila_order(order_id):
    try:
        supabase.table("orders_souhila").delete().eq("id", order_id).execute()
    except Exception as e:
        print("error deleting souhila order:", e)
    return redirect(url_for('admin'))

@app.route('/update_souhila_delivery_price', methods=['POST'])
def update_souhila_delivery_price():
    data = request.json if request.is_json else request.form
    row_id = data.get('id')
    new_office = data.get('office_price')
    new_home = data.get('home_price')

    if not row_id:
        return jsonify({"status": "error", "message": "id missing"}), 400

    try:
        supabase.table("algeria_wilayas").update({
            "souhila_office_price": float(new_office or 0),
            "souhila_home_price": float(new_home or 0)
        }).eq("id", int(row_id)).execute()
        return jsonify({"status": "success"})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500

@app.route('/cart')
def cart_page():
    return render_template('cart.html')

@app.route('/checkout_cart')
def checkout_cart_page():
    rates = get_wilayas_from_db()
    return render_template('checkout.html', rates=rates, is_cart=True)

@app.route('/checkout/<int:product_id>')
def checkout(product_id):
    rates = get_wilayas_from_db()
    jordan_res = supabase.table("jordan_rates").select("*").execute()
    jordan_rates = jordan_res.data if jordan_res.data else []
    product = get_product_from_db(product_id)

    if product:
        company_code = product.get('company_id_text')
        if company_code:
            settings_res = supabase.table("settings").select("company_name").eq("company_code", company_code).execute()
            if settings_res.data:
                session['current_shop_name'] = settings_res.data[0].get('company_name')

    return render_template('checkout.html', product=product, rates=rates, jordan_rates=jordan_rates)

@app.route('/submit-souhila-order', methods=['POST'])
def submit_souhila_order():
    customer_name = request.form.get('customer_name')
    customer_last_name = request.form.get('customer_last_name', '')
    full_name = f"{customer_name} {customer_last_name}".strip()

    phone = request.form.get('phone')
    telegram_link = (request.form.get('telegram_link') or '').strip()
    country = request.form.get('country', 'algeria')

    baladiya = (
        request.form.get('baladiya') or
        request.form.get('baladia') or
        request.form.get('municipality') or
        request.form.get('city') or
        "غير محددة"
    )

    address = request.form.get('address', '')
    delivery_type = request.form.get('delivery_type')
    delivery_price = float(request.form.get('delivery_price', 0) or 0)
    quantity_ordered = int(request.form.get('quantity', 1) or 1)

    selected_color = request.form.get('selected_color', '')
    selected_size = request.form.get('selected_size', '')
    receipt_file = request.files.get('receipt')

    cart_raw = request.form.get('cart_data', '')
    cart_data = []

    if cart_raw and cart_raw != '[]':
        try:
            cart_data = json.loads(cart_raw)
        except Exception:
            cart_data = []

    product_id = request.form.get('product_id')
    if not cart_data and product_id:
        single_product = get_product_from_db(product_id)
        if single_product:
            cart_data = [single_product]

    base_price = sum(float(item.get('price', 0) or 0) * int(item.get('quantity', 1) or 1) for item in cart_data)
    total_price = base_price + delivery_price

    wilaya = request.form.get('wilaya')
    region_name = wilaya
    try:
        w_res = supabase.table("algeria_wilayas").select("wilaya_name").eq("id", wilaya).single().execute()
        if w_res.data and w_res.data.get('wilaya_name'):
            region_name = w_res.data.get('wilaya_name')
    except Exception:
        pass

    main_product_id = cart_data[0].get('id') if cart_data else (int(product_id) if product_id else None)
    product_names_str = ", ".join([f"{item.get('name', item.get('title', 'منتج'))} (x{item.get('quantity', 1)})" for item in cart_data])

    order_data = {
        "customer_name": full_name,
        "customer_phone": phone,
        "telegram_link": telegram_link,
        "product_name": product_names_str[:450],
        "quantity": quantity_ordered,
        "total_price": total_price,
        "status": "قيد الانتظار",
        "state": region_name,
        "baladiya": baladiya,
        "delivery_type": delivery_type,
        "delivery_price": delivery_price,
        "product_id": main_product_id,
        "color": selected_color,
        "size": selected_size
    }

    try:
        supabase.table("orders_souhila").insert(order_data).execute()
    except Exception as e:
        print(f"error inserting souhila order: {e}")

    try:
        t_res = supabase.table('site_settings').select('*').in_('key', ['telegram_token', 'telegram_chat_id']).execute()
        s_map = {item['key']: item['value'] for item in t_res.data} if t_res.data else {}
        t_token = s_map.get('telegram_token')
        t_chat_id = s_map.get('telegram_chat_id')
        if t_token and t_chat_id:
            msg_text = (
                f"🛒 طلبية جديدة (موقع سهيلة)!\n"
                f"👤 الاسم: {full_name}\n"
                f"📞 الهاتف: {phone}\n"
                f"✈️ التليجرام: {telegram_link if telegram_link else 'غير محدد'}\n"
                f"📦 الدورات/المنتجات: {product_names_str}\n"
                f"🎨 اللون: {selected_color if selected_color else 'غير محدد'}\n"
                f"👕 المقاس: {selected_size if selected_size else 'غير محدد'}\n"
                f"📍 المنطقة/الولاية: {region_name}\n"
                f"🏘️ البلدية: {baladiya}\n"
                f"🚚 التوصيل: {delivery_type}\n"
                f"💰 المجموع الكلي: {total_price} دج"
            )
            if receipt_file and receipt_file.filename:
                sent_photo = send_telegram_receipt(t_token, t_chat_id, msg_text, receipt_file)
                if not sent_photo:
                    send_telegram_alert_by_token(t_token, t_chat_id, msg_text + "\n⚠️ تعذر إرفاق صورة الوصل.")
            else:
                send_telegram_alert_by_token(t_token, t_chat_id, msg_text)
    except Exception as err:
        print("telegram souhila alert error:", err)

    return """
    <!doctype html>
    <html lang="ar" dir="rtl">
    <head>
        <meta charset="utf-8">
        <title>تم الطلب بنجاح</title>
        <style>
            body { font-family: tahoma, sans-serif; background-color: #f4f7f6; text-align: center; padding-top: 50px; margin: 0; }
            .card { background: white; max-width: 400px; margin: auto; padding: 30px; border-radius: 10px; box-shadow: 0px 4px 10px rgba(0,0,0,0.1); }
            p { color: #555; font-size: 16px; }
            .btn { display: inline-block; margin-top: 20px; background: #007bff; color: white; padding: 10px 20px; text-decoration: none; border-radius: 5px; font-weight: bold; }
        </style>
    </head>
    <body>
        <div class="card">
             <p>شكراً لثقتكم بنا، تم استلام طلبكم ووصل الدفع وسيتم التواصل معكم قريباً.</p>
            <a href="/souhila" class="btn">🔙 العودة إلى الموقع</a>
        </div>
    </body>
    </html>
    """

@app.route('/submit-order', methods=['POST'])
def submit_order():
    is_json_req = request.is_json
    payload = request.get_json(silent=True) or request.form

    customer_name = payload.get('customer_name')
    customer_last_name = payload.get('customer_last_name', '')
    full_name = f"{customer_name or ''} {customer_last_name or ''}".strip()

    phone = payload.get('phone')
    country = payload.get('country', 'algeria')

    baladiya = (
        payload.get('baladiya') or
        payload.get('baladia') or
        payload.get('municipality') or
        payload.get('city') or
        "غير محددة"
    )

    address = payload.get('address', '')
    delivery_type = payload.get('delivery_type')
    delivery_price = float(payload.get('delivery_price', 0) or 0)
    quantity_ordered = int(payload.get('quantity', 1) or 1)

    addons_text = str(payload.get('addons_text') or '').strip()
    addons_price = float(payload.get('addons_price', 0) or 0)

    order_type = payload.get('order_type', 'delivery')
    table_number = payload.get('table_number', '')

    cart_raw = payload.get('cart_data', '[]')
    cart_items = []

    if isinstance(cart_raw, list):
        parsed_cart = cart_raw
    elif cart_raw and cart_raw != '[]':
        try:
            parsed_cart = json.loads(cart_raw)
        except Exception:
            parsed_cart = []
    else:
        parsed_cart = []

    for item in parsed_cart:
        cart_items.append({
            'id': item.get('id') or item.get('product_id'),
            'name': str(item.get('name', 'منتج'))[:50],
            'quantity': int(item.get('quantity', 1) or 1),
            'price': float(item.get('price', 0) or 0),
            'color': str(item.get('color', 'غير محدد'))[:20],
            'size': str(item.get('size', 'غير محدد'))[:20]
        })

    product_id_single = payload.get('product_id')
    if not cart_items and product_id_single:
        single_product = get_product_from_db(product_id_single)
        if single_product:
            cart_items = [{
                'id': single_product.get('id'),
                'name': str(single_product.get('name', 'منتج'))[:50],
                'quantity': quantity_ordered,
                'price': float(single_product.get('price', 0) or 0),
                'color': str(payload.get('selected_color', 'غير محدد'))[:20],
                'size': str(payload.get('selected_size', 'غير محدد'))[:20]
            }]

    products_summary = []
    total_products_price = 0

    for item in cart_items:
        product_price = float(item.get('price', 0) or 0)
        quantity = int(item.get('quantity', 1) or 1)
        item_total = product_price * quantity
        total_products_price += item_total
        products_summary.append(f"📦 {item.get('name')} (الكمية: {quantity}) | السعر: {item_total} دج")

    if not products_summary and payload.get('product_summary'):
        products_summary.append(str(payload.get('product_summary')))

    grand_total = total_products_price + addons_price + delivery_price
    if is_json_req and total_products_price == 0 and payload.get('total_price'):
        try:
            grand_total = float(str(payload.get('total_price')).split()[0])
        except Exception:
            pass

    company_code = session.get('company_code') or ""
    for item in cart_items:
        p_id = item.get('id')
        if p_id:
            p_info = get_product_from_db(p_id)
            if p_info and p_info.get('company_id_text'):
                company_code = p_info.get('company_id_text')
                break

    if not company_code and (session.get('current_shop_name') or session.get('current_store2_name')):
        shop_name = (session.get('current_shop_name') or session.get('current_store2_name')).strip()
        try:
            settings_res = supabase.table("settings").select("company_code").ilike("company_name", shop_name).execute()
            if settings_res.data:
                company_code = settings_res.data[0]['company_code']
        except Exception:
            pass

    region_name = str(payload.get('wilaya', '') or '')
    if country == 'algeria' and region_name:
        try:
            w_res = supabase.table("shipping_rates").select("wilaya_name").eq("id", region_name).single().execute()
            if w_res.data and w_res.data.get('wilaya_name'):
                region_name = w_res.data.get('wilaya_name')
        except Exception:
            pass

    main_product_id = cart_items[0].get('id') if cart_items else (int(product_id_single) if product_id_single else None)
    product_names_db = ", ".join([f"{item.get('name')} (x{item.get('quantity', 1)})" for item in cart_items]) or str(payload.get('product_summary') or 'طلب مطعم')
    product_names_db = product_names_db[:250]

    order_data = {
        "customer_name": full_name[:100],
        "customer_phone": str(phone or '')[:30],
        "product_name": product_names_db,
        "quantity": quantity_ordered,
        "total_price": grand_total,
        "status": "قيد الانتظار",
        "state": region_name[:50],
        "baladiya": str(baladiya)[:50],
        "delivery_type": str(delivery_type or '')[:50],
        "delivery_price": delivery_price,
        "product_id": main_product_id,
        "company_code": company_code,
        "color": cart_items[0].get('color', 'غير محدد')[:20] if cart_items else 'غير محدد',
        "size": cart_items[0].get('size', 'غير محدد')[:20] if cart_items else 'غير محدد',
        "order_type": str(order_type)[:20],
        "table_number": str(table_number)[:20],
        "addons_text": addons_text[:500],
        "addons_price": addons_price
    }

    inserted_order_id = None
    try:
        res_insert = supabase.table("orders").insert(order_data).execute()
        if res_insert.data and len(res_insert.data) > 0:
            inserted_order_id = res_insert.data[0].get('id')
    except Exception as e:
        fallback_data = {k: v for k, v in order_data.items() if k not in ("addons_text", "addons_price")}
        try:
            res_insert = supabase.table("orders").insert(fallback_data).execute()
            if res_insert.data and len(res_insert.data) > 0:
                inserted_order_id = res_insert.data[0].get('id')
        except Exception as e2:
            print(f"error inserting order: {e} | fallback: {e2}")

    for item in cart_items:
        p_id = item.get('id')
        item_qty = int(item.get('quantity', 1) or 1)
        try:
            if p_id:
                prod_res = supabase.table("inventory").select("id, name, quantity").eq("id", p_id).execute()
                if prod_res.data and len(prod_res.data) > 0:
                    prod_info = prod_res.data[0]
                    current_qty = int(prod_info.get('quantity', 0) or 0)
                    new_qty = max(0, current_qty - item_qty)
                    supabase.table("inventory").update({"quantity": new_qty}).eq("id", p_id).execute()
                    if new_qty <= 0:
                        send_telegram_alert(prod_info.get('name'), session.get('current_shop_name', ''), company_code)
        except Exception:
            pass

    if company_code:
        try:
            res_settings = supabase.table("settings").select("telegram_token, telegram_chat_id").eq("company_code", company_code).execute()
            if res_settings.data:
                s = res_settings.data[0]
                token, chat_id = s.get('telegram_token'), s.get('telegram_chat_id')
                if token and chat_id:
                    order_type_text = "🍽️ داخل المطعم (طاولة رقم: " + str(table_number) + ")" if order_type == 'dine_in' else "🛵 توصيل منزلي"
                    telegram_message = (
                        f"🚨 **تنبيه: طلبية جديدة من المتجر!**\n\n"
                        f"👤 **الاسم:** {full_name}\n"
                        f"📞 **الهاتف:** {phone}\n"
                        f"📌 **نوع الطلب:** {order_type_text}\n"
                        f"🛍️ **المنتجات:**\n" + "\n".join(products_summary) + "\n"
                        f"🥗 **الإضافات والمشروبات:** {addons_text if addons_text else 'بدون إضافات'}\n\n"
                        f"📍 **العنوان:** {region_name} - {baladiya} - {address}\n"
                        f"🚚 **التوصيل:** {delivery_type}\n"
                        f"💰 **المجموع الكلي:** {grand_total} دج"
                    )
                    if inserted_order_id:
                        send_order_alert(token, chat_id, telegram_message, inserted_order_id)
                    else:
                        send_telegram_alert_by_token(token, chat_id, telegram_message)
        except Exception as telegram_err:
            print("telegram shop alert error:", telegram_err)

    if is_json_req:
        return jsonify({"status": "success", "success": True, "order_id": inserted_order_id})

    return """
    <!doctype html>
    <html lang="ar" dir="rtl">
    <head>
        <meta charset="utf-8">
        <title>تم الطلب بنجاح</title>
        <style>
            body { font-family: tahoma, sans-serif; background-color: #f4f7f6; text-align: center; padding-top: 50px; margin: 0; }
            .card { background: white; max-width: 400px; margin: auto; padding: 30px; border-radius: 10px; box-shadow: 0px 4px 10px rgba(0,0,0,0.1); }
            p { color: #555; font-size: 16px; }
            .btn { display: inline-block; margin-top: 20px; background: #007bff; color: white; padding: 10px 20px; text-decoration: none; border-radius: 5px; font-weight: bold; }
        </style>
    </head>
    <body>
        <div class="card">
             <p>شكراً لثقتكم بنا، تم تسجيل طلبكم بنجاح وسيتم الاتصال بكم قريباً للتأكيد.</p>
            <a href="/shop" class="btn">🔙 العودة إلى المتجر</a>
        </div>
    </body>
    </html>
    """

@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        company_code = request.form.get('company_code')
        res = supabase.table("settings").select("company_code").eq("company_code", company_code).execute()
        if res.data:
            session['company_code'] = company_code
            return redirect(url_for('dashboard'))
        else:
            return "كود الشركة غير صحيح، يرجى التأكد منه.", 401
    return render_template('login.html')

@app.route('/signup', methods=['GET', 'POST'])
def signup():
    if request.method == 'POST':
        company_code = request.form.get('company_code')
        company_name = request.form.get('company_name')
        res = supabase.table("settings").select("company_code").eq("company_code", company_code).execute()
        if res.data:
            return "هذا الكود مستخدم بالفعل، يرجى اختيار كود آخر!", 400
        try:
            supabase.table("settings").insert({"company_code": company_code, "company_name": company_name}).execute()
            return "تم إنشاء الحساب بنجاح!"
        except Exception as e:
            return f"حدث خطأ: {e}", 500
    return render_template('signup.html')

@app.route('/logout')
def logout():
    session.pop('company_code', None)
    return redirect(url_for('login'))

@app.route('/dashboard')
@login_required
def dashboard():
    return render_template('dashboard.html')

@app.route('/stats')
@login_required
def stats():
    company_code = session.get('company_code')
    try:
        res = supabase.table("orders").select("*").eq("company_code", company_code).execute()
        orders = res.data or []
    except Exception:
        orders = []

    total_revenue = sum(float(order.get("total_price") or 0) for order in orders)
    total_orders_count = len(orders)
    total_expenses = 0.0

    days_map = {"السبت": 0, "الأحد": 0, "الاثنين": 0, "الثلاثاء": 0, "الأربعاء": 0, "الخميس": 0, "الجمعة": 0}
    day_names_map = {5: "السبت", 6: "الأحد", 0: "الاثنين", 1: "الثلاثاء", 2: "الأربعاء", 3: "الخميس", 4: "الجمعة"}

    monthly_map = {
        "جانفي": 0, "فيفري": 0, "مارس": 0, "أفريل": 0, "ماي": 0, "جوان": 0,
        "جويلية": 0, "أوت": 0, "سبتمبر": 0, "أكتوبر": 0, "نوفمبر": 0, "ديسمبر": 0
    }
    month_names_map = {
        1: "جانفي", 2: "فيفري", 3: "مارس", 4: "أفريل", 5: "ماي", 6: "جوان",
        7: "جويلية", 8: "أوت", 9: "سبتمبر", 10: "أكتوبر", 11: "نوفمبر", 12: "ديسمبر"
    }

    current_year = datetime.now().year
    yearly_map = {}
    for y in range(2026, max(current_year + 1, 2027)):
        yearly_map[str(y)] = 0

    for order in orders:
        created_at = order.get("created_at")
        total_price = float(order.get("total_price") or 0)
        if created_at:
            try:
                dt = datetime.fromisoformat(created_at.replace('Z', '+00:00'))
                day_name = day_names_map.get(dt.weekday())
                if day_name in days_map:
                    days_map[day_name] += total_price

                month_name = month_names_map.get(dt.month)
                if month_name in monthly_map:
                    monthly_map[month_name] += total_price

                year_str = str(dt.year)
                if year_str not in yearly_map:
                    yearly_map[year_str] = 0
                yearly_map[year_str] += total_price
            except Exception:
                pass

    cleaned_orders = [
        {
            "id": order.get("id"),
            "customer_name": str(order.get("customer_name") or ""),
            "total_price": float(order.get("total_price") or 0),
            "status": str(order.get("status") or ""),
            "created_at": str(order.get("created_at") or ""),
            "product_name": str(order.get("product_name") or "")
        }
        for order in orders
    ]

    return render_template(
        'stats.html',
        orders=cleaned_orders,
        total_orders_count=total_orders_count,
        total_revenue=total_revenue,
        total_expenses=total_expenses,
        daily=days_map,
        monthly=monthly_map,
        yearly=yearly_map
    )

@app.route('/settings', methods=['GET', 'POST'])
@login_required
def settings():
    company_code = session.get('company_code')
    currencies = [
        ("usd", "دولار أمريكي"), ("eur", "يورو"), ("gbp", "جنيه إسترليني"), ("jpy", "ين ياباني"),
        ("sar", "ريال سعودي"), ("aed", "درهم إماراتي"), ("dzd", "دينار جزائري"), ("egp", "جنيه مصري"),
        ("kwd", "دينار كويتي"), ("qar", "ريال قطري"), ("bhd", "دينار بحريني"), ("omr", "ريال عماني"),
        ("jod", "دينار أردني"), ("lbp", "ليرة لبنانية"), ("lyd", "دينار ليبي"), ("mad", "درهم مغربي"),
        ("tnd", "دينار تونسي"), ("iqd", "دينار عراقي"), ("syp", "ليرة سورية"), ("yer", "ريال يمني"),
        ("try", "ليرة تركية"), ("aud", "دولار أسترالي"), ("cad", "دولار كندي"), ("chf", "فرنك سويسري"),
        ("cny", "يوان صيني"), ("inr", "روبية هندية"), ("rub", "روبل روسي"), ("sgd", "دولار سنغافوري"),
        ("sdg", "جنيه سوداني"), ("mru", "أوقية موريتانية"), ("sos", "شلن صومالي"), ("kmf", "فرنك جزر القمر"),
        ("djf", "فرنك جيبوتي"), ("bnd", "دولار بروناي"), ("krw", "وون كوري جنوبي"), ("mxn", "بيزو مكسيكي")
    ]

    if request.method == 'POST':
        data = {
            "company_name": request.form.get('shop_name'),
            "telegram_token": request.form.get('bot_token'),
            "telegram_chat_id": request.form.get('chat_id'),
            "instagram_url": request.form.get('instagram_link'),
            "currency": request.form.get('currency')
        }
        try:
            supabase.table("settings").update(data).eq("company_code", company_code).execute()
        except Exception as e:
            return f"حدث خطأ أثناء الحفظ: {str(e)}", 500
        return redirect(url_for('settings'))

    res = supabase.table("settings").select("*").eq("company_code", company_code).execute()
    settings_data = res.data[0] if res.data else {}
    return render_template('settings.html', settings=settings_data, currencies=currencies)

@app.route('/shipping_settings', methods=['GET'])
@login_required
def shipping_settings():
    return render_template('shipping_settings.html')

@app.route('/get_delivery_prices', methods=['GET'])
@login_required
def get_delivery_prices():
    return jsonify(supabase.table("delivery_prices").select("*").eq("company_code", session.get('company_code')).execute().data)

@app.route('/get_shipping_rates')
def get_shipping_rates():
    try:
        res = supabase.table("delivery_prices").select("home_price, office_price").eq("company_code", request.args.get('company_code')).single().execute().data
        return jsonify({"price": float((res.get('home_price') if request.args.get('type') == 'home' else res.get('office_price')) or 0)})
    except Exception:
        return jsonify({"price": 0})

@app.route('/update_delivery_settings', methods=['POST'])
@login_required
def update_delivery_settings():
    supabase.table("company_settings").update({
        "delivery_office_price": request.json.get('office_price'),
        "delivery_home_price": request.json.get('home_price')
    }).eq("company_code", session.get('company_code')).execute()
    return jsonify({"status": "success"})

@app.route('/admin/jordan-shipping')
@login_required
def admin_jordan_shipping():
    return render_template('admin_jordan.html', jordan_rates=supabase.table("jordan_rates").select("*").order("id").execute().data or [])

@app.route('/admin/update-jordan-rate/<int:id>', methods=['POST'])
@login_required
def update_jordan_rate(id):
    try:
        d = request.json if request.is_json else request.form
        supabase.table("jordan_rates").update({
            "home_price": float(d.get('home_price') or 0),
            "office_price": float(d.get('office_price') or 0)
        }).eq("id", id).execute()
        return jsonify({"status": "success"}) if request.is_json else redirect(url_for('orders'))
    except Exception as e:
        return (jsonify({"status": "error", "message": str(e)}), 500) if request.is_json else (f"خطأ: {e}", 500)

# --- إدارة المنتجات والمخزون ---
@app.route('/products', methods=['GET', 'POST'])
@login_required
def products():
    c_code = session.get('company_code')
    if request.method == 'POST':
        file = request.files.get('product_image')
        img_str = f'data:image/jpeg;base64,{base64.b64encode(file.read()).decode("utf-8")}' if file and file.filename else ""
        try:
            supabase.table('inventory').insert({
                'name': request.form.get('name'),
                'quantity': int(request.form.get('quantity', 0) or 0),
                'price': float(request.form.get('price', 0.0) or 0.0),
                'company_id_text': c_code,
                'product-images': img_str,
                'colors': request.form.get('colors', '').strip(),
                'sizes': request.form.get('sizes', '').strip()
            }).execute()
            return redirect(url_for('products'))
        except Exception as e:
            return f"خطأ: {e}", 500
    return render_template('products.html', products=supabase.table("inventory").select("*").eq("company_id_text", c_code).execute().data or [])

@app.route('/inventory_management', methods=['GET', 'POST'])
@login_required
def inventory_management():
    c_code = session.get('company_code')
    if request.method == 'POST':
        file = request.files.get('product_image')
        up_data = {"quantity": int(request.form.get('quantity', 0) or 0)}
        if file and file.filename:
            path = f"{c_code}/{int(time.time())}_{file.filename}"
            supabase.storage.from_("products").upload(path, file.read(), {"content-type": file.content_type})
            up_data["product-images"] = supabase.storage.from_("products").get_public_url(path)
        try:
            supabase.table('inventory').update(up_data).eq("id", request.form.get('product_id')).eq("company_id_text", c_code).execute()
        except Exception:
            pass
    res = supabase.table("inventory").select("*").eq("company_id_text", c_code).execute().data or []
    return render_template('inventory_management.html', inventory=res)

@app.route('/edit_product/<int:id>', methods=['GET', 'POST'])
@login_required
def edit_product(id):
    c_code = session.get('company_code')
    prod = supabase.table("inventory").select("*").eq("id", id).eq("company_id_text", c_code).execute().data
    if not prod:
        return "غير موجود", 404
    if request.method == 'POST':
        supabase.table("inventory").update({
            "name": request.form.get('name'),
            "quantity": int(request.form.get('quantity', 0) or 0),
            "price": float(request.form.get('price', 0) or 0),
            "colors": request.form.get('colors', '').strip(),
            "sizes": request.form.get('sizes', '').strip()
        }).eq("id", id).execute()
        return redirect(url_for('products'))
    return render_template('edit_product.html', product=prod[0])

@app.route('/update_quantity/<int:product_id>', methods=['POST'])
@login_required
def update_quantity(product_id):
    prod = supabase.table("inventory").select("quantity").eq("id", product_id).eq("company_id_text", session.get('company_code')).single().execute().data
    if prod:
        amt = int(request.form.get('amount', 0) or 0)
        new_q = (prod.get('quantity', 0) + amt) if request.form.get('action_type') == 'add' else amt
        supabase.table("inventory").update({"quantity": new_q}).eq("id", product_id).execute()
    return redirect(url_for('products'))

@app.route('/delete_product/<int:id>', methods=['POST'])
@login_required
def delete_product(id):
    try:
        supabase.table("inventory").delete().eq("id", id).execute()
    except Exception:
        pass
    return redirect(url_for('products'))

@app.route('/delete_order/<int:id>', methods=['POST'])
@login_required
def delete_order(id):
    supabase.table("orders").delete().eq("id", id).execute()
    return redirect(url_for('orders'))

@app.route('/update_status/<int:order_id>', methods=['POST'])
@login_required
def update_status(order_id):
    if request.form.get('status'):
        supabase.table("orders").update({"status": request.form.get('status')}).eq("id", order_id).execute()
    return redirect(url_for('orders'))

@app.route('/orders', methods=['GET', 'POST'])
@login_required
def orders():
    c_code = session.get('company_code')
    if request.method == 'POST':
        p_name, req_q = request.form.get('product_name'), int(request.form.get('quantity', 1) or 1)
        c_name, phone, state, d_type = request.form.get('customer_name'), request.form.get('customer_phone'), request.form.get('state'), request.form.get('delivery_type')
        d_price, base_price = float(request.form.get('delivery_price', 0) or 0), float(request.form.get('price', 0) or 0)

        p_res = supabase.table("inventory").select("id, quantity").eq("name", p_name).eq("company_id_text", c_code).execute().data
        p_id = None
        if p_res:
            p_id = p_res[0]['id']
            supabase.table("inventory").update({"quantity": max(0, p_res[0]['quantity'] - req_q)}).eq("id", p_id).execute()

        ins_res = supabase.table("orders").insert({
            "customer_name": c_name,
            "customer_phone": phone,
            "product_name": p_name,
            "quantity": req_q,
            "total_price": base_price + d_price,
            "company_code": c_code,
            "status": "قيد الانتظار",
            "state": state,
            "delivery_type": d_type,
            "delivery_price": d_price,
            "product_id": p_id
        }).execute().data
        ins_id = ins_res[0].get('id') if ins_res else None

        s_res = supabase.table("settings").select("telegram_token, telegram_chat_id").eq("company_code", c_code).execute().data
        if s_res and s_res[0].get('telegram_token') and s_res[0].get('telegram_chat_id'):
            msg = f"🛒 طلبية من لوحة التحكم!\nالعميل: {c_name}\nالمنتج: {p_name}\nالكمية: {req_q}"
            if ins_id:
                send_order_alert(s_res[0]['telegram_token'], s_res[0]['telegram_chat_id'], msg, ins_id)
            else:
                send_telegram_by_token(s_res[0]['telegram_token'], s_res[0]['telegram_chat_id'], msg)
        return redirect(url_for('orders'))

    return render_template(
        'orders_dashboard.html',
        orders=supabase.table("orders").select("*").eq("company_code", c_code).execute().data or [],
        wilayas=supabase.table("shipping_rates").select("*").order("id").execute().data or [],
        jordan_res=supabase.table("jordan_rates").select("*").order("id").execute().data or []
    )

# --- مسارات المتاجر الإضافية ---
@app.route('/shop', methods=['GET', 'POST'])
def shop():
    if request.method == 'POST' and request.form.get('company_name'):
        session['current_shop_name'] = request.form.get('company_name')
    shop_name = session.get('current_shop_name')
    return render_template('shop.html', products=get_products_by_shop(shop_name) if shop_name else [], current_company=shop_name)

@app.route('/clear_session')
def clear_session():
    session.pop('current_shop_name', None)
    return redirect(url_for('shop'))

@app.route('/store2', methods=['GET', 'POST'])
def store2():
    if request.method == 'POST' and request.form.get('company_name'):
        session['current_store2_name'] = request.form.get('company_name')
    shop_name = session.get('current_store2_name')
    return render_template('store2.html', products=get_products_by_shop(shop_name) if shop_name else [], current_company=shop_name)

@app.route('/clear_store2_session')
def clear_store2_session():
    session.pop('current_store2_name', None)
    return redirect(url_for('store2'))

@app.route('/store2_cart')
def store2_cart():
    return render_template('store2_cart.html')

@app.route('/store2_checkout_page')
def store2_checkout_page():
    return render_template('store2_checkout.html', rates=get_wilayas(), product=None)

@app.route('/store2_checkout/<int:product_id>')
def store2_checkout(product_id):
    product = get_product_from_db(product_id)
    if not product:
        return "غير موجود", 404
    return render_template('store2_checkout.html', product=product, rates=get_wilayas())

@app.route('/get_all_shipping_rates', methods=['GET'])
@login_required
def get_all_shipping_rates():
    return jsonify(supabase.table("shipping_rates").select("*").order("id").execute().data)

@app.route('/update_delivery_price', methods=['POST'])
def update_delivery_price():
    data = request.json if request.is_json else request.form
    if not data.get('id'):
        return jsonify({"status": "error", "message": "id missing"}), 400
    try:
        supabase.table("shipping_rates").update({
            "office_price": float(data.get('office_price') or 0),
            "home_price": float(data.get('home_price') or 0)
        }).eq("id", int(data.get('id'))).execute()
        return jsonify({"status": "success"})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500

if __name__ == '__main__':
    app.run(debug=True)
