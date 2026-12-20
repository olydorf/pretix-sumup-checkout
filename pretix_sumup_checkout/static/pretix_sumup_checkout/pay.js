(function () {
  "use strict";

  var cfgEl = document.getElementById("sumup-config");
  if (!cfgEl) return;
  var cfg = JSON.parse(cfgEl.textContent);

  var statusEl = document.getElementById("sumup-status");
  var errorEl = document.getElementById("sumup-error");
  var fallbackEl = document.getElementById("sumup-fallback");
  var mounted = false;

  function show(el, visible) {
    if (el) el.hidden = !visible;
  }

  function mountWidget() {
    if (mounted || typeof window.SumUpCard === "undefined") return;
    try {
      window.SumUpCard.mount({
        id: "sumup-card",
        checkoutId: cfg.checkoutId,
        locale: cfg.locale,
        email: cfg.email,
        nonce: cfg.nonce,
        googlePay: cfg.googlePay || undefined,
        onResponse: function (type, body) {
          if (type === "sent" || type === "auth-screen") {
            show(statusEl, true);
            show(errorEl, false);
          } else if (type === "success") {
            if (body && body.status === "PENDING") {
              show(statusEl, true);
              return;
            }
            window.location.assign(cfg.returnUrl);
          } else if (type === "error" || type === "fail") {
            show(statusEl, false);
            show(errorEl, true);
          }
        },
      });
      mounted = true;
      show(fallbackEl, false);
    } catch (_err) {
      if (cfg.hostedUrl) show(fallbackEl, true);
    }
  }

  var sdkScript = document.getElementById("sumup-sdk");
  if (sdkScript) {
    sdkScript.addEventListener("load", mountWidget);
    sdkScript.addEventListener("error", function () {
      if (!mounted && cfg.hostedUrl) show(fallbackEl, true);
    });
  }
  mountWidget();

  if (cfg.hostedUrl) {
    window.setTimeout(function () {
      if (!mounted) show(fallbackEl, true);
    }, 6000);
  }
})();
