from flask import Flask, render_template, request, redirect, url_for, session, flash
from flask_socketio import SocketIO, emit
from TikTokLive import TikTokLiveClient
from TikTokLive.events import ConnectEvent, CommentEvent, LikeEvent, GiftEvent
import threading
import asyncio
import os
import json
import re
import time
import uuid
from collections import defaultdict
from datetime import datetime

# ============ FIREBASE ============
import firebase_admin
from firebase_admin import credentials, firestore

if not firebase_admin._apps:
    try:
        cred_path = os.environ.get('GOOGLE_APPLICATION_CREDENTIALS', 'firebase-credentials.json')
        if os.path.exists(cred_path):
            cred = credentials.Certificate(cred_path)
            firebase_admin.initialize_app(cred)
            print(f"✅ Firebase desde archivo: {cred_path}")
        else:
            cred_json = os.environ.get('FIREBASE_CREDENTIALS')
            if cred_json:
                cred = credentials.Certificate(json.loads(cred_json))
                firebase_admin.initialize_app(cred)
                print("✅ Firebase desde variable")
            else:
                print("⚠️ Firebase NO configurado")
    except Exception as e:
        print(f"❌ Error Firebase: {e}")

db = firestore.client() if firebase_admin._apps else None

# ============ FLASK + SOCKET.IO ============
app = Flask(__name__)
app.secret_key = os.environ.get('SECRET_KEY', 'top-tap-tap-2026')
socketio = SocketIO(app, cors_allowed_origins="*", async_mode='threading')

# ============ ESTADO GLOBAL ============
client = None
client_thread = None
ranking = {}
config_voz = {
    'vozActivada': False,
    'bloquearGroserias': True,
    'bloquearEmojis': False,
    'bloquearEnlaces': True,
    'bloquearSpam': True
}
historial = defaultdict(list)
usuario_actual = None
session_id = None  # ✅ Identificador único de la sesión actual

GROSERIAS = ['puta','puto','mierda','pendejo','pendeja','idiota','estupido','imbecil',
             'cabron','cabrona','hijo de puta','verga','culo','coño','carajo','joder',
             'chingar','chingada','maricon','bruto','tonto','pinche','naco','wey','guey','güey']

EMOJI_RE = re.compile(
    "["
    "\U0001F1E0-\U0001F1FF\U0001F300-\U0001F5FF\U0001F600-\U0001F64F"
    "\U0001F680-\U0001F6FF\U0001F700-\U0001F77F\U0001F900-\U0001F9FF"
    "\U0001FA00-\U0001FAFF\U00002600-\U000027BF\U0000FE00-\U0000FE0F"
    "\U0000200D\U0001F3FB-\U0001F3FF"
    "]+", flags=re.UNICODE)

TEXTO_PERMITIDO_RE = re.compile(r"[^a-zA-ZáéíóúÁÉÍÓÚñÑüÜ0-9\s.,!?¿¡:;'-]")

# ============ FUNCIONES AUXILIARES ============
def get_uid(u):
    return getattr(u,'unique_id',None) or getattr(u,'uniqueId',None) or str(getattr(u,'id','?'))

def get_nick(u):
    return getattr(u,'nickname',None) or getattr(u,'uniqueId','Usuario')

def get_avatar(u):
    try:
        if hasattr(u,'avatar_thumb') and u.avatar_thumb and hasattr(u.avatar_thumb,'url_list'):
            return u.avatar_thumb.url_list[0] if u.avatar_thumb.url_list else None
    except:
        pass
    return None

def filtrar(uid, texto):
    if not texto.strip():
        return False, "Vacío"
    if config_voz['bloquearGroserias'] and any(g in texto.lower() for g in GROSERIAS):
        return False, "Grosería"
    if config_voz['bloquearEmojis'] and EMOJI_RE.search(texto):
        return False, "Emoji"
    if config_voz['bloquearEnlaces'] and re.search(r'http[s]?://\S+|www\.\S+', texto):
        return False, "Enlace"
    if config_voz['bloquearSpam']:
        ahora = datetime.now()
        historial[uid] = [(m,t) for m,t in historial[uid] if (ahora-t).total_seconds() < 10]
        if any(m == texto for m,t in historial[uid]):
            return False, "Spam"
        historial[uid].append((texto, ahora))
    return True, ""

def limpiar_tts(t):
    t = EMOJI_RE.sub('', t)
    t = re.sub(r'http[s]?://\S+|www\.\S+', '', t)
    t = re.sub(r'@[^\s]+', '', t)
    t = TEXTO_PERMITIDO_RE.sub('', t)
    return re.sub(r'\s+', ' ', t).strip()

