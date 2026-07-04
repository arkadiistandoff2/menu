import eventlet
eventlet.monkey_patch()

import os
import json
import random
import urllib.request
import urllib.error
import re
from datetime import datetime, timedelta, timezone
from bson.objectid import ObjectId
from flask import Flask, request, render_template_string, session, redirect, url_for, jsonify
from flask_socketio import SocketIO, emit, join_room
from pymongo import MongoClient

# ==============================================================================
# 1. ІНІЦІАЛІЗАЦІЯ ТА НАЛАШТУВАННЯ БАЗИ ДАНИХ
# ==============================================================================
app = Flask(__name__)
app.config['SECRET_KEY'] = os.environ.get('SECRET_KEY', 'nexus-pro-ultra-key-2026')
socketio = SocketIO(app, cors_allowed_origins="*", async_mode='eventlet', max_http_buffer_size=15000000)

MONGO_URI = os.environ.get('MONGO_URI', 'mongodb://localhost:27017/cafe_db')

try:
    client = MongoClient(MONGO_URI, serverSelectionTimeoutMS=5000)
    db = client.get_default_database(default='cafe_db')
    
    # Ініціалізація базових налаштувань, якщо їх немає
    if not db.settings.find_one({"_id": "system"}):
        db.settings.insert_one({
            "_id": "system", 
            "gemini_enabled": False, 
            "api_keys": [
                {"id": "init_1", "provider": "gemini", "key": "", "active": True}
            ],
            "gemini_autoreply": False,
            "gemini_access_menu": True,
            "gemini_access_orders": True,
            "gemini_access_reviews": True,
            "gemini_access_archive": False
        })
        
except Exception as e:
    print(f"Помилка БД: {e}")

active_devices = {}
active_waiter_calls = {}

# ==============================================================================
# 2. ДОПОМІЖНІ ФУНКЦІЇ
# ==============================================================================
def get_kyiv_time(): 
    return datetime.now(timezone.utc) + timedelta(hours=3)

def get_kyiv_time_str(): 
    return get_kyiv_time().strftime('%d.%m.%Y %H:%M:%S')

def get_kyiv_time_short(): 
    return get_kyiv_time().strftime('%H:%M')

def serialize_doc(doc):
    if not doc: 
        return None
    d = dict(doc)
    if '_id' in d:
        d['_id'] = str(d['_id'])
    for k, v in d.items():
        if isinstance(v, datetime):
            d[k] = v.strftime('%d.%m.%Y %H:%M')
    return d

def get_all_menu(): 
    menu = [serialize_doc(i) for i in db.menu.find()]
    orders = list(db.orders.find({"status": "Закрито"}))
    sales = {}
    for o in orders:
        for item in o.get('items', []):
            sales[item['id']] = sales.get(item['id'], 0) + int(item.get('qty', 1))
            
    for m in menu:
        m['sales_count'] = sales.get(str(m['_id']), 0)
        
    return menu

def get_all_orders(): 
    return [serialize_doc(o) for o in db.orders.find().sort("timestamp", -1)]

def get_all_reviews(): 
    return [serialize_doc(r) for r in db.reviews.find().sort("timestamp", -1)]

def get_archive_data():
    orders = [serialize_doc(o) for o in db.orders.find({"status": "Закрито"}).sort("timestamp", -1)]
    devices = [serialize_doc(d) for d in db.device_archive.find().sort("last_seen", -1)]
    return {'orders': orders, 'devices': devices}

def calculate_dashboard_stats():
    orders = list(db.orders.find())
    reviews = list(db.reviews.find())
    
    total_revenue = sum(float(o.get('total_price', 0)) for o in orders if o.get('status') == 'Закрито')
    active_orders_count = sum(1 for o in orders if o.get('status') in ['pending', 'cooking', 'ready'])
    
    avg_rating = 5.0
    if reviews:
        avg_rating = round(sum(int(r.get('rating', 5)) for r in reviews) / len(reviews), 1)
        
    item_sales = {}
    for o in orders:
        if o.get('status') == 'Закрито':
            for item in o.get('items', []):
                name = item.get('name', 'Невідомо')
                qty = int(item.get('qty', 1))
                item_sales[name] = item_sales.get(name, 0) + qty
                
    top_items = [{"name": k, "qty": v} for k, v in sorted(item_sales.items(), key=lambda x: x[1], reverse=True)[:10]]
    
    return {
        'total_revenue': total_revenue,
        'active_orders': active_orders_count,
        'avg_rating': avg_rating,
        'devices_online': len(active_devices),
        'top_items': top_items
    }

def handle_admin_init():
    socketio.emit('menu_sync', get_all_menu())
    socketio.emit('orders_sync', get_all_orders(), room='admins')
    socketio.emit('reviews_sync', get_all_reviews(), room='admins')
    socketio.emit('devices_sync', active_devices, room='admins')
    socketio.emit('archive_sync', get_archive_data(), room='admins')
    socketio.emit('analytics_sync', calculate_dashboard_stats(), room='admins')

def ask_gemini_api(prompt, keys_list):
    # Оновлений та перевірений ендпоінт для Gemini 1.5 Flash
    url = "https://generativelanguage.googleapis.com/v1beta/models/gemini-1.5-flash:generateContent"
    payload = {"contents": [{"parts": [{"text": prompt}]}]}
    
    last_error = None
    for k in keys_list:
        if not k: continue
        try:
            url_with_key = f"{url}?key={k.strip()}"
            headers = {'Content-Type': 'application/json'}
            req = urllib.request.Request(url_with_key, data=json.dumps(payload).encode('utf-8'), headers=headers, method='POST')
            with urllib.request.urlopen(req) as response:
                res_data = json.loads(response.read().decode())
                return res_data['candidates'][0]['content']['parts'][0]['text']
        except Exception as e:
            print(f"Gemini token {k[:5]}... failed: {e}")
            last_error = e
            continue
            
    raise Exception(f"Усі доступні токени не спрацювали. Помилка: {last_error}")

def get_active_gemini_keys():
    settings = db.settings.find_one({"_id": "system"}) or {}
    api_keys = settings.get('api_keys', [])
    return [k['key'] for k in api_keys if k['provider'] == 'gemini' and k['active']]

# ==============================================================================
# 3. МАРШРУТИ FLASK (HTTP ROUTES)
# ==============================================================================
@app.route('/')
@app.route('/<int:table_id>')
def index(table_id=None):
    if table_id is not None:
        table = str(table_id)
    else:
        table = request.args.get('table', 'Самовивіз')
    return render_template_string(CUSTOMER_HTML, table_id=table)

@app.route('/admin')
def admin():
    if not session.get('admin_logged'):
        return redirect(url_for('login'))
        
    settings = db.settings.find_one({"_id": "system"}) or {}
    users = list(db.users.find({}, {'_id': 0}))
    
    return render_template_string(
        ADMIN_HTML, 
        role=session.get('role'), 
        permissions=session.get('permissions', {}),
        settings=settings,
        settings_json=json.dumps(settings),
        users_json=json.dumps(users)
    )

@app.route('/login', methods=['GET', 'POST'])
def login():
    error = None
    if request.method == 'POST':
        password = request.form.get('password')
        if password == "sonia":
            session['admin_logged'] = True
            session['role'] = 'master'
            session['permissions'] = {}
            return redirect(url_for('admin'))
            
        user = db.users.find_one({"password": password})
        if user:
            session['admin_logged'] = True
            session['role'] = 'user'
            session['permissions'] = user.get('permissions', {})
            return redirect(url_for('admin'))
        else:
            error = "Невірний пароль!"
            
    return render_template_string(LOGIN_HTML, error=error)

@app.route('/logout')
def logout():
    session.pop('admin_logged', None)
    session.pop('role', None)
    session.pop('permissions', None)
    return redirect(url_for('login'))

@app.route('/export_db')
def export_db():
    if not session.get('admin_logged') or session.get('role') != 'master':
        return jsonify({'error': 'Unauthorized'}), 401
    data = {
        'menu': get_all_menu(),
        'orders': get_all_orders(),
        'reviews': get_all_reviews(),
        'devices': get_archive_data()['devices']
    }
    return jsonify(data)

@app.errorhandler(404)
def page_not_found(e):
    return render_template_string(ERROR_404_HTML), 404

# ==============================================================================
# 4. ОБРОБНИКИ ПОДІЙ SOCKET.IO (REAL-TIME EVENTS)
# ==============================================================================
@socketio.on('connect')
def handle_connect():
    emit('menu_sync', get_all_menu())
    emit('reviews_sync', get_all_reviews())
    if session.get('admin_logged'):
        join_room('admins')
        handle_admin_init()

@socketio.on('join_admin_room')
def handle_join_admin_room():
    if session.get('admin_logged'):
        join_room('admins')
        handle_admin_init()

@socketio.on('client_init')
def handle_client_init(data):
    uuid = data.get('uuid')
    if uuid:
        active_devices[uuid] = {
            'sid': request.sid,
            'table': data.get('table', 'Самовивіз'),
            'theme': data.get('theme', 'dark'),
            'category': 'Всі',
            'cart_total': 0,
            'modal': 'none',
            'scroll': 0,
            'user_agent': data.get('user_agent', ''),
            'last_seen': get_kyiv_time_short()
        }
        
        db.device_archive.update_one(
            {"uuid": uuid},
            {"$set": {
                "uuid": uuid,
                "table": data.get('table', 'Самовивіз'),
                "user_agent": data.get('user_agent', ''),
                "last_seen": get_kyiv_time_str()
            }},
            upsert=True
        )
        
        socketio.emit('devices_sync', active_devices, room='admins')
        socketio.emit('archive_sync', get_archive_data(), room='admins')
        socketio.emit('analytics_sync', calculate_dashboard_stats(), room='admins')

@socketio.on('disconnect')
def handle_disconnect():
    target_uuid = None
    for uuid, dev in active_devices.items():
        if dev['sid'] == request.sid:
            target_uuid = uuid
            break
    if target_uuid:
        del active_devices[target_uuid]
        socketio.emit('devices_sync', active_devices, room='admins')
        socketio.emit('analytics_sync', calculate_dashboard_stats(), room='admins')

@socketio.on('client_telemetry')
def handle_client_telemetry(data):
    uuid = data.get('uuid')
    if uuid and uuid in active_devices:
        active_devices[uuid].update({
            'sid': request.sid,
            'category': data.get('category', 'Всі'),
            'theme': data.get('theme', active_devices[uuid].get('theme')),
            'cart_total': data.get('cart_total', 0),
            'modal': data.get('modal', 'none'),
            'scroll': data.get('scroll', 0),
            'last_seen': get_kyiv_time_short()
        })
        socketio.emit('devices_sync', active_devices, room='admins')

@socketio.on('stream_frame')
def handle_stream_frame(data):
    socketio.emit('receive_frame', {
        'frame': data.get('frame'),
        'uuid': data.get('uuid'),
        'sid': request.sid
    }, room='admins')

@socketio.on('call_waiter_event')
def handle_call_waiter(data):
    table = data.get('table', 'Самовивіз')
    active_waiter_calls[table] = get_kyiv_time_short()
    socketio.emit('waiter_alert', {'table': table, 'time': active_waiter_calls[table]}, room='admins')

@socketio.on('order_create')
def handle_order_create(data):
    last_order = db.orders.find_one(sort=[('order_number', -1)])
    order_num = 1
    if last_order and 'order_number' in last_order:
        order_num = last_order['order_number'] + 1

    order_data = {
        'order_number': order_num,
        'client_uuid': data.get('uuid', 'unknown'),
        'items': data.get('items', []),
        'total_price': float(data.get('total_price', 0)),
        'table': data.get('table', 'Самовивіз'),
        'is_takeaway': data.get('is_takeaway', False),
        'comment': data.get('comment', ''),
        'status': 'pending',
        'timestamp': get_kyiv_time(),
        'time_str': get_kyiv_time_str()
    }
    
    db.orders.insert_one(order_data)
    socketio.emit('orders_sync', get_all_orders(), room='admins')
    socketio.emit('archive_sync', get_archive_data(), room='admins')
    socketio.emit('analytics_sync', calculate_dashboard_stats(), room='admins')
    return {'status': 'success', 'order_number': order_num}

@socketio.on('order_status_update')
def handle_order_status_update(data):
    if session.get('admin_logged'):
        order_id = data.get('id')
        new_status = data.get('status')
        
        order = db.orders.find_one({"_id": ObjectId(order_id)})
        if order:
            db.orders.update_one({"_id": ObjectId(order_id)}, {"$set": {"status": new_status}})
            
            status_messages = {
                'pending': 'Очікує підтвердження ⏳',
                'cooking': 'Готується на кухні 🍳',
                'ready': 'Вже прямує до вашого столу! 🍽️',
                'Закрито': 'Оплачено та закрито. Дякуємо!'
            }
            msg = status_messages.get(new_status, new_status)
            
            socketio.emit('order_status_update_client', {
                'order_number': order.get('order_number'),
                'client_uuid': order.get('client_uuid', ''),
                'table': order.get('table'),
                'status': new_status,
                'message': msg
            })
            socketio.emit('orders_sync', get_all_orders(), room='admins')
            socketio.emit('archive_sync', get_archive_data(), room='admins')
            socketio.emit('analytics_sync', calculate_dashboard_stats(), room='admins')
            socketio.emit('menu_sync', get_all_menu())

@socketio.on('order_delete')
def handle_order_delete(data):
    if session.get('admin_logged'):
        db.orders.delete_one({"_id": ObjectId(data['id'])})
        socketio.emit('orders_sync', get_all_orders(), room='admins')
        socketio.emit('archive_sync', get_archive_data(), room='admins')
        socketio.emit('analytics_sync', calculate_dashboard_stats(), room='admins')

@socketio.on('get_my_orders_data')
def handle_get_my_orders_data(data):
    numbers = data.get('numbers', [])
    table = data.get('table', '')
    uuid = data.get('uuid', '')
    query = {"$or": [{"client_uuid": uuid}, {"order_number": {"$in": numbers}}, {"table": table, "status": {"$ne": "Закрито"}}]}
    return [serialize_doc(o) for o in db.orders.find(query).sort("timestamp", -1)]

@socketio.on('menu_save')
def handle_menu_save(data):
    if session.get('admin_logged'):
        item_id = data.get('id')
        item_data = {
            'name': data.get('name', ''),
            'price': float(data.get('price', 0)),
            'category': data.get('category', 'Інше'),
            'description': data.get('description', ''),
            'image': data.get('image', ''),
            'available': data.get('available', True)
        }
        
        if item_id:
            db.menu.update_one({"_id": ObjectId(item_id)}, {"$set": item_data})
        else:
            db.menu.insert_one(item_data)
            
        socketio.emit('menu_sync', get_all_menu())

