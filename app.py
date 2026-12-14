"""
VIANE DELICATESSEN - backend Flask listo para Vercel.

- Base de datos: Postgres (Supabase) a traves de DATABASE_URL.
- Imagenes / audio / video subidos desde el navegador: se guardan en Supabase
  (tabla "media") y se muestran desde /media/<id>. No se pierden al actualizar
  ni al cerrar la web, y no necesitan ninguna llave extra.
- Sesion de administrador: SECRET_KEY, ADMIN_EMAIL, ADMIN_PASSWORD.
- Cloudinary es OPCIONAL: solo se usa para videos/audios grandes (/api/upload-signature).

Vercel NO conserva archivos locales entre peticiones, por eso no se usa
SQLite ni la carpeta static/uploads.

Novedades de esta version (esquema v3, se migra solo, sin perder datos):
- Seguimiento de pedidos tolerante: acepta minusculas, espacios, guiones raros o sin el
  prefijo "VIA-", y distingue "pedido no existe" de "error de conexion".
- El costo de envio se calcula en el servidor y se suma al total del pedido.
- Los pedidos guardan direccion, metodo de entrega y sector.
- Categoria "personalizado": solo aparece en "Todos" y en su propia categoria.
- Pedidos "Entregado" o "Terminado" pasan solos a Ventas; /api/sales devuelve
  desglose de montos y porcentaje de ventas por sector.
- Reproductor flotante: ajustes music_url, music_title y music_kind.
- Categorias gestionables desde el panel (crear, renombrar, ocultar, eliminar).
- Vendedores (esquema v4): codigo multiuso, descuento al cliente y comision del vendedor.
- Modulos AISLADOS en viane_extras.py (afiliados, reembolsos, pagos a vendedores); aqui solo hay
  los ganchos minimos (ORDER_HOOKS, estado 'Reembolsado' y el registro al final del archivo).
- Esquema v7: correo opcional del cliente y envio gratis desde un monto (Panel -> Tienda).
- Esquema v5: % de descuento y de comision EDITABLES por vendedor, ventas con borrado
  logico (papelera de 12 meses, reactivables) y control de costos (insumos, recetas, ganancia neta).
"""
import io
import os
import json
import hmac
import time
import secrets
import re
import unicodedata
from contextlib import contextmanager
from datetime import datetime, timezone, timedelta
from functools import wraps
from threading import Lock
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode, quote, unquote

from pathlib import Path
from flask import Flask, request, jsonify, session, send_from_directory, send_file
from werkzeug.exceptions import HTTPException, NotFound, RequestEntityTooLarge
from werkzeug.utils import secure_filename
from werkzeug.security import check_password_hash

import infra  # cache, replica de lectura, cola de trabajos y mantenimiento

# Vercel busca esta variable "app" al nivel principal del archivo.
app = Flask(__name__)
TEMPLATES_DIR = Path(__file__).resolve().parent / 'templates'

try:  # solo para desarrollo local (archivo .env); en Vercel no hace nada
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass


def _limpiar_cloudinary_url():
    """Arregla errores comunes al pegar CLOUDINARY_URL en Vercel: comillas, el texto
    'CLOUDINARY_URL=' delante, o los signos < > de los ejemplos."""
    v = (os.environ.get('CLOUDINARY_URL') or '').strip().strip('"').strip("'").strip()
    if not v:
        return
    if v.upper().startswith('CLOUDINARY_URL='):
        v = v.split('=', 1)[1]
    os.environ['CLOUDINARY_URL'] = v.strip().strip('"').strip("'").replace('<', '').replace('>', '').strip()


_limpiar_cloudinary_url()

# Si una de estas librerias falla, el sitio sigue abierto y /api/health dice cual es el problema
# (el detalle queda en los Logs de Vercel). Asi no aparece un 500 generico.
try:
    import cloudinary
    import cloudinary.uploader
    import cloudinary.utils
except Exception as exc:
    cloudinary = None
    print(f'[VIANE] Cloudinary no disponible (es opcional): {exc!r}')

try:
    import psycopg
    from psycopg.rows import dict_row
except Exception as exc:
    psycopg = None
    print(f'[VIANE] psycopg no disponible (revisa requirements.txt): {exc!r}')

# ---------------------------------------------------------------------------
# Configuracion
# ---------------------------------------------------------------------------
IS_VERCEL = bool(os.environ.get('VERCEL') or os.environ.get('VERCEL_ENV'))

ALLOWED_IMAGES = {'png', 'jpg', 'jpeg', 'webp', 'gif'}
ALLOWED_AUDIO_VIDEO = {'mp4', 'mp3', 'wav', 'ogg', 'm4a'}
ALLOWED_MEDIA = ALLOWED_IMAGES | ALLOWED_AUDIO_VIDEO
MEDIA_TYPES = {
    'png': 'image/png', 'jpg': 'image/jpeg', 'jpeg': 'image/jpeg', 'webp': 'image/webp',
    'gif': 'image/gif', 'mp4': 'video/mp4', 'mp3': 'audio/mpeg', 'wav': 'audio/wav',
    'ogg': 'audio/ogg', 'm4a': 'audio/mp4',
}
STATUSES = ['Pago pendiente', 'Pago recibido', 'Pedido confirmado', 'En preparación',
            'En creación', 'Listo para recoger en local', 'Enviado', 'En camino', 'Entregado', 'Terminado',
            'Reembolsado', 'Incidencia']
# Los pedidos con alguno de estos estados salen de "Pedidos" y pasan a "Ventas".
SALE_STATUSES = ('Entregado', 'Terminado')
# Funciones extra que se ejecutan al guardar un pedido: hook(conexion, id_pedido, estado, pago).
# Las registra viane_extras.py (reembolsos); si no hay ninguna, no pasa nada.
ORDER_HOOKS = []

# Metodos de entrega. Los textos (label) deben coincidir con las opciones del <select>
# de index.html. El costo se calcula AQUI (no se confia en el navegador).
DELIVERY = {
    'pickup': {'label': 'Pasar a recoger en el local', 'sector': 'Recoger en local', 'cost': 0},
    'delivery_pp': {'label': 'Delivery en Pto. Plata (Ciudad)', 'sector': 'Puerto Plata', 'cost': 250},
    'delivery_santiago': {'label': 'Envío a Santiago', 'sector': 'Santiago', 'cost': 600},
    'delivery_capital': {'label': 'Envío a Santo Domingo', 'sector': 'Santo Domingo', 'cost': 700},
}

# Vendedores (revendedores) con codigo de descuento multiuso.
RESELLER_DISCOUNT_PCT = 3      # (por defecto; cada codigo puede tener el suyo) % que se le descuenta al cliente (sobre los productos, no sobre el envio)
RESELLER_COMMISSION_PCT = 15   # (por defecto; cada vendedor puede tener el suyo) % de ganancia del vendedor sobre el valor de la venta (productos ya con descuento)

# Ventas eliminadas (borrado logico): se conservan este numero de dias y se pueden reactivar.
TRASH_DAYS = 365

# Vercel limita el cuerpo de una peticion a 4.5 MB. Archivos mas grandes deben
# subirse directo a Cloudinary con /api/upload-signature (ver README).
MAX_SERVER_UPLOAD = 4 * 1024 * 1024

app.config.update(
    MAX_CONTENT_LENGTH=MAX_SERVER_UPLOAD,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE='Lax',
    SESSION_COOKIE_SECURE=IS_VERCEL,  # HTTPS en Vercel
    PERMANENT_SESSION_LIFETIME=timedelta(hours=12),  # la sesion de administrador caduca sola
)

# La clave de sesion DEBE ser fija: en Vercel hay varias instancias y una clave
# aleatoria por instancia cerraria la sesion del admin constantemente.
_secret = os.environ.get('SECRET_KEY') or os.environ.get('VIANE_SECRET_KEY')
SECRET_KEY_OK = bool(_secret)
if not _secret:
    print('[VIANE] ADVERTENCIA: falta SECRET_KEY; la sesion del admin sera inestable.')
    _secret = secrets.token_hex(32)
app.secret_key = _secret

ADMIN_EMAIL = (os.environ.get('ADMIN_EMAIL') or '').strip().lower()
ADMIN_PASSWORD = (os.environ.get('ADMIN_PASSWORD') or '').strip()

# --- Roles y activacion de usuarios (la tabla "users" la crean las migraciones de viane_extras.py) ---
OWNER_EMAIL = (os.environ.get('OWNER_EMAIL') or 'vianedelicatessen@gmail.com').strip().lower()  # cuenta principal
PENDING_MSG = 'Tu cuenta está pendiente de aprobación por la administración.'
ROLE_HOME = {'admin': 'panel', 'secretaria': 'panel', 'afiliado': 'afiliados', 'cliente': 'tienda'}
_STAFF_CACHE = {}  # id -> (vence, rol, activo); evita consultar la base de datos en cada clic


def staff_state(uid):
    """(rol, activo) del usuario guardado en la tabla users. Se cachea 15 s: desactivar a alguien
    corta su sesion casi al instante."""
    hit = _STAFF_CACHE.get(uid)
    if hit and hit[0] > time.time():
        return hit[1], hit[2]
    role, active = None, False
    try:
        with db() as c:
            r = c.execute('SELECT role,is_active FROM users WHERE id=%s', (uid,)).fetchone()
        if r:
            role, active = r['role'], bool(r['is_active'])
    except Exception:
        app.logger.exception('No se pudo leer el usuario de la sesion')
    _STAFF_CACHE[uid] = (time.time() + 15, role, active)
    return role, active


def is_admin_session():
    """Cuenta principal (variables de entorno) o usuario ACTIVO con rol admin / secretaria."""
    if ADMIN_EMAIL and session.get('admin') and session.get('email') == ADMIN_EMAIL:
        return True
    uid = session.get('uid')
    if uid:
        role, active = staff_state(uid)
        return bool(active and role in ('admin', 'secretaria'))
    return False


def is_owner_session():
    """Solo la cuenta principal (OWNER_EMAIL = Vianedelicatessen@gmail.com)."""
    return is_admin_session() and session.get('email') == OWNER_EMAIL and session.get('role', 'admin') == 'admin'

# Cloudinary (opcional) lee CLOUDINARY_URL automaticamente. Respaldo con variables sueltas.
if cloudinary is not None:
    try:
        cloudinary.config(secure=True)
        if os.environ.get('CLOUDINARY_CLOUD_NAME') and not os.environ.get('CLOUDINARY_URL'):
            cloudinary.config(
                cloud_name=os.environ['CLOUDINARY_CLOUD_NAME'],
                api_key=os.environ.get('CLOUDINARY_API_KEY'),
                api_secret=os.environ.get('CLOUDINARY_API_SECRET'),
                secure=True,
            )
    except Exception as exc:
        print(f'[VIANE] Configuracion de Cloudinary invalida: {exc!r}')
        cloudinary = None


def cloudinary_ready():
    if cloudinary is None:
        return False
    try:
        cfg = cloudinary.config()
        return bool(cfg.cloud_name and cfg.api_key and cfg.api_secret)
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Base de datos (Supabase / Postgres)
# ---------------------------------------------------------------------------
def _clean_dsn(url):
    """Limpia DATABASE_URL de Supabase para que nunca tumbe el sitio:
    - quita comillas, el texto 'DATABASE_URL=' y los corchetes/signos de los ejemplos
      (por ejemplo [YOUR-PASSWORD] o [servidor]);
    - codifica caracteres raros de la contrasena (@ # / : etc.);
    - quita parametros que libpq no entiende (pgbouncer=true, etc.) y exige SSL."""
    url = (url or '').strip().strip('"').strip("'").strip()
    if url.upper().startswith('DATABASE_URL='):
        url = url.split('=', 1)[1].strip().strip('"').strip("'").strip()
    if not url:
        return ''
    url = url.replace('[', '').replace(']', '').replace('<', '').replace('>', '')
    scheme, sep, rest = url.partition('://')
    if not sep:
        raise ValueError('la URL debe empezar con postgresql://')
    if scheme.lower() == 'postgres':
        scheme = 'postgresql'
    # La contrasena puede traer "@": el servidor empieza despues de la ULTIMA "@".
    userinfo, at, hostpart = rest.rpartition('@')
    if at:
        user, colon, password = userinfo.partition(':')
        userinfo = quote(unquote(user), safe='')
        if colon:
            userinfo += ':' + quote(unquote(password), safe='')
        userinfo += '@'
    else:
        userinfo = ''
    parts = urlsplit(f'{scheme}://{userinfo}{hostpart}')
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
             if k.lower() not in ('pgbouncer', 'connection_limit', 'schema')]
    keys = {k.lower() for k, _ in query}
    host = (parts.hostname or '').lower()
    if 'sslmode' not in keys and host not in ('localhost', '127.0.0.1'):
        query.append(('sslmode', 'require'))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


