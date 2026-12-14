"""Lokale Oberfläche für den Discord-Versand. Keine Logins, Tokens oder Chatprotokolle im Browser."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
from pathlib import Path

import discord
from aiohttp import ClientError, web

PANEL_LOG = logging.getLogger("alfi.web")
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8080
LOCAL_NETS = tuple(ipaddress.ip_network(net) for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
ASSETS = {
    "/": ("index.html", "text/html"),
    "/app.js": ("app.js", "text/javascript"),
    "/app.css": ("app.css", "text/css"),
    "/markdown.js": ("markdown.js", "text/javascript"),
}


def load_assets() -> dict[str, str]:
    base = Path(__file__).resolve().parent / "web"
    return {name: (base / name).read_text(encoding="utf-8") for name, _ in ASSETS.values()}


def local_host(value: str) -> str:
    """Nur Loopback oder eine explizit gewählte private IPv4-Adresse zulassen."""
    if value in ("localhost", DEFAULT_HOST):
        return DEFAULT_HOST
    ip = ipaddress.IPv4Address(value)
    if not any(ip in net for net in LOCAL_NETS):
        raise ValueError("Keine private IPv4-Adresse")
    return str(ip)


def _problem(text: str, status: int) -> web.Response:
    return web.json_response({"error": text}, status=status)


def _units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _describe(channel, me: discord.Member) -> dict | None:
    if isinstance(channel, discord.Thread) and (channel.archived or channel.parent is None):
        return None
    if not isinstance(
        channel,
        (
            discord.TextChannel,
            discord.VoiceChannel,
            discord.StageChannel,
            discord.ForumChannel,
            discord.Thread,
        ),
    ):
        return None
    perms = channel.permissions_for(me)
    if not perms.view_channel:
        return None

    allowed = perms.send_messages
    reason = "Dem Bot fehlt in diesem Kanal das Recht „Nachrichten senden“."
    extra = {}
    if isinstance(channel, discord.Thread):
        if channel.is_private() and not (channel.me or perms.manage_threads or channel.owner_id == me.id):
            return None
        kind = "thread"
        allowed = perms.send_messages_in_threads
        reason = "Dem Bot fehlt das Recht „Nachrichten in Threads senden“."
        extra["parent"] = channel.parent.name
    elif isinstance(channel, discord.ForumChannel):
        kind = "media" if channel.is_media() else "forum"
        tags = [
            {"id": str(tag.id), "name": tag.name}
            for tag in channel.available_tags
            if not tag.moderated or perms.manage_threads
        ]
        extra = {"tags": tags, "tagRequired": channel.flags.require_tag}
        if channel.flags.require_tag and not tags:
            allowed = False
            reason = "Dieser Kanal verlangt einen Tag, den der Bot nicht setzen darf."
    elif isinstance(channel, discord.StageChannel):
        kind = "stage"
    elif isinstance(channel, discord.VoiceChannel):
        kind = "voice"
    else:
        kind = "news" if channel.is_news() else "text"

    return {
        "id": str(channel.id),
        "name": channel.name,
        "kind": kind,
        "reason": "" if allowed else reason,
        **extra,
    }


def channel_inventory(guild: discord.Guild) -> dict:
    """Discord-IDs als Strings übertragen, da JavaScript große Zahlen sonst rundet."""
    me = guild.me
    threads = {}
    for thread in guild.threads:
        threads.setdefault(thread.parent_id, []).append(thread)
    groups = []
    for category, channels in guild.by_category():
        rows = []
        for channel in channels:
            entry = _describe(channel, me)
            if not entry:
                continue
            rows.append(entry)
            for thread in sorted(threads.get(channel.id, ()), key=lambda t: -t.id):
                if item := _describe(thread, me):
                    rows.append(item)
        if rows:
            groups.append(
                {
                    "id": str(category.id) if category else "root",
                    "name": category.name if category else "Ohne Kategorie",
                    "channels": rows,
                }
            )
    return {
        "guild": {
            "id": str(guild.id),
            "name": guild.name,
            "icon": str(guild.icon.with_size(128)) if guild.icon else None,
        },
        "bot": {"id": str(me.id), "name": me.display_name, "avatar": str(me.display_avatar.with_size(128))},
        "groups": groups,
    }


class WebPanel:
    """Die HTTP-Anfragen und der Discord-Client laufen in derselben asyncio-Schleife."""

    def __init__(self, client: discord.Client, host: str = DEFAULT_HOST, port: int = DEFAULT_PORT):
        self.client = client
        self.host = local_host(host)
        self.port = port
        self.runner: web.AppRunner | None = None
        self._sending: set[int] = set()

    def _guild(self):
        if not self.client.is_ready() or self.client.panel_id is None or self.client.guild_id is None:
            return None
        guild = self.client.get_guild(self.client.guild_id)
        if not guild or guild.unavailable or guild.me is None:
            return None
        return guild

    @web.middleware
    async def _protect(self, request: web.Request, handler):
        # Auch hinter einer SSH-Portweiterleitung müssen Host und Browser-Ursprung zusammenpassen.
        names = {self.host}
        if self.host == DEFAULT_HOST:
            names.add("localhost")
        authorities = {f"{name}:{self.port}" for name in names}
        if self.port == 80:
            authorities |= names
        host = request.headers.get("Host", "").lower()
        origin = request.headers.get("Origin")
        if host not in authorities or (origin is not None and origin != "http://" + host):
            return _problem("Ungültige Adresse oder fremder Ursprung.", 403)
        if request.headers.get("Sec-Fetch-Site") in ("cross-site", "same-site") and not (
            request.method == "GET"
            and request.path == "/"
            and request.headers.get("Sec-Fetch-Mode") == "navigate"
        ):
            return _problem("Bitte die Oberfläche direkt öffnen.", 403)
        if request.method == "POST":
            if origin is None or request.headers.get("X-ALFI-Request") != "compose":
                return _problem("Versand nur über die lokale Oberfläche möglich.", 403)
            if request.content_type != "application/json" or request.headers.get("Content-Encoding"):
                return _problem("JSON erwartet.", 415)

        response = await handler(request)
        response.headers.update(
            {
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "X-Frame-Options": "DENY",
                "Referrer-Policy": "no-referrer",
                "Cross-Origin-Resource-Policy": "same-origin",
                "Content-Security-Policy": (
                    "default-src 'none'; script-src 'self'; style-src 'self'; "
                    "img-src 'self' https://cdn.discordapp.com; connect-src 'self'; "
                    "base-uri 'none'; frame-ancestors 'none'; form-action 'none'"
                ),
            }
        )
        return response

    def application(self) -> web.Application:
        app = web.Application(middlewares=[self._protect], client_max_size=24 * 1024)
        assets = load_assets()

        async def asset(request):
            filename, mime = ASSETS[request.path]
            return web.Response(text=assets[filename], content_type=mime, charset="utf-8")

        for url in ASSETS:
            app.router.add_get(url, asset)
        app.router.add_get("/api/channels", self._channels)
        app.router.add_post(r"/api/channels/{channel_id:[0-9]{1,20}}/messages", self._send)
        return app

    async def _channels(self, request):
        guild = self._guild()
        if guild is None:
            return _problem("Der Bot verbindet sich mit Discord. Bitte kurz warten.", 503)
        return web.json_response(channel_inventory(guild))

    async def _send(self, request):
        try:
            body = json.loads((await request.read()).decode("utf-8"))
            if not isinstance(body, dict) or not isinstance(body.get("content"), str):
                return _problem("Ungültiges Nachrichtenformat.", 400)
            content = body["content"]
            if not content.strip() or _units(content) > 2000:
                return _problem("Gib eine Nachricht mit 1 bis 2.000 Zeichen ein.", 400)
            title, tag_id = body.get("title", ""), body.get("tag", "")
            if not isinstance(title, str) or not isinstance(tag_id, str) or _units(title) > 100:
                return _problem("Ungültiger Beitragstitel oder Tag.", 400)
        except web.HTTPRequestEntityTooLarge:
            return _problem("Die Anfrage ist zu groß.", 413)
        except (ValueError, RecursionError):
            return _problem("Ungültiges Nachrichtenformat.", 400)

        # Ziel und Berechtigungen bei jedem Versand neu im konfigurierten Server auflösen.
        guild = self._guild()
        if guild is None:
            return _problem("Der Bot ist noch nicht mit Discord verbunden.", 503)
        channel = guild.get_channel_or_thread(int(request.match_info["channel_id"]))
        target = _describe(channel, guild.me)
        if not target:
            return _problem("Der Kanal ist nicht mehr verfügbar. Aktualisiere die Liste.", 404)
        if target["reason"]:
            return _problem(target["reason"], 403)
        if channel.id in self._sending:
            return _problem("Der Bot sendet bereits eine Nachricht in diesen Kanal.", 409)
        self._sending.add(channel.id)
        try:
            # Text unverändert an Discord weitergeben. Die Vorschau bleibt im Browser.
            mentions = discord.AllowedMentions.none()
            if isinstance(channel, discord.ForumChannel):
                if not title.strip():
                    return _problem("Gib dem neuen Beitrag einen Titel.", 400)
                if (target["tagRequired"] or tag_id) and tag_id not in {t["id"] for t in target["tags"]}:
                    return _problem("Wähle einen gültigen Tag für diesen Beitrag.", 400)
                tags = [tag for tag in channel.available_tags if str(tag.id) == tag_id]
                post = await channel.create_thread(
                    name=title.strip(), content=content, allowed_mentions=mentions, applied_tags=tags
                )
                sent = post.message
            else:
                sent = await channel.send(content=content, allowed_mentions=mentions)
            return web.json_response({"url": sent.jump_url}, status=201)
        except discord.Forbidden:
            return _problem("Discord verweigert den Versand. Prüfe die Kanalrechte des Bots.", 403)
        except discord.NotFound:
            return _problem("Discord findet das Ziel nicht mehr. Aktualisiere die Liste.", 404)
        except discord.HTTPException as exc:
            return _problem(f"Discord hat die Nachricht abgelehnt (Fehler {exc.code}).", 502)
        except (ClientError, OSError, asyncio.TimeoutError):
            return _problem("Versand unbestätigt. Prüfe vor dem erneuten Senden den Discord-Kanal.", 502)
        finally:
            self._sending.discard(channel.id)

    async def start(self):
        if self.runner or self.port == 0:
            return
        runner = web.AppRunner(self.application(), access_log=None, shutdown_timeout=5)
        await runner.setup()
        try:
            await web.TCPSite(runner, host=self.host, port=self.port).start()
        except BaseException:
            await runner.cleanup()
            raise
        self.runner = runner
        PANEL_LOG.info("Lokale Webseite auf http://%s:%s", self.host, self.port)
        if self.host != DEFAULT_HOST:
            PANEL_LOG.warning("LAN-Zugriff ohne Anmeldung. Jeder mit Zugriff kann als Bot senden.")

    async def stop(self):
        if self.runner:
            runner, self.runner = self.runner, None
            await runner.cleanup()
