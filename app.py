"""쌀담 온라인 쇼핑몰 (교육용 가상 사례).

공개 화면: 첫 화면, 전체 상품, 상품 상세, 장바구니(브라우저 localStorage에 저장)
회원 화면: 회원가입, 로그인, 로그아웃, 마이페이지(내 주문), 주문서(/checkout), 주문 내역(/receipt/주문번호)
결제: 토스페이먼츠 테스트 결제(.env의 TOSS_CLIENT_KEY=test_ck_…, TOSS_SECRET_KEY=test_sk_…)
관리자 화면(/admin…): 요약, 상품 관리, 결제 내역, 회원 목록 — 관리자만 열 수 있다.
관리자 지정: 터미널에서  flask --app app make-admin 이메일
"""
import base64
import csv
import functools
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import urllib.error
import urllib.request
import uuid
from pathlib import Path

import click
from flask import (
    Flask,
    Response,
    abort,
    flash,
    g,
    redirect,
    render_template,
    request,
    send_from_directory,
    session,
    url_for,
)
from markupsafe import Markup, escape
from werkzeug.security import check_password_hash, generate_password_hash

BASE_DIR = Path(__file__).resolve().parent
# 아래 세 경로는 테스트할 때만 환경변수로 바꾼다(기본은 프로젝트 폴더).
PRODUCTS_CSV = Path(os.environ.get("SSALDAM_PRODUCTS_CSV", BASE_DIR / "products.csv"))
DB_PATH = Path(os.environ.get("SSALDAM_DB", BASE_DIR / "shop.sqlite3"))
UPLOAD_DIR = Path(os.environ.get("SSALDAM_UPLOAD_DIR", BASE_DIR / "uploads"))
IMAGES_DIR = BASE_DIR / "images"  # 원본 사진 폴더(읽기만)

SHIPPING_FEE = 3000
FREE_SHIPPING_MIN = 40000

STATUSES = ["사전 예약", "판매 중", "출시 예정", "판매 중지"]
STATUS_STOPPED = "판매 중지"   # 공개 화면에서 숨김
STATUS_UPCOMING = "출시 예정"  # 상세에서 '아직 주문할 수 없습니다'
ON_SALE_STATUSES = ("판매 중", "사전 예약")  # 관리자 요약의 '판매 상품', 장바구니에 담을 수 있는 상태
LOW_STOCK = 5
MAX_PER_ORDER = 5  # 상품별 한 주문 최대 수량

# 주문 상태. 결제가 끝난 주문(PAID)만 합계에 넣고, 배송 상태로 바꿀 수 있다.
ORDER_STATUSES = ["결제 대기", "결제 완료", "배송 준비", "배송 완료", "결제 취소"]
PAID_STATUSES = ("결제 완료", "배송 준비", "배송 완료")
SHIPPING_STATUSES = ("배송 준비", "배송 완료")  # 관리자가 고를 수 있는 상태

MAX_IMAGE_BYTES = 3 * 1024 * 1024
# 사진 3MB + 글자 칸 여유. 이보다 큰 요청은 413 안내로 막는다.
MAX_REQUEST_BYTES = MAX_IMAGE_BYTES + 512 * 1024
ALLOWED_EXT = {".jpg": "jpeg", ".jpeg": "jpeg", ".png": "png", ".webp": "webp"}
SAVE_EXT = {"jpeg": ".jpg", "png": ".png", "webp": ".webp"}

CODE_RE = re.compile(r"^[A-Z0-9]+(?:-[A-Z0-9]+)*$")
DIGITS_RE = re.compile(r"^[0-9]+$")

app = Flask(__name__)
app.config.update(
    MAX_CONTENT_LENGTH=MAX_REQUEST_BYTES,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
)


# ---------------------------------------------------------------- 비밀 키
def load_env_file(path):
    """.env 파일의 '이름=값' 줄을 환경변수로 읽어 온다(이미 있는 환경변수가 우선)."""
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, value = line.split("=", 1)
        name, value = name.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ.setdefault(name, value)


def load_secret_key():
    """세션 서명용 키는 .env의 SECRET_KEY에서만 읽는다. 비어 있으면 서버를 띄우지 않는다."""
    load_env_file(BASE_DIR / ".env")
    key = os.environ.get("SECRET_KEY", "").strip()
    if not key:
        raise RuntimeError(
            "SECRET_KEY가 비어 있습니다. .env.example을 .env로 복사하고 "
            "SECRET_KEY= 뒤에 긴 무작위 값을 넣어 주세요. "
            '예: python -c "import secrets; print(secrets.token_hex(32))"'
        )
    return key


app.secret_key = load_secret_key()

# 배포 설정(.env). HTTPS로만 접속할 때 COOKIE_SECURE=1, nginx 뒤에서 돌릴 때 BEHIND_PROXY=1.
app.config["SESSION_COOKIE_SECURE"] = os.environ.get("COOKIE_SECURE", "0").strip() == "1"
if os.environ.get("BEHIND_PROXY", "0").strip() == "1":
    from werkzeug.middleware.proxy_fix import ProxyFix

    # nginx가 붙여 주는 X-Forwarded-For/Proto/Host를 한 단계만 믿는다.
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

# 검색·AI 수집 설정(.env).
# SITE_URL: canonical·Open Graph·sitemap에 쓰는 기준 주소(비어 있으면 지금 접속한 주소).
# ALLOW_INDEX: 1일 때만 수집을 허용한다. 그 밖의 값이면 robots.txt 전체 금지 + 모든 페이지 noindex.
app.config["SITE_URL"] = os.environ.get("SITE_URL", "").strip().rstrip("/")
app.config["ALLOW_INDEX"] = os.environ.get("ALLOW_INDEX", "0").strip() == "1"


# ---------------------------------------------------------------- 토스페이먼츠(테스트)
TOSS_CONFIRM_URL = "https://api.tosspayments.com/v1/payments/confirm"
TOSS_KEY_MISSING = "테스트 결제 키를 .env에 넣은 뒤 서버를 다시 시작하세요"


def load_toss_keys():
    """.env의 토스페이먼츠 키를 읽는다. 테스트 키(test_ck_, test_sk_)만 받는다.
    (클라이언트 키, 시크릿 키, 문제 안내)를 돌려준다. 키 값은 로그에 남기지 않는다."""
    client = os.environ.get("TOSS_CLIENT_KEY", "").strip()
    secret = os.environ.get("TOSS_SECRET_KEY", "").strip()
    if not client or not secret:
        return None, None, TOSS_KEY_MISSING
    if not client.startswith("test_ck_") or not secret.startswith("test_sk_"):
        return None, None, "test_ck_, test_sk_로 시작하는 테스트 키만 쓸 수 있습니다. " + TOSS_KEY_MISSING
    return client, secret, None


TOSS_CLIENT_KEY, TOSS_SECRET_KEY, TOSS_KEY_PROBLEM = load_toss_keys()


