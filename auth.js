/* Orbitly shared auth: access + refresh tokens, lazy login gate, nav state.
 *
 * - The access token (JWT, short-lived) lives in memory only and is attached
 *   as `Authorization: Bearer ...` to same-origin API requests.
 * - The refresh token lives in an HttpOnly cookie handled by /api/auth.
 * - Pages are visible without logging in. A gate opens automatically when an
 *   operation gets a 401; after login the original request is replayed.
 */
(function () {
  const state = {
    user: null,
    accessToken: null,
    gateOpen: false,
    mode: "login",
    loginPromise: null,
    resolveLogin: null,
    refreshPromise: null,
  };

  const originalFetch = window.fetch.bind(window);
  const TAB_ACTIVE = "px-4 py-2 rounded-xl text-sm font-semibold transition bg-indigo-900 text-white shadow";
  const TAB_IDLE = "px-4 py-2 rounded-xl text-sm font-semibold transition bg-white border border-slate-200 text-slate-600 hover:border-teal-400";

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = text;
    return node;
  }

  function resolveUrl(input) {
    if (typeof input === "string") return input;
    if (input && typeof input.url === "string") return input.url;
    return "";
  }

  function isSameOriginApi(url) {
    if (!url) return false;
    if (url.startsWith("/")) return true;
    try {
      return new URL(url, window.location.origin).origin === window.location.origin;
    } catch (err) {
      return false;
    }
  }

  function isAuthEndpoint(url) {
    return url.includes("/api/auth/");
  }

  // ------------------------------------------------------------------
  // Nav / auth state rendering
  // ------------------------------------------------------------------
  function renderAuthUI() {
    const loggedIn = Boolean(state.user && state.accessToken);
    document.querySelectorAll("[data-auth-user]").forEach((box) => {
      if (!loggedIn) {
        box.style.display = "none";
        box.classList.add("hidden");
        box.innerHTML = "";
        return;
      }
      box.innerHTML = "";
      const wrapper = el("div", "relative inline-flex");
      const trigger = el("button", "inline-flex items-center gap-1.5 text-slate-700 hover:text-indigo-900 transition font-semibold");
      trigger.type = "button";
      trigger.setAttribute("aria-haspopup", "menu");
      trigger.setAttribute("aria-expanded", "false");
      trigger.appendChild(el("span", "h-2 w-2 rounded-full bg-teal-500 shrink-0"));
      const name = el("span", "truncate max-w-[90px] sm:max-w-[150px]", state.user.name || state.user.email);
      name.title = state.user.email;
      trigger.appendChild(name);
      trigger.appendChild(el("span", "text-[10px] text-slate-400", "▾"));

      const menu = el("div", "auth-user-menu hidden absolute right-0 top-full mt-2 w-56 bg-white border border-slate-200 rounded-xl shadow-lg py-1.5 z-[60] text-left");
      menu.setAttribute("role", "menu");
      menu.appendChild(el("div", "px-3 py-1.5 text-[11px] text-slate-400 truncate border-b border-slate-100 mb-1", state.user.email));
      const changeBtn = el("button", "w-full text-left px-3 py-2 text-sm font-semibold text-slate-700 hover:bg-slate-50 transition", "Change password");
      changeBtn.type = "button";
      changeBtn.setAttribute("role", "menuitem");
      changeBtn.onclick = (event) => {
        event.stopPropagation();
        closeUserMenus();
        openChangePasswordModal();
      };
      menu.appendChild(changeBtn);
      const logoutBtn = el("button", "w-full text-left px-3 py-2 text-sm font-semibold text-red-600 hover:bg-red-50 transition", "Sign out");
      logoutBtn.type = "button";
      logoutBtn.setAttribute("role", "menuitem");
      logoutBtn.onclick = (event) => {
        event.stopPropagation();
        closeUserMenus();
        logout();
      };
      menu.appendChild(logoutBtn);

      trigger.addEventListener("click", (event) => {
        event.stopPropagation();
        const shouldOpen = menu.classList.contains("hidden");
        closeUserMenus();
        if (shouldOpen) {
          menu.classList.remove("hidden");
          trigger.setAttribute("aria-expanded", "true");
        }
      });

      wrapper.appendChild(trigger);
      wrapper.appendChild(menu);
      box.appendChild(wrapper);
      box.style.display = "inline-flex";
      box.classList.remove("hidden");
    });
    document.querySelectorAll("[data-auth-logout]").forEach((btn) => {
      btn.classList.toggle("hidden", !loggedIn);
      if (loggedIn) btn.onclick = logout;
    });
    document.querySelectorAll("[data-auth-login]").forEach((btn) => {
      btn.classList.toggle("hidden", loggedIn);
      if (!loggedIn) btn.onclick = () => requireLogin();
    });
  }

  function closeUserMenus() {
    document.querySelectorAll(".auth-user-menu").forEach((menu) => menu.classList.add("hidden"));
    document.querySelectorAll("[data-auth-user] button[aria-haspopup='menu']").forEach((btn) => {
      btn.setAttribute("aria-expanded", "false");
    });
  }

  document.addEventListener("click", closeUserMenus);
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape") closeUserMenus();
  });

  function applyAuthPayload(data) {
    if (data && data.access_token) state.accessToken = data.access_token;
    if (data && data.user) state.user = data.user;
    renderAuthUI();
  }

  function clearAuth() {
    state.accessToken = null;
    state.user = null;
    renderAuthUI();
  }

  // ------------------------------------------------------------------
  // Fetch layer: attach token, refresh once, open gate + replay on 401
  // ------------------------------------------------------------------
  function rawAuthedFetch(input, init) {
    const url = resolveUrl(input);
    const options = Object.assign({}, init || {});
    delete options.silentAuth;
    if (isSameOriginApi(url)) {
      const headers = new Headers(options.headers || {});
      if (state.accessToken && !headers.has("Authorization")) {
        headers.set("Authorization", "Bearer " + state.accessToken);
      }
      options.headers = headers;
    }
    if (options.credentials === undefined) options.credentials = "same-origin";
    return originalFetch(input, options);
  }

  function tryRefresh() {
    if (state.refreshPromise) return state.refreshPromise;
    state.refreshPromise = (async () => {
      try {
        const res = await originalFetch("/api/auth/refresh", {
          method: "POST",
          credentials: "same-origin",
        });
        if (!res.ok) return false;
        const data = await res.json().catch(() => null);
        if (!data || !data.access_token) return false;
        applyAuthPayload(data);
        return true;
      } catch (err) {
        return false;
      } finally {
        state.refreshPromise = null;
      }
    })();
    return state.refreshPromise;
  }

  window.fetch = async function (input, init) {
    const url = resolveUrl(input);
    if (isAuthEndpoint(url)) return rawAuthedFetch(input, init);
    const silent = Boolean(init && init.silentAuth);

    let response = await rawAuthedFetch(input, init);
    if (response.status !== 401) return response;

    // Access token missing or expired: try the refresh token once.
    const refreshed = await tryRefresh();
    if (refreshed) {
      response = await rawAuthedFetch(input, init);
      if (response.status !== 401) return response;
    }
    if (silent) return response;

    // Ask the user to log in, then replay the original request.
    const ok = await requireLogin();
    if (!ok) return response;
    return rawAuthedFetch(input, init);
  };

  // ------------------------------------------------------------------
  // Login gate
  // ------------------------------------------------------------------
  function requireLogin() {
    if (state.user && state.accessToken) return Promise.resolve(true);
    if (state.loginPromise) return state.loginPromise;
    state.loginPromise = new Promise((resolve) => {
      state.resolveLogin = resolve;
    });
    showGate();
    return state.loginPromise;
  }

  function finishLogin(success) {
    const resolve = state.resolveLogin;
    state.resolveLogin = null;
    state.loginPromise = null;
    if (resolve) resolve(success);
  }

  function hideGate() {
    const overlay = document.getElementById("authGate");
    if (overlay) overlay.remove();
    state.gateOpen = false;
  }

  function cancelGate() {
    hideGate();
    finishLogin(false);
  }

  function setMode(mode) {
    state.mode = mode;
    const isRegister = mode === "register";
    document.getElementById("authTabLogin").className = isRegister ? TAB_IDLE : TAB_ACTIVE;
    document.getElementById("authTabRegister").className = isRegister ? TAB_ACTIVE : TAB_IDLE;
    document.getElementById("authGateSubtitle").textContent = isRegister ? "Create your account" : "Log in to continue";
    document.getElementById("authNameWrap").classList.toggle("hidden", !isRegister);
    document.getElementById("authPrivacyWrap").classList.toggle("hidden", !isRegister);
    document.getElementById("authPasswordHint").classList.toggle("hidden", !isRegister);
    document.getElementById("authPassword").setAttribute("autocomplete", isRegister ? "new-password" : "current-password");
    document.getElementById("authSubmit").textContent = isRegister ? "Create account" : "Log in";
    const errorBox = document.getElementById("authError");
    errorBox.classList.add("hidden");
    errorBox.textContent = "";
  }

  // ------------------------------------------------------------------
  // Password transport encryption (RSA-OAEP) so plaintext never appears
  // in browser network payloads. The server still scrypt-hashes at rest.
  // ------------------------------------------------------------------
  let cachedPublicKey = null;

  async function getPasswordKey() {
    if (cachedPublicKey) return cachedPublicKey;
    const res = await originalFetch("/api/auth/public-key", { credentials: "same-origin" });
    if (!res.ok) return null;
    const jwk = await res.json();
    const key = await window.crypto.subtle.importKey(
      "jwk",
      jwk,
      { name: "RSA-OAEP", hash: "SHA-256" },
      false,
      ["encrypt"]
    );
    cachedPublicKey = key;
    return key;
  }

  async function encryptPassword(password) {
    if (!window.crypto || !window.crypto.subtle) return null;
    const bytes = new TextEncoder().encode(password);
    if (bytes.length > 190) throw new Error("Password is too long (maximum 190 characters).");
    const key = await getPasswordKey();
    if (!key) return null;
    const encrypted = await window.crypto.subtle.encrypt({ name: "RSA-OAEP" }, key, bytes);
    const view = new Uint8Array(encrypted);
    let binary = "";
    for (let i = 0; i < view.length; i++) binary += String.fromCharCode(view[i]);
    return btoa(binary);
  }

  function openChangePasswordModal() {
    if (document.getElementById("changePasswordModal")) return;
    const overlay = document.createElement("div");
    overlay.id = "changePasswordModal";
    overlay.className = "fixed inset-0 z-[100] bg-slate-900/60 backdrop-blur-sm flex items-start sm:items-center justify-center p-4 overflow-y-auto";
    overlay.innerHTML = `
      <div class="bg-white rounded-2xl shadow-xl border border-slate-200 w-full max-w-md p-6 sm:p-8 my-8 relative">
        <button type="button" id="changePwClose" aria-label="Close" class="absolute top-4 right-4 p-2 rounded-lg text-slate-400 hover:text-slate-600 hover:bg-slate-100 transition">✕</button>
        <h2 class="text-lg font-bold text-slate-900 mb-1">Change password</h2>
        <p class="text-xs text-slate-500 mb-5">After changing your password, other sessions will be signed out.</p>
        <form id="changePwForm" class="space-y-3" novalidate>
          <label class="block text-sm"><span class="font-medium text-slate-700">Current password</span>
            <input id="changePwCurrent" type="password" autocomplete="current-password" class="mt-1 w-full border-2 border-slate-200 rounded-lg px-3 py-2 text-sm focus:border-teal-500 outline-none transition"></label>
          <label class="block text-sm"><span class="font-medium text-slate-700">New password</span>
            <input id="changePwNew" type="password" autocomplete="new-password" class="mt-1 w-full border-2 border-slate-200 rounded-lg px-3 py-2 text-sm focus:border-teal-500 outline-none transition">
            <span class="text-[11px] text-slate-400">At least 8 characters</span></label>
          <label class="block text-sm"><span class="font-medium text-slate-700">Confirm new password</span>
            <input id="changePwConfirm" type="password" autocomplete="new-password" class="mt-1 w-full border-2 border-slate-200 rounded-lg px-3 py-2 text-sm focus:border-teal-500 outline-none transition"></label>
          <p id="changePwError" class="hidden text-sm text-red-500 font-medium"></p>
          <p id="changePwSuccess" class="hidden text-sm text-teal-600 font-medium"></p>
          <button id="changePwSubmit" type="submit" class="w-full bg-indigo-900 text-white font-semibold py-3 rounded-xl hover:bg-indigo-800 transition disabled:opacity-50 text-sm">Update password</button>
        </form>
      </div>`;
    document.body.appendChild(overlay);
    document.getElementById("changePwClose").onclick = () => overlay.remove();
    document.getElementById("changePwForm").addEventListener("submit", async (event) => {
      event.preventDefault();
      const current = document.getElementById("changePwCurrent").value || "";
      const next = document.getElementById("changePwNew").value || "";
      const confirm = document.getElementById("changePwConfirm").value || "";
      const errorBox = document.getElementById("changePwError");
      const successBox = document.getElementById("changePwSuccess");
      const submitBtn = document.getElementById("changePwSubmit");
      const fail = (message) => {
        errorBox.textContent = message;
        errorBox.classList.remove("hidden");
        successBox.classList.add("hidden");
      };
      errorBox.classList.add("hidden");
      successBox.classList.add("hidden");
      if (!current) return fail("Please enter your current password.");
      if (next.length < 8) return fail("New password must be at least 8 characters.");
      if (next !== confirm) return fail("New passwords do not match.");
      let currentEnc = null;
      let newEnc = null;
      try {
        currentEnc = await encryptPassword(current);
        newEnc = await encryptPassword(next);
      } catch (err) {
        return fail(err.message || "Could not secure the passwords.");
      }
      const body = {};
      if (currentEnc) body.current_password_enc = currentEnc;
      else body.current_password = current;
      if (newEnc) body.new_password_enc = newEnc;
      else body.new_password = next;
      submitBtn.disabled = true;
      submitBtn.textContent = "Updating...";
      try {
        const res = await originalFetch("/api/auth/change-password", {
          method: "POST",
          credentials: "same-origin",
          headers: Object.assign(
            { "Content-Type": "application/json" },
            state.accessToken ? { Authorization: "Bearer " + state.accessToken } : {}
          ),
          body: JSON.stringify(body),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(data.detail || "Could not change password.");
        applyAuthPayload({ user: data.user, access_token: data.access_token });
        successBox.textContent = "Password updated. Other sessions have been signed out.";
        successBox.classList.remove("hidden");
        document.getElementById("changePwCurrent").value = "";
        document.getElementById("changePwNew").value = "";
        document.getElementById("changePwConfirm").value = "";
      } catch (err) {
        fail(err.message || "Could not change password.");
      } finally {
        submitBtn.disabled = false;
        submitBtn.textContent = "Update password";
      }
    });
  }

  async function submitAuth(event) {
    event.preventDefault();
    const isRegister = state.mode === "register";
    const name = (document.getElementById("authName").value || "").trim();
    const email = (document.getElementById("authEmail").value || "").trim();
    const password = document.getElementById("authPassword").value || "";
    const acceptPrivacy = document.getElementById("authPrivacy").checked;
    const errorBox = document.getElementById("authError");
    const submitBtn = document.getElementById("authSubmit");

    function fail(message) {
      errorBox.textContent = message;
      errorBox.classList.remove("hidden");
    }

    if (isRegister && !name) return fail("Please enter your name.");
    if (!email) return fail("Please enter your email address.");
    if (!password) return fail("Please enter your password.");
    if (isRegister && password.length < 8) return fail("Password must be at least 8 characters.");
    if (isRegister && !acceptPrivacy) return fail("Please accept the Privacy Notice to create an account.");

    let passwordEnc = null;
    try {
      passwordEnc = await encryptPassword(password);
    } catch (err) {
      return fail(err.message || "Could not secure the password. Please try again.");
    }

    submitBtn.disabled = true;
    const originalText = submitBtn.textContent;
    submitBtn.textContent = isRegister ? "Creating account..." : "Logging in...";
    errorBox.classList.add("hidden");
    try {
      const endpoint = isRegister ? "/api/auth/register" : "/api/auth/login";
      const body = isRegister
        ? { name, email, accept_privacy: acceptPrivacy }
        : { email };
      if (passwordEnc) {
        body.password_enc = passwordEnc;
      } else {
        body.password = password;
      }
      const response = await originalFetch(endpoint, {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(data.detail || "Authentication failed.");
      applyAuthPayload({ user: data.user || data, access_token: data.access_token });
      hideGate();
      finishLogin(true);
      window.dispatchEvent(new CustomEvent("orbitly:auth", { detail: { user: state.user } }));
    } catch (err) {
      fail(err.message || "Something went wrong. Please try again.");
    } finally {
      submitBtn.disabled = false;
      submitBtn.textContent = originalText;
    }
  }

  function showGate() {
    if (state.gateOpen) return;
    state.gateOpen = true;

    const overlay = document.createElement("div");
    overlay.id = "authGate";
    overlay.className = "fixed inset-0 z-[100] bg-slate-900/60 backdrop-blur-sm flex items-start sm:items-center justify-center p-4 overflow-y-auto";
    overlay.innerHTML = `
      <div class="bg-white rounded-2xl shadow-xl border border-slate-200 w-full max-w-md p-6 sm:p-8 my-8 relative">
        <button type="button" id="authCloseBtn" aria-label="Close login" class="absolute top-4 right-4 p-2 rounded-lg text-slate-400 hover:text-slate-600 hover:bg-slate-100 transition">✕</button>
        <div class="flex items-center gap-3 mb-5">
          <div class="h-10 w-10 bg-indigo-900 rounded-xl flex items-center justify-center text-white font-bold text-lg shadow-md shrink-0">O</div>
          <div>
            <h2 class="text-lg font-bold text-slate-900">Orbitly</h2>
            <p id="authGateSubtitle" class="text-xs text-slate-500">Log in to continue</p>
          </div>
        </div>
        <div class="grid grid-cols-2 gap-2 mb-5">
          <button type="button" id="authTabLogin" class="${TAB_ACTIVE}">Log in</button>
          <button type="button" id="authTabRegister" class="${TAB_IDLE}">Create account</button>
        </div>
        <form id="authForm" class="space-y-3" novalidate>
          <label id="authNameWrap" class="hidden block text-sm">
            <span class="font-medium text-slate-700">Name</span>
            <input id="authName" autocomplete="name" class="mt-1 w-full border-2 border-slate-200 rounded-lg px-3 py-2 text-sm focus:border-teal-500 outline-none transition">
          </label>
          <label class="block text-sm">
            <span class="font-medium text-slate-700">Email</span>
            <input id="authEmail" type="email" autocomplete="email" class="mt-1 w-full border-2 border-slate-200 rounded-lg px-3 py-2 text-sm focus:border-teal-500 outline-none transition">
          </label>
          <label class="block text-sm">
            <span class="font-medium text-slate-700">Password</span>
            <input id="authPassword" type="password" autocomplete="current-password" class="mt-1 w-full border-2 border-slate-200 rounded-lg px-3 py-2 text-sm focus:border-teal-500 outline-none transition">
            <span id="authPasswordHint" class="hidden text-[11px] text-slate-400">At least 8 characters</span>
          </label>
          <label id="authPrivacyWrap" class="hidden flex items-start gap-2 text-xs text-slate-600">
            <input id="authPrivacy" type="checkbox" class="mt-0.5 accent-teal-600 shrink-0">
            <span>I agree to the <a href="/privacy.html" target="_blank" rel="noopener" class="text-teal-600 font-semibold hover:underline">Privacy Notice</a> and understand that calls are transcribed and retained according to the retention policy.</span>
          </label>
          <p id="authError" class="hidden text-sm text-red-500 font-medium"></p>
          <button id="authSubmit" type="submit" class="w-full bg-indigo-900 text-white font-semibold py-3 rounded-xl hover:bg-indigo-800 transition disabled:opacity-50 text-sm">Log in</button>
        </form>
        <p class="text-center text-xs text-slate-400 mt-4">
          <a href="/privacy.html" target="_blank" rel="noopener" class="hover:text-teal-600">Privacy Notice</a>
          <span class="mx-1">·</span>
          <span>AI call transcripts are auto-deleted after the retention period</span>
        </p>
      </div>`;
    document.body.appendChild(overlay);

    document.getElementById("authCloseBtn").onclick = cancelGate;
    document.getElementById("authTabLogin").onclick = () => setMode("login");
    document.getElementById("authTabRegister").onclick = () => setMode("register");
    document.getElementById("authForm").addEventListener("submit", submitAuth);
    setMode("login");
  }

  // ------------------------------------------------------------------
  // Logout + bootstrap
  // ------------------------------------------------------------------
  async function logout() {
    try {
      await originalFetch("/api/auth/logout", {
        method: "POST",
        credentials: "same-origin",
        headers: state.accessToken ? { Authorization: "Bearer " + state.accessToken } : {},
      });
    } catch (err) { /* ignore */ }
    clearAuth();
    window.location.reload();
  }

  async function bootstrap() {
    renderAuthUI();
    const ok = await tryRefresh();
    if (!ok) clearAuth();
  }

  window.OrbitlyAuth = {
    user: () => state.user,
    isLoggedIn: () => Boolean(state.user && state.accessToken),
    requireLogin,
    logout,
    showGate,
    tryRefresh,
  };

  renderAuthUI();
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", bootstrap);
  } else {
    bootstrap();
  }
})();