DSN_ERROR = ''
try:
    DSN = _clean_dsn(os.environ.get('DATABASE_URL'))
except Exception as exc:  # una URL mal escrita ya no tumba el sitio: /api/health lo avisa
    DSN = ''
    DSN_ERROR = 'DATABASE_URL tiene un formato invalido (copiala de nuevo desde Supabase).'
    print(f'[VIANE] {DSN_ERROR} Detalle: {type(exc).__name__}')


def connect():
    if psycopg is None:
        raise RuntimeError('La libreria psycopg no esta instalada (revisa requirements.txt).')
    if not DSN:
        raise RuntimeError(DSN_ERROR or 'Falta la variable de entorno DATABASE_URL.')
    # prepare_threshold=None: compatible con el pooler de Supabase (modo transaccion).
    return psycopg.connect(DSN, row_factory=dict_row, prepare_threshold=None, connect_timeout=10)


REPLICA_DSN = ''
if os.environ.get('DATABASE_REPLICA_URL'):  # opcional: réplica de LECTURA (Supabase Read Replica)
    try:
        REPLICA_DSN = _clean_dsn(os.environ.get('DATABASE_REPLICA_URL'))
    except Exception as exc:
        print(f'[VIANE] DATABASE_REPLICA_URL invalida, se leera del principal: {type(exc).__name__}')


def connect_replica():
    con = psycopg.connect(REPLICA_DSN, row_factory=dict_row, prepare_threshold=None, connect_timeout=5)
    con.read_only = True  # la réplica nunca recibe INSERT / UPDATE / DELETE
    return con


SCHEMA = [
    '''CREATE TABLE IF NOT EXISTS products(
        id BIGSERIAL PRIMARY KEY, name TEXT NOT NULL, category TEXT NOT NULL DEFAULT 'bandejas',
        price DOUBLE PRECISION NOT NULL, description TEXT NOT NULL, image TEXT NOT NULL,
        active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL)''',
    '''CREATE TABLE IF NOT EXISTS reviews(
        id BIGSERIAL PRIMARY KEY, name TEXT NOT NULL, rating INTEGER NOT NULL, products TEXT NOT NULL,
        comment TEXT NOT NULL, phone TEXT DEFAULT '', approved INTEGER NOT NULL DEFAULT 0,
        admin_reply TEXT DEFAULT '', created_at TEXT NOT NULL)''',
    '''CREATE TABLE IF NOT EXISTS orders(
        id BIGSERIAL PRIMARY KEY, code TEXT UNIQUE NOT NULL, name TEXT NOT NULL, phone TEXT NOT NULL,
        province TEXT NOT NULL, delivery_date TEXT NOT NULL, items TEXT NOT NULL,
        total DOUBLE PRECISION NOT NULL, payment_status TEXT NOT NULL DEFAULT 'Pago pendiente',
        status TEXT NOT NULL DEFAULT 'Pago pendiente', notes TEXT DEFAULT '', incident TEXT DEFAULT '',
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL)''',
    '''CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL)''',
    '''CREATE TABLE IF NOT EXISTS ads(
        id BIGSERIAL PRIMARY KEY, title TEXT NOT NULL, url TEXT NOT NULL, image TEXT DEFAULT '',
        active INTEGER NOT NULL DEFAULT 1)''',
    '''CREATE TABLE IF NOT EXISTS payments(
        id BIGSERIAL PRIMARY KEY, title TEXT NOT NULL, url TEXT NOT NULL, details TEXT DEFAULT '',
        active INTEGER NOT NULL DEFAULT 1, tip_enabled INTEGER NOT NULL DEFAULT 0)''',
    # Imagenes / audio / video subidos desde el navegador (hasta 4 MB cada uno).
    '''CREATE TABLE IF NOT EXISTS media(
        id BIGSERIAL PRIMARY KEY, filename TEXT NOT NULL, content_type TEXT NOT NULL,
        data BYTEA NOT NULL, size INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL)''',
    # Seguridad: Supabase expone el esquema public por su API REST. Con RLS activado
    # y sin politicas, nadie puede leer estas tablas por esa via. Esta app se conecta
    # con el rol postgres (DATABASE_URL), que ignora RLS, asi que sigue funcionando.
    'ALTER TABLE products ENABLE ROW LEVEL SECURITY',
    'ALTER TABLE reviews ENABLE ROW LEVEL SECURITY',
    'ALTER TABLE orders ENABLE ROW LEVEL SECURITY',
    'ALTER TABLE settings ENABLE ROW LEVEL SECURITY',
    'ALTER TABLE ads ENABLE ROW LEVEL SECURITY',
    'ALTER TABLE payments ENABLE ROW LEVEL SECURITY',
    'ALTER TABLE media ENABLE ROW LEVEL SECURITY',
    '''CREATE TABLE IF NOT EXISTS categories(
        id BIGSERIAL PRIMARY KEY, name TEXT UNIQUE NOT NULL,
        active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL)''',
    '''CREATE TABLE IF NOT EXISTS sales(
        id BIGSERIAL PRIMARY KEY, order_id BIGINT UNIQUE, code TEXT NOT NULL DEFAULT '',
        customer TEXT NOT NULL, contact TEXT NOT NULL, purchase TEXT NOT NULL DEFAULT '',
        address TEXT NOT NULL DEFAULT '', amount DOUBLE PRECISION NOT NULL,
        sold_date TEXT NOT NULL, created_at TEXT NOT NULL)''',
    'ALTER TABLE categories ENABLE ROW LEVEL SECURITY',
    'ALTER TABLE sales ENABLE ROW LEVEL SECURITY',
]

# Migracion v3: columnas nuevas. Se aplican UNA sola vez (marca "_schema_version" en settings)
# y son seguras de repetir (IF NOT EXISTS), asi que no se pierde ningun dato existente.
SCHEMA_VERSION = '10'
MIGRATIONS = [
    "ALTER TABLE orders ADD COLUMN IF NOT EXISTS delivery_method TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE orders ADD COLUMN IF NOT EXISTS sector TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE orders ADD COLUMN IF NOT EXISTS address TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE orders ADD COLUMN IF NOT EXISTS shipping DOUBLE PRECISION NOT NULL DEFAULT 0",
    "ALTER TABLE sales ADD COLUMN IF NOT EXISTS sector TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE sales ADD COLUMN IF NOT EXISTS shipping DOUBLE PRECISION NOT NULL DEFAULT 0",
    "ALTER TABLE sales ADD COLUMN IF NOT EXISTS subtotal DOUBLE PRECISION NOT NULL DEFAULT 0",
    # v4: vendedores y codigos de descuento
    '''CREATE TABLE IF NOT EXISTS resellers(
        id BIGSERIAL PRIMARY KEY, name TEXT NOT NULL, code TEXT UNIQUE NOT NULL,
        active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL)''',
    "ALTER TABLE resellers ENABLE ROW LEVEL SECURITY",
    "ALTER TABLE orders ADD COLUMN IF NOT EXISTS reseller_id BIGINT",
    "ALTER TABLE orders ADD COLUMN IF NOT EXISTS reseller_name TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE orders ADD COLUMN IF NOT EXISTS reseller_code TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE orders ADD COLUMN IF NOT EXISTS discount DOUBLE PRECISION NOT NULL DEFAULT 0",
    "ALTER TABLE orders ADD COLUMN IF NOT EXISTS commission DOUBLE PRECISION NOT NULL DEFAULT 0",
    # v5: porcentajes por vendedor, papelera de ventas y control de costos
    f"ALTER TABLE resellers ADD COLUMN IF NOT EXISTS discount_pct DOUBLE PRECISION NOT NULL DEFAULT {RESELLER_DISCOUNT_PCT}",
    f"ALTER TABLE resellers ADD COLUMN IF NOT EXISTS commission_pct DOUBLE PRECISION NOT NULL DEFAULT {RESELLER_COMMISSION_PCT}",
    "ALTER TABLE sales ADD COLUMN IF NOT EXISTS deleted_at TEXT",
    '''CREATE TABLE IF NOT EXISTS supplies(
        id BIGSERIAL PRIMARY KEY, name TEXT NOT NULL, skey TEXT NOT NULL,
        qty DOUBLE PRECISION NOT NULL DEFAULT 1, cost DOUBLE PRECISION NOT NULL DEFAULT 0,
        sale_price DOUBLE PRECISION NOT NULL DEFAULT 0, supplier TEXT NOT NULL DEFAULT '',
        bought_on TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL)''',
    "ALTER TABLE supplies ENABLE ROW LEVEL SECURITY",
    "CREATE INDEX IF NOT EXISTS supplies_skey_idx ON supplies(skey)",
    '''CREATE TABLE IF NOT EXISTS recipe_items(
        id BIGSERIAL PRIMARY KEY, product_id BIGINT NOT NULL, skey TEXT NOT NULL,
        qty DOUBLE PRECISION NOT NULL)''',
    "ALTER TABLE recipe_items ENABLE ROW LEVEL SECURITY",
    "CREATE INDEX IF NOT EXISTS recipe_items_pid_idx ON recipe_items(product_id)",
    # v7: correo opcional del cliente (para pedirle una resena cuando le entreguen el pedido)
    "ALTER TABLE orders ADD COLUMN IF NOT EXISTS customer_email TEXT NOT NULL DEFAULT ''",
]

_schema_ready = False
_schema_lock = Lock()

DEFAULT_SETTINGS = {
    'brand_name': 'VIANE DELICATESSEN', 'logo': '', 'whatsapp': '18296759640',
    'instagram': 'vianedelicatessen', 'background_type': 'color', 'background_value': '#FFFDF5',
    'review_url': '', 'tips_message': '¡Gracias por apoyar a VIANE DELICATESSEN!',
    'music_url': '', 'music_title': '', 'music_kind': 'audio',
}

SAMPLE_PRODUCTS = [
    ('Desayuno Sorpresa VIP Viane', 'desayunos', 3500,
     'Desayuno especial personalizado. Confirma disponibilidad y detalles por WhatsApp.', '', 0),
    ('Bandeja Romántica', 'bandejas', 4200, 'Bandeja premium personalizada para sorprender.', '', 0),
    ('Picaderas para Cumpleaños', 'picaderas', 4500, 'Variedad de bocadillos para compartir.', '', 0),
]


def now():
    return datetime.now(timezone.utc).isoformat()


REQUIRED_TABLES = {'products', 'reviews', 'orders', 'settings', 'ads', 'payments', 'media',
                   'categories', 'sales'}


def migrate(con):
    """Aplica las migraciones una sola vez. Cada sentencia va en su propio savepoint: si una falla,
    las demas siguen y el sitio no se cae (se reintenta en el proximo arranque).
    Candado para que dos instancias de Vercel arrancando a la vez no choquen."""
    def current():
        row = con.execute("SELECT value FROM settings WHERE key='_schema_version'").fetchone()
        return row['value'] if row else None

    if current() == SCHEMA_VERSION:
        return
    con.execute('SELECT pg_advisory_xact_lock(%s)', (918273646,))
    if current() == SCHEMA_VERSION:  # otra instancia la termino mientras esperabamos
        return
    failed = 0
    for stmt in MIGRATIONS:
        try:
            with con.transaction():
                con.execute(stmt)
        except Exception as exc:
            failed += 1
            print(f'[VIANE] Migracion fallo ({stmt[:70]!r}): {exc!r}')
    try:  # categoria "personalizado" y pedidos ya entregados -> ventas (no duplica nada)
        with con.transaction():
            ensure_category(con, PROTECTED_CATEGORY)
            for o in con.execute("SELECT * FROM orders WHERE status = ANY(%s) AND payment_status <> 'Reembolsado'",
                                 (list(SALE_STATUSES),)).fetchall():
                save_sale(con, o, _dr_date(o['updated_at']))
    except Exception as exc:
        print(f'[VIANE] Migracion (categoria/ventas): {exc!r}')
    if not failed:
        con.execute("INSERT INTO settings(key,value) VALUES('_schema_version',%s) "
                    "ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value", (SCHEMA_VERSION,))


