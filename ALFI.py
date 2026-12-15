"""ALFI – Tickets und Nachrichten direkt in Discord."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import logging
import os
import sqlite3
import sys
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

import discord

LOG = logging.getLogger("tickets")
PANEL_BUTTON_ID = "support:create:v1"
COMPOSE_BUTTON_ID = "alfi:compose:v1"
DEFAULT_MESSAGE_CHANNEL = 1582504456807780464
SOCIAL_LINKS = (
    ("Instagram", "https://www.instagram.com/alfa_trading.de"),
    ("YouTube", "https://www.youtube.com/@alfa-trading"),
    ("Webseite", "https://www.alfa-trading.de/"),
)
PURPLE = 0x8556E9
GREEN = 0x20996B


@dataclass(frozen=True)
class Config:
    ticket_channel_id: int
    ticket_category_id: int
    archive_channel_id: int
    admin_id: int
    database: Path
    message_channel_id: int = DEFAULT_MESSAGE_CHANNEL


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
        "--message-channel-id",
        type=int,
        default=DEFAULT_MESSAGE_CHANNEL,
        help="Textkanal für das Discord-Panel zum Nachrichtenversand",
    )
    parser.add_argument(
        "--database",
        type=Path,
        default=Path(__file__).with_name("tickets.sqlite3"),
        help="SQLite-Datei für IDs und Ticketnummern",
    )
    # Frühere Startbefehle auf dem Pi funktionieren ohne Webserver weiter.
    parser.add_argument("--web-host", help=argparse.SUPPRESS)
    parser.add_argument("--web-port", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.web_host is not None or args.web_port is not None:
        LOG.warning("Das Discord-Panel ersetzt die Webseite. --web-host und --web-port entfallen.")
    del args.web_host, args.web_port
    ids = [v for k, v in vars(args).items() if k.endswith("_id")]
    if not all(0 < value < 2**63 for value in ids) or len(set(ids)) != len(ids):
        parser.error("Bitte fünf unterschiedliche, positive Discord-IDs angeben.")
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
        CREATE TABLE IF NOT EXISTS message_panels (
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
        CREATE TABLE IF NOT EXISTS custom_panels (
            message_id INTEGER PRIMARY KEY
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
    LOG.error("Fehler bei der Discord-Aktion (%s)", type(error).__name__)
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
            "Du erhältst einen privaten Kanal für das Gespräch mit dem Team."
        ),
        colour=PURPLE,
    )


def compose_panel_embed(bot_name: str) -> discord.Embed:
    embed = discord.Embed(
        title=f"Nachricht als {bot_name} senden",
        description=(
            "Gib einen Titel und deinen Text ein und wähle den Zielkanal. "
            "Unter deiner Nachricht erscheinen automatisch die Links zu Instagram, "
            "YouTube und unserer Webseite."
        ),
        colour=PURPLE,
    )
    embed.set_footer(text="Nur für Administratoren")
    return embed


class SocialLinks(discord.ui.View):
    """Reine URL-Buttons funktionieren auch, wenn der Bot gerade offline ist."""

    def __init__(self):
        super().__init__(timeout=None)
        for label, url in SOCIAL_LINKS:
            self.add_item(discord.ui.Button(label=label, url=url, row=0))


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


class ComposeView(PersistentView):
    @discord.ui.button(
        label="Bot nachricht senden",
        style=discord.ButtonStyle.primary,
        custom_id=COMPOSE_BUTTON_ID,
    )
    async def compose(self, interaction: discord.Interaction[TicketBot], button: discord.ui.Button):
        interaction.client.check_composer(interaction, interaction.message.id)
        await interaction.response.send_modal(ComposeMessage(interaction))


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


class PanelForm(discord.ui.Modal):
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


class DestinationSelect(discord.ui.ChannelSelect):
    def to_component_dict(self) -> dict:
        # discord.py 2.7.1 ergänzt diesen Wert auch bei Formularen, wo Discord ihn nicht vorsieht.
        data = super().to_component_dict()
        data.pop("disabled", None)
        return data


class ComposeMessage(PanelForm, title="Bot-Nachricht senden"):
    subject = discord.ui.Label(
        text="Titel",
        component=discord.ui.TextInput(placeholder="Titel der Nachricht", required=True, max_length=256),
    )
    body = discord.ui.Label(
        text="Text",
        component=discord.ui.TextInput(
            style=discord.TextStyle.paragraph,
            placeholder="Deine Nachricht mit Discord-Markdown …",
            required=True,
            max_length=4000,
        ),
    )
    destination = discord.ui.Label(
        text="Kanal",
        component=DestinationSelect(
            placeholder="Zielkanal auswählen",
            channel_types=[
                discord.ChannelType.text,
                discord.ChannelType.news,
                discord.ChannelType.voice,
                discord.ChannelType.stage_voice,
            ],
            required=True,
            min_values=1,
            max_values=1,
        ),
    )

    def __init__(self, source: discord.Interaction):
        super().__init__(source)
        self.submitted = False

    async def on_submit(self, interaction: discord.Interaction[TicketBot]) -> None:
        self.check_origin(interaction)
        bot = interaction.client
        bot.check_composer(interaction, self.source_message_id)
        if self.submitted:
            raise Notice("Dieses Formular wurde bereits abgeschickt.")
        subject = field_value(self.subject.component.value, "Titel", 256)
        body = field_value(self.body.component.value, "Text", 4000)
        choices = self.destination.component.values
        if len(choices) != 1:
            raise Notice("Bitte wähle genau einen Kanal aus.")
        # Discord liefert ein aufgelöstes Kanalobjekt oder nur die ID. Ausschließlich
        # den Kanal des ursprünglichen Servers aus dem aktuellen Cache verwenden.
        raw_id = str(getattr(choices[0], "id", choices[0]))
        if not raw_id.isdecimal() or len(raw_id) > 20:
            raise Notice("Die Kanalauswahl ist ungültig.")
        dest = interaction.guild.get_channel(int(raw_id))
        if not isinstance(dest, (discord.TextChannel, discord.VoiceChannel, discord.StageChannel)):
            raise Notice("Der ausgewählte Kanal ist nicht mehr verfügbar oder hat keinen Textchat.")
        if dest.guild.id != bot.guild_id or not dest.permissions_for(interaction.user).view_channel:
            raise Notice("Du hast keinen Zugriff auf diesen Zielkanal.")
        require_permissions(dest, "view_channel", "send_messages", "embed_links")
        self.submitted = True
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            sent = await dest.send(
                embed=discord.Embed(title=subject, description=body, colour=PURPLE),
                view=SocialLinks(),
                allowed_mentions=discord.AllowedMentions.none(),
                nonce=f"post:{interaction.id}",
            )
        except discord.Forbidden as exc:
            raise Notice("Discord verweigert den Versand. Prüfe die Botrechte im Zielkanal.") from exc
        except discord.NotFound as exc:
            raise Notice("Der Zielkanal wurde entfernt. Bitte wähle einen anderen Kanal.") from exc
        except (OSError, asyncio.TimeoutError) as exc:
            raise Notice("Versand unbestätigt. Prüfe den Zielkanal vor einem erneuten Versuch.") from exc
        try:
            await interaction.edit_original_response(
                content=f"In {dest.mention} gesendet. [Nachricht öffnen]({sent.jump_url})"
            )
        except (discord.HTTPException, OSError, asyncio.TimeoutError):
            LOG.warning("Nachricht %s gesendet. Private Bestätigung fehlgeschlagen.", sent.id)


class NewTicket(PanelForm, title="Ticket erstellen"):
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


class CloseTicket(PanelForm, title="Ticket schließen"):
    report = discord.ui.Label(
        text="Abschlussbericht",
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
        self.message_panel_id = None
        self.busy: set[int] = set()
        self.init_lock = asyncio.Lock()
        self.startup_failed = False

    async def setup_hook(self):
        self.add_view(PanelView())
        self.add_view(TicketView())
        self.add_view(ComposeView())

    async def on_ready(self):
        async with self.init_lock:
            self.panel_id = None
            self.message_panel_id = None
            try:
                await self.initialize()
            except (Notice, discord.DiscordException, sqlite3.Error, OSError, ValueError) as exc:
                self.startup_failed = True
                LOG.error("Start fehlgeschlagen. %s", error_text(exc))
                await self.close()
                return
            try:
                await self.initialize_message_panel()
            except (Notice, discord.DiscordException, sqlite3.Error, OSError, ValueError) as exc:
                LOG.error(
                    "Nachrichten-Panel im Kanal %d nicht verfügbar. %s Das Ticketsystem läuft weiter.",
                    self.cfg.message_channel_id,
                    error_text(exc),
                )

    async def initialize_message_panel(self) -> None:
        channel = self.get_channel(self.cfg.message_channel_id)
        if not isinstance(channel, discord.TextChannel) or channel.guild.id != self.guild_id:
            raise Notice("Wähle einen sichtbaren Textkanal auf demselben Server wie das Ticketsystem.")
        require_permissions(channel, "view_channel", "send_messages", "embed_links")
        self.message_panel_id = await self.publish_panel(channel, composer=True)
        LOG.info("Nachrichten-Panel bereit im Kanal %d.", channel.id)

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

    async def publish_panel(self, channel: discord.TextChannel, *, composer: bool = False) -> int:
        """Beide Panels unabhängig voneinander und über Neustarts hinweg wiederverwenden."""
        key = (channel.id, self.user.id)
        table = "message_panels" if composer else "bot_panels"
        saved = self.db.execute(
            f"SELECT message_id FROM {table} WHERE channel_id=? AND bot_id=?", key
        ).fetchone()
        if composer:
            embed, view = compose_panel_embed(channel.guild.me.display_name), ComposeView()
        else:
            embed, view = panel_embed(), PanelView()
        if saved:
            existing = channel.get_partial_message(saved["message_id"])
            try:
                # Eigene Anpassungen bleiben bei Discord. Die lokale Datenbank merkt sich nur die ID.
                if (
                    not composer
                    and self.db.execute(
                        "SELECT 1 FROM custom_panels WHERE message_id=?", (existing.id,)
                    ).fetchone()
                ):
                    try:
                        await channel.fetch_message(existing.id)
                    except discord.Forbidden:
                        LOG.warning("Angepasste Ticketnachricht konnte nicht geprüft werden.")
                    return existing.id
                await existing.edit(embed=embed, view=view)
                return existing.id
            except discord.NotFound as exc:
                if exc.code != 10008:  # Nur eine gelöschte Nachricht ersetzen.
                    raise
                self.db.execute("DELETE FROM custom_panels WHERE message_id=?", (existing.id,))
        msg = await channel.send(embed=embed, view=view)
        self.db.execute(
            f"INSERT OR REPLACE INTO {table} (channel_id, bot_id, message_id) VALUES (?, ?, ?)",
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

    def is_admin(self, member: discord.Member) -> bool:
        if self.admin is None or member.bot or member.guild.id != self.guild_id:
            return False
        if isinstance(self.admin, discord.Role):
            return member.get_role(self.admin.id) is not None
        return member.id == self.admin.id

    def check_composer(self, interaction, message_id: int) -> None:
        if (
            self.message_panel_id is None
            or message_id != self.message_panel_id
            or interaction.channel_id != self.cfg.message_channel_id
            or interaction.guild_id != self.guild_id
            or not isinstance(interaction.user, discord.Member)
        ):
            raise Notice("Bitte öffne das aktuelle Nachrichten-Panel auf diesem Server.")
        if not self.is_admin(interaction.user):
            raise Notice("Nur die konfigurierte Administration darf im Namen des Bots senden.")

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
        if not self.is_admin(member):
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

            await interaction.edit_original_response(content="Dein Abschlussbericht wurde übernommen.")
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


if __name__ == "__main__":
    raise SystemExit(main())
