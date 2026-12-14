#!/usr/bin/env python3
"""Set up PocketBase and manage the team's accounts. Run on the server.

    ./venv/bin/python pb_admin.py setup             start PocketBase, create its secrets
    ./venv/bin/python pb_admin.py import            copy the accounts over from Firebase
    ./venv/bin/python pb_admin.py passwords         type in the password of each account
    ./venv/bin/python pb_admin.py list              show accounts
    ./venv/bin/python pb_admin.py add EMAIL         new account (asks for a password)
    ./venv/bin/python pb_admin.py password EMAIL    change one password
    ./venv/bin/python pb_admin.py remove EMAIL      delete an account

Firebase can't hand out passwords, so imported accounts start with a random one that
nobody knows. `passwords` then asks for the real ones. Each is checked against Firebase
before it is saved, so people can sign in exactly as before. Nothing you type is shown on
screen, stored in the shell history or written to a file.
"""

import argparse
import getpass
import json
import os
import re
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import quote

from store import PB_ENV_FILE, load_pb_env, read_env_file

HERE = Path(__file__).parent
MIN_LENGTH = 6       # same as Firebase


class ApiError(Exception):
    def __init__(self, status: int, body: dict):
        self.status, self.body = status, body
        super().__init__(f"HTTP {status}: {body}")


def post_json(url: str, data=None, method="POST", token=None) -> dict:
    req = urllib.request.Request(url, method=method,
                                 data=None if data is None else json.dumps(data).encode(),
                                 headers={"Content-Type": "application/json"})
    if token:
        req.add_header("Authorization", token)
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            body = r.read()
            return json.loads(body) if body else {}
    except urllib.error.HTTPError as e:
        try:
            body = json.loads(e.read())
        except ValueError:
            body = {}
        raise ApiError(e.code, body) from None


class Admin:
    """PocketBase as the admin account in pocketbase.env."""

    def __init__(self):
        env = load_pb_env()
        if not env.get("PB_ADMIN_PASSWORD"):
            sys.exit("PocketBase is not set up yet. Run: pb_admin.py setup")
        self.env = env
        self.url = env["PB_URL"].rstrip("/")
        try:
            self.token = self.login("_superusers", env["PB_ADMIN_EMAIL"], env["PB_ADMIN_PASSWORD"])
        except OSError as e:
            sys.exit(f"Can't reach PocketBase at {self.url} ({e}). "
                     f"Is it running? docker compose ps pocketbase")

    def login(self, collection: str, email: str, password: str) -> str:
        return post_json(f"{self.url}/api/collections/{collection}/auth-with-password",
                         {"identity": email, "password": password})["token"]

    def records(self, collection: str, path="", data=None, method="GET") -> dict:
        return post_json(f"{self.url}/api/collections/{collection}/records{path}",
                         data, method, self.token)

    def users(self) -> list[dict]:
        return self.records("users", "?perPage=200&sort=email")["items"]

    def user(self, email: str) -> dict:
        for u in self.users():
            if u["email"].lower() == email.lower():
                return u
        sys.exit(f"No account with the address {email}. See: pb_admin.py list")

    def create(self, email: str, password: str, password_set: bool):
        self.records("users", data={"email": email, "password": password,
                                    "passwordConfirm": password, "verified": True,
                                    "password_set": password_set}, method="POST")

    def set_password(self, user: dict, password: str):
        self.records("users", "/" + quote(user["id"]),
                     {"password": password, "passwordConfirm": password,
                      "password_set": True}, "PATCH")
        self.login("users", user["email"], password)     # prove that it works


# ── Firebase (only needed until the move is done) ────────────────────────────
def firebase_api_key() -> str | None:
    """The public web API key from config.js."""
    config = HERE / "config.js"
    m = re.search(r"apiKey:\s*[\"']([^\"']+)", config.read_text()) if config.exists() else None
    return m and m[1]


def check_in_firebase(email: str, password: str) -> bool | None:
    """Is this the account's Firebase password? None if Firebase couldn't tell us."""
    key = firebase_api_key()
    if not key:
        return None
    try:
        post_json("https://identitytoolkit.googleapis.com/v1/accounts:signInWithPassword"
                  f"?key={key}", {"email": email, "password": password})
        return True
    except ApiError as e:
        message = str((e.body.get("error") or {}).get("message", ""))
        if message.startswith(("INVALID_LOGIN_CREDENTIALS", "INVALID_PASSWORD", "EMAIL_NOT_FOUND")):
            return False
        print(f"    Firebase answered: {message or e.status}")
        return None
    except OSError as e:
        print(f"    Can't reach Firebase: {e}")
        return None


def firebase_accounts() -> list:
    env = {**read_env_file(HERE / "ibkr-fetcher.env"), **os.environ}
    path = env.get("GOOGLE_APPLICATION_CREDENTIALS")
    if not path:
        sys.exit("GOOGLE_APPLICATION_CREDENTIALS is not set (nor in ibkr-fetcher.env).")
    try:
        import firebase_admin
        from firebase_admin import auth, credentials
    except ImportError:
        sys.exit("Run this with the venv: ./venv/bin/python pb_admin.py import")
    firebase_admin.initialize_app(credentials.Certificate(path))
    return [u for u in auth.list_users().iterate_all() if u.email]


# ── Commands ─────────────────────────────────────────────────────────────────
def ask(prompt: str) -> str:
    return getpass.getpass(prompt)


