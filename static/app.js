/* Dropzone - small, dependency-free. Everything here is an enhancement:
   the pages still work (filter aside) with JavaScript off. */
(function () {
  "use strict";

  // ---- filter -----------------------------------------------------------
  var filter = document.getElementById("filter");
  var rows = Array.prototype.slice.call(document.querySelectorAll(".file"));
  var count = document.getElementById("count");
  var none = document.getElementById("nomatch");

  function plural(n) { return n + (n === 1 ? " file" : " files"); }

  function applyFilter() {
    var q = filter ? filter.value.trim().toLowerCase() : "";
    var shown = 0;
    rows.forEach(function (r) {
      var hit = !q || r.getAttribute("data-name").toLowerCase().indexOf(q) !== -1;
      r.hidden = !hit;
      if (hit) shown++;
    });
    if (count) count.textContent = q ? shown + " of " + plural(rows.length) : plural(rows.length);
    if (none) none.hidden = shown !== 0 || rows.length === 0;
  }

  if (filter) filter.addEventListener("input", applyFilter);

  // ---- two-step delete (replaces confirm() dialogs) ---------------------
  document.querySelectorAll("form[data-delete]").forEach(function (form) {
    var btn = form.querySelector("button");
    var timer = null;
    var label = btn.textContent;

    function disarm() {
      btn.classList.remove("armed");
      btn.textContent = label;
      timer = null;
    }

    form.addEventListener("submit", function (e) {
      if (timer) { clearTimeout(timer); return; }   // second click: let it through
      e.preventDefault();
      btn.classList.add("armed");
      btn.textContent = "Confirm";
      timer = setTimeout(disarm, 3500);
    });
  });

  // ---- disk meter (width set here because inline styles are blocked by CSP) ----
  document.querySelectorAll("[data-pct]").forEach(function (el) {
    el.style.width = el.getAttribute("data-pct") + "%";
  });

  // ---- upload -----------------------------------------------------------
  var form = document.getElementById("upform");
  if (!form) return;

  var drop = document.getElementById("drop");
  var input = document.getElementById("files");
  var pick = document.getElementById("pick");
  var progress = document.getElementById("progress");
  var bar = document.getElementById("bar");
  var what = document.getElementById("what");
  var pct = document.getElementById("pct");
  var error = document.getElementById("uperr");
  var maxBytes = parseInt(form.getAttribute("data-max-mb"), 10) * 1024 * 1024;
  var busy = false;

  function size(n) {
    var u = ["B", "KB", "MB", "GB"], i = 0;
    while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
    return (i ? n.toFixed(1) : n) + " " + u[i];
  }

  function fail(text) {
    busy = false;
    progress.hidden = true;
    error.textContent = text;
    error.hidden = false;
  }

  function send(list) {
    if (busy || !list.length) return;
    error.hidden = true;

    var total = 0;
    var fd = new FormData();
    for (var i = 0; i < list.length; i++) {
      total += list[i].size;
      fd.append("files", list[i]);
    }
    if (maxBytes && total > maxBytes) {
      return fail("That is " + size(total) + ". The limit is " + size(maxBytes) + " per upload.");
    }

    busy = true;
    what.textContent = list.length === 1 ? list[0].name : list.length + " files, " + size(total);
    pct.textContent = "0%";
    bar.style.width = "0";
    progress.hidden = false;

    var xhr = new XMLHttpRequest();
    xhr.open("POST", form.getAttribute("action"));
    xhr.setRequestHeader("X-Requested-With", "xhr");

    xhr.upload.onprogress = function (e) {
      if (!e.lengthComputable) return;
      var p = Math.round((e.loaded / e.total) * 100);
      bar.style.width = p + "%";
      pct.textContent = p + "%";
    };
    xhr.onload = function () {
      if (xhr.status >= 200 && xhr.status < 300) { location.reload(); }
      else { fail("Upload failed (" + xhr.status + "). Reload the page and try again."); }
    };
    xhr.onerror = function () { fail("Upload failed. The connection dropped or the file was too large."); };
    xhr.send(fd);
  }

  pick.addEventListener("click", function () { input.click(); });
  input.addEventListener("change", function () { send(input.files); input.value = ""; });

  ["dragenter", "dragover"].forEach(function (t) {
    drop.addEventListener(t, function (e) { e.preventDefault(); drop.classList.add("over"); });
  });
  ["dragleave", "drop"].forEach(function (t) {
    drop.addEventListener(t, function (e) { e.preventDefault(); drop.classList.remove("over"); });
  });
  drop.addEventListener("drop", function (e) { send(e.dataTransfer.files); });

  // dropping a file anywhere else on the page must not navigate away to it
  window.addEventListener("dragover", function (e) { e.preventDefault(); });
  window.addEventListener("drop", function (e) { e.preventDefault(); });
})();