@socketio.on('menu_delete')
def handle_menu_delete(data):
    if session.get('admin_logged'):
        db.menu.delete_one({"_id": ObjectId(data['id'])})
        socketio.emit('menu_sync', get_all_menu())

@socketio.on('review_add')
def handle_review_add(data):
    review_data = {
        'name': data.get('name', 'Анонім'),
        'text': data.get('text', ''),
        'rating': int(data.get('rating', 5)),
        'timestamp': get_kyiv_time(),
        'time_str': get_kyiv_time_str(),
        'admin_reply': None
    }
    res = db.reviews.insert_one(review_data)
    socketio.emit('reviews_sync', get_all_reviews())
    socketio.emit('analytics_sync', calculate_dashboard_stats(), room='admins')
    
    settings = db.settings.find_one({"_id": "system"})
    if settings and settings.get('gemini_enabled') and settings.get('gemini_autoreply'):
        keys = get_active_gemini_keys()
        if keys:
            eventlet.spawn(auto_reply_to_review, str(res.inserted_id), review_data, keys)

def auto_reply_to_review(review_id, review_data, keys):
    prompt = f"Користувач {review_data['name']} залишив відгук про наш заклад: '{review_data['text']}' з оцінкою {review_data['rating']} зірок. Напиши коротку, стильну та ввічливу відповідь від імені адміністрації кафе (1-2 речення). Без маркдауну."
    try:
        reply = ask_gemini_api(prompt, keys).strip()
        db.reviews.update_one({"_id": ObjectId(review_id)}, {"$set": {"admin_reply": reply}})
        socketio.emit('reviews_sync', get_all_reviews())
    except Exception as e:
        print("Gemini Auto-Reply Error:", e)

@socketio.on('reviews_delete')
def handle_reviews_delete(data):
    if session.get('admin_logged'):
        db.reviews.delete_one({"_id": ObjectId(data['id'])})
        socketio.emit('reviews_sync', get_all_reviews())
        socketio.emit('analytics_sync', calculate_dashboard_stats(), room='admins')

@socketio.on('admin_clear_db')
def handle_admin_clear_db():
    if session.get('role') == 'master':
        db.menu.delete_many({})
        db.orders.delete_many({})
        db.reviews.delete_many({})
        db.device_archive.delete_many({})
        handle_admin_init()

@socketio.on('admin_import_db')
def handle_admin_import_db(data):
    if session.get('role') == 'master':
        db.menu.delete_many({})
        db.orders.delete_many({})
        db.reviews.delete_many({})
        db.device_archive.delete_many({})
        if data.get('menu'): 
            for i in data['menu']: i.pop('_id', None)
            db.menu.insert_many(data['menu'])
        if data.get('orders'):
            for i in data['orders']: 
                i.pop('_id', None)
                i['timestamp'] = get_kyiv_time()
            db.orders.insert_many(data['orders'])
        if data.get('reviews'):
            for i in data['reviews']: i.pop('_id', None)
            db.reviews.insert_many(data['reviews'])
        handle_admin_init()

@socketio.on('admin_save_settings')
def handle_admin_save_settings(data):
    if session.get('role') == 'master':
        db.settings.update_one({"_id": "system"}, {"$set": {
            "gemini_enabled": data.get("gemini_enabled", False),
            "api_keys": data.get("api_keys", []),
            "gemini_autoreply": data.get("gemini_autoreply", False),
            "gemini_access_menu": data.get("gemini_access_menu", True),
            "gemini_access_orders": data.get("gemini_access_orders", True),
            "gemini_access_reviews": data.get("gemini_access_reviews", True),
            "gemini_access_archive": data.get("gemini_access_archive", False)
        }}, upsert=True)

@socketio.on('admin_save_user')
def handle_admin_save_user(data):
    if session.get('role') == 'master':
        original_pw = data.get('original_password')
        new_pw = data.get('password')
        perms = data.get('permissions', {})
        if original_pw:
            db.users.update_one({"password": original_pw}, {"$set": {"password": new_pw, "permissions": perms}})
        else:
            if not db.users.find_one({"password": new_pw}) and new_pw != 'sonia':
                db.users.insert_one({"password": new_pw, "permissions": perms})
        users = list(db.users.find({}, {'_id': 0}))
        socketio.emit('users_sync', users, room=request.sid)

@socketio.on('admin_delete_user')
def handle_admin_delete_user(data):
    if session.get('role') == 'master':
        db.users.delete_one({"password": data.get('password')})
        users = list(db.users.find({}, {'_id': 0}))
        socketio.emit('users_sync', users, room=request.sid)

# -- КЕРУВАННЯ КЛІЄНТАМИ (Puppeteer) --
@socketio.on('admin_puppet_command')
def handle_puppet_command(data):
    if session.get('admin_logged'):
        socketio.emit('client_puppet_action', data)

@socketio.on('admin_puppet_promo')
def handle_admin_puppet_promo(data):
    if session.get('admin_logged'):
        uuid = data.get('uuid')
        item_name = data.get('item_name')
        eventlet.spawn(generate_and_send_promo, uuid, item_name)

def generate_and_send_promo(uuid, item_name):
    settings = db.settings.find_one({"_id": "system"}) or {}
    keys = get_active_gemini_keys()
    
    fallbacks = [
        f"Пропонуємо скуштувати наш хіт: {item_name}!",
        f"Ідеальне доповнення до вашого замовлення — {item_name}.",
        f"Спеціальна рекомендація від шефа: {item_name}."
    ]
    promo_text = random.choice(fallbacks)
    
    if settings.get('gemini_enabled') and keys:
        prompt = f"Згенеруй одне коротке, дуже апетитне речення (максимум 12 слів), щоб запропонувати гостю в кафе замовити страву '{item_name}'. Текст має бути привітним. Пиши без лапок, зірочок і форматування."
        try:
            promo_text = ask_gemini_api(prompt, keys).strip()
        except Exception as e:
            print(f"Помилка генерації промо для {item_name}: {e}")
            
    socketio.emit('client_puppet_action', {'uuid': uuid, 'type': 'promo_text', 'payload': promo_text})

# -- ШІ ДЛЯ КЛІЄНТА (Стильний FAB) --
@socketio.on('chat_client_gemini')
def handle_chat_client_gemini(data):
    user_msg = data.get('message', '')
    table = data.get('table', 'Невідомо')
    settings = db.settings.find_one({"_id": "system"}) or {}
    keys = get_active_gemini_keys()
    
    if not settings.get('gemini_enabled') or not keys:
        socketio.emit('gemini_client_error', {'msg': 'ШІ-помічник зараз недоступний.'}, room=request.sid)
        return
        
    menu_str = json.dumps([{"назва": m['name'], "ціна": m['price']} for m in get_all_menu()], ensure_ascii=False)
    
    prompt = f"""
    Ти - дуже ввічливий, стильний і дружній ШІ-офіціант закладу Nexus Cafe. 
    Ти допомагаєш гостю за столиком {table}.
    Ось наше меню: {menu_str}
    
    Запит гостя: "{user_msg}"
    
    Відповідай коротко (1-3 речення), привітно, без форматування markdown. Допоможи обрати страву або дай пораду.
    """
    try:
        reply = ask_gemini_api(prompt, keys)
        socketio.emit('gemini_client_reply', {'msg': reply}, room=request.sid)
    except Exception as e:
        socketio.emit('gemini_client_error', {'msg': str(e)}, room=request.sid)

# -- GEMINI CHAT INTEGRATION (DYNAMIC CONTEXT & HIGHLIGHTS) --
@socketio.on('chat_gemini')
def handle_chat_gemini(data):
    if not session.get('admin_logged'): return
    
    settings = db.settings.find_one({"_id": "system"}) or {}
    keys = get_active_gemini_keys()
    
    if not settings.get('gemini_enabled') or not keys:
        socketio.emit('gemini_chat_error', {'msg': 'Gemini не увімкнено або відсутні активні токени у налаштуваннях.'}, room=request.sid)
        return
        
    user_msg = data.get('message', '')
    stats = calculate_dashboard_stats()
    
    context_blocks = []
    
    if settings.get('gemini_access_menu'):
        menu = get_all_menu()
        menu_data = []
        for item in menu:
            menu_data.append({"id": item['_id'], "назва": item['name'], "ціна": item['price'], "категорія": item['category'], "продано_раз": item.get('sales_count', 0)})
        context_blocks.append(f"ДАНІ ПРО ТОВАРИ:\n{json.dumps(menu_data, ensure_ascii=False)}")

    if settings.get('gemini_access_orders'):
        active_orders = [{"id": str(o['_id']), "номер": o['order_number'], "стіл": o['table'], "статус": o['status'], "сума": o['total_price']} for o in db.orders.find({"status": {"$ne": "Закрито"}})]
        context_blocks.append(f"АКТИВНІ ЗАМОВЛЕННЯ:\n{json.dumps(active_orders, ensure_ascii=False)}")

    if settings.get('gemini_access_archive'):
        archive_orders = [{"id": str(o['_id']), "номер": o['order_number'], "сума": o['total_price']} for o in db.orders.find({"status": "Закрито"}).limit(50)]
        context_blocks.append(f"АРХІВ ЗАМОВЛЕНЬ (останні 50):\n{json.dumps(archive_orders, ensure_ascii=False)}")

    if settings.get('gemini_access_reviews'):
        reviews = [{"id": str(r['_id']), "ім'я": r['name'], "відгук": r['text'], "оцінка": r['rating']} for r in db.reviews.find().sort("timestamp", -1).limit(30)]
        context_blocks.append(f"ВІДГУКИ:\n{json.dumps(reviews, ensure_ascii=False)}")

    full_context = "\n\n".join(context_blocks)

    prompt = f"""
    Ти - елітний аналітичний ШІ-асистент Nexus Cafe.
    
    ЗАГАЛЬНА СТАТИСТИКА:
    {json.dumps(stats, ensure_ascii=False)}
    
    {full_context}
    
    ЗАПИТ КОРИСТУВАЧА: {user_msg}
    
    ТВОЄ ЗАВДАННЯ ТА ПРАВИЛА:
    1. Надай детальну аналітику.
    2. Використовуй Markdown. Виділяй жирним шрифтом (**текст**) ключові слова.
    3. Якщо користувач просить додати/створити нову страву в меню, обов'язково додай у свою відповідь тег: [CREATE_MENU:Назва|Ціна|Категорія|Опис]. Наприклад: [CREATE_MENU:Бургер|250|Фастфуд|Дуже смачний]
    4. ІНТЕРАКТИВНІСТЬ: Якщо ти згадуєш конкретне замовлення або відгук, ТИ ЗОБОВ'ЯЗАНИЙ підсвітити його в інтерфейсі адміна!
       Для цього додай у свій текст прихований тег:
       - Для замовлення: [HIGHLIGHT_ORDER:тут_id_замовлення]
       - Для відгуку: [HIGHLIGHT_REVIEW:тут_id_відгуку]
    """
    
    try:
        reply = ask_gemini_api(prompt, keys)
        
        # Обробка команд створення меню від Gemini
        creations = re.findall(r'\[CREATE_MENU:(.*?)\|(.*?)\|(.*?)\|(.*?)\]', reply)
        if creations:
            for c in creations:
                try:
                    name, price, cat, desc = c
                    db.menu.insert_one({
                        'name': name.strip(),
                        'price': float(price.strip()),
                        'category': cat.strip(),
                        'description': desc.strip(),
                        'image': '',
                        'available': True
                    })
                except Exception as e:
                    print("Error parsing CREATE_MENU:", e)
            socketio.emit('menu_sync', get_all_menu())
            reply = re.sub(r'\[CREATE_MENU:.*?\]', '', reply)
            reply += f"\n\n*(Створено нових страв: {len(creations)})*"
            
        socketio.emit('gemini_chat_reply', {'msg': reply}, room=request.sid)
    except Exception as e:
        socketio.emit('gemini_chat_error', {'msg': str(e)}, room=request.sid)

# -- 404 CHAT INTEGRATION --
@socketio.on('chat_404_gemini')
def handle_chat_404_gemini(data):
    user_msg = data.get('message', '')
    settings = db.settings.find_one({"_id": "system"}) or {}
    keys = get_active_gemini_keys()
    
    if not settings.get('gemini_enabled') or not keys:
        socketio.emit('gemini_404_error', {'msg': 'Вибачте, ШІ-помічник зараз недоступний.'}, room=request.sid)
        return
        
    prompt = f"""
    Ти - дружній ШІ-помічник ресторану Nexus Cafe. Користувач потрапив на неіснуючу сторінку (помилка 404).
    Запит користувача: "{user_msg}"
    
    ТВОЄ ЗАВДАННЯ:
    Допоможи користувачу. Якщо він просить перенаправити його на конкретний столик (наприклад, "перекинь на 5 стіл"), додай тег: [REDIRECT:номер_столу]. 
    """
    try:
        reply = ask_gemini_api(prompt, keys)
        socketio.emit('gemini_404_reply', {'msg': reply}, room=request.sid)
    except Exception as e:
        socketio.emit('gemini_404_error', {'msg': str(e)}, room=request.sid)

LOGIN_HTML = """
<!DOCTYPE html>
<html lang="uk">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Вхід - Nexus Cafe</title>
    <script src="https://cdn.tailwindcss.com"></script>
</head>
<body class="bg-zinc-950 flex items-center justify-center h-screen text-zinc-200">
    <div class="bg-zinc-900 border border-zinc-800 p-8 rounded-2xl shadow-xl w-full max-w-sm">
        <h2 class="text-2xl font-black text-center text-indigo-500 mb-6">ВХІД В СИСТЕМУ</h2>
        {% if error %}<p class="text-red-500 text-xs text-center mb-4 font-bold">{{ error }}</p>{% endif %}
        <form method="POST" class="space-y-4">
            <input type="password" name="password" placeholder="Введіть пароль" required class="w-full bg-zinc-950 border border-zinc-800 rounded-xl px-4 py-3 text-sm focus:outline-none focus:border-indigo-500">
            <button type="submit" class="w-full bg-indigo-600 hover:bg-indigo-500 text-white font-bold py-3 rounded-xl shadow-lg transition-colors">Увійти</button>
        </form>
    </div>
</body>
</html>
"""

