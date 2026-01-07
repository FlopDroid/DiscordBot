# bot.py
import os
import json
import asyncio
import discord
from discord import app_commands, FFmpegPCMAudio
from discord.ext import commands
import yt_dlp
from typing import Optional

# ---------- Config ----------
TOKEN = os.environ.get("DISCORD_TOKEN")
if not TOKEN:
    raise RuntimeError("Set DISCORD_TOKEN environment variable")

INTENTS = discord.Intents.default()
INTENTS.message_content = True
INTENTS.members = True

DJ_ROLES_FILE = "dj_roles.json"

# yt-dlp + ffmpeg options
YTDL_OPTS = {
    'format': 'bestaudio/best',
    'quiet': True,
    'no_warnings': True,
    'default_search': 'ytsearch',
    'source_address': '0.0.0.0',
    'extract_flat': False,
    'nocheckcertificate': True,
}
FFMPEG_BEFORE_OPTS = "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5"
FFMPEG_OPTS = "-vn"

ytdl = yt_dlp.YoutubeDL(YTDL_OPTS)

# ---------- persistence ----------
def load_roles():
    if os.path.exists(DJ_ROLES_FILE):
        with open(DJ_ROLES_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}

def save_roles(d):
    with open(DJ_ROLES_FILE, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=2)

dj_roles = load_roles()  # mapping str(guild_id) -> int(role_id)

# ---------- helper: permission logic ----------
def is_member_dj_or_admin(member: discord.Member) -> bool:
    if member == member.guild.owner:
        return True
    if member.guild_permissions.manage_guild:
        return True
    role_id = dj_roles.get(str(member.guild.id))
    if role_id:
        role = member.guild.get_role(role_id)
        if role and role in member.roles:
            return True
    return False

async def is_dj_interaction(interaction: discord.Interaction) -> bool:
    if interaction.guild is None:
        return False
    # ensure Member object
    member = interaction.user
    if isinstance(member, discord.User):
        member = interaction.guild.get_member(member.id)
    if not isinstance(member, discord.Member):
        return False
    return is_member_dj_or_admin(member)

# ---------- yt-dlp helper ----------
async def extract_info(query: str, loop: Optional[asyncio.AbstractEventLoop] = None):
    loop = loop or asyncio.get_event_loop()
    def _extract():
        return ytdl.extract_info(query, download=False)
    data = await loop.run_in_executor(None, _extract)
    if not data:
        raise RuntimeError("No data returned by yt-dlp")
    if 'entries' in data and data['entries']:
        entry = data['entries'][0]
    else:
        entry = data
    audio_url = None
    if 'url' in entry and entry['url']:
        audio_url = entry['url']
    elif 'formats' in entry and entry['formats']:
        for f in reversed(entry['formats']):
            if f.get('acodec') and f.get('url'):
                audio_url = f['url']
                break
    if not audio_url:
        audio_url = entry.get('webpage_url')
    return {
        'title': entry.get('title'),
        'webpage_url': entry.get('webpage_url'),
        'url': audio_url,
        'duration': entry.get('duration'),
        'extractor': entry.get('extractor'),
    }

# ---------- Guild player ----------
class GuildPlayer:
    def __init__(self, bot: commands.Bot, guild: discord.Guild):
        self.bot = bot
        self.guild = guild
        self.queue = asyncio.Queue()
        self.voice_client: Optional[discord.VoiceClient] = None
        self.current = None
        self.task = bot.loop.create_task(self.player_loop())

    async def player_loop(self):
        while True:
            item = await self.queue.get()
            self.current = item
            src = item.get('url')
            if not src:
                self.current = None
                continue
            if not self.voice_client or not self.voice_client.is_connected():
                self.current = None
                continue

            done = asyncio.Event()
            def after_play(err):
                if err:
                    print("Playback error:", err)
                self.bot.loop.call_soon_threadsafe(done.set)

            audio = FFmpegPCMAudio(src, before_options=FFMPEG_BEFORE_OPTS, options=FFMPEG_OPTS)
            try:
                self.voice_client.play(audio, after=after_play)
            except Exception as e:
                print("Play error:", e)
                self.bot.loop.call_soon_threadsafe(done.set)
            await done.wait()

            if item.get('auto_leave'):
                try:
                    await self.voice_client.disconnect()
                    self.voice_client = None
                except Exception:
                    pass

            self.current = None
            await asyncio.sleep(0.1)

    async def enqueue(self, item):
        await self.queue.put(item)

    async def clear_and_disconnect(self):
        while not self.queue.empty():
            try:
                self.queue.get_nowait()
                self.queue.task_done()
            except Exception:
                break
        if self.voice_client and self.voice_client.is_connected():
            try:
                self.voice_client.stop()
                await self.voice_client.disconnect()
            except Exception:
                pass

