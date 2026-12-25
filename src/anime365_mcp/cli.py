# This Source Code Form is subject to the terms of the King Public
# License No Claude, v. 1.0 (KPLNC-1.0), including Exhibit B (No Claude
# Exclusion and Reservation of Rights), and is "Incompatible With
# Secondary Licenses" as defined therein. If a copy of KPLNC-1.0 was not
# distributed with this file, You can obtain one at
# https://github.com/gridness/kplnc/blob/main/LICENSE.

"""CLI entrypoint for anime365-mcp (MCP server, OAuth/token setup, 2-way sync daemon, launchd)."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import plistlib
import shutil
import subprocess
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlparse

from anime365_mcp import __version__
from anime365_mcp.config import Settings, inspect_jwt_expiry
from anime365_mcp.runtime import AppContext
from anime365_mcp.server import create_server

LAUNCHD_LABEL = "io.gridness.anime365-mcp.sync"
LAUNCHD_PLIST_PATH = Path.home() / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"

OAUTH_CALLBACK_HTML = """<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><title>anime365-mcp AniList Auth</title></head>
<body style="font-family:-apple-system,sans-serif;max-width:520px;margin:60px auto;padding:0 20px;">
  <h2 id="title">Completing AniList sign-in...</h2>
  <p id="msg">Capturing OAuth token and handing it to anime365-mcp.</p>
  <script>
    (async () => {
      const hash = new URLSearchParams(window.location.hash.replace(/^#/, ""));
      const token = hash.get("access_token");
      const err = hash.get("error") || new URLSearchParams(window.location.search).get("error");
      if (err) {
        document.getElementById("title").textContent = "AniList sign-in failed";
        document.getElementById("msg").textContent = err;
        return;
      }
      if (!token) {
        document.getElementById("title").textContent = "No token found";
        document.getElementById("msg").textContent = "Missing #access_token in redirect URL.";
        return;
      }
      const resp = await fetch("/token", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({access_token: token}),
      });
      if (resp.ok) {
        document.getElementById("title").textContent = "AniList connected!";
        document.getElementById("msg").textContent = "Token stored. You can close this tab.";
      } else {
        document.getElementById("title").textContent = "Failed to save token";
        document.getElementById("msg").textContent = await resp.text();
      }
    })();
  </script>
</body>
</html>
"""


def _capture_anilist_implicit_token(redirect_uri: str, client_id: str, timeout: int = 180) -> str:
    parsed = urlparse(redirect_uri)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 47365
    callback_path = parsed.path or "/callback"

    captured: dict[str, str] = {}
    done = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:  # noqa: N802
            if self.path.split("?", 1)[0] == callback_path:
                body = OAUTH_CALLBACK_HTML.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:  # noqa: N802
            if self.path != "/token":
                self.send_response(404)
                self.end_headers()
                return
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            try:
                data = json.loads(raw.decode("utf-8"))
                tok = str(data.get("access_token") or "").strip()
            except Exception:
                tok = ""
            if not tok:
                self.send_response(400)
                self.end_headers()
                self.wfile.write(b"Missing access_token")
                return
            captured["token"] = tok
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"OK")
            done.set()

    server = HTTPServer((host, port), Handler)
    server.timeout = 1.0

    auth_url = "https://anilist.co/api/v2/oauth/authorize?" + urlencode(
        {"client_id": client_id, "response_type": "token"}
    )
    print(f"Opening AniList OAuth in your browser:\n  {auth_url}\n")
    print(f"Waiting for callback on {redirect_uri} (timeout {timeout}s)...")
    webbrowser.open(auth_url)

    def serve_loop() -> None:
        while not done.is_set():
            server.handle_request()

    thread = threading.Thread(target=serve_loop, daemon=True)
    thread.start()
    try:
        if not done.wait(timeout=timeout):
            raise TimeoutError("Timed out waiting for AniList OAuth callback.")
    finally:
        server.server_close()

    return captured["token"]


async def _cmd_auth_status() -> int:
    app = AppContext()
    try:
        await app.ensure_ready()
        al_token = app.settings.get_anilist_token()
        al_jwt = inspect_jwt_expiry(al_token)
        print(f"anime365-mcp {__version__}")
        print(f"Data dir: {app.settings.data_dir}")
        print("\n[AniList]")
        print(f"  Client ID: {app.settings.anilist_client_id}")
        print(f"  Redirect URI: {app.settings.anilist_redirect_uri}")
        print(f"  Username fallback: {app.settings.get_anilist_username() or '(none)'}")
        if al_token:
            print(
                f"  Token: configured (expires: {al_jwt.get('expires_at')}, "
                f"days_left: {al_jwt.get('days_remaining')})"
            )
            try:
                viewer = await app.anilist.get_viewer(force_refresh=True)
                print(f"  Viewer: {viewer['name']} (id={viewer['id']})")
            except Exception as exc:
                print(f"  Viewer verification failed: {exc}")
        else:
            print("  Token: NOT configured (`anime365-mcp auth anilist`)")

        print("\n[Anime365]")
        print(f"  App ID: {app.settings.anime365_app_id}")
        print(f"  Active mirror: {app.a365.active_site_url}")
        if app.a365.has_token:
            try:
                me = await app.a365.get_me()
                print(
                    f"  User: {me.name} (id={me.id}, isPremium={me.is_premium}, "
                    f"until={me.premium_until})"
                )
            except Exception as exc:
                print(f"  Token verification failed: {exc}")
        else:
            print("  Token: NOT configured (`anime365-mcp auth anime365`)")

        stats = await app.store.get_stats()
        print("\n[Local SQLite Cache]")
        for k, v in stats["counts"].items():
            print(f"  {k}: {v}")
        return 0
    finally:
        await app.aclose()


def _extract_pasted_token(raw: str) -> str:
    """Accept either a bare access_token or the full JSON copied from /api/accessToken."""
    text = raw.strip().strip('"').strip("'")
    if not text:
        return ""
    if text.startswith("{"):
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                data = obj.get("data")
                if isinstance(data, dict) and data.get("access_token"):
                    return str(data["access_token"]).strip()
                if obj.get("access_token"):
                    return str(obj["access_token"]).strip()
        except ValueError:
            pass
    return text


async def _cmd_auth_anilist(args: argparse.Namespace, *, settings: Settings | None = None) -> int:
    cfg = settings or Settings()
    if args.logout:
        cfg.clear_anilist_token()
        print("Cleared AniList token from Keychain.")
        return 0
    if args.username:
        cfg.set_anilist_username(args.username)
        print(f"Saved public AniList username: {args.username}")
        if not args.token and not args.oauth:
            return 0

    token = args.token
    if not token:
        client_id = args.client_id or cfg.anilist_client_id
        token = _capture_anilist_implicit_token(cfg.anilist_redirect_uri, client_id)

    app = AppContext(settings=cfg)
    try:
        app.anilist.set_token(token)
        viewer = await app.anilist.get_viewer(force_refresh=True)
        backend = cfg.set_anilist_token(token)
        cfg.set_anilist_username(str(viewer["name"]))
        jwt_info = inspect_jwt_expiry(token)
        print(
            f"Connected AniList user `{viewer['name']}` (id={viewer['id']}); "
            f"token saved to {backend} (days remaining: {jwt_info.get('days_remaining')})."
        )
        return 0
    except Exception as exc:
        print(f"AniList authentication failed: {exc}", file=sys.stderr)
        return 1
    finally:
        await app.aclose()


async def _cmd_auth_anime365(args: argparse.Namespace, *, settings: Settings | None = None) -> int:
    cfg = settings or Settings()
    if args.logout:
        cfg.clear_anime365_token()
        print("Cleared Anime365 token from Keychain.")
        return 0

    app = AppContext(settings=cfg)
    try:
        token = _extract_pasted_token(args.token) if args.token else ""
        email = args.email

        if not token and not email:
            print(
                "Anime365 login method:\n"
                "  [1] Email & password (default)\n"
                "  [2] Browser /api/accessToken (for Google / VK / Shikimori accounts)"
            )
            choice = input("Choice [1/2]: ").strip() or "1"
            if choice == "1":
                email = input("Anime365 email: ").strip()
                if not email:
                    print("Email is required.", file=sys.stderr)
                    return 1
            elif choice == "2":
                url = f"{app.a365.active_api_url}/accessToken?app={cfg.anime365_app_id}"
                print(
                    "\nOpen this URL while logged in to Anime365 in your browser,\n"
                    "then paste either the `access_token` value or the whole JSON below:\n"
                    f"  {url}\n"
                )
                webbrowser.open(url)
                raw = getpass.getpass("Paste Anime365 access_token (or JSON): ")
                token = _extract_pasted_token(raw)
            else:
                print(f"Invalid choice: {choice!r}. Expected 1 or 2.", file=sys.stderr)
                return 1

        if not token and email:
            password = args.password or getpass.getpass("Anime365 password: ")
            if not password:
                print("Password is required.", file=sys.stderr)
                return 1
            token = await app.a365.login(email, password)

        if not token:
            print("No token provided.", file=sys.stderr)
            return 1

        app.a365.set_token(token)
        me = await app.a365.get_me()
        backend = cfg.set_anime365_token(token)
        print(
            f"Connected Anime365 user `{me.name}` (id={me.id}, isPremium={me.is_premium}); "
            f"token saved to {backend}."
        )
        return 0
    except Exception as exc:
        print(f"Anime365 authentication failed: {exc}", file=sys.stderr)
        return 1
    finally:
        await app.aclose()


async def _cmd_sync(args: argparse.Namespace) -> int:
    app = AppContext()
    try:
        await app.ensure_ready()
        if args.refresh_index:
            idx = await app.resolver.sync_catalog_index()
            fribb = await app.resolver.refresh_fribb_map()
            print(
                f"Catalog index refreshed: {idx['total_indexed']} series, "
                f"{fribb['total_rows']} Fribb rows."
            )
        result = await app.sync_engine.sync(
            dry_run=args.dry_run,
            conflict_policy=args.policy,
            direction=args.direction,
        )
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0
    finally:
        await app.aclose()


async def _cmd_daemon(args: argparse.Namespace) -> int:
    app = AppContext()
    try:
        await app.ensure_ready()
        interval = max(60, int(args.interval))
        print(
            f"anime365-mcp sync daemon started (interval={interval}s, policy={args.policy}).",
            flush=True,
        )
        cycle = 0
        while True:
            try:
                # Refresh catalog index + Fribb map on startup and every 24 cycles.
                if cycle % 24 == 0:
                    await app.resolver.sync_catalog_index()
                    await app.resolver.refresh_fribb_map()
                res = await app.sync_engine.sync(
                    dry_run=False,
                    conflict_policy=args.policy,
                    direction="both",
                )
                print(
                    f"[sync {res['run_id']}] {json.dumps(res['summary'], ensure_ascii=False)}",
                    flush=True,
                )
            except Exception as exc:
                print(f"[sync error] {exc}", file=sys.stderr, flush=True)
            cycle += 1
            await asyncio.sleep(interval)
    finally:
        await app.aclose()


def _cmd_launchd(args: argparse.Namespace) -> int:
    if sys.platform != "darwin":
        print("launchd management is only available on macOS.", file=sys.stderr)
        return 1

    if args.launchd_action == "status":
        exists = LAUNCHD_PLIST_PATH.exists()
        print(f"Plist: {LAUNCHD_PLIST_PATH} ({'installed' if exists else 'not installed'})")
        res = subprocess.run(["launchctl", "list", LAUNCHD_LABEL], capture_output=True, text=True)
        print(res.stdout.strip() or res.stderr.strip())
        return 0

    if args.launchd_action == "uninstall":
        if LAUNCHD_PLIST_PATH.exists():
            subprocess.run(["launchctl", "unload", str(LAUNCHD_PLIST_PATH)], check=False)
            LAUNCHD_PLIST_PATH.unlink(missing_ok=True)
            print(f"Uninstalled {LAUNCHD_LABEL}.")
        else:
            print("Not installed.")
        return 0

    # install
    exe = shutil.which("anime365-mcp") or str(Path(sys.executable).parent / "anime365-mcp")
    settings = Settings()
    settings.ensure_dirs()
    log_path = settings.data_dir / "sync-daemon.log"

    plist = {
        "Label": LAUNCHD_LABEL,
        "ProgramArguments": [
            exe,
            "daemon",
            "--interval",
            str(max(60, int(args.interval))),
            "--policy",
            args.policy,
        ],
        "RunAtLoad": True,
        "KeepAlive": True,
        "StandardOutPath": str(log_path),
        "StandardErrorPath": str(log_path),
    }
    LAUNCHD_PLIST_PATH.parent.mkdir(parents=True, exist_ok=True)
    if LAUNCHD_PLIST_PATH.exists():
        subprocess.run(["launchctl", "unload", str(LAUNCHD_PLIST_PATH)], check=False)
    with LAUNCHD_PLIST_PATH.open("wb") as fh:
        plistlib.dump(plist, fh)
    subprocess.run(["launchctl", "load", str(LAUNCHD_PLIST_PATH)], check=True)
    print(f"Installed & started {LAUNCHD_LABEL} -> {LAUNCHD_PLIST_PATH}")
    print(f"Logs: {log_path}")
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="anime365-mcp",
        description="Unified Anime365 + AniList MCP server, 2-way sync daemon, and immersion CLI.",
    )
    parser.add_argument("--version", action="version", version=f"anime365-mcp {__version__}")
    sub = parser.add_subparsers(dest="command")

    # serve
    p_serve = sub.add_parser("serve", help="Run the FastMCP server (default when no subcommand).")
    p_serve.add_argument("--transport", choices=["stdio", "http"], default="stdio")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8765)

    # auth
    p_auth = sub.add_parser("auth", help="Manage AniList & Anime365 Keychain credentials.")
    auth_sub = p_auth.add_subparsers(dest="auth_target", required=True)
    auth_sub.add_parser("status", help="Show auth health, token expiry, and cache stats.")

    p_al = auth_sub.add_parser("anilist", help="Authenticate AniList via OAuth or set username.")
    p_al.add_argument("--client-id", help="Override AniList OAuth client_id (default: 61515).")
    p_al.add_argument("--token", help="Save an existing AniList JWT access token directly.")
    p_al.add_argument("--username", help="Set public AniList username (works without OAuth).")
    p_al.add_argument("--oauth", action="store_true", help="Force interactive OAuth flow.")
    p_al.add_argument("--logout", action="store_true", help="Remove AniList token from Keychain.")

    p_a365 = auth_sub.add_parser(
        "anime365", help="Authenticate Anime365 via email/password or token."
    )
    p_a365.add_argument("--email", help="Login with Anime365 email & password.")
    p_a365.add_argument(
        "--password",
        help="Optional password for non-interactive login (prefer interactive prompt).",
    )
    p_a365.add_argument(
        "--token", help="Save an existing Anime365 access_token (or JSON) directly."
    )
    p_a365.add_argument(
        "--logout", action="store_true", help="Remove Anime365 token from Keychain."
    )

    # sync
    p_sync = sub.add_parser("sync", help="Run one-shot 3-way merge sync (Anime365 <-> AniList).")
    p_sync.add_argument("--dry-run", action="store_true", help="Preview diffs without writing.")
    p_sync.add_argument(
        "--policy",
        choices=["higher_progress", "anilist_wins", "anime365_wins", "manual"],
        default="higher_progress",
    )
    p_sync.add_argument(
        "--direction",
        choices=["both", "anilist_to_a365", "a365_to_anilist"],
        default="both",
    )
    p_sync.add_argument("--refresh-index", action="store_true", help="Refresh catalog index first.")

    # daemon
    p_daemon = sub.add_parser("daemon", help="Run continuous headless 2-way sync loop.")
    p_daemon.add_argument("--interval", type=int, default=600, help="Poll interval in seconds.")
    p_daemon.add_argument(
        "--policy",
        choices=["higher_progress", "anilist_wins", "anime365_wins", "manual"],
        default="higher_progress",
    )

    # launchd
    p_ld = sub.add_parser(
        "launchd", help="Install/uninstall macOS LaunchAgent for background sync."
    )
    p_ld.add_argument("launchd_action", choices=["install", "uninstall", "status"])
    p_ld.add_argument("--interval", type=int, default=600, help="Sync interval in seconds.")
    p_ld.add_argument(
        "--policy",
        choices=["higher_progress", "anilist_wins", "anime365_wins", "manual"],
        default="higher_progress",
    )

    return parser


def main(argv: list[str] | None = None) -> None:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.command is None:
        mcp = create_server()
        mcp.run(transport="stdio", show_banner=False)
        return

    if args.command == "serve":
        mcp = create_server()
        if args.transport == "http":
            mcp.run(transport="http", host=args.host, port=args.port, show_banner=False)
        else:
            mcp.run(transport="stdio", show_banner=False)
        return

    if args.command == "auth":
        if args.auth_target == "status":
            raise SystemExit(asyncio.run(_cmd_auth_status()))
        if args.auth_target == "anilist":
            raise SystemExit(asyncio.run(_cmd_auth_anilist(args)))
        if args.auth_target == "anime365":
            raise SystemExit(asyncio.run(_cmd_auth_anime365(args)))

    if args.command == "sync":
        raise SystemExit(asyncio.run(_cmd_sync(args)))

    if args.command == "daemon":
        try:
            raise SystemExit(asyncio.run(_cmd_daemon(args)))
        except KeyboardInterrupt:
            raise SystemExit(0) from None

    if args.command == "launchd":
        raise SystemExit(_cmd_launchd(args))


if __name__ == "__main__":
    main()
