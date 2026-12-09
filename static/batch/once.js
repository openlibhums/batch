/*
 * Forms marked data-once can only be sent once: the first submit disables
 * their buttons, so a double click doesn't apply, discard or export twice.
 * (The server also refuses the repeat; this just saves the confusing page.)
 */
(function () {
    "use strict";
    document.addEventListener("submit", function (event) {
        var form = event.target;
        if (!form.hasAttribute || !form.hasAttribute("data-once")) { return; }
        if (form.dataset.sent) {
            event.preventDefault();
            return;
        }
        form.dataset.sent = "1";
        // After this event, so the clicked button's value is still sent.
        setTimeout(function () {
            form.querySelectorAll("button[type=submit], input[type=submit]").forEach(function (button) {
                button.disabled = true;
                button.setAttribute("aria-disabled", "true");
            });
            form.setAttribute("aria-busy", "true");
        }, 0);
    }, true);

    // Back to this page from the next one: the browser may show it as it
    // was left, buttons disabled. Make them usable again.
    window.addEventListener("pageshow", function (event) {
        if (!event.persisted) { return; }
        document.querySelectorAll("form[data-once]").forEach(function (form) {
            delete form.dataset.sent;
            form.removeAttribute("aria-busy");
            form.querySelectorAll("button[type=submit], input[type=submit]").forEach(function (button) {
                button.disabled = false;
                button.removeAttribute("aria-disabled");
            });
        });
    });
})();