# ---------- Bot setup ----------
bot = commands.Bot(command_prefix="/", intents=INTENTS)  # prefix unused; slash only
players: dict[int, GuildPlayer] = {}

def get_player_for_guild(guild: discord.Guild) -> GuildPlayer:
    if guild.id not in players:
        players[guild.id] = GuildPlayer(bot, guild)
    return players[guild.id]

@bot.event
async def on_ready():
    # sync slash commands
    try:
        await bot.tree.sync()
        print("Slash commands synced.")
    except Exception as e:
        print("Failed to sync slash commands:", e)
    print(f"Logged in as {bot.user} — ready.")

# ---------- Slash commands ----------
# 1) role management: only guild managers can set/clear
@bot.tree.command(name="setdjrole", description="Ορίζει το DJ role (Manage Server required)")
async def slash_setdjrole(interaction: discord.Interaction, role: discord.Role):
    if interaction.guild is None:
        return await interaction.response.send_message("Αυτή η εντολή δουλεύει μόνο σε server.", ephemeral=True)
    member = interaction.user
    if isinstance(member, discord.User):
        member = interaction.guild.get_member(member.id)
    if not member.guild_permissions.manage_guild:
        return await interaction.response.send_message("Χρειάζεσαι Manage Server για να χρησιμοποιήσεις αυτή την εντολή.", ephemeral=True)
    dj_roles[str(interaction.guild.id)] = role.id
    save_roles(dj_roles)
    await interaction.response.send_message(f"Ορίστηκε DJ role: **{role.name}**")

@bot.tree.command(name="cleardjrole", description="Αφαιρεί το DJ role (Manage Server required)")
async def slash_cleardjrole(interaction: discord.Interaction):
    if interaction.guild is None:
        return await interaction.response.send_message("Αυτή η εντολή δουλεύει μόνο σε server.", ephemeral=True)
    member = interaction.user
    if isinstance(member, discord.User):
        member = interaction.guild.get_member(member.id)
    if not member.guild_permissions.manage_guild:
        return await interaction.response.send_message("Χρειάζεσαι Manage Server για να χρησιμοποιήσεις αυτή την εντολή.", ephemeral=True)
    gid = str(interaction.guild.id)
    if gid in dj_roles:
        dj_roles.pop(gid)
        save_roles(dj_roles)
        return await interaction.response.send_message("Το DJ role αφαιρέθηκε.")
    return await interaction.response.send_message("Δεν υπήρχε DJ role για αυτόν τον server.", ephemeral=True)

@bot.tree.command(name="showdjrole", description="Δείχνει το DJ role αυτού του server")
async def slash_showdjrole(interaction: discord.Interaction):
    if interaction.guild is None:
        return await interaction.response.send_message("Αυτή η εντολή δουλεύει μόνο σε server.", ephemeral=True)
    gid = str(interaction.guild.id)
    role_id = dj_roles.get(gid)
    if role_id:
        role = interaction.guild.get_role(role_id)
        if role:
            return await interaction.response.send_message(f"Το DJ role είναι: **{role.name}**")
    await interaction.response.send_message("Δεν έχει οριστεί DJ role σε αυτόν τον server.", ephemeral=True)

# 2) join
@bot.tree.command(name="join", description="Φέρνει το bot στο voice channel σου (DJ role/Manage Server)")
@app_commands.check(is_dj_interaction)
async def slash_join(interaction: discord.Interaction):
    await interaction.response.defer(thinking=False)
    if interaction.guild is None:
        return await interaction.followup.send("Αυτή η εντολή δουλεύει μόνο σε server.", ephemeral=True)
    member = interaction.user
    if isinstance(member, discord.User):
        member = interaction.guild.get_member(member.id)
    if not member or not member.voice or not member.voice.channel:
        return await interaction.followup.send("Πρέπει να είσαι σε voice κανάλι για να καλέσεις το bot.", ephemeral=True)
    ch = member.voice.channel
    player = get_player_for_guild(interaction.guild)
    if player.voice_client and player.voice_client.is_connected():
        await player.voice_client.move_to(ch)
        return await interaction.followup.send(f"Μεταφέρθηκα στο: **{ch.name}**")
    vc = await ch.connect()
    player.voice_client = vc
    await interaction.followup.send(f"Συνδέθηκα στο: **{ch.name}**")

