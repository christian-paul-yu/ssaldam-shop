/* /checkout 주문서: 주문 저장(POST /api/orders) → 토스페이먼츠 결제창(SDK v2) */
(function () {
  "use strict";
  var Cart = window.SsaldamCart;
  var catalog = JSON.parse(document.getElementById("cart-catalog").textContent);
  var config = JSON.parse(document.getElementById("checkout-config").textContent);

  var form = document.getElementById("checkout-form");
  var emptyBox = document.getElementById("checkout-empty");
  var notice = document.getElementById("checkout-notice");
  var payButton = document.getElementById("pay-button");
  var payMsg = document.getElementById("pay-msg");
  var FIELDS = ["recipient_name", "recipient_phone", "address"];
  var PENDING = "주문은 결제 대기로 남습니다.";
  var keyProblem = payButton.disabled;  // .env 키 문제로 서버가 버튼을 꺼 둔 경우

  function render() {
    var state = Cart.reconcile(catalog);
    notice.textContent = state.notes.join(" ");
    notice.hidden = state.notes.length === 0;

    var list = document.getElementById("checkout-items");
    list.textContent = "";
    var subtotal = 0;
    state.items.forEach(function (i) {
      var p = catalog[i.code];
      subtotal += p.price * i.qty;
      var li = document.createElement("li");
      var name = document.createElement("span");
      name.className = "checkout-item-name";
      name.textContent = p.name + " · " + Cart.PACKS[i.pack] + " × " + i.qty;
      var sum = document.createElement("b");
      sum.textContent = Cart.won(p.price * i.qty);
      li.appendChild(name);
      li.appendChild(sum);
      list.appendChild(li);
    });
    var ship = subtotal === 0 || subtotal >= config.free_min ? 0 : config.shipping_fee;
    document.getElementById("sum-items").textContent = Cart.won(subtotal);
    document.getElementById("sum-ship").textContent = ship ? Cart.won(ship) : "무료";
    document.getElementById("sum-total").textContent = Cart.won(subtotal + ship);

    var isEmpty = state.items.length === 0;
    form.hidden = isEmpty;
    emptyBox.hidden = !isEmpty;
    return state.items;
  }

  function showFieldErrors(errors) {
    var first = null;
    FIELDS.forEach(function (f) {
      var input = document.getElementById(f);
      var msg = errors[f] || "";
      document.getElementById(f + "-error").textContent = msg;
      if (msg) {
        input.setAttribute("aria-invalid", "true");
        input.setAttribute("aria-describedby", f + "-error");
        if (!first) first = input;
      } else {
        input.removeAttribute("aria-invalid");
      }
    });
    if (first) first.focus();
    return !!first;
  }

  function checkLocally() {
    var errors = {};
    var name = document.getElementById("recipient_name").value.trim();
    var phone = document.getElementById("recipient_phone").value.trim();
    var address = document.getElementById("address").value.trim();
    if (!name) errors.recipient_name = "받는 사람 이름을 입력해 주세요.";
    if (!phone) errors.recipient_phone = "연락처를 입력해 주세요.";
    else if (!/^0[0-9]{1,2}-?[0-9]{3,4}-?[0-9]{4}$/.test(phone)) errors.recipient_phone = "연락처는 숫자로 입력해 주세요. 예: 010-1234-5678";
    if (!address) errors.address = "배송지를 입력해 주세요.";
    return { errors: errors, values: { recipient_name: name, recipient_phone: phone, address: address } };
  }

  function busy(on, label) {
    payButton.disabled = on || keyProblem;
    payButton.textContent = on ? label : "테스트 결제하기";
  }

  async function saveOrder(values) {
    var items = Cart.read().map(function (i) { return { code: i.code, pack: i.pack, qty: i.qty }; });
    var resp = await fetch(config.orders_url, {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", "X-CSRF-Token": config.csrf_token },
      body: JSON.stringify(Object.assign({ items: items }, values))
    });
    var data = {};
    try { data = await resp.json(); } catch (e) { /* 빈 응답 */ }
    return { ok: resp.ok, status: resp.status, data: data };
  }

  form.addEventListener("submit", async function (e) {
    e.preventDefault();
    payMsg.textContent = "";
    if (keyProblem) return;
    var check = checkLocally();
    if (showFieldErrors(check.errors)) return;

    busy(true, "주문을 저장하는 중…");
    var saved;
    try {
      saved = await saveOrder(check.values);
    } catch (err) {
      busy(false);
      payMsg.textContent = "서버에 연결하지 못했습니다. 잠시 뒤 다시 시도해 주세요.";
      return;
    }
    if (!saved.ok) {
      busy(false);
      if (saved.status === 401) { window.location.reload(); return; }
      if (saved.data.fields) showFieldErrors(saved.data.fields);
      payMsg.textContent = saved.data.error || "주문을 저장하지 못했습니다.";
      if (saved.status === 409) render();  // 상품 상태가 바뀌었으면 화면을 다시 맞춘다
      return;
    }

    var order = saved.data;
    if (typeof window.TossPayments !== "function") {
      busy(false);
      payMsg.textContent = "결제창을 불러오지 못했습니다(인터넷 연결 확인). " + PENDING + " 주문번호 " + order.order_no;
      return;
    }

    busy(true, "결제창을 여는 중…");
    try {
      var payment = window.TossPayments(config.client_key).payment({ customerKey: config.customer_key });
      // 서버가 다시 계산한 금액으로 결제창을 연다. 성공하면 success_url로 이동한다.
      await payment.requestPayment({
        method: "CARD",
        amount: { currency: "KRW", value: order.amount },
        orderId: order.order_no,
        orderName: order.order_name,
        successUrl: config.success_url,
        failUrl: config.fail_url,
        customerName: config.customer_name,
        customerEmail: config.customer_email,
        card: { useEscrow: false, flowMode: "DEFAULT", useCardPoint: false, useAppCardOnly: false }
      });
    } catch (err) {
      busy(false);
      var reason = err && err.code === "USER_CANCEL" ? "결제창을 닫았습니다." :
        "결제하지 못했습니다" + (err && err.message ? " (" + err.message + ")" : "") + ".";
      payMsg.textContent = reason + " " + PENDING + " 주문번호 " + order.order_no;
    }
  });

  window.addEventListener("storage", function (e) {
    if (e.key === "ssaldam-cart" || e.key === null) render();
  });

  render();
})();
