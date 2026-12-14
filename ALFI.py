"""Discord-Tickets und lokale Weboberfläche für Nachrichten über das Botkonto."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import ipaddress
import json
import logging
import os
import re
import sqlite3
import sys
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import SpooledTemporaryFile, TemporaryFile
from urllib.parse import urlsplit

import discord
from aiohttp import BodyPartReader, ClientError, web

PANEL_LOG = logging.getLogger("alfi.web")
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8080
MAX_JSON = 64 * 1024
MAX_IMAGE = 8 * 1024 * 1024
MAX_REQUEST = 2 * MAX_IMAGE + MAX_JSON + 8192
LOCAL_NETS = tuple(ipaddress.ip_network(net) for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
ASSETS = {
    "/": ("index.html", "text/html"),
    "/embed.js": ("embed.js", "text/javascript"),
    "/app.js": ("app.js", "text/javascript"),
    "/app.css": ("app.css", "text/css"),
    "/markdown.js": ("markdown.js", "text/javascript"),
}


def load_assets() -> dict[str, str]:
    return _WEB_FILES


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
        "canEmbed": perms.embed_links,
        "canAttach": perms.attach_files,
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


class InvalidPost(ValueError):
    def __init__(self, text: str, status: int = 400):
        super().__init__(text)
        self.status = status


@contextmanager
def _image_buffer():
    # discord.File benötigt IOBase. SpooledTemporaryFile erfüllt das ab Python 3.11.
    if sys.version_info >= (3, 11):
        with SpooledTemporaryFile(max_size=512 * 1024) as file:
            yield file
    else:
        with TemporaryFile() as file:
            yield file


async def _read_post(request, resources: ExitStack) -> tuple[dict, dict]:
    """Bilder stückweise lesen. Auch im Fehlerfall alle temporären Dateien schließen."""
    uploads = {}
    raw = None
    if request.content_type == "application/json":
        if request.content_length is not None and request.content_length > MAX_JSON:
            raise InvalidPost("Die Nachricht ist zu groß.", 413)
        raw = bytearray()
        async for chunk in request.content.iter_chunked(65536):
            raw.extend(chunk)
            if len(raw) > MAX_JSON:
                raise InvalidPost("Die Nachricht ist zu groß.", 413)
    else:
        if request.content_length is None or request.content_length > MAX_REQUEST:
            raise InvalidPost("Die Anfrage ist zu groß oder hat keine Längenangabe.", 413)
        reader = await request.multipart()
        async for part in reader:
            if (
                not isinstance(part, BodyPartReader)
                or part.headers.get("Content-Encoding")
                or part.headers.get("Content-Transfer-Encoding")
            ):
                raise InvalidPost("Ungültiges Uploadformat.")
            name = part.name
            if name == "payload" and raw is None:
                raw = bytearray()
                while chunk := await part.read_chunk(65536):
                    raw.extend(chunk)
                    if len(raw) > MAX_JSON:
                        raise InvalidPost("Die Nachricht ist zu groß.", 413)
            elif name in ("image", "thumbnail") and name not in uploads:
                file = resources.enter_context(_image_buffer())
                while chunk := await part.read_chunk(65536):
                    if file.tell() + len(chunk) > MAX_IMAGE:
                        raise InvalidPost("Pro Bild sind maximal 8 MiB erlaubt.", 413)
                    await asyncio.to_thread(file.write, chunk)
                file.seek(0)
                uploads[name] = file
            else:
                raise InvalidPost("Unbekanntes oder doppeltes Eingabefeld.")
    if not raw or len(raw) > MAX_JSON:
        raise InvalidPost("Ungültige Nachrichtengröße.", 413 if raw else 400)
    body = json.loads(raw.decode("utf-8"))
    if not isinstance(body, dict) or body.keys() - {"content", "title", "tag", "embed"}:
        raise InvalidPost("Ungültiges Nachrichtenformat.")
    if uploads and "embed" not in body:
        raise InvalidPost("Bilder sind nur für Embeds vorgesehen.")
    return body, uploads


def _text(data: dict, key: str, label: str, limit: int) -> str:
    value = data.get(key, "")
    if not isinstance(value, str) or _units(value) > limit or "\0" in value:
        raise InvalidPost(f"Prüfe das Feld „{label}“ (maximal {limit} Zeichen).")
    return value if value.strip() else ""


def _url(data: dict, key: str, label: str, limit=2048, *, image=False) -> str:
    value = _text(data, key, label, limit).strip()
    if not value:
        return ""
    parsed = urlsplit(value)
    if (
        parsed.scheme not in (("https",) if image else ("https", "http"))
        or not parsed.hostname
        or parsed.username is not None
        or parsed.port == 0
        or "\\" in value
        or any(c.isspace() or ord(c) < 32 for c in value)
    ):
        raise InvalidPost(f"Prüfe die Adresse im Feld „{label}“. Für Bilder ist HTTPS erforderlich.")
    return value


def _extension(file) -> str:
    signature = file.read(16)
    file.seek(0)
    if signature.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if signature.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if signature.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if signature.startswith(b"RIFF") and signature[8:12] == b"WEBP":
        return "webp"
    raise InvalidPost("Wähle ein PNG-, JPEG-, GIF- oder WebP-Bild.")


def _embed_options(data, uploads, target, client, resources: ExitStack) -> dict:
    if not target["canEmbed"]:
        raise InvalidPost("Dem Bot fehlt in diesem Kanal das Recht „Links einbetten“.", 403)
    if uploads and not target["canAttach"]:
        raise InvalidPost("Dem Bot fehlt in diesem Kanal das Recht „Dateien anhängen“.", 403)
    keys = {"title", "url", "description", "color", "footer", "image", "thumbnail", "buttons", "ticket"}
    if not isinstance(data, dict) or data.keys() - keys:
        raise InvalidPost("Ungültiges Embed-Format.")
    title = _text(data, "title", "Embed-Titel", 256).strip()
    description = _text(data, "description", "Beschreibung", 4096)
    footer = _text(data, "footer", "Fußzeile", 2048).strip()
    if _units(title + description + footer) > 6000:
        raise InvalidPost("Titel, Beschreibung und Fußzeile dürfen zusammen höchstens 6.000 Zeichen haben.")
    color = data.get("color", "#9d83ff")
    if not isinstance(color, str) or not re.fullmatch(r"#[a-fA-F0-9]{6}", color):
        raise InvalidPost("Gib die Farbe im Format #RRGGBB ein.")
    link = _url(data, "url", "Titellink")
    if link and not title:
        raise InvalidPost("Gib für den Titellink auch einen Titel ein.")
    embed = discord.Embed(
        title=title or None, description=description or None, colour=int(color[1:], 16), url=link or None
    )
    if footer:
        embed.set_footer(text=footer)
    files = []
    for key, label, setter in (
        ("image", "Bild", embed.set_image),
        ("thumbnail", "Vorschaubild", embed.set_thumbnail),
    ):
        url = _url(data, key, label, image=True)
        if key in uploads:
            if url:
                raise InvalidPost(f"Verwende für „{label}“ genau eine Datei oder Adresse.")
            file = uploads[key]
            filename = key + "." + _extension(file)
            upload = discord.File(file, filename=filename)
            resources.callback(upload.close)
            files.append(upload)
            url = "attachment://" + filename
        if url:
            setter(url=url)
    if not (title or description or footer or embed.image or embed.thumbnail):
        raise InvalidPost("Füge dem Embed mindestens einen Text oder ein Bild hinzu.")

    options = {"embed": embed}
    if files:
        options["files"] = files
    buttons, ticket = data.get("buttons", []), data.get("ticket", False)
    if not isinstance(buttons, list) or not isinstance(ticket, bool) or len(buttons) + ticket > 5:
        raise InvalidPost("Pro Nachricht sind bis zu fünf Buttons möglich.")
    if buttons or ticket:
        view = client.ticket_panel_view() if ticket else discord.ui.View(timeout=None)
        # Nach dem Versand übernimmt der bei setup_hook registrierte persistente Ticket-Callback.
        resources.callback(view.stop)
        for button in buttons:
            if not isinstance(button, dict) or set(button) != {"label", "url"}:
                raise InvalidPost("Ein Link-Button benötigt einen Namen und eine Zieladresse.")
            label = _text(button, "label", "Button-Text", 80).strip()
            url = _url(button, "url", "Button-Link", 512)
            if not label or not url:
                raise InvalidPost("Fülle den Namen und das Ziel für jeden Link-Button aus.")
            view.add_item(discord.ui.Button(label=label, url=url))
        options["view"] = view
    return options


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
            if request.content_type not in {
                "application/json",
                "multipart/form-data",
            } or request.headers.get("Content-Encoding"):
                return _problem("JSON oder Formular mit Bildern erwartet.", 415)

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
                    "img-src 'self' blob: https:; connect-src 'self'; "
                    "base-uri 'none'; frame-ancestors 'none'; form-action 'none'"
                ),
            }
        )
        return response

    def application(self) -> web.Application:
        app = web.Application(middlewares=[self._protect], client_max_size=MAX_REQUEST)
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
        with ExitStack() as resources:
            try:
                body, uploads = await _read_post(request, resources)
                content = _text(body, "content", "Nachricht", 2000)
                if not content and "embed" not in body:
                    return _problem("Gib eine Nachricht mit 1 bis 2.000 Zeichen ein.", 400)
                title = _text(body, "title", "Beitragstitel", 100).strip()
                tag_id = _text(body, "tag", "Tag", 20)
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
                options = {"allowed_mentions": discord.AllowedMentions.none()}
                if content:
                    options["content"] = content
                if "embed" in body:
                    options.update(_embed_options(body["embed"], uploads, target, self.client, resources))
                ticket = body.get("embed", {}).get("ticket", False)
            except InvalidPost as exc:
                return _problem(str(exc), exc.status)
            except web.HTTPRequestEntityTooLarge:
                return _problem("Die Anfrage ist zu groß.", 413)
            except (ValueError, RecursionError, asyncio.IncompleteReadError):
                return _problem("Ungültiges Nachrichtenformat. Prüfe die Eingaben und Links.", 400)
            except OSError:
                return _problem("Das Bild konnte nicht zwischengespeichert werden.", 503)
            return await self._publish(channel, target, title, tag_id, options, ticket)

    async def _publish(self, channel, target, title, tag_id, options, ticket):
        self._sending.add(channel.id)
        try:
            if isinstance(channel, discord.ForumChannel):
                if not title:
                    return _problem("Gib dem neuen Beitrag einen Titel.", 400)
                if (target["tagRequired"] or tag_id) and tag_id not in {t["id"] for t in target["tags"]}:
                    return _problem("Wähle einen gültigen Tag für diesen Beitrag.", 400)
                tags = [tag for tag in channel.available_tags if str(tag.id) == tag_id]
                post = await channel.create_thread(name=title, applied_tags=tags, **options)
                sent = post.message
            else:
                sent = await channel.send(**options)
            result = {"url": sent.jump_url}
            if ticket:
                try:
                    self.client.remember_embed_panel(sent)
                except sqlite3.Error:
                    result["warning"] = (
                        "Die Nachricht wurde gesendet, der Ticket-Button konnte aber nicht registriert werden. Prüfe die Datenbank."
                    )
            return web.json_response(result, status=201)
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


LOG = logging.getLogger("tickets")
PANEL_BUTTON_ID = "support:create:v1"
PURPLE = 0x8556E9
GREEN = 0x20996B


@dataclass(frozen=True)
class Config:
    ticket_channel_id: int
    ticket_category_id: int
    archive_channel_id: int
    admin_id: int
    database: Path
    web_host: str = DEFAULT_HOST
    web_port: int = DEFAULT_PORT


def parse_args(argv: list[str] | None = None) -> Config:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for flag, help_text in (
        ("ticket-channel-id", "Textkanal für den Button „Ticket erstellen“"),
        ("ticket-category-id", "Kategorie für offene Tickets"),
        ("archive-channel-id", "Textkanal für Abschlussberichte"),
        ("admin-id", "ID der berechtigten Rolle oder des berechtigten Mitglieds"),
    ):
        parser.add_argument("--" + flag, type=int, required=True, metavar="ID", help=help_text)
    parser.add_argument(
        "--database",
        type=Path,
        default=Path(__file__).with_name("tickets.sqlite3"),
        help="SQLite-Datei für IDs und Ticketnummern",
    )
    parser.add_argument(
        "--web-host",
        default=DEFAULT_HOST,
        metavar="IP",
        help="127.0.0.1 (Standard) oder die private IPv4-Adresse des Rechners im LAN",
    )
    parser.add_argument(
        "--web-port",
        type=int,
        default=DEFAULT_PORT,
        metavar="PORT",
        help="Port der lokalen Webseite, 8080 als Standard, 0 zum Abschalten",
    )
    args = parser.parse_args(argv)
    if not 0 <= args.web_port <= 65535:
        parser.error("--web-port muss zwischen 0 und 65535 liegen.")
    try:
        args.web_host = local_host(args.web_host)
    except ValueError:
        parser.error("--web-host muss 127.0.0.1 oder eine private IPv4-Adresse des Rechners sein.")
    ids = [v for k, v in vars(args).items() if k.endswith("_id")]
    if not all(0 < value < 2**63 for value in ids) or len(set(ids)) != 4:
        parser.error("Bitte vier unterschiedliche, positive Discord-IDs angeben.")
    return Config(**vars(args))


def connect_db(path: Path) -> sqlite3.Connection:
    # Einzelne Statements werden sofort gespeichert. Keine Transaktion über ein await.
    db = sqlite3.connect(path, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.executescript("""
        CREATE TABLE IF NOT EXISTS bot_panels (
            channel_id INTEGER NOT NULL,
            bot_id INTEGER NOT NULL,
            message_id INTEGER NOT NULL,
            PRIMARY KEY (channel_id, bot_id)
        );
        CREATE TABLE IF NOT EXISTS embed_panels (
            message_id INTEGER PRIMARY KEY,
            guild_id INTEGER NOT NULL,
            channel_id INTEGER NOT NULL,
            bot_id INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS tickets (
            number INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id INTEGER NOT NULL,
            owner_id INTEGER NOT NULL,
            channel_id INTEGER UNIQUE,
            message_id INTEGER UNIQUE,
            archive_id INTEGER,
            report_id INTEGER
        );
    """)
    return db


class Notice(Exception):
    """Diese Meldung darf Discord dem Benutzer privat anzeigen."""


def field_value(value: str, label: str, limit: int) -> str:
    value = value.strip()
    if not any(c.isprintable() and not c.isspace() for c in value) or len(value) > limit:
        raise Notice(f"Bitte fülle das Feld ‚{label}‘ aus (maximal {limit} Zeichen).")
    return value


def error_text(error: Exception) -> str:
    if isinstance(error, Notice):
        return str(error)
    # Keine Payloads, URLs, Tokens oder Formulareingaben ins Log schreiben.
    if isinstance(error, discord.HTTPException):
        LOG.error("Discord HTTP %s, Fehlercode %s", error.status, error.code)
        return f"Discord-Fehler {error.code}. Bitte die Kanalrechte prüfen und erneut versuchen."
    LOG.error("Fehler bei der Ticketverarbeitung (%s)", type(error).__name__)
    return "Die Aktion ist fehlgeschlagen. Bitte versuche es erneut oder informiere das Team."


async def notify_error(interaction: discord.Interaction, error: Exception) -> None:
    text = error_text(error)
    if interaction.response.is_done():
        await interaction.edit_original_response(content=text)
    else:
        await interaction.response.send_message(text, ephemeral=True)


def panel_embed() -> discord.Embed:
    return discord.Embed(
        title="Wie können wir dir helfen?",
        description=(
            "Klicke auf **Ticket erstellen** und beschreibe dein Problem. "
            "Du erhältst einen privaten Kanal für das Gespräch mit dem Team.\n\n"
            "Nach dem Abschluss wird der Kanal gelöscht. Im Archiv bleiben "
            "der Titel, die Beteiligten, die Zeitpunkte und der Abschlussbericht."
        ),
        colour=PURPLE,
    )


def ticket_embed(number: int, owner_id: int, subject: str, problem: str) -> discord.Embed:
    embed = discord.Embed(title=subject, description=problem, colour=PURPLE)
    embed.set_author(name=f"Ticket #{number:04d} · Offen")
    embed.add_field(name="Erstellt von", value=f"<@{owner_id}>")
    embed.set_footer(text="Nur die Administration kann dieses Ticket schließen.")
    return embed


def archive_embed(row: sqlite3.Row, subject: str, admin_id: int, report: str) -> discord.Embed:
    opened = discord.utils.snowflake_time(row["channel_id"])
    closed = discord.utils.utcnow()
    embed = discord.Embed(title=subject, description=f"**Abschlussbericht**\n{report}", colour=GREEN)
    embed.set_author(name=f"Ticket #{row['number']:04d} · Geschlossen")
    embed.add_field(
        name="Erstellt von", value=f"<@{row['owner_id']}>\n{discord.utils.format_dt(opened, 'f')}"
    )
    embed.add_field(name="Geschlossen von", value=f"<@{admin_id}>\n{discord.utils.format_dt(closed, 'f')}")
    return embed


class PersistentView(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=None)

    async def on_error(self, interaction, error, item):
        await notify_error(interaction, error)


class PanelView(PersistentView):
    @discord.ui.button(
        label="Ticket erstellen",
        emoji="🎫",
        style=discord.ButtonStyle.primary,
        custom_id=PANEL_BUTTON_ID,
    )
    async def create(self, interaction: discord.Interaction[TicketBot], button: discord.ui.Button):
        bot = interaction.client
        bot.check_panel(interaction, interaction.message.id)
        await interaction.response.send_modal(NewTicket(interaction))


class TicketView(PersistentView):
    @discord.ui.button(
        label="Ticket schließen", emoji="🔒", style=discord.ButtonStyle.danger, custom_id="support:close:v1"
    )
    async def close_ticket(self, interaction: discord.Interaction[TicketBot], button: discord.ui.Button):
        bot = interaction.client
        message = interaction.message
        row = bot.check_ticket(interaction, message.id)
        if row["report_id"] is not None:
            # Ein früherer Löschversuch ist gescheitert. Keinen zweiten Bericht anlegen.
            await bot.finish_ticket(interaction, message.id)
            return
        if not message.embeds or not message.embeds[0].title:
            raise Notice("Der ursprüngliche Tickettitel fehlt. Der Kanal bleibt erhalten.")
        await interaction.response.send_modal(CloseTicket(interaction, message.embeds[0].title))


class TicketForm(discord.ui.Modal):
    def __init__(self, source: discord.Interaction):
        super().__init__(timeout=600)
        self.actor_id = source.user.id
        self.source_channel_id = source.channel_id
        self.source_message_id = source.message.id

    def check_origin(self, interaction: discord.Interaction) -> None:
        if self.actor_id != interaction.user.id or self.source_channel_id != interaction.channel_id:
            raise Notice("Dieses Formular gehört zu einem anderen Benutzer oder Kanal.")

    async def on_error(self, interaction, error):
        await notify_error(interaction, error)
        self.stop()


class NewTicket(TicketForm, title="Ticket erstellen"):
    subject = discord.ui.Label(
        text="Titel",
        component=discord.ui.TextInput(placeholder="Worum geht es?", required=True, max_length=100),
    )
    problem = discord.ui.Label(
        text="Problembeschreibung",
        component=discord.ui.TextInput(
            style=discord.TextStyle.paragraph,
            required=True,
            max_length=2000,
            placeholder="Was ist passiert? Was hast du schon versucht?",
        ),
    )

    async def on_submit(self, interaction: discord.Interaction[TicketBot]):
        self.check_origin(interaction)
        bot = interaction.client
        bot.check_panel(interaction, self.source_message_id)
        title = field_value(self.subject.component.value, "Titel", 100)
        details = field_value(self.problem.component.value, "Problembeschreibung", 2000)
        await interaction.response.defer(ephemeral=True, thinking=True)
        channel = await bot.create_ticket(interaction.user, title, details)
        await interaction.edit_original_response(
            content=f"Dein Ticket ist bereit. Öffne {channel.mention}."
        )


class CloseTicket(TicketForm, title="Ticket schließen"):
    report = discord.ui.Label(
        text="Abschlussbericht",
        description="Der Bericht kommt ins Archiv. Der Kanal und der gesamte Chat werden gelöscht.",
        component=discord.ui.TextInput(
            style=discord.TextStyle.paragraph,
            required=True,
            max_length=1000,
            placeholder="Wie wurde das Anliegen geklärt?",
        ),
    )

    def __init__(self, source: discord.Interaction, subject: str):
        super().__init__(source)
        self.subject = subject

    async def on_submit(self, interaction: discord.Interaction[TicketBot]):
        self.check_origin(interaction)
        text = field_value(self.report.component.value, "Abschlussbericht", 1000)
        await interaction.client.finish_ticket(interaction, self.source_message_id, self.subject, text)


def require_permissions(channel, *names: str) -> None:
    perms = channel.permissions_for(channel.guild.me)
    missing = [key for key in names if not getattr(perms, key)]
    if missing:
        raise Notice(f"Dem Bot fehlen in „{channel.name}“ die Rechte {', '.join(missing)}.")


class TicketBot(discord.Client):
    ticket_panel_view = PanelView

    def __init__(self, config: Config, db: sqlite3.Connection):
        # Keine Nachrichtenereignisse, kein Message Content und kein Mitgliedercache nötig.
        super().__init__(
            intents=discord.Intents(guilds=True),
            allowed_mentions=discord.AllowedMentions.none(),
            max_messages=None,
        )
        self.cfg = config
        self.db = db
        self.guild_id = None
        self.admin = None
        self.panel_id = None
        self.busy: set[int] = set()
        self.init_lock = asyncio.Lock()
        self.startup_failed = False
        self.web_panel = WebPanel(self, config.web_host, config.web_port)

    async def setup_hook(self):
        self.add_view(PanelView())
        self.add_view(TicketView())

    async def on_ready(self):
        async with self.init_lock:
            self.panel_id = None
            try:
                await self.initialize()
            except (Notice, discord.DiscordException, sqlite3.Error, OSError, ValueError) as exc:
                self.startup_failed = True
                LOG.error("Start fehlgeschlagen. %s", error_text(exc))
                await self.close()
                return
            try:
                await self.web_panel.start()
            except OSError as exc:
                LOG.error(
                    "Die Weboberfläche auf %s:%d konnte nicht starten (%s). "
                    "Prüfe Adresse, Port und Webdateien. Das Ticketsystem läuft weiter.",
                    self.cfg.web_host,
                    self.cfg.web_port,
                    exc,
                )

    async def close(self):
        try:
            await self.web_panel.stop()
        finally:
            await super().close()

    async def initialize(self):
        panel = self.get_channel(self.cfg.ticket_channel_id)
        category = self.get_channel(self.cfg.ticket_category_id)
        archive = self.get_channel(self.cfg.archive_channel_id)
        if not isinstance(panel, discord.TextChannel):
            raise Notice("Der Ticketkanal fehlt oder ist kein sichtbarer Textkanal.")
        if not isinstance(category, discord.CategoryChannel):
            raise Notice("Die Ticketkategorie fehlt oder ist keine sichtbare Kategorie.")
        if not isinstance(archive, discord.TextChannel):
            raise Notice("Das Ticketarchiv fehlt oder ist kein sichtbarer Textkanal.")
        guild = panel.guild
        if category.guild.id != guild.id or archive.guild.id != guild.id:
            raise Notice("Ticketkanal, Kategorie und Archiv müssen zum selben Server gehören.")
        require_permissions(panel, "view_channel", "send_messages", "embed_links")
        require_permissions(category, "view_channel", "manage_channels")
        require_permissions(archive, "view_channel", "send_messages", "embed_links", "read_message_history")
        if archive.permissions_for(guild.default_role).view_channel:
            LOG.warning("Das Ticketarchiv ist für @everyone sichtbar. Bitte die Kanalrechte prüfen.")

        admin = guild.get_role(self.cfg.admin_id)
        if admin is None:
            try:
                admin = await guild.fetch_member(self.cfg.admin_id)
            except discord.NotFound as exc:
                raise Notice(
                    "Die Administrator-ID gehört hier zu keiner Rolle und keinem Mitglied."
                ) from exc
            if admin.bot:
                raise Notice("Bitte eine menschliche Person oder eine Rolle als Administrator wählen.")
        elif admin.is_default():
            raise Notice("@everyone darf keine Tickets schließen.")

        self.guild_id, self.admin = guild.id, admin
        self.panel_id = await self.publish_panel(panel)
        await self.remove_legacy_panel(panel)
        kind = "Rolle" if isinstance(admin, discord.Role) else "Mitglied"
        LOG.info("Ticketsystem bereit auf Server %s. Administrator ist %s %s.", guild.id, kind, admin.id)

    async def publish_panel(self, channel: discord.TextChannel) -> int:
        """Eine Nachricht pro Kanal und Bot-Konto. Discord zeigt das aktuelle Botprofil."""
        key = (channel.id, self.user.id)
        saved = self.db.execute(
            "SELECT message_id FROM bot_panels WHERE channel_id=? AND bot_id=?", key
        ).fetchone()
        embed, view = panel_embed(), PanelView()
        if saved:
            existing = channel.get_partial_message(saved["message_id"])
            try:
                await existing.edit(embed=embed, view=view)
                return existing.id
            except discord.NotFound as exc:
                if exc.code != 10008:  # Nur eine gelöschte Nachricht ersetzen.
                    raise
        msg = await channel.send(embed=embed, view=view)
        self.db.execute(
            "INSERT OR REPLACE INTO bot_panels (channel_id, bot_id, message_id) VALUES (?, ?, ?)",
            (*key, msg.id),
        )
        return msg.id

    async def remove_legacy_panel(self, channel: discord.TextChannel) -> None:
        """Beim Upgrade nur die bekannte alte Ticketnachricht entfernen. Der Webhook bleibt bestehen."""
        if not self.db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='panels'"
        ).fetchone():
            return
        saved = self.db.execute(
            "SELECT webhook_id, message_id FROM panels WHERE channel_id=?", (channel.id,)
        ).fetchone()
        if not saved:
            return

        old_id = saved["message_id"]
        warning = "Bitte die alte Ticketnachricht %s bei Bedarf manuell aus Kanal %s entfernen."
        try:
            hook = await self.fetch_webhook(saved["webhook_id"])
            if (
                hook.id != saved["webhook_id"]
                or not hook.user
                or hook.user.id != self.user.id
                or hook.channel_id != channel.id
                or hook.guild_id != channel.guild.id
                or not hook.token
            ):
                LOG.warning(warning, old_id, channel.id)
                return
            old = await hook.fetch_message(old_id)
            is_panel = any(
                getattr(item, "custom_id", None) == PANEL_BUTTON_ID
                for row in getattr(old, "components", ())
                for item in getattr(row, "children", ())
            )
            if (
                old.id != old_id
                or old.webhook_id != hook.id
                or old.channel.id != channel.id
                or not is_panel
            ):
                LOG.warning(warning, old_id, channel.id)
                return
            await hook.delete_message(old_id)
        except discord.NotFound as exc:
            if exc.code != 10008:
                LOG.warning(warning, old_id, channel.id)
                return
        except (discord.HTTPException, OSError, asyncio.TimeoutError):
            LOG.warning(warning, old_id, channel.id)
            return
        self.db.execute("DELETE FROM panels WHERE channel_id=? AND message_id=?", (channel.id, old_id))

    def remember_embed_panel(self, message: discord.Message) -> None:
        """Nur die IDs für das Öffnen des Ticketformulars nach einem Neustart speichern."""
        self.db.execute(
            "INSERT OR REPLACE INTO embed_panels (message_id, guild_id, channel_id, bot_id) VALUES (?,?,?,?)",
            (message.id, self.guild_id, message.channel.id, self.user.id),
        )

    def check_panel(self, interaction, message_id: int) -> None:
        if (
            self.panel_id is None
            or interaction.guild_id != self.guild_id
            or not isinstance(interaction.user, discord.Member)
        ):
            raise Notice("Das Ticketsystem ist hier nicht verfügbar.")
        if message_id == self.panel_id and interaction.channel_id == self.cfg.ticket_channel_id:
            return
        if not self.db.execute(
            "SELECT 1 FROM embed_panels WHERE message_id=? AND guild_id=? AND channel_id=? AND bot_id=?",
            (message_id, self.guild_id, interaction.channel_id, self.user.id),
        ).fetchone():
            raise Notice("Bitte nutze den aktuellen Button im Ticketkanal.")

    def check_ticket(self, interaction, message_id: int) -> sqlite3.Row:
        member = interaction.user
        if (
            self.panel_id is None
            or interaction.guild_id != self.guild_id
            or not isinstance(member, discord.Member)
        ):
            raise Notice("Das Ticketsystem ist hier nicht verfügbar.")
        allowed = (
            member.get_role(self.admin.id) is not None
            if isinstance(self.admin, discord.Role)
            else member.id == self.admin.id
        )
        if not allowed:
            raise Notice("Nur der konfigurierte Administrator darf Tickets schließen.")
        channel = interaction.channel
        row = self.db.execute(
            "SELECT * FROM tickets WHERE guild_id=? AND channel_id=? AND message_id=?",
            (self.guild_id, interaction.channel_id, message_id),
        ).fetchone()
        if (
            row is None
            or not isinstance(channel, discord.TextChannel)
            or channel.category_id != self.cfg.ticket_category_id
            or channel.id in (self.cfg.ticket_channel_id, self.cfg.archive_channel_id)
        ):
            raise Notice("Dieses Ticket ist bereits geschlossen oder gehört nicht zur Ticketkategorie.")
        if channel.id in self.busy:
            raise Notice("Dieses Ticket wird bereits geschlossen.")
        return row

    async def create_ticket(
        self, member: discord.Member, subject: str, problem: str
    ) -> discord.TextChannel:
        guild = member.guild
        category = guild.get_channel(self.cfg.ticket_category_id)
        if guild.id != self.guild_id or not isinstance(category, discord.CategoryChannel):
            raise Notice("Die Ticketkategorie ist nicht verfügbar.")
        if isinstance(self.admin, discord.Role) and guild.get_role(self.admin.id) is None:
            raise Notice("Die Administratorrolle fehlt. Bitte informiere das Team.")
        access = discord.PermissionOverwrite(
            view_channel=True, send_messages=True, read_message_history=True
        )
        overwrites = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            member: access,
            self.admin: access,
            guild.me: discord.PermissionOverwrite(
                view_channel=True,
                send_messages=True,
                embed_links=True,
                read_message_history=True,
                manage_channels=True,
            ),
        }
        number = self.db.execute(
            "INSERT INTO tickets (guild_id,owner_id) VALUES (?,?)", (guild.id, member.id)
        ).lastrowid
        channel = None
        try:
            channel = await category.create_text_channel(
                f"ticket-{number:04d}", overwrites=overwrites, reason=f"Ticket #{number:04d} erstellen"
            )
            view = TicketView()
            msg = await channel.send(
                embed=ticket_embed(number, member.id, subject, problem),
                view=view,
                nonce=f"open:{channel.id}",
            )
            # setup_hook hat den Callback für alle Tickets registriert. Die einzelne
            # View würde bei gelöschten Kanälen sonst bis zum Neustart im Speicher bleiben.
            view.stop()
            self.db.execute(
                "UPDATE tickets SET channel_id=?, message_id=? WHERE number=?", (channel.id, msg.id, number)
            )
        except Exception:
            # Nur die gerade fehlgeschlagene Kanalerstellung rückgängig machen.
            if channel is not None:
                try:
                    await channel.delete(reason="Ticket konnte nicht eingerichtet werden")
                except discord.HTTPException:
                    LOG.error("Unvollständigen Ticketkanal %s manuell prüfen.", channel.id)
            self.db.execute("DELETE FROM tickets WHERE number=?", (number,))
            raise
        return channel

    async def finish_ticket(
        self, interaction: discord.Interaction, message_id: int, subject: str = "", report: str = ""
    ) -> None:
        # Auch beim Absenden des Formulars prüfen, falls die Rolle inzwischen entzogen wurde.
        row = self.check_ticket(interaction, message_id)
        channel = interaction.channel
        self.busy.add(channel.id)
        try:
            await interaction.response.defer(ephemeral=True, thinking=True)
            archive = interaction.guild.get_channel(self.cfg.archive_channel_id)
            if not isinstance(archive, discord.TextChannel):
                raise Notice("Das Ticketarchiv ist nicht verfügbar. Der Kanal bleibt erhalten.")
            if row["report_id"] is None:
                report = field_value(report, "Abschlussbericht", 1000)
                subject = field_value(subject, "Titel", 100)
                embed = archive_embed(row, subject, interaction.user.id, report)
                try:
                    msg = await archive.send(embed=embed, nonce=f"arc:{channel.id}")
                except discord.HTTPException as exc:
                    raise Notice(
                        f"Archivierung fehlgeschlagen (Discord {exc.code}). Das Ticket bleibt offen."
                    ) from exc
                # Die Bestätigung muss vor der unwiderruflichen Löschung dauerhaft vorliegen.
                self.db.execute(
                    "UPDATE tickets SET archive_id=?, report_id=? WHERE number=?",
                    (archive.id, msg.id, row["number"]),
                )
            else:
                if row["archive_id"] != archive.id:
                    raise Notice("Der Archivkanal hat sich geändert. Bitte den bisherigen Bericht prüfen.")
                try:
                    msg = await archive.fetch_message(row["report_id"])
                except discord.NotFound as exc:
                    if exc.code != 10008:
                        raise
                    self.db.execute(
                        "UPDATE tickets SET archive_id=NULL, report_id=NULL WHERE number=?",
                        (row["number"],),
                    )
                    raise Notice(
                        "Der Archivbericht fehlt. Bitte erneut schließen und einen Bericht eingeben."
                    ) from exc
                if msg.author.id != self.user.id or not msg.embeds:
                    raise Notice(
                        "Der Abschlussbericht lässt sich nicht bestätigen. Der Kanal bleibt erhalten."
                    )

            await interaction.edit_original_response(
                content="Bericht archiviert. Der Ticketkanal wird gelöscht."
            )
            try:
                await channel.delete(
                    reason=f"Ticket #{row['number']:04d} abgeschlossen durch {interaction.user.id}"
                )
            except discord.HTTPException as exc:
                raise Notice(
                    f"Bericht archiviert. Löschen fehlgeschlagen (Discord {exc.code}). "
                    "Prüfe die Kanalrechte und klicke erneut auf „Ticket schließen“."
                ) from exc
            self.db.execute("DELETE FROM tickets WHERE number=?", (row["number"],))
        finally:
            self.busy.discard(channel.id)


def main() -> int:
    cfg = parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s | %(name)s | %(message)s")
    token = os.environ.get("DISCORD_BOT_TOKEN", "").strip()
    if not token and sys.stdin.isatty():
        token = getpass.getpass("Discord-Bot-Token (Eingabe unsichtbar): ").strip()
    if not token:
        LOG.error("Bitte DISCORD_BOT_TOKEN setzen oder den Bot im Terminal starten.")
        return 2
    try:
        with closing(connect_db(cfg.database)) as db:
            client = TicketBot(cfg, db)
            client.run(token, log_handler=None)
            return int(client.startup_failed)
    except discord.LoginFailure:
        LOG.error("Discord hat das Bot-Token abgelehnt. Bitte das Token prüfen.")
    except sqlite3.Error as exc:
        LOG.error("SQLite-Datei %s nicht verfügbar (%s).", cfg.database, type(exc).__name__)
    except discord.HTTPException as exc:
        LOG.error("%s", error_text(exc))
    return 1



# Eingebettete Oberfläche für das Update mit nur einer Datei.
_WEB_FILES = {
    "app.css": r""":root{
  color-scheme:dark;--base:#111216;--rail:#17181e;--card:#1b1c23;--line:#2b2c35;
  --text:#f1f1f6;--mid:#b5b6c4;--dim:#9899aa;--accent:#b4a1ff;--hover:#24252c;
  --purple:#ad97ff;--top:72px;--side:clamp(246px,22vw,304px);
  font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Inter,Roboto,"Helvetica Neue",Arial,sans-serif;
  background:var(--base);color:var(--text);-webkit-font-smoothing:antialiased
}
*{box-sizing:border-box;scrollbar-width:thin;scrollbar-color:#393a44 transparent}
[hidden],.defs,.mobile{display:none!important}
body{margin:0;display:grid;grid-template-columns:var(--side) minmax(0,1fr)}
button,input,textarea,select{font:inherit;color:inherit;background:transparent;border:0;outline:none}
button,a{cursor:pointer;touch-action:manipulation}
button{padding:0}
a{text-decoration:none;color:inherit}
button:disabled{cursor:default}
button:focus-visible,a:focus-visible,select:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
::selection{background:#7560d3a6;color:#fff}
::placeholder{color:#8e8f9e;opacity:1}
h1,h2,h3,p{margin:0}
svg.icon{display:inline-block;width:19px;height:19px;flex-shrink:0;vertical-align:middle;fill:none;stroke:currentColor;stroke-width:1.75;stroke-linecap:round;stroke-linejoin:round}
.icon-btn,.quiet,.primary,.toolbar button{display:inline-flex;align-items:center;justify-content:center;gap:8px;white-space:nowrap;transition:background .15s,color .15s}
.icon-btn,.toolbar button{width:32px;height:32px;border-radius:7px;color:var(--dim);flex-shrink:0}
.icon-btn:hover,.toolbar button:enabled:hover{color:#fff;background:#ffffff0c}
.quiet{color:var(--dim);font-size:13px;font-weight:500;line-height:32px}
.quiet .icon{width:16px;height:16px}
.quiet:hover{color:var(--text)}
#rail{background:var(--rail);height:100vh;height:100dvh;position:sticky;top:0;display:flex;flex-direction:column;border-right:1px solid var(--line);min-width:0}
.server,.destination{height:var(--top);flex-shrink:0;display:flex;align-items:center;gap:12px;border-bottom:1px solid var(--line);padding:0 21px}
.server strong,.destination strong,.identity strong,.row span,.crumb,.group span{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.server strong{font-size:16px;letter-spacing:-.3px;font-weight:650;flex:1}
.server-logo,.avatar{display:grid;place-items:center;overflow:hidden;flex-shrink:0;background:#302a49;color:#c1afff;font-weight:600}
.server-logo{width:34px;height:34px;border-radius:11px;color:#221c38;background:var(--accent)}
.server-logo svg{width:22px;height:22px;stroke-width:2}
.server-logo img,.avatar img{width:100%;height:100%;object-fit:cover}
#refresh{margin-right:-7px}
#refresh svg{width:17px}
#refresh.loading svg{animation:spin 1s linear infinite}
@keyframes spin{to{transform:rotate(360deg)}}
.search{display:flex;gap:8px;align-items:center;margin:22px 16px 14px;padding:0 11px;background:#111217;border:1px solid #30313b;height:39px;border-radius:9px;color:var(--dim);flex-shrink:0}
.search:focus-within{border-color:#8372cd}
.search svg{width:17px;height:17px}
.search input{min-width:0;flex:1;height:100%;font-size:14px;color:var(--text)}
kbd{font:inherit;font-size:12px;line-height:19px;height:21px;padding:0 5px;border-radius:5px;border:1px solid #3b3c47;color:var(--dim);display:inline-block;text-align:center;min-width:20px}
.search input:not(:placeholder-shown)+kbd{display:none}
#channels{padding:0 12px 18px;overflow:auto;flex:1}
.group{margin:11px 0 17px}
.group:last-child{margin-bottom:0}
.group>button{display:flex;align-items:center;width:100%;gap:6px;color:var(--dim);height:29px;font-size:11.5px;letter-spacing:.8px;font-weight:650;text-transform:uppercase;text-align:left;padding:0 7px;margin-bottom:3px}
.group>button .icon{width:14px;height:14px;stroke-width:2.1}
.group>button:hover{color:var(--text)}
.group>button[aria-expanded=false] .icon{transform:rotate(-90deg)}
.group>button[aria-expanded=false]~div{display:none}
.row{display:flex;align-items:center;gap:10px;height:39px;width:100%;border-radius:8px;padding:0 11px;color:var(--mid);font-size:14.5px;text-align:left;margin:1px 0}
.row .icon{color:#9192a2;width:18px}
.row:hover{background:var(--hover);color:#fff}
.row[aria-current=true]{background:#302943;color:#cabaff;font-weight:570}
.row[aria-current=true] svg{color:#b79eff}
.row .lock{width:14px;margin-left:auto}
.row.thread{padding-left:29px;font-size:13px}
.no-matches{padding:15px 10px;color:var(--dim);font-size:14px;overflow-wrap:anywhere}
.identity{display:flex;gap:12px;align-items:center;padding:17px 22px;border-top:1px solid var(--line)}
.identity>div:last-child{min-width:0}
.avatar{border-radius:50%;width:40px;height:40px}
.presence{position:relative}
.presence i{width:13px;height:13px;position:absolute;right:-1px;bottom:0;background:var(--dim);border:2.5px solid var(--rail);border-radius:50%}
.online .presence i{background:#51d89c}
.identity small,.identity strong{display:block}
.identity strong{font-size:14px;font-weight:630}
.identity small{font-size:12.5px;color:var(--dim)}
main{min-width:0}
.destination{padding:0 clamp(24px,3vw,54px);gap:10px}
.destination .icon{color:var(--dim);height:18px}
.destination .crumb{color:var(--dim);font-size:14px;max-width:28%}
#divider{width:14px;color:#676976;margin-right:2px}
#currentType{margin-right:-4px}
.destination strong{font-weight:550;font-size:15px}
.destination a{margin-left:auto;gap:9px;flex-shrink:0}
.page{margin:0 auto;width:min(824px,calc(100% - clamp(56px,12vw,204px)));padding:clamp(40px,7.5vh,95px) 0 58px}
.heading,.dialog-head,.actions{display:flex;align-items:center;justify-content:space-between}
.heading{margin-bottom:24px;gap:10px}
h1{font-size:clamp(24px,2.2vw,30px);letter-spacing:-.98px;font-weight:640;line-height:1.25}
.editor{border:1px solid #383943;border-radius:15px;background:var(--card);overflow:hidden;box-shadow:0 6px 24px #0000000d;transition:border-color .15s}
.editor:focus-within{border-color:#74689e}
.toolbar{display:flex;flex-wrap:wrap;align-items:center;gap:3px;padding:11px 14px;border-bottom:1px solid #30313b}
.toolbar button{font-size:17px;color:#c9c9d4;width:34px;position:relative}
.toolbar button:enabled:hover{background:#30303e;color:var(--accent)}
.toolbar button:disabled{opacity:.42}
.toolbar .icon{width:18px;height:18px;stroke-width:2}
.toolbar .sep{height:19px;width:1px;background:#3a3b46;margin:0 8px}
.toolbar b{font-weight:750}
.toolbar i{font-family:Georgia,serif;font-weight:700;font-size:19px}
.toolbar u,.toolbar s{font-size:16px;font-weight:550;text-decoration-thickness:1.6px}
.toolbar u{text-underline-offset:2px}
textarea{display:block;resize:vertical;min-height:144px;width:100%;height:clamp(172px,24.5vh,330px);font:inherit;font-size:16px;line-height:1.65;padding:21px 23px;color:#f0eff7;caret-color:#c3b4ff}
textarea:disabled{opacity:.65}
.actions{padding:18px 20px;gap:14px}
#counter{font-size:12.5px;font-variant-numeric:tabular-nums;color:var(--dim);margin-right:auto;white-space:nowrap}
#counter.full{color:#ffb778}
.shortcut{display:flex;gap:4px}
.shortcut kbd{font-size:11.5px;color:#9da0ae;line-height:20px}
.primary{border-radius:9px;background:var(--purple);height:41px;padding:0 20px;font-size:14px;font-weight:640;color:#1c1534;gap:9px}
.primary .icon{width:17px;height:17px;stroke-width:2}
.primary:hover:enabled{background:#c0aeff}
.primary:disabled{background:#9586cd;color:#211b38}
.primary:active:enabled{transform:translateY(1px)}
#notice,#feedback{font-size:14px;line-height:1.5;overflow-wrap:anywhere}
#notice{color:#ffd39e;margin:-6px 0 18px}
#feedback{display:flex;gap:9px;align-items:center;flex-wrap:wrap;margin:15px 2px 0;color:#7ce6b8}
#feedback a{color:var(--accent);font-weight:550;margin-left:auto}
#feedback a:hover{text-decoration:underline}
#feedback.error{color:#ffadac}
.preview{margin-top:37px}
.preview h2{color:#acacbc;display:flex;gap:9px;align-items:center;font-size:14px;font-weight:550}
.preview h2 .icon{width:18px;height:18px}
.preview h2:after{content:"";height:1px;flex:1;background:var(--line);margin-left:7px}
.chat{display:flex;gap:15px;margin-top:24px;padding:0 2px;align-items:flex-start}
.chat .avatar{margin-top:2px}
.bubble{min-width:0;flex:1}
.author{display:flex;align-items:center;gap:7px;flex-wrap:wrap;font-size:16px;line-height:1.5}
.author strong{font-weight:620;overflow-wrap:anywhere}
.author span{font-size:10px;letter-spacing:.15px;line-height:15px;font-weight:650;background:#5865f2;color:#fff;border-radius:4px;padding:0 4px}
.author time{font-size:12px;color:var(--dim);margin-left:2px}
#postTitle{font-size:18px;overflow-wrap:anywhere;margin-top:7px}
#render{margin-top:3px;font-size:16px;line-height:1.43;color:#dbdce5;white-space:pre-wrap;overflow-wrap:anywhere}
#render.empty,#render small{color:var(--dim)}
#render small{display:block}
#render .quote{margin:4px 0;border-left:4px solid #535466;padding-left:12px}
#render .list{display:flex;gap:9px;padding-left:12px;white-space:pre-wrap}
#render .list>span:first-child{flex-shrink:0}
#render .list>span:last-child{min-width:0}
#render .h1,#render .h2,#render .h3{font-weight:700;color:var(--text);margin:8px 0 3px;letter-spacing:-.3px}
#render .h1{font-size:24px}
#render .h2{font-size:20px}
#render .h3{font-size:17px}
#render code,#render pre,dl code{font:14px/1.5 "SFMono-Regular",Consolas,"Liberation Mono",monospace;background:#25262e;border-radius:4px;padding:2px 4px}
#render pre{padding:11px 14px;border:1px solid #383943;margin:6px 0;white-space:pre-wrap;overflow-wrap:anywhere}
#render .inline-link{color:#60baff;cursor:pointer}
#render .inline-link:hover{text-decoration:underline}
#render .mention{color:#c3c6ff;background:#5865f22c;border-radius:4px;padding:1px 3px}
#render .spoiler{display:inline;cursor:pointer;border-radius:4px;padding:1px 3px;background:#ffffff12}
#render .spoiler:not(.shown),#render .spoiler:not(.shown) *{background:#383943!important;color:transparent!important;user-select:none;text-decoration:none}
#render .spoiler:not(.shown) *{pointer-events:none}
#forum{display:flex;gap:10px;flex-wrap:wrap;margin-bottom:15px}
#forum input,#forum select,dialog input{background:#191a21;border:1px solid #393a45;border-radius:8px;padding:10px 12px;min-width:0;max-width:100%;color:var(--text)}
#forum input{flex:1 1 270px}
#forum select{max-width:100%}
#forum input:focus,dialog input:focus{border-color:var(--accent)}
dialog{background:var(--card);border-radius:16px;color:var(--text);width:min(480px,92vw);padding:25px;border:1px solid #3a3b46;box-shadow:0 20px 70px #0006}
dialog::backdrop{background:#05060ac4}
.dialog-head h2{font-size:21px;letter-spacing:-.5px}
dialog p,dialog label{font-size:14px;color:var(--mid);display:block;margin-top:15px}
dialog input{display:block;margin-top:6px;width:100%}
dialog .primary{margin-top:22px;float:right}
dl{display:grid;grid-template-columns:1fr 1.45fr;gap:7px 12px;font-size:14px}
dd{margin:0;min-width:0;overflow-wrap:anywhere}
dl code{color:#cfc2ff;font-size:13px}
@media(max-width:1000px){
  .page{width:calc(100% - 64px)}
  .toolbar{gap:1px;padding:10px}
  .toolbar .sep{margin:0 5px}
  .toolbar button{width:32px}
}
@media(max-width:820px){
  body{display:block}
  #rail{display:none}
  .mobile{display:inline-flex!important}
  #rail.open{display:flex;position:fixed;inset:0 auto 0 0;width:min(335px,90vw);z-index:5;box-shadow:12px 0 48px #0005}
  #shade{position:fixed;inset:0;background:#0009;z-index:4}
  .page{width:calc(100% - 52px);padding-top:42px}
  .destination{padding:0 21px 0 14px;gap:8px}
  .destination .crumb{max-width:23%}
  .server{padding-right:14px}
  #refresh{margin-right:0}
}
@media(max-width:570px){
  :root{--top:60px}
  .destination .crumb,.quiet span,.shortcut{display:none}
  .quiet{justify-content:center;width:32px;height:32px}
  .quiet .icon{width:19px;height:19px}
  .page{width:calc(100% - 32px);padding-top:30px}
  .heading{margin-bottom:16px}
  .toolbar{justify-content:flex-start;padding:8px 9px;gap:3px}
  .toolbar .sep{display:none}
  .toolbar button{width:calc((100% - 15px)/6);height:34px}
  textarea{height:190px;padding:16px;font-size:16px}
  .actions{padding:13px 15px}
  .preview{margin-top:28px}
  .chat{gap:11px;margin-top:17px;padding:0}
  .chat .avatar{width:34px;height:34px}
  .author{font-size:15px;gap:5px}
  .author time{font-size:11px}
  #render{font-size:15px}
  .search input,dialog input,#forum input,#forum select{font-size:16px}
  dialog{padding:20px}
  dl{font-size:13px}
  #feedback a{margin-left:0}
}
@media(prefers-reduced-motion:reduce){*{animation:none!important;transition:none!important}}

/* Nachrichtentyp und Embed-Editor */
.writing{min-width:0}
.heading{margin:21px 0 17px}
.modes{display:flex;padding:3px;gap:3px;border:1px solid var(--line);border-radius:11px;background:var(--rail)}
.modes button{display:inline-flex;align-items:center;justify-content:center;gap:8px;min-width:89px;padding:7px 14px;border-radius:8px;font-size:13px;font-weight:600;color:var(--mid)}
.modes .icon{width:16px;height:16px;stroke-width:2}
.modes button:hover:enabled{color:var(--text)}
.modes [aria-pressed=true]{color:#cebeff;background:#352d4e}
.options{margin:0;border:none;padding:0;min-width:0}
.options label,.options summary{font-weight:550;font-size:13px;color:var(--mid);display:block;min-width:0}
.options input:not([type=color],[type=file],[type=checkbox]),.color-pair{
  display:block;width:100%;margin-top:6px;min-width:0;border-radius:8px;padding:9px 11px;background:#14151b;
  font-size:14px;font-weight:400;color:var(--text);border:1px solid #353641;height:40px
}
.options input:not([type]):focus,.color-pair:focus-within{border-color:var(--accent)}
#embedMeta{display:grid;grid-template-columns:minmax(0,1fr) 126px;gap:14px;align-items:end;padding:17px 19px 16px}
.color-pair{display:flex;align-items:center;gap:9px;padding:7px 9px}
#color{width:23px;height:23px;padding:0;border-radius:6px;overflow:hidden;cursor:pointer;flex:none}
#color::-webkit-color-swatch-wrapper{padding:0}
#color::-webkit-color-swatch,#color::-moz-color-swatch{border:0}
.options .color-pair #hex{background:none;border:0;margin:0;padding:0;height:26px;font:14px/1.1 Consolas,monospace}
.embed-mode .toolbar{padding:8px 13px;border-top:1px solid var(--line);border-bottom:1px solid var(--line)}
.embed-mode textarea{min-height:112px;height:clamp(125px,16vh,195px);padding:14px 19px;font-size:15px;line-height:1.55}
.options details{border-top:1px solid #30313b}
.options summary{display:flex;align-items:center;gap:10px;height:46px;list-style:none;padding:0 19px;cursor:pointer;user-select:none;font-size:14px}
.options summary::-webkit-details-marker{display:none}
.options summary:hover,.options details[open] summary{color:var(--text)}
.options summary .icon{width:17px;height:17px;color:var(--dim)}
.options summary .icon:last-child{width:16px}
.options details[open] summary .icon:last-child{transform:rotate(180deg)}
.options summary small{color:var(--accent);margin-left:auto;font-size:12px}
.options .inside{display:grid;padding:0 19px 16px;gap:12px;min-width:0;grid-template-columns:minmax(0,1fr)}
.options .inside p{font-size:12px;color:var(--dim)}
.options .inside label{font-size:12.5px}
.options .inside .ticket-check{display:inline-flex;gap:8px;align-items:center;cursor:pointer;width:fit-content;font-size:14px;padding-top:3px}
#withTicket{margin:0;width:17px;height:17px;accent-color:var(--accent)}
#buttonRows,#mediaControls{display:grid;gap:9px}
#buttonRows:empty{display:none}
.link-row,.image-row{display:flex;align-items:center;gap:8px;min-width:0}
.image-row{margin-top:6px}
.options .image-row input:not([type]),.options .link-row input:not([type]){margin-top:0}
.options .image-row input.selected-file{color:#cdbfff}
.options .link-row input:first-child{width:42%;flex-shrink:0}
.options .image-row .icon-btn,.options .link-row .icon-btn{border:1px solid #383943;height:38px;width:38px}
.add{justify-self:start;display:flex;align-items:center;font-size:13px;font-weight:600;color:var(--accent);padding:5px 0}
.add:hover{color:#d5c6ff}
.add:disabled,.options button:disabled,.options:disabled{opacity:.55}
#embedExtras{border-bottom:1px solid #30313b}
#formIssue,#previewNote{font-size:13px;color:#ffbe8e;padding:13px 19px 0;overflow-wrap:anywhere}
#previewNote{padding:8px 0 0}
.embed-mode .actions{padding:15px 19px}
.embed-mode #card{background:#1d1e26;border:1px solid #2e303c;border-left:4px solid var(--purple);border-radius:6px;padding:14px 16px;margin-top:8px;max-width:520px;overflow-wrap:anywhere}
.embed-mode .embed-body{display:flex;gap:12px;align-items:flex-start}
.embed-copy{min-width:0;flex:1}
#cardTitle{font-weight:650;line-height:1.35;font-size:16px;display:block;cursor:default}
#cardTitle[href]{color:#66bfff;cursor:pointer}
#cardTitle[href]:hover{text-decoration:underline}
.embed-mode #render{font-size:14px;line-height:1.5;margin:0}
#cardTitle:not([hidden])+#render{margin-top:7px}
#thumbnailPreview,#imagePreview{display:block;border-radius:5px;max-width:100%;object-fit:contain}
#thumbnailPreview{width:min(28%,80px);height:auto;max-height:90px}
#imagePreview{max-height:320px;margin-top:12px}
#cardFooter{font-size:12px;font-weight:500;line-height:1.4;margin-top:12px;color:#ccceda}
#card:has(#cardTitle[hidden]):has(#render[hidden]):has(#thumbnailPreview[hidden]) #imagePreview{margin-top:0}
#buttonPreview{display:flex;align-items:center;flex-wrap:wrap;gap:7px;margin-top:8px}
#buttonPreview span{display:inline-flex;align-items:center;max-width:100%;gap:7px;border-radius:7px;padding:7px 13px;font-size:13px;font-weight:600;color:white;background:#393b46;overflow-wrap:anywhere}
#buttonPreview span.new-ticket{background:#5865f2}
#buttonPreview .icon{width:14px;height:14px}
@media(min-width:1180px){
  .page{display:grid;width:min(1210px,calc(100% - clamp(64px,6.6vw,136px)));grid-template-columns:minmax(0,1.3fr) minmax(0,1fr);gap:clamp(32px,3.8vw,72px);align-items:start;padding-top:clamp(32px,5.6vh,80px)}
  .preview{position:sticky;top:24px;min-width:0;margin-top:calc(clamp(24px,2.2vw,30px)*1.25 + 31px)}
  .chat{margin-top:27px}
  .toolbar,.embed-mode .toolbar{justify-content:space-between;gap:1px;padding:8px 12px}
  .toolbar .sep{margin:0 5px}
  .toolbar button{width:clamp(28px,2.3vw,34px)}
  .toolbar .icon{width:17px}
  textarea{height:clamp(220px,30vh,390px)}
}
@media(max-width:570px){
  .heading{margin:17px 0 14px}
  #embedMeta{padding:13px;gap:9px;grid-template-columns:minmax(0,1fr) 109px}
  .options .color-pair #hex{font-size:13px}
  .color-pair{padding:7px;gap:6px}
  .modes button{min-width:78px}
  .embed-mode textarea,.embed-mode .actions{padding:13px}
  .embed-mode .toolbar{padding:7px 9px}
  .options summary{padding:0 13px}
  .options .inside{padding:0 13px 14px}
  .options input:not([type=color],[type=file],[type=checkbox]){font-size:16px;padding:8px}
  .link-row{display:grid;grid-template-columns:minmax(0,1fr) 38px}
  .options .link-row input:first-child{width:100%}
  .link-row input:nth-child(2){grid-row:2;grid-column:span 2}
  .link-row button{grid-row:1;grid-column:2}
  #buttonRows{gap:16px}
  .embed-mode #card{padding:12px}
  .embed-mode .embed-body{gap:8px}
}
@media(max-width:360px){
  #embedMeta{grid-template-columns:minmax(0,1fr)}
  .color-field{display:flex;align-items:center;justify-content:space-between}
  .color-pair{width:115px;margin-top:0}
  .actions{gap:6px}
  .actions .primary{padding:0 11px}
}
""",
    "app.js": r""""use strict";

const $ = id => document.getElementById(id);
const input = $("message");
const mobile = window.matchMedia("(max-width: 820px)");
const isMac = /Mac|iPhone|iPad/.test(navigator.platform);
const modifier = isMac ? "⌘" : "Strg";
$("modKey").textContent = modifier;
let current = "", active = null, server = null, channelMap = new Map(), names = new Map();
let busy = false, loading = false, online = false, signature = "";
const drafts = new Map(), folded = new Set();
const editor = createEmbedEditor();

function make(tag, cls, text) {
  const item = document.createElement(tag);
  if (cls) item.className = cls;
  if (text !== undefined) item.textContent = text;
  return item;
}

function icon(name, cls = "") {
  const el = document.createElementNS("http://www.w3.org/2000/svg","svg");
  el.setAttribute("class","icon " + cls);
  el.setAttribute("aria-hidden","true");
  const use = document.createElementNS(el.namespaceURI,"use");
  use.setAttribute("href","#i-"+name);
  el.append(use);
  return el;
}

function avatar(el, url, name) {
  const initials = Array.from(name.trim())[0]?.toUpperCase() || "?";
  el.textContent = initials;
  if (!url || !url.startsWith("https://cdn.discordapp.com/")) return;
  const image = new Image();
  image.alt = "";
  image.onerror = () => { if (el.contains(image)) el.textContent = initials; };
  image.src = url;
  el.replaceChildren(image);
}

function showRail(open) {
  $("rail").classList.toggle("open", open);
  $("shade").hidden = !open;
  $("menu").setAttribute("aria-expanded", String(open));
  document.querySelector("main").inert = open;
  if (!open && mobile.matches) $("menu").focus({preventScroll:true});
}

$("menu").onclick = () => showRail(true);
$("dismiss").onclick = $("shade").onclick = () => showRail(false);
mobile.addEventListener("change", () => showRail(false));
$("query").oninput = drawChannels;
$("refresh").onclick = () => refresh(true);

function drawChannels() {
  const container = $("channels"), savedScroll = container.scrollTop;
  const filter = $("query").value.trim().toLocaleLowerCase("de").replace(/^#/,"");
  const list = document.createDocumentFragment();
  for (const group of server?.groups ?? []) {
    const rows = group.channels.filter(row => [row.name, group.name, row.parent || ""].some(
      text => text.toLocaleLowerCase("de").includes(filter)
    ));
    if (!rows.length) continue;
    const section = make("section","group");
    const toggle = make("button");
    toggle.append(icon("down"),make("span","",group.name));
    toggle.setAttribute("aria-expanded", String(Boolean(filter) || !folded.has(group.id)));
    toggle.onclick = () => {
      const wasOpen = toggle.getAttribute("aria-expanded") === "true";
      toggle.setAttribute("aria-expanded", String(!wasOpen));
      if (wasOpen) folded.add(group.id); else folded.delete(group.id);
    };
    const entries = make("div");
    for (const ch of rows) {
      const button = make("button","row " + ch.kind);
      button.dataset.id = ch.id;
      button.title = ch.name + (ch.reason ? " · " + ch.reason : "");
      button.setAttribute("aria-current",String(ch.id === current));
      button.append(icon(ch.kind), make("span","", ch.name));
      if (ch.reason) {
        button.append(icon("lock","lock"));
        button.setAttribute("aria-label",ch.name+" · Nur lesen");
      }
      button.onclick = () => choose(ch.id, true);
      entries.append(button);
    }
    section.append(toggle, entries);
    list.append(section);
  }
  if (!list.childElementCount) list.append(make("p","no-matches",filter ? "Keine passenden Kanäle." : "Keine sichtbaren Kanäle."));
  container.replaceChildren(list);
  if (!filter) container.scrollTop = savedScroll;
}

function saveDraft() {
  if (!current) return;
  const embed = editor.snapshot();
  if (input.value || $("subject").value || $("tag").value || embed) {
    drafts.set(current, {text: input.value, title: $("subject").value, tag: $("tag").value, embed});
  } else drafts.delete(current);
}

function choose(id, clicked = false) {
  if (busy) return;
  const changed = current !== id;
  saveDraft();
  current = id;
  active = channelMap.get(id);
  const channel = active?.channel;
  const draft = drafts.get(id);
  if (changed) {
    editor.restore(draft?.embed);
    input.value = draft?.text ?? "";
    $("subject").value = draft?.title ?? "";
    $("feedback").hidden = true;
  }
  const forum = channel && ["forum","media"].includes(channel.kind);
  $("forum").hidden = !forum;
  $("pageTitle").textContent = forum ? "Beitrag verfassen" : "Nachricht verfassen";
  $("send").querySelector("span").textContent = forum ? "Veröffentlichen" : "Senden";
  $("subject").required = Boolean(forum);
  $("tag").required = Boolean(forum && channel.tagRequired);
  $("tag").hidden = !channel?.tags?.length;
  $("tag").replaceChildren(new Option(channel?.tagRequired ? "Tag auswählen" : "Ohne Tag",""));
  for (const tag of channel?.tags ?? []) $("tag").add(new Option(tag.name,tag.id));
  $("tag").value = draft?.tag || "";
  if ($("tag").selectedIndex < 0) $("tag").selectedIndex = 0;
  $("groupName").textContent = channel?.parent || active?.group || "";
  $("divider").hidden = !channel;
  $("currentType").querySelector("use").setAttribute("href","#i-"+(channel?.kind ?? "text"));
  $("current").textContent = channel?.name || "Kanal auswählen";
  $("openChannel").hidden = !channel;
  if (channel) $("openChannel").href = "https://discord.com/channels/"+server.guild.id+"/"+channel.id;
  input.dataset.hint = channel?.reason ? "Dieser Kanal ist schreibgeschützt." :
    channel ? "Nachricht an " + (["voice","stage"].includes(channel.kind) ? "" : "#") + channel.name + " …" :
      "Wähle zuerst einen Kanal aus …";
  for (const b of document.querySelectorAll(".row")) b.setAttribute("aria-current",String(b.dataset.id === id));
  update();
  if (clicked) {
    showRail(false);
    if (!mobile.matches && !input.disabled) (forum && !$("subject").value ? $("subject") : input).focus();
  }
}

function update() {
  const channel = active?.channel;
  const disabled = busy || !online || !channel || Boolean(channel.reason);
  const length = input.value.length;
  const valid = editor.refreshView(disabled, channel);
  const forumOk = $("forum").hidden || ($("subject").value.trim() && (!$("tag").required || $("tag").value));
  $("send").disabled = disabled || !valid || !forumOk;
  input.readOnly = busy;
  input.disabled = disabled && !busy;
  $("subject").disabled = $("tag").disabled = disabled;
  for (const el of $("tools").querySelectorAll("button")) el.disabled = disabled;
  $("counter").textContent = length.toLocaleString("de-DE")+" / "+input.maxLength.toLocaleString("de-DE");
  $("counter").classList.toggle("full", length >= input.maxLength - 100);
  $("postTitle").hidden = $("forum").hidden || !$("subject").value;
  $("postTitle").textContent = $("subject").value;
  if (online) {
    $("notice").textContent = channel?.reason || (!channel ? "Wähle einen Kanal aus der Liste aus." : "");
    $("notice").hidden = !$("notice").textContent;
  }
  $("render").classList.toggle("empty",!input.value.trim());
  if (input.value.trim()) renderMarkdown($("render"), input.value, names);
  else $("render").textContent = editor.enabled ? "Hier erscheint dein Embed." : "Hier erscheint deine formatierte Nachricht.";
  updateClock();
}

function updateClock() {
  $("clock").textContent = "Heute um "+new Date().toLocaleTimeString("de-DE",{hour:"2-digit",minute:"2-digit"});
}

function onEdit() {
  $("feedback").hidden = true;
  saveDraft();
  update();
}

input.oninput = $("subject").oninput = $("tag").onchange = onEdit;
$("subject").onkeydown = event => {
  if (event.key === "Enter" && !event.isComposing) { event.preventDefault(); input.focus(); }
};

function feedback(text, ok, url = "") {
  const box = $("feedback");
  box.classList.toggle("error",!ok);
  box.replaceChildren();
  if (ok) box.append(icon("check"));
  box.append(make("span","",text));
  if (url.startsWith("https://discord.com/channels/")) {
    const a = make("a","","In Discord ansehen ↗");
    a.href = url; a.target="_blank"; a.rel="noopener noreferrer"; box.append(a);
  }
  box.hidden = false;
}

async function refresh(force = false) {
  if (loading || busy) return;
  loading = true;
  if (force) $("refresh").classList.add("loading");
  try {
    const response = await fetch("/api/channels",{cache:"no-store"});
    const data = await response.json();
    if (busy) return;
    if (!response.ok) throw new Error(data.error);
    online = true;
    document.body.classList.add("online");
    $("status").textContent = "Online";
    const next = JSON.stringify(data);
    if (signature !== next) {
      signature = next; server = data;
      document.title = data.bot.name + " · " + data.guild.name;
      $("serverName").textContent = $("serverName").title = data.guild.name;
      if (data.guild.icon) avatar($("serverLogo"),data.guild.icon,data.guild.name);
      $("botName").textContent = $("previewName").textContent = data.bot.name;
      for (const id of ["myAvatar","previewAvatar"]) avatar($(id),data.bot.avatar,data.bot.name);
      const previouslySelected = current;
      channelMap.clear(); names.clear();
      for (const group of data.groups) for (const channel of group.channels) {
        channelMap.set(channel.id,{group:group.name,channel});
        names.set(channel.id,channel.name);
      }
      const all = [...channelMap.values()].map(entry=>entry.channel);
      const first = all.find(c=>!c.reason && ["text","news"].includes(c.kind)) || all.find(c=>!c.reason) || all[0];
      // Nie den Text eines verschwundenen Kanals an ein anderes Ziel übernehmen.
      const id = previouslySelected ? (channelMap.has(current) ? current : "") : (first?.id || "");
      choose(id);
      for (const key of drafts.keys()) if (!channelMap.has(key)) drafts.delete(key);
      drawChannels();
    } else if (!$("notice").hidden || input.disabled) update();
  } catch (error) {
    if (busy) return;
    online = false;
    document.body.classList.remove("online");
    $("status").textContent = "Getrennt";
    $("notice").textContent = error.message?.startsWith("Der Bot") ? error.message :
      "Verbindung zum Bot unterbrochen. Die Seite versucht es automatisch erneut.";
    $("notice").hidden = false;
    update();
  } finally {
    loading=false;
    $("refresh").classList.remove("loading");
  }
}

$("composer").onsubmit = async event => {
  event.preventDefault();
  if (busy || $("send").disabled || !active) return;
  const target = active.channel;
  const payload = {content:input.value};
  if (!$("forum").hidden) {payload.title=$("subject").value; payload.tag=$("tag").value;}
  busy = true;
  $("channels").inert = true;
  $("feedback").hidden = true;
  const label = $("send").querySelector("span");
  const original = label.textContent;
  label.textContent="Sende …";
  update();
  try {
    const response = await fetch("/api/channels/"+target.id+"/messages",editor.request(payload));
    const data = await response.json();
    if (response.ok) {
      drafts.delete(target.id); input.value = ""; $("subject").value = ""; $("tag").value = "";
      editor.restore({enabled:editor.enabled});
      feedback(data.warning || "In "+target.name+" gesendet.",!data.warning,data.url);
    } else feedback(data.error || "Die Nachricht konnte nicht gesendet werden.",false);
  } catch {
    feedback("Versand unbestätigt. Prüfe vor dem erneuten Senden den Discord-Kanal.",false);
  } finally {
    busy = false; $("channels").inert = false; label.textContent=original;
    update();
    if (!mobile.matches) input.focus();
    if (payload.title) refresh();
  }
};

const formats = [
  ["bold","Fett","**","b","B"],["italic","Kursiv","*","i","I"],
  ["under","Unterstrichen","__","u","U"],["strike","Durchgestrichen","~~","s","S"],
  null,["heading","Überschrift","# "],["list","Aufzählung","- "],["numbers","Nummerierte Liste","1. "],["quote","Zitat","> "],
  null,["link","Link einfügen",""],["code","Inline-Code","`"],["block","Codeblock","```"],
  ["spoiler","Spoiler","||"]
];

function replaceSelection(text, start, end, selectStart, selectEnd) {
  if (input.value.length + text.length - (end-start) > input.maxLength) {
    feedback("Für diese Formatierung fehlen Zeichen. Die Grenze liegt bei "+input.maxLength.toLocaleString("de-DE")+".",false); return;
  }
  input.focus();
  input.setRangeText(text,start,end,"end");
  input.setSelectionRange(start+selectStart,start+selectEnd);
  onEdit();
}

function format(kind) {
  if (input.disabled || busy) return;
  const marker = formats.find(f=>f?.[0]===kind)[2];
  let a = input.selectionStart, b = input.selectionEnd;
  const value = input.value;
  const selected = value.slice(a,b);
  if (kind === "link") {
    $("linkLabel").value = selected;
    $("linkUrl").value = "";
    $("linkDialog").showModal();
    (selected ? $("linkUrl") : $("linkLabel")).focus();
    return;
  }
  if (["heading","quote","list","numbers"].includes(kind)) {
    const lineStart = value.slice(0,a).lastIndexOf("\n")+1;
    const portion = value.slice(lineStart,b);
    const lines = portion.split("\n");
    const prefix = index => kind === "numbers" ? (index+1)+". " : marker;
    const undo = lines.every((line,index)=>line.startsWith(prefix(index)));
    const text = lines.map((line,index)=>undo ? line.slice(prefix(index).length) : prefix(index)+line).join("\n");
    replaceSelection(text,lineStart,b,a===b ? text.length : 0,text.length);
    return;
  }
  let left = marker, right = marker;
  if (kind === "block") {
    left = (a && value[a-1] !== "\n" ? "\n" : "")+marker+"\n";
    right = "\n"+marker+(b < value.length && value[b] !== "\n" ? "\n" : "");
  }
  // Ein einzelnes Sternchen nur entfernen, wenn Kursiv tatsächlich aktiv ist.
  function paired(before, after) {
    if (!before.endsWith(left) || !after.startsWith(right)) return false;
    if (kind !== "italic") return true;
    const prefix = before.match(/\*+$/)[0].length;
    const suffix = after.match(/^\*+/)[0].length;
    return Math.min(prefix, suffix) % 2 === 1;
  }
  if (paired(value.slice(0,a), value.slice(b))) {
    replaceSelection(selected,a-left.length,b+right.length,0,selected.length);
  } else if (selected.length >= left.length+right.length && paired(selected,selected)) {
    const plain = selected.slice(left.length,-right.length);
    replaceSelection(plain,a,b,0,plain.length);
  } else {
    replaceSelection(left+selected+right,a,b,left.length,left.length+selected.length);
  }
}

for (const spec of formats) {
  if (!spec) { $("tools").append(make("span","sep")); continue; }
  const [id,label,mark,tag,letter] = spec;
  const btn = make("button"); btn.type="button"; btn.disabled = true;
  btn.append(tag ? make(tag,"",letter) : icon(id));
  btn.setAttribute("aria-label",label);
  btn.title = label+(["bold","italic","under","link"].includes(id) ? " ("+modifier+" + "+(letter || "K")+")" : "");
  btn.onmousedown = e => e.preventDefault();
  btn.onclick = () => format(id);
  $("tools").append(btn);
}

$("linkForm").onsubmit = event => {
  event.preventDefault();
  const url = $("linkUrl").value;
  const label = $("linkLabel").value.trim();
  if (!label || !/^https?:\/\/\S+$/i.test(url)) return;
  const markup = "["+label.replaceAll("]","\\]")+"]("+url.replaceAll(")","%29")+")";
  $("linkDialog").close();
  replaceSelection(markup,input.selectionStart,input.selectionEnd,markup.length,markup.length);
};

for (const btn of document.querySelectorAll("[data-close]")) btn.onclick=()=>btn.closest("dialog").close();
for (const [label,syntax] of [
  ["Fett","**Text**"],["Kursiv","*Text*"],["Unterstrichen","__Text__"],["Durchgestrichen","~~Text~~"],
  ["Spoiler","||Text||"],["Überschriften","#  /  ##  /  ###"],["Kleiner Text","-# Text"],
  ["Listen","- Text  /  1. Text"],["Zitate","> Text  /  >>> Text"],["Link","[Text](https://…)"],
  ["Inline-Code","`Text`"],["Codeblock","```Code```"]
]) {
  const dd = make("dd"); dd.append(make("code","",syntax));
  $("syntax").append(make("dt","",label),dd);
}
$("help").onclick = ()=>$("guide").showModal();
input.addEventListener("keydown", event=>{
  if (!(event.metaKey || event.ctrlKey) || event.isComposing || event.altKey || busy) return;
  if (event.key === "Enter") {
    event.preventDefault();
    if (!event.repeat && !$("send").disabled) $("composer").requestSubmit();
    return;
  }
  const style = {b:"bold",i:"italic",u:"under",k:"link"}[event.key.toLowerCase()];
  if (style) { event.preventDefault(); format(style); }
});
document.addEventListener("keydown", event=>{
  if (document.querySelector("dialog[open]")) return;
  if (event.key === "Escape") {
    if ($("query").value && event.target === $("query")) { $("query").value=""; drawChannels(); }
    else if ($("rail").classList.contains("open")) showRail(false);
  }
  if (event.key === "/" && !event.target.matches("textarea,input,select")) {
    event.preventDefault();
    if (mobile.matches) showRail(true);
    $("query").focus();
  }
});
refresh();
setInterval(()=>{ if(!document.hidden) refresh(); },15000);
document.addEventListener("visibilitychange",()=>{ if(!document.hidden) refresh(); });
""",
    "embed.js": r""""use strict";

// Pro Kanal verbleiben die Eingaben und ausgewählten Dateien im geöffneten Tab.
function createEmbedEditor() {
  const defaultColor = "#9D83FF";
  const media = new Map(), sections = ["moreText", "pictures", "links"];
  let enabled = false;

  function mode(value) {
    enabled = value;
    document.body.classList.toggle("embed-mode", enabled);
    $("textMode").setAttribute("aria-pressed", String(!enabled));
    $("embedMode").setAttribute("aria-pressed", String(enabled));
    $("embedMeta").hidden = $("embedExtras").hidden = !enabled;
    input.maxLength = enabled ? 4096 : 2000;
    input.setAttribute("aria-label", enabled ? "Beschreibung" : "Nachricht");
  }

  function field(placeholder, label, max) {
    const text = make("input");
    text.placeholder = placeholder;
    text.setAttribute("aria-label", label);
    text.maxLength = max;
    if (placeholder === "https://") {
      text.inputMode = "url";
      text.spellcheck = false;
    }
    return text;
  }

  function smallButton(label, symbol, fn) {
    const btn = make("button", "icon-btn");
    btn.type = "button";
    btn.append(icon(symbol));
    btn.title = label;
    btn.setAttribute("aria-label", label);
    btn.onclick = fn;
    return btn;
  }

  function linkRow(data = {}) {
    const row = make("div", "link-row");
    const label = field("Button-Text", "Button-Text", 80);
    label.value = data.label || "";
    const url = field("https://", "Button-Link", 512);
    url.value = data.url || "";
    row.append(label, url, smallButton("Link-Button entfernen", "x", () => {
      row.remove();
      onEdit();
      $("addLink").focus();
    }));
    $("buttonRows").append(row);
    return label;
  }

  function validUrl(value, image = false) {
    try {
      if (!/^https?:\/\/[^/]/i.test(value) || /[\s\\\x00-\x1f]/.test(value)) return false;
      const link = new URL(value);
      return (!image || link.protocol === "https:") && !link.username && !link.password &&
        !value.split("/")[2].includes("@") && link.port !== "0";
    } catch { return false; }
  }

  function imageStatus() {
    $("previewNote").hidden = !enabled || ![...media.values()].some(slot => slot.failed);
  }

  function imageSlot(key, name) {
    const outer = make("div");
    const label = make("label", "", name);
    const group = make("div", "image-row");
    const url = field("https://", name + " als URL", 2048);
    url.id = key + "Url";
    label.htmlFor = url.id;
    const upload = make("input");
    upload.type = "file";
    upload.id = key + "File";
    upload.hidden = true;
    upload.accept = "image/png,image/jpeg,image/gif,image/webp";
    const preview = $(key + "Preview");
    const choose = smallButton(name + " vom Rechner auswählen", "attach", () => upload.click());
    const clear = smallButton(name + " entfernen", "x", () => {
      slot.assign("", null);
      onEdit();
      url.focus();
    });
    let objectURL = "", lastSrc = "", timer;
    const slot = {
      url, file: null, failed: false,
      assign(value, file) {
        if (objectURL) URL.revokeObjectURL(objectURL);
        objectURL = file ? URL.createObjectURL(file) : "";
        slot.file = file;
        url.value = file ? file.name : value;
        url.readOnly = Boolean(file);
        url.classList.toggle("selected-file", Boolean(file));
      },
      show(canUpload) {
        choose.disabled = !canUpload;
        clear.hidden = !slot.file && !url.value;
        const remote = url.value.trim();
        const src = enabled ? objectURL || (validUrl(remote, true) ? remote : "") : "";
        if (lastSrc === src) return;
        lastSrc = src;
        clearTimeout(timer);
        preview.hidden = true;
        preview.removeAttribute("src");
        slot.failed = false;
        if (src) {
          timer = setTimeout(() => {
            preview.onload = preview.onerror = event => {
              if (lastSrc !== src) return;
              slot.failed = event.type === "error";
              preview.hidden = slot.failed;
              imageStatus();
            };
            preview.src = src;
          }, objectURL ? 0 : 550);
        }
      }
    };
    upload.onchange = () => {
      const file = upload.files[0];
      upload.value = "";
      if (!file) return;
      if (!/^image\/(png|jpeg|gif|webp)$/.test(file.type) || !file.size || file.size > 8 * 1024 * 1024) {
        feedback("Wähle ein PNG-, JPEG-, GIF- oder WebP-Bild mit maximal 8 MiB.", false);
        return;
      }
      slot.assign("", file);
      onEdit();
    };
    group.append(url, choose, clear, upload);
    outer.append(label, group);
    $("mediaControls").insertBefore(outer, $("fileHint"));
    media.set(key, slot);
  }

  function snapshot() {
    const data = {
      title: $("embedTitle").value, url: $("titleUrl").value,
      color: $("hex").value, footer: $("footerText").value, ticket: $("withTicket").checked,
      buttons: Array.from($("buttonRows").children, row => ({
        label: row.children[0].value, url: row.children[1].value
      }))
    };
    const files = {};
    for (const [key, slot] of media) {
      if (slot.file) files[key] = slot.file;
      else data[key] = slot.url.value;
    }
    const open = sections.filter(id => $(id).open);
    const hasData = enabled || data.title || data.url || data.footer || data.ticket || data.buttons.length ||
      data.image || data.thumbnail || Object.keys(files).length || data.color !== defaultColor;
    return hasData ? {enabled, data, files, open} : null;
  }

  function restore(saved) {
    const data = saved?.data || {};
    mode(Boolean(saved?.enabled));
    $("embedTitle").value = data.title || "";
    $("titleUrl").value = data.url || "";
    $("hex").value = data.color ?? defaultColor;
    $("color").value = /^#[a-f0-9]{6}$/i.test(data.color) ? data.color : defaultColor;
    $("footerText").value = data.footer || "";
    $("withTicket").checked = Boolean(data.ticket);
    $("buttonRows").replaceChildren();
    for (const button of data.buttons || []) linkRow(button);
    for (const [key, slot] of media) slot.assign(data[key] || "", saved?.files?.[key]);
    for (const id of sections) $(id).open = Boolean(saved?.open?.includes(id));
  }

  function check(data, files, channel) {
    if (channel && !channel.reason && !channel.canEmbed) return "ALFI braucht in diesem Kanal das Recht „Links einbetten“.";
    if (channel && !channel.canAttach && Object.keys(files).length) return "Für Bilddateien braucht ALFI das Recht „Dateien anhängen“.";
    if (!/^#[a-f0-9]{6}$/i.test(data.color)) return "Gib einen Farbcode wie #9D83FF ein.";
    if (data.url.trim() && (!validUrl(data.url.trim()) || !data.title.trim())) return "Für einen Titellink brauchst du einen Titel und eine gültige Webadresse.";
    if (data.title.trim().length + input.value.length + data.footer.trim().length > 6000) return "Titel, Beschreibung und Fußzeile dürfen zusammen höchstens 6.000 Zeichen haben.";
    for (const key of media.keys()) {
      if (data[key]?.trim() && !validUrl(data[key].trim(), true)) return "Bitte verwende für Bilder eine gültige HTTPS-Adresse.";
    }
    if (data.buttons.some(b => !b.label.trim() || !validUrl(b.url.trim()))) return "Gib jedem Link-Button einen Text und eine gültige Webadresse.";
    return "";
  }

  function preview(data, empty) {
    const title = $("cardTitle");
    title.textContent = data.title.trim();
    title.hidden = !enabled || !title.textContent;
    if (enabled && validUrl(data.url.trim())) title.href = data.url.trim();
    else title.removeAttribute("href");
    $("card").style.borderLeftColor = $("color").value;
    $("cardFooter").textContent = data.footer.trim();
    $("cardFooter").hidden = !enabled || !$("cardFooter").textContent;
    $("render").hidden = enabled && !empty && !input.value.trim();
    const row = $("buttonPreview");
    row.replaceChildren();
    if (data.ticket) row.append(make("span","new-ticket","🎫 Ticket erstellen"));
    for (const item of data.buttons) {
      const button = make("span", "", item.label.trim() || "Link");
      button.append(icon("open"));
      row.append(button);
    }
    row.hidden = !enabled || !row.childElementCount;
    imageStatus();
  }

  function refreshView(disabled, channel) {
    $("textMode").disabled = $("embedMode").disabled = busy;
    $("embedExtras").disabled = $("embedMeta").disabled = disabled || !enabled;
    input.placeholder = enabled && channel && !channel.reason ? "Beschreibung mit Discord-Markdown …" : input.dataset.hint || "Schreibe eine Nachricht …";
    for (const slot of media.values()) slot.show(channel?.canAttach);
    const {data, files} = snapshot() || {data:{title:"", url:"", footer:"", buttons:[]}, files:{}};
    const imageCount = [...media.keys()].filter(k => data[k]?.trim() || files[k]).length;
    const count = data.buttons.length + Number(!!data.ticket);
    $("textBadge").textContent = data.url.trim() || data.footer.trim() ? "✓" : "";
    $("imageBadge").textContent = imageCount ? imageCount + " / 2" : "";
    $("buttonBadge").textContent = count ? count + " / 5" : "";
    $("addLink").disabled = count >= 5;
    $("withTicket").disabled = data.buttons.length >= 5;
    $("fileHint").textContent = channel?.canAttach ? "HTTPS-Adresse oder Datei · PNG, JPEG, GIF, WebP · je 8 MiB" : "Für Dateien fehlt ALFI das Recht „Dateien anhängen“. HTTPS-Adressen sind möglich.";
    const empty = !(input.value.trim() || data.title.trim() || data.footer.trim() || imageCount);
    preview(data, empty);
    const issue = enabled ? check(data, files, channel) :
      input.value.length > 2000 ? "Kürze den Text auf 2.000 Zeichen oder wechsle zurück zu Embed." : "";
    $("formIssue").hidden = !issue || disabled;
    $("formIssue").textContent = issue;
    return !issue && (enabled ? !empty && input.value.length <= 4096 : Boolean(input.value.trim()));
  }

  function request(payload) {
    const headers = {"X-ALFI-Request":"compose"};
    if (enabled) {
      const {data, files} = snapshot();
      data.description = payload.content;
      delete payload.content;
      payload.embed = data;
      if (Object.keys(files).length) {
        const form = new FormData();
        form.append("payload", JSON.stringify(payload));
        for (const [key, file] of Object.entries(files)) form.append(key, file, key);
        return {method:"POST", headers, body:form};
      }
    }
    headers["Content-Type"] = "application/json";
    return {method:"POST", headers, body:JSON.stringify(payload)};
  }

  imageSlot("image", "Großes Bild");
  imageSlot("thumbnail", "Vorschaubild oben rechts");
  $("textMode").onclick = () => { mode(false); onEdit(); };
  $("embedMode").onclick = () => { mode(true); onEdit(); $("embedTitle").focus(); };
  $("color").oninput = () => { $("hex").value = $("color").value.toUpperCase(); };
  $("hex").oninput = () => {
    const value = $("hex").value.trim();
    if (/^#?[a-f0-9]{6}$/i.test(value)) {
      $("hex").value = "#" + value.slice(-6).toUpperCase();
      $("color").value = $("hex").value;
    }
  };
  $("addLink").onclick = () => { const name = linkRow(); onEdit(); name.focus(); };
  for (const part of [$("embedMeta"), $("embedExtras")]) {
    part.oninput = event => { if (event.target.type !== "file") onEdit(); };
    part.onkeydown = event => {
      if (event.key === "Enter" && event.target.matches("input:not([type])") && !event.isComposing) {
        event.preventDefault();
        if (event.target.id === "embedTitle") input.focus();
      }
    };
  }
  return {snapshot, restore, refreshView, request, get enabled() { return enabled; }};
}

""",
    "index.html": r"""<!doctype html>
<html lang="de">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
  <meta name="color-scheme" content="dark">
  <title>Nachricht verfassen</title>
  <link rel="stylesheet" href="/app.css">
  <script defer src="/markdown.js"></script>
  <script defer src="/embed.js"></script>
  <script defer src="/app.js"></script>
</head>
<body>
  <svg class="defs" aria-hidden="true" xmlns="http://www.w3.org/2000/svg">
    <symbol id="i-send" viewBox="0 0 24 24"><path d="M21 3 3 10.4l7.5 3.1L13.6 21 21 3Zm0 0L10.5 13.5"/></symbol>
    <symbol id="i-search" viewBox="0 0 24 24"><circle cx="10.5" cy="10.5" r="6.8"/><path d="m16 16 5 5"/></symbol>
    <symbol id="i-sync" viewBox="0 0 24 24"><path d="M20 5v5h-5M4 19v-5h5M4 9a8.3 8.3 0 0 1 15.7-.5M20 15a8.3 8.3 0 0 1-15.7.5"/></symbol>
    <symbol id="i-down" viewBox="0 0 24 24"><path d="m6 9 6 6 6-6"/></symbol>
    <symbol id="i-next" viewBox="0 0 24 24"><path d="m9 6 6 6-6 6"/></symbol>
    <symbol id="i-text" viewBox="0 0 24 24"><path d="M10 3 6 21M18 3l-4 18M4 9h17M3 15h17"/></symbol>
    <symbol id="i-thread" viewBox="0 0 24 24"><path d="M5 4v9q0 3 3 3h12m-5-5 5 5-5 5"/></symbol>
    <symbol id="i-voice" viewBox="0 0 24 24"><path d="M11 4 5 9H2v6h3l6 5zM15 8.5a5 5 0 0 1 0 7M18 5a10 10 0 0 1 0 14"/></symbol>
    <symbol id="i-stage" viewBox="0 0 24 24"><path d="M9 5a3 3 0 0 1 6 0v7a3 3 0 0 1-6 0zM5 11a7 7 0 0 0 14 0M12 18v4"/></symbol>
    <symbol id="i-news" viewBox="0 0 24 24"><path d="M3 9h5l12-5v15L8 14H3zM8 9v5M5 14l2 6h4l-2-5"/></symbol>
    <symbol id="i-forum" viewBox="0 0 24 24"><path d="M5 4h14q2 0 2 2v10q0 2-2 2H9l-6 4V6q0-2 2-2zM8 9h8M8 13h5"/></symbol>
    <symbol id="i-media" viewBox="0 0 24 24"><rect x="3" y="4" width="18" height="16" rx="3"/><circle cx="9" cy="9" r="1"/><path d="m4 18 5-5 3 3 5-6 4 5"/></symbol>
    <symbol id="i-lock" viewBox="0 0 24 24"><rect x="5" y="10" width="14" height="11" rx="2"/><path d="M8 10V7a4 4 0 0 1 8 0v3M12 14v3"/></symbol>
    <symbol id="i-open" viewBox="0 0 24 24"><path d="M14 4h6v6M20 4 10 14M10 5H6a2 2 0 0 0-2 2v11a2 2 0 0 0 2 2h11a2 2 0 0 0 2-2v-4"/></symbol>
    <symbol id="i-menu" viewBox="0 0 24 24"><path d="M3 6h18M3 12h18M3 18h18"/></symbol>
    <symbol id="i-x" viewBox="0 0 24 24"><path d="m6 6 12 12M6 18 18 6"/></symbol>
    <symbol id="i-help" viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M9.7 9a2.4 2.4 0 1 1 4.1 1.7L12 12.5V14m0 3v.1"/></symbol>
    <symbol id="i-eye" viewBox="0 0 24 24"><path d="M2 12Q12 -3 22 12 12 27 2 12Z"/><circle cx="12" cy="12" r="3"/></symbol>
    <symbol id="i-spoiler" viewBox="0 0 24 24"><path d="m3 3 18 18M9 5.7q7-2 13 6.3a22 22 0 0 1-3.1 3.8M6 7.5A19 19 0 0 0 2 12q6 9 14 6M10 10a3 3 0 0 0 4 4"/></symbol>
    <symbol id="i-heading" viewBox="0 0 24 24"><path d="M4 5v14M15 5v14M4 12h11m3 1 2-1v7"/></symbol>
    <symbol id="i-quote" viewBox="0 0 24 24"><path d="M4 4v16M9 7h11M9 12h8M9 17h10"/></symbol>
    <symbol id="i-list" viewBox="0 0 24 24"><path d="M9 6h12M9 12h12M9 18h12M4 6h.1M4 12h.1M4 18h.1"/></symbol>
    <symbol id="i-numbers" viewBox="0 0 24 24"><path d="M10 7h11M10 17h11M3 5l2-1v6M3 10h4M3 15c1-3 5-1 3 1l-3 4h4"/></symbol>
    <symbol id="i-link" viewBox="0 0 24 24"><path d="m9 15 6-6M7.5 11l-3 3a4.2 4.2 0 0 0 6 6l3-3M10.5 7l3-3a4.2 4.2 0 0 1 6 6l-3 3"/></symbol>
    <symbol id="i-code" viewBox="0 0 24 24"><path d="m7 6-5 6 5 6m10-12 5 6-5 6M14 4l-4 16"/></symbol>
    <symbol id="i-block" viewBox="0 0 24 24"><path d="M9 4H7v5l-3 3 3 3v5h2M15 4h2v5l3 3-3 3v5h-2"/></symbol>
    <symbol id="i-check" viewBox="0 0 24 24"><path d="m4 12 5 5L20 6"/></symbol>
    <symbol id="i-embed" viewBox="0 0 24 24"><rect x="3" y="4" width="18" height="16" rx="3"/><path d="M7 4v16m4-11h6m-6 5h4"/></symbol>
    <symbol id="i-write" viewBox="0 0 24 24"><path d="M4 6V4h16v2M12 4v16m-4 0h8"/></symbol>
    <symbol id="i-buttons" viewBox="0 0 24 24"><rect x="2" y="6" width="20" height="12" rx="4"/><path d="M6 12h5m5 0h2"/></symbol>
    <symbol id="i-attach" viewBox="0 0 24 24"><path d="m9 12 6-6a3 3 0 1 1 4 4L9 20a5 5 0 0 1-7-7L13 2m4 4L7 16"/></symbol>
  </svg>

  <button id="shade" hidden aria-label="Kanalliste schließen"></button>
  <aside id="rail" aria-label="Server und Kanäle">
    <header class="server">
      <div class="server-logo" id="serverLogo"><svg class="icon"><use href="#i-send"/></svg></div>
      <strong id="serverName">Discord</strong>
      <button class="icon-btn" id="refresh" title="Kanäle aktualisieren" aria-label="Kanäle aktualisieren"><svg class="icon"><use href="#i-sync"/></svg></button>
      <button class="icon-btn mobile" id="dismiss" aria-label="Kanalliste schließen"><svg class="icon"><use href="#i-x"/></svg></button>
    </header>
    <div class="search">
      <svg class="icon"><use href="#i-search"/></svg>
      <input id="query" type="search" placeholder="Kanal suchen" aria-label="Kanal suchen" autocomplete="off" spellcheck="false">
      <kbd>/</kbd>
    </div>
    <nav id="channels" aria-label="Kanäle"></nav>
    <footer class="identity">
      <div class="presence"><div class="avatar" id="myAvatar"></div><i></i></div>
      <div><strong id="botName">Bot</strong><small id="status" role="status">Verbinde …</small></div>
    </footer>
  </aside>

  <main>
    <header class="destination">
      <button class="icon-btn mobile" id="menu" aria-label="Kanäle anzeigen" aria-controls="rail" aria-expanded="false"><svg class="icon"><use href="#i-menu"/></svg></button>
      <span class="crumb" id="groupName"></span>
      <svg class="icon crumb" id="divider"><use href="#i-next"/></svg>
      <svg class="icon" id="currentType"><use href="#i-text"/></svg>
      <strong id="current">Kanal auswählen</strong>
      <a id="openChannel" class="quiet" href="#" target="_blank" rel="noopener noreferrer" aria-label="Kanal in Discord öffnen" title="Kanal in Discord öffnen" hidden><span>In Discord öffnen</span><svg class="icon"><use href="#i-open"/></svg></a>
    </header>

    <div class="page">
      <div class="writing">
      <h1 id="pageTitle">Nachricht verfassen</h1>
      <div class="heading">
        <div class="modes" role="group" aria-label="Nachrichtentyp">
          <button type="button" id="textMode" aria-pressed="true"><svg class="icon"><use href="#i-write"/></svg>Text</button>
          <button type="button" id="embedMode" aria-pressed="false"><svg class="icon"><use href="#i-embed"/></svg>Embed</button>
        </div>
        <button id="help" class="quiet" title="Markdown-Hilfe" aria-label="Markdown-Hilfe"><svg class="icon"><use href="#i-help"/></svg><span>Markdown-Hilfe</span></button>
      </div>
      <div id="notice" role="status" hidden></div>
      <form id="composer" autocomplete="off">
        <div id="forum" hidden>
          <input id="subject" type="text" maxlength="100" placeholder="Titel des Beitrags" aria-label="Titel des Beitrags">
          <select id="tag" aria-label="Tag des Beitrags"></select>
        </div>
        <div class="editor">
          <fieldset id="embedMeta" class="options" hidden disabled>
            <label>Titel<input id="embedTitle" placeholder="Titel des Embeds" maxlength="256"></label>
            <div class="color-field"><label for="hex">Farbe</label>
              <span class="color-pair">
                <input type="color" id="color" value="#9d83ff" aria-label="Farbe auswählen">
                <input id="hex" maxlength="7" spellcheck="false" value="#9D83FF" aria-label="Farbcode">
              </span>
            </div>
          </fieldset>
          <div class="toolbar" role="group" aria-label="Text formatieren" id="tools"></div>
          <textarea id="message" rows="8" maxlength="2000" placeholder="Schreibe eine Nachricht …" aria-label="Nachricht" disabled></textarea>
          <fieldset id="embedExtras" class="options" hidden disabled>
            <details id="moreText">
              <summary><svg class="icon"><use href="#i-link"/></svg>Titellink und Fußzeile<small id="textBadge"></small><svg class="icon"><use href="#i-down"/></svg></summary>
              <div class="inside">
                <label>Titellink<input id="titleUrl" maxlength="2048" placeholder="https://" inputmode="url" spellcheck="false"></label>
                <label>Fußzeile<input id="footerText" maxlength="2048" placeholder="Kurzer Hinweis unter dem Embed"></label>
              </div>
            </details>
            <details id="pictures">
              <summary><svg class="icon"><use href="#i-media"/></svg>Bilder<small id="imageBadge"></small><svg class="icon"><use href="#i-down"/></svg></summary>
              <div class="inside" id="mediaControls">
                <p id="fileHint"></p>
              </div>
            </details>
            <details id="links">
              <summary><svg class="icon"><use href="#i-buttons"/></svg>Buttons<small id="buttonBadge"></small><svg class="icon"><use href="#i-down"/></svg></summary>
              <div class="inside">
                <label class="ticket-check"><input type="checkbox" id="withTicket">Ticket erstellen</label>
                <div id="buttonRows"></div>
                <button type="button" class="add" id="addLink">+ Link-Button</button>
              </div>
            </details>
          </fieldset>
          <div id="formIssue" role="status" hidden></div>
          <div class="actions">
            <span id="counter">0 / 2.000</span>
            <span class="shortcut" aria-hidden="true"><kbd id="modKey">Strg</kbd><kbd>↵</kbd></span>
            <button type="submit" class="primary" id="send" disabled>
              <svg class="icon"><use href="#i-send"/></svg><span>Senden</span>
            </button>
          </div>
        </div>
      </form>
      <div id="feedback" aria-live="polite" hidden></div>
      </div>
      <section class="preview" aria-label="Vorschau">
        <h2><svg class="icon"><use href="#i-eye"/></svg>Vorschau</h2>
        <div class="chat">
          <div class="avatar" id="previewAvatar"></div>
          <div class="bubble">
            <div class="author"><strong id="previewName">Bot</strong><span>APP</span><time id="clock"></time></div>
            <h3 id="postTitle" hidden></h3>
            <div id="card">
              <div class="embed-body">
                <div class="embed-copy">
                  <a id="cardTitle" dir="auto" target="_blank" rel="noopener noreferrer" hidden></a>
                  <div id="render" dir="auto"></div>
                </div>
                <img id="thumbnailPreview" alt="Vorschaubild" referrerpolicy="no-referrer" hidden>
              </div>
              <img id="imagePreview" alt="Bild" referrerpolicy="no-referrer" hidden>
              <div id="cardFooter" dir="auto" hidden></div>
            </div>
            <div id="buttonPreview" hidden></div>
            <div id="previewNote" role="status" hidden>Ein Bild konnte für die Vorschau nicht geladen werden.</div>
          </div>
        </div>
      </section>
    </div>
  </main>

  <dialog id="guide" aria-labelledby="how">
    <div class="dialog-head"><h2 id="how">Discord-Markdown</h2><button class="icon-btn" data-close aria-label="Schließen"><svg class="icon"><use href="#i-x"/></svg></button></div>
    <p>Markiere Text und nutze die Leiste oder tippe die Zeichen direkt ein.</p>
    <dl id="syntax"></dl>
    <p>Enter beginnt eine neue Zeile. Mit Strg + Enter oder ⌘ + Enter sendest du. Discord übernimmt die endgültige Darstellung. Erwähnungen lösen keine Pings aus.</p>
  </dialog>
  <dialog id="linkDialog" aria-labelledby="linkTitle">
    <div class="dialog-head"><h2 id="linkTitle">Link einfügen</h2><button class="icon-btn" data-close aria-label="Schließen"><svg class="icon"><use href="#i-x"/></svg></button></div>
    <form id="linkForm" autocomplete="off">
      <label>Linktext<input id="linkLabel" required maxlength="2000"></label>
      <label>Zieladresse<input id="linkUrl" type="url" required placeholder="https://" pattern="https?://.+" maxlength="2000"></label>
      <button class="primary">Einfügen</button>
    </form>
  </dialog>
</body>
</html>
""",
    "markdown.js": r""""use strict";

// Vorschau aus DOM-Knoten aufbauen. Der Originaltext wird weder verändert noch als HTML interpretiert.
function renderMarkdown(root, source, channelNames) {
  function node(tag, cls, value) {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (value !== undefined) n.textContent = value;
    return n;
  }
  function link(label, href) {
    try {
      const url = new URL(href);
      if (!["http:", "https:"].includes(url.protocol)) return null;
      const a = node("a", "inline-link", label);
      a.href = url.href;
      a.title = url.href;
      a.target = "_blank";
      a.rel = "noopener noreferrer";
      return a;
    } catch { return null; }
  }
  function spoiler() {
    const s = node("span", "spoiler");
    s.tabIndex = 0;
    s.setAttribute("role", "button");
    s.setAttribute("aria-label", "Spoiler aufdecken");
    s.setAttribute("aria-expanded", "false");
    function toggle() {
      const on = s.classList.toggle("shown");
      s.setAttribute("aria-expanded", String(on));
      s.setAttribute("aria-label", on ? "Spoiler verbergen" : "Spoiler aufdecken");
    }
    s.addEventListener("click", e => {
      if (!s.classList.contains("shown")) e.preventDefault();
      if (e.target.tagName !== "A") toggle();
    });
    s.addEventListener("keydown", e => {
      if (e.key === "Enter" || e.key === " ") { e.preventDefault(); toggle(); }
    });
    return s;
  }
  const styles = [["***","strong"],["**","strong"],["__","u"],["~~","s"],["||","spoiler"],["*","em"],["_","em"]];
  function inline(parent, str, depth = 0) {
    if (depth > 10) { parent.append(str); return; }
    let i = 0, pending = "";
    function add(el, length) {
      if (pending) parent.append(pending);
      pending = "";
      parent.append(el);
      i += length;
    }
    while (i < str.length) {
      const rest = str.slice(i);
      if (rest[0] === "\\" && rest.length > 1 && /[\\*_~|`#>\[\]()\-]/.test(rest[1])) {
        pending += rest[1]; i += 2; continue;
      }
      if (rest[0] === "`") {
        const fence = rest.startsWith("``") ? "``" : "`";
        const end = rest.indexOf(fence, fence.length);
        if (end > fence.length) {
          add(node("code", "", rest.slice(fence.length, end)), end + fence.length); continue;
        }
      }
      const masked = rest[0] === "[" && rest.match(/^\[([^\]\n]+)\]\((https?:\/\/[^\s)]+)\)/i);
      if (masked) {
        const target = link(masked[1], masked[2]);
        if (target) { add(target, masked[0].length); continue; }
      }
      const raw = rest.match(/^<?https?:\/\/[^\s<>]+/i);
      if (raw) {
        const url = raw[0].replace(/^</,"").replace(/[.!?,;]+$/, "");
        const length = rest.startsWith("<" + url + ">") ? url.length+2 : url.length;
        const a = link(url,url);
        if (a) { add(a,length); continue; }
      }
      const channel = rest.match(/^<#([0-9]+)>/);
      if (channel && channelNames.has(channel[1])) {
        add(node("span","mention","#"+channelNames.get(channel[1])), channel[0].length); continue;
      }
      let matched = false;
      for (const [marker, tag] of styles) {
        if (!rest.startsWith(marker) || (marker === "_" && i && /\w/.test(str[i-1]))) continue;
        let end = rest.indexOf(marker,marker.length);
        while (end > 0 && rest[end-1] === "\\") end = rest.indexOf(marker,end+1);
        if (end <= marker.length) continue;
        if (marker === "**" && rest[end+2] === "*" && rest.slice(2,end).includes("*")) end++;
        const el = tag === "spoiler" ? spoiler() : node(tag);
        const inside = marker === "***" ? el.appendChild(node("em")) : el;
        inline(inside,rest.slice(marker.length,end),depth+1);
        add(el,end+marker.length); matched = true; break;
      }
      if (!matched) pending += str[i++];
    }
    if (pending) parent.append(pending);
  }
  root.replaceChildren();
  const lines = source.split("\n");
  const fragment = document.createDocumentFragment();
  for (let i=0; i<lines.length; i++) {
    const line = lines[i];
    if (/^```/.test(line)) {
      const tail = line.slice(3);
      if (tail.endsWith("```")) {
        fragment.append(node("pre","",tail.slice(0,-3))); continue;
      }
      const block = /^[\w.+#-]*$/.test(tail) ? [] : [tail];
      while (i+1<lines.length && !/^```\s*$/.test(lines[i+1])) block.push(lines[++i]);
      i++;
      fragment.append(node("pre","",block.join("\n"))); continue;
    }
    const heading = line.match(/^(#{1,3}|-#)\s+(.+)$/);
    const list = line.match(/^([ \t]*)(?:([-*])|(\d+\.))\s+(.+)$/);
    let box = node("div");
    let text = line;
    if (heading) {
      if (heading[1] === "-#") box = node("small");
      else box.className = "h" + heading[1].length;
      text = heading[2];
    } else if (line.startsWith(">>> ")) {
      box.className = "quote";
      text = [line.slice(4),...lines.slice(i+1)].join("\n");
      i = lines.length;
    } else if (line.startsWith("> ")) {
      box.className = "quote";
      text = line.slice(2);
      while (lines[i+1]?.startsWith("> ")) text += "\n"+lines[++i].slice(2);
    } else if (list) {
      box.className = "list";
      box.append(node("span","",list[1]+(list[3] || "•")));
      inline(box.appendChild(node("span")),list[4]);
      fragment.append(box); continue;
    }
    if (text) inline(box,text);
    else box.append(node("br"));
    fragment.append(box);
  }
  root.append(fragment);
}
""",
}

if __name__ == "__main__":
    raise SystemExit(main())