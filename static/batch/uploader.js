/*
 * Chunked, resumable upload for the batch import page.
 *
 * The file goes up in pieces (BATCH_CHUNK_MB each), so it isn't limited by
 * the web server's request size. Every request is retried with a growing
 * wait, and if the browser is offline the upload waits for the connection.
 * If the page is closed, choosing the same file again resumes where it
 * stopped. If the web server refuses a piece as too large (or drops the
 * connection on big pieces), smaller pieces are used and remembered.
 *
 * Each run of the upload has its own token. Stop, Carry on and choosing a
 * new file end the current run, and a run that has ended never touches the
 * page again, so two uploads can't run at once.
 *
 * Without this script (or without fetch), the form posts the file normally.
 */
(function () {
    "use strict";

    var form = document.querySelector("form.upload-form[data-start-url]");
    if (!form || !window.fetch || !window.FormData || !window.AbortController || !Blob.prototype.slice) {
        return;
    }

    var input = form.querySelector("input[type=file]");
    var submit = form.querySelector("button[type=submit]");
    var panel = document.getElementById("batch-upload-progress");
    var bar = panel.querySelector("progress");
    var detail = panel.querySelector(".upload-detail");
    var live = panel.querySelector(".upload-live");
    var stopButton = panel.querySelector(".upload-stop");
    var retryButton = panel.querySelector(".upload-retry");
    var pageCsrf = form.querySelector("input[name=csrfmiddlewaretoken]").value;
    var startUrl = form.dataset.startUrl;
    var chunkUrl = form.dataset.chunkUrl;
    var finishUrl = form.dataset.finishUrl;
    var placeholder = "00000000-0000-0000-0000-000000000000";
    var maxTries = 8;
    var minChunk = 256 * 1024;
    var keyPrefix = "batch-upload:";
    var keepDays = 3;

    var run = null;    // The current run: { token, controller, ... }
    var upload = null; // What we know about the upload in progress.

    // Storage that never throws (storage can be disabled or full).

    var store = {
        get: function (key) {
            try { return window.localStorage.getItem(key); } catch (e) { return null; }
        },
        set: function (key, value) {
            try { window.localStorage.setItem(key, value); } catch (e) { /* not available */ }
        },
        remove: function (key) {
            try { window.localStorage.removeItem(key); } catch (e) { /* not available */ }
        },
        prune: function () {
            // Forget uploads started more than keepDays ago: the server has
            // deleted them by then anyway.
            try {
                var cutoff = Date.now() - keepDays * 24 * 60 * 60 * 1000;
                for (var i = window.localStorage.length - 1; i >= 0; i--) {
                    var key = window.localStorage.key(i);
                    if (key && key.indexOf(keyPrefix) === 0) {
                        var saved = JSON.parse(window.localStorage.getItem(key) || "{}");
                        if (!saved.at || saved.at < cutoff) { window.localStorage.removeItem(key); }
                    }
                }
            } catch (e) { /* not available */ }
        },
    };

    function urlFor(template, id) {
        return template.replace(placeholder, id);
    }

    function storageKey(file) {
        return keyPrefix + location.pathname + ":" + file.name + ":" + file.size + ":" + file.lastModified;
    }

    // Logging in again (in another tab) gives a new CSRF token, so read the
    // cookie on every request. The page's token is the fallback, for
    // installs whose CSRF cookie scripts can't read.
    function csrfToken() {
        var match = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]+)/);
        return match ? decodeURIComponent(match[1]) : pageCsrf;
    }

    // A smaller piece size is remembered only after the web server refused
    // a piece as too large (413), and only for keepDays. Pieces made smaller
    // because of a flaky connection are for this upload only.
    function savedChunkSize() {
        var saved = null;
        try { saved = JSON.parse(store.get(keyPrefix + "chunk-size") || "null"); } catch (e) { saved = null; }
        if (!saved || typeof saved !== "object" || !saved.size || !saved.at) { return null; }
        if (saved.at < Date.now() - keepDays * 24 * 60 * 60 * 1000) { return null; }
        return saved.size >= minChunk ? saved.size : null;
    }

    function sizeText(bytes) {
        if (bytes < 1024 * 1024) { return Math.max(bytes ? 1 : 0, Math.round(bytes / 1024)) + " KB"; }
        return (bytes / (1024 * 1024)).toFixed(bytes < 10 * 1024 * 1024 ? 1 : 0) + " MB";
    }

    function duration(seconds) {
        if (!isFinite(seconds) || seconds < 0) { return ""; }
        if (seconds < 60) { var s = Math.ceil(seconds); return s + " second" + (s === 1 ? "" : "s"); }
        var minutes = Math.round(seconds / 60);
        return minutes + " minute" + (minutes === 1 ? "" : "s");
    }

    function announce(text) { live.textContent = text; }
    function show(text) { detail.textContent = text; }

    function setBusy(busy) {
        form.classList.toggle("is-uploading", busy);
        input.disabled = busy;
        submit.disabled = busy;
        stopButton.hidden = !busy;
        if (busy) { retryButton.hidden = true; }
    }

    function focus(element) {
        if (element && !element.hidden) { element.focus(); }
    }

    function isCurrent(token) {
        return run && run.token === token && !run.stopped;
    }

    // Requests. Every response becomes { status, body }; a redirect (the
    // session expired and we were sent to the login page) or a reply that
    // isn't JSON is reported as such, never mistaken for success.

    function post(url, fields, signal) {
        var csrf = csrfToken();
        var data = new FormData();
        data.append("csrfmiddlewaretoken", csrf);
        Object.keys(fields).forEach(function (key) { data.append(key, fields[key]); });
        return fetch(url, {
            method: "POST",
            body: data,
            credentials: "same-origin",
            headers: { "X-CSRFToken": csrf, "X-Requested-With": "fetch" },
            redirect: "manual",
            signal: signal,
        }).then(function (response) {
            if (response.type === "opaqueredirect" || response.redirected ||
                    response.status === 401 || response.status === 403) {
                throw { permanent: true, loggedOut: true };
            }
            var json = (response.headers.get("Content-Type") || "").indexOf("application/json") !== -1;
            if (!json) {
                return { status: response.status, body: {} };
            }
            return response.json().catch(function () { return {}; }).then(function (body) {
                return { status: response.status, body: body };
            });
        });
    }

    var LOGGED_OUT = "You've been logged out, so the upload has stopped. Log in again in another tab, then press Carry on. If that doesn't work, reload this page and choose the same file: the upload carries on from where it stopped.";

    // Waiting between tries.

    function waitSeconds(token, seconds, reason) {
        return new Promise(function (resolve) {
            var left = seconds;
            function tick() {
                if (!isCurrent(token)) { return resolve(false); }
                if (left <= 0) { return resolve(true); }
                show(reason + " Trying again in " + left + (left === 1 ? " second…" : " seconds…"));
                left -= 1;
                setTimeout(tick, 1000);
            }
            announce(reason + " Trying again in " + seconds + " seconds.");
            tick();
        });
    }

    function waitForOnline(token) {
        if (navigator.onLine !== false) { return Promise.resolve(true); }
        show("You're offline. The upload will carry on when you're back online.");
        announce("You're offline. The upload is paused.");
        return new Promise(function (resolve) {
            function back() {
                window.removeEventListener("online", back);
                clearInterval(check);
                resolve(isCurrent(token));
            }
            var check = setInterval(function () { if (!isCurrent(token)) { back(); } }, 1000);
            window.addEventListener("online", back);
        });
    }

    // Send a request, retrying network failures and server errors with a
    // growing wait. attempt() returns a promise of { status, body }.
    function withRetries(token, attempt, onNetworkFailure) {
        var tries = 0;
        function go() {
            return attempt().then(function (result) {
                if (result.status >= 500) { throw { serverError: true }; }
                return result;
            }).catch(function (error) {
                if (!isCurrent(token) || (error && error.permanent)) { throw error; }
                if (error && error.name === "AbortError") { throw { stopped: true }; }
                tries += 1;
                if (onNetworkFailure && !error.serverError) { onNetworkFailure(tries); }
                if (tries > maxTries) {
                    throw { permanent: true, message: "The upload stopped because the connection keeps failing." };
                }
                var reason = error && error.serverError ? "The server had a problem." : "The connection failed.";
                return waitForOnline(token)
                    .then(function (ok) { return ok && waitSeconds(token, Math.min(30, Math.pow(2, tries)), reason); })
                    .then(function (ok) {
                        if (!ok) { throw { stopped: true }; }
                        return go();
                    });
            });
        }
        return go();
    }

    function progress() {
        var done = upload.received;
        var total = upload.file.size;
        bar.max = total || 1;
        bar.value = done;
        var elapsed = (Date.now() - upload.startedAt) / 1000;
        var rate = elapsed > 1 ? (done - upload.startedFrom) / elapsed : 0;
        var percent = total ? Math.floor(done * 100 / total) : 100;
        var text = sizeText(done) + " of " + sizeText(total) + " (" + percent + "%)";
        if (rate > 0 && done < total) { text += ", about " + duration((total - done) / rate) + " left"; }
        show(text);
        var step = Math.floor(percent / 10);
        if (step > upload.announced) {
            upload.announced = step;
            announce("Uploaded " + step * 10 + "%.");
        }
    }

    function sendChunks(token) {
        if (!isCurrent(token)) { return Promise.reject({ stopped: true }); }
        if (upload.received >= upload.file.size) { return Promise.resolve(); }
        var offset = upload.received;
        return withRetries(token, function () {
            // Sliced on each try, so a retry after shrink() sends a smaller piece.
            var piece = upload.file.slice(offset, Math.min(offset + upload.chunkSize, upload.file.size));
            return post(urlFor(chunkUrl, upload.id), { offset: offset, chunk: piece }, run.controller.signal);
        }, function (tries) {
            // Some web servers drop the connection on a piece that's too big,
            // instead of answering 413. After two failures, try smaller ones.
            if (tries >= 2 && upload.chunkSize > minChunk) { shrink(false); }
        }).then(function (result) {
            if (!isCurrent(token)) { throw { stopped: true }; }
            var received = result.body.received;
            if ((result.status === 200 || result.status === 409) && typeof received === "number") {
                // A 409 says where the server's copy really ends (for example
                // after a retried piece had in fact arrived): carry on there.
                upload.received = received;
                progress();
                return sendChunks(token);
            }
            if (result.status === 413 && upload.chunkSize > minChunk) {
                shrink(true);
                return sendChunks(token);
            }
            if (result.status === 413) {
                throw { permanent: true, message: "The web server won't accept even small pieces of the file. Ask your Janeway administrator to raise its upload limit (nginx client_max_body_size)." };
            }
            if (result.body.gone) {
                store.remove(upload.key);
                upload.received = 0;
                throw { permanent: true, gone: true, message: result.body.error };
            }
            throw { permanent: true, message: result.body.error || "The upload was refused." };
        });
    }

    function shrink(remember) {
        upload.chunkSize = Math.max(minChunk, Math.floor(upload.chunkSize / 2));
        if (remember) {
            store.set(keyPrefix + "chunk-size", JSON.stringify({ size: upload.chunkSize, at: Date.now() }));
        }
    }

    function goTo(url) {
        store.remove(upload.key);
        window.removeEventListener("beforeunload", warnOnLeave);
        window.location.href = url;
    }

    function finish(token) {
        show("Upload complete. Starting the check…");
        announce("Upload complete. Starting the check.");
        return withRetries(token, function () {
            return post(urlFor(finishUrl, upload.id), {}, run.controller.signal);
        }).then(function (result) {
            if (result.status === 200 && result.body.url) {
                goTo(result.body.url);
                return;
            }
            if (result.body.gone) {
                store.remove(upload.key);
                upload.received = 0;  // Nothing is left to carry on from.
                throw { permanent: true, gone: true, message: result.body.error };
            }
            throw { permanent: true, message: result.body.error || "The upload finished, but the check couldn't be started. Press Carry on to try again." };
        });
    }

    function warnOnLeave(event) {
        event.preventDefault();
        event.returnValue = "";
    }

    function begin(file) {
        if (run) { run.stopped = true; run.controller.abort(); }
        var token = {};
        run = { token: token, controller: new AbortController(), stopped: false };
        var key = storageKey(file);
        // Stopped while the last request (finish) was on its way: the whole
        // file is on the server, so just finish again (it's safe to repeat).
        var finishing = upload && upload.key === key && upload.id &&
            upload.received >= file.size && file.size > 0 ? upload : null;
        upload = finishing || { file: file, key: key, id: null, received: 0, announced: 0, chunkSize: null };

        setBusy(true);
        panel.hidden = false;
        bar.removeAttribute("value");
        show("Starting the upload…");
        focus(stopButton);
        window.addEventListener("beforeunload", warnOnLeave);

        var saved = null;
        try { saved = JSON.parse(store.get(key) || "null"); } catch (e) { saved = null; }

        if (finishing) {
            setTimeout(function () { finishOnly(token); }, 0);
            return;
        }

        withRetries(token, function () {
            var fields = {
                filename: file.name,
                size: file.size,
                resume: (saved && saved.id) || "",
            };
            form.querySelectorAll("[data-option]").forEach(function (el) {
                if (el.type === "checkbox") {
                    if (el.checked) { fields[el.name] = "1"; }
                } else if (el.value) {
                    fields[el.name] = el.value;
                }
            });
            return post(startUrl, fields, run.controller.signal);
        }).then(function (result) {
            if (!isCurrent(token)) { throw { stopped: true }; }
            if (result.status === 200 && result.body.url) {
                // This file was already uploaded and is being checked.
                goTo(result.body.url);
                throw { stopped: true };
            }
            if (result.status !== 200 || !result.body.id) {
                // Refused (the wrong kind of file, too big, no space left):
                // carrying on would only be refused again.
                throw { permanent: true, refused: result.status === 400, message: result.body.error || "The upload couldn't be started." };
            }
            upload.id = result.body.id;
            upload.received = result.body.received || 0;
            upload.chunkSize = Math.min(result.body.chunk_size, savedChunkSize() || result.body.chunk_size);
            upload.startedFrom = upload.received;
            upload.startedAt = Date.now();
            upload.announced = file.size ? Math.floor(upload.received * 10 / file.size) : 0;
            store.set(key, JSON.stringify({ id: upload.id, at: Date.now() }));
            announce(upload.received > 0
                ? "Carrying on from " + sizeText(upload.received) + "."
                : "Uploading " + file.name + ".");
            progress();
            return sendChunks(token);
        }).then(function () {
            if (!isCurrent(token)) { throw { stopped: true }; }
            return finish(token);
        }).catch(function (error) { failed(token, error); });
    }

    function finishOnly(token) {
        finish(token).catch(function (error) { failed(token, error); });
    }

    function failed(token, error) {
        if (!run || run.token !== token) { return; }  // A newer run owns the page.
        // Stopped by the user: the Stop button has already said so, and
        // this is just the aborted request failing.
        if (run.stopped || (error && error.stopped)) { return; }
        window.removeEventListener("beforeunload", warnOnLeave);
        var message = error && error.loggedOut ? LOGGED_OUT
            : (error && error.message) || "The upload failed.";
        if (upload.received > 0 && !(error && (error.loggedOut || error.gone))) {
            message += " " + sizeText(upload.received) + " arrived safely: press Carry on to continue from there.";
        }
        stopped(message, !(error && error.refused));
    }

    function stopped(message, canCarryOn) {
        run.stopped = true;
        setBusy(false);
        retryButton.hidden = canCarryOn === false;
        show(message);
        announce(message);
        if (canCarryOn === false) {
            input.focus();
        } else {
            focus(retryButton);
        }
    }

    form.addEventListener("submit", function (event) {
        var file = input.files && input.files[0];
        if (!file) { return; }  // Let the browser say the field is required.
        event.preventDefault();
        begin(file);
    });

    stopButton.addEventListener("click", function () {
        if (!run || run.stopped) { return; }
        run.controller.abort();
        window.removeEventListener("beforeunload", warnOnLeave);
        stopped("Stopped at " + sizeText(upload.received) + ". Press Carry on, or choose the same file later, to continue from there.");
    });

    retryButton.addEventListener("click", function () {
        // Carry on with whatever file is chosen now: the same one resumes,
        // a different one starts afresh.
        var file = (input.files && input.files[0]) || (upload && upload.file);
        if (file) { begin(file); }
    });

    store.prune();
})();