# ---------------------------------------------------------------- 데이터베이스
SCHEMA = """
CREATE TABLE IF NOT EXISTS products (
    code        TEXT PRIMARY KEY,
    brand       TEXT NOT NULL,
    name        TEXT NOT NULL,
    volume_ml   INTEGER NOT NULL CHECK (volume_ml > 0),
    price       INTEGER NOT NULL CHECK (price >= 0),
    stock       INTEGER NOT NULL CHECK (stock >= 0),
    status      TEXT NOT NULL,
    launch_plan TEXT NOT NULL DEFAULT '',
    ingredients TEXT NOT NULL DEFAULT '',
    test_status TEXT NOT NULL DEFAULT '',
    how_to_use  TEXT NOT NULL DEFAULT '',
    image       TEXT NOT NULL DEFAULT '',  -- 'images/파일' 또는 'uploads/파일', 없으면 ''
    created_at  TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    updated_at  TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    email         TEXT NOT NULL UNIQUE,          -- 소문자로 바꿔 저장
    name          TEXT NOT NULL,
    password_hash TEXT NOT NULL,                 -- werkzeug 해시만 저장(원문 없음)
    is_admin      INTEGER NOT NULL DEFAULT 0 CHECK (is_admin IN (0, 1)),
    created_at    TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);
CREATE TABLE IF NOT EXISTS orders (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    order_no        TEXT NOT NULL UNIQUE,         -- 화면에 보이는 주문번호
    user_id         INTEGER NOT NULL REFERENCES users(id),
    items           TEXT NOT NULL,                -- JSON: [{"code","name","price","qty"}, ...]
    amount          INTEGER NOT NULL CHECK (amount >= 0),        -- 결제 금액(배송비 포함)
    shipping_fee    INTEGER NOT NULL DEFAULT 0 CHECK (shipping_fee >= 0),
    recipient_name  TEXT NOT NULL,
    recipient_phone TEXT NOT NULL,
    address         TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT '결제 대기'
                    CHECK (status IN ('결제 대기', '결제 완료', '배송 준비', '배송 완료', '결제 취소')),
    created_at      TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);
CREATE INDEX IF NOT EXISTS orders_created ON orders (created_at);
"""

# 결제 승인 뒤 기록할 칸. 예전 DB에도 없으면 더한다(기존 주문은 그대로).
ORDER_EXTRA_COLUMNS = {
    "payment_key": "TEXT NOT NULL DEFAULT ''",
    "paid_at": "TEXT NOT NULL DEFAULT ''",
}


def migrate_orders(conn):
    have = {r[1] for r in conn.execute("PRAGMA table_info(orders)")}
    for name, decl in ORDER_EXTRA_COLUMNS.items():
        if name not in have:
            conn.execute(f"ALTER TABLE orders ADD COLUMN {name} {decl}")