# 3) play
@bot.tree.command(name="play", description="Παίζει/προσθέτει στην ουρά: youtube, m3u, soundcloud, twitch, vimeo, spotify->youtube")
@app_commands.describe(query="URL ή όνομα για αναζήτηση")
@app_commands.check(is_dj_interaction)
async def slash_play(interaction: discord.Interaction, query: str):
    await interaction.response.defer(thinking=True)
    if interaction.guild is None:
        return await interaction.followup.send("Αυτή η εντολή δουλεύει μόνο σε server.", ephemeral=True)
    member = interaction.user
    if isinstance(member, discord.User):
        member = interaction.guild.get_member(member.id)
    if not member or not member.voice or not member.voice.channel:
        return await interaction.followup.send("Πρέπει να βρίσκεσαι σε voice κανάλι για να χρησιμοποιήσεις το play.", ephemeral=True)
    player = get_player_for_guild(interaction.guild)
    if not player.voice_client or not player.voice_client.is_connected():
        vc = await member.voice.channel.connect()
        player.voice_client = vc
    try:
        info = await extract_info(query)
    except Exception as e:
        return await interaction.followup.send(f"Σφάλμα κατά την αναζήτηση/εξαγωγή: {e}", ephemeral=True)
    item = {'title': info.get('title'), 'webpage_url': info.get('webpage_url'), 'url': info.get('url'), 'auto_leave': False}
    await player.enqueue(item)
    await interaction.followup.send(f"Προστέθηκε στην ουρά: **{item['title']}**")

# 4) playleave
@bot.tree.command(name="playleave", description="Παίζει ένα track και φεύγει όταν τελειώσει (DJ role/Manage Server)")
@app_commands.describe(query="URL ή όνομα για αναζήτηση")
@app_commands.check(is_dj_interaction)
async def slash_playleave(interaction: discord.Interaction, query: str):
    await interaction.response.defer(thinking=True)
    if interaction.guild is None:
        return await interaction.followup.send("Αυτή η εντολή δουλεύει μόνο σε server.", ephemeral=True)
    member = interaction.user
    if isinstance(member, discord.User):
        member = interaction.guild.get_member(member.id)
    if not member or not member.voice or not member.voice.channel:
        return await interaction.followup.send("Πρέπει να βρίσκεσαι σε voice κανάλι για να χρησιμοποιήσεις το playleave.", ephemeral=True)
    player = get_player_for_guild(interaction.guild)
    if not player.voice_client or not player.voice_client.is_connected():
        vc = await member.voice.channel.connect()
        player.voice_client = vc
    try:
        info = await extract_info(query)
    except Exception as e:
        return await interaction.followup.send(f"Σφάλμα: {e}", ephemeral=True)
    item = {'title': info.get('title'), 'webpage_url': info.get('webpage_url'), 'url': info.get('url'), 'auto_leave': True}
    await player.enqueue(item)
    await interaction.followup.send(f"Προστέθηκε (auto-leave): **{item['title']}**")

# 5) skip
@bot.tree.command(name="skip", description="Παράλειψη τρέχοντος κομματιού (DJ role/Manage Server)")
@app_commands.check(is_dj_interaction)
async def slash_skip(interaction: discord.Interaction):
    await interaction.response.defer(thinking=False)
    if interaction.guild is None:
        return await interaction.followup.send("Αυτή η εντολή δουλεύει μόνο σε server.", ephemeral=True)
    player = get_player_for_guild(interaction.guild)
    if player.voice_client and player.voice_client.is_playing():
        player.voice_client.stop()
        return await interaction.followup.send("Παράλειψα το τρέχον κομμάτι.")
    return await interaction.followup.send("Δεν υπάρχει ενεργό κομμάτι για skip.", ephemeral=True)