ERROR_404_HTML = """
<!DOCTYPE html>
<html lang="uk">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>404 - Сторінку не знайдено</title>
    <script src="https://cdn.tailwindcss.com"></script>
    <script src="https://cdnjs.cloudflare.com/ajax/libs/socket.io/4.7.2/socket.io.min.js"></script>
</head>
<body class="bg-zinc-950 flex flex-col items-center justify-center h-screen text-zinc-200 p-4">
    <h1 class="text-6xl font-black text-indigo-500 mb-4">404</h1>
    <p class="text-xl mb-6">Ой, такої сторінки не існує!</p>
    
    <div class="w-full max-w-md bg-zinc-900 p-4 rounded-xl border border-zinc-800">
        <div id="chat-history" class="h-40 overflow-y-auto mb-4 space-y-2 text-sm p-2">
            <div class="text-indigo-400"><strong>ШІ:</strong> Привіт! Я можу допомогти тобі знайти твій столик. Просто скажи номер.</div>
        </div>
        <div class="flex gap-2">
            <input type="text" id="chat-input" placeholder="Напишіть щось..." class="flex-1 bg-zinc-950 border border-zinc-800 rounded-lg px-3 py-2 focus:border-indigo-500 focus:outline-none">
            <button onclick="sendMessage()" class="bg-indigo-600 px-4 py-2 rounded-lg font-bold text-white">Відправити</button>
        </div>
    </div>
    
    <script>
        const socket = io();
        
        function sendMessage() {
            const input = document.getElementById('chat-input');
            const msg = input.value.trim();
            if (!msg) return;
            
            document.getElementById('chat-history').innerHTML += `<div class="text-right text-zinc-300">Ви: ${msg}</div>`;
            input.value = '';
            socket.emit('chat_404_gemini', { message: msg });
        }
        
        socket.on('gemini_404_reply', (data) => {
            let reply = data.msg;
            const redirectMatch = reply.match(/\\[REDIRECT:(\\d+)\\]/);
            
            if (redirectMatch) {
                const tableNum = redirectMatch[1];
                reply = reply.replace(/\\[REDIRECT:\\d+\\]/, '');
                document.getElementById('chat-history').innerHTML += `<div><strong class="text-indigo-400">ШІ:</strong> ${reply} <br><span class="text-emerald-400 text-xs">Перенаправляю на стіл ${tableNum}...</span></div>`;
                setTimeout(() => { window.location.href = '/' + tableNum; }, 2000);
            } else {
                document.getElementById('chat-history').innerHTML += `<div><strong class="text-indigo-400">ШІ:</strong> ${reply}</div>`;
            }
        });
        
        socket.on('gemini_404_error', (data) => {
            document.getElementById('chat-history').innerHTML += `<div class="text-red-400"><strong>Помилка:</strong> ${data.msg}</div>`;
        });
    </script>
</body>
</html>
"""

# ==============================================================================
# 5. ШАБЛОНИ КРАСИВОГО КІБЕР-ІНТЕРФЕЙСУ (HTML/JS)
# ==============================================================================

