(function () {
  const PIN_LENGTH = 4;
  const dotsEl = document.getElementById("pin-dots");
  const errorEl = document.getElementById("pin-error");
  const btnClear = document.getElementById("btn-clear");
  const btnBack = document.getElementById("btn-back");

  let pin = "";

  function updateDots() {
    if (!dotsEl) return;
    const dots = dotsEl.querySelectorAll(".pin-dot");
    dots.forEach((dot, i) => {
      const filled = i < pin.length;
      dot.classList.toggle("bg-slate-500", filled);
      dot.classList.toggle("border-slate-500", filled);
      dot.classList.toggle("bg-transparent", !filled);
      dot.classList.toggle("border-slate-300", !filled);
    });
  }

  function showError(message = "Wrong PIN") {
    if (errorEl) {
      errorEl.textContent = message;
      errorEl.classList.remove("hidden");
    }
    if (dotsEl) dotsEl.classList.add("shake");
    setTimeout(() => {
      if (dotsEl) dotsEl.classList.remove("shake");
    }, 400);
    if (window.toast && window.toast.error) window.toast.error(message);
  }

  function hideError() {
    if (errorEl) errorEl.classList.add("hidden");
  }

  function clearPin(preserveError = false) {
    pin = "";
    updateDots();
    if (preserveError !== true) hideError();
  }

  function submitPin() {
    if (pin.length !== PIN_LENGTH) return;
    if (dotsEl) dotsEl.setAttribute("aria-busy", "true");

    fetch("/api/auth/login-pin", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        pin_code: pin,
        device_id: window.posDevice && window.posDevice.getDeviceId ? window.posDevice.getDeviceId() : "unknown",
      }),
    })
      .then((res) => {
        if (res.status === 401) {
          clearPin(true);
          showError("Wrong PIN");
          return null;
        }
        if (!res.ok) {
          return res
            .json()
            .catch(() => ({}))
            .then((body) => {
              clearPin(true);
              const fallback =
                res.status === 403
                  ? "This role must use Password login."
                  : res.status === 429
                    ? "Too many failed login attempts. Please wait and try again."
                    : "Login failed.";
              const msg = typeof body?.detail === "string" && body.detail ? body.detail : fallback;
              showError(msg);
              return null;
            });
        }
        return res.json();
      })
      .then((data) => {
        if (dotsEl) dotsEl.removeAttribute("aria-busy");
        if (!data || !data.access_token || !data.user) return;
        if (window.auth) window.auth.setAuth(data.access_token, data.user);
        const role = data.user.role;
        const PIN_ROLES = ["waiter", "cashier", "account"];
        if (!PIN_ROLES.includes(role)) {
          if (window.toast && window.toast.error) {
            window.toast.error("This account role is not allowed to log in here.");
          }
          if (window.auth) window.auth.clearAuth();
          return;
        }
        let page = "/counter";
        if (role === "waiter") page = "/waiter";
        else if (role === "account") page = "/account";
        window.location.href = page;
      })
      .catch(() => {
        if (dotsEl) dotsEl.removeAttribute("aria-busy");
        clearPin();
        showError();
      });
  }

  function addDigit(d) {
    hideError();
    if (pin.length >= PIN_LENGTH) return;
    pin += d;
    updateDots();
    if (pin.length === PIN_LENGTH) submitPin();
  }

  function backspace() {
    hideError();
    if (pin.length === 0) return;
    pin = pin.slice(0, -1);
    updateDots();
  }

  // Already logged in → validate session, then redirect by role
  (async function resumeIfSessionValid() {
    if (!(window.auth && window.auth.getToken() && window.auth.getUser())) return;
    const user = window.auth.getUser();
    if (!["waiter", "cashier", "account"].includes(user.role)) {
      localStorage.removeItem("pos_token");
      localStorage.removeItem("pos_user");
      return;
    }
    try {
      const res = await fetch("/api/auth/me", {
        headers: { ...window.auth.getAuthHeaders() },
      });
      if (!res.ok) {
        localStorage.removeItem("pos_token");
        localStorage.removeItem("pos_user");
        return;
      }
      let page = "/counter";
      if (user.role === "waiter") page = "/waiter";
      else if (user.role === "account") page = "/account";
      window.location.href = page;
    } catch {
      localStorage.removeItem("pos_token");
      localStorage.removeItem("pos_user");
    }
  })();

  // Numpad digit buttons
  document.querySelectorAll(".numpad-btn[data-digit]").forEach((btn) => {
    btn.addEventListener("click", () => addDigit(btn.dataset.digit));
  });

  if (btnClear) btnClear.addEventListener("click", clearPin);
  if (btnBack) btnBack.addEventListener("click", backspace);

  // Keyboard: 0-9, Backspace
  document.addEventListener("keydown", (e) => {
    if (e.key >= "0" && e.key <= "9") {
      e.preventDefault();
      addDigit(e.key);
    } else if (e.key === "Backspace") {
      e.preventDefault();
      backspace();
    }
  });
})();
