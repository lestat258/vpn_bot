"use strict";
(() => {
  const valid = raw => {
    if (typeof raw !== "string" || !raw.startsWith("https://") || raw.length > 1500 ||
        /[\s\u0000-\u001f\u007f\\#]/u.test(raw)) return false;
    try {
      const u = new URL(raw);
      return u.protocol === "https:" && !!u.hostname && !u.username && !u.password;
    } catch { return false; }
  };
  // No server request, analytics, localStorage or logging of the subscription.
  const hash = new URLSearchParams(location.hash.slice(1));
  const raw = hash.get("url");
  const device = hash.get("device");
  if (hash.getAll("url").length !== 1 || hash.getAll("device").length !== 1 ||
      !["ios", "android"].includes(device) || !valid(raw)) return;
  document.getElementById("incy").href = "incy://import/" + raw;
  document.getElementById("hiddify").href = "hiddify://import/" + raw;
  const manual = document.getElementById("manual");
  const status = document.getElementById("status");
  document.getElementById("copy").addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(raw);
      status.textContent = "Ссылка скопирована. Вставьте её в VPN-клиент.";
    } catch {
      manual.value = raw;
      manual.hidden = false;
      manual.focus();
      manual.select();
      status.textContent = "Выделите ссылку и скопируйте вручную.";
    }
  });
  document.getElementById("error").hidden = true;
  document.getElementById("choices").hidden = false;
  // Remove the token from the visible address/history where possible.
  try { history.replaceState(null, "", location.pathname); } catch {}
})();