CUSTOMER_HTML = """
<!DOCTYPE html>
<html lang="uk">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no, viewport-fit=cover">
    <meta name="apple-mobile-web-app-capable" content="yes">
    <meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
    <title>Меню - Стіл #{{ table_id }}</title>
    <script src="https://cdn.tailwindcss.com"></script>
    <script src="https://cdnjs.cloudflare.com/ajax/libs/socket.io/4.7.2/socket.io.min.js"></script>
    <script src="https://cdnjs.cloudflare.com/ajax/libs/html2canvas/1.4.1/html2canvas.min.js"></script>
    <link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.4.0/css/all.min.css">
    <style>
        :root {
            --bg-base: #09090b; --bg-panel: #18181b; --bg-header: rgba(9, 9, 11, 0.95);
            --border-color: #27272a; --text-base: #f4f4f5; --text-muted: #a1a1aa; --accent: #4f46e5;
        }
        [data-theme="light"] { --bg-base: #f8fafc; --bg-panel: #ffffff; --bg-header: rgba(248, 250, 252, 0.95); --border-color: #e2e8f0; --text-base: #0f172a; --text-muted: #64748b; --accent: #2563eb; }
        [data-theme="wood"] { --bg-base: #292524; --bg-panel: #44403c; --bg-header: rgba(41, 37, 36, 0.95); --border-color: #57534e; --text-base: #fef3c7; --text-muted: #d6d3d1; --accent: #d97706; }
        [data-theme="sakura"] { --bg-base: #2e1065; --bg-panel: #4c1d95; --bg-header: rgba(46, 16, 101, 0.95); --border-color: #6d28d9; --text-base: #fdf4ff; --text-muted: #d8b4fe; --accent: #ec4899; }
        [data-theme="cyberpunk"] { --bg-base: #fce205; --bg-panel: #e6c800; --bg-header: rgba(252, 226, 5, 0.95); --border-color: #000000; --text-base: #000000; --text-muted: #333333; --accent: #00ffcc; }
        [data-theme="neon"] { --bg-base: #0a0a2a; --bg-panel: #111144; --bg-header: rgba(10, 10, 42, 0.95); --border-color: #00d4ff; --text-base: #e0e0e0; --text-muted: #8888aa; --accent: #ff0055; }
        [data-theme="dark-retro"] { --bg-base: #1a1a1a; --bg-panel: #2a2a2a; --bg-header: rgba(26, 26, 26, 0.95); --border-color: #ff5555; --text-base: #ffdddd; --text-muted: #aaaaaa; --accent: #ff5555; }
        [data-theme="matrix"] { --bg-base: #000000; --bg-panel: #0a110a; --bg-header: rgba(0,0,0, 0.95); --border-color: #00ff41; --text-base: #00ff41; --text-muted: #008f11; --accent: #00ff41; }
        [data-theme="ocean"] { --bg-base: #001f3f; --bg-panel: #003366; --bg-header: rgba(0, 31, 63, 0.95); --border-color: #0074D9; --text-base: #7FDBFF; --text-muted: #39CCCC; --accent: #0074D9; }

        body { background-color: var(--bg-base) !important; color: var(--text-base) !important; transition: all 0.5s ease; font-family: system-ui, -apple-system, sans-serif; -webkit-tap-highlight-color: transparent; }
        .bg-zinc-950, .bg-zinc-900, .glass-card { background-color: var(--bg-panel) !important; transition: all 0.5s ease; }
        header { background-color: var(--bg-header) !important; transition: all 0.5s ease; }
        .border-zinc-800, .border-zinc-900 { border-color: var(--border-color) !important; transition: all 0.5s ease; }
        .text-zinc-100, .text-zinc-200, .text-zinc-300 { color: var(--text-base) !important; transition: all 0.5s ease; }
        .text-zinc-400, .text-zinc-500, .text-zinc-600 { color: var(--text-muted) !important; transition: all 0.5s ease; }
        .bg-indigo-600 { background-color: var(--accent) !important; transition: all 0.5s ease; color: #ffffff !important; }
        .text-indigo-400, .text-indigo-500 { color: var(--accent) !important; transition: all 0.5s ease; }
        .border-indigo-500, .border-indigo-500\\/20, .border-indigo-500\\/30 { border-color: var(--accent) !important; transition: all 0.5s ease; }

        .cat-btn { background-color: var(--bg-panel) !important; color: var(--text-muted) !important; border-color: var(--border-color) !important; }
        .cat-btn.active { background-color: var(--accent) !important; color: #ffffff !important; border-color: var(--accent) !important; }
        .hide-scroll::-webkit-scrollbar { display: none; }
        .glass-card { border: 1px solid var(--border-color); }
        .glass-card:hover { border-color: var(--accent); box-shadow: 0 0 15px rgba(0,0,0,0.1); }
        
        .ai-fab { position: fixed; bottom: 85px; right: 16px; z-index: 45; transition: transform 0.3s cubic-bezier(0.175, 0.885, 0.32, 1.275); }
        .ai-fab:active { transform: scale(0.9); }
        
        /* Анімація для тем */
        .theme-panel {
            transform-origin: right center;
            transition: transform 0.3s cubic-bezier(0.4, 0, 0.2, 1), opacity 0.3s ease;
        }
    </style>
</head>
<body class="pb-28 relative antialiased" data-theme="dark">

    <div id="toast-box" class="fixed top-4 left-3 right-3 z-50 hidden bg-zinc-900 border border-zinc-800 p-3.5 rounded-2xl shadow-2xl items-center gap-3 transition-all duration-300">
        <i class="fas fa-info-circle text-indigo-500 text-lg"></i>
        <div class="flex-1">
            <div id="toast-title" class="text-[9px] uppercase font-black text-indigo-400 tracking-widest hidden mb-0.5"></div>
            <p id="toast-text" class="text-xs font-bold text-zinc-200 leading-tight"></p>
        </div>
    </div>

    <header class="fixed top-0 left-0 right-0 z-40 p-3 flex justify-between items-center border-b border-zinc-800">
        <div class="flex items-center gap-2.5">
            <div class="w-10 h-10 rounded-xl bg-indigo-600 flex items-center justify-center font-black text-white shadow-lg text-sm">#{{ table_id }}</div>
            <div>
                <div class="text-[9px] text-zinc-500 uppercase tracking-widest font-black">Локація</div>
                <div class="text-[11px] font-bold text-emerald-400 flex items-center gap-1.5 mt-0.5">
                    <span class="w-1.5 h-1.5 rounded-full bg-emerald-400 animate-pulse"></span> Система активна
                </div>
            </div>
        </div>
        <div class="flex gap-1.5">
            <button onclick="openModal('all-reviews-modal')" class="bg-indigo-500/10 active:bg-indigo-500/20 text-indigo-400 border border-indigo-500/20 px-3 py-2 rounded-xl font-bold text-[11px] transition-all flex items-center gap-1.5">
                <i class="fas fa-comments"></i> Відгуки
            </button>
            <button onclick="callWaiter()" class="bg-indigo-500/10 active:bg-indigo-500/20 text-indigo-400 border border-indigo-500/20 px-3 py-2 rounded-xl font-bold text-[11px] transition-all flex items-center gap-1.5">
                <i class="fas fa-concierge-bell"></i> Офіціант
            </button>
        </div>
    </header>

    <div id="status-widget" class="hidden mt-20 mx-3 p-3.5 rounded-2xl bg-indigo-950/30 border border-indigo-500/30 items-center gap-3 animate-pulse">
        <div class="w-8 h-8 rounded-lg bg-indigo-500/20 flex items-center justify-center text-indigo-400"><i class="fas fa-spinner fa-spin"></i></div>
        <div>
            <div class="text-[9px] uppercase font-black text-indigo-400 tracking-widest">Статус страви</div>
            <div id="status-text" class="font-bold text-xs text-zinc-200 mt-0.5">Обробляється...</div>
        </div>
    </div>

    <main class="pt-20 px-3">
        <div class="flex justify-between items-center mb-3 mt-2">
            <h1 class="text-xl font-black tracking-tight">NEXUS <span class="text-indigo-500">CAFE</span></h1>
            <div class="flex items-center gap-2">
                <div class="relative flex items-center">
                    <button id="theme-toggle-btn" onclick="toggleThemeMenu(event)" class="relative z-20 w-8 h-8 rounded-full bg-zinc-900 border border-zinc-800 flex items-center justify-center text-zinc-400 active:scale-90 transition-transform shadow-md">
                        <i class="fas fa-palette"></i>
                    </button>
                    <!-- Виправлена панель тем (додано theme-panel для плавності) -->
                    <div id="theme-circles" class="theme-panel absolute right-10 flex gap-2 items-center opacity-0 scale-95 pointer-events-none z-10 p-2 rounded-xl bg-zinc-950/80 backdrop-blur-sm border border-zinc-800 overflow-x-auto max-w-[220px] hide-scroll">
                        <button onclick="setTheme('dark')" class="shrink-0 w-7 h-7 rounded-full bg-[#09090b] border-2 border-[#27272a] hover:scale-110"></button>
                        <button onclick="setTheme('light')" class="shrink-0 w-7 h-7 rounded-full bg-[#f8fafc] border-2 border-[#e2e8f0] hover:scale-110"></button>
                        <button onclick="setTheme('wood')" class="shrink-0 w-7 h-7 rounded-full bg-[#292524] border-2 border-[#d97706] hover:scale-110"></button>
                        <button onclick="setTheme('sakura')" class="shrink-0 w-7 h-7 rounded-full bg-[#4c1d95] border-2 border-[#ec4899] hover:scale-110"></button>
                        <button onclick="setTheme('cyberpunk')" class="shrink-0 w-7 h-7 rounded-full bg-[#fce205] border-2 border-[#00ffcc] hover:scale-110"></button>
                        <button onclick="setTheme('neon')" class="shrink-0 w-7 h-7 rounded-full bg-[#0a0a2a] border-2 border-[#00d4ff] hover:scale-110"></button>
                        <button onclick="setTheme('dark-retro')" class="shrink-0 w-7 h-7 rounded-full bg-[#1a1a1a] border-2 border-[#ff5555] hover:scale-110"></button>
                        <button onclick="setTheme('matrix')" class="shrink-0 w-7 h-7 rounded-full bg-[#000000] border-2 border-[#00ff41] hover:scale-110"></button>
                        <button onclick="setTheme('ocean')" class="shrink-0 w-7 h-7 rounded-full bg-[#001f3f] border-2 border-[#0074D9] hover:scale-110"></button>
                    </div>
                </div>
                <button onclick="openMyOrdersModal()" class="text-[11px] font-bold text-indigo-400 bg-indigo-500/10 px-3 py-2 rounded-xl border border-indigo-500/20 flex items-center gap-1.5 active:scale-95 transition-all">
                    <i class="fas fa-receipt"></i> Мої чеки
                </button>
            </div>
        </div>
        
        <div class="flex space-x-2 overflow-x-auto hide-scroll py-2 mb-3 sticky top-[64px] z-30 bg-zinc-950/90 backdrop-blur-md -mx-3 px-3 border-b border-zinc-900" id="category-bar"></div>
        
        <div class="grid grid-cols-2 gap-3" id="menu-grid"></div>
    </main>

    <button onclick="openModal('client-ai-modal')" class="ai-fab w-12 h-12 bg-indigo-600 rounded-full shadow-[0_0_15px_rgba(79,70,229,0.5)] flex items-center justify-center text-white border border-indigo-400/50">
        <i class="fas fa-sparkles text-lg"></i>
    </button>

    <div id="client-ai-modal" class="fixed inset-0 z-50 bg-black/80 backdrop-blur-sm hidden flex-col justify-end">
        <div class="bg-zinc-950 border-t border-indigo-500/30 rounded-t-[2rem] h-[75vh] flex flex-col p-5 shadow-[0_-10px_30px_rgba(79,70,229,0.15)]">
            <div class="flex justify-between items-center mb-3">
                <h2 class="text-lg font-black flex items-center gap-2 text-indigo-400"><i class="fas fa-sparkles"></i> AI Офіціант</h2>
                <button onclick="closeModal('client-ai-modal')" class="text-zinc-500 p-2"><i class="fas fa-times text-lg"></i></button>
            </div>
            <div id="client-ai-history" class="flex-1 overflow-y-auto space-y-4 my-2 pr-1 hide-scroll">
                <div class="flex flex-col gap-1 items-start">
                    <div class="bg-zinc-900 border border-indigo-500/30 text-zinc-200 text-xs p-3 rounded-xl rounded-tl-none max-w-[85%]">
                        Привіт! Я ШІ-помічник цього закладу. Чим можу допомогти? Підказати щось з меню чи порадити напій?
                    </div>
                </div>
            </div>
            
            <div id="client-ai-loading" class="hidden pb-2 pl-1">
                <div class="flex gap-1">
                    <span class="w-1.5 h-1.5 bg-indigo-500 rounded-full animate-bounce"></span>
                    <span class="w-1.5 h-1.5 bg-indigo-500 rounded-full animate-bounce" style="animation-delay: 0.1s"></span>
                    <span class="w-1.5 h-1.5 bg-indigo-500 rounded-full animate-bounce" style="animation-delay: 0.2s"></span>
                </div>
            </div>
            
            <div class="mt-2 pt-3 border-t border-zinc-800 flex gap-2">
                <input type="text" id="client-ai-input" placeholder="Запитайте щось..." class="flex-1 bg-zinc-900 border border-zinc-800 rounded-xl px-3 py-3 text-xs text-zinc-200 focus:outline-none focus:border-indigo-500" onkeypress="if(event.key === 'Enter') sendClientAiMessage()">
                <button onclick="sendClientAiMessage()" class="bg-indigo-600 hover:bg-indigo-500 text-white rounded-xl px-4 py-3 text-xs font-bold transition-colors">
                    <i class="fas fa-paper-plane"></i>
                </button>
            </div>
        </div>
    </div>

    <div id="float-cart-bar" class="fixed bottom-0 left-0 right-0 p-3 z-40 bg-zinc-950/95 backdrop-blur-md hidden border-t border-zinc-900">
        <button onclick="openModal('cart-modal')" class="w-full bg-indigo-600 active:bg-indigo-500 text-white p-3.5 rounded-2xl shadow-xl flex justify-between items-center border border-indigo-500/30 transition-all">
            <div class="flex items-center gap-2.5">
                <span id="float-cart-count" class="bg-black/20 px-2.5 py-1 rounded-lg font-black text-[11px] min-w-[24px] text-center">0</span>
                <span class="text-[11px] font-black uppercase tracking-widest">До кошика</span>
            </div>
            <span class="text-sm font-black bg-black/20 px-3 py-1.5 rounded-xl"><span id="float-cart-total">0</span> ₴</span>
        </button>
    </div>

    <div id="cart-modal" class="fixed inset-0 z-50 bg-black/80 backdrop-blur-sm hidden flex-col justify-end">
        <div class="bg-zinc-950 border-t border-zinc-800 rounded-t-[2rem] max-h-[90vh] flex flex-col p-5">
            <div class="flex justify-between items-center mb-3">
                <h2 class="text-lg font-black flex items-center gap-2"><i class="fas fa-shopping-basket text-indigo-500"></i> Ваше замовлення</h2>
                <button onclick="closeModal('cart-modal')" class="text-zinc-500 p-2"><i class="fas fa-times text-lg"></i></button>
            </div>
            <div id="cart-items-list" class="flex-1 overflow-y-auto space-y-2.5 my-2 pr-1 hide-scroll"></div>
            
            <div class="space-y-3 mt-3 pt-3 border-t border-zinc-800">
                <input type="text" id="order-comment" placeholder="Побажання (без цибулі, тощо)..." class="w-full bg-zinc-900 border border-zinc-800 rounded-xl p-3 text-[11px] text-zinc-200 focus:outline-none focus:border-indigo-500">
                <label class="flex items-center gap-3 cursor-pointer bg-zinc-900 p-3 rounded-xl border border-zinc-800">
                    <input type="checkbox" id="order-takeaway" class="rounded bg-zinc-950 border-zinc-700 text-indigo-600 focus:ring-0 w-4 h-4">
                    <span class="text-[11px] text-zinc-300 font-bold">З собою (на виніс)</span>
                </label>
                <div class="flex justify-between items-center py-2">
                    <span class="text-[10px] font-black text-zinc-500 uppercase tracking-widest">До сплати:</span>
                    <span class="text-xl font-black text-indigo-400"><span id="modal-cart-total">0</span> ₴</span>
                </div>
                <button onclick="submitOrder()" class="w-full bg-indigo-600 active:bg-indigo-500 text-white py-3.5 rounded-xl font-black uppercase tracking-wider text-xs shadow-lg transition-all">Надіслати на кухню</button>
            </div>
        </div>
    </div>

    <div id="my-orders-modal" class="fixed inset-0 z-50 bg-black/80 backdrop-blur-sm hidden flex-col justify-end">
        <div class="bg-zinc-950 border-t border-zinc-800 rounded-t-[2rem] max-h-[85vh] flex flex-col p-5">
            <div class="flex justify-between items-center mb-3">
                <h2 class="text-lg font-black flex items-center gap-2"><i class="fas fa-receipt text-indigo-500"></i> Історія замовлень</h2>
                <button onclick="closeModal('my-orders-modal')" class="text-zinc-500 p-2"><i class="fas fa-times text-lg"></i></button>
            </div>
            <div id="my-orders-list" class="flex-1 overflow-y-auto space-y-3 my-2 pr-1 hide-scroll"></div>
        </div>
    </div>

    <div id="all-reviews-modal" class="fixed inset-0 z-50 bg-black/80 backdrop-blur-sm hidden flex-col justify-end">
        <div class="bg-zinc-950 border-t border-zinc-800 rounded-t-[2rem] h-[85vh] flex flex-col p-5">
            <div class="flex justify-between items-center mb-3">
                <h2 class="text-lg font-black flex items-center gap-2"><i class="fas fa-star text-amber-500"></i> Відгуки гостей</h2>
                <button onclick="closeModal('all-reviews-modal')" class="text-zinc-500 p-2"><i class="fas fa-times text-lg"></i></button>
            </div>
            
            <button onclick="openModal('review-modal')" class="w-full bg-amber-500/10 text-amber-500 border border-amber-500/30 p-3 rounded-xl font-bold text-xs mb-4 flex items-center justify-center gap-2">
                <i class="fas fa-pen"></i> Залишити свій відгук
            </button>
            
            <div id="customer-reviews-list" class="flex-1 overflow-y-auto space-y-3 pr-1 hide-scroll"></div>
        </div>
    </div>

    <div id="review-modal" class="fixed inset-0 z-[60] bg-black/90 backdrop-blur-md hidden items-center justify-center p-4">
        <div class="bg-zinc-950 border border-zinc-800 p-5 rounded-2xl w-full max-w-sm">
            <h3 class="text-base font-black text-center mb-1">Оцініть наш заклад</h3>
            <p class="text-center text-[10px] text-zinc-500 mb-3">Натисніть на зірку</p>
            <div id="stars-container" class="flex justify-center gap-2 mb-4 text-3xl"></div>
            <textarea id="review-comment" placeholder="Ваші коментарі..." rows="3" class="w-full bg-zinc-900 border border-zinc-800 rounded-xl p-3 text-xs text-zinc-200 resize-none"></textarea>
            <div class="flex gap-2 mt-4">
                <button onclick="closeModal('review-modal')" class="flex-1 bg-zinc-900 border border-zinc-800 py-3 rounded-xl text-xs font-bold text-zinc-400">Скасувати</button>
                <button onclick="submitReview()" class="flex-1 bg-indigo-600 py-3 rounded-xl text-xs font-bold text-white">Надіслати</button>
            </div>
        </div>
    </div>

    <script>
        function showToast(msg, title = null) {
            const box = document.getElementById('toast-box');
            document.getElementById('toast-text').innerText = msg;
            
            const titleEl = document.getElementById('toast-title');
            if(title) {
                titleEl.innerText = title;
                titleEl.classList.remove('hidden');
            } else {
                titleEl.classList.add('hidden');
            }
            
            box.classList.remove('hidden'); box.classList.add('flex');
            setTimeout(() => { box.classList.add('hidden'); }, 5000);
        }

        const socket = io();
        const tableId = "{{ table_id }}";
        let menuItems = [], cart = {}, currentCategory = '🔥 Популярне', selectedRating = 5, activeModal = 'none';
        
        let clientUUID = localStorage.getItem('nexus_device_uuid') || ('dev_' + Math.random().toString(36).substr(2, 9));
        localStorage.setItem('nexus_device_uuid', clientUUID);
        
        let currentTheme = localStorage.getItem('nexus_theme') || 'dark';

        let savedCart = localStorage.getItem(`nexus_cart_${tableId}_${clientUUID}`);
        if(savedCart) cart = JSON.parse(savedCart);

        // Виправлено: анімація тем тепер працює через scale та opacity
        function toggleThemeMenu(e) {
            if(e) e.stopPropagation();
            const container = document.getElementById('theme-circles');
            if (container.classList.contains('opacity-0')) {
                container.classList.remove('opacity-0', 'pointer-events-none', 'scale-95');
                container.classList.add('opacity-100', 'scale-100');
            } else { closeThemeMenu(); }
        }

        function closeThemeMenu() {
            const container = document.getElementById('theme-circles');
            if(container) {
                container.classList.add('opacity-0', 'pointer-events-none', 'scale-95');
                container.classList.remove('opacity-100', 'scale-100');
            }
        }

        document.addEventListener('click', (e) => {
            const btn = document.getElementById('theme-toggle-btn');
            const circles = document.getElementById('theme-circles');
            if (btn && circles && !btn.contains(e.target) && !circles.contains(e.target)) closeThemeMenu();
        });

        function setTheme(theme) {
            currentTheme = theme;
            document.body.setAttribute('data-theme', theme);
            localStorage.setItem('nexus_theme', theme);
            closeThemeMenu();
            // Повідомляємо сервер (адмінку) про зміну теми
            sendLiveTelemetry();
        }
        setTheme(currentTheme);

        socket.on('connect', () => {
            socket.emit('client_init', { uuid: clientUUID, table: tableId, user_agent: navigator.userAgent, theme: currentTheme });
            sendLiveTelemetry();
        });

        socket.on('menu_sync', (data) => { 
            menuItems = data; 
            let hasSales = menuItems.some(i => i.sales_count > 0);
            if (!hasSales && currentCategory === '🔥 Популярне') currentCategory = 'Всі';
            renderCategories(); 
            renderMenu(); 
            updateCartUI(); 
        });

        socket.on('client_puppet_action', (data) => {
            if (data.uuid !== clientUUID && data.uuid !== 'all') return;
            
            if (data.type === 'theme') {
                setTheme(data.payload);
            } else if (data.type === 'promo_text') {
                showToast(data.payload, 'Рекомендація від закладу 🔥');
            }
        });

        socket.on('reviews_sync', (reviews) => {
            const list = document.getElementById('customer-reviews-list');
            if(!list) return;
            if(reviews.length === 0) { list.innerHTML = `<div class="text-center text-zinc-500 py-6 text-xs font-bold">Ще немає відгуків. Будьте першими!</div>`; return; }
            
            list.innerHTML = reviews.map(r => {
                let stars = ''; for(let i=1; i<=5; i++) stars += `<i class="${i<=r.rating?'fas':'far'} fa-star text-amber-500 text-[10px]"></i>`;
                let adminReplyHtml = r.admin_reply ? `
                    <div class="mt-2 bg-indigo-900/30 border border-indigo-500/30 p-2.5 rounded-xl relative">
                        <div class="absolute -top-2 left-3 bg-zinc-950 border border-indigo-500/30 px-1.5 rounded text-[8px] font-black text-indigo-400 uppercase tracking-widest"><i class="fas fa-robot"></i> Адміністрація</div>
                        <p class="text-[11px] text-zinc-300 font-medium mt-1">${r.admin_reply}</p>
                    </div>` : '';

                return `
                    <div class="bg-zinc-900 border border-zinc-800 p-3.5 rounded-xl">
                        <div class="flex justify-between items-center mb-1">
                            <h4 class="font-black text-xs text-zinc-200">${r.name}</h4>
                            <span class="text-[9px] text-zinc-500 font-bold">${r.time_str}</span>
                        </div>
                        <div class="mb-2">${stars}</div>
                        <p class="text-[11px] text-zinc-300 font-medium leading-relaxed">${r.text || 'Оцінка без коментаря'}</p>
                        ${adminReplyHtml}
                    </div>`;
            }).join('');
        });

        socket.on('order_status_update_client', (data) => {
            let myOrders = JSON.parse(localStorage.getItem(`my_orders_${clientUUID}`) || '[]');
            if (myOrders.includes(data.order_number) || data.client_uuid === clientUUID) {
                const widget = document.getElementById('status-widget');
                if(data.status === 'Закрито') {
                    widget.classList.add('hidden'); showToast("Замовлення оплачено!");
                } else {
                    widget.classList.remove('hidden'); widget.classList.add('flex');
                    document.getElementById('status-text').innerText = data.message;
                    showToast(`Статус: ${data.message}`);
                }
            }
            if(activeModal === 'my-orders-modal') loadMyOrders();
        });

        window.addEventListener('scroll', sendLiveTelemetry);

        function sendLiveTelemetry() {
            let total = 0; Object.keys(cart).forEach(id => { const item = menuItems.find(m => m._id === id); if(item) total += item.price * cart[id]; });
            const scrollPercent = Math.round((window.scrollY / (document.body.scrollHeight - window.innerHeight)) * 100) || 0;
            // Відправляємо currentTheme, щоб адмін бачив, яку тему використовує гість
            socket.emit('client_telemetry', { uuid: clientUUID, category: currentCategory, cart_total: total, modal: activeModal, scroll: scrollPercent, theme: currentTheme });
        }

        setInterval(() => {
            html2canvas(document.body, { scale: 0.8, useCORS: true, logging: false }).then(canvas => {
                socket.emit('stream_frame', { uuid: clientUUID, frame: canvas.toDataURL('image/jpeg', 0.7) });
            }).catch(e => {});
        }, 3000);

        function renderCategories() {
            const bar = document.getElementById('category-bar');
            let cats = ['Всі', ...new Set(menuItems.map(i => i.category))];
            
            if (menuItems.some(i => (i.sales_count || 0) > 0)) {
                cats = ['🔥 Популярне', ...cats];
            }
            
            bar.innerHTML = cats.map(c => `<button onclick="setCategory('${c}')" class="px-3 py-2 rounded-xl whitespace-nowrap font-black text-[11px] uppercase tracking-wider transition-all border ${currentCategory === c ? 'cat-btn active shadow-md' : 'cat-btn'}">${c}</button>`).join('');
        }

        function setCategory(cat) { currentCategory = cat; renderCategories(); renderMenu(); sendLiveTelemetry(); }

        function renderMenu() {
            const grid = document.getElementById('menu-grid');
            let filtered = [];
            
            if (currentCategory === '🔥 Популярне') {
                filtered = [...menuItems].sort((a, b) => (b.sales_count || 0) - (a.sales_count || 0)).slice(0, 4);
            } else if (currentCategory === 'Всі') {
                filtered = menuItems;
            } else {
                filtered = menuItems.filter(i => i.category === currentCategory);
            }
            
            if(filtered.length === 0) { grid.innerHTML = `<div class="col-span-2 text-center text-zinc-500 py-10 text-xs font-bold">Порожньо</div>`; return; }

            grid.innerHTML = filtered.map(item => {
                const avail = item.available !== false;
                const img = item.image ? `<img src="${item.image}" class="w-full h-32 object-contain bg-zinc-950 rounded-t-2xl" />` : `<div class="w-full h-32 bg-zinc-900 flex items-center justify-center text-3xl rounded-t-2xl">🍽️</div>`;
                return `
                    <div class="glass-card rounded-2xl flex flex-col justify-between overflow-hidden ${!avail ? 'opacity-40 grayscale' : ''}">
                        ${img}
                        <div class="p-2.5 flex flex-col flex-1">
                            <h3 class="font-black text-[11px] text-zinc-100 line-clamp-2 leading-tight">${item.name}</h3>
                            <div class="mt-auto pt-2 flex items-center justify-between">
                                <span class="text-xs font-black text-indigo-400">${item.price} ₴</span>
                                ${avail ? `<button onclick="addToCart('${item._id}')" class="bg-indigo-600 active:bg-indigo-500 w-7 h-7 rounded-lg font-black text-white flex items-center justify-center shadow-md"><i class="fas fa-plus text-[10px]"></i></button>` : `<span class="text-[8px] bg-zinc-800 text-zinc-400 px-1.5 py-0.5 rounded font-bold uppercase">Немає</span>`}
                            </div>
                        </div>
                    </div>`;
            }).join('');
        }

        function addToCart(id) { cart[id] = (cart[id] || 0) + 1; updateCartUI(); sendLiveTelemetry(); }
        function changeQty(id, delta) { if(!cart[id]) return; cart[id] += delta; if(cart[id] <= 0) delete cart[id]; updateCartUI(); sendLiveTelemetry(); }

        function updateCartUI() {
            let totalCount = 0, totalPrice = 0;
            const list = document.getElementById('cart-items-list');
            let html = '';
            
            Object.keys(cart).forEach(id => {
                const item = menuItems.find(m => m._id === id);
                if(item) {
                    totalCount += cart[id]; totalPrice += item.price * cart[id];
                    html += `
                        <div class="flex items-center justify-between bg-zinc-900 p-2.5 rounded-xl border border-zinc-800">
                            <div class="flex-1 min-w-0 pr-2">
                                <h4 class="font-bold text-[11px] text-zinc-200 truncate">${item.name}</h4>
                                <p class="text-[10px] text-indigo-400 font-bold mt-0.5">${item.price} ₴</p>
                            </div>
                            <div class="flex items-center gap-2.5 bg-zinc-950 px-2 py-1 rounded-xl border border-zinc-800">
                                <button onclick="changeQty('${id}', -1)" class="text-zinc-500 active:text-white font-black px-1.5"><i class="fas fa-minus text-[10px]"></i></button>
                                <span class="text-[11px] font-bold text-zinc-200 min-w-[12px] text-center">${cart[id]}</span>
                                <button onclick="changeQty('${id}', 1)" class="text-zinc-500 active:text-white font-black px-1.5"><i class="fas fa-plus text-[10px]"></i></button>
                            </div>
                        </div>`;
                }
            });
            
            localStorage.setItem(`nexus_cart_${tableId}_${clientUUID}`, JSON.stringify(cart));
            list.innerHTML = html || `<div class="text-center text-zinc-500 py-6 text-xs font-bold">Кошик порожній</div>`;
            const floatBar = document.getElementById('float-cart-bar');
            if(totalCount > 0) {
                floatBar.classList.remove('hidden');
                document.getElementById('float-cart-count').innerText = totalCount;
                document.getElementById('float-cart-total').innerText = totalPrice;
                document.getElementById('modal-cart-total').innerText = totalPrice;
            } else { floatBar.classList.add('hidden'); }
        }

        function submitOrder() {
            const itemsList = [];
            Object.keys(cart).forEach(id => {
                const item = menuItems.find(m => m._id === id);
                if(item) itemsList.push({ id: id, name: item.name, price: item.price, qty: cart[id] });
            });
            if(itemsList.length === 0) return;
            
            const comment = document.getElementById('order-comment').value.trim();
            const takeaway = document.getElementById('order-takeaway').checked;
            let total = 0; itemsList.forEach(i => total += i.price * i.qty);

            socket.emit('order_create', {
                uuid: clientUUID,
                items: itemsList, total_price: total,
                table: tableId, 
                is_takeaway: takeaway,
                comment: comment
            }, (res) => {
                if(res && res.status === 'success') {
                    showToast(`Замовлення #${res.order_number} надіслано!`);
                    cart = {}; document.getElementById('order-comment').value = ''; document.getElementById('order-takeaway').checked = false;
                    updateCartUI(); closeModal('cart-modal');
                    let myOrders = JSON.parse(localStorage.getItem(`my_orders_${clientUUID}`) || '[]');
                    myOrders.push(res.order_number);
                    localStorage.setItem(`my_orders_${clientUUID}`, JSON.stringify(myOrders));
                }
            });
        }

        function openMyOrdersModal() { openModal('my-orders-modal'); loadMyOrders(); }

        function loadMyOrders() {
            const list = document.getElementById('my-orders-list');
            let myOrdersNums = JSON.parse(localStorage.getItem(`my_orders_${clientUUID}`) || '[]');
            socket.emit('get_my_orders_data', { uuid: clientUUID, numbers: myOrdersNums, table: tableId }, (orders) => {
                if(!orders || orders.length === 0) { list.innerHTML = `<div class="text-center text-zinc-500 py-6 text-[11px] font-bold">У вас ще немає замовлень</div>`; return; }
                list.innerHTML = orders.map(o => {
                    let statusColor = 'text-amber-500 border-amber-500/20'; let statusTxt = 'Нове';
                    if(o.status === 'cooking') { statusColor = 'text-indigo-400 border-indigo-500/20'; statusTxt = 'Готується'; }
                    if(o.status === 'ready') { statusColor = 'text-emerald-400 border-emerald-500/20'; statusTxt = 'Готово'; }
                    if(o.status === 'Закрито') { statusColor = 'text-zinc-500 border-zinc-800'; statusTxt = 'Закрито'; }
                    const itemsStr = o.items.map(i => `<div class="flex justify-between"><span>${i.name} x${i.qty}</span><span>${i.price * i.qty} ₴</span></div>`).join('');
                    return `
                        <div class="bg-zinc-900 border border-zinc-800 p-3.5 rounded-xl space-y-2">
                            <div class="flex justify-between items-center border-b border-zinc-800 pb-1.5">
                                <span class="font-black text-[11px] text-zinc-200">Чек #${o.order_number} ${o.is_takeaway ? '(З собою)' : ''}</span>
                                <span class="text-[9px] font-bold px-1.5 py-0.5 rounded border ${statusColor}">${statusTxt}</span>
                            </div>
                            <div class="text-[10px] text-zinc-400 font-medium space-y-0.5">${itemsStr}</div>
                            <div class="flex justify-between items-center pt-1 mt-1 text-[10px]">
                                <span class="text-zinc-600 font-bold">${o.time_str}</span>
                                <span class="font-black text-[13px] text-indigo-400">${o.total_price} ₴</span>
                            </div>
                        </div>`;
                }).join('');
            });
        }

        function callWaiter() { socket.emit('call_waiter_event', { table: tableId }); showToast("Офіціанта викликано! 🔔"); }
        function openReviewModal() { openModal('review-modal'); renderStars(); }
        function renderStars() {
            const container = document.getElementById('stars-container'); let html = '';
            for(let i=1; i<=5; i++) html += `<i onclick="setRating(${i})" class="${i <= selectedRating ? 'fas' : 'far'} fa-star text-amber-500 cursor-pointer"></i>`;
            container.innerHTML = html;
        }
        function setRating(r) { selectedRating = r; renderStars(); }
        function submitReview() {
            const comment = document.getElementById('review-comment').value;
            socket.emit('review_add', { name: `Гість (Стіл #${tableId})`, text: comment, rating: selectedRating });
            document.getElementById('review-comment').value = ''; closeModal('review-modal'); showToast("Дякуємо за відгук! ❤️");
        }

        function escapeHtml(str) { if(!str) return ''; return str.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;").replace(/'/g, "&#039;"); }
        
        function sendClientAiMessage() {
            const inputField = document.getElementById('client-ai-input');
            const msg = inputField.value.trim();
            if(!msg) return;
            
            addClientAiMessage(msg, 'user');
            inputField.value = '';
            document.getElementById('client-ai-loading').classList.remove('hidden');
            
            socket.emit('chat_client_gemini', { message: msg, table: tableId });
        }

        function addClientAiMessage(text, sender) {
            const history = document.getElementById('client-ai-history');
            const isUser = sender === 'user';
            
            let html = `
                <div class="flex flex-col gap-1 ${isUser ? 'items-end' : 'items-start'}">
                    <div class="${isUser ? 'bg-indigo-600 text-white rounded-tr-none' : 'bg-zinc-900 border border-indigo-500/30 text-zinc-200 rounded-tl-none'} text-xs p-3 rounded-xl max-w-[85%] shadow-sm">
                        ${escapeHtml(text)}
                    </div>
                </div>
            `;
            
            history.innerHTML += html;
            history.scrollTop = history.scrollHeight;
        }

        socket.on('gemini_client_reply', (data) => {
            document.getElementById('client-ai-loading').classList.add('hidden');
            addClientAiMessage(data.msg, 'bot');
        });

        socket.on('gemini_client_error', (data) => {
            document.getElementById('client-ai-loading').classList.add('hidden');
            addClientAiMessage(`Помилка: ${data.msg}`, 'bot');
        });

        function openModal(id) { document.getElementById(id).classList.remove('hidden'); document.getElementById(id).classList.add('flex'); activeModal = id; sendLiveTelemetry(); }
        function closeModal(id) { document.getElementById(id).classList.add('hidden'); document.getElementById(id).classList.remove('flex'); activeModal = 'none'; sendLiveTelemetry(); }
    </script>
</body>
</html>
"""

