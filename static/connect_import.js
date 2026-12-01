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
  document.getElementById("happ").href = "happ://add/" + raw;
  document.getElementById("v2raytun").href = "v2raytun://import/" + raw;
  if (device === "ios") {
    const streisand = document.getElementById("streisand");
    streisand.href = "streisand://import/" + raw;
    streisand.hidden = false;
    const shadowrocket = document.getElementById("shadowrocket");
    // Shadowrocket wraps the base64-encoded HTTPS subscription in sub://.
    const bytes = new TextEncoder().encode(raw);
    shadowrocket.href = "shadowrocket://add/sub://" + btoa(Array.from(bytes, b => String.fromCharCode(b)).join(""));
    shadowrocket.hidden = false;
    document.getElementById("other-label").textContent = "V2Box, OneXray и другие клиенты: скопируйте подписку и импортируйте её по URL, если приложение поддерживает формат VPN4US.";
  } else {
    const ng = document.getElementById("v2rayng");
    ng.href = "v2rayng://install-sub?url=" + encodeURIComponent(raw) + "#VPN4US";
    ng.hidden = false;
    document.getElementById("other-label").textContent = "Другие Android-клиенты: скопируйте подписку и импортируйте её по URL, если приложение поддерживает формат VPN4US.";
  }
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