def connect():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def seed_from_csv(conn):
    """products.csv를 읽기만 해서 상품표에 옮긴다(원본은 수정하지 않음)."""
    with PRODUCTS_CSV.open(encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            code = row["제품코드"].strip()
            image = f"images/{code}.jpg" if (IMAGES_DIR / f"{code}.jpg").is_file() else ""
            conn.execute(
                """INSERT OR IGNORE INTO products
                   (code, brand, name, volume_ml, price, stock, status,
                    launch_plan, ingredients, test_status, how_to_use, image)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    code,
                    row["브랜드"].strip(),
                    row["제품명"].strip(),
                    int(row["용량_ml"]),
                    int(row["판매가_원"]),
                    int(row["재고"] or 0),
                    row["판매상태"].strip(),
                    row["출시계획"].strip(),
                    row["공개성분"].strip(),
                    row["시험상태"].strip(),
                    row["사용방법"].strip(),
                    image,
                ),
            )


def init_db():
    """표를 만들고, 표가 비어 있으면 CSV 상품을 처음 한 번만 옮긴다.

    한 번 옮긴 뒤에는 meta 표에 기록해 두므로, 운영자가 상품을 모두 지워도
    다시 채워 넣지 않는다.
    """
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    conn = connect()
    try:
        with conn:
            conn.executescript(SCHEMA)
            migrate_orders(conn)
            seeded = conn.execute("SELECT 1 FROM meta WHERE key = 'csv_seeded'").fetchone()
            if not seeded:
                empty = conn.execute("SELECT COUNT(*) FROM products").fetchone()[0] == 0
                if empty:
                    seed_from_csv(conn)
                conn.execute(
                    "INSERT INTO meta (key, value) VALUES ('csv_seeded', datetime('now', 'localtime'))"
                )
    finally:
        conn.close()


def get_db():
    if "db" not in g:
        g.db = connect()
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def find_product(code):
    row = get_db().execute("SELECT * FROM products WHERE code = ?", (code,)).fetchone()
    return dict(row) if row else None


def visible_products():
    """공개 화면용: '판매 중지' 상품은 보이지 않는다."""
    rows = get_db().execute(
        "SELECT * FROM products WHERE status != ? ORDER BY created_at, code", (STATUS_STOPPED,)
    ).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------- 템플릿 도우미
@app.template_filter("won")
def won(value):
    return f"{value:,}원"


@app.template_filter("image_url")
def image_url(image):
    """저장된 사진 경로를 주소로 바꾼다. 사진이 없으면 None(기본 그림 사용)."""
    if image.startswith("uploads/") and (UPLOAD_DIR / image[len("uploads/"):]).is_file():
        return url_for("uploaded_file", filename=image[len("uploads/"):])
    if image.startswith("images/") and (IMAGES_DIR / image[len("images/"):]).is_file():
        return url_for("images", filename=image[len("images/"):])
    return None


def csrf_token():
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_urlsafe(32)
    return session["csrf_token"]


app.jinja_env.globals["csrf_token"] = csrf_token


@app.context_processor
def shared_values():
    return {
        "shipping_fee": SHIPPING_FEE,
        "free_shipping_min": FREE_SHIPPING_MIN,
        "current_user": g.get("user"),
        "site_description": SITE_DESCRIPTION,
        "page_indexable": page_indexable(),
        "canonical_url": canonical_url(),
    }


# ---------------------------------------------------------------- 검색·AI 수집(SEO·GEO)
SITE_NAME = "쌀담"
SITE_DESCRIPTION = (
    "쌀뜨물에서 출발한 자연주의 스킨케어 브랜드 쌀담의 온라인 상점입니다. "
    "춘천의 비던스가 기획한 강의 실습용 교육용 가상 사례로, 실제로 판매하지 않습니다."
)
VIRTUAL_NOTE = "교육용 가상 상품으로 실제로 판매하지 않습니다."
# 검색에 내보낼 공개 화면. 나머지 화면은 늘 noindex.
INDEXABLE_ENDPOINTS = {"index", "product_list", "product_detail"}
# robots.txt에서 수집을 막는 주소: 관리자·마이페이지·장바구니·주문서·주문 내역(+결제·API)
PRIVATE_PATHS = ["/admin", "/mypage", "/cart", "/checkout", "/receipt/", "/payments/", "/api/"]
SCHEMA_AVAILABILITY = "https://schema.org/"


def site_url():
    """기준 주소. .env의 SITE_URL이 없으면(로컬 개발) 지금 접속한 주소를 쓴다."""
    return app.config.get("SITE_URL") or request.url_root.rstrip("/")


def absolute_url(path):
    return site_url() + path


def page_indexable():
    return bool(app.config.get("ALLOW_INDEX")) and request.endpoint in INDEXABLE_ENDPOINTS


def canonical_url():
    """공개 화면에만 canonical을 붙인다(물음표 뒤 값은 뺀다)."""
    if request.endpoint not in INDEXABLE_ENDPOINTS:
        return None
    return absolute_url(request.path)


def og_image_for(products):
    """Open Graph 대표 사진: 사진이 있는 첫 상품. 없으면 None."""
    for p in products:
        path = image_url(p["image"])
        if path:
            return absolute_url(path)
    return None


def product_summary(product):
    """상품명·용량·가격·판매 상태·시험 상태를 한 줄로."""
    parts = [
        f"{product['name']} {product['volume_ml']}ml",
        won(product["price"]),
        f"판매 상태: {product['status']}",
    ]
    if product["test_status"]:
        parts.append(f"시험 상태: {product['test_status']}")
    return " · ".join(parts)


def schema_availability(product):
    """판매 상태를 schema.org 재고 값으로. 화면에 보이는 상태와 같게 맞춘다."""
    if product["status"] not in ON_SALE_STATUSES:
        return None  # 출시 예정: 아직 주문을 받지 않으므로 재고 값을 적지 않는다
    if product["stock"] <= 0:
        return SCHEMA_AVAILABILITY + ("SoldOut" if product["status"] == "사전 예약" else "OutOfStock")
    return SCHEMA_AVAILABILITY + ("PreOrder" if product["status"] == "사전 예약" else "InStock")


def product_jsonld(product, page_url, image):
    """schema.org Product. 후기·별점처럼 없는 정보는 넣지 않는다."""
    data = {
        "@context": "https://schema.org",
        "@type": "Product",
        "name": product["name"],
        "sku": product["code"],
        "brand": {"@type": "Brand", "name": product["brand"]},
        "description": f"{product_summary(product)}. {VIRTUAL_NOTE}",
        "url": page_url,
        "size": f"{product['volume_ml']}ml",
    }
    if image:
        data["image"] = [image]
    extra = [("시험 상태", product["test_status"]), ("출시 계획", product["launch_plan"]),
             ("공개 성분", product["ingredients"])]
    props = [{"@type": "PropertyValue", "name": n, "value": v} for n, v in extra if v]
    if props:
        data["additionalProperty"] = props
    offer = {
        "@type": "Offer",
        "url": page_url,
        "price": str(product["price"]),
        "priceCurrency": "KRW",
    }
    availability = schema_availability(product)
    if availability:
        offer["availability"] = availability
    data["offers"] = offer
    text = json.dumps(data, ensure_ascii=False, indent=2)
    # <script> 안에 넣으므로 </script> 같은 글자가 태그로 읽히지 않게 바꾼다.
    text = text.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    return Markup(text)


@app.after_request
def robots_header(response):
    """ALLOW_INDEX가 1이 아니면 사진·파일까지 모든 응답에 noindex 머리글을 붙인다."""
    if not app.config.get("ALLOW_INDEX"):
        response.headers.setdefault("X-Robots-Tag", "noindex, nofollow")
    return response


@app.route("/robots.txt")
def robots_txt():
    if not app.config.get("ALLOW_INDEX"):
        lines = ["# ALLOW_INDEX is not 1: block all crawling", "User-agent: *", "Disallow: /"]
    else:
        lines = ["User-agent: *", "Allow: /"]
        lines += [f"Disallow: {p}" for p in PRIVATE_PATHS]
        lines += ["", f"Sitemap: {absolute_url(url_for('sitemap_xml'))}"]
    return Response("\n".join(lines) + "\n", mimetype="text/plain")


@app.route("/sitemap.xml")
def sitemap_xml():
    entries = [(absolute_url(url_for("index")), None), (absolute_url(url_for("product_list")), None)]
    for p in visible_products():
        entries.append((absolute_url(url_for("product_detail", code=p["code"])), p["updated_at"][:10]))
    out = ['<?xml version="1.0" encoding="UTF-8"?>',
           '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">']
    for loc, lastmod in entries:
        out.append(f"  <url><loc>{escape(loc)}</loc>"
                   + (f"<lastmod>{escape(lastmod)}</lastmod>" if lastmod else "") + "</url>")
    out.append("</urlset>")
    return Response("\n".join(out) + "\n", mimetype="application/xml")


@app.route("/llms.txt")
def llms_txt():
    """AI 검색·답변 엔진용 안내(llmstxt.org 형식의 마크다운)."""
    lines = [
        f"# {SITE_NAME}",
        "",
        f"> {SITE_DESCRIPTION}",
        "",
        "- 비던스·쌀담은 강의 실습용 교육용 가상 사례입니다. 실제 회사·제품이 아니며 주문해도 배송되지 않습니다.",
        "- 상품 사진은 AI로 만든 실습용 이미지로 실제 제품이 아닙니다.",
        "- 피부 효과를 주장하지 않습니다. '맑음'은 브랜드 분위기를 나타내는 말입니다.",
        "- 후기·별점은 없습니다. 아래에 적힌 정보만 인용해 주세요.",
        f"- 배송비 {won(SHIPPING_FEE)}, 상품 합계 {won(FREE_SHIPPING_MIN)} 이상 무료. "
        f"한 주문에 상품별 {MAX_PER_ORDER}개까지.",
        "",
        "## 상품",
        "",
    ]
    products = visible_products()
    for p in products:
        url = absolute_url(url_for("product_detail", code=p["code"]))
        line = f"- [{p['name']}]({url}): {product_summary(p)}"
        if p["launch_plan"]:
            line += f" · 출시 계획: {p['launch_plan']}"
        lines.append(line)
    if not products:
        lines.append("- 지금 공개된 상품이 없습니다.")
    lines += [
        "",
        "## 페이지",
        "",
        f"- [홈]({absolute_url(url_for('index'))}): 브랜드 소개와 상품",
        f"- [전체 상품]({absolute_url(url_for('product_list'))}): 공개 상품 목록",
        f"- [사이트맵]({absolute_url(url_for('sitemap_xml'))})",
        "",
        "## 수집하지 않는 곳",
        "",
        "- 관리자, 마이페이지, 장바구니, 주문서, 주문 내역, 결제 화면은 회원 전용이라 내용을 담지 않습니다.",
    ]
    return Response("\n".join(lines) + "\n", mimetype="text/plain")


# ---------------------------------------------------------------- CSRF 확인
@app.before_request
def check_csrf():
    """데이터를 바꾸는 POST 요청은 모두 위조 방지값을 확인한다."""
    if request.method != "POST":
        return
    # 폼은 숨은 칸으로, 자바스크립트 요청(/api/...)은 X-CSRF-Token 머리글로 보낸다.
    sent = request.form.get("csrf_token", "") or request.headers.get("X-CSRF-Token", "")
    expected = session.get("csrf_token", "")
    if not sent or not expected or not secrets.compare_digest(sent, expected):
        abort(400)


# ---------------------------------------------------------------- 회원
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$")
PASSWORD_MIN = 8
PASSWORD_MAX = 128
LOGIN_FAILED = "이메일 또는 비밀번호가 맞지 않습니다"
# 없는 이메일로 로그인할 때도 해시 비교를 한 번 해서, 응답 시간으로 가입 여부가 드러나지 않게 한다.
DUMMY_HASH = generate_password_hash(secrets.token_hex(16))


@app.before_request
def load_user():
    """세션에 회원 번호가 있으면 회원 정보를 g.user에 올려 둔다."""
    g.user = None
    user_id = session.get("user_id")
    if user_id is None:
        return
    row = get_db().execute(
        "SELECT id, email, name, is_admin, created_at FROM users WHERE id = ?", (user_id,)
    ).fetchone()
    if row is None:  # 회원이 지워졌으면 로그인 상태도 푼다
        session.pop("user_id", None)
        return
    g.user = dict(row)


def is_admin_path(path):
    return path == "/admin" or path.startswith("/admin/")


@app.before_request
def require_admin():
    """/admin으로 시작하는 모든 주소: 비로그인은 로그인 화면으로, 일반 회원은 403."""
    if not is_admin_path(request.path):
        return
    if g.user is None:
        flash("관리자 화면은 로그인한 뒤 볼 수 있습니다.")
        back = request.full_path.rstrip("?") if request.method == "GET" else "/admin"
        return redirect(url_for("login", next=back))
    if not g.user["is_admin"]:
        abort(403)


def log_in(user_id):
    """세션을 새로 시작하고 회원 번호를 넣는다(이전 세션 값·위조 방지값은 버린다)."""
    session.clear()
    session["user_id"] = user_id


def safe_next(target):
    """로그인 뒤 돌아갈 주소. 이 사이트 안의 경로만 허용한다."""
    if target and target.startswith("/") and not target.startswith(("//", "/\\")):
        return target
    return url_for("index")


def login_required(view):
    @functools.wraps(view)
    def wrapped(*args, **kwargs):
        if g.user is None:
            back = request.full_path.rstrip("?")
            flash("로그인이 필요한 화면입니다. 로그인해 주세요.")
            return redirect(url_for("login", next=back))
        return view(*args, **kwargs)
    return wrapped


@app.route("/signup", methods=["GET", "POST"])
def signup():
    if g.user is not None:
        return redirect(url_for("index"))
    if request.method == "GET":
        return render_template("signup.html", form={"name": "", "email": ""}, errors={}, nav="signup")

    name = request.form.get("name", "").strip()
    email = request.form.get("email", "").strip().lower()
    password = request.form.get("password", "")
    password_confirm = request.form.get("password_confirm", "")
    errors = {}
    db = get_db()

    if not name:
        errors["name"] = "이름을 입력해 주세요."
    elif len(name) > 50:
        errors["name"] = "이름은 50자 이하로 입력해 주세요."

    if not email:
        errors["email"] = "이메일을 입력해 주세요."
    elif len(email) > 254 or not EMAIL_RE.match(email):
        errors["email"] = "이메일 형식이 올바르지 않습니다. 예: name@example.com"
    elif db.execute("SELECT 1 FROM users WHERE email = ?", (email,)).fetchone():
        errors["email"] = "이미 가입된 이메일입니다. 로그인해 주세요."

    if not password:
        errors["password"] = "비밀번호를 입력해 주세요."
    elif len(password) < PASSWORD_MIN:
        errors["password"] = f"비밀번호는 {PASSWORD_MIN}자 이상으로 입력해 주세요."
    elif len(password) > PASSWORD_MAX:
        errors["password"] = f"비밀번호는 {PASSWORD_MAX}자 이하로 입력해 주세요."

    if not password_confirm:
        errors["password_confirm"] = "비밀번호를 한 번 더 입력해 주세요."
    elif password_confirm != password:
        errors["password_confirm"] = "비밀번호가 서로 다릅니다. 같은 비밀번호를 입력해 주세요."

    form = {"name": name, "email": email}  # 비밀번호는 화면에 다시 채우지 않는다
    if errors:
        return render_template("signup.html", form=form, errors=errors, nav="signup"), 400

    try:
        with db:
            cur = db.execute(
                # 가입 화면에서는 늘 일반 회원(is_admin = 0). 관리자는 make-admin 명령으로만.
                "INSERT INTO users (email, name, password_hash, is_admin) VALUES (?, ?, ?, 0)",
                (email, name, generate_password_hash(password)),
            )
    except sqlite3.IntegrityError:  # 같은 순간에 같은 이메일로 가입한 경우
        errors["email"] = "이미 가입된 이메일입니다. 로그인해 주세요."
        return render_template("signup.html", form=form, errors=errors, nav="signup"), 400

    log_in(cur.lastrowid)
    flash(f"{name}님, 쌀담 회원이 되신 것을 환영합니다")
    return redirect(url_for("index"))


@app.route("/login", methods=["GET", "POST"])
def login():
    next_url = request.values.get("next", "")
    if g.user is not None:
        return redirect(safe_next(next_url))
    if request.method == "GET":
        return render_template("login.html", email="", failed=False, next_url=next_url, nav="login")

    email = request.form.get("email", "").strip().lower()
    password = request.form.get("password", "")
    row = get_db().execute(
        "SELECT id, password_hash FROM users WHERE email = ?", (email,)
    ).fetchone()
    # 회원이 없어도 비교는 한 번 한다. 실패 안내는 어떤 경우든 같은 문장 하나.
    ok = check_password_hash(row["password_hash"] if row else DUMMY_HASH, password)
    if not row or not ok:
        return render_template("login.html", email=email, failed=True, next_url=next_url,
                               nav="login"), 400

    log_in(row["id"])
    return redirect(safe_next(next_url))


@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    flash("로그아웃했습니다")
    return redirect(url_for("index"))


@app.route("/mypage")
@login_required
def mypage():
    rows = get_db().execute(
        "SELECT * FROM orders WHERE user_id = ? ORDER BY created_at DESC, id DESC", (g.user["id"],)
    ).fetchall()
    orders = []
    for r in rows:
        order = dict(r)
        order["items_text"] = order_items_text(order["items"])
        orders.append(order)
    return render_template("mypage.html", user=g.user, orders=orders, nav="mypage")


# ---------------------------------------------------------------- 공개 화면
@app.route("/")
def index():
    products = visible_products()
    return render_template("index.html", products=products, og_image=og_image_for(products), nav="home")


@app.route("/products")
def product_list():
    products = visible_products()
    return render_template("products.html", products=products, og_image=og_image_for(products),
                           nav="products")


@app.route("/products/<code>")
def product_detail(code):
    product = find_product(code)
    if product is None or product["status"] == STATUS_STOPPED:
        abort(404)
    on_sale = product["status"] in ON_SALE_STATUSES
    og_image = og_image_for([product])
    return render_template(
        "product_detail.html",
        product=product,
        page_description=f"{product_summary(product)}. {VIRTUAL_NOTE}",
        og_type="product",
        og_image=og_image,
        product_jsonld=product_jsonld(product, canonical_url(), og_image),
        is_upcoming=product["status"] == STATUS_UPCOMING,
        can_order=on_sale and product["stock"] > 0,
        sold_out=on_sale and product["stock"] <= 0,
        max_qty=max_qty(product),
        nav="products",
    )


def max_qty(product):
    """한 주문에 담을 수 있는 최대 수량: 5개와 재고 중 작은 값."""
    return max(0, min(MAX_PER_ORDER, product["stock"]))


def orderable_catalog():
    """지금 주문할 수 있는 상품(판매 중·사전 예약이고 재고 있음)의 화면용 정보."""
    marks = ",".join("?" * len(ON_SALE_STATUSES))
    rows = get_db().execute(
        f"SELECT * FROM products WHERE status IN ({marks}) AND stock > 0", ON_SALE_STATUSES
    ).fetchall()
    catalog = {}
    for r in rows:
        p = dict(r)
        catalog[p["code"]] = {
            "name": p["name"],
            "volume_ml": p["volume_ml"],
            "price": p["price"],
            "max_qty": max_qty(p),
            "image": image_url(p["image"]) or url_for("static", filename="no-image.svg"),
            "url": url_for("product_detail", code=p["code"]),
        }
    return catalog


@app.route("/cart")
def cart():
    """장바구니 자체는 브라우저(localStorage)에 있다.
    여기서는 지금 주문할 수 있는 상품의 가격·재고만 내려 주고, 나머지는 cart.js가 맞춘다.
    목록에 없는 상품(삭제·판매 중지·출시 예정·품절)은 장바구니에서 빠진다.
    """
    return render_template("cart.html", catalog=orderable_catalog(), nav="cart")


# ---------------------------------------------------------------- 주문·결제
PACKS = {"basic": "기본 포장", "gift": "선물 포장"}
PHONE_RE = re.compile(r"^0[0-9]{1,2}-?[0-9]{3,4}-?[0-9]{4}$")


def shipping_for(subtotal):
    return 0 if subtotal == 0 or subtotal >= FREE_SHIPPING_MIN else SHIPPING_FEE


def api_error(message, status=400, **extra):
    return {"error": message, **extra}, status


def api_login_required(view):
    @functools.wraps(view)
    def wrapped(*args, **kwargs):
        if g.user is None:
            return api_error("로그인이 필요합니다. 다시 로그인해 주세요.", 401)
        return view(*args, **kwargs)
    return wrapped


def price_cart(raw_items):
    """브라우저가 보낸 [{code, pack, qty}]로 서버가 상품표 가격을 다시 계산한다.
    브라우저가 보낸 금액·이름은 쓰지 않는다. (주문 줄, 상품 합계, 오류 문구)를 돌려준다."""
    if not isinstance(raw_items, list) or not raw_items:
        return None, 0, "장바구니가 비어 있습니다."
    if len(raw_items) > 50:
        return None, 0, "장바구니 줄이 너무 많습니다."

    merged = {}  # (code, pack) -> qty
    for it in raw_items:
        if not isinstance(it, dict):
            return None, 0, "장바구니 정보를 읽을 수 없습니다."
        code, pack, qty = it.get("code"), it.get("pack"), it.get("qty")
        if not isinstance(code, str) or pack not in PACKS or type(qty) is not int or qty < 1:
            return None, 0, "장바구니 정보를 읽을 수 없습니다. 장바구니를 다시 확인해 주세요."
        merged[(code, pack)] = merged.get((code, pack), 0) + qty

    per_product = {}
    for (code, _pack), qty in merged.items():
        per_product[code] = per_product.get(code, 0) + qty

    products = {}
    for code, qty in per_product.items():
        p = find_product(code)
        if p is None or p["status"] not in ON_SALE_STATUSES or p["stock"] <= 0:
            name = p["name"] if p else code
            return None, 0, f"‘{name}’은(는) 지금 주문할 수 없는 상품입니다. 장바구니에서 빼 주세요."
        if qty > MAX_PER_ORDER:
            return None, 0, f"‘{p['name']}’은(는) 한 주문에 {MAX_PER_ORDER}개까지 살 수 있습니다."
        if qty > p["stock"]:
            return None, 0, f"‘{p['name']}’은(는) {p['stock']}개까지 살 수 있습니다 (재고 부족)."
        products[code] = p

    lines = []
    for (code, pack), qty in merged.items():
        p = products[code]
        lines.append({"code": code, "name": p["name"], "pack": pack,
                      "price": p["price"], "qty": qty})
    subtotal = sum(l["price"] * l["qty"] for l in lines)
    return lines, subtotal, None


def new_order_no():
    """SSD- 뒤에 무작위 20자리(대문자·숫자). 토스 orderId 규칙(6~64자, 영문·숫자·-·_)에 맞는다."""
    return "SSD-" + secrets.token_hex(10).upper()


def order_name(lines):
    first = lines[0]["name"]
    return first if len(lines) == 1 else f"{first} 외 {len(lines) - 1}건"


def customer_key(user_id):
    """토스 customerKey: 회원마다 같고, 밖에서 추측하기 어려운 값."""
    digest = hmac.new(app.secret_key.encode(), f"customer:{user_id}".encode(), hashlib.sha256)
    return "M-" + digest.hexdigest()[:40]


def find_order(order_no):
    row = get_db().execute("SELECT * FROM orders WHERE order_no = ?", (order_no,)).fetchone()
    return dict(row) if row else None


def order_lines(order):
    try:
        lines = json.loads(order["items"])
    except (ValueError, TypeError):
        return []
    for l in lines:
        l["pack_label"] = PACKS.get(l.get("pack"), "")
        l["line_total"] = l.get("price", 0) * l.get("qty", 1)
    return lines


@app.route("/checkout")
@login_required
def checkout():
    return render_template(
        "checkout.html",
        catalog=orderable_catalog(),
        toss_client_key=TOSS_CLIENT_KEY,
        toss_problem=TOSS_KEY_PROBLEM,
        customer_key=customer_key(g.user["id"]),
        nav="cart",
    )


@app.route("/api/orders", methods=["POST"])
@api_login_required
def api_create_order():
    if TOSS_KEY_PROBLEM:
        return api_error(TOSS_KEY_PROBLEM, 503)
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return api_error("주문 정보를 읽을 수 없습니다.")

    recipient = {k: str(data.get(k, "")).strip() for k in ("recipient_name", "recipient_phone", "address")}
    errors = {}
    if not recipient["recipient_name"]:
        errors["recipient_name"] = "받는 사람 이름을 입력해 주세요."
    elif len(recipient["recipient_name"]) > 50:
        errors["recipient_name"] = "이름은 50자 이하로 입력해 주세요."
    if not recipient["recipient_phone"]:
        errors["recipient_phone"] = "연락처를 입력해 주세요."
    elif not PHONE_RE.match(recipient["recipient_phone"]):
        errors["recipient_phone"] = "연락처는 숫자로 입력해 주세요. 예: 010-1234-5678"
    if not recipient["address"]:
        errors["address"] = "배송지를 입력해 주세요."
    elif len(recipient["address"]) > 200:
        errors["address"] = "배송지는 200자 이하로 입력해 주세요."
    if errors:
        return api_error("입력한 내용을 확인해 주세요.", 400, fields=errors)

    lines, subtotal, problem = price_cart(data.get("items"))
    if problem:
        return api_error(problem, 409)
    shipping = shipping_for(subtotal)
    amount = subtotal + shipping

    db = get_db()
    for _ in range(5):  # 주문번호가 겹치는 일은 거의 없지만, 겹치면 새로 만든다
        order_no = new_order_no()
        try:
            with db:
                db.execute(
                    """INSERT INTO orders (order_no, user_id, items, amount, shipping_fee,
                                           recipient_name, recipient_phone, address, status)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, '결제 대기')""",
                    (order_no, g.user["id"], json.dumps(lines, ensure_ascii=False), amount, shipping,
                     recipient["recipient_name"], recipient["recipient_phone"], recipient["address"]),
                )
            break
        except sqlite3.IntegrityError:
            continue
    else:
        return api_error("주문번호를 만들지 못했습니다. 다시 시도해 주세요.", 500)

    return {
        "order_no": order_no,
        "order_name": order_name(lines),
        "amount": amount,
        "subtotal": subtotal,
        "shipping_fee": shipping,
    }, 201


def toss_confirm(payment_key, order_no, amount):
    """토스페이먼츠 결제 승인 API. (성공 여부, 응답 JSON)을 돌려준다."""
    auth = base64.b64encode(f"{TOSS_SECRET_KEY}:".encode()).decode()
    req = urllib.request.Request(
        TOSS_CONFIRM_URL,
        data=json.dumps({"paymentKey": payment_key, "orderId": order_no, "amount": amount}).encode(),
        headers={
            "Authorization": f"Basic {auth}",
            "Content-Type": "application/json",
            "Idempotency-Key": order_no,  # 같은 주문을 두 번 보내도 한 번만 승인된다
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return True, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            return False, json.loads(exc.read().decode("utf-8"))
        except ValueError:
            return False, {"message": f"결제 승인 서버 오류({exc.code})"}
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        app.logger.warning("토스 승인 요청 실패: %s", type(exc).__name__)
        return False, {"message": "결제 승인 서버에 연결하지 못했습니다. 잠시 뒤 다시 시도해 주세요."}


@app.route("/api/confirm", methods=["POST"])
@api_login_required
def api_confirm():
    if TOSS_KEY_PROBLEM:
        return api_error(TOSS_KEY_PROBLEM, 503)
    data = request.get_json(silent=True) or {}
    payment_key = data.get("paymentKey")
    order_no = data.get("orderId")
    amount = data.get("amount")
    if not isinstance(payment_key, str) or not payment_key or len(payment_key) > 200:
        return api_error("결제 정보를 읽을 수 없습니다.")
    if not isinstance(order_no, str) or not isinstance(amount, int) or isinstance(amount, bool):
        return api_error("결제 정보를 읽을 수 없습니다.")

    order = find_order(order_no)
    # 다른 회원의 주문은 있는지 없는지도 알려 주지 않는다
    if order is None or order["user_id"] != g.user["id"]:
        return api_error("주문을 찾을 수 없습니다.", 404)
    receipt = url_for("receipt", order_no=order_no)
    if order["status"] in PAID_STATUSES:
        return {"status": order["status"], "receipt_url": receipt}  # 다시 승인 요청하지 않는다
    if order["status"] != "결제 대기":
        return api_error(f"‘{order['status']}’ 상태의 주문은 결제할 수 없습니다.", 409)
    if amount != order["amount"]:
        return api_error("결제 금액이 주문 금액과 다릅니다. 결제를 승인하지 않았습니다.", 409)

    # 승인 전에 재고를 다시 본다(그 사이 다른 주문으로 줄었을 수 있음)
    for line in json.loads(order["items"]):
        p = find_product(line["code"])
        if p is None or p["status"] not in ON_SALE_STATUSES or p["stock"] < line["qty"]:
            return api_error(f"‘{line['name']}’의 재고가 부족하거나 판매가 끝나 결제를 승인하지 않았습니다. "
                             "주문은 결제 대기로 남습니다.", 409)

    ok, result = toss_confirm(payment_key, order_no, amount)
    if not ok:
        return api_error(result.get("message", "결제를 승인하지 못했습니다."), 402,
                         code=result.get("code", ""))
    if (result.get("status") != "DONE" or result.get("orderId") != order_no
            or result.get("totalAmount") != order["amount"]):
        app.logger.error("토스 승인 응답이 주문과 맞지 않습니다: %s", order_no)
        return api_error("결제 승인 결과가 주문과 맞지 않습니다. 관리자에게 문의해 주세요.", 502)

    db = get_db()
    with db:
        cur = db.execute(
            """UPDATE orders SET status = '결제 완료', payment_key = ?,
                                 paid_at = datetime('now', 'localtime')
               WHERE id = ? AND status = '결제 대기'""",
            (result.get("paymentKey", payment_key), order["id"]),
        )
        if cur.rowcount == 1:  # 동시에 두 번 들어와도 재고는 한 번만 줄인다
            for line in json.loads(order["items"]):
                db.execute(
                    """UPDATE products SET stock = MAX(stock - ?, 0),
                                           updated_at = datetime('now', 'localtime')
                       WHERE code = ?""",
                    (line["qty"], line["code"]),
                )
    return {"status": "결제 완료", "receipt_url": receipt}


@app.route("/payments/success")
@login_required
def payment_success():
    """토스 결제창이 돌려보내는 곳. 화면의 스크립트가 /api/confirm으로 승인을 요청한다."""
    return render_template(
        "payment_success.html",
        payment_key=request.args.get("paymentKey", ""),
        order_no=request.args.get("orderId", ""),
        amount=request.args.get("amount", ""),
        nav="cart",
    )


@app.route("/payments/fail")
def payment_fail():
    order_no = request.args.get("orderId", "")
    return render_template(
        "payment_fail.html",
        code=request.args.get("code", ""),
        message=request.args.get("message", ""),
        order_no=order_no if re.match(r"^SSD-[0-9A-F]{20}$", order_no) else "",
        nav="cart",
    )


@app.route("/receipt/<order_no>")
@login_required
def receipt(order_no):
    order = find_order(order_no)
    # 주문한 회원과 관리자만. 다른 사람에게는 주문이 없는 것처럼 404.
    if order is None or (order["user_id"] != g.user["id"] and not g.user["is_admin"]):
        abort(404)
    lines = order_lines(order)
    subtotal = sum(l["line_total"] for l in lines)
    return render_template("receipt.html", order=order, lines=lines, subtotal=subtotal,
                           is_paid=order["status"] in PAID_STATUSES, nav="mypage")


@app.route("/images/<path:filename>")
def images(filename):
    """원본 images 폴더를 옮기지 않고 그대로 제공한다."""
    if not (IMAGES_DIR / filename).is_file():
        abort(404)
    return send_from_directory(IMAGES_DIR, filename)


@app.route("/uploads/<path:filename>")
def uploaded_file(filename):
    if not (UPLOAD_DIR / filename).is_file():
        abort(404)
    return send_from_directory(UPLOAD_DIR, filename)


# ---------------------------------------------------------------- 폼 검사
TEXT_FIELDS = {
    # 칸 이름: (화면 이름, 필수 여부, 최대 글자 수)
    "brand": ("브랜드", True, 50),
    "name": ("상품명", True, 100),
    "launch_plan": ("출시 계획", False, 100),
    "ingredients": ("공개 성분", False, 1000),
    "test_status": ("시험 상태", False, 300),
    "how_to_use": ("사용 방법", False, 500),
}
NUMBER_FIELDS = {
    # 칸 이름: (화면 이름, 최솟값)
    "volume_ml": ("용량", 1),
    "price": ("판매가", 0),
    "stock": ("재고", 0),
}
FORM_FIELDS = ["code", "status", *TEXT_FIELDS, *NUMBER_FIELDS]


def sniff_image(data):
    """파일 앞부분(시그니처)으로 실제 형식을 확인한다."""
    if data[:3] == b"\xff\xd8\xff":
        return "jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


def check_image(file):
    """(오류 문구, 사진 바이트, 사진 형식)을 돌려준다. 사진을 안 골랐으면 모두 None."""
    if file is None or not file.filename:
        return None, None, None
    ext = Path(file.filename).suffix.lower()
    if ext not in ALLOWED_EXT:
        return "JPG·PNG·WEBP 파일만 올릴 수 있습니다.", None, None
    data = file.read(MAX_IMAGE_BYTES + 1)
    if not data:
        return "빈 파일입니다. 사진 파일을 다시 골라 주세요.", None, None
    if len(data) > MAX_IMAGE_BYTES:
        return "사진은 3MB 이하만 올릴 수 있습니다.", None, None
    kind = sniff_image(data)
    if kind is None or kind != ALLOWED_EXT[ext]:
        return "파일 내용이 확장자와 맞지 않습니다. 실제 JPG·PNG·WEBP 사진인지 확인해 주세요.", None, None
    return None, data, kind


def read_product_form(existing_code=None):
    """폼 값을 읽고 검사한다. (폼 값, 칸별 오류, 사진 바이트, 사진 형식)을 돌려준다."""
    form = {k: request.form.get(k, "").strip() for k in FORM_FIELDS}
    errors = {}

    if existing_code is None:
        code = form["code"]
        if not code:
            errors["code"] = "상품코드를 입력해 주세요."
        elif len(code) > 40 or not CODE_RE.match(code):
            errors["code"] = "영문 대문자·숫자·하이픈만 쓸 수 있습니다. 예: SSALDAM-TONER-150"
        elif find_product(code):
            errors["code"] = "이미 있는 상품코드입니다. 다른 코드를 입력해 주세요."
    else:
        form["code"] = existing_code  # 수정할 때 상품코드는 바꾸지 않는다

    for field, (label, required, max_len) in TEXT_FIELDS.items():
        value = form[field]
        if required and not value:
            errors[field] = f"{label}을(를) 입력해 주세요."
        elif len(value) > max_len:
            errors[field] = f"{label}은(는) {max_len}자 이하로 입력해 주세요."

    for field, (label, minimum) in NUMBER_FIELDS.items():
        value = form[field]
        if not value:
            errors[field] = f"{label}을(를) 입력해 주세요."
        elif not DIGITS_RE.match(value):
            errors[field] = "숫자만 입력해 주세요. 쉼표·단위·소수점은 쓸 수 없습니다."
        elif len(value) > 9:
            errors[field] = "너무 큰 숫자입니다."
        elif int(value) < minimum:
            errors[field] = f"{minimum} 이상으로 입력해 주세요."

    if form["status"] not in STATUSES:
        errors["status"] = "판매 상태를 골라 주세요."

    image_error, image_data, image_kind = check_image(request.files.get("image"))
    if image_error:
        errors["image"] = image_error
    return form, errors, image_data, image_kind


def save_upload(data, kind):
    """서버가 새 파일 이름을 정해 저장하고, DB에 넣을 경로를 돌려준다."""
    filename = uuid.uuid4().hex + SAVE_EXT[kind]
    (UPLOAD_DIR / filename).write_bytes(data)
    return f"uploads/{filename}"


def delete_upload(image):
    """관리 화면에서 올린 사진(uploads/)만 지운다. 원본 images/ 사진은 건드리지 않는다."""
    if not image.startswith("uploads/"):
        return
    target = (UPLOAD_DIR / image[len("uploads/"):]).resolve()
    if target.parent == UPLOAD_DIR.resolve() and target.is_file():
        try:
            target.unlink()
        except OSError as exc:  # 예: Windows에서 다른 요청이 파일을 열고 있을 때
            app.logger.warning("사진 파일을 지우지 못했습니다: %s (%s)", target.name, exc)


# ---------------------------------------------------------------- 관리자 화면
# 권한 검사는 위의 require_admin()이 /admin 주소 전체에 한 번에 건다.
@app.route("/admin")
def admin_home():
    db = get_db()
    marks = ",".join("?" * len(PAID_STATUSES))
    paid = db.execute(
        f"SELECT COUNT(*), COALESCE(SUM(amount), 0) FROM orders WHERE status IN ({marks})",
        PAID_STATUSES,
    ).fetchone()
    sale_marks = ",".join("?" * len(ON_SALE_STATUSES))
    low_stock = db.execute(
        f"""SELECT code, name, stock, status FROM products
            WHERE stock <= ? AND status IN ({sale_marks})
            ORDER BY stock, code""",
        (LOW_STOCK, *ON_SALE_STATUSES),
    ).fetchall()
    stats = {
        "products": db.execute("SELECT COUNT(*) FROM products").fetchone()[0],
        "members": db.execute("SELECT COUNT(*) FROM users").fetchone()[0],
        "paid_orders": paid[0],
        "paid_amount": paid[1],
    }
    return render_template("admin/home.html", stats=stats, low_stock=[dict(r) for r in low_stock],
                           low_stock_limit=LOW_STOCK, nav="admin", tab="home")


@app.route("/admin/members")
def admin_members():
    # 비밀번호 해시는 꺼내지 않는다
    rows = get_db().execute(
        "SELECT id, name, email, is_admin, created_at FROM users ORDER BY id"
    ).fetchall()
    return render_template("admin/members.html", members=[dict(r) for r in rows],
                           nav="admin", tab="members")


def order_items_text(items_json):
    """'토너 × 2, 크림 × 1' 처럼 한 줄로 보여 준다."""
    try:
        items = json.loads(items_json)
        return ", ".join(
            f"{i['name']}{' (' + PACKS[i['pack']] + ')' if i.get('pack') in PACKS else ''} × {i.get('qty', 1)}"
            for i in items
        )
    except (ValueError, TypeError, KeyError):
        return "(상품 정보를 읽을 수 없음)"


@app.route("/admin/orders")
def admin_orders():
    db = get_db()
    rows = db.execute(
        """SELECT o.*, u.name AS member_name, u.email AS member_email
           FROM orders o LEFT JOIN users u ON u.id = o.user_id
           ORDER BY o.created_at DESC, o.id DESC"""
    ).fetchall()
    orders = []
    for r in rows:
        order = dict(r)
        order["items_text"] = order_items_text(order["items"])
        order["can_ship"] = order["status"] in PAID_STATUSES
        orders.append(order)
    marks = ",".join("?" * len(PAID_STATUSES))
    paid_total = db.execute(
        f"SELECT COALESCE(SUM(amount), 0) FROM orders WHERE status IN ({marks})", PAID_STATUSES
    ).fetchone()[0]
    return render_template("admin/orders.html", orders=orders, paid_total=paid_total,
                           shipping_statuses=SHIPPING_STATUSES, nav="admin", tab="orders")


@app.route("/admin/orders/<int:order_id>/status", methods=["POST"])
def admin_order_status(order_id):
    db = get_db()
    order = db.execute("SELECT order_no, status FROM orders WHERE id = ?", (order_id,)).fetchone()
    if order is None:
        abort(404)
    new_status = request.form.get("status", "")
    if order["status"] not in PAID_STATUSES:
        flash(f"주문 {order['order_no']}은(는) ‘{order['status']}’ 상태라 배송 상태로 바꿀 수 없습니다")
    elif new_status not in SHIPPING_STATUSES:
        flash("배송 준비 또는 배송 완료 중에서 골라 주세요")
    elif new_status == order["status"]:
        flash(f"주문 {order['order_no']}은(는) 이미 ‘{new_status}’ 상태입니다")
    else:
        with db:
            db.execute("UPDATE orders SET status = ? WHERE id = ?", (new_status, order_id))
        flash(f"주문 {order['order_no']}을(를) ‘{new_status}’(으)로 바꿨습니다")
    return redirect(url_for("admin_orders"))


@app.route("/admin/products")
def admin_products():
    rows = get_db().execute("SELECT * FROM products ORDER BY created_at, code").fetchall()
    return render_template("admin/products.html", products=[dict(r) for r in rows], nav="admin", tab="products")


@app.route("/admin/products/new", methods=["GET", "POST"])
def admin_product_new():
    if request.method == "GET":
        form = {k: "" for k in FORM_FIELDS}
        form["status"] = STATUSES[0]
        return render_template("admin/form.html", form=form, errors={}, is_new=True,
                               statuses=STATUSES, nav="admin", tab="products")

    form, errors, image_data, image_kind = read_product_form()
    if errors:
        return render_template("admin/form.html", form=form, errors=errors, is_new=True,
                               statuses=STATUSES, nav="admin", tab="products"), 400

    image = save_upload(image_data, image_kind) if image_data else ""
    db = get_db()
    try:
        with db:
            db.execute(
                """INSERT INTO products
                   (code, brand, name, volume_ml, price, stock, status,
                    launch_plan, ingredients, test_status, how_to_use, image)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (form["code"], form["brand"], form["name"], int(form["volume_ml"]),
                 int(form["price"]), int(form["stock"]), form["status"], form["launch_plan"],
                 form["ingredients"], form["test_status"], form["how_to_use"], image),
            )
    except sqlite3.IntegrityError:
        delete_upload(image)
        errors["code"] = "이미 있는 상품코드입니다. 다른 코드를 입력해 주세요."
        return render_template("admin/form.html", form=form, errors=errors, is_new=True,
                               statuses=STATUSES, nav="admin", tab="products"), 400

    flash(f"‘{form['name']}’ 상품을 등록했습니다")
    return redirect(url_for("admin_products"))


