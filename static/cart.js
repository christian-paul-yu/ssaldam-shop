/* 쌀담 장바구니 — 브라우저 저장소(localStorage)에 담는다.
   저장 내용: [{code, pack, qty}, ...]  가격·재고는 저장하지 않고 늘 서버 값을 쓴다. */
(function () {
  "use strict";
  var KEY = "ssaldam-cart";
  var PACKS = { basic: "기본 포장", gift: "선물 포장" };

  function isValid(item) {
    return item && typeof item.code === "string" && item.code !== "" &&
      Object.prototype.hasOwnProperty.call(PACKS, item.pack) &&
      Number.isInteger(item.qty) && item.qty > 0;
  }

  function read() {
    try {
      var data = JSON.parse(window.localStorage.getItem(KEY) || "[]");
      return Array.isArray(data) ? data.filter(isValid) : [];
    } catch (e) {
      return [];
    }
  }

  function write(items) {
    try {
      window.localStorage.setItem(KEY, JSON.stringify(items));
    } catch (e) {
      return false;
    }
    updateCount();
    return true;
  }

  function totalQty(items) {
    return items.reduce(function (sum, i) { return sum + i.qty; }, 0);
  }

  // 같은 상품을 포장만 달리 여러 줄 담아도 상품별 합계로 5개·재고 한도를 센다.
  function qtyOfProduct(items, code) {
    return totalQty(items.filter(function (i) { return i.code === code; }));
  }

  /* 담기. 성공하면 {ok:true}, 한도를 넘으면 {ok:false, inCart:n} */
  function add(code, pack, qty, maxQty) {
    var items = read();
    var inCart = qtyOfProduct(items, code);
    if (inCart + qty > maxQty) return { ok: false, inCart: inCart };
    var line = items.filter(function (i) { return i.code === code && i.pack === pack; })[0];
    if (line) line.qty += qty;
    else items.push({ code: code, pack: pack, qty: qty });
    if (!write(items)) return { ok: false, storage: true };
    return { ok: true };
  }

  /* 서버가 준 주문 가능 상품 목록(catalog)과 맞춘다:
     주문할 수 없게 된 상품은 빼고, 한도를 넘는 수량은 줄인다. 바뀐 게 있으면 저장한다. */
  function reconcile(catalog) {
    var items = read();
    var notes = [];
    var removed = 0;
    var kept = items.filter(function (i) {
      if (Object.prototype.hasOwnProperty.call(catalog, i.code)) return true;
      removed += 1;
      return false;
    });
    if (removed) notes.push("판매가 끝났거나 품절·삭제된 상품 " + removed + "개를 장바구니에서 뺐습니다.");

    var used = {};
    var clamped = {};
    kept = kept.filter(function (i) {
      var max = catalog[i.code].max_qty;
      var room = max - (used[i.code] || 0);
      if (i.qty > room) { i.qty = room; clamped[i.code] = max; }
      used[i.code] = (used[i.code] || 0) + i.qty;
      return i.qty > 0;
    });
    Object.keys(clamped).forEach(function (code) {
      notes.push("‘" + catalog[code].name + "’은(는) " + clamped[code] + "개까지 살 수 있어 수량을 줄였습니다.");
    });

    if (notes.length) write(kept);
    return { items: kept, notes: notes };
  }

  function clear() {
    return write([]);
  }

  function won(n) {
    return n.toLocaleString("ko-KR") + "원";
  }

  function updateCount() {
    var n = totalQty(read());
    var els = document.querySelectorAll("[data-cart-count]");
    for (var k = 0; k < els.length; k++) els[k].textContent = n;
    var links = document.querySelectorAll("[data-cart-link]");
    for (var j = 0; j < links.length; j++) links[j].setAttribute("aria-label", "장바구니 " + n + "개");
  }

  window.addEventListener("storage", function (e) {
    if (e.key === KEY || e.key === null) updateCount();
  });

  window.SsaldamCart = {
    PACKS: PACKS, read: read, write: write, add: add, reconcile: reconcile, clear: clear,
    totalQty: totalQty, qtyOfProduct: qtyOfProduct, won: won, updateCount: updateCount
  };
  updateCount();
})();
