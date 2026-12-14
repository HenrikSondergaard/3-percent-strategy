/// <reference path="../pb_data/types.d.ts" />
// Only serve what the page needs. SITE_DIR is a git checkout, so an allow-list keeps
// everything else in it (scripts, .git, any stray env file) off the web.
routerUse((e) => {
  const path = e.request.url.path
  const viaTunnel = e.request.header.get("CF-Connecting-IP") !== ""
  const allowed = path === "/" || path === "/index.html"
    || path === "/config.js"                      // Firebase config; goes when Firebase does
    || path === "/data/calendar.json"
    || /^\/vendor\/[\w.-]+\.js$/.test(path)
    || path.startsWith("/api/")
    || (path.startsWith("/_/") && !viaTunnel)      // admin UI: from the server only
  if (!allowed) throw new NotFoundError()
  if (!path.startsWith("/api/") && !path.startsWith("/_/")) {
    e.response.header().set("Cache-Control", "no-cache")   // deploys show up on next load
  }
  return e.next()
})