@app.route("/admin/products/<code>/edit", methods=["GET", "POST"])
def admin_product_edit(code):
    product = find_product(code)
    if product is None:
        abort(404)

    if request.method == "GET":
        form = {k: str(product[k]) for k in FORM_FIELDS}
        return render_template("admin/form.html", form=form, errors={}, is_new=False,
                               product=product, statuses=STATUSES, nav="admin", tab="products")

    form, errors, image_data, image_kind = read_product_form(existing_code=code)
    if errors:
        return render_template("admin/form.html", form=form, errors=errors, is_new=False,
                               product=product, statuses=STATUSES, nav="admin", tab="products"), 400

    old_image = product["image"]
    image = save_upload(image_data, image_kind) if image_data else old_image
    db = get_db()
    with db:
        db.execute(
            """UPDATE products SET
                 brand = ?, name = ?, volume_ml = ?, price = ?, stock = ?, status = ?,
                 launch_plan = ?, ingredients = ?, test_status = ?, how_to_use = ?, image = ?,
                 updated_at = datetime('now', 'localtime')
               WHERE code = ?""",
            (form["brand"], form["name"], int(form["volume_ml"]), int(form["price"]),
             int(form["stock"]), form["status"], form["launch_plan"], form["ingredients"],
             form["test_status"], form["how_to_use"], image, code),
        )
    if image != old_image:
        delete_upload(old_image)  # 새 사진으로 바꿨으면 예전에 올린 사진은 지운다

    flash(f"‘{form['name']}’ 상품을 고쳤습니다")
    return redirect(url_for("admin_products"))


