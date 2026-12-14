#!/usr/bin/env python3
"""Source-agnostic storage layer + the canonical options schema.

Both data fetchers import from here so the documents they write are byte-for-byte
identical regardless of the source (Tradier or IBKR). The frontend (index.html)
therefore never needs to know which feed produced the data.

Documents (read by index.html):
    expirations         -> { expirations: [...], fetched_at }
    vix                 -> { vix, vix_change_pct, fetched_at }
    chain-<YYYY-MM-DD>  -> { spot, expiration, ttm, fetched_at, rows: [...] }
    gex                 -> { fetched_at, spot, ready, net_gex, flip, call_wall, put_wall,
                             strikes: [...], profile: [...], ... } (gex_service.py)

They live in PocketBase (collection `live`, one record per document) and, while we move
off Firebase, in Firestore too. STORE_BACKENDS picks where to write, comma-separated:
"pocketbase", "firestore" or both. Default: firestore, plus pocketbase once it is set up.

Each row:  { strike, call: <opt|null>, put: <opt|null> }
Each opt:  { bid, ask, last, volume, oi, iv (pct), delta, itm }
"""

import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

PB_ENV_FILE = Path(__file__).with_name("pocketbase.env")


def now_iso() -> str:
    """Current UTC time as an RFC 3339 string (the `fetched_at` value)."""
    return datetime.now(timezone.utc).isoformat()


# ── Schema helpers ───────────────────────────────────────────────────────────
def safe_float(v, default=None):
    """Cast to float rounded to 4 decimals; None/NaN/garbage -> default."""
    if v is None:
        return default
    try:
        val = float(v)
        if val != val:  # NaN
            return default
        return round(val, 4)
    except (ValueError, TypeError):
        return default


def itm_flag(strike, spot, is_call: bool) -> bool:
    """In-the-money test. Falls back to False when spot/strike is unknown."""
    if strike is None or spot is None:
        return False
    return bool((strike < spot) if is_call else (strike > spot))


def option_dict(*, bid, ask, last, volume, oi, iv_pct, delta, itm) -> dict:
    """Build one option leg in the canonical schema.

    Callers pass already-extracted values; `iv_pct` is implied volatility as a
    percentage (e.g. 14.23), not a fraction. Mirrors the original Tradier
    transform exactly: bid/ask/last/delta rounded to 4 dp, volume/oi default 0,
    iv rounded to 2 dp.
    """
    return {
        "bid": safe_float(bid),
        "ask": safe_float(ask),
        "last": safe_float(last),
        "volume": safe_float(volume, 0),
        "oi": safe_float(oi, 0),
        "iv": round(iv_pct, 2) if iv_pct else None,
        "delta": safe_float(delta),
        "itm": bool(itm),
    }


