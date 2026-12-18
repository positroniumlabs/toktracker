/* Öffentliche Kontoanträge und Einmal-Passwort-Setup. */
(function () {
    "use strict";

    function el(id) {
        return document.getElementById(id);
    }

    function showStatus(message, type) {
        var node = el("accountStatus");
        if (!node) return;
        node.textContent = message || "";
        node.className = "account-status" + (message ? " visible " + (type || "info") : "");
    }

    function errorText(data, fallback) {
        if (data && typeof data.detail === "string") return data.detail;
        if (data && Array.isArray(data.detail)) {
            return data.detail.map(function (item) {
                return item && item.msg ? item.msg : String(item);
            }).join(" ");
        }
        return fallback || "Die Anfrage konnte nicht verarbeitet werden.";
    }

    async function postJSON(url, payload) {
        var res = await fetch(appUrl(url), {
            method: "POST",
            headers: {
                "Content-Type": "application/json",
                Accept: "application/json",
            },
            body: JSON.stringify(payload),
        });
        var data = await res.json().catch(function () { return {}; });
        if (!res.ok) throw new Error(errorText(data, "HTTP " + res.status));
        return data;
    }

    function setBusy(button, busy) {
        if (!button) return;
        button.disabled = !!busy;
        if (busy) button.setAttribute("aria-busy", "true");
        else button.removeAttribute("aria-busy");
    }

    document.addEventListener("DOMContentLoaded", function () {
        var requestForm = el("formAccountRequest");
        if (requestForm) {
            requestForm.addEventListener("submit", async function (event) {
                event.preventDefault();
                var button = el("btnAccountRequest");
                setBusy(button, true);
                showStatus("Antrag wird übermittelt...", "info");
                try {
                    var data = await postJSON("api/account-requests", {
                        username: el("inputAccountUsername").value.trim(),
                        telegram_username: el("inputAccountTelegram").value.trim(),
                        message: el("inputAccountMessage").value.trim(),
                        website: el("inputAccountWebsite").value,
                    });
                    requestForm.hidden = true;
                    var step = el("accountTelegramStep");
                    var link = el("accountTelegramLink");
                    if (step) step.hidden = false;
                    if (link && data.telegram_url) link.href = data.telegram_url;
                    showStatus(
                        "Antrag gespeichert. Verknüpfe jetzt dein Telegram-Konto im Privatchat.",
                        "success"
                    );
                } catch (err) {
                    showStatus(err.message || "Der Antrag konnte nicht gesendet werden.", "error");
                } finally {
                    setBusy(button, false);
                }
            });
        }

        var setupForm = el("formAccountSetup");
        if (setupForm) {
            setupForm.addEventListener("submit", async function (event) {
                event.preventDefault();
                var token = new URLSearchParams(window.location.search).get("token") || "";
                var password = el("inputSetupPassword").value;
                var confirmation = el("inputSetupPasswordConfirm").value;
                if (!token) {
                    showStatus("Der Einmal-Link ist unvollständig.", "error");
                    return;
                }
                if (password !== confirmation) {
                    showStatus("Die Passwörter stimmen nicht überein.", "error");
                    return;
                }
                var button = el("btnAccountSetup");
                setBusy(button, true);
                showStatus("Passwort wird sicher gespeichert...", "info");
                try {
                    var data = await postJSON("api/account/setup", {
                        token: token,
                        password: password,
                        password_confirm: confirmation,
                    });
                    setupForm.hidden = true;
                    var success = el("accountSetupSuccess");
                    var loginLink = el("accountLoginLink");
                    if (success) success.hidden = false;
                    if (loginLink) loginLink.href = appUrl(data.login_url || "/login");
                    showStatus("Konto aktiviert. Du kannst dich jetzt anmelden.", "success");
                    el("inputSetupPassword").value = "";
                    el("inputSetupPasswordConfirm").value = "";
                } catch (err) {
                    showStatus(err.message || "Die Aktivierung ist fehlgeschlagen.", "error");
                } finally {
                    setBusy(button, false);
                }
            });
        }
    });
})();
