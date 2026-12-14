/// <reference path="../pb_data/types.d.ts" />
// Accounts, live data and server settings. Runs once, when the database is created.
migrate((app) => {
  // ── Team members. Accounts are managed with pb_admin.py; nobody can sign up, and
  // members can read only their own record.
  const users = app.findCollectionByNameOrId("users")
  users.listRule = "id = @request.auth.id"
  users.viewRule = "id = @request.auth.id"
  users.createRule = null
  users.updateRule = null
  users.deleteRule = null
  users.oauth2.enabled = false
  users.otp.enabled = false
  users.authAlert.enabled = false
  users.authToken.duration = 90 * 86400          // stay signed in, as with Firebase
  users.fields.getByName("password").min = 6     // Firebase's minimum, so passwords carry over
  // False until an admin has set the real password (imported accounts get a random one).
  users.fields.add(new BoolField({ name: "password_set", hidden: true }))
  app.save(users)

  // ── The data services (IBKR feed, GEX) sign in here: they can write live data and
  // nothing else.
  const services = new Collection({
    type: "auth",
    name: "services",
    listRule: null, viewRule: null, createRule: null, updateRule: null, deleteRule: null,
  })
  services.authAlert.enabled = false
  app.save(services)

  // ── Live data: one record per document, replaced in place. The id is the document's
  // name ("vix", "expirations", "gex", "chain-2026-12-18") and `data` its content.
  const read = "@request.auth.collectionName = 'users' || @request.auth.collectionName = 'services'"
  const write = "@request.auth.collectionName = 'services'"
  const live = new Collection({
    type: "base",
    name: "live",
    listRule: read, viewRule: read,
    createRule: write, updateRule: write, deleteRule: write,
    fields: [
      { name: "id", type: "text", primaryKey: true, required: true, system: true,
        min: 1, max: 40, pattern: "^[a-z0-9-]+$" },
      { name: "data", type: "json", required: true, maxSize: 5000000 },
      { name: "updated", type: "autodate", onCreate: true, onUpdate: true },
    ],
  })
  app.save(live)

  // ── Settings
  const s = app.settings()
  s.meta.appName = "3% Strategy"
  s.logs.maxDays = 7
  s.logs.minLevel = 4                             // warnings and up: the feed writes every 5 s
  // The page is reached through a Cloudflare tunnel, which puts the visitor's address in
  // this header. Rate limits and the admin restriction below depend on it.
  s.trustedProxy.headers = ["CF-Connecting-IP"]
  // Admin login only from the server itself (Docker's private networks), never the web.
  const local = ["127.0.0.1", "172.16.0.0/12", "192.168.0.0/16"]
  s.superuserIPs = local
  s.rateLimits.enabled = true
  s.rateLimits.excludedIPs = local
  s.rateLimits.rules = [
    { label: "*:auth", audience: "", maxRequests: 10, duration: 60 },
    { label: "/api/", audience: "", maxRequests: 60, duration: 10 },
  ]
  app.save(s)
})
