(function () {
  "use strict";

  var cfgEl = document.getElementById("sumup-config");
  if (!cfgEl) return;
  var cfg = JSON.parse(cfgEl.textContent);

  var statusEl = document.getElementById("sumup-status");
  var errorEl = document.getElementById("sumup-error");
  var fallbackEl = document.getElementById("sumup-fallback");
  var hostedEl = document.getElementById("sumup-hosted");
  var framed = window.self !== window.top;
  var mounted = false;

  function show(el, visible) {
    if (el) el.hidden = !visible;
  }

  function followSecureFrame(event) {
    try {
      var inner = event.target.contentWindow.location;
      if (inner.host === window.location.host) window.location.assign(cfg.returnUrl);
    } catch (_err) {
      // Cross-origin: the bank's page is still open.
    }
  }

  function checkOnReturn() {
    document.addEventListener("visibilitychange", function () {
      if (!document.hidden) window.location.assign(cfg.returnUrl);
    });
  }

  if (framed) {
    // A framed 3DS page ends on the order page without an onResponse event.
    document.getElementById("sumup-card").addEventListener("load", followSecureFrame, true);
    if (hostedEl) {
      hostedEl.target = "_blank";
      hostedEl.addEventListener("click", checkOnReturn);
    }
  }

  function findApplePayDomain() {
    var origins = window.location.ancestorOrigins;
    if (!framed || !cfg.applePayDomains || !origins || !origins.length) return undefined;
    var topOrigin = origins[origins.length - 1];
    return cfg.applePayDomains.find(function (domain) {
      return topOrigin === "https://" + domain;
    });
  }

  // Safari only accepts an Apple Pay session for the outermost page's domain. SumUpCard always
  // requests one for the frame's own domain and has no option to change that.
  function requestApplePaySessionFor(domain) {
    var proto = window.XMLHttpRequest.prototype;
    var open = proto.open;
    var send = proto.send;
    var sessionRequests = new WeakSet();
    proto.open = function (_method, url) {
      if (/\/apple-pay-session$/.test(url)) sessionRequests.add(this);
      else sessionRequests.delete(this);
      return open.apply(this, arguments);
    };
    proto.send = function (body) {
      if (!sessionRequests.has(this)) return send.apply(this, arguments);
      return send.call(this, JSON.stringify(Object.assign(JSON.parse(body), { context: domain })));
    };
  }

  var applePayDomain = findApplePayDomain();
  if (applePayDomain) requestApplePaySessionFor(applePayDomain);

  // PayPal refuses to load in a frame.
  var framedMethods = ["card"];
  if (cfg.googlePay) framedMethods.push("google_pay");
  if (applePayDomain) framedMethods.push("apple_pay");

  var methods = framed
    ? framedMethods.filter(function (id) {
        return !cfg.paymentMethods || cfg.paymentMethods.indexOf(id) !== -1;
      })
    : cfg.paymentMethods;
  var showFallback =
    framed &&
    (!cfg.paymentMethods ||
      cfg.paymentMethods.some(function (id) {
        return methods.indexOf(id) === -1;
      }));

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
        onPaymentMethodsLoad: methods
          ? function () {
              return methods;
            }
          : undefined,
        // Undocumented: frames the 3DS page although the checkout has a redirect_url.
        scaExperienceMode: framed ? "iframe" : undefined,
        onResponse: function (type, body) {
          if (type === "sent" || type === "auth-screen") {
            show(statusEl, true);
            show(errorEl, false);
            // Keeps the way out visible above the bank's page, which may refuse to load in a frame.
            if (type === "auth-screen" && framed && fallbackEl) {
              show(fallbackEl, true);
              statusEl.after(fallbackEl);
            }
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
      show(fallbackEl, showFallback);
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
