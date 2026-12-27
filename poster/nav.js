// One top bar for every Poster page: logo, the same menu, and each page's own buttons on the right.
// The page's campaign tabs (Posting, Stories) stay underneath as a second row.
(function () {
  var EB = "https://edit-board-production.up.railway.app";
  var LINKS = [["Home", "/"], ["Posting", "/post"], ["Calendar", "/calendar"], ["Stories", "/stories"], ["Variations", "/variations"], ["Edit board", EB]];
  var p = location.pathname.replace(/\/+$/, "") || "/";
  var here = p === "/" ? "/" : "/" + p.split("/")[1];
  var head = document.body.querySelector("header");
  if (!head || head.querySelector(".mainbar")) return;
  var inner = head.firstElementChild && /top-in|ptop-in/.test(head.firstElementChild.className) ? head.firstElementChild : head;

  var bar = document.createElement("div");
  bar.className = "mainbar";
  var brand = document.createElement("a");
  brand.className = "brand"; brand.href = "/"; brand.innerHTML = '<i aria-hidden="true"></i>Poster';
  var nav = document.createElement("nav");
  nav.className = "mainnav"; nav.setAttribute("aria-label", "Pages");
  LINKS.forEach(function (l) {
    var a = document.createElement("a");
    a.href = l[1]; a.textContent = l[0];
    if (l[1] === here) a.setAttribute("aria-current", "page");
    nav.appendChild(a);
  });
  var right = document.createElement("div");
  right.className = "mainright";
  bar.appendChild(brand); bar.appendChild(nav); bar.appendChild(right);

  // move the page's own buttons (Zernio status, day/night, refresh, settings) to the right corner
  Array.prototype.slice.call(inner.children).forEach(function (el) {
    if (el.matches(".mark, .pmark, .logo")) { el.remove(); return; }
    if (el.matches("#tabs, #ptabs, nav.tabs, nav.ptabs")) return;
    if (el.tagName === "SPAN" && !el.textContent.trim() && !el.children.length) { el.remove(); return; }
    right.appendChild(el);
  });
  // online (not on the Mac): a Log out button, and no "open folder" buttons
  if (!/^(127\.0\.0\.1|localhost)$/.test(location.hostname)) {
    document.documentElement.classList.add("online");
    var lo = document.createElement("button");
    lo.type = "button"; lo.className = "logoutbtn"; lo.textContent = "Log out";
    lo.onclick = function () { fetch("/logout", {method: "POST"}).then(function () { location.href = "/login"; }); };
    right.appendChild(lo);
  }
  // while videos upload, leaving would stop them: open the other page in a new tab instead
  nav.addEventListener("click", function (e) {
    var a = e.target.closest("a");
    if (!a || a.target || a.getAttribute("aria-current")) return;
    if (window.posterBusy && window.posterBusy()) {
      e.preventDefault();
      window.open(a.href, "_blank");
    }
  });
  head.insertBefore(bar, head.firstChild);
  head.classList.add("has-mainbar");
})();

// keep day/night the same on both sites: links to the Edit board carry the current look
document.addEventListener("click", function (e) {
  var a = e.target.closest && e.target.closest("a[href]");
  if (!a || a.href.indexOf("https://edit-board-production.up.railway.app") !== 0) return;
  var u = new URL(a.href); u.searchParams.set("look", document.documentElement.dataset.theme === "dark" ? "night" : "day"); a.href = u.toString();
}, true);
// phone: keep the current page link in view in the swipeable row
setTimeout(function () { try { var n = document.querySelector(".mainnav"), c = n && n.querySelector("a[aria-current]"); if (n && c && n.scrollWidth > n.clientWidth) n.scrollLeft = c.offsetLeft - n.clientWidth / 2 + c.offsetWidth / 2; } catch (e) {} }, 300);