def ensure_schema():
    global _schema_ready
    if _schema_ready:
        return
    with _schema_lock:
        if _schema_ready:
            return
        with connect() as con:
            existing = {r['tablename'] for r in con.execute(
                "SELECT tablename FROM pg_tables WHERE schemaname='public'").fetchall()}
            if not REQUIRED_TABLES <= existing:
                con.execute('SELECT pg_advisory_xact_lock(%s)', (918273645,))
                for stmt in SCHEMA:
                    con.execute(stmt)
                for k, v in DEFAULT_SETTINGS.items():
                    con.execute('INSERT INTO settings(key,value) VALUES(%s,%s) ON CONFLICT (key) DO NOTHING', (k, v))
                if con.execute('SELECT COUNT(*) AS n FROM products').fetchone()['n'] == 0:
                    for p in SAMPLE_PRODUCTS:
                        con.execute(
                            'INSERT INTO products(name,category,price,description,image,active,created_at) '
                            'VALUES(%s,%s,%s,%s,%s,%s,%s)', (*p, now()))
                try:  # categorias iniciales y ordenar los productos que ya existan
                    with con.transaction():
                        for n in DEFAULT_CATEGORIES:
                            ensure_category(con, n)
                        reclassify_all(con)
                except Exception as exc:
                    print(f'[VIANE] Migracion de categorias: {exc!r}')
            migrate(con)  # columnas nuevas (direccion, sector, envio...) y ventas
        _schema_ready = True


@contextmanager
def db():
    ensure_schema()
    con = connect()
    try:
        yield con
        con.commit()
    except BaseException:
        con.rollback()
        raise
    finally:
        con.close()


# Lecturas -> rdb() (réplica si existe, si no el principal). Escrituras -> SIEMPRE db() (nodo principal).
rdb = infra.make_rdb(lambda: db(), lambda: ensure_schema(), connect_replica if REPLICA_DSN else None)   # (lambda: siempre usa el db() vigente)


# ---------------------------------------------------------------------------
# Utilidades
# ---------------------------------------------------------------------------
def body():
    d = request.get_json(force=True, silent=True)
    return d if isinstance(d, dict) else {}


def setting_map(c):
    return {r['key']: r['value'] for r in c.execute('SELECT key,value FROM settings').fetchall()}


def public_settings(c):
    """Ajustes visibles al navegador: sin las claves internas (empiezan con _)."""
    # los textos legales son largos y se piden aparte (/api/store/legal): no viajan con cada visita
    return {k: v for k, v in setting_map(c).items() if not k.startswith('_') and not k.startswith('legal_') and k != 'apple_pay_file'}


def rows(c, sql, params=()):
    return c.execute(sql, params).fetchall()


