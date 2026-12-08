// 상품 삭제 전 확인 창
document.querySelectorAll("form.js-delete").forEach(function (form) {
  form.addEventListener("submit", function (event) {
    var name = form.dataset.name || "이";
    if (!window.confirm(name + " 상품을 삭제할까요? 되돌릴 수 없습니다")) {
      event.preventDefault();
    }
  });
});
