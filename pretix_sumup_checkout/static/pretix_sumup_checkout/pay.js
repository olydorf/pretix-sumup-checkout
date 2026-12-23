(function () {
  "use strict";

  var cfgEl = document.getElementById("sumup-config");
  if (!cfgEl) return;
  var cfg = JSON.parse(cfgEl.textContent);

  var statusEl = document.getElementById("sumup-status");
  var errorEl = document.getElementById("sumup-error");
  var fallbackEl = document.getElementById("sumup-fallback");
  var methodsEl = document.getElementById("sumup-methods");
  var waitingEl = document.getElementById("sumup-waiting");
  var externalRowEl = document.getElementById("sumup-external-row");
  var backEl = document.getElementById("sumup-back");
  var mounted = false;
  var pollTimer = null;
  var polling = false;

  function show(el, visible) {
    if (el) el.hidden = !visible;
  }

  function setWaiting(waiting) {
    show(waitingEl, waiting);
    show(methodsEl, !waiting);
  }

  function poll() {
    window.clearTimeout(pollTimer);
    window
      .fetch(cfg.statusUrl, { headers: { Accept: "application/json" } })
      .then(function (resp) {
        return resp.ok ? resp.json() : { open: true };
      })
      .catch(function () {
        return { open: true };
      })
      .then(function (status) {
        if (!status.open) {
          window.location.assign(cfg.returnUrl);
          return;
        }
        window.clearTimeout(pollTimer);
        pollTimer = window.setTimeout(poll, 5000);
      });
  }

  function startPolling() {
    if (polling) return;
    polling = true;
    pollTimer = window.setTimeout(poll, 5000);
    // Browsers slow down timers in background tabs, so check at once on return.
    document.addEventListener("visibilitychange", function () {
      if (!document.hidden) poll();
    });
  }

  // A framed 3DS page ends on returnUrl inside SumUp's frame, without an onResponse event.
  if (cfg.embedded && methodsEl) {
    methodsEl.addEventListener(
      "load",
      function () {
        if (polling) poll();
      },
      true
    );
  }

  if (externalRowEl) {
    externalRowEl.addEventListener("click", function (event) {
      if (!event.target.closest("a")) return;
      setWaiting(true);
      startPolling();
    });
  }
  if (backEl) {
    backEl.addEventListener("click", function () {
      setWaiting(false);
    });
  }

  function visibleMethods(methods) {
    if (cfg.embedded) return ["card"];
    if (!cfg.hidePaypal || !methods || !methods.eligible) return undefined;
    return methods.eligible
      .map(function (method) {
        return method.id;
      })
      .filter(function (id) {
        return id !== "paypal";
      });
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
        // Undocumented: frames the bank's 3DS page although the checkout has a redirect_url.
        scaExperienceMode: cfg.embedded ? "iframe" : undefined,
        onPaymentMethodsLoad: visibleMethods,
        onResponse: function (type, body) {
          if (type === "sent" || type === "auth-screen") {
            show(statusEl, true);
            show(errorEl, false);
            show(externalRowEl, false);
            if (type === "auth-screen" && cfg.embedded) startPolling();
          } else if (type === "success") {
            if (body && body.status === "PENDING") {
              show(statusEl, true);
              return;
            }
            window.location.assign(cfg.returnUrl);
          } else if (type === "error" || type === "fail") {
            show(statusEl, false);
            show(errorEl, true);
            show(externalRowEl, true);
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