def admin_required(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        if not is_admin_session():
            return jsonify({'error': 'Acceso administrativo requerido'}), 401
        return fn(*args, **kwargs)
    return wrapped


def allowed_file(filename, allowed):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in allowed


def to_float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def safe_media_url(v):
    """Solo se acepta un archivo propio (/media/<id>) o un enlace https (Cloudinary)."""
    v = str(v or '').strip()[:1000]
    return v if (v.startswith('/media/') or v.lower().startswith('https://')) else ''


# --- Categorias automaticas y ventas -----------------------------------------
DR_TZ = timezone(timedelta(hours=-4))  # Republica Dominicana (UTC-4, sin horario de verano)
DEFAULT_CATEGORIES = ['desayunos', 'bandejas', 'picaderas', 'bizcochos', 'mariscos', 'regalos',
                      'eventos', 'personalizado']
# "personalizado" es una categoria protegida: solo se asigna a mano (nunca por palabras del
# nombre) y nunca se reclasifica. Sus productos salen en "Todos" y en "Personalizado" solamente.
PROTECTED_CATEGORY = 'personalizado'
# El orden es la prioridad: "Bandeja Desayuno" va a desayunos, no a bandejas.
CATEGORY_RULES = [
    ('desayunos', ('desayuno',)),
    ('picaderas', ('picadera',)),
    ('bizcochos', ('bizcocho', 'torta', 'cake')),
    ('mariscos', ('marisco', 'camaron', 'langosta')),
    ('bandejas', ('bandeja',)),
    ('regalos', ('regalo', 'ramo', 'arreglo', 'rosas')),
    ('eventos', ('evento', 'boda', 'compromiso', 'aniversario')),
]


# Categorias que el sistema asigna solo (por palabras del nombre) o que tienen reglas propias:
# se pueden ocultar o eliminar, pero NO renombrar (si no, volverian a crearse con el nombre viejo).
LOCKED_CATEGORIES = {c for c, _ in CATEGORY_RULES} | {PROTECTED_CATEGORY, 'otros'}


def _norm(s):
    s = unicodedata.normalize('NFD', str(s or '').lower())
    return ''.join(ch for ch in s if unicodedata.category(ch) != 'Mn').strip()


def clean_cat(s):
    s = re.sub(r'[<>"\'`\\&]', '', str(s or '')).strip().lower()
    return re.sub(r'\s+', ' ', s)[:40]


def detect_category(text, custom=()):
    t = _norm(text)
    if not t:
        return None
    for cat, words in CATEGORY_RULES:
        if any(re.search(r'\b' + w, t) for w in words):
            return cat
    for cat in sorted(custom, key=len, reverse=True):  # categorias creadas desde el panel
        if cat in ('otros', PROTECTED_CATEGORY):
            continue
        n = _norm(cat).rstrip('s')
        if len(n) >= 3 and re.search(r'\b' + re.escape(n), t):
            return cat
    return None


def ensure_category(c, name):
    c.execute('INSERT INTO categories(name,active,created_at) VALUES(%s,1,%s) '
              'ON CONFLICT (name) DO NOTHING', (name, now()))


def category_names(c):
    return [r['name'] for r in c.execute('SELECT name FROM categories ORDER BY id').fetchall()]


def resolve_category(c, name, typed=''):
    # Regla de visibilidad: si se elige "personalizado", se respeta SIEMPRE (aunque el
    # nombre diga "Desayuno" o "Bandeja") para que no se cuele en otras secciones.
    if clean_cat(typed) == PROTECTED_CATEGORY:
        ensure_category(c, PROTECTED_CATEGORY)
        return PROTECTED_CATEGORY
    names = category_names(c)
    cat = detect_category(name, names) or detect_category(typed, names) or clean_cat(typed) or 'otros'
    ensure_category(c, cat)
    return cat


def reclassify_all(c):
    names, changed = category_names(c), 0
    for p in c.execute('SELECT id,name,category FROM products').fetchall():
        if p['category'] == PROTECTED_CATEGORY:  # los personalizados no se mueven nunca
            ensure_category(c, PROTECTED_CATEGORY)
            continue
        cat = (detect_category(p['name'], names) or detect_category(p['category'], names)
               or clean_cat(p['category']) or 'otros')
        ensure_category(c, cat)
        if cat not in names:
            names.append(cat)
        if cat != p['category']:
            c.execute('UPDATE products SET category=%s WHERE id=%s', (cat, p['id']))
            changed += 1
    return changed


def _dr_date(iso=None):
    try:
        dt = datetime.fromisoformat(iso) if iso else datetime.now(timezone.utc)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(DR_TZ).strftime('%Y-%m-%d')
    except Exception:
        return datetime.now(DR_TZ).strftime('%Y-%m-%d')


# --- Entrega, sector y codigo de seguimiento ---------------------------------
def sector_from(method='', text=''):
    """Sector de entrega. Pedidos nuevos: sale del metodo. Pedidos viejos: del texto de
    'province' (por ejemplo 'Envío a Santiago')."""
    if method in DELIVERY:
        return DELIVERY[method]['sector']
    t = _norm(text)
    if 'recoger' in t:
        return 'Recoger en local'
    if 'santiago' in t:
        return 'Santiago'
    if 'santo domingo' in t or 'capital' in t:
        return 'Santo Domingo'
    if 'plata' in t:
        return 'Puerto Plata'
    return str(text or '').strip()[:60] or 'Sin sector'


def method_from(method='', province=''):
    """Metodo de entrega valido. Si el navegador no lo manda (pagina vieja en cache),
    se deduce del texto de la provincia; si no se entiende, se usa 'recoger en local'."""
    if method in DELIVERY:
        return method
    sector = sector_from('', province)
    for key, info in DELIVERY.items():
        if info['sector'] == sector:
            return key
    return 'pickup'


def normalize_code(raw):
    """Convierte lo que escribe el cliente en la parte unica del codigo.
    'via-49478bb8', ' VIA 49478BB8 ', 'VIA‑49478BB8' (guion raro) y '49478BB8' dan lo mismo.
    El codigo solo usa 0-9 y A-F, por eso O -> 0 e I/L -> 1 son correcciones seguras."""
    s = unicodedata.normalize('NFKC', str(raw or '')).upper()
    s = re.sub(r'[^A-Z0-9]', '', s)  # quita espacios, guiones de cualquier tipo, invisibles...
    if s.startswith('VIA'):
        s = s[3:]
    return s.translate(str.maketrans('OIL', '011'))


def clean_reseller_code(v):
    """Codigo de vendedor: mayusculas, solo letras, numeros, guion y guion bajo (max. 20)."""
    s = unicodedata.normalize('NFKC', str(v or '')).upper()
    return re.sub(r'[^A-Z0-9_-]', '', s)[:20]


def find_reseller(c, raw):
    """Vendedor ACTIVO con ese codigo, o None."""
    code = clean_reseller_code(raw)
    if not code:
        return None
    row = c.execute('SELECT id,name,code,active,discount_pct,commission_pct FROM resellers WHERE code=%s',
                    (code,)).fetchone()
    return row if row and row['active'] else None


def reseller_pcts(r):
    """(% de descuento al cliente, % de comision del vendedor) de ese vendedor."""
    d = r.get('discount_pct') if r else None
    m = r.get('commission_pct') if r else None
    return (RESELLER_DISCOUNT_PCT if d is None else float(d),
            RESELLER_COMMISSION_PCT if m is None else float(m))


def parse_pct(v, default):
    """Porcentaje entre 0 y 100. Vacio -> valor por defecto. Invalido -> ValueError."""
    if v is None or str(v).strip() == '':
        return default
    x = to_float(str(v).replace(',', '.'))
    if x is None or not 0 <= x <= 100:
        raise ValueError('porcentaje')
    return round(x, 2)


def num(v, default=None):
    if v is None or str(v).strip() == '':
        return default
    return to_float(str(v).replace(',', '.'))


def supply_key(name):
    """Clave para agrupar insumos iguales ('Uvas ' y 'uvas' son el mismo insumo)."""
    return re.sub(r'\s+', ' ', _norm(name))[:80]


def clean_supply(r):
    """Valida una fila de insumo. Devuelve (name, skey, qty, cost, sale_price, supplier, bought_on)."""
    if not isinstance(r, dict):
        raise ValueError('fila inválida')
    name = str(r.get('name') or '').strip()[:80]
    if not name:
        raise ValueError('escribe el nombre del insumo')
    qty, cost, price = num(r.get('qty'), 1.0), num(r.get('cost'), 0.0), num(r.get('sale_price'), 0.0)
    if qty is None or qty <= 0:
        raise ValueError('la cantidad debe ser mayor que 0')
    if cost is None or cost < 0 or price is None or price < 0:
        raise ValueError('costo y precio de venta deben ser números válidos')
    supplier = str(r.get('supplier') or '').strip()[:80]
    bought = str(r.get('bought_on') or '').strip()
    if bought and not re.fullmatch(r'\d{4}-\d{2}-\d{2}', bought):
        raise ValueError('fecha de compra inválida')
    return name, supply_key(name), qty, cost, price, supplier, bought


def product_costs(c):
    """Costo de produccion por producto = suma(cantidad usada x costo promedio unitario del insumo).
    El promedio sale de TODAS las compras de ese insumo (costo total / cantidad total)."""
    data = c.execute(
        'SELECT ri.product_id, SUM(ri.qty * u.unit) AS cost FROM recipe_items ri '
        'JOIN (SELECT skey, SUM(cost)/NULLIF(SUM(qty),0) AS unit FROM supplies GROUP BY skey) u '
        'ON u.skey=ri.skey GROUP BY ri.product_id').fetchall()
    return {r['product_id']: float(r['cost']) for r in data if r['cost']}


def order_cost(raw, pcosts):
    """(precio de lista, costo de produccion, costo_incompleto) de los productos de un pedido."""
    try:
        items = json.loads(raw or '[]')
    except Exception:
        items = []
    if not isinstance(items, list):
        items = []
    gross = cost = 0.0
    missing = not items
    for it in items:
        if not isinstance(it, dict):
            continue
        gross += to_float(it.get('price')) or 0.0
        pc = pcosts.get(it.get('id'))
        if pc is None:
            missing = True
        else:
            cost += pc
    return gross, cost, missing


def items_text(raw):
    try:
        items = json.loads(raw or '[]')
    except Exception:
        return ''
    count = {}
    for i in (items if isinstance(items, list) else []):
        n = str(i.get('name', '')).strip() if isinstance(i, dict) else ''
        if n:
            count[n] = count.get(n, 0) + 1
    return ' · '.join(f'{q} x {n}' for n, q in count.items())


def product_lines(raw):
    """Productos de un pedido con cantidad y precio unitario (para la vista de ventas)."""
    try:
        items = json.loads(raw or '[]')
    except Exception:
        return []
    agg = {}
    for i in (items if isinstance(items, list) else []):
        if not isinstance(i, dict):
            continue
        n = str(i.get('name', '')).strip()
        if not n:
            continue
        key = (n, to_float(i.get('price')) or 0.0)
        agg[key] = agg.get(key, 0) + 1
    return [{'name': n, 'qty': q, 'price': p} for (n, p), q in agg.items()]


def save_sale(c, o, sold_date=None):
    method = o.get('delivery_method') or ''
    sector = o.get('sector') or sector_from(method, o.get('province'))
    shipping = float(o.get('shipping') or 0)
    total = float(o['total'])
    c.execute(
        'INSERT INTO sales(order_id,code,customer,contact,purchase,address,amount,sold_date,created_at,'
        'sector,shipping,subtotal) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) '
        'ON CONFLICT (order_id) DO NOTHING',
        (o['id'], o['code'], o['name'], o['phone'], items_text(o['items']), o.get('address') or '',
         total, sold_date or _dr_date(), now(), sector, shipping, total - shipping))


SITE_URL = (os.environ.get('SITE_URL') or 'https://www.vianedelicatessen.com').strip().rstrip('/')
ORDER_NOTIFY_EMAIL = (os.environ.get('ORDER_NOTIFY_EMAIL') or 'vianedelicatessen@gmail.com').strip()   # recibe un correo por cada pedido nuevo
CANONICAL_HOST = (os.environ.get('CANONICAL_HOST') or SITE_URL.split('//', 1)[-1].split('/')[0]).lower()
_SIN_REDIRECCION = ('/api/worker', '/api/maintenance', '/afiliados/api/cron')


@app.before_request
def dominio_unico():
    """Un solo dominio: vianedelicatessen.com (sin www) pasa a www.vianedelicatessen.com. Así la sesión del panel y del
    portal de afiliados (cookies, enlaces de los correos) vive siempre en el mismo sitio. No toca *.vercel.app ni los cron."""
    host = request.host.split(':')[0].lower()
    if CANONICAL_HOST.startswith('www.') and host == CANONICAL_HOST[4:] and not request.path.startswith(_SIN_REDIRECCION):
        from flask import redirect
        destino = f'https://{CANONICAL_HOST}{request.full_path if request.query_string else request.path}'
        return redirect(destino, 301 if request.method in ('GET', 'HEAD') else 308)


@app.after_request
def no_cache_api(resp):
    if request.path.startswith('/api/') and request.path not in app.config.get('PUBLIC_CACHE', ()):
        resp.headers['Cache-Control'] = 'no-store'
    # Cabeceras de seguridad basicas (no incluyen CSP para no romper los scripts de la pagina).
    resp.headers.setdefault('X-Content-Type-Options', 'nosniff')
    resp.headers.setdefault('X-Frame-Options', 'SAMEORIGIN')
    resp.headers.setdefault('Referrer-Policy', 'strict-origin-when-cross-origin')
    resp.headers.setdefault('Permissions-Policy', 'camera=(), microphone=(), geolocation=()')
    if IS_VERCEL:
        resp.headers.setdefault('Strict-Transport-Security', 'max-age=31536000')
    return resp


@app.errorhandler(RequestEntityTooLarge)
def too_large(_e):
    return jsonify({'error': 'El archivo es demasiado grande para subirlo por aquí (máximo 4 MB). '
                             'Reduce su tamaño o usa la subida directa.'}), 413


@app.errorhandler(Exception)
def on_error(e):
    if isinstance(e, HTTPException):
        if request.path.startswith('/api/'):
            return jsonify({'error': e.description}), e.code
        return e
    app.logger.exception('Error no controlado')
    if request.path.startswith('/api/'):
        return jsonify({'error': 'Error interno del servidor. Intenta de nuevo en un momento.'}), 500
    return 'Error interno del servidor', 500


# ---------------------------------------------------------------------------
# Paginas
# ---------------------------------------------------------------------------
@app.get('/')
def home():
    # Se sirve el archivo tal cual (sin Jinja), asi el JavaScript con llaves no se toca.
    return send_from_directory(TEMPLATES_DIR, 'index.html')


@app.get('/Bandeja360.html')
@app.get('/bandeja360')
def bandeja360():
    try:
        return send_from_directory(TEMPLATES_DIR, 'Bandeja360.html')
    except NotFound:
        return jsonify({'error': 'Página no encontrada'}), 404


@app.get('/media/<int:mid>')
def media(mid):
    """Muestra una imagen/audio/video guardado en Supabase (tabla media)."""
    with db() as c:
        row = c.execute('SELECT content_type,data FROM media WHERE id=%s', (mid,)).fetchone()
    if not row:
        return jsonify({'error': 'Archivo no encontrado'}), 404
    resp = send_file(io.BytesIO(bytes(row['data'])), mimetype=row['content_type'],
                     conditional=True, etag=f'viane-{mid}')
    # El id de un archivo nunca cambia de contenido: se puede guardar en cache un año.
    resp.headers['Cache-Control'] = 'public, max-age=31536000, s-maxage=31536000, immutable'
    resp.headers['X-Content-Type-Options'] = 'nosniff'
    return resp


@app.get('/api/health')
def health():
    """Diagnostico rapido del despliegue (solo true/false o textos cortos, nunca secretos)."""
    info = {
        'psycopg_instalado': psycopg is not None,
        'database_url': 'ok' if DSN else (DSN_ERROR or 'falta DATABASE_URL'),
        'database': False,
        'admin_configured': bool(ADMIN_EMAIL and ADMIN_PASSWORD),
        'secret_key': SECRET_KEY_OK,
        'cloudinary_opcional': cloudinary_ready(),
        'correo_configurado': bool(os.environ.get('SMTP_USER') and os.environ.get('SMTP_PASSWORD')),
    }
    try:
        with db() as c:
            c.execute('SELECT 1')
        info['database'] = True
    except Exception:
        app.logger.exception('Health: fallo al conectar con la base de datos')
    info['ok'] = bool(info['database'] and info['admin_configured'] and info['secret_key'])
    return jsonify(info), (200 if info['ok'] else 503)


# ---------------------------------------------------------------------------
# API publica
# ---------------------------------------------------------------------------
@app.get('/api/public')
def public_data():
    def load():  # lectura en la réplica; se recalcula como máximo cada 30 s (y al instante tras un cambio del panel)
        with rdb() as c:
            products = rows(c, 'SELECT p.* FROM products p WHERE p.active=1 AND NOT EXISTS '
                               '(SELECT 1 FROM categories k WHERE k.name=p.category AND k.active=0) '
                               'ORDER BY p.id DESC')
            categories = [r['name'] for r in rows(
                c, 'SELECT k.name FROM categories k WHERE k.active=1 AND EXISTS '
                   '(SELECT 1 FROM products p WHERE p.category=k.name AND p.active=1) ORDER BY k.id')]
            # Botones de la barra del catalogo: todas las categorias visibles (aunque esten vacias).
            category_list = [r['name'] for r in rows(c, 'SELECT name FROM categories WHERE active=1 ORDER BY id')]
            reviews = rows(c, 'SELECT id,name,rating,products,comment,admin_reply,created_at '
                              'FROM reviews WHERE approved=1 ORDER BY id DESC')
            ads = rows(c, 'SELECT * FROM ads WHERE active=1 ORDER BY id')
            payments = rows(c, 'SELECT id,title,url,details,tip_enabled FROM payments WHERE active=1 ORDER BY id')
            settings = public_settings(c)
        return {'products': products, 'categories': categories, 'category_list': category_list,
                'reviews': reviews, 'ads': ads,
                'payments': payments, 'settings': settings, 'statuses': STATUSES,
                'delivery': DELIVERY, 'reseller_discount': RESELLER_DISCOUNT_PCT}
    return infra.cached_json('data', 'public', 30, load)


@app.post('/api/reviews')
def submit_review():
    d = body()
    name = str(d.get('name', '')).strip()[:100]
    comment = str(d.get('comment', '')).strip()[:2000]
    products = d.get('products', [])
    try:
        rating = int(d.get('rating', 0))
    except (TypeError, ValueError):
        rating = 0
    if (not name or not comment or rating not in range(1, 6)
            or not isinstance(products, list) or not 1 <= len(products) <= 3):
        return jsonify({'error': 'Completa nombre, comentario, calificación y de 1 a 3 productos'}), 400
    with db() as c:
        row = c.execute(
            'INSERT INTO reviews(name,rating,products,comment,phone,approved,created_at) '
            'VALUES(%s,%s,%s,%s,%s,%s,%s) RETURNING id',
            (name, rating, json.dumps(products, ensure_ascii=False), comment,
             str(d.get('phone', ''))[:40], 0, now())).fetchone()
    return jsonify({'ok': True, 'id': row['id'],
                    'message': '¡Gracias! Tu reseña fue recibida y se publicará cuando sea revisada.'})




def aviso_pedido(c, code, name, phone, email, delivery, method, date, address, clean, subtotal, discount, shipping, total, reseller, notes):
    """Correo al negocio con el pedido completo. Va a la cola (respuesta inmediata al cliente) y NUNCA puede romper el pedido:
    si algo falla se deshace solo el aviso, no el pedido."""
    try:
        resumen = {}
        for it in clean:
            k = (it['name'], it['price'])
            resumen[k] = resumen.get(k, 0) + 1
        lineas = '\n'.join(f'  • {n} × {q} — RD$ {p * q:,.2f}' for (n, p), q in resumen.items())
        texto = (f"¡Nuevo pedido {code}!\n\nCliente: {name}\nWhatsApp / teléfono: {phone}\nCorreo del cliente: {email or '—'}\n"
                 f"Entrega: {delivery['label']} ({delivery['sector']}) · Fecha: {date or 'por confirmar'}\nDirección: {address or '—'}\n\n"
                 f"Productos:\n{lineas}\n\nSubtotal: RD$ {subtotal:,.2f}\n"
                 + (f"Descuento ({reseller['code']}): -RD$ {discount:,.2f}\n" if reseller else '')
                 + f"Envío: RD$ {shipping:,.2f}\nTOTAL: RD$ {total:,.2f}\n"
                 + (f"Vendedor / afiliado: {reseller['name']} ({reseller['code']})\n" if reseller else '')
                 + (f"\nNotas del cliente: {notes}\n" if notes else '')
                 + f"\nEstado: pago pendiente.\nRevísalo en el panel: {SITE_URL}/#admin\n")
        c.execute('SAVEPOINT aviso_pedido')
        try:
            infra.enqueue_mail(c, ORDER_NOTIFY_EMAIL, f'🛒 Nuevo pedido {code} — {name} — RD$ {total:,.2f}', texto)
            c.execute('RELEASE SAVEPOINT aviso_pedido')
        except Exception:
            c.execute('ROLLBACK TO SAVEPOINT aviso_pedido')
            app.logger.exception('No se pudo encolar el aviso del pedido')
    except Exception:
        app.logger.exception('No se pudo preparar el aviso del pedido')


@app.post('/api/orders')
def create_order():
    d = body()
    items = d.get('items', [])
    name = str(d.get('name', '')).strip()[:100]
    phone = str(d.get('phone', '')).strip()[:40]
    if not name or not phone or not isinstance(items, list) or not items:
        return jsonify({'error': 'Completa los datos y agrega productos'}), 400
    items = items[:100]
    ids = []
    for i in items:
        if isinstance(i, dict) and str(i.get('id', '')).isdigit():
            ids.append(int(i['id']))
    if not ids:
        return jsonify({'error': 'Productos inválidos'}), 400

    # El envio lo decide el servidor: el navegador solo dice QUE metodo eligio.
    method = method_from(str(d.get('delivery_method', '')).strip(), d.get('province', ''))
    delivery = DELIVERY[method]
    address = str(d.get('address', '')).strip()[:300]
    email = str(d.get('email', '')).strip().lower()[:120]
    if email and not re.fullmatch(r'[^@\s]+@[^@\s]+\.[^@\s]+', email):
        return jsonify({'error': 'Escribe un correo válido o déjalo vacío.'}), 400
    raw_code = str(d.get('reseller_code', '')).strip()

    with db() as c:
        reseller = None
        if raw_code:  # el servidor valida el codigo otra vez: el descuento nunca depende del navegador
            reseller = find_reseller(c, raw_code)
            if not reseller:
                return jsonify({'error': 'El código de vendedor no es válido o está inactivo. '
                                         'Corrígelo o bórralo para continuar.'}), 400
        found = rows(c, 'SELECT * FROM products WHERE active=1 AND id = ANY(%s)', (list(set(ids)),))
        byid = {r['id']: r for r in found}
        clean, subtotal = [], 0.0
        for pid in ids:  # cada elemento del carrito cuenta una vez (igual que antes)
            p = byid.get(pid)
            if p:
                clean.append({'id': pid, 'name': p['name'], 'price': p['price']})
                subtotal += p['price']
        if not clean:
            return jsonify({'error': 'No hay productos válidos'}), 400
        shipping = float(delivery['cost'])
        # Descuento al cliente y ganancia del vendedor (ver RESELLER_* arriba).
        disc_pct, comm_pct = reseller_pcts(reseller)  # porcentajes propios de ese vendedor
        discount = round(subtotal * disc_pct / 100, 2) if reseller else 0.0
        net = subtotal - discount
        s = setting_map(c)
        free_min = num(s.get('free_ship_min'))  # envio gratis desde X (se decide aqui, no en el navegador)
        if free_min and free_min > 0 and net >= free_min:
            shipping = 0.0
        commission = round(net * comm_pct / 100, 2) if reseller else 0.0
        total = net + shipping
        for _ in range(5):  # codigo aleatorio, verificado: al particionar pedidos la restriccion UNIQUE ya no es global
            code = 'VIA-' + secrets.token_hex(4).upper()
            if not c.execute('SELECT 1 FROM orders WHERE code=%s', (code,)).fetchone():
                break
        c.execute(
            'INSERT INTO orders(code,name,phone,province,delivery_date,items,total,payment_status,status,'
            'notes,created_at,updated_at,delivery_method,sector,address,shipping,'
            'reseller_id,reseller_name,reseller_code,discount,commission,customer_email) '
            'VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)',
            (code, name, phone, delivery['label'], str(d.get('delivery_date', ''))[:100],
             json.dumps(clean, ensure_ascii=False), total, 'Pago pendiente', 'Pago pendiente',
             str(d.get('notes', ''))[:2000], now(), now(), method, delivery['sector'], address, shipping,
             reseller['id'] if reseller else None, reseller['name'] if reseller else '',
             reseller['code'] if reseller else '', discount, commission, email))
        aviso_pedido(c, code, name, phone, email, delivery, method, str(d.get('delivery_date', ''))[:100], address, clean, subtotal,
                     discount, shipping, total, reseller, str(d.get('notes', ''))[:500])
    return jsonify({'ok': True, 'code': code, 'subtotal': subtotal, 'discount': discount,
                    'reseller_code': reseller['code'] if reseller else '',
                    'shipping': shipping, 'total': total,
                    'delivery_label': delivery['label'], 'sector': delivery['sector'],
                    'review_url': s.get('review_url', ''), 'whatsapp': s.get('whatsapp', '18296759640')})


@app.post('/api/resellers/validate')
def validate_reseller():
    """Publico: comprueba un codigo y devuelve SOLO su % de descuento (no el nombre del vendedor)."""
    code = clean_reseller_code(body().get('code'))
    if not code:
        return jsonify({'valid': False, 'error': 'Escribe el código'}), 404
    with db() as c:
        r = find_reseller(c, code)
    if not r:
        return jsonify({'valid': False, 'error': 'Código no válido o inactivo'}), 404
    return jsonify({'valid': True, 'code': r['code'], 'discount_pct': reseller_pcts(r)[0]})


def _find_order(c, key):
    cols = 'code,status,payment_status,delivery_date,updated_at,incident'
    # 1) Busqueda exacta (usa el indice de la columna code).
    row = c.execute(f'SELECT {cols} FROM orders WHERE code=%s', ('VIA-' + key,)).fetchone()
    # 2) Respaldo: compara sin guiones ni espacios y sin importar mayusculas, por si el
    #    codigo guardado trae algun caracter distinto al que escribe el cliente.
    if not row:
        row = c.execute(
            f"SELECT {cols} FROM orders WHERE REGEXP_REPLACE(UPPER(code),'[^A-Z0-9]','','g')=%s "
            'ORDER BY id DESC LIMIT 1', ('VIA' + key,)).fetchone()
    return row


@app.get('/api/track/<code>')
def track_order(code):
    key = normalize_code(code)
    if len(key) < 4:
        return jsonify({'error': 'Escribe el código completo de tu pedido (ejemplo: VIA-A1B2C3D4).'}), 404
    try:
        row = None
        # La réplica puede ir unos segundos atrasada: si no ve el pedido (recién creado), pregunta al principal.
        for source in ((rdb, db) if REPLICA_DSN else (db,)):
            with source() as c:
                row = _find_order(c, key)
            if row:
                break
    except Exception:
        # Un fallo de conexion YA NO se disfraza de "pedido no existe".
        app.logger.exception('Seguimiento: fallo al consultar la base de datos')
        return jsonify({'error': 'No pudimos consultar el pedido en este momento (problema de conexión). '
                                 'Intenta de nuevo en un minuto.'}), 503
    if not row:
        return jsonify({'error': 'No encontramos un pedido con ese código. Revisa e inténtalo otra vez.'}), 404
    return jsonify(row)


# ---------------------------------------------------------------------------
# Administrador
# ---------------------------------------------------------------------------
_LOGIN_FAILS = {}  # ip -> [momentos de intentos fallidos] (por instancia; frena fuerza bruta)


def _login_ip():
    xff = request.headers.get('X-Forwarded-For', '')
    return (xff.split(',')[0].strip() or request.remote_addr or '?')[:60]


def _login_blocked(ip):
    limit = datetime.now(timezone.utc).timestamp() - 15 * 60
    fails = [t for t in _LOGIN_FAILS.get(ip, []) if t > limit]
    _LOGIN_FAILS[ip] = fails
    if len(_LOGIN_FAILS) > 500:  # evita que el diccionario crezca sin limite
        for k in [k for k, v in _LOGIN_FAILS.items() if not v][:200]:
            _LOGIN_FAILS.pop(k, None)
    return len(fails) >= 8


@app.post('/api/login')
def login():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        data = request.form
    email = str(data.get('email', '')).strip().lower()
    password = str(data.get('password', '')).strip()
    ip = _login_ip()
    if _login_blocked(ip):
        return jsonify({'error': 'Demasiados intentos fallidos. Espera 15 minutos e inténtalo de nuevo.'}), 429

    # 1) Cuenta principal (variables de entorno): funciona exactamente igual que antes.
    if ADMIN_EMAIL and ADMIN_PASSWORD:
        ok_email = hmac.compare_digest(email.encode('utf-8'), ADMIN_EMAIL.encode('utf-8'))
        ok_pass = hmac.compare_digest(password.encode('utf-8'), ADMIN_PASSWORD.encode('utf-8'))
        if ok_email and ok_pass:
            _LOGIN_FAILS.pop(ip, None)
            session.clear()
            session.permanent = True
            session['admin'] = True
            session['email'] = ADMIN_EMAIL
            session['role'] = 'admin'
            return jsonify({'ok': True, 'email': ADMIN_EMAIL, 'role': 'admin', 'redirect': 'panel',
                            'owner': ADMIN_EMAIL == OWNER_EMAIL})

    # 2) Usuarios de la tabla users (secretaria, afiliado, cliente...).
    user = None
    try:
        with db() as c:
            user = c.execute('SELECT id,email,role,is_active,password_hash FROM users WHERE lower(email)=%s',
                             (email,)).fetchone()
    except Exception:
        app.logger.exception('Login: no se pudo consultar la tabla users')
    if user and user['password_hash'] and check_password_hash(user['password_hash'], password):
        if not user['is_active']:  # clave correcta pero la administracion aun no la aprueba
            return jsonify({'error': PENDING_MSG, 'pending': True}), 403
        _LOGIN_FAILS.pop(ip, None)
        _STAFF_CACHE.pop(user['id'], None)
        session.clear()
        session.permanent = True
        session['uid'] = user['id']
        session['email'] = str(user['email']).lower()
        session['role'] = user['role']
        resp = jsonify({'ok': True, 'email': session['email'], 'role': user['role'],
                        'redirect': ROLE_HOME.get(user['role'], 'tienda'), 'owner': session['email'] == OWNER_EMAIL})
        if user['role'] == 'afiliado':  # access + refresh token (sesión de 7 días) para el portal de afiliados
            try:
                import afiliados_bp
                resp = afiliados_bp.adjuntar_sesion(resp, user['id'])
            except Exception:
                app.logger.exception('No se pudo abrir la sesión con tokens del afiliado')
        return resp

    if not (ADMIN_EMAIL and ADMIN_PASSWORD) and not user:
        return jsonify({'error': 'El administrador debe configurar ADMIN_EMAIL y ADMIN_PASSWORD en el servidor.'}), 503
    _LOGIN_FAILS.setdefault(ip, []).append(datetime.now(timezone.utc).timestamp())
    return jsonify({'error': 'Correo o contraseña incorrectos'}), 401


@app.post('/api/logout')
def logout():
    try:
        import afiliados_bp
        afiliados_bp.cerrar_sesion_actual()
    except Exception:
        pass
    session.clear()
    return jsonify({'ok': True})


def safe_query(c, fn, default, label='', warnings=None):
    """Ejecuta una consulta dentro de un savepoint: si falla, devuelve 'default' y la transaccion sigue viva."""
    try:
        with c.transaction():
            return fn()
    except Exception as exc:
        print(f'[VIANE] consulta fallo ({label or "opcional"}): {exc!r}')
        if warnings is not None and label:
            warnings.append(label)
        return default


@app.get('/api/admin/data')
@admin_required
def admin_data():
    """Todo lo del panel. Cada seccion se consulta por separado: si una falla, el panel igual abre
    y avisa cual seccion no cargo (campo 'warnings')."""
    warnings = []
    with db() as c:
        def sq(label, fn, default):
            return safe_query(c, fn, default, label, warnings)

        cats = sq('categorías', lambda: rows(c, 'SELECT k.id,k.name,k.active,(SELECT COUNT(*) FROM products p '
                                                  'WHERE p.category=k.name) AS total FROM categories k ORDER BY k.id'), [])
        for k in cats:
            k['locked'] = k['name'] in LOCKED_CATEGORIES
        # lo ya pagado a cada vendedor (tabla del modulo de pagos; si aun no existe, queda en cero)
        paid = safe_query(c, lambda: {r['reseller_id']: float(r['v']) for r in rows(
            c, 'SELECT reseller_id, COALESCE(SUM(amount),0) AS v FROM reseller_payouts GROUP BY reseller_id')}, {})
        resellers = sq('vendedores', lambda: rows(
            c, 'SELECT r.id,r.name,r.code,r.active,r.created_at,r.discount_pct,r.commission_pct,'
               '(SELECT COUNT(*) FROM orders o WHERE o.reseller_id=r.id) AS orders_count,'
               # generado: comision de pedidos cuya venta existe y NO esta eliminada
               '(SELECT COALESCE(SUM(o.commission),0) FROM orders o '
               ' WHERE o.reseller_id=r.id AND EXISTS (SELECT 1 FROM sales s '
               '  WHERE s.order_id=o.id AND s.deleted_at IS NULL)) AS earned,'
               # en proceso: comision de pedidos que aun no se entregan
               '(SELECT COALESCE(SUM(o.commission),0) FROM orders o '
               " WHERE o.reseller_id=r.id AND NOT (o.status = ANY(%s)) AND o.status <> 'Reembolsado' "
               "AND o.payment_status <> 'Reembolsado') AS pending "
               'FROM resellers r ORDER BY r.id DESC', (list(SALE_STATUSES),)), [])
        for r in resellers:
            r['paid'] = round(paid.get(r['id'], 0.0), 2)
            r['balance'] = round(float(r['earned'] or 0) - r['paid'], 2)  # por pagar = generado - pagado
        data = {
            'products': sq('productos', lambda: rows(c, 'SELECT * FROM products ORDER BY id DESC'), []),
            'reviews': sq('reseñas', lambda: rows(c, 'SELECT * FROM reviews ORDER BY id DESC'), []),
            # Entregado / Terminado ya no se listan aqui: viven en Ventas. Reembolsados tampoco.
            'orders': sq('pedidos', lambda: rows(
                c, "SELECT * FROM orders WHERE NOT (status = ANY(%s)) AND status <> 'Reembolsado' "
                   "AND payment_status <> 'Reembolsado' ORDER BY id DESC", (list(SALE_STATUSES),)), []),
            'categories': cats,
            'ads': sq('publicidad', lambda: rows(c, 'SELECT * FROM ads ORDER BY id DESC'), []),
            'payments': sq('pagos y propinas', lambda: rows(c, 'SELECT * FROM payments ORDER BY id DESC'), []),
            'resellers': resellers,
            'reseller_discount': RESELLER_DISCOUNT_PCT,
            'reseller_commission': RESELLER_COMMISSION_PCT,
            'settings': sq('ajustes', lambda: public_settings(c), {}),
            'statuses': STATUSES,
            'warnings': warnings,
        }
        return jsonify(data)


# --- Subida de archivos (se guardan en Supabase) ------------------------------
@app.post('/api/upload')
@admin_required
def upload():
    """Guarda un archivo (hasta 4 MB) en Supabase. Devuelve {'url', 'filename', 'type'}.
    La url (/media/<id>) es la que se guarda en el producto, logo, anuncio o reproductor."""
    f = request.files.get('file')
    kind = request.form.get('kind', 'image')
    if not f or not f.filename:
        return jsonify({'error': 'Selecciona un archivo'}), 400
    allowed = ALLOWED_MEDIA if kind == 'media' else ALLOWED_IMAGES
    if not allowed_file(f.filename, allowed):
        return jsonify({'error': 'Tipo de archivo no permitido'}), 400

    ext = f.filename.rsplit('.', 1)[1].lower()
    data = f.read()
    if not data:
        return jsonify({'error': 'El archivo está vacío'}), 400
    if len(data) > MAX_SERVER_UPLOAD:
        return too_large(None)
    name = (secure_filename(f.filename.rsplit('.', 1)[0])[:60] or 'archivo') + '.' + ext

    with db() as c:
        row = c.execute(
            'INSERT INTO media(filename,content_type,data,size,created_at) VALUES(%s,%s,%s,%s,%s) RETURNING id',
            (name, MEDIA_TYPES[ext], data, len(data), now())).fetchone()
    return jsonify({'url': f"/media/{row['id']}", 'filename': name, 'type': MEDIA_TYPES[ext]})


@app.post('/api/upload-signature')
@admin_required
def upload_signature():
    """OPCIONAL (necesita Cloudinary): firma para subir archivos GRANDES (video/audio) directo
    del navegador a Cloudinary, sin pasar por Vercel (limite 4.5 MB)."""
    if not cloudinary_ready():
        return jsonify({'error': 'Cloudinary no está configurado (revisa CLOUDINARY_URL en Vercel).'}), 503

    resource_type = body().get('resource_type', 'image')
    if resource_type not in ('image', 'video'):
        return jsonify({'error': 'resource_type inválido'}), 400

    cfg = cloudinary.config()

    # Ordenamos los parámetros alfabéticamente para evitar conflictos en la firma (folder antes que timestamp)
    params = {
        'folder': 'viane',
        'timestamp': int(datetime.now(timezone.utc).timestamp())
    }

    signature = cloudinary.utils.api_sign_request(params, cfg.api_secret)

    return jsonify({
        'upload_url': f'https://api.cloudinary.com/v1_1/{cfg.cloud_name}/{resource_type}/upload',
        'api_key': cfg.api_key,
        'timestamp': params['timestamp'],
        'folder': params['folder'],
        'signature': signature,
    })


# --- Productos ----------------------------------------------------------------
@app.post('/api/products')
@admin_required
def create_product():
    d = body()
    name = str(d.get('name', '')).strip()
    desc = str(d.get('description', '')).strip()
    image = str(d.get('image', '')).strip()
    price = to_float(d.get('price'))
    if price is None:
        return jsonify({'error': 'Precio inválido'}), 400
    if not name or not desc or not image or price < 0:
        return jsonify({'error': 'Nombre, imagen, precio y descripción son obligatorios'}), 400
    with db() as c:
        category = resolve_category(c, name, d.get('category'))
        row = c.execute(
            'INSERT INTO products(name,category,price,description,image,active,created_at) '
            'VALUES(%s,%s,%s,%s,%s,%s,%s) RETURNING id',
            (name, category, price, desc, image,
             1 if d.get('active', True) else 0, now())).fetchone()
    return jsonify({'id': row['id'], 'ok': True})


@app.put('/api/products/<int:pid>')
@admin_required
def update_product(pid):
    d = body()
    with db() as c:
        old = c.execute('SELECT * FROM products WHERE id=%s', (pid,)).fetchone()
        if not old:
            return jsonify({'error': 'Producto no encontrado'}), 404
        vals = {k: d.get(k, old[k]) for k in ['name', 'category', 'price', 'description', 'image', 'active']}
        price = to_float(vals['price'])
        if price is None or price < 0:
            return jsonify({'error': 'Precio inválido'}), 400
        if not vals['name'] or not vals['description'] or not vals['image']:
            return jsonify({'error': 'Faltan campos requeridos'}), 400
        category = resolve_category(c, vals['name'], vals['category'])
        c.execute('UPDATE products SET name=%s,category=%s,price=%s,description=%s,image=%s,active=%s WHERE id=%s',
                  (vals['name'], category, price, vals['description'], vals['image'],
                   int(bool(vals['active'])), pid))
    return jsonify({'ok': True})


@app.delete('/api/products/<int:pid>')
@admin_required
def delete_product(pid):
    with db() as c:
        c.execute('DELETE FROM recipe_items WHERE product_id=%s', (pid,))
        c.execute('DELETE FROM products WHERE id=%s', (pid,))
    return jsonify({'ok': True})


# --- Reseñas (moderacion) -------------------------------------------------------
@app.patch('/api/reviews/<int:rid>')
@admin_required
def moderate_review(rid):
    d = body()
    with db() as c:
        c.execute('UPDATE reviews SET approved=%s,admin_reply=%s WHERE id=%s',
                  (int(bool(d.get('approved', False))), str(d.get('admin_reply', ''))[:1000], rid))
    return jsonify({'ok': True})


@app.delete('/api/reviews/<int:rid>')
@admin_required
def delete_review(rid):
    with db() as c:
        c.execute('DELETE FROM reviews WHERE id=%s', (rid,))
    return jsonify({'ok': True})


# --- Pedidos ----------------------------------------------------------------------
@app.patch('/api/orders/<int:oid>')
@admin_required
def update_order(oid):
    d = body()
    status = d.get('status', 'Pago pendiente')
    payment = str(d.get('payment_status', 'Pago pendiente'))[:100]
    if status not in STATUSES:
        return jsonify({'error': 'Estado no válido'}), 400
    notes = str(d['notes'])[:2000] if 'notes' in d else None  # None = conservar las notas del cliente
    with db() as c:
        cur = c.execute(
            'UPDATE orders SET status=%s,payment_status=%s,notes=COALESCE(%s,notes),incident=%s,updated_at=%s '
            'WHERE id=%s',
            (status, payment, notes, str(d.get('incident', ''))[:1000], now(), oid))
        if cur.rowcount == 0:
            return jsonify({'error': 'Pedido no encontrado'}), 404
        # Entregado / Terminado -> pasa solo a Ventas; cualquier otro estado -> se quita de Ventas.
        if status in SALE_STATUSES:
            save_sale(c, c.execute('SELECT * FROM orders WHERE id=%s', (oid,)).fetchone())
        else:
            c.execute('DELETE FROM sales WHERE order_id=%s', (oid,))
        for hook in ORDER_HOOKS:  # modulos extra (reembolsos); un fallo ahi nunca rompe el guardado
            try:
                with c.transaction():
                    hook(c, oid, status, payment)
            except Exception as exc:
                print(f'[VIANE] gancho de pedido fallo: {exc!r}')
    return jsonify({'ok': True, 'moved_to_sales': status in SALE_STATUSES})


# --- Ajustes ----------------------------------------------------------------------
@app.put('/api/settings')
@admin_required
def update_settings():
    d = body()
    allowed = {'brand_name', 'logo', 'whatsapp', 'instagram', 'background_type',
               'background_value', 'review_url', 'tips_message',
               'music_url', 'music_title', 'music_kind', 'paypal_rate',
               'free_ship_min', 'delivery_note', 'returns_note', 'size_guide', 'ga_id',
               'paypal_wallets', 'apple_pay_file', 'xmas_hat', 'theme_bg_url', 'theme_bg_on', 'theme_sticker',
               'legal_terms', 'legal_privacy', 'legal_returns'}
    if 'paypal_rate' in d:  # tasa para cobrar en US$ con PayPal (pesos por 1 dolar)
        x = to_float(str(d['paypal_rate']).replace(',', '.'))
        if x is None or not 1 <= x <= 100000:
            return jsonify({'error': 'La tasa debe ser un número mayor que 1 (pesos dominicanos por 1 dólar).'}), 400
        d['paypal_rate'] = str(round(x, 4))
    if 'theme_bg_on' in d:  # fondo de temporada activo ('1') o no ('0')
        d['theme_bg_on'] = '1' if str(d['theme_bg_on']).strip() == '1' else '0'
    if 'theme_bg_url' in d:  # solo rutas del sitio o https (nada de javascript: ni data:)
        v = str(d['theme_bg_url'] or '').strip()[:500]
        if v and not re.match(r'^(/|https://)', v):
            return jsonify({'error': 'La imagen de fondo debe ser un archivo subido o un enlace https.'}), 400
        d['theme_bg_url'] = v
    if 'theme_sticker' in d:  # '' = gorro navideño incluido; o un emoji corto; o una imagen/GIF subido
        v = str(d['theme_sticker'] or '').strip()[:500]
        if v and not re.match(r'^(/|https://)', v) and len(v) > 8:
            return jsonify({'error': 'El sticker debe ser un emoji, un archivo subido o un enlace https.'}), 400
        d['theme_sticker'] = v
    if 'xmas_hat' in d:  # gorro navideño sobre el logo: '0' = oculto
        d['xmas_hat'] = '0' if str(d['xmas_hat']).strip() in ('0', 'false', 'False', '') else '1'
    if 'paypal_wallets' in d:  # Apple Pay / Google Pay: '1' = activado
        d['paypal_wallets'] = '1' if str(d['paypal_wallets']).strip() in ('1', 'true', 'True') else ''
    if 'free_ship_min' in d:  # envio gratis desde X (RD$); vacio = desactivado
        raw = str(d['free_ship_min'] or '').strip().replace(',', '.')
        if raw:
            x = to_float(raw)
            if x is None or not 0 <= x <= 10_000_000:
                return jsonify({'error': 'El monto de envío gratis debe ser un número (RD$) o quedar vacío.'}), 400
            raw = str(round(x, 2))
        d['free_ship_min'] = raw
    if 'ga_id' in d:  # ID de Google Analytics 4, por ejemplo G-ABC123XYZ
        g = str(d['ga_id'] or '').strip().upper()
        if g and not re.fullmatch(r'(G|GT|AW)-[A-Z0-9]{4,20}', g):
            return jsonify({'error': 'El ID de Google Analytics no es válido (ejemplo: G-ABC123XYZ).'}), 400
        d['ga_id'] = g
    with db() as c:
        for k, v in d.items():
            if k not in allowed:
                continue
            v = '' if v is None else str(v)
            if k == 'music_url':
                v = safe_media_url(v)
            elif k == 'music_kind':
                v = v if v in ('audio', 'video') else 'audio'
            c.execute('INSERT INTO settings(key,value) VALUES(%s,%s) '
                      'ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value', (k, v[:(20000 if k == 'apple_pay_file' else 4000)]))
    return jsonify({'ok': True})


# --- Anuncios -----------------------------------------------------------------------
@app.post('/api/ads')
@admin_required
def add_ad():
    d = body()
    if not d.get('title') or not d.get('url'):
        return jsonify({'error': 'Título y enlace son obligatorios'}), 400
    with db() as c:
        row = c.execute('INSERT INTO ads(title,url,image,active) VALUES(%s,%s,%s,%s) RETURNING id',
                        (str(d['title']), str(d['url']), str(d.get('image', '')),
                         int(bool(d.get('active', True))))).fetchone()
    return jsonify({'ok': True, 'id': row['id']})


@app.put('/api/ads/<int:aid>')
@admin_required
def update_ad(aid):
    d = body()
    with db() as c:
        c.execute('UPDATE ads SET title=%s,url=%s,image=%s,active=%s WHERE id=%s',
                  (str(d.get('title', '')), str(d.get('url', '')), str(d.get('image', '')),
                   int(bool(d.get('active', True))), aid))
    return jsonify({'ok': True})


@app.delete('/api/ads/<int:aid>')
@admin_required
def delete_ad(aid):
    with db() as c:
        c.execute('DELETE FROM ads WHERE id=%s', (aid,))
    return jsonify({'ok': True})


# --- Metodos de pago ------------------------------------------------------------------
@app.post('/api/payments')
@admin_required
def add_payment():
    d = body()
    if not d.get('title') or not d.get('url'):
        return jsonify({'error': 'Nombre y enlace de pago son obligatorios'}), 400
    with db() as c:
        row = c.execute(
            'INSERT INTO payments(title,url,details,active,tip_enabled) VALUES(%s,%s,%s,%s,%s) RETURNING id',
            (str(d['title']), str(d['url']), str(d.get('details', '')),
             int(bool(d.get('active', True))), int(bool(d.get('tip_enabled', False))))).fetchone()
    return jsonify({'ok': True, 'id': row['id']})


@app.put('/api/payments/<int:pid>')
@admin_required
def update_payment(pid):
    d = body()
    with db() as c:
        c.execute('UPDATE payments SET title=%s,url=%s,details=%s,active=%s,tip_enabled=%s WHERE id=%s',
                  (str(d.get('title', '')), str(d.get('url', '')), str(d.get('details', '')),
                   int(bool(d.get('active', True))), int(bool(d.get('tip_enabled', False))), pid))
    return jsonify({'ok': True})


@app.delete('/api/payments/<int:pid>')
@admin_required
def delete_payment(pid):
    with db() as c:
        c.execute('DELETE FROM payments WHERE id=%s', (pid,))
    return jsonify({'ok': True})


# --- Categorias ---------------------------------------------------------------
@app.post('/api/categories')
@admin_required
def add_category():
    name = clean_cat(body().get('name'))
    if not name:
        return jsonify({'error': 'Escribe el nombre de la categoría'}), 400
    with db() as c:
        c.execute('INSERT INTO categories(name,active,created_at) VALUES(%s,1,%s) '
                  'ON CONFLICT (name) DO UPDATE SET active=1', (name, now()))
    return jsonify({'ok': True})


@app.put('/api/categories/<int:cid>')
@admin_required
def update_category(cid):
    """Renombra y/o muestra-oculta una categoria. Solo cambia lo que viene en la peticion:
    {'name': 'nuevo'} renombra (y mueve sus productos), {'active': false} la oculta."""
    d = body()
    with db() as c:
        row = c.execute('SELECT name FROM categories WHERE id=%s', (cid,)).fetchone()
        if not row:
            return jsonify({'error': 'Categoría no encontrada'}), 404
        if 'name' in d:
            old, new = row['name'], clean_cat(d.get('name'))
            if not new:
                return jsonify({'error': 'Escribe el nombre de la categoría'}), 400
            if new != old:
                if old in LOCKED_CATEGORIES:
                    return jsonify({'error': 'Esta categoría se asigna automáticamente por el nombre del '
                                             'producto y no se puede renombrar. Puedes ocultarla.'}), 400
                if c.execute('SELECT 1 FROM categories WHERE name=%s AND id<>%s', (new, cid)).fetchone():
                    return jsonify({'error': 'Ya existe una categoría con ese nombre'}), 400
                c.execute('UPDATE categories SET name=%s WHERE id=%s', (new, cid))
                c.execute('UPDATE products SET category=%s WHERE category=%s', (new, old))
        if 'active' in d:
            c.execute('UPDATE categories SET active=%s WHERE id=%s', (int(bool(d['active'])), cid))
    return jsonify({'ok': True})


@app.delete('/api/categories/<int:cid>')
@admin_required
def delete_category(cid):
    with db() as c:
        row = c.execute('SELECT name FROM categories WHERE id=%s', (cid,)).fetchone()
        if not row:
            return jsonify({'error': 'Categoría no encontrada'}), 404
        if row['name'] != 'otros':
            ensure_category(c, 'otros')
            c.execute('UPDATE products SET category=%s WHERE category=%s', ('otros', row['name']))
        elif c.execute('SELECT 1 FROM products WHERE category=%s', ('otros',)).fetchone():
            return jsonify({'error': 'No puedes eliminar "otros" mientras tenga productos'}), 400
        c.execute('DELETE FROM categories WHERE id=%s', (cid,))
    return jsonify({'ok': True})


@app.post('/api/categories/reclassify')
@admin_required
def reclassify():
    with db() as c:
        changed = reclassify_all(c)
    return jsonify({'ok': True, 'changed': changed})


# --- Vendedores (revendedores) ----------------------------------------------------
@app.post('/api/resellers')
@admin_required
def add_reseller():
    d = body()
    name = str(d.get('name', '')).strip()[:80]
    if not name:
        return jsonify({'error': 'Escribe el nombre del vendedor'}), 400
    raw = str(d.get('code') or '').strip()
    code = clean_reseller_code(raw) if raw else 'VND-' + secrets.token_hex(3).upper()
    if len(code) < 3:
        return jsonify({'error': 'El código debe tener al menos 3 caracteres (letras, números o guion)'}), 400
    try:
        disc = parse_pct(d.get('discount_pct'), RESELLER_DISCOUNT_PCT)
        comm = parse_pct(d.get('commission_pct'), RESELLER_COMMISSION_PCT)
    except ValueError:
        return jsonify({'error': 'Los porcentajes deben estar entre 0 y 100'}), 400
    with db() as c:
        if c.execute('SELECT 1 FROM resellers WHERE code=%s', (code,)).fetchone():
            return jsonify({'error': 'Ese código ya existe. Elige otro.'}), 400
        row = c.execute('INSERT INTO resellers(name,code,active,created_at,discount_pct,commission_pct) '
                        'VALUES(%s,%s,1,%s,%s,%s) RETURNING id', (name, code, now(), disc, comm)).fetchone()
    return jsonify({'ok': True, 'id': row['id'], 'code': code})


@app.put('/api/resellers/<int:rid>')
@admin_required
def update_reseller(rid):
    """Cambia solo lo que viene en la peticion: name, code, active, discount_pct y/o commission_pct."""
    d = body()
    with db() as c:
        if not c.execute('SELECT 1 FROM resellers WHERE id=%s', (rid,)).fetchone():
            return jsonify({'error': 'Vendedor no encontrado'}), 404
        sets, vals = [], []
        if 'name' in d:
            name = str(d['name']).strip()[:80]
            if not name:
                return jsonify({'error': 'Escribe el nombre del vendedor'}), 400
            sets.append('name=%s'); vals.append(name)
        if 'code' in d:
            code = clean_reseller_code(d['code'])
            if len(code) < 3:
                return jsonify({'error': 'El código debe tener al menos 3 caracteres (letras, números o guion)'}), 400
            if c.execute('SELECT 1 FROM resellers WHERE code=%s AND id<>%s', (code, rid)).fetchone():
                return jsonify({'error': 'Ese código ya existe. Elige otro.'}), 400
            sets.append('code=%s'); vals.append(code)
        for field in ('discount_pct', 'commission_pct'):
            if field in d:
                try:
                    pct = parse_pct(d[field], None)
                except ValueError:
                    pct = None
                if pct is None:
                    return jsonify({'error': 'Los porcentajes deben estar entre 0 y 100'}), 400
                sets.append(f'{field}=%s'); vals.append(pct)
        if 'active' in d:
            sets.append('active=%s'); vals.append(int(bool(d['active'])))
        if sets:
            c.execute(f"UPDATE resellers SET {','.join(sets)} WHERE id=%s", (*vals, rid))
    return jsonify({'ok': True})


@app.delete('/api/resellers/<int:rid>')
@admin_required
def delete_reseller(rid):
    # Los pedidos ya hechos conservan el nombre y el codigo del vendedor (copia en el pedido).
    with db() as c:
        c.execute('DELETE FROM resellers WHERE id=%s', (rid,))
    return jsonify({'ok': True})


# --- Control de costos: insumos (compras) y recetas por bandeja -------------------
@app.get('/api/costs')
@admin_required
def costs_data():
    """Todo lo de la pagina de Costos en UNA sola peticion (ligera: sin imagenes)."""
    with db() as c:
        supplies = rows(c, 'SELECT id,name,qty,cost,sale_price,supplier,bought_on FROM supplies '
                           'ORDER BY id DESC LIMIT 500')
        ingredients = rows(c, 'SELECT MIN(name) AS name, skey, SUM(qty) AS qty, SUM(cost) AS cost '
                              'FROM supplies GROUP BY skey ORDER BY MIN(name)')
        products = rows(c, 'SELECT id,name,price FROM products ORDER BY name')
        recipes = rows(c, 'SELECT product_id,skey,qty FROM recipe_items ORDER BY id')
    return jsonify({'supplies': supplies, 'ingredients': ingredients, 'products': products,
                    'recipes': recipes})


@app.post('/api/supplies/bulk')
@admin_required
def add_supplies():
    """Agrega hasta 20 insumos de una vez (todo o nada)."""
    items = body().get('rows')
    if not isinstance(items, list) or not items:
        return jsonify({'error': 'No hay filas para guardar'}), 400
    if len(items) > 20:
        return jsonify({'error': 'Máximo 20 insumos por vez'}), 400
    clean = []
    for n, r in enumerate(items, 1):
        try:
            clean.append(clean_supply(r))
        except ValueError as e:
            label = r.get('row') if isinstance(r, dict) and r.get('row') else n
            return jsonify({'error': f'Fila {label}: {e}'}), 400
    with db() as c:
        for t in clean:
            c.execute('INSERT INTO supplies(name,skey,qty,cost,sale_price,supplier,bought_on,created_at) '
                      'VALUES(%s,%s,%s,%s,%s,%s,%s,%s)', (*t, now()))
    return jsonify({'ok': True, 'count': len(clean)})


@app.put('/api/supplies/<int:sid>')
@admin_required
def update_supply(sid):
    try:
        t = clean_supply(body())
    except ValueError as e:
        return jsonify({'error': str(e).capitalize()}), 400
    with db() as c:
        old = c.execute('SELECT skey FROM supplies WHERE id=%s', (sid,)).fetchone()
        if not old:
            return jsonify({'error': 'Insumo no encontrado'}), 404
        c.execute('UPDATE supplies SET name=%s,skey=%s,qty=%s,cost=%s,sale_price=%s,supplier=%s,bought_on=%s '
                  'WHERE id=%s', (*t, sid))
        # Si se renombro el unico registro de ese insumo, las recetas lo siguen.
        if old['skey'] != t[1] and not c.execute('SELECT 1 FROM supplies WHERE skey=%s', (old['skey'],)).fetchone():
            c.execute('UPDATE recipe_items SET skey=%s WHERE skey=%s', (t[1], old['skey']))
    return jsonify({'ok': True})


@app.delete('/api/supplies/<int:sid>')
@admin_required
def delete_supply(sid):
    with db() as c:
        c.execute('DELETE FROM supplies WHERE id=%s', (sid,))
    return jsonify({'ok': True})


@app.put('/api/recipes/<int:pid>')
@admin_required
def save_recipe(pid):
    """Reemplaza la receta (insumos y cantidades usadas) de una bandeja."""
    items = body().get('items')
    if not isinstance(items, list) or len(items) > 40:
        return jsonify({'error': 'Receta inválida (máximo 40 insumos)'}), 400
    clean = {}
    for it in items:
        if not isinstance(it, dict):
            continue
        key, q = str(it.get('skey') or '').strip()[:80], num(it.get('qty'))
        if key and q is not None and q > 0:
            clean[key] = clean.get(key, 0.0) + q
    with db() as c:
        if not c.execute('SELECT 1 FROM products WHERE id=%s', (pid,)).fetchone():
            return jsonify({'error': 'Producto no encontrado'}), 404
        valid = {r['skey'] for r in rows(c, 'SELECT DISTINCT skey FROM supplies WHERE skey = ANY(%s)',
                                         (list(clean),))}
        c.execute('DELETE FROM recipe_items WHERE product_id=%s', (pid,))
        for key, q in clean.items():
            if key in valid:
                c.execute('INSERT INTO recipe_items(product_id,skey,qty) VALUES(%s,%s,%s)', (pid, key, q))
    return jsonify({'ok': True})


# --- Ventas (pedidos entregados o terminados) -----------------------------------
@app.get('/api/sales')
@admin_required
def list_sales():
    """Ventas con filtro por fechas (?from=AAAA-MM-DD&to=AAAA-MM-DD).
    Por defecto devuelve las ventas ACTIVAS; con ?deleted=1 devuelve las eliminadas (papelera).
    Las eliminadas no cuentan en ningun total y se borran de verdad despues de TRASH_DAYS."""
    want_trash = request.args.get('deleted') == '1'
    date_sql, params = '', []
    for arg, op in (('from', '>='), ('to', '<=')):
        v = (request.args.get(arg) or '').strip()
        if re.fullmatch(r'\d{4}-\d{2}-\d{2}', v):
            date_sql += f' AND s.sold_date {op} %s'
            params.append(v)
    cutoff = (datetime.now(timezone.utc) - timedelta(days=TRASH_DAYS)).isoformat()
    sql = ('SELECT s.id,s.order_id,s.code,s.customer,s.contact,s.purchase,s.address,s.amount,'
           's.sold_date,s.sector,s.shipping,s.subtotal,s.deleted_at,o.items,o.delivery_method,o.province,'
           'o.discount,o.reseller_name,o.commission '
           'FROM sales s LEFT JOIN orders o ON o.id=s.order_id '
           f"WHERE s.deleted_at IS {'NOT NULL' if want_trash else 'NULL'}")
    with db() as c:
        c.execute('DELETE FROM sales WHERE deleted_at IS NOT NULL AND deleted_at < %s', (cutoff,))
        data = rows(c, sql + date_sql + ' ORDER BY s.sold_date DESC, s.id DESC', tuple(params))
        trash_count = len(data) if want_trash else c.execute(
            'SELECT COUNT(*) AS n FROM sales s WHERE s.deleted_at IS NOT NULL' + date_sql,
            tuple(params)).fetchone()['n']
        pcosts = safe_query(c, lambda: product_costs(c), {})

    sales, sectors = [], {}
    tot = {'total': 0.0, 'subtotal': 0.0, 'shipping': 0.0, 'discount': 0.0, 'commission': 0.0,
           'cost': 0.0, 'profit': 0.0}
    cost_missing_count = 0
    for r in data:
        amount = float(r['amount'] or 0)
        shipping = float(r['shipping'] or 0)
        subtotal = float(r['subtotal'] or 0)
        if not subtotal and not shipping:  # ventas anteriores a la v3: el monto era solo productos
            subtotal = amount
        discount = float(r['discount'] or 0)
        commission = float(r['commission'] or 0)
        sector = r['sector'] or sector_from(r['delivery_method'], r['province'] or r['address'])
        # En ventas viejas "address" guardaba el texto del metodo de entrega, no una direccion.
        address = r['address'] if r['sector'] else ''
        lines = product_lines(r['items']) or [{'name': r['purchase'] or 'Pedido', 'qty': 1, 'price': None}]
        # Ganancia neta = precio de lista - costo de produccion - descuento (cupon) - comision del vendedor
        gross, cost, missing = order_cost(r['items'], pcosts)
        if not r['items']:
            gross = subtotal + discount
        profit = gross - discount - cost - commission
        cost_missing_count += 1 if missing else 0

        info = sectors.setdefault(sector, {'sector': sector, 'count': 0, 'amount': 0.0})
        info['count'] += 1
        info['amount'] += amount
        for k, v in (('total', amount), ('subtotal', subtotal), ('shipping', shipping),
                     ('discount', discount), ('commission', commission), ('cost', cost), ('profit', profit)):
            tot[k] += v
        sales.append({
            'id': r['id'], 'order_id': r['order_id'], 'code': r['code'], 'customer': r['customer'],
            'contact': r['contact'], 'sector': sector, 'address': address, 'amount': amount,
            'subtotal': subtotal, 'shipping': shipping, 'sold_date': r['sold_date'], 'lines': lines,
            'discount': discount, 'reseller': r['reseller_name'] or '', 'commission': commission,
            'cost': round(cost, 2), 'profit': round(profit, 2), 'cost_missing': missing,
            'deleted_at': (r['deleted_at'] or '')[:10],
        })

    by_sector = sorted(sectors.values(), key=lambda s: s['amount'], reverse=True)
    for s in by_sector:
        s['amount'] = round(s['amount'], 2)
        s['percent'] = round(s['amount'] / tot['total'] * 100, 1) if tot['total'] else 0.0
    count = len(sales)
    return jsonify({
        'sales': sales, 'count': count, 'total': round(tot['total'], 2),
        'subtotal': round(tot['subtotal'], 2), 'shipping': round(tot['shipping'], 2),
        'average': round(tot['total'] / count, 2) if count else 0.0, 'by_sector': by_sector,
        'discount': round(tot['discount'], 2), 'commission': round(tot['commission'], 2),
        'cost': round(tot['cost'], 2), 'profit': round(tot['profit'], 2),
        'cost_missing_count': cost_missing_count, 'trash_count': trash_count,
    })


@app.post('/api/sales/<int:sid>/void')
@admin_required
def void_sale(sid):
    """Borrado logico: la venta deja de sumarse en las ventas generales pero se conserva
    (TRASH_DAYS dias) y se puede reactivar."""
    with db() as c:
        cur = c.execute('UPDATE sales SET deleted_at=%s WHERE id=%s AND deleted_at IS NULL', (now(), sid))
        if cur.rowcount == 0:
            return jsonify({'error': 'Venta no encontrada o ya eliminada'}), 404
    return jsonify({'ok': True})


@app.post('/api/sales/<int:sid>/restore')
@admin_required
def restore_sale(sid):
    with db() as c:
        cur = c.execute('UPDATE sales SET deleted_at=NULL WHERE id=%s AND deleted_at IS NOT NULL', (sid,))
        if cur.rowcount == 0:
            return jsonify({'error': 'Venta no encontrada en las eliminadas'}), 404
    return jsonify({'ok': True})


@app.delete('/api/sales/<int:sid>')
@admin_required
def reopen_sale(sid):
    """Deshace una venta por error: el pedido vuelve a la lista de Pedidos como 'En camino'."""
    with db() as c:
        row = c.execute('SELECT order_id FROM sales WHERE id=%s', (sid,)).fetchone()
        if not row:
            return jsonify({'error': 'Venta no encontrada'}), 404
        c.execute('DELETE FROM sales WHERE id=%s', (sid,))
        if row['order_id']:
            c.execute("UPDATE orders SET status='En camino', updated_at=%s WHERE id=%s",
                      (now(), row['order_id']))
    return jsonify({'ok': True})


# --- Modulos extra y aislados (afiliados, reembolsos, pagos a vendedores): viane_extras.py ---
# Si ese archivo falta o falla, el sitio sigue funcionando igual que antes.
try:
    import viane_extras
    viane_extras.register(
        app, db=db, connect=connect, ensure_schema=ensure_schema, admin_required=admin_required,
        body=body, rows=rows, now=now, dr_date=_dr_date, norm=_norm, parse_pct=parse_pct,
        order_hooks=ORDER_HOOKS, migrations=MIGRATIONS, rdb=rdb,
        is_owner=is_owner_session, is_admin=is_admin_session, owner_email=OWNER_EMAIL,
        staff_cache=_STAFF_CACHE, staff_state=staff_state,
        reseller_defaults=(RESELLER_DISCOUNT_PCT, RESELLER_COMMISSION_PCT))
except Exception as exc:
    print(f'[VIANE] Modulos extra no disponibles: {exc!r}')

# --- Portal de afiliados (Blueprint independiente: afiliados_bp.py + templates/afiliados/) ---
try:
    import afiliados_bp
    afiliados_bp.init_afiliados(app, db=db, rdb=rdb, migrations=MIGRATIONS, is_admin=is_admin_session)
except Exception as exc:  # si falla, el resto del sitio sigue igual
    print(f'[VIANE] Portal de afiliados no disponible: {exc!r}')

# --- Inventario (en «Gastos y costos») y Pérdidas: módulo independiente inventario.py ---
try:
    import inventario
    inventario.init_inventario(app, db=lambda: db(), migrations=MIGRATIONS, is_admin=is_admin_session, skey=supply_key)
except Exception as exc:
    print(f'[VIANE] Inventario/Pérdidas no disponible: {exc!r}')

# --- Infraestructura: cola de trabajos (tabla jobs), indices, invalidación de caché, /api/worker/run y /api/maintenance/run ---
infra.init_infra(app, db=lambda: db(), migrations=MIGRATIONS, is_admin=is_admin_session)


if __name__ == '__main__':
    # Desarrollo local: python app.py  ->  http://localhost:5000
    app.run(debug=os.environ.get('FLASK_DEBUG') == '1', host='0.0.0.0', port=5000)