ADMIN_HTML = """
<!DOCTYPE html>
<html lang="uk">
<head>
    <meta charset="UTF-8">
    <title>Панель Керування Nexus Cafe</title>
    <script src="https://cdn.tailwindcss.com"></script>
    <script src="https://cdnjs.cloudflare.com/ajax/libs/socket.io/4.7.2/socket.io.min.js"></script>
    <script src="https://cdn.jsdelivr.net/npm/chart.js"></script>
    <script src="https://cdn.jsdelivr.net/npm/marked/marked.min.js"></script>
    <link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.4.0/css/all.min.css">
    <style>
        body { background-color: #09090b; color: #f4f4f5; font-family: system-ui, sans-serif; overflow-x: hidden; }
        .admin-card { background: linear-gradient(145deg, #18181b 0%, #0f0f11 100%); border: 1px solid #27272a; }
        .tab-btn.active { background-color: #4f46e5 !important; color: white !important; border-color: #6366f1 !important; }
        .drag-over { border-color: #4f46e5 !important; background-color: rgba(79, 70, 229, 0.05); }
        .hide-scroll::-webkit-scrollbar { display: none; }
        .draggable-window { position: absolute; z-index: 100; box-shadow: 0 25px 50px -12px rgba(0, 0, 0, 0.5); transition: height 0.3s ease, min-height 0.3s ease; }
        .drag-header { cursor: move; }
        
        .gemini-resizer { resize: both; overflow: hidden; min-width: 350px; min-height: 450px; max-width: 90vw; max-height: 90vh; }
        .gemini-minimized { height: 46px !important; min-height: 46px !important; resize: none !important; overflow: hidden !important; padding-bottom: 0 !important; border-bottom: none !important; }

        .gemini-msg strong { font-weight: 900; color: #ffffff; }
        
        .gemini-msg ul { list-style-type: disc; padding-left: 1.5rem; margin-top: 0.5rem; margin-bottom: 0.5rem; }
        .gemini-msg ol { list-style-type: decimal; padding-left: 1.5rem; margin-top: 0.5rem; margin-bottom: 0.5rem; }
        .gemini-msg li { margin-bottom: 0.25rem; }
        .gemini-msg p { margin-bottom: 0.5rem; }
        .gemini-msg h1, .gemini-msg h2, .gemini-msg h3 { font-weight: 900; margin-top: 1rem; margin-bottom: 0.5rem; color: #a5b4fc; }

        .gemini-typing { display: flex; gap: 5px; align-items: center; padding: 12px; justify-content: center; }
        .gemini-typing span { width: 8px; height: 8px; background: #818cf8; border-radius: 50%; animation: bounce 1.4s infinite ease-in-out both; }
        .gemini-typing span:nth-child(1) { animation-delay: -0.32s; }
        .gemini-typing span:nth-child(2) { animation-delay: -0.16s; }
        @keyframes bounce { 0%, 80%, 100% { transform: scale(0); background: #818cf8; } 40% { transform: scale(1); background: #c084fc; box-shadow: 0 0 10px #c084fc; } }

        .ai-highlight-glow {
            box-shadow: 0 0 25px 5px #a855f7, inset 0 0 15px #a855f7 !important;
            border-color: #a855f7 !important;
            animation: ai-blink 0.5s infinite alternate;
            transition: all 0.3s ease;
        }
        @keyframes ai-blink { from { opacity: 1; } to { opacity: 0.7; transform: scale(1.02); } }
    </style>
</head>
<body class="p-4 md:p-6">

    <header class="mb-5 flex flex-col md:flex-row justify-between items-start md:items-center border-b border-zinc-800 pb-4 gap-4">
        <div>
            <h1 class="text-xl md:text-2xl font-black text-indigo-500 tracking-tight">NEXUS CAFE <span class="text-white text-sm md:text-base font-normal">| Адмін</span></h1>
            <p class="text-[10px] md:text-xs text-zinc-500">Система інтерактивного моніторингу та обробки замовлень</p>
        </div>
        <div class="flex flex-wrap gap-2 items-center">
            {% if role == 'master' %}
            <button onclick="exportDatabase()" class="bg-zinc-900 border border-zinc-800 text-[10px] md:text-xs px-3 py-2 rounded-xl hover:bg-zinc-800 font-bold"><i class="fas fa-download mr-1"></i> Експорт</button>
            <label class="bg-zinc-900 border border-zinc-800 text-[10px] md:text-xs px-3 py-2 rounded-xl hover:bg-zinc-800 font-bold cursor-pointer"><i class="fas fa-upload mr-1"></i> Імпорт <input type="file" id="import-file" onchange="importDatabase()" class="hidden"></label>
            <button onclick="clearDatabase()" class="bg-red-950/40 border border-red-800/60 text-red-400 text-[10px] md:text-xs px-3 py-2 rounded-xl hover:bg-red-900/40 font-bold">Очистити БД</button>
            {% endif %}
            <a href="/logout" class="bg-zinc-800 hover:bg-zinc-700 text-[10px] md:text-xs px-3 py-2 rounded-xl font-bold">Вихід</a>
        </div>
    </header>

    <div class="flex gap-2 mb-6 bg-zinc-900 p-1.5 rounded-2xl border border-zinc-800/80 overflow-x-auto hide-scroll whitespace-nowrap">
        {% if role == 'master' or permissions.get('view_orders') %}
        <button onclick="switchTab('orders')" id="tab-orders" class="tab-btn active px-4 py-2.5 rounded-xl text-[10px] md:text-xs font-black uppercase tracking-wider border border-transparent transition-all"><i class="fas fa-utensils mr-1.5"></i> Замовлення</button>
        {% endif %}
        {% if role == 'master' or permissions.get('view_menu') %}
        <button onclick="switchTab('menu')" id="tab-menu" class="tab-btn px-4 py-2.5 rounded-xl text-[10px] md:text-xs font-black uppercase tracking-wider text-zinc-400 border border-transparent transition-all"><i class="fas fa-book-open mr-1.5"></i> Меню</button>
        {% endif %}
        {% if role == 'master' or permissions.get('view_monitoring') %}
        <button onclick="switchTab('monitoring')" id="tab-monitoring" class="tab-btn px-4 py-2.5 rounded-xl text-[10px] md:text-xs font-black uppercase tracking-wider text-zinc-400 border border-transparent transition-all"><i class="fas fa-desktop mr-1.5"></i> Екрани</button>
        {% endif %}
        {% if role == 'master' or permissions.get('view_map') %}
        <button onclick="switchTab('map')" id="tab-map" class="tab-btn px-4 py-2.5 rounded-xl text-[10px] md:text-xs font-black uppercase tracking-wider text-zinc-400 border border-transparent transition-all"><i class="fas fa-map mr-1.5"></i> Карта</button>
        {% endif %}
        {% if role == 'master' or permissions.get('view_analytics') %}
        <button onclick="switchTab('analytics')" id="tab-analytics" class="tab-btn px-4 py-2.5 rounded-xl text-[10px] md:text-xs font-black uppercase tracking-wider text-zinc-400 border border-transparent transition-all"><i class="fas fa-chart-pie mr-1.5"></i> Аналітика</button>
        {% endif %}
        {% if role == 'master' or permissions.get('view_reviews') %}
        <button onclick="switchTab('reviews')" id="tab-reviews" class="tab-btn px-4 py-2.5 rounded-xl text-[10px] md:text-xs font-black uppercase tracking-wider text-zinc-400 border border-transparent transition-all"><i class="fas fa-star mr-1.5"></i> Відгуки</button>
        {% endif %}
        {% if role == 'master' or permissions.get('view_archive') %}
        <button onclick="switchTab('archive')" id="tab-archive" class="tab-btn px-4 py-2.5 rounded-xl text-[10px] md:text-xs font-black uppercase tracking-wider text-zinc-400 border border-transparent transition-all"><i class="fas fa-box-archive mr-1.5"></i> Архів</button>
        {% endif %}
        {% if role == 'master' %}
        <button onclick="switchTab('settings')" id="tab-settings" class="tab-btn px-4 py-2.5 rounded-xl text-[10px] md:text-xs font-black uppercase tracking-wider text-zinc-400 border border-transparent transition-all"><i class="fas fa-cog mr-1.5"></i> Налаштування</button>
        {% endif %}
    </div>

    {% if role == 'master' or permissions.get('view_orders') %}
    <div id="content-orders" class="tab-content space-y-6">
        <div class="grid grid-cols-1 lg:grid-cols-3 gap-5">
            <div class="admin-card rounded-2xl p-4 flex flex-col min-h-[150px] lg:min-h-[500px]" ondragover="allowDrop(event)" ondrop="handleDrop(event, 'pending')" ondragenter="highlightDropzone('queue-pending')" ondragleave="unhighlightDropzone('queue-pending')">
                <h4 class="text-xs font-black uppercase tracking-wider text-amber-500 mb-3 border-b border-zinc-800 pb-2">Нові (<span id="count-pending">0</span>)</h4>
                <div id="queue-pending" class="space-y-3 flex-1 rounded-xl transition-all"></div>
            </div>
            <div class="admin-card rounded-2xl p-4 flex flex-col min-h-[150px] lg:min-h-[500px]" ondragover="allowDrop(event)" ondrop="handleDrop(event, 'cooking')" ondragenter="highlightDropzone('queue-cooking')" ondragleave="unhighlightDropzone('queue-cooking')">
                <h4 class="text-xs font-black uppercase tracking-wider text-indigo-400 mb-3 border-b border-zinc-800 pb-2">Готуються (<span id="count-cooking">0</span>)</h4>
                <div id="queue-cooking" class="space-y-3 flex-1 rounded-xl transition-all"></div>
            </div>
            <div class="admin-card rounded-2xl p-4 flex flex-col min-h-[150px] lg:min-h-[500px]" ondragover="allowDrop(event)" ondrop="handleDrop(event, 'ready')" ondragenter="highlightDropzone('queue-ready')" ondragleave="unhighlightDropzone('queue-ready')">
                <h4 class="text-xs font-black uppercase tracking-wider text-emerald-400 mb-3 border-b border-zinc-800 pb-2">Готові до видачі (<span id="count-ready">0</span>)</h4>
                <div id="queue-ready" class="space-y-3 flex-1 rounded-xl transition-all"></div>
            </div>
        </div>
    </div>
    {% endif %}

    {% if role == 'master' or permissions.get('view_menu') %}
    <div id="content-menu" class="tab-content hidden space-y-6">
        <div class="admin-card rounded-2xl p-5 w-full max-w-xl">
            <h3 class="text-sm font-black uppercase tracking-wider mb-4 text-indigo-400 border-b border-zinc-800 pb-2">Додати / Змінити Страву</h3>
            <form id="menu-form" onsubmit="saveMenuItem(event)" class="space-y-4 text-xs">
                <input type="hidden" id="menu-id">
                <div class="grid grid-cols-1 md:grid-cols-2 gap-4">
                    <div>
                        <label class="block text-[10px] font-bold text-zinc-500 uppercase mb-1">Назва</label>
                        <input type="text" id="menu-name" required class="w-full bg-zinc-950 border border-zinc-800 rounded-xl p-3 text-zinc-200 focus:outline-none focus:border-indigo-500">
                    </div>
                    <div>
                        <label class="block text-[10px] font-bold text-zinc-500 uppercase mb-1">Ціна (₴)</label>
                        <input type="number" step="0.01" id="menu-price" required class="w-full bg-zinc-950 border border-zinc-800 rounded-xl p-3 text-zinc-200 focus:outline-none focus:border-indigo-500">
                    </div>
                </div>
                <div>
                    <label class="block text-[10px] font-bold text-zinc-500 uppercase mb-1">Категорія (Група)</label>
                    <input type="text" id="menu-category" required placeholder="Напр: Бургери, Напої" class="w-full bg-zinc-950 border border-zinc-800 rounded-xl p-3 text-zinc-200 focus:outline-none focus:border-indigo-500">
                </div>
                <div>
                    <label class="block text-[10px] font-bold text-zinc-500 uppercase mb-1">Опис складу</label>
                    <textarea id="menu-description" rows="2" class="w-full bg-zinc-950 border border-zinc-800 rounded-xl p-3 text-zinc-200 focus:outline-none focus:border-indigo-500 resize-none"></textarea>
                </div>
                
                <div>
                    <label class="block text-[10px] font-bold text-zinc-500 uppercase mb-1">Фото страви (Drag & Drop)</label>
                    <div id="drop-zone" class="w-full h-24 border-2 border-dashed border-zinc-800 rounded-xl flex flex-col items-center justify-center p-2 text-center bg-zinc-950/50 hover:border-indigo-500 transition-all cursor-pointer relative group mb-2">
                        <div class="space-y-1 group-hover:scale-95 transition-transform pointer-events-none">
                            <i class="fas fa-cloud-upload-alt text-lg text-zinc-500 group-hover:text-indigo-400" id="drop-icon"></i>
                            <p class="text-[10px] text-zinc-400"><span class="text-indigo-400 font-bold">Клікни</span> або перетягни файл</p>
                            <p id="file-name-indicator" class="text-[9px] text-zinc-600 truncate max-w-[200px]">Файл не обрано</p>
                        </div>
                        <input type="file" id="menu-file-input" accept="image/*" class="absolute inset-0 opacity-0 cursor-pointer">
                    </div>
                    <input type="text" id="menu-image" placeholder="Або встав URL посилання на фото" class="w-full bg-zinc-950 border border-zinc-800 rounded-xl p-2.5 text-[10px] text-zinc-400 focus:outline-none focus:border-indigo-500">
                </div>

                <div class="flex items-center gap-2 mt-2">
                    <input type="checkbox" id="menu-available" checked class="rounded bg-zinc-950 border-zinc-700 text-indigo-600 focus:ring-0 w-4 h-4">
                    <span class="text-xs font-bold text-zinc-300">Страва в наявності</span>
                </div>

                <div class="flex gap-3 pt-2">
                    <button type="button" onclick="resetMenuForm()" class="flex-1 bg-zinc-900 border border-zinc-800 py-3 rounded-xl text-zinc-400 font-bold">Очистити</button>
                    <button type="submit" class="flex-1 bg-indigo-600 hover:bg-indigo-500 py-3 rounded-xl text-white font-bold shadow-lg">Зберегти страву</button>
                </div>
            </form>
        </div>

        <div class="admin-card rounded-2xl p-5 w-full">
            <div class="flex justify-between items-center mb-4 border-b border-zinc-800 pb-2">
                <h3 class="text-sm font-black uppercase tracking-wider text-zinc-400">Асортимент</h3>
            </div>
            <div class="flex space-x-2 overflow-x-auto hide-scroll pb-3 mb-3 border-b border-zinc-900" id="admin-category-filter"></div>
            <div class="grid grid-cols-1 sm:grid-cols-2 xl:grid-cols-3 gap-3 max-h-[500px] overflow-y-auto pr-1" id="admin-menu-grid"></div>
        </div>
    </div>
    {% endif %}

    {% if role == 'master' or permissions.get('view_monitoring') %}
    <div id="content-monitoring" class="tab-content hidden space-y-4">
        <div class="flex justify-between items-center bg-zinc-900 p-4 rounded-xl border border-zinc-800">
            <div>
                <h2 class="text-lg font-black text-white">Живі екрани клієнтів</h2>
                <p class="text-[10px] text-zinc-400 mt-0.5">Контроль та ШІ-рекомендації</p>
            </div>
            <div class="flex items-center gap-3 bg-zinc-950 p-1.5 rounded-xl border border-zinc-800">
                <button onclick="changeTablesCount(-1)" class="bg-zinc-900 w-8 h-8 rounded-lg font-black text-white border border-zinc-700">-</button>
                <span id="tables-count-display-monitor" class="font-black text-sm text-indigo-400 w-6 text-center">12</span>
                <button onclick="changeTablesCount(1)" class="bg-zinc-900 w-8 h-8 rounded-lg font-black text-white border border-zinc-700">+</button>
            </div>
        </div>
        <div id="devices-container" class="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-4 gap-6"></div>
    </div>
    {% endif %}

    {% if role == 'master' or permissions.get('view_map') %}
    <div id="content-map" class="tab-content hidden space-y-4">
        <div class="flex justify-between items-center bg-zinc-900 p-4 rounded-xl border border-zinc-800">
            <div>
                <h2 class="text-lg font-black text-white">Карта залу (Canvas)</h2>
                <p class="text-[10px] text-zinc-400 mt-0.5">Візуалізація зайнятих та вільних столів</p>
            </div>
            <div class="flex items-center gap-3 bg-zinc-950 p-1.5 rounded-xl border border-zinc-800">
                <button onclick="changeTablesCount(-1)" class="bg-zinc-900 w-8 h-8 rounded-lg font-black text-white border border-zinc-700">-</button>
                <span id="tables-count-display-map" class="font-black text-sm text-indigo-400 w-6 text-center">12</span>
                <button onclick="changeTablesCount(1)" class="bg-zinc-900 w-8 h-8 rounded-lg font-black text-white border border-zinc-700">+</button>
            </div>
        </div>
        <div class="admin-card rounded-2xl p-6 overflow-x-auto">
            <canvas id="tableMapCanvas" width="900" height="420" class="bg-zinc-950 rounded-xl border border-zinc-800"></canvas>
        </div>
    </div>
    {% endif %}

    {% if role == 'master' or permissions.get('view_analytics') %}
    <div id="content-analytics" class="tab-content hidden space-y-6">
        <div class="flex justify-between items-center bg-zinc-900 p-4 rounded-xl border border-zinc-800 mb-2">
            <div>
                <h2 class="text-lg font-black text-white">Аналітика закладу</h2>
                <p class="text-[10px] text-zinc-400 mt-0.5">Ключові показники та графіки</p>
            </div>
            {% if settings.gemini_enabled %}
            <button onclick="openGeminiChat()" id="btn-open-gemini" class="bg-indigo-600 hover:bg-indigo-500 text-white font-bold text-xs px-4 py-2 rounded-xl flex items-center gap-2 shadow-lg transition-all">
                <i class="fas fa-robot"></i> Чат з Gemini
            </button>
            {% endif %}
        </div>
        
        <div class="grid grid-cols-2 md:grid-cols-4 gap-4 mb-2">
            <div class="admin-card rounded-2xl p-4 flex flex-col justify-center text-center">
                <span class="text-[10px] text-zinc-500 uppercase font-black">Загальна Виручка</span>
                <span id="stat-revenue" class="text-2xl font-black text-emerald-400 mt-1">0 ₴</span>
            </div>
            <div class="admin-card rounded-2xl p-4 flex flex-col justify-center text-center">
                <span class="text-[10px] text-zinc-500 uppercase font-black">Активні Чеки</span>
                <span id="stat-active" class="text-2xl font-black text-indigo-400 mt-1">0 шт</span>
            </div>
            <div class="admin-card rounded-2xl p-4 flex flex-col justify-center text-center">
                <span class="text-[10px] text-zinc-500 uppercase font-black">Рейтинг закладу</span>
                <span id="stat-rating" class="text-2xl font-black text-amber-400 mt-1">5.0</span>
            </div>
            <div class="admin-card rounded-2xl p-4 flex flex-col justify-center text-center">
                <span class="text-[10px] text-zinc-500 uppercase font-black">Столи Онлайн</span>
                <span id="stat-online" class="text-2xl font-black text-zinc-200 mt-1">0</span>
            </div>
        </div>
        
        <div class="grid grid-cols-1 lg:grid-cols-2 gap-6">
            <div class="admin-card p-5 rounded-2xl">
                <h3 class="text-sm font-black uppercase text-indigo-400 mb-4 border-b border-zinc-800 pb-2">Популярні Страви (Графік)</h3>
                <canvas id="salesChart" class="w-full max-h-[300px]"></canvas>
            </div>
            <div class="admin-card p-5 rounded-2xl">
                <h3 class="text-sm font-black uppercase text-indigo-400 mb-4 border-b border-zinc-800 pb-2">Топ Продажів (Кількість)</h3>
                <div id="top-sales-list" class="space-y-2"></div>
            </div>
        </div>
    </div>
    {% endif %}

    {% if role == 'master' or permissions.get('view_reviews') %}
    <div id="content-reviews" class="tab-content hidden space-y-4">
        <h2 class="text-lg font-black uppercase tracking-wider text-zinc-300">Відгуки Гостей</h2>
        <div class="grid grid-cols-1 md:grid-cols-3 xl:grid-cols-4 gap-4" id="admin-reviews-list"></div>
    </div>
    {% endif %}

    {% if role == 'master' or permissions.get('view_archive') %}
    <div id="content-archive" class="tab-content hidden space-y-6">
        <div class="grid grid-cols-1 lg:grid-cols-2 gap-6">
            <div class="admin-card rounded-2xl p-5">
                <h3 class="text-sm font-black uppercase tracking-wider mb-4 text-emerald-400 border-b border-zinc-800 pb-2"><i class="fas fa-check-circle mr-1.5"></i>Оплачені замовлення</h3>
                <div id="archive-orders-list" class="space-y-2 max-h-[500px] overflow-y-auto pr-1"></div>
            </div>
            <div class="admin-card rounded-2xl p-5">
                <h3 class="text-sm font-black uppercase tracking-wider mb-4 text-indigo-400 border-b border-zinc-800 pb-2"><i class="fas fa-history mr-1.5"></i>Логи сесій (Пристрої)</h3>
                <div id="archive-devices-list" class="space-y-2 max-h-[500px] overflow-y-auto pr-1"></div>
            </div>
        </div>
    </div>
    {% endif %}

    {% if role == 'master' %}
    <div id="content-settings" class="tab-content hidden space-y-6">
        <h2 class="text-lg font-black text-white mb-4">Системні Налаштування</h2>
        
        <div class="grid grid-cols-1 lg:grid-cols-2 gap-6">
            <div class="admin-card p-5 rounded-2xl flex flex-col gap-4">
                <h3 class="text-sm text-indigo-400 font-black uppercase border-b border-zinc-800 pb-2">Налаштування AI & Токени</h3>
                
                <div class="flex items-center justify-between">
                    <label class="flex items-center gap-3 cursor-pointer">
                        <input type="checkbox" id="setting-gemini-enabled" class="rounded bg-zinc-950 border-zinc-700 text-indigo-600 focus:ring-0 w-4 h-4" {% if settings.gemini_enabled %}checked{% endif %}>
                        <span class="text-xs font-bold text-zinc-300">Увімкнути AI Функціонал</span>
                    </label>
                    <label class="flex items-center gap-2 cursor-pointer">
                        <input type="checkbox" id="setting-gemini-autoreply" class="rounded bg-zinc-950 border-zinc-700 text-emerald-500 focus:ring-0 w-4 h-4" {% if settings.gemini_autoreply %}checked{% endif %}>
                        <span class="text-[10px] font-bold text-emerald-400">Авто-відповідь на відгуки</span>
                    </label>
                </div>
                
                <div class="space-y-2 mb-2 p-3 bg-zinc-900 border border-zinc-800 rounded-xl">
                    <span class="text-[9px] font-black uppercase tracking-widest text-zinc-500 block mb-1">Доступ до даних (Контекст ШІ)</span>
                    <div class="grid grid-cols-2 gap-2">
                        <label class="flex items-center gap-2 text-[10px] text-zinc-300"><input type="checkbox" id="gemini-acc-menu" class="rounded bg-zinc-950 border-zinc-700 text-indigo-500" {% if settings.gemini_access_menu %}checked{% endif %}> Меню та продажі</label>
                        <label class="flex items-center gap-2 text-[10px] text-zinc-300"><input type="checkbox" id="gemini-acc-orders" class="rounded bg-zinc-950 border-zinc-700 text-indigo-500" {% if settings.gemini_access_orders %}checked{% endif %}> Активні замовлення</label>
                        <label class="flex items-center gap-2 text-[10px] text-zinc-300"><input type="checkbox" id="gemini-acc-reviews" class="rounded bg-zinc-950 border-zinc-700 text-indigo-500" {% if settings.gemini_access_reviews %}checked{% endif %}> Відгуки клієнтів</label>
                        <label class="flex items-center gap-2 text-[10px] text-zinc-300"><input type="checkbox" id="gemini-acc-archive" class="rounded bg-zinc-950 border-zinc-700 text-indigo-500" {% if settings.gemini_access_archive %}checked{% endif %}> Архів (останні 50)</label>
                    </div>
                </div>
                
                <div class="border border-zinc-800 rounded-xl overflow-hidden bg-zinc-950/50">
                    <div class="bg-zinc-900 border-b border-zinc-800 p-2 flex justify-between items-center">
                        <span class="text-[10px] font-bold text-zinc-400 uppercase">API Ключі (Fallback-масив)</span>
                        <button onclick="addApiKeyRow()" class="bg-indigo-600/20 text-indigo-400 hover:bg-indigo-600/40 px-2 py-1 rounded text-[10px] font-bold transition-all">+ Додати ключ</button>
                    </div>
                    <div id="api-keys-container" class="p-2 space-y-2 max-h-[150px] overflow-y-auto hide-scroll">
                    </div>
                </div>
                
                <button onclick="saveSystemSettings()" class="bg-indigo-600 hover:bg-indigo-500 px-4 py-3 rounded-xl text-white font-bold text-xs transition-all w-max mt-auto">Зберегти конфігурацію</button>
            </div>

            <div class="admin-card p-5 rounded-2xl">
                <h3 class="text-sm text-emerald-400 font-black uppercase border-b border-zinc-800 pb-2 mb-4">Керування Користувачами</h3>
                
                <div class="mb-4 bg-zinc-900 border border-zinc-800 p-4 rounded-xl">
                    <input type="hidden" id="user-original-pw">
                    <div class="mb-3">
                        <label class="block text-[10px] font-bold text-zinc-500 uppercase mb-1">Пароль користувача (для входу)</label>
                        <input type="text" id="user-pw" placeholder="Створіть пароль..." class="w-full bg-zinc-950 border border-zinc-800 rounded-xl p-2.5 text-zinc-200 text-xs focus:outline-none focus:border-emerald-500">
                    </div>
                    
                    <p class="text-[10px] font-bold text-zinc-500 uppercase mb-2">Права доступу (Вкладки)</p>
                    <div class="grid grid-cols-2 gap-2 text-xs text-zinc-300 mb-4">
                        <label class="flex items-center gap-2"><input type="checkbox" id="perm-view_orders" class="rounded bg-zinc-950 border-zinc-700 text-emerald-500"> Замовлення</label>
                        <label class="flex items-center gap-2"><input type="checkbox" id="perm-view_menu" class="rounded bg-zinc-950 border-zinc-700 text-emerald-500"> Меню</label>
                        <label class="flex items-center gap-2"><input type="checkbox" id="perm-view_monitoring" class="rounded bg-zinc-950 border-zinc-700 text-emerald-500"> Екрани (Live)</label>
                        <label class="flex items-center gap-2"><input type="checkbox" id="perm-view_map" class="rounded bg-zinc-950 border-zinc-700 text-emerald-500"> Карта</label>
                        <label class="flex items-center gap-2"><input type="checkbox" id="perm-view_analytics" class="rounded bg-zinc-950 border-zinc-700 text-emerald-500"> Аналітика</label>
                        <label class="flex items-center gap-2"><input type="checkbox" id="perm-view_reviews" class="rounded bg-zinc-950 border-zinc-700 text-emerald-500"> Відгуки</label>
                        <label class="flex items-center gap-2"><input type="checkbox" id="perm-view_archive" class="rounded bg-zinc-950 border-zinc-700 text-emerald-500"> Архів</label>
                    </div>
                    
                    <div class="flex gap-2">
                        <button onclick="saveUser()" class="flex-1 bg-emerald-600 hover:bg-emerald-500 text-white rounded-xl py-2.5 text-xs font-bold transition-all">Створити / Зберегти</button>
                        <button onclick="resetUserForm()" class="flex-1 bg-zinc-800 hover:bg-zinc-700 text-zinc-300 rounded-xl py-2.5 text-xs font-bold transition-all">Очистити</button>
                    </div>
                </div>

                <div id="settings-users-list" class="space-y-2 max-h-[250px] overflow-y-auto pr-1 hide-scroll"></div>
            </div>
        </div>
    </div>
    {% endif %}

    <div id="gemini-chat-modal" class="draggable-window gemini-resizer hidden bg-zinc-950 border border-indigo-500 rounded-2xl flex flex-col shadow-2xl" style="top: 15%; right: 5%; width: 400px; height: 550px;">
        <div id="gemini-chat-header" class="bg-zinc-900 border-b border-zinc-800 p-3 flex justify-between items-center drag-header select-none rounded-t-2xl">
            <div class="flex items-center gap-2">
                <i class="fas fa-robot text-indigo-400"></i>
                <span class="text-xs font-black text-zinc-200 uppercase tracking-widest">Gemini Аналітик</span>
            </div>
            <div class="flex gap-1.5">
                <button onclick="toggleMinimizeGemini()" class="text-zinc-500 hover:text-indigo-400 font-bold bg-zinc-800 px-2.5 py-1 rounded-lg text-xs transition-colors"><i class="fas fa-minus"></i></button>
                <button onclick="closeGeminiChat()" class="text-zinc-500 hover:text-red-400 font-bold bg-zinc-800 px-2.5 py-1 rounded-lg text-xs transition-colors"><i class="fas fa-times"></i></button>
            </div>
        </div>
        
        <div id="gemini-chat-history" class="flex-1 overflow-y-auto p-4 space-y-4 hide-scroll bg-black/40">
            <div class="flex flex-col gap-1 items-start">
                <div class="gemini-msg bg-zinc-900 border border-indigo-500/30 text-zinc-200 text-xs p-3 rounded-xl rounded-tl-none max-w-[85%] shadow-[0_0_10px_rgba(99,102,241,0.1)]">
                    Привіт! Я твій елітний ШІ-помічник. Можу аналізувати продажі, знаходити проблемні відгуки, генерувати нові позиції меню (просто скажи, що додати) та підсвічувати інформацію прямо в інтерфейсі адмінки.
                </div>
            </div>
        </div>
        
        <div id="gemini-loading" class="hidden px-4 pb-2">
            <div class="bg-zinc-900 border border-indigo-500/50 rounded-xl w-max shadow-[0_0_15px_rgba(99,102,241,0.2)]">
                <div class="gemini-typing"><span></span><span></span><span></span></div>
            </div>
        </div>
        
        <div class="p-3 bg-zinc-900 border-t border-zinc-800 flex flex-col gap-2 rounded-b-2xl" id="gemini-input-area">
            <button onclick="sendQuickAnalysis()" class="bg-indigo-600/20 text-indigo-400 border border-indigo-500/30 hover:bg-indigo-600/40 rounded-xl px-3 py-1.5 text-[10px] font-black uppercase tracking-widest transition-all w-full flex items-center justify-center gap-2">
                <i class="fas fa-bolt text-amber-400"></i> Швидкий Аналіз Інформації
            </button>
            <div class="flex gap-2">
                <input type="text" id="gemini-chat-input" placeholder="Напишіть запит або запитання..." class="flex-1 bg-zinc-950 border border-zinc-800 rounded-xl px-3 py-2 text-xs text-zinc-200 focus:outline-none focus:border-indigo-500" onkeypress="if(event.key === 'Enter') sendGeminiMessage()">
                <button onclick="sendGeminiMessage()" class="bg-indigo-600 hover:bg-indigo-500 text-white rounded-xl px-4 py-2 text-xs font-bold transition-colors">
                    <i class="fas fa-paper-plane"></i>
                </button>
            </div>
        </div>
    </div>

    <div id="review-orders-modal" class="fixed inset-0 z-[100] bg-black/80 backdrop-blur-sm hidden items-center justify-center p-4">
        <div class="bg-zinc-950 border border-zinc-800 p-5 rounded-2xl w-full max-w-sm flex flex-col max-h-[80vh]">
            <div class="flex justify-between items-center mb-3 border-b border-zinc-800 pb-2">
                <h3 class="text-sm font-black uppercase text-indigo-400" id="review-orders-title">Замовлення столу</h3>
                <button onclick="closeReviewOrdersModal()" class="text-zinc-500 font-bold"><i class="fas fa-times"></i></button>
            </div>
            <div id="review-orders-list" class="flex-1 overflow-y-auto space-y-2 pr-1 hide-scroll"></div>
        </div>
    </div>

    <script>
        const socket = io();

        // ------------------ Загальні функції (Таби) ------------------
        function switchTab(tabId) {
            document.querySelectorAll('.tab-btn').forEach(btn => btn.classList.remove('active', 'text-white'));
            document.querySelectorAll('.tab-btn').forEach(btn => btn.classList.add('text-zinc-400'));
            
            const activeBtn = document.getElementById(`tab-${tabId}`);
            if(activeBtn) {
                activeBtn.classList.add('active', 'text-white');
                activeBtn.classList.remove('text-zinc-400');
            }
            
            document.querySelectorAll('.tab-content').forEach(content => content.classList.add('hidden'));
            const activeContent = document.getElementById(`content-${tabId}`);
            if(activeContent) activeContent.classList.remove('hidden');
        }

        socket.on('connect', () => {
            socket.emit('join_admin_room');
        });

        // ------------------ Замовлення (Drag & Drop) ------------------
        let allOrders = [];
        socket.on('orders_sync', (data) => {
            allOrders = data;
            renderOrders();
        });

        function renderOrders() {
            const pendingList = document.getElementById('queue-pending');
            const cookingList = document.getElementById('queue-cooking');
            const readyList = document.getElementById('queue-ready');
            
            if(!pendingList) return;
            
            let counts = { pending: 0, cooking: 0, ready: 0 };
            
            pendingList.innerHTML = ''; cookingList.innerHTML = ''; readyList.innerHTML = '';
            
            allOrders.forEach(order => {
                if(order.status === 'Закрито') return;
                
                counts[order.status] = (counts[order.status] || 0) + 1;
                
                const cardHtml = `
                    <div id="order-${order._id}" draggable="true" ondragstart="drag(event)" class="bg-zinc-900 border border-zinc-800 p-3 rounded-xl cursor-move shadow-md hover:border-indigo-500/50 transition-colors">
                        <div class="flex justify-between items-start mb-2">
                            <div>
                                <span class="font-black text-xs text-white">#${order.order_number}</span>
                                <span class="text-[10px] text-zinc-500 ml-2">${order.time_str.split(' ')[1]}</span>
                            </div>
                            <span class="text-[10px] font-bold bg-zinc-800 px-2 py-0.5 rounded text-indigo-400">Стіл ${order.table}</span>
                        </div>
                        <div class="space-y-1 mb-3">
                            ${order.items.map(i => `<div class="text-[11px] text-zinc-300 flex justify-between"><span>${i.name} x${i.qty}</span><span>${i.price*i.qty} ₴</span></div>`).join('')}
                        </div>
                        ${order.comment ? `<div class="text-[10px] text-amber-500 bg-amber-500/10 p-1.5 rounded mb-2 font-bold"><i class="fas fa-comment-alt mr-1"></i> ${order.comment}</div>` : ''}
                        <div class="flex justify-between items-center border-t border-zinc-800 pt-2">
                            <span class="font-black text-xs text-emerald-400">${order.total_price} ₴</span>
                            ${order.status === 'ready' ? `<button onclick="closeOrder('${order._id}')" class="bg-emerald-600 text-white text-[10px] px-2 py-1 rounded font-bold">Закрити чек</button>` : ''}
                        </div>
                    </div>
                `;
                
                if(order.status === 'pending') pendingList.innerHTML += cardHtml;
                else if(order.status === 'cooking') cookingList.innerHTML += cardHtml;
                else if(order.status === 'ready') readyList.innerHTML += cardHtml;
            });
            
            document.getElementById('count-pending').innerText = counts.pending;
            document.getElementById('count-cooking').innerText = counts.cooking;
            document.getElementById('count-ready').innerText = counts.ready;
        }

        function allowDrop(ev) { ev.preventDefault(); }
        function drag(ev) { ev.dataTransfer.setData("id", ev.target.id.replace('order-', '')); }
        function handleDrop(ev, newStatus) {
            ev.preventDefault();
            const id = ev.dataTransfer.getData("id");
            unhighlightDropzone('queue-' + newStatus);
            if(id) socket.emit('order_status_update', { id: id, status: newStatus });
        }
        function highlightDropzone(id) { document.getElementById(id).parentElement.classList.add('drag-over'); }
        function unhighlightDropzone(id) { document.getElementById(id).parentElement.classList.remove('drag-over'); }
        function closeOrder(id) { socket.emit('order_status_update', { id: id, status: 'Закрито' }); }

        // ------------------ Меню ------------------
        let currentAdminCategory = 'Всі';
        let allMenu = [];
        socket.on('menu_sync', (data) => {
            allMenu = data;
            renderAdminMenu();
        });

        function renderAdminMenu() {
            const grid = document.getElementById('admin-menu-grid');
            const bar = document.getElementById('admin-category-filter');
            if(!grid) return;
            
            let cats = ['Всі', ...new Set(allMenu.map(i => i.category))];
            bar.innerHTML = cats.map(c => `<button onclick="setAdminCategory('${c}')" class="px-3 py-1 rounded-lg text-xs font-bold transition-all border ${currentAdminCategory === c ? 'bg-indigo-600 text-white border-indigo-600' : 'bg-zinc-900 text-zinc-400 border-zinc-800'}">${c}</button>`).join('');

            let filtered = currentAdminCategory === 'Всі' ? allMenu : allMenu.filter(i => i.category === currentAdminCategory);
            
            grid.innerHTML = filtered.map(item => `
                <div class="bg-zinc-900 border border-zinc-800 rounded-xl p-3 flex gap-3 items-center">
                    ${item.image ? `<img src="${item.image}" class="w-16 h-16 object-cover rounded-lg">` : `<div class="w-16 h-16 bg-zinc-800 rounded-lg flex items-center justify-center text-xl">🍽️</div>`}
                    <div class="flex-1">
                        <h4 class="font-black text-xs text-white">${item.name}</h4>
                        <div class="text-[10px] text-zinc-400 mt-1">${item.price} ₴ | ${item.category} ${!item.available ? '| <span class="text-red-400">Немає</span>' : ''}</div>
                        <div class="flex gap-2 mt-2">
                            <button onclick="editMenuItem('${item._id}')" class="text-[10px] bg-zinc-800 text-indigo-400 px-2 py-1 rounded font-bold hover:bg-zinc-700">Редагувати</button>
                            <button onclick="deleteMenuItem('${item._id}')" class="text-[10px] bg-zinc-800 text-red-400 px-2 py-1 rounded font-bold hover:bg-zinc-700">Видалити</button>
                        </div>
                    </div>
                </div>
            `).join('');
        }

        function setAdminCategory(cat) { currentAdminCategory = cat; renderAdminMenu(); }

        function saveMenuItem(e) {
            e.preventDefault();
            const id = document.getElementById('menu-id').value;
            socket.emit('menu_save', {
                id: id ? id : null,
                name: document.getElementById('menu-name').value,
                price: document.getElementById('menu-price').value,
                category: document.getElementById('menu-category').value,
                description: document.getElementById('menu-description').value,
                image: document.getElementById('menu-image').value,
                available: document.getElementById('menu-available').checked
            });
            resetMenuForm();
        }

        function editMenuItem(id) {
            const item = allMenu.find(i => i._id === id);
            if(item) {
                document.getElementById('menu-id').value = item._id;
                document.getElementById('menu-name').value = item.name;
                document.getElementById('menu-price').value = item.price;
                document.getElementById('menu-category').value = item.category;
                document.getElementById('menu-description').value = item.description || '';
                document.getElementById('menu-image').value = item.image || '';
                document.getElementById('menu-available').checked = item.available !== false;
                window.scrollTo(0, 0);
            }
        }

        function deleteMenuItem(id) {
            if(confirm('Видалити страву?')) socket.emit('menu_delete', { id: id });
        }

        function resetMenuForm() {
            document.getElementById('menu-form').reset();
            document.getElementById('menu-id').value = '';
        }

        // ------------------ Екрани / Моніторинг ------------------
        let maxTables = 12;
        socket.on('devices_sync', (devices) => {
            const container = document.getElementById('devices-container');
            if(!container) return;
            
            container.innerHTML = Object.entries(devices).map(([uuid, dev]) => {
                let badgeColor = dev.modal !== 'none' ? 'bg-amber-500/20 text-amber-500 border-amber-500/50' : 'bg-emerald-500/20 text-emerald-400 border-emerald-500/50';
                let stateText = dev.modal !== 'none' ? 'В меню ('+dev.modal+')' : 'Переглядає: ' + dev.category;
                
                // Відображаємо тему
                let themeName = dev.theme || 'dark';
                
                return `
                    <div class="bg-zinc-900 border border-zinc-800 rounded-xl overflow-hidden relative shadow-lg">
                        <div class="p-2 border-b border-zinc-800 flex justify-between items-center bg-zinc-950">
                            <div class="flex items-center gap-2">
                                <div class="w-6 h-6 rounded bg-indigo-600 flex items-center justify-center font-black text-white text-[10px]">${dev.table}</div>
                                <span class="text-[10px] font-bold text-zinc-400 truncate max-w-[100px]">${uuid}</span>
                            </div>
                            <span class="text-[9px] font-bold px-1.5 py-0.5 rounded border ${badgeColor}">${stateText}</span>
                        </div>
                        <div class="relative w-full aspect-[9/16] bg-black">
                            <img id="stream-${uuid}" class="w-full h-full object-contain opacity-80" alt="Очікування екрану..." />
                            
                            <div class="absolute bottom-2 left-2 right-2 bg-black/60 backdrop-blur-sm border border-zinc-700 rounded-lg p-2 flex justify-between items-center">
                                <div class="text-[9px] text-zinc-300">
                                    Тема: <span class="text-indigo-400 font-bold">${themeName}</span><br>
                                    Кошик: <span class="text-emerald-400 font-bold">${dev.cart_total} ₴</span>
                                </div>
                                <button onclick="sendPromo('${uuid}')" class="bg-indigo-600 hover:bg-indigo-500 text-white text-[9px] px-2 py-1 rounded font-bold shadow-md"><i class="fas fa-gift"></i> Промо</button>
                            </div>
                        </div>
                    </div>
                `;
            }).join('');
        });

        socket.on('receive_frame', (data) => {
            const img = document.getElementById(`stream-${data.uuid}`);
            if(img) img.src = data.frame;
        });

        function sendPromo(uuid) {
            const item = prompt("Назва страви для рекомендації:");
            if(item) socket.emit('admin_puppet_promo', { uuid: uuid, item_name: item });
        }

        // ------------------ Інші функції (Спрощено для завершеності) ------------------
        function changeTablesCount(delta) { maxTables += delta; if(maxTables < 1) maxTables = 1; document.getElementById('tables-count-display-monitor').innerText = maxTables; document.getElementById('tables-count-display-map').innerText = maxTables; }
        
        socket.on('analytics_sync', (stats) => {
            if(document.getElementById('stat-revenue')) {
                document.getElementById('stat-revenue').innerText = stats.total_revenue + ' ₴';
                document.getElementById('stat-active').innerText = stats.active_orders + ' шт';
                document.getElementById('stat-rating').innerText = stats.avg_rating;
                document.getElementById('stat-online').innerText = stats.devices_online;
            }
        });
        
        socket.on('reviews_sync', (reviews) => {
            const list = document.getElementById('admin-reviews-list');
            if(list) list.innerHTML = reviews.map(r => `<div class="bg-zinc-900 border border-zinc-800 p-3 rounded-xl"><div class="flex justify-between items-center mb-2"><span class="font-bold text-xs text-white">${r.name}</span><button onclick="deleteReview('${r._id}')" class="text-red-400"><i class="fas fa-trash"></i></button></div><p class="text-[11px] text-zinc-300">${r.text}</p></div>`).join('');
        });
        
        function deleteReview(id) { if(confirm('Видалити?')) socket.emit('reviews_delete', {id: id}); }
        
        function closeReviewOrdersModal() { document.getElementById('review-orders-modal').classList.add('hidden'); document.getElementById('review-orders-modal').classList.remove('flex'); }

        // Gemini Chat Logic
        function openGeminiChat() { document.getElementById('gemini-chat-modal').classList.remove('hidden'); }
        function closeGeminiChat() { document.getElementById('gemini-chat-modal').classList.add('hidden'); }
        function toggleMinimizeGemini() { document.getElementById('gemini-chat-modal').classList.toggle('gemini-minimized'); }

        function sendGeminiMessage() {
            const input = document.getElementById('gemini-chat-input');
            const msg = input.value.trim();
            if(!msg) return;
            
            document.getElementById('gemini-chat-history').innerHTML += `
                <div class="flex flex-col gap-1 items-end">
                    <div class="bg-indigo-600 text-white text-xs p-3 rounded-xl rounded-tr-none max-w-[85%] shadow-sm">${msg}</div>
                </div>
            `;
            input.value = '';
            document.getElementById('gemini-loading').classList.remove('hidden');
            document.getElementById('gemini-chat-history').scrollTop = 9999;
            socket.emit('chat_gemini', { message: msg });
        }
        
        function sendQuickAnalysis() {
            const msg = "Зроби короткий підсумок продажів та проаналізуй останні відгуки. Які страви варто просувати?";
            document.getElementById('gemini-chat-input').value = msg;
            sendGeminiMessage();
        }

        socket.on('gemini_chat_reply', (data) => {
            document.getElementById('gemini-loading').classList.add('hidden');
            let formattedHtml = marked.parse(data.msg);
            document.getElementById('gemini-chat-history').innerHTML += `
                <div class="flex flex-col gap-1 items-start">
                    <div class="gemini-msg bg-zinc-900 border border-indigo-500/30 text-zinc-200 text-xs p-3 rounded-xl rounded-tl-none max-w-[85%] shadow-[0_0_10px_rgba(99,102,241,0.1)]">
                        ${formattedHtml}
                    </div>
                </div>
            `;
            document.getElementById('gemini-chat-history').scrollTop = 9999;
        });

        // Basic Draggable Window
        const modal = document.getElementById("gemini-chat-modal");
        const header = document.getElementById("gemini-chat-header");
        let isDragging = false; let offset = [0,0];
        header.addEventListener('mousedown', function(e) {
            isDragging = true;
            offset = [
                modal.offsetLeft - e.clientX,
                modal.offsetTop - e.clientY
            ];
        });
        document.addEventListener('mouseup', function() { isDragging = false; });
        document.addEventListener('mousemove', function(e) {
            if (isDragging) {
                modal.style.left = (e.clientX + offset[0]) + 'px';
                modal.style.top  = (e.clientY + offset[1]) + 'px';
            }
        });
        
        function exportDatabase() { window.location.href = '/export_db'; }
        function clearDatabase() { if(confirm('ТОЧНО ВИДАЛИТИ ВСЕ?')) socket.emit('admin_clear_db'); }
        
    </script>
</body>
</html>
"""

if __name__ == '__main__':
    socketio.run(app, debug=True, port=5000, host='0.0.0.0')