def limpiar_nombre(n):
    n = EMOJI_RE.sub('', n)
    n = re.sub(r'[^a-zA-ZáéíóúÁÉÍÓÚñÑüÜ\s]', '', n).strip()
    return n if n else "Usuario"

def limpiar_datos():
    global ranking, historial
    ranking.clear()
    historial.clear()
    print("🧹 Datos limpiados")

# ============ CALLBACKS CON SESSION_ID ============
def crear_callbacks(sid):
    """Crea callbacks que solo procesan eventos si el session_id coincide"""
    
    async def on_connect(event):
        if session_id != sid:
            print(f'⚠️ Callback antiguo ignorado (connect)')
            return
        print(f'✅ Conectado! Room ID: {event.room_id}')
        socketio.emit('log', {'msg': f'✅ Conectado a @{usuario_actual}', 'type': 'success'})
        socketio.emit('ranking', [])

    async def on_comment(event):
        if session_id != sid:
            return  # ✅ Ignorar eventos de sesiones antiguas
        try:
            uid = get_uid(event.user)
            nick = get_nick(event.user)
            texto = event.comment
            print(f'💬 {nick}: {texto}')
            socketio.emit('chat', {
                'nickname': nick,
                'comment': texto,
                'avatar': get_avatar(event.user),
                'uniqueId': uid
            })
            ok, razon = filtrar(uid, texto)
            if not ok:
                socketio.emit('log', {'msg': f'🚫 {razon}: {nick}', 'type': 'error'})
                return
            if config_voz['vozActivada']:
                limpio = limpiar_tts(texto)
                if limpio:
                    socketio.emit('tts', {'texto': f"{limpiar_nombre(nick)} dice: {limpio}"})
        except Exception as e:
            print(f'❌ on_comment: {e}')

    async def on_like(event):
        if session_id != sid:
            return
        try:
            uid = get_uid(event.user)
            nick = get_nick(event.user)
            likes = getattr(event,'like_count', getattr(event,'total_count',1))
            avatar = get_avatar(event.user)
            if uid not in ranking:
                ranking[uid] = {'uniqueId':uid,'nickname':nick,'avatar':avatar,'totalLikes':0}
            ranking[uid]['totalLikes'] += likes
            ranking[uid]['nickname'] = nick
            if avatar:
                ranking[uid]['avatar'] = avatar
            socketio.emit('like', {
                'nickname': nick,
                'likes': likes,
                'avatar': avatar,
                'uniqueId': uid
            })
            top = sorted(ranking.values(), key=lambda x: x['totalLikes'], reverse=True)[:6]
            socketio.emit('ranking', top)
        except Exception as e:
            print(f'❌ on_like: {e}')

    async def on_gift(event):
        if session_id != sid:
            return
        try:
            nick = get_nick(event.user)
            socketio.emit('log', {
                'msg': f'🎁 {nick} envió {event.gift.name} ({event.gift.diamond_count} 💎)',
                'type': 'success'
            })
        except Exception as e:
            print(f'❌ on_gift: {e}')

    return on_connect, on_comment, on_like, on_gift

# ============ RUTAS PÚBLICAS ============
@app.route('/')
def home():
    return render_template('landing.html')

@app.route('/register', methods=['GET','POST'])
def register():
    if request.method == 'POST':
        nombre = request.form.get('nombre','').strip()
        email = request.form.get('email','').strip().lower()
        password = request.form.get('password','')
        confirm = request.form.get('confirmPassword','')
        if not nombre or not email or not password:
            flash('Todos los campos son obligatorios','error')
            return render_template('register.html')
        if password != confirm:
            flash('Las contraseñas no coinciden','error')
            return render_template('register.html')
        if len(password) < 6:
            flash('Mínimo 6 caracteres','error')
            return render_template('register.html')
        if db is None:
            flash('Base de datos no configurada','error')
            return render_template('register.html')
        try:
            ref = db.collection('streamers').document(email)
            if ref.get().exists:
                flash('Este correo ya está registrado','error')
                return render_template('register.html')
            ref.set({
                'nombre': nombre,
                'email': email,
                'password': password,
                'fecha_registro': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
                'tiktok_username': ''
            })
            print(f'✅ Registrado: {nombre} ({email})')
            flash('Cuenta creada exitosamente','success')
            return redirect(url_for('login'))
        except Exception as e:
            print(f'❌ Error registro: {e}')
            flash('Error al registrar','error')
            return render_template('register.html')
    return render_template('register.html')

