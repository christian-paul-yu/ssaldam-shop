/* /cart 화면: 저장된 장바구니를 서버의 현재 상품 정보(가격·주문 가능 수량)와 맞춰 보여 준다. */
(function () {
  "use strict";
  var Cart = window.SsaldamCart;
  var catalog = JSON.parse(document.getElementById("cart-catalog").textContent);
  var rules = JSON.parse(document.getElementById("cart-rules").textContent);

  var list = document.getElementById("cart-list");
  var body = document.getElementById("cart-body");
  var empty = document.getElementById("cart-empty");
  var notice = document.getElementById("cart-notice");

  /* 1) 주문할 수 없게 된 상품은 빼고, 한도를 넘는 수량은 줄인다(cart.js). */
  function reconcile() {
    return Cart.reconcile(catalog);
  }

  function lineKey(i) { return i.code + "|" + i.pack; }

  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = text;
    return e;
  }

  /* 2) 목록 그리기 (상품 이름 등은 textContent로만 넣는다) */
  function renderLine(item) {
    var p = catalog[item.code];
    var li = el("li", "cart-item");
    li.dataset.key = lineKey(item);

    var img = el("img", "cart-thumb");
    img.src = p.image; img.alt = ""; img.width = 96; img.height = 72;
    li.appendChild(img);

    var info = el("div", "cart-info");
    var name = el("a", "cart-name", p.name);
    name.href = p.url;
    info.appendChild(name);
    info.appendChild(el("p", "cart-meta", p.volume_ml + "ml · " + Cart.PACKS[item.pack] + " · " + Cart.won(p.price)));

    var stepper = el("div", "stepper");
    var minus = el("button", null, "−");
    minus.type = "button"; minus.dataset.step = "-1";
    minus.setAttribute("aria-label", p.name + " " + Cart.PACKS[item.pack] + " 수량 1개 줄이기");
    var input = el("input");
    input.type = "number"; input.inputMode = "numeric"; input.min = 1; input.max = p.max_qty;
    input.value = item.qty;
    input.setAttribute("aria-label", p.name + " " + Cart.PACKS[item.pack] + " 수량");
    var plus = el("button", null, "+");
    plus.type = "button"; plus.dataset.step = "1";
    plus.setAttribute("aria-label", p.name + " " + Cart.PACKS[item.pack] + " 수량 1개 늘리기");
    stepper.appendChild(minus); stepper.appendChild(input); stepper.appendChild(plus);
    info.appendChild(stepper);

    var msg = el("p", "cart-msg is-error");
    msg.setAttribute("role", "status");
    info.appendChild(msg);
    li.appendChild(info);

    var side = el("div", "cart-side");
    side.appendChild(el("p", "cart-line-total", Cart.won(p.price * item.qty)));
    var del = el("button", "danger", "삭제");
    del.type = "button"; del.dataset.remove = "1";
    del.setAttribute("aria-label", p.name + " " + Cart.PACKS[item.pack] + " 삭제");
    side.appendChild(del);
    li.appendChild(side);
    return li;
  }

  function summarize(items) {
    var subtotal = items.reduce(function (s, i) { return s + catalog[i.code].price * i.qty; }, 0);
    var ship = subtotal === 0 || subtotal >= rules.free_min ? 0 : rules.shipping_fee;
    document.getElementById("sum-items").textContent = Cart.won(subtotal);
    document.getElementById("sum-ship").textContent = ship ? Cart.won(ship) : "무료";
    document.getElementById("sum-total").textContent = Cart.won(subtotal + ship);
    document.getElementById("ship-hint").textContent = ship
      ? Cart.won(rules.free_min - subtotal) + " 더 담으면 배송비가 무료입니다"
      : "상품 합계 " + Cart.won(rules.free_min) + " 이상이라 배송비가 무료입니다";
    var isEmpty = items.length === 0;
    body.hidden = isEmpty;
    empty.hidden = !isEmpty;
  }

  function findLine(items, key) {
    return items.filter(function (i) { return lineKey(i) === key; })[0];
  }

  /* 3) 수량 바꾸기: 같은 상품의 다른 포장 줄까지 합쳐 한도를 넘지 않게 한다. */
  function setQty(li, wanted) {
    var items = Cart.read();
    var item = findLine(items, li.dataset.key);
    if (!item || !catalog[item.code]) return;
    var p = catalog[item.code];
    var others = Cart.qtyOfProduct(items, item.code) - item.qty;
    var room = p.max_qty - others;
    var msg = li.querySelector(".cart-msg");
    msg.textContent = "";
    if (!Number.isInteger(wanted) || wanted < 1) wanted = 1;
    if (wanted > room) {
      msg.textContent = p.max_qty + "개까지 살 수 있습니다" +
        (others > 0 ? " (다른 포장으로 " + others + "개 담겨 있습니다)" : "");
      wanted = room;
    }
    item.qty = wanted;
    Cart.write(items);
    li.querySelector("input").value = wanted;
    li.querySelector(".cart-line-total").textContent = Cart.won(p.price * wanted);
    summarize(items);
  }

  list.addEventListener("click", function (e) {
    var li = e.target.closest(".cart-item");
    if (!li) return;
    var step = e.target.closest("[data-step]");
    if (step) {
      var current = parseInt(li.querySelector("input").value, 10) || 1;
      setQty(li, current + parseInt(step.dataset.step, 10));
      return;
    }
    if (e.target.closest("[data-remove]")) {
      var items = Cart.read().filter(function (i) { return lineKey(i) !== li.dataset.key; });
      Cart.write(items);
      var next = li.nextElementSibling || li.previousElementSibling;
      li.remove();
      summarize(items);
      showNotice(["상품을 장바구니에서 뺐습니다."]);
      var focusTarget = next ? next.querySelector("[data-remove]") : document.querySelector("#cart-empty .button");
      if (focusTarget) focusTarget.focus();
    }
  });

  list.addEventListener("change", function (e) {
    if (e.target.matches("input[type=number]")) {
      setQty(e.target.closest(".cart-item"), parseInt(e.target.value, 10));
    }
  });

  function showNotice(notes) {
    notice.textContent = notes.join(" ");
    notice.hidden = notes.length === 0;
  }

  function render() {
    var state = reconcile();
    list.textContent = "";
    state.items.forEach(function (i) { list.appendChild(renderLine(i)); });
    summarize(state.items);
    showNotice(state.notes);
  }

  // 다른 탭에서 장바구니를 바꾸면 다시 그린다.
  window.addEventListener("storage", function (e) {
    if (e.key === "ssaldam-cart" || e.key === null) render();
  });

  render();
})();