def ask_new_password(email: str) -> str:
    while True:
        first = ask(f"  New password for {email}: ")
        if len(first) < MIN_LENGTH:
            print(f"    Too short, use at least {MIN_LENGTH} characters.")
        elif ask("  Same again: ") == first:
            return first
        else:
            print("    They don't match, try again.")


def cmd_setup(_args):
    if PB_ENV_FILE.exists():
        print(f"{PB_ENV_FILE.name} exists, keeping it.")
    else:
        PB_ENV_FILE.touch(mode=0o600)
        PB_ENV_FILE.write_text(
            "# Created by pb_admin.py setup. Secret: never commit or share.\n"
            "# Admin: full access, signs in at http://127.0.0.1:8090/_/ (from the server only).\n"
            "PB_ADMIN_EMAIL=admin@example.com\n"
            f"PB_ADMIN_PASSWORD={secrets.token_urlsafe(24)}\n"
            "# Used by the data services to write live data; can do nothing else.\n"
            "PB_WRITER_EMAIL=writer@example.com\n"
            f"PB_WRITER_PASSWORD={secrets.token_urlsafe(24)}\n")
        print(f"Wrote {PB_ENV_FILE.name}.")
    (HERE / "pb_data").mkdir(exist_ok=True)     # or Docker creates it, owned by root
    subprocess.run(["docker", "compose", "up", "-d", "--build", "pocketbase"],
                   cwd=HERE, check=True)
    url = load_pb_env()["PB_URL"]
    for _ in range(30):
        try:
            post_json(f"{url}/api/health", method="GET")
            break
        except (OSError, ApiError):
            time.sleep(1)
    else:
        sys.exit("PocketBase didn't start. See: docker compose logs pocketbase")
    ensure_writer(Admin())
    print("PocketBase is running. Next: pb_admin.py import")


def ensure_writer(admin: Admin):
    email, password = admin.env["PB_WRITER_EMAIL"], admin.env["PB_WRITER_PASSWORD"]
    body = {"email": email, "password": password, "passwordConfirm": password, "verified": True}
    existing = admin.records("services", "?perPage=10")["items"]
    match = next((r for r in existing if r["email"] == email), None)
    if match:
        admin.records("services", "/" + match["id"], body, "PATCH")
    else:
        admin.records("services", data=body, method="POST")


def cmd_import(_args):
    admin = Admin()
    have = {u["email"].lower() for u in admin.users()}
    added = 0
    for u in firebase_accounts():
        if u.disabled:
            print(f"  skipped   {u.email} (disabled in Firebase)")
        elif u.email.lower() in have:
            print(f"  exists    {u.email}")
        else:
            admin.create(u.email, secrets.token_urlsafe(32), password_set=False)
            added += 1
            print(f"  imported  {u.email}")
    print(f"{added} imported. Next: pb_admin.py passwords")


def cmd_passwords(args):
    admin = Admin()
    users = admin.users()
    todo = [u for u in users if args.all or not u["password_set"]]
    if not todo:
        print("Every account has its password. Use --all to go through them again.")
        return
    print(f"{len(todo)} of {len(users)} accounts to do. Nothing shows while you type.\n"
          "Press Enter on an empty line to skip an account; you can run this again.\n")
    for i, user in enumerate(todo, 1):
        print(f"[{i}/{len(todo)}] {user['email']}")
        while True:
            password = ask("  Current password: ")
            if not password:
                print("    Skipped.")
                break
            known = check_in_firebase(user["email"], password)
            if known is False:
                print("    That's not this account's password in Firebase, try again.")
                continue
            if known is None and ask("  Couldn't check it. Type it again to save anyway: ") != password:
                print("    They don't match, try again.")
                continue
            admin.set_password(user, password)
            print("    Saved, and signing in works.")
            break
    left = sum(not u["password_set"] for u in admin.users())
    print(f"\n{left} accounts still without a password." if left else
          "\nDone: every account can sign in with the same password as before.")


def cmd_list(_args):
    for u in Admin().users():
        print(f"  {'ready      ' if u['password_set'] else 'NO PASSWORD'}  {u['email']}")


def cmd_add(args):
    admin = Admin()
    if any(u["email"].lower() == args.email.lower() for u in admin.users()):
        sys.exit(f"{args.email} already exists. To change it: pb_admin.py password {args.email}")
    admin.create(args.email, ask_new_password(args.email), password_set=True)
    print(f"Added {args.email}.")


def cmd_password(args):
    admin = Admin()
    user = admin.user(args.email)
    admin.set_password(user, ask_new_password(user["email"]))
    print("Saved. They are signed out everywhere and need to sign in again.")


def cmd_remove(args):
    admin = Admin()
    user = admin.user(args.email)
    if input(f"Remove {user['email']}? Type yes: ").strip().lower() != "yes":
        sys.exit("Nothing removed.")
    admin.records("users", "/" + quote(user["id"]), method="DELETE")
    print(f"Removed {user['email']}.")


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="command", required=True, metavar="COMMAND")
    for name in ("setup", "import", "list"):
        sub.add_parser(name)
    sub.add_parser("passwords").add_argument("--all", action="store_true",
                                             help="also accounts that already have one")
    for name in ("add", "password", "remove"):
        sub.add_parser(name).add_argument("email")
    args = ap.parse_args()
    try:
        globals()[f"cmd_{args.command}"](args)
    except KeyboardInterrupt:
        sys.exit("\nStopped. What was already saved stays saved.")
    except ApiError as e:
        sys.exit(f"PocketBase refused: {e}")


if __name__ == "__main__":
    main()