@app.route("/admin/products/<code>/delete", methods=["POST"])
def admin_product_delete(code):
    product = find_product(code)
    if product is None:
        abort(404)
    db = get_db()
    with db:
        db.execute("DELETE FROM products WHERE code = ?", (code,))
    delete_upload(product["image"])
    flash(f"‘{product['name']}’ 상품을 삭제했습니다")
    return redirect(url_for("admin_products"))


# ---------------------------------------------------------------- 오류 화면
@app.errorhandler(404)
def not_found(_error):
    return render_template("404.html"), 404


@app.errorhandler(400)
def bad_request(_error):
    if request.path.startswith("/api/"):
        return {"error": "보안 확인값이 맞지 않습니다. 페이지를 새로고침한 뒤 다시 시도해 주세요."}, 400
    return render_template(
        "error.html",
        title="요청을 처리할 수 없습니다",
        message="보안 확인값(CSRF 토큰)이 없거나 맞지 않습니다. 페이지를 새로고침한 뒤 다시 시도해 주세요.",
    ), 400


@app.errorhandler(403)
def forbidden(_error):
    return render_template(
        "error.html",
        title="관리자만 볼 수 있습니다",
        message="이 화면은 관리자 계정으로 로그인해야 열 수 있습니다.",
    ), 403


@app.errorhandler(413)
def too_large(_error):
    return render_template(
        "error.html",
        title="파일이 너무 큽니다",
        message="상품 사진은 3MB 이하만 올릴 수 있습니다. 더 작은 사진으로 다시 시도해 주세요.",
    ), 413


# ---------------------------------------------------------------- 터미널 명령
@app.cli.command("make-admin")
@click.argument("email")
def make_admin_command(email):
    """가입한 회원을 관리자로 바꾼다.  예: flask --app app make-admin name@example.com"""
    email = email.strip().lower()
    conn = connect()
    try:
        with conn:
            row = conn.execute("SELECT id, name, is_admin FROM users WHERE email = ?",
                               (email,)).fetchone()
            if row is None:
                raise click.ClickException(
                    f"{email} 로 가입한 회원이 없습니다. 먼저 /signup 에서 가입해 주세요.")
            if row["is_admin"]:
                click.echo(f"{row['name']}({email})님은 이미 관리자입니다.")
                return
            conn.execute("UPDATE users SET is_admin = 1 WHERE id = ?", (row["id"],))
    finally:
        conn.close()
    click.echo(f"{row['name']}({email})님을 관리자로 바꿨습니다.")


init_db()

if __name__ == "__main__":
    app.run(debug=True)
