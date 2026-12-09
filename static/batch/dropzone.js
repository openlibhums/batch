/*
 * Drop area for the import page's file input.
 *
 * The real input stays in place, invisible, over the whole area, so clicking
 * anywhere opens the file picker and dropping anywhere chooses the file.
 * This script shows what's happening: highlighted while a file is dragged
 * over, then the chosen file's name and size. The title, "Choose a file",
 * is part of the input's accessible name, so it never changes. Without the
 * script, the plain file input shows instead.
 */
(function () {
    "use strict";

    var zone = document.querySelector(".batch .dropzone");
    if (!zone) { return; }
    var input = zone.querySelector("input[type=file]");
    var file = zone.querySelector(".dropzone-file");
    var idleText = file.textContent;

    zone.classList.add("is-enhanced");

    function size(bytes) {
        if (bytes < 1024 * 1024) { return Math.max(1, Math.round(bytes / 1024)) + " KB"; }
        return (bytes / (1024 * 1024)).toFixed(bytes < 10 * 1024 * 1024 ? 1 : 0) + " MB";
    }

    function showChosen() {
        var chosen = input.files && input.files[0];
        zone.classList.toggle("has-file", !!chosen);
        file.textContent = chosen ? "Chosen: " + chosen.name + " (" + size(chosen.size) + ")" : idleText;
    }

    function dragging(on) {
        zone.classList.toggle("is-dragover", on);
        if (on) {
            file.textContent = "Drop to choose this file";
        } else {
            showChosen();
        }
    }

    function hasFiles(event) {
        var types = event.dataTransfer && event.dataTransfer.types;
        return types && Array.prototype.indexOf.call(types, "Files") !== -1;
    }

    input.addEventListener("dragenter", function (event) {
        if (hasFiles(event)) { dragging(true); }
    });
    input.addEventListener("dragover", function (event) {
        if (hasFiles(event)) { dragging(true); }
    });
    input.addEventListener("dragleave", function () { dragging(false); });
    input.addEventListener("drop", function () {
        // The browser puts the dropped file into the input; "change" follows.
        zone.classList.remove("is-dragover");
    });
    input.addEventListener("change", showChosen);

    // A file dropped anywhere else would make the browser open it and leave
    // the page. Ignore those drops instead.
    window.addEventListener("dragover", function (event) {
        if (event.target !== input && hasFiles(event)) {
            event.preventDefault();
            event.dataTransfer.dropEffect = "none";
        }
    });
    window.addEventListener("drop", function (event) {
        if (event.target !== input && hasFiles(event)) { event.preventDefault(); }
    });

    showChosen();
})();