# 6) stop
@bot.tree.command(name="stop", description="Σταματά και αδειάζει την ουρά (DJ role/Manage Server)")
@app_commands.check(is_dj_interaction)
async def slash_stop(interaction: discord.Interaction):
    await interaction.response.defer(thinking=False)
    if interaction.guild is None:
        return await interaction.followup.send("Αυτή η εντολή δουλεύει μόνο σε server.", ephemeral=True)
    player = get_player_for_guild(interaction.guild)
    await player.clear_and_disconnect()
    await interaction.followup.send("Σταμάτησα και αδειάσα την ουρά.")

# 7) playlist group -> /playlist search
playlist_group = app_commands.Group(name="playlist", description="Playlist commands")

@playlist_group.command(name="search", description="Αναζήτηση (top 5) στο YouTube")
@app_commands.describe(query="όνομα τραγουδιού ή καλλιτέχνη")
@app_commands.check(is_dj_interaction)
async def playlist_search(interaction: discord.Interaction, query: str):
    await interaction.response.defer(thinking=True)
    try:
        data = ytdl.extract_info(f"ytsearch5:{query}", download=False)
        entries = data.get('entries', [])
        if not entries:
            return await interaction.followup.send("Δεν βρέθηκαν αποτελέσματα.", ephemeral=True)
        lines = ["**Αποτελέσματα αναζήτησης (top 5):**"]
        for i, e in enumerate(entries, start=1):
            title = e.get('title')
            url = e.get('webpage_url')
            dur = e.get('duration') or 0
            mins = f"{dur//60}:{dur%60:02d}" if dur else "??:??"
            lines.append(f"{i}. {title} [{mins}] — `{url}`")
        lines.append("\nΧρησιμοποίησε `/play` με το URL για να παίξεις κάποιο από αυτά.")
        await interaction.followup.send("\n".join(lines))
    except Exception as e:
        await interaction.followup.send(f"Σφάλμα αναζήτησης: {e}", ephemeral=True)

# add playlist group to tree
bot.tree.add_command(playlist_group)

# 8) utility: ping, tip, help
@bot.tree.command(name="ping", description="Latency του bot")
async def slash_ping(interaction: discord.Interaction):
    await interaction.response.send_message(f"Pong! Latency: **{bot.latency*1000:.0f}ms**")

@bot.tree.command(name="tip", description="Link υποστήριξης")
async def slash_tip(interaction: discord.Interaction):
    await interaction.response.send_message("Αν θέλεις να υποστηρίξεις: https://example.com/donate — Ευχαριστώ!")

@bot.tree.command(name="help", description="Λίστα εντολών και permissions")
async def slash_help(interaction: discord.Interaction):
    help_text = (
        "**Λίστα slash εντολών και permissions**\n\n"
        "/setdjrole <role> — (Manage Server) ορίζει το DJ role.\n"
        "/cleardjrole — (Manage Server) αφαιρεί το DJ role.\n"
        "/showdjrole — δείχνει το DJ role.\n\n"
        "/join — (DJ role ή Manage Server) φέρνει/μεταφέρει το bot στο voice channel.\n"
        "/play <query> — (DJ role ή Manage Server) προσθέτει στην ουρά.\n"
        "/playleave <query> — (DJ role ή Manage Server) παίζει και φεύγει μετά.\n"
        "/skip — (DJ role ή Manage Server) παραλείπει το τρέχον κομμάτι.\n"
        "/stop — (DJ role ή Manage Server) σταματά και αδειάζει την ουρά.\n"
        "/playlist search <query> — (DJ role ή Manage Server) αναζήτηση YouTube (top 5).\n\n"
        "/ping, /tip — ανοιχτές σε όλους.\n"
    )
    await interaction.response.send_message(help_text)

# ---------- error handler for app command checks ----------
@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    if isinstance(error, app_commands.CheckFailure):
        try:
            await interaction.response.send_message("Δεν έχεις δικαίωμα να χρησιμοποιήσεις αυτή την εντολή (DJ role ή Manage Server).", ephemeral=True)
        except Exception:
            pass
    else:
        try:
            await interaction.response.send_message(f"Σφάλμα: {error}", ephemeral=True)
        except Exception:
            pass

# ---------- Run ----------
bot.run(TOKEN)