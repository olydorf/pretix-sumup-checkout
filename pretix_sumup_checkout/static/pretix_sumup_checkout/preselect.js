(function () {
  "use strict";

  var radio = document.querySelector('input[type="radio"][name="payment"][value="sumup_checkout"]');
  if (!radio || document.querySelector('input[name="payment"]:checked')) return;
  radio.checked = true;
  // Opens the panel if pretix's own script has already run.
  radio.dispatchEvent(new Event("change", { bubbles: true }));
})();
