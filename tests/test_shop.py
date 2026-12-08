"""쌀담 쇼핑몰 자동 테스트.

실행:  python -m pytest tests -v

- 데이터베이스·업로드 폴더는 테스트마다 임시 폴더(tmp_path)를 쓴다. 실제 shop.sqlite3는 건드리지 않는다.
- 토스페이먼츠에는 연결하지 않는다. 승인 함수(app.toss_confirm)만 가짜로 바꾼다.
- 키도 .env 값 대신 가짜 테스트 키를 쓴다.
"""
import os
import re
import sys
import tempfile
from pathlib import Path

import pytest

# app을 불러오기 전에 환경변수를 정해 둔다(불러오는 순간 DB를 만들기 때문).
# .env 읽기는 이미 있는 환경변수를 덮어쓰지 않으므로 아래 값이 우선한다.
_IMPORT_DIR = Path(tempfile.mkdtemp(prefix="ssaldam-import-"))
os.environ["SSALDAM_DB"] = str(_IMPORT_DIR / "import.sqlite3")
os.environ["SSALDAM_UPLOAD_DIR"] = str(_IMPORT_DIR / "uploads")
os.environ.setdefault("SECRET_KEY", "pytest-secret-key")
os.environ["TOSS_CLIENT_KEY"] = "test_ck_pytest_dummy"
os.environ["TOSS_SECRET_KEY"] = "test_sk_pytest_dummy"

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import app as shop  # noqa: E402

CREAM = "SSALDAM-CREAM-50"  # products.csv: 32,000원, 사전 예약, 재고 30
PASSWORD = "testpass123"
ADDRESS = {"recipient_name": "홍길동", "recipient_phone": "010-1234-5678", "address": "서울시 테스트로 1"}