@app.route('/login', methods=['GET','POST'])
def login():
    if request.method == 'POST':
        email = request.form.get('email','').strip().lower()
        password = request.form.get('password','')
        if not email or not password:
            flash('Correo y contraseña obligatorios','error')
            return render_template('login.html')
        if db is None:
            flash('Base de datos no configurada','error')
            return render_template('login.html')
        try:
            doc = db.collection('streamers').document(email).get()
            if doc.exists and doc.to_dict().get('password') == password:
                session['user_id'] = email
                session['user_name'] = doc.to_dict().get('nombre', email)
                print(f'✅ Login: {email}')
                return redirect(url_for('dashboard'))
            else:
                flash('Credenciales incorrectas','error')
                return render_template('login.html')
        except Exception as e:
            print(f'❌ Error login: {e}')
            flash('Error al iniciar sesión','error')
            return render_template('login.html')
    return render_template('login.html')

@app.route('/logout')
def logout():
    session.clear()
    return redirect(url_for('home'))

@app.route('/dashboard')
def dashboard():
    if 'user_id' not in session:
        return redirect(url_for('login'))
    return render_template('index.html')

@app.route('/overlay')
def overlay():
    return render_template('overlay.html')

# ============ SOCKET.IO EVENTS ============
@socketio.on('conectar')
def handle_conectar(data):
    global client, client_thread, usuario_actual, session_id
    
    if 'user_id' not in session:
        emit('log', {'msg':'❌ Debes iniciar sesión','type':'error'})
        return
    
    username = data['username'].replace('@','').strip()
    if not username:
        return

    # ✅ Generar nuevo session_id
    nuevo_session_id = str(uuid.uuid4())
    
    # ✅ Si ya hay un cliente, detenerlo
    if client is not None:
        print(f'🛑 Deteniendo cliente anterior (@{usuario_actual})...')
        socketio.emit('log', {'msg': f'🛑 Deteniendo conexión anterior...', 'type': 'info'})
        try:
            client.stop()
        except Exception as e:
            print(f'⚠️ Error al detener: {e}')
        
        if client_thread and client_thread.is_alive():
            client_thread.join(timeout=5)
        
        client = None
        client_thread = None
        time.sleep(2)  # Dar tiempo para liberar recursos

    # ✅ Limpiar datos y actualizar session_id
    limpiar_datos()
    usuario_actual = username
    session_id = nuevo_session_id  # ✅ Actualizar session_id
    
    print(f'🔄 Conectando a @{username} (session: {session_id[:8]}...)')
    socketio.emit('log', {'msg': f'🔄 Conectando a @{username}...', 'type': 'info'})
    socketio.emit('log', {'msg': f'🧹 Datos anteriores limpiados', 'type': 'info'})
    socketio.emit('ranking', [])

    # ✅ Crear nuevo cliente
    client = TikTokLiveClient(unique_id=username)
    
    # ✅ Crear callbacks con el session_id actual
    on_connect, on_comment, on_like, on_gift = crear_callbacks(nuevo_session_id)
    
    # ✅ Registrar callbacks
    client.add_listener(ConnectEvent, on_connect)
    client.add_listener(CommentEvent, on_comment)
    client.add_listener(LikeEvent, on_like)
    client.add_listener(GiftEvent, on_gift)

    def run_tiktok():
        global client_thread
        try:
            print(f'🚀 Iniciando TikTokLive @{username}...')
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            loop.run_until_complete(client.run())
        except Exception as e:
            print(f'❌ Error TikTokLive: {e}')
        finally:
            try:
                loop.close()
            except:
                pass
            client_thread = None

    client_thread = threading.Thread(target=run_tiktok, daemon=True)
    client_thread.start()

@socketio.on('desconectar')
def handle_desconectar():
    global client, client_thread, usuario_actual, session_id
    
    print('🛑 Desconectando...')
    socketio.emit('log', {'msg': '🛑 Desconectando...', 'type': 'info'})
    
    if client is not None:
        try:
            client.stop()
        except:
            pass
        
        if client_thread and client_thread.is_alive():
            client_thread.join(timeout=5)
    
    client = None
    client_thread = None
    usuario_actual = None
    session_id = None  # ✅ Limpiar session_id
    limpiar_datos()
    socketio.emit('ranking', [])
    socketio.emit('log', {'msg':'📴 Desconectado y datos limpiados','type':'info'})

@socketio.on('config-voz')
def handle_config(config):
    global config_voz
    for k in config_voz:
        if k in config:
            config_voz[k] = config[k]
    estado = "ACTIVADO" if config_voz['vozActivada'] else "DESACTIVADO"
    socketio.emit('log', {
        'msg': f'🔊 Chat de voz {estado}',
        'type': 'success' if config_voz['vozActivada'] else 'info'
    })

# ============ INICIO ============
if __name__ == '__main__':
    port = int(os.environ.get('PORT', 10000))
    print(f'🚀 Top Tap Tap - Puerto {port}')
    from waitress import serve
    serve(app, host='0.0.0.0', port=port)