def approx_spot(call_last_by_strike: dict, put_last_by_strike: dict):
    """Estimate spot via put-call parity midpoint when no quote is available.

    Args are {strike: last_price} maps for calls and puts. Returns the median of
    (strike + call_last - put_last) over shared strikes, or the middle strike as a
    last resort.
    """
    mids = []
    for strike in set(call_last_by_strike) & set(put_last_by_strike):
        c_last = safe_float(call_last_by_strike[strike])
        p_last = safe_float(put_last_by_strike[strike])
        if c_last is not None and p_last is not None:
            mids.append(strike + c_last - p_last)
    if not mids:
        all_strikes = sorted(set(call_last_by_strike) | set(put_last_by_strike))
        return all_strikes[len(all_strikes) // 2] if all_strikes else None
    mids.sort()
    return round(mids[len(mids) // 2], 2)


def ttm_years(expiration: str) -> float:
    """Time-to-maturity in years for a YYYY-MM-DD expiration (floored > 0)."""
    exp_date = datetime.strptime(expiration, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    secs = (exp_date - datetime.now(timezone.utc)).total_seconds()
    return max(secs / (365.25 * 86400), 1e-6)


def build_chain_doc(expiration: str, spot, rows: list[dict]) -> dict:
    """Wrap rows into a chain document."""
    return {
        "fetched_at": now_iso(),
        "spot": spot,
        "expiration": expiration,
        "ttm": round(ttm_years(expiration), 6),
        "rows": rows,
    }


# ── Storage backends ─────────────────────────────────────────────────────────
def read_env_file(path: Path) -> dict:
    """KEY=value lines of an env file; {} if it doesn't exist."""
    if not path.exists():
        return {}
    pairs = (line.split("=", 1) for line in path.read_text().splitlines()
             if "=" in line and not line.lstrip().startswith("#"))
    return {k.strip(): v.strip() for k, v in pairs}


def load_pb_env() -> dict:
    """PocketBase settings: pocketbase.env, overridden by the environment. The address
    follows the port Docker publishes it on (PB_PORT in .env) unless PB_URL is set."""
    env = {**read_env_file(PB_ENV_FILE), **os.environ}
    port = env.get("PB_PORT") or read_env_file(PB_ENV_FILE.with_name(".env")).get("PB_PORT")
    env.setdefault("PB_URL", f"http://127.0.0.1:{port or 8090}")
    return env


class PocketBase:
    """Writes documents to the local PocketBase as the `services` account."""

    name = "pocketbase"
    TIMEOUT = 5      # seconds; it's on this machine, and the feed must not stall on it

    def __init__(self, url: str, email: str, password: str):
        import requests
        self.url, self.email, self.password = url.rstrip("/"), email, password
        self.http = requests.Session()

    def _login(self):
        self.http.headers.pop("Authorization", None)     # a stale token fails the login too
        r = self.http.post(f"{self.url}/api/collections/services/auth-with-password",
                           json={"identity": self.email, "password": self.password},
                           timeout=self.TIMEOUT)
        r.raise_for_status()
        self.http.headers["Authorization"] = r.json()["token"]

    def _call(self, method: str, path: str, **kw):
        """One request, signing in first if needed and again if the token has expired."""
        if "Authorization" not in self.http.headers:
            self._login()
        url = f"{self.url}/api/collections/live/records{path}"
        r = self.http.request(method, url, timeout=self.TIMEOUT, **kw)
        if r.status_code == 401:
            self._login()
            r = self.http.request(method, url, timeout=self.TIMEOUT, **kw)
        return r

    def put(self, doc_id: str, doc: dict):
        r = self._call("PATCH", f"/{doc_id}", json={"data": doc})
        if r.status_code == 404:
            r = self._call("POST", "", json={"id": doc_id, "data": doc})
        r.raise_for_status()

    def chain_ids(self) -> list[str]:
        r = self._call("GET", "", params={"fields": "id", "perPage": 500,
                                          "filter": 'id ~ "chain-%"'})
        r.raise_for_status()
        return [x["id"] for x in r.json()["items"]]

    def delete(self, doc_id: str):
        self._call("DELETE", f"/{doc_id}").raise_for_status()


class Firestore:
    """The Firebase layout: chains/<date> for chains, meta/<name> for the rest."""

    name = "firestore"

    def __init__(self):
        self.db = _firestore_client()

    def _ref(self, doc_id: str):
        if doc_id.startswith("chain-"):
            return self.db.collection("chains").document(doc_id.removeprefix("chain-"))
        return self.db.collection("meta").document(doc_id)

    def put(self, doc_id: str, doc: dict):
        self._ref(doc_id).set(doc)

    def chain_ids(self) -> list[str]:
        return [f"chain-{d.id}" for d in self.db.collection("chains").stream()]

    def delete(self, doc_id: str):
        self._ref(doc_id).delete()


class Store:
    """Writes to every configured backend. One backend being down must not stop the
    others, so errors are logged and only raised when nothing could be written."""

    LOG_EVERY = 60   # seconds between repeated error lines per backend

    def __init__(self, backends: list):
        self.backends = backends
        self._logged: dict[str, float] = {}

    def _each(self, action):
        errors = []
        for b in self.backends:
            try:
                action(b)
                if self._logged.pop(b.name, None):
                    print(f"  {b.name}: writing again", flush=True)
            except Exception as e:
                errors.append(e)
                if time.monotonic() - self._logged.get(b.name, -self.LOG_EVERY) >= self.LOG_EVERY:
                    self._logged[b.name] = time.monotonic()
                    print(f"  {b.name}: write failed: {e}", flush=True)
        if len(errors) == len(self.backends):
            raise errors[-1]

    def put(self, doc_id: str, doc: dict):
        self._each(lambda b: b.put(doc_id, doc))

    def keep_chains(self, keep: set[str]):
        def clean(b):
            for doc_id in b.chain_ids():
                if doc_id not in keep:
                    b.delete(doc_id)
                    print(f"  Removed stale {doc_id} ({b.name})", flush=True)
        self._each(clean)


def init_store() -> Store:
    """Connect to the backends in STORE_BACKENDS (see the module docstring)."""
    env = load_pb_env()
    default = "firestore,pocketbase" if env.get("PB_WRITER_PASSWORD") else "firestore"
    names = [n.strip() for n in env.get("STORE_BACKENDS", default).split(",") if n.strip()]
    backends = []
    for name in names:
        if name == "firestore":
            backends.append(Firestore())
        elif name == "pocketbase":
            if not env.get("PB_WRITER_PASSWORD"):
                sys.exit("PocketBase is not set up: run pb_admin.py setup")
            backends.append(PocketBase(env["PB_URL"],
                                       env["PB_WRITER_EMAIL"], env["PB_WRITER_PASSWORD"]))
        else:
            sys.exit(f"Unknown backend in STORE_BACKENDS: {name}")
    print(f"Writing to {', '.join(b.name for b in backends)}", flush=True)
    return Store(backends)


def _firestore_client():
    """Firestore client from GOOGLE_APPLICATION_CREDENTIALS (service-account JSON) when
    set, otherwise application-default credentials."""
    try:
        import firebase_admin
        from firebase_admin import credentials, firestore
    except ImportError:
        sys.exit("Missing dependency: pip install firebase-admin")

    if not firebase_admin._apps:
        cred_path = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
        if cred_path and os.path.exists(cred_path):
            cred = credentials.Certificate(cred_path)
        else:
            cred = credentials.ApplicationDefault()
        firebase_admin.initialize_app(cred)
    return firestore.client()


def write_chain(store: Store, chain: dict):
    store.put(f"chain-{chain['expiration']}", chain)


def write_expirations(store: Store, expirations: list[str]):
    store.put("expirations", {"expirations": expirations, "fetched_at": now_iso()})


def write_vix(store: Store, vix: dict):
    store.put("vix", vix)


def write_gex(store: Store, doc: dict):
    store.put("gex", doc)


def cleanup_stale(store: Store, keep: set[str]):
    """Delete chains we no longer maintain (expired / outside the window)."""
    store.keep_chains({f"chain-{d}" for d in keep})