# ---------------------------------------------------------------- 준비
@pytest.fixture(autouse=True)
def fresh_app(tmp_path, monkeypatch):
    """테스트마다 새 임시 DB(CSV 상품으로 채움)와 테스트 키."""
    monkeypatch.setattr(shop, "DB_PATH", tmp_path / "shop.sqlite3")
    monkeypatch.setattr(shop, "UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setattr(shop, "TOSS_CLIENT_KEY", "test_ck_pytest_dummy")
    monkeypatch.setattr(shop, "TOSS_SECRET_KEY", "test_sk_pytest_dummy")
    monkeypatch.setattr(shop, "TOSS_KEY_PROBLEM", None)
    shop.app.config["TESTING"] = True
    shop.init_db()
    yield


@pytest.fixture
def toss_calls(monkeypatch):
    """승인 함수만 가짜로: 호출을 기록하고, 받은 값 그대로 승인(DONE)됐다고 답한다."""
    calls = []

    def fake_confirm(payment_key, order_no, amount):
        calls.append({"paymentKey": payment_key, "orderId": order_no, "amount": amount})
        return True, {"status": "DONE", "paymentKey": payment_key, "orderId": order_no,
                      "totalAmount": amount}

    monkeypatch.setattr(shop, "toss_confirm", fake_confirm)
    return calls


def db():
    conn = shop.connect()
    return conn


def product_row(code):
    conn = db()
    try:
        row = conn.execute("SELECT * FROM products WHERE code = ?", (code,)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def set_product(code, **values):
    conn = db()
    with conn:
        for k, v in values.items():
            conn.execute(f"UPDATE products SET {k} = ? WHERE code = ?", (v, code))
    conn.close()


def stock_of(code):
    conn = db()
    try:
        return conn.execute("SELECT stock FROM products WHERE code = ?", (code,)).fetchone()[0]
    finally:
        conn.close()


def csrf(client):
    """세션의 위조 방지값. 없으면(로그인 직후 세션이 새로 시작된 경우 등) 화면이 하듯 하나 만든다."""
    with client.session_transaction() as s:
        if "csrf_token" not in s:
            s["csrf_token"] = shop.secrets.token_urlsafe(32)
        return s["csrf_token"]


def signup(client, email, name="테스트회원", password=PASSWORD):
    return client.post("/signup", data={
        "csrf_token": csrf(client), "name": name, "email": email,
        "password": password, "password_confirm": password,
    })


def member(email):
    c = shop.app.test_client()
    signup(c, email)
    return c


def admin(email="admin@example.com"):
    c = member(email)
    result = shop.app.test_cli_runner().invoke(args=["make-admin", email])
    assert result.exit_code == 0, result.output
    return c


def post_json(client, url, data, with_token=True):
    headers = {"X-CSRF-Token": csrf(client)} if with_token else {}
    return client.post(url, json=data, headers=headers)


def create_order(client, qty, pack="basic", code=CREAM, **extra):
    items = qty if isinstance(qty, list) else [{"code": code, "pack": pack, "qty": qty}]
    return post_json(client, "/api/orders", {"items": items, **ADDRESS, **extra})


def confirm(client, order_no, amount, payment_key="pay_test_key"):
    return post_json(client, "/api/confirm",
                     {"paymentKey": payment_key, "orderId": order_no, "amount": amount})


def order_status(order_no):
    conn = db()
    try:
        return conn.execute("SELECT status FROM orders WHERE order_no = ?", (order_no,)).fetchone()[0]
    finally:
        conn.close()


# ---------------------------------------------------------------- 회원
def test_signup_login_logout():
    c = shop.app.test_client()
    r = signup(c, "user@example.com", name="쌀담")
    assert r.status_code == 302
    assert "user@example.com" in c.get("/mypage").get_data(as_text=True)

    r = c.post("/logout", data={"csrf_token": csrf(c)})
    assert r.status_code == 302
    assert c.get("/mypage").status_code == 302  # 로그아웃하면 마이페이지는 로그인 화면으로

    r = c.post("/login", data={"csrf_token": csrf(c), "email": "user@example.com", "password": "wrong-pass"})
    assert r.status_code == 400
    assert "이메일 또는 비밀번호가 맞지 않습니다" in r.get_data(as_text=True)

    r = c.post("/login", data={"csrf_token": csrf(c), "email": "USER@example.com", "password": PASSWORD})
    assert r.status_code == 302
    assert c.get("/mypage").status_code == 200


def test_duplicate_signup_rejected():
    member("dup@example.com")
    c = shop.app.test_client()
    r = signup(c, "dup@example.com")
    assert r.status_code == 400
    assert "이미 가입된 이메일" in r.get_data(as_text=True)


# ---------------------------------------------------------------- CSRF
def test_requests_without_csrf_token_are_rejected():
    c = member("csrf@example.com")
    assert c.post("/logout").status_code == 400
    assert c.get("/mypage").status_code == 200  # 거부됐으니 아직 로그인 상태

    anon = shop.app.test_client()
    r = anon.post("/signup", data={"name": "a", "email": "a@example.com",
                                   "password": PASSWORD, "password_confirm": PASSWORD})
    assert r.status_code == 400

    r = post_json(c, "/api/orders", {"items": [{"code": CREAM, "pack": "basic", "qty": 1}], **ADDRESS},
                  with_token=False)
    assert r.status_code == 400
    assert "error" in r.get_json()

    r = post_json(c, "/api/confirm", {"paymentKey": "x", "orderId": "SSD-X", "amount": 1}, with_token=False)
    assert r.status_code == 400


# ---------------------------------------------------------------- 관리자 권한
@pytest.mark.parametrize("path", ["/admin", "/admin/products", "/admin/orders", "/admin/members",
                                  "/admin/products/new"])
def test_member_is_blocked_from_admin(path):
    assert shop.app.test_client().get(path).status_code == 302  # 비로그인: 로그인 화면으로
    assert member("plain@example.com").get(path).status_code == 403


def test_member_cannot_post_to_admin():
    c = member("plain2@example.com")
    r = c.post(f"/admin/products/{CREAM}/delete", data={"csrf_token": csrf(c)})
    assert r.status_code == 403
    assert stock_of(CREAM) == 30  # 상품이 그대로 있다


# ---------------------------------------------------------------- 관리자 상품 관리
def product_form(c, **overrides):
    data = {
        "csrf_token": csrf(c), "code": "SSALDAM-MIST-100", "status": "판매 중",
        "brand": "쌀담", "name": "쌀뜨물 미스트", "launch_plan": "", "ingredients": "정제수",
        "test_status": "", "how_to_use": "", "volume_ml": "100", "price": "18000", "stock": "10",
    }
    data.update(overrides)
    return data


def test_admin_creates_edits_deletes_product():
    c = admin()

    r = c.post("/admin/products/new", data=product_form(c), content_type="multipart/form-data")
    assert r.status_code == 302
    p = product_row("SSALDAM-MIST-100")
    assert p["name"] == "쌀뜨물 미스트" and p["price"] == 18000 and p["stock"] == 10
    assert "쌀뜨물 미스트" in c.get("/products").get_data(as_text=True)

    r = c.post("/admin/products/SSALDAM-MIST-100/edit",
               data=product_form(c, name="쌀뜨물 미스트 리뉴얼", price="19000", stock="7"),
               content_type="multipart/form-data")
    assert r.status_code == 302
    p = product_row("SSALDAM-MIST-100")
    assert (p["name"], p["price"], p["stock"]) == ("쌀뜨물 미스트 리뉴얼", 19000, 7)

    r = c.post("/admin/products/SSALDAM-MIST-100/delete", data={"csrf_token": csrf(c)})
    assert r.status_code == 302
    assert product_row("SSALDAM-MIST-100") is None
    assert c.get("/products/SSALDAM-MIST-100").status_code == 404


def test_admin_product_form_validates():
    c = admin()
    r = c.post("/admin/products/new", data=product_form(c, code="bad code", price="1,000"),
               content_type="multipart/form-data")
    assert r.status_code == 400
    html = r.get_data(as_text=True)
    assert "영문 대문자·숫자·하이픈만" in html and "숫자만 입력해 주세요" in html


# ---------------------------------------------------------------- 주문 금액·거부
@pytest.mark.parametrize("qty, amount", [(1, 35000), (2, 64000), (5, 160000)])
def test_order_amounts(qty, amount):
    c = member("buyer@example.com")
    r = create_order(c, qty)
    assert r.status_code == 201
    body = r.get_json()
    assert body["amount"] == amount
    assert re.fullmatch(r"SSD-[0-9A-F]{20}", body["order_no"])
    assert order_status(body["order_no"]) == "결제 대기"


def test_order_of_six_is_rejected():
    c = member("buyer@example.com")
    r = create_order(c, 6)
    assert r.status_code == 409
    assert "5개까지" in r.get_json()["error"]
    # 포장을 나눠 3+3개로 보내도 상품별 합계로 막는다
    r = create_order(c, [{"code": CREAM, "pack": "basic", "qty": 3}, {"code": CREAM, "pack": "gift", "qty": 3}])
    assert r.status_code == 409


def test_browser_amount_is_ignored():
    c = member("buyer@example.com")
    r = create_order(c, 1, amount=100, price=1, shipping_fee=0)
    assert r.get_json()["amount"] == 35000


def test_upcoming_product_order_rejected():
    set_product(CREAM, status="출시 예정")
    c = member("buyer@example.com")
    r = create_order(c, 1)
    assert r.status_code == 409
    assert "주문할 수 없는 상품" in r.get_json()["error"]
    assert "아직 주문할 수 없습니다" in c.get(f"/products/{CREAM}").get_data(as_text=True)


def test_over_stock_order_rejected():
    set_product(CREAM, stock=2)
    r = create_order(member("buyer@example.com"), 3)
    assert r.status_code == 409
    assert "2개까지" in r.get_json()["error"]


def test_order_requires_login():
    r = shop.app.test_client().post("/api/orders", json={})
    assert r.status_code in (400, 401)  # 토큰이 없으면 400, 있으면 401
    c = shop.app.test_client()
    r = post_json(c, "/api/orders", {"items": [{"code": CREAM, "pack": "basic", "qty": 1}], **ADDRESS})
    assert r.status_code == 401


# ---------------------------------------------------------------- 결제 승인
def test_forged_amount_is_not_confirmed(toss_calls):
    c = member("buyer@example.com")
    order = create_order(c, 1).get_json()  # 35,000원
    r = confirm(c, order["order_no"], 32000)
    assert r.status_code == 409
    assert toss_calls == []  # 토스에 승인 요청을 보내지 않았다
    assert order_status(order["order_no"]) == "결제 대기"
    assert stock_of(CREAM) == 30


def test_double_confirm_calls_toss_once(toss_calls):
    c = member("buyer@example.com")
    order = create_order(c, 1).get_json()
    first = confirm(c, order["order_no"], 35000)
    second = confirm(c, order["order_no"], 35000)
    assert first.status_code == 200 and second.status_code == 200
    assert second.get_json()["receipt_url"] == f"/receipt/{order['order_no']}"
    assert len(toss_calls) == 1
    assert toss_calls[0] == {"paymentKey": "pay_test_key", "orderId": order["order_no"], "amount": 35000}
    assert stock_of(CREAM) == 29  # 재고도 한 번만 줄었다


def test_payment_reduces_stock_30_to_28(toss_calls):
    assert stock_of(CREAM) == 30
    c = member("buyer@example.com")
    order = create_order(c, 2).get_json()
    assert stock_of(CREAM) == 30  # 결제 대기만으로는 줄지 않는다
    r = confirm(c, order["order_no"], 64000)
    assert r.status_code == 200
    assert order_status(order["order_no"]) == "결제 완료"
    assert stock_of(CREAM) == 28


def test_idempotency_key_is_order_number(monkeypatch):
    """승인 함수 안의 HTTP 요청 머리글 확인(네트워크 대신 가짜 urlopen)."""
    import io
    import json
    seen = {}

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=None):
        seen["headers"] = dict(req.header_items())
        seen["url"] = req.full_url
        return Resp(json.dumps({"status": "DONE"}).encode())

    monkeypatch.setattr(shop.urllib.request, "urlopen", fake_urlopen)
    ok, _ = shop.toss_confirm("pk", "SSD-ABC", 35000)
    assert ok
    assert seen["url"] == shop.TOSS_CONFIRM_URL
    assert seen["headers"]["Idempotency-key"] == "SSD-ABC"
    assert seen["headers"]["Authorization"].startswith("Basic ")


# ---------------------------------------------------------------- 관리자 결제 내역·주문 내역 권한
def row_of(html, order_no):
    """관리자 결제 내역 표에서 그 주문번호가 있는 줄(<tr>…</tr>)만 잘라 낸다."""
    m = re.search(r"<tr>(?:(?!</tr>).)*" + re.escape(order_no) + r".*?</tr>", html, re.S)
    assert m, f"{order_no} 줄이 없습니다"
    return m.group(0)


def test_admin_orders_show_paid_and_pending(toss_calls):
    c = member("buyer@example.com")
    paid = create_order(c, 1).get_json()["order_no"]
    pending = create_order(c, 2).get_json()["order_no"]
    confirm(c, paid, 35000)

    html = admin().get("/admin/orders").get_data(as_text=True)
    paid_row, pending_row = row_of(html, paid), row_of(html, pending)
    assert "결제 완료" in paid_row and "결제 대기" not in paid_row
    assert "결제 대기" in pending_row and "결제 완료" not in pending_row
    assert f'href="/receipt/{paid}"' in paid_row
    assert "35,000원" in html  # 결제 완료 합계에는 결제 완료 주문만


def test_other_member_cannot_see_or_pay_order(toss_calls):
    owner = member("owner@example.com")
    order_no = create_order(owner, 1).get_json()["order_no"]
    other = member("other@example.com")

    assert owner.get(f"/receipt/{order_no}").status_code == 200
    assert other.get(f"/receipt/{order_no}").status_code == 404
    assert shop.app.test_client().get(f"/receipt/{order_no}").status_code == 302
    assert admin().get(f"/receipt/{order_no}").status_code == 200

    r = confirm(other, order_no, 35000)
    assert r.status_code == 404
    assert toss_calls == []
    assert order_no not in other.get("/mypage").get_data(as_text=True)
    assert order_no in owner.get("/mypage").get_data(as_text=True)


# ---------------------------------------------------------------- 결제 키 검사
def test_missing_or_live_keys_block_payment(monkeypatch):
    monkeypatch.setenv("TOSS_CLIENT_KEY", "")
    assert shop.load_toss_keys()[2] == shop.TOSS_KEY_MISSING
    monkeypatch.setenv("TOSS_CLIENT_KEY", "live_ck_x")
    monkeypatch.setenv("TOSS_SECRET_KEY", "live_sk_x")
    assert shop.load_toss_keys()[0] is None

    monkeypatch.setattr(shop, "TOSS_KEY_PROBLEM", shop.TOSS_KEY_MISSING)
    c = member("buyer@example.com")
    html = c.get("/checkout").get_data(as_text=True)
    assert "테스트 결제 키를 .env에 넣은 뒤 서버를 다시 시작하세요" in html
    assert create_order(c, 1).status_code == 503


# ---------------------------------------------------------------- 검색·AI 수집(SEO·GEO)
SITE = "https://shop.test"


@pytest.fixture
def indexing(monkeypatch):
    """ALLOW_INDEX=1, SITE_URL=https://shop.test 인 상태."""
    monkeypatch.setitem(shop.app.config, "ALLOW_INDEX", True)
    monkeypatch.setitem(shop.app.config, "SITE_URL", SITE)


def meta(html, name, attr="name"):
    m = re.search(rf'<meta {attr}="{re.escape(name)}" content="([^"]*)"', html)
    return m.group(1) if m else None


def jsonld(html):
    import json
    m = re.search(r'<script type="application/ld\+json">(.*?)</script>', html, re.S)
    return json.loads(m.group(1)) if m else None


def test_allow_index_off_blocks_everything(monkeypatch):
    monkeypatch.setitem(shop.app.config, "ALLOW_INDEX", False)
    c = shop.app.test_client()
    r = c.get("/robots.txt")
    assert r.status_code == 200 and "Disallow: /\n" in r.get_data(as_text=True)
    for url in ["/", "/products", f"/products/{CREAM}", "/login", "/cart"]:
        r = c.get(url)
        assert meta(r.get_data(as_text=True), "robots") == "noindex,nofollow", url
        assert r.headers["X-Robots-Tag"] == "noindex, nofollow", url


def test_allow_index_on_robots_and_sitemap(indexing):
    c = shop.app.test_client()
    robots = c.get("/robots.txt").get_data(as_text=True)
    for path in ["/admin", "/mypage", "/cart", "/checkout", "/receipt/"]:
        assert f"Disallow: {path}\n" in robots
    assert "Disallow: /\n" not in robots
    assert f"Sitemap: {SITE}/sitemap.xml" in robots

    sm = c.get("/sitemap.xml")
    assert sm.mimetype == "application/xml"
    xml = sm.get_data(as_text=True)
    assert f"<loc>{SITE}/</loc>" in xml and f"<loc>{SITE}/products/{CREAM}</loc>" in xml
    assert "/cart" not in xml and "/admin" not in xml

    set_product(CREAM, status="판매 중지")
    assert CREAM not in c.get("/sitemap.xml").get_data(as_text=True)


def test_public_pages_indexable_private_pages_not(indexing):
    c = admin()
    for url in ["/", "/products", f"/products/{CREAM}"]:
        r = c.get(url)
        html = r.get_data(as_text=True)
        assert meta(html, "robots") == "index,follow", url
        assert f'<link rel="canonical" href="{SITE}{url}">' in html, url
        assert "X-Robots-Tag" not in r.headers
    guest = shop.app.test_client()
    pages = [(c, u) for u in ["/cart", "/checkout", "/mypage", "/admin", "/admin/products"]]
    pages += [(guest, "/login"), (guest, "/signup")]
    for client, url in pages:
        html = client.get(url).get_data(as_text=True)
        assert meta(html, "robots") == "noindex,nofollow", url
        assert 'rel="canonical"' not in html, url
        assert meta(html, "description"), url
    html = c.get("/products/NOPE").get_data(as_text=True)
    assert meta(html, "robots") == "noindex,nofollow" and 'rel="canonical"' not in html


def test_product_detail_title_description_og(indexing):
    html = shop.app.test_client().get(f"/products/{CREAM}").get_data(as_text=True)
    title = re.search(r"<title>(.*?)</title>", html).group(1)
    assert title == "쌀담 쌀뜨물 수분 크림 50ml · 32,000원 · 사전 예약 · 쌀담"
    desc = meta(html, "description")
    for part in ["쌀담 쌀뜨물 수분 크림 50ml", "32,000원", "판매 상태: 사전 예약",
                 "시험 상태: 출시 전 피부 자극 시험 의뢰 예정 · 결과 없음"]:
        assert part in desc
    assert meta(html, "og:type", "property") == "product"
    assert meta(html, "og:title", "property") == title
    assert meta(html, "og:url", "property") == f"{SITE}/products/{CREAM}"
    assert meta(html, "og:image", "property") == f"{SITE}/images/{CREAM}.jpg"


def test_product_jsonld(indexing):
    c = shop.app.test_client()
    data = jsonld(c.get(f"/products/{CREAM}").get_data(as_text=True))
    assert data["@type"] == "Product" and data["sku"] == CREAM
    assert data["brand"] == {"@type": "Brand", "name": "쌀담"}
    assert data["offers"]["price"] == "32000"
    assert data["offers"]["priceCurrency"] == "KRW"
    assert data["offers"]["availability"] == "https://schema.org/PreOrder"
    assert data["url"] == f"{SITE}/products/{CREAM}"
    assert {"name": "시험 상태", "value": "출시 전 피부 자극 시험 의뢰 예정 · 결과 없음",
            "@type": "PropertyValue"} in data["additionalProperty"]
    for missing in ["aggregateRating", "review", "gtin", "mpn"]:
        assert missing not in data

    set_product(CREAM, status="판매 중", stock=0)
    data = jsonld(c.get(f"/products/{CREAM}").get_data(as_text=True))
    assert data["offers"]["availability"] == "https://schema.org/OutOfStock"
    set_product(CREAM, status="출시 예정", stock=10)
    data = jsonld(c.get(f"/products/{CREAM}").get_data(as_text=True))
    assert "availability" not in data["offers"]


def test_jsonld_escapes_script_end(indexing):
    set_product(CREAM, name="크림</script><b>")
    html = shop.app.test_client().get(f"/products/{CREAM}").get_data(as_text=True)
    assert jsonld(html)["name"] == "크림</script><b>"
    assert html.count("</script>") == html.count("<script")


def test_llms_txt(indexing):
    r = shop.app.test_client().get("/llms.txt")
    text = r.get_data(as_text=True)
    assert r.mimetype == "text/plain"
    assert text.startswith("# 쌀담\n")
    assert f"[쌀담 쌀뜨물 수분 크림]({SITE}/products/{CREAM})" in text
    assert "32,000원" in text and "시험 상태:" in text and "교육용 가상" in text
    assert "/cart" not in text and "/admin" not in text