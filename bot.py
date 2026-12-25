import os, json, sqlite3, asyncio, logging, calendar
from datetime import datetime, date, time, timedelta
from zoneinfo import ZoneInfo

import discord
from discord import app_commands
from discord.ext import commands

BASE = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(BASE, "config.json"), "r", encoding="utf-8") as f:
    CFG = json.load(f)

TZ = ZoneInfo(CFG.get("timezone", "Europe/Moscow"))
DB_PATH = os.path.join(BASE, CFG.get("database", "data/vacations.sqlite3"))
LOG_PATH = os.path.join(BASE, "logs/bot.log")
os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.FileHandler(LOG_PATH, encoding="utf-8"), logging.StreamHandler()]
)
log = logging.getLogger("karateli-vacation")

def now():
    return datetime.now(TZ)

def db():
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    return con

def init_db():
    with db() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS applications(
          id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL,
          user_id INTEGER NOT NULL, game_nick TEXT NOT NULL, department TEXT,
          rank_name TEXT, reason TEXT NOT NULL, start_at TEXT NOT NULL, end_at TEXT NOT NULL,
          status TEXT NOT NULL DEFAULT 'pending', reviewer_id INTEGER, reviewer_name TEXT,
          created_at TEXT NOT NULL, original_nick TEXT, vacation_role_added INTEGER DEFAULT 0,
          source TEXT DEFAULT 'application'
        );
        CREATE TABLE IF NOT EXISTS events(
          id INTEGER PRIMARY KEY AUTOINCREMENT, application_id INTEGER, guild_id INTEGER,
          user_id INTEGER, event_type TEXT, event_at TEXT, details TEXT
        );
        CREATE TABLE IF NOT EXISTS members(
          guild_id INTEGER, user_id INTEGER, original_nick TEXT, last_seen_nick TEXT,
          department TEXT, rank_name TEXT, PRIMARY KEY(guild_id,user_id)
        );
        """)
        c.commit()

def add_event(app_id, guild_id, user_id, event_type, details=""):
    stamp = now().isoformat()
    with db() as c:
        c.execute("INSERT INTO events(application_id,guild_id,user_id,event_type,event_at,details) VALUES(?,?,?,?,?,?)",
                  (app_id, guild_id, user_id, event_type, stamp, details))
        c.commit()
    asyncio.create_task(sheets_append(app_id, guild_id, user_id, event_type, stamp, details))

async def sheets_append(app_id, guild_id, user_id, event_type, stamp, details):
    try:
        import gspread
        from google.oauth2.service_account import Credentials
        key_path = os.path.join(BASE, CFG.get("google_credentials", "credentials/google_credentials.json"))
        if not os.path.exists(key_path):
            log.info("Google credentials not installed; Sheets sync skipped.")
            return
        scopes = ["https://www.googleapis.com/auth/spreadsheets"]
        creds = Credentials.from_service_account_file(key_path, scopes=scopes)
        gc = gspread.authorize(creds)
        sh = gc.open_by_key(CFG["google_sheet_id"])
        ws = sh.worksheet(CFG.get("google_worksheet", "История отпусков"))
        app = None
        if app_id:
            with db() as c:
                app = c.execute("SELECT * FROM applications WHERE id=?", (app_id,)).fetchone()
        guild = bot.get_guild(guild_id) if guild_id else None
        member = guild.get_member(user_id) if guild and user_id else None
        user_text = str(member) if member else str(user_id or "")
        row = [
            f"EV-{int(datetime.now().timestamp()*1000)}", stamp, app_id or "",
            str(user_id or ""), user_text,
            app["game_nick"] if app else "", app["department"] if app else "",
            app["rank_name"] if app else "", event_type,
            app["created_at"] if app else "", app["start_at"] if app else "",
            app["end_at"] if app else "", "", app["reason"] if app else "",
            app["status"] if app else "", app["reviewer_name"] if app else "",
            "", "", "", details, "", ""
        ]
        await asyncio.to_thread(ws.append_row, row, value_input_option="USER_ENTERED")
    except Exception:
        log.exception("Google Sheets append failed")

def department_role_mapping():
    """Return {role_id: department_name} from the nested config."""
    result = {}
    for name, item in CFG.get("departments", {}).items():
        rid = item.get("department_role_id") or item.get("role")
        if str(rid).isdigit():
            result[int(rid)] = name
    # Backward compatibility with older configs.
    for rid, label in CFG.get("department_roles", {}).items():
        if str(rid).isdigit():
            result[int(rid)] = label
    return result


def role_name_for(member, mapping):
    roles = {r.id for r in member.roles}
    for rid, label in mapping.items():
        try:
            if int(rid) in roles:
                return label
        except (ValueError, TypeError):
            continue
    return ""


def get_department(member):
    return role_name_for(member, department_role_mapping())


def get_rank(member):
    return role_name_for(member, CFG.get("rank_roles", {}))


def all_lead_role_ids():
    ids = set()
    family = CFG.get("family_roles", {})
    for key in ("family_head_role_id", "family_deputy_role_id", "temporary_family_head_role_id"):
        value = family.get(key)
        if str(value).isdigit():
            ids.add(int(value))
    for item in CFG.get("departments", {}).values():
        for key in ("head_role_id", "deputy_role_id"):
            value = item.get(key)
            if str(value).isdigit():
                ids.add(int(value))
    ids.update(int(x) for x in CFG.get("lead_role_ids", []) if str(x).isdigit())
    return ids


def is_lead(member):
    return member.guild_permissions.administrator or any(r.id in all_lead_role_ids() for r in member.roles)


def approval_mentions(member):
    """Build the reviewer mentions according to the applicant's leadership role."""
    family = CFG.get("family_roles", {})
    family_head = family.get("family_head_role_id")
    family_deputy = family.get("family_deputy_role_id")
    temp_head = family.get("temporary_family_head_role_id")
    dept_name = get_department(member)
    dept = CFG.get("departments", {}).get(dept_name, {})
    dept_head = dept.get("head_role_id")
    dept_deputy = dept.get("deputy_role_id")
    role_ids = {r.id for r in member.roles}

    def has(value):
        return str(value).isdigit() and int(value) in role_ids

    # A department head's own application goes to family leadership.
    if has(dept_head):
        selected = [family_head, family_deputy]
    # A deputy department head's application goes to their department head
    # and family leadership.
    elif has(dept_deputy):
        selected = [dept_head, family_head, family_deputy]
    else:
        selected = [dept_head, dept_deputy, family_head, family_deputy]

    # Temporary family head is included as a substitute approver where relevant.
    if has(family_head):
        selected = [temp_head]
    elif has(family_deputy):
        selected = [family_head, temp_head]

    unique = []
    for value in selected:
        if str(value).isdigit() and int(value) not in unique:
            unique.append(int(value))
    return " ".join(f"<@&{rid}>" for rid in unique)

def parse_date(s):
    return datetime.strptime(s, "%d.%m.%Y").date()

async def apply_vacation(member, app):
    guild = member.guild
    role_id = int(CFG.get("vacation_role_id", 0) or 0)
    role = guild.get_role(role_id) if role_id else discord.utils.get(guild.roles, name=CFG.get("vacation_role_name", "Отпуск"))
    if role and role not in member.roles:
        await member.add_roles(role, reason=f"Отпуск по заявлению №{app['id']}")
    old_nick = member.nick or member.name
    # Keep the first known nickname for correct restoration.
    with db() as c:
        row = c.execute("SELECT original_nick FROM members WHERE guild_id=? AND user_id=?", (guild.id, member.id)).fetchone()
        original = row["original_nick"] if row and row["original_nick"] else old_nick
        c.execute("""INSERT INTO members(guild_id,user_id,original_nick,last_seen_nick,department,rank_name)
                     VALUES(?,?,?,?,?,?) ON CONFLICT(guild_id,user_id) DO UPDATE SET
                     last_seen_nick=excluded.last_seen_nick, department=excluded.department, rank_name=excluded.rank_name""",
                  (guild.id, member.id, original, member.nick or member.name, app["department"], app["rank_name"]))
        c.commit()
    prefix = CFG.get("vacation_nickname_prefix", "Отпуск")
    target = f"{prefix} {app['game_nick']}".strip()[:32]
    await member.edit(nick=target, reason=f"Отпуск по заявлению №{app['id']}")
    with db() as c:
        c.execute("UPDATE applications SET original_nick=?, vacation_role_added=1 WHERE id=?", (original, app["id"]))
        c.commit()

async def end_vacation(member, app, reason):
    guild = member.guild
    role_id = int(CFG.get("vacation_role_id", 0) or 0)
    role = guild.get_role(role_id) if role_id else discord.utils.get(guild.roles, name=CFG.get("vacation_role_name", "Отпуск"))
    if role and role in member.roles:
        await member.remove_roles(role, reason=reason)
    with db() as c:
        row = c.execute("SELECT original_nick FROM members WHERE guild_id=? AND user_id=?", (guild.id, member.id)).fetchone()
        original = row["original_nick"] if row else None
    if original:
        try:
            await member.edit(nick=original, reason=reason)
        except discord.Forbidden:
            log.warning("Cannot restore nickname for %s", member.id)
    with db() as c:
        c.execute("UPDATE applications SET status='completed' WHERE id=?", (app["id"],))
        c.execute("UPDATE members SET original_nick=NULL WHERE guild_id=? AND user_id=?", (guild.id, member.id))
        c.commit()
    add_event(app["id"], guild.id, member.id, reason, "Отпуск завершён; роль и никнейм восстановлены.")

class DatePicker(discord.ui.View):
    def __init__(self, owner_id, stage="start", selected_start=None, year=None, month=None):
        super().__init__(timeout=300)
        self.owner_id = owner_id
        self.stage = stage
        self.selected_start = selected_start
        today = now().date()
        self.year = year or today.year
        self.month = month or today.month
        self.build()

    def build(self):
        self.clear_items()
        self.add_item(CalendarYear(self.year))
        self.add_item(CalendarMonth(self.year, self.month))
        self.add_item(CalendarDay(self.year, self.month, self.owner_id, self.stage, self.selected_start, 1, 25))
        days_in_month = calendar.monthrange(self.year, self.month)[1]
        if days_in_month > 25:
            self.add_item(CalendarDay(self.year, self.month, self.owner_id, self.stage, self.selected_start, 26, days_in_month))
        self.add_item(CalendarNav(-1, self.year, self.month, self.owner_id, self.stage, self.selected_start))
        self.add_item(CalendarNav(1, self.year, self.month, self.owner_id, self.stage, self.selected_start))

    async def interaction_check(self, interaction):
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("Эта форма принадлежит другому сотруднику.", ephemeral=True)
            return False
        return True


class CalendarYear(discord.ui.Select):
    def __init__(self, year):
        current_year = now().year
        years = range(current_year, current_year + 11)
        options = [
            discord.SelectOption(label=str(y), value=str(y), default=(y == year))
            for y in years
        ]
        # If a saved/current selection is outside the normal range, include it.
        if year not in years:
            options.append(discord.SelectOption(label=str(year), value=str(year), default=True))
        super().__init__(placeholder=f"Год: {year}", options=options[:25], row=0)

    async def callback(self, interaction):
        v = self.view
        v.year = int(self.values[0])
        v.build()
        await interaction.response.edit_message(
            embed=calendar_text(v.year, v.month, v.stage, v.selected_start), view=v
        )


class CalendarMonth(discord.ui.Select):
    def __init__(self, year, month):
        options = [discord.SelectOption(label=MONTHS_RU[m-1], value=str(m), default=(m == month)) for m in range(1, 13)]
        super().__init__(placeholder=f"Месяц: {MONTHS_RU[month-1]}", options=options, row=1)
        self.year = year

    async def callback(self, interaction):
        v = self.view
        v.month = int(self.values[0])
        v.build()
        await interaction.response.edit_message(embed=calendar_text(v.year, v.month, v.stage, v.selected_start), view=v)


class CalendarDay(discord.ui.Select):
    def __init__(self, year, month, owner_id, stage, selected_start, first_day=1, last_day=25):
        days = calendar.monthrange(year, month)[1]
        last = min(last_day, days)
        opts = [
            discord.SelectOption(label=f"{d:02d}", value=str(d))
            for d in range(first_day, last + 1)
        ]
        super().__init__(
            placeholder="Выбери день (1–25)" if first_day == 1 else "Выбери день (26–31)",
            options=opts,
            row=2 if first_day == 1 else 3
        )
        self.year, self.month, self.stage, self.selected_start = year, month, stage, selected_start

    async def callback(self, interaction):
        chosen = date(self.year, self.month, int(self.values[0]))
        if chosen < now().date():
            await interaction.response.send_message("Нельзя выбрать дату в прошлом.", ephemeral=True)
            return
        if self.stage == "start":
            view = DatePicker(interaction.user.id, "end", chosen)
            await interaction.response.edit_message(
                embed=calendar_text(view.year, view.month, "end", chosen), view=view
            )
        else:
            if not self.selected_start or chosen < self.selected_start:
                await interaction.response.send_message("Дата окончания не может быть раньше начала.", ephemeral=True)
                return
            days_count = (chosen - self.selected_start).days + 1
            if days_count < int(CFG.get("min_vacation_days", 1)):
                await interaction.response.send_message("Минимальная продолжительность — 1 день.", ephemeral=True)
                return
            if days_count > int(CFG.get("max_vacation_days", 30)):
                await interaction.response.send_message("Максимальная продолжительность — 30 дней.", ephemeral=True)
                return
            modal = ApplicationModal(self.selected_start, chosen)
            await interaction.response.send_modal(modal)


class CalendarNav(discord.ui.Button):
    def __init__(self, delta, year, month, owner_id, stage, selected_start):
        super().__init__(label="←" if delta < 0 else "→", style=discord.ButtonStyle.secondary, row=4)
        self.delta, self.year, self.month, self.stage, self.selected_start = delta, year, month, stage, selected_start

    async def callback(self, interaction):
        m = self.month + self.delta
        y = self.year
        if m < 1:
            m = 12
            y -= 1
        if m > 12:
            m = 1
            y += 1
        if y < now().year:
            y = now().year
            m = now().month
        v = DatePicker(interaction.user.id, self.stage, self.selected_start, y, m)
        await interaction.response.edit_message(
            embed=calendar_text(y, m, self.stage, self.selected_start), view=v
        )

MONTHS_RU = ["Январь", "Февраль", "Март", "Апрель", "Май", "Июнь",
              "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь"]

def calendar_text(y, m, stage, start=None):
    title = "Выбери начало отпуска" if stage == "start" else "Выбери окончание отпуска"
    embed = discord.Embed(
        title=f"💀 КАРАТЕЛИ | {title}",
        description=(
            f"**{MONTHS_RU[m-1]} {y}**\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "1. Выбери месяц в первом списке.\n"
            "2. Выбери нужный день в списке ниже.\n"
            "3. Для перехода между месяцами используй стрелки."
        ),
        color=discord.Color.from_rgb(145, 24, 35)
    )
    if start:
        embed.add_field(name="📅 Дата начала", value=start.strftime("%d.%m.%Y"), inline=True)
    embed.add_field(name="⏳ Продолжительность", value="От 1 до 30 дней", inline=True)
    embed.set_footer(text="КАРАТЕЛИ • Система отпусков")
    return embed

class ApplicationModal(discord.ui.Modal, title="Заявление на отпуск"):
    game_nick = discord.ui.TextInput(label="Игровой ник (Имя Фамилия)", max_length=64)
    reason = discord.ui.TextInput(label="Причина отпуска", style=discord.TextStyle.paragraph, max_length=500)
    def __init__(self, start, end):
        super().__init__()
        self.start, self.end = start, end
    async def on_submit(self, interaction):
        member = interaction.user
        if not isinstance(member, discord.Member):
            await interaction.response.send_message("Подача доступна на сервере.", ephemeral=True); return
        with db() as c:
            active = c.execute("SELECT id FROM applications WHERE guild_id=? AND user_id=? AND status IN ('approved','active')", (member.guild.id, member.id)).fetchone()
            pending = c.execute("SELECT id FROM applications WHERE guild_id=? AND user_id=? AND status='pending'", (member.guild.id, member.id)).fetchone()
        if active or pending:
            await interaction.response.send_message("У тебя уже есть активный отпуск или заявление на рассмотрении.", ephemeral=True); return
        dept = get_department(member) or "Не определено"
        rank = get_rank(member) or "Не определено"
        created = now().isoformat()
        with db() as c:
            cur = c.execute("""INSERT INTO applications(guild_id,user_id,game_nick,department,rank_name,reason,start_at,end_at,status,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (member.guild.id, member.id, str(self.game_nick), dept, rank, str(self.reason),
                 datetime.combine(self.start,time.min,TZ).isoformat(), datetime.combine(self.end,time.max,TZ).isoformat(), "pending", created))
            app_id = cur.lastrowid; c.commit()
            app = c.execute("SELECT * FROM applications WHERE id=?", (app_id,)).fetchone()
        add_event(app_id, member.guild.id, member.id, "Подача заявления", str(self.reason))
        channel_id = int(CFG.get("review_channel_id", 0) or 0)
        channel = bot.get_channel(channel_id)
        if channel:
            embed = app_embed(app, member)
            await channel.send(content=approval_mentions(member), embed=embed, view=ReviewView(app_id), allowed_mentions=discord.AllowedMentions(roles=True, users=False, everyone=False))
        await interaction.response.send_message(f"Заявление №{app_id} отправлено руководству семьи.", ephemeral=True)

def status_label(status):
    return {
        "pending": "🟡 На рассмотрении",
        "approved": "🟢 Одобрено",
        "active": "🏖️ В отпуске",
        "rejected": "🔴 Отказано",
        "cancelled": "⚪ Отменено",
        "completed": "✅ Завершено",
        "interrupted": "↩️ Прервано"
    }.get(status, "На рассмотрении")


def app_embed(app, member=None):
    e = discord.Embed(title=f"Заявление на отпуск №{app['id']}", color=0xA92C32)
    e.add_field(name="Сотрудник", value=f"{member.mention if member else app['user_id']} · {app['game_nick']}", inline=False)
    e.add_field(name="Подразделение / звание", value=f"{app['department']} / {app['rank_name']}", inline=False)
    e.add_field(name="Период", value=f"{datetime.fromisoformat(app['start_at']).strftime('%d.%m.%Y')} — {datetime.fromisoformat(app['end_at']).strftime('%d.%m.%Y')}", inline=False)
    e.add_field(name="Причина", value=app["reason"][:1024], inline=False)
    e.add_field(name="Статус", value=status_label(app["status"]), inline=True)
    return e

class ReviewView(discord.ui.View):
    def __init__(self, app_id):
        super().__init__(timeout=None)
        self.app_id = app_id
    async def interaction_check(self, interaction):
        if not is_lead(interaction.user):
            await interaction.response.send_message("Рассматривать заявления может только руководство семьи.", ephemeral=True); return False
        return True
    @discord.ui.button(label="Одобрить", style=discord.ButtonStyle.success, custom_id="karateli:approve")
    async def approve(self, interaction, button):
        await decide(interaction, self.app_id, True)
    @discord.ui.button(label="Отказать", style=discord.ButtonStyle.danger, custom_id="karateli:reject")
    async def reject(self, interaction, button):
        await interaction.response.send_modal(RejectModal(self.app_id))

class RejectModal(discord.ui.Modal, title="Причина отказа"):
    reason = discord.ui.TextInput(label="Укажи причину отказа", style=discord.TextStyle.paragraph, max_length=500)
    def __init__(self, app_id):
        super().__init__(); self.app_id=app_id
    async def on_submit(self, interaction):
        await decide(interaction, self.app_id, False, str(self.reason))

async def decide(interaction, app_id, approve, reject_reason=""):
    with db() as c:
        app = c.execute("SELECT * FROM applications WHERE id=?", (app_id,)).fetchone()
        if not app or app["status"] != "pending":
            await interaction.response.send_message("Заявление уже обработано или не найдено.", ephemeral=True); return
        c.execute("UPDATE applications SET status=?, reviewer_id=?, reviewer_name=? WHERE id=?",
                  ("approved" if approve else "rejected", interaction.user.id, str(interaction.user), app_id))
        c.commit()
        app = c.execute("SELECT * FROM applications WHERE id=?", (app_id,)).fetchone()
    add_event(app_id, app["guild_id"], app["user_id"], "Одобрение" if approve else "Отказ", reject_reason or str(interaction.user))
    guild = interaction.guild
    member = guild.get_member(app["user_id"]) if guild else None
    if approve and member:
        await apply_vacation(member, app)
        with db() as c:
            c.execute("UPDATE applications SET status='active' WHERE id=?", (app_id,)); c.commit()
        add_event(app_id, guild.id, member.id, "Начало отпуска", "Роль и никнейм изменены автоматически.")
    try:
        user = await bot.fetch_user(app["user_id"])
        msg = f"Твоё заявление №{app_id} одобрено." if approve else f"Твоё заявление №{app_id} отклонено. Причина: {reject_reason}"
        await user.send(msg)
    except Exception:
        pass
    await interaction.response.send_message("Решение сохранено.", ephemeral=True)
    if interaction.message:
        await interaction.message.edit(embed=app_embed(app, member), view=None)

class VacationPanel(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)
    @discord.ui.button(label="Подать заявление", style=discord.ButtonStyle.danger, emoji="📝", custom_id="karateli:panel:apply")
    async def apply(self, interaction, button):
        v = DatePicker(interaction.user.id)
        await interaction.response.send_message(embed=calendar_text(v.year,v.month,"start"), view=v, ephemeral=True)
    @discord.ui.button(label="Мои заявления", style=discord.ButtonStyle.secondary, emoji="📄", custom_id="karateli:panel:mine")
    async def mine(self, interaction, button):
        with db() as c:
            rows = c.execute("SELECT * FROM applications WHERE guild_id=? AND user_id=? ORDER BY id DESC LIMIT 10",
                             (interaction.guild.id, interaction.user.id)).fetchall()
        if not rows:
            await interaction.response.send_message("Заявлений пока нет.", ephemeral=True); return
        lines = [f"**№{r['id']}** — {status_label(r['status'])} · {datetime.fromisoformat(r['start_at']).strftime('%d.%m.%Y')}–{datetime.fromisoformat(r['end_at']).strftime('%d.%m.%Y')}" for r in rows]
        await interaction.response.send_message("\n".join(lines), ephemeral=True)
    @discord.ui.button(label="Мой отпуск", style=discord.ButtonStyle.success, emoji="🏖️", custom_id="karateli:panel:current")
    async def current(self, interaction, button):
        with db() as c:
            r = c.execute("SELECT * FROM applications WHERE guild_id=? AND user_id=? AND status='active' ORDER BY id DESC LIMIT 1",
                          (interaction.guild.id, interaction.user.id)).fetchone()
        if not r:
            await interaction.response.send_message("Активного отпуска нет.", ephemeral=True); return
        await interaction.response.send_message(embed=app_embed(r, interaction.user), view=EarlyEndView(r["id"]), ephemeral=True)

class EarlyEndView(discord.ui.View):
    def __init__(self, app_id):
        super().__init__(timeout=600); self.app_id=app_id
    @discord.ui.button(label="Завершить отпуск досрочно", style=discord.ButtonStyle.danger)
    async def end(self, interaction, button):
        with db() as c:
            app = c.execute("SELECT * FROM applications WHERE id=? AND user_id=? AND status='active'",
                            (self.app_id, interaction.user.id)).fetchone()
        if not app:
            await interaction.response.send_message("Активный отпуск не найден.", ephemeral=True); return
        guild = interaction.guild; member = guild.get_member(interaction.user.id)
        if member:
            await end_vacation(member, app, "Досрочное завершение")
        await interaction.response.send_message("Отпуск завершён досрочно.", ephemeral=True)

class AdminPanel(discord.ui.View):
    @discord.ui.button(label="Активные отпуска", style=discord.ButtonStyle.success)
    async def active(self, interaction, button):
        if not is_lead(interaction.user):
            await interaction.response.send_message("Недостаточно прав.", ephemeral=True); return
        with db() as c:
            rows = c.execute("SELECT * FROM applications WHERE guild_id=? AND status='active' ORDER BY end_at",
                             (interaction.guild.id,)).fetchall()
        text = "\n".join([f"№{r['id']} · <@{r['user_id']}> · до {datetime.fromisoformat(r['end_at']).strftime('%d.%m.%Y')}" for r in rows]) or "Активных отпусков нет."
        await interaction.response.send_message(text[:1900], ephemeral=True)
    @discord.ui.button(label="Ожидающие заявления", style=discord.ButtonStyle.primary)
    async def pending(self, interaction, button):
        if not is_lead(interaction.user):
            await interaction.response.send_message("Недостаточно прав.", ephemeral=True); return
        with db() as c:
            rows = c.execute("SELECT * FROM applications WHERE guild_id=? AND status='pending' ORDER BY id", (interaction.guild.id,)).fetchall()
        text = "\n".join([f"№{r['id']} · <@{r['user_id']}> · {r['game_nick']}" for r in rows]) or "Ожидающих заявлений нет."
        await interaction.response.send_message(text[:1900], ephemeral=True)

intents = discord.Intents.default()
intents.members = True
bot = commands.Bot(command_prefix="!", intents=intents)

@bot.event
async def on_ready():
    init_db()
    if not getattr(bot, "_panel_view_registered", False):
        bot.add_view(VacationPanel())
        bot._panel_view_registered = True
    if not getattr(bot, "_synced", False):
        try:
            await bot.tree.sync()
            bot._synced = True
        except Exception:
            log.exception("Slash command sync failed")
    log.info("Logged in as %s", bot.user)
    if not getattr(bot, "_scheduler_started", False):
        bot.loop.create_task(expiry_loop())
        bot._scheduler_started = True

@bot.event
async def on_member_remove(member):
    with db() as c:
        rows = c.execute("SELECT * FROM applications WHERE guild_id=? AND user_id=? AND status='active'",
                         (member.guild.id, member.id)).fetchall()
        c.execute("UPDATE applications SET status='interrupted' WHERE guild_id=? AND user_id=? AND status IN ('active','approved')",
                  (member.guild.id, member.id))
        c.commit()
    add_event(rows[0]["id"] if rows else None, member.guild.id, member.id, "Выход с сервера", "Сотрудник покинул Discord-сервер.")

@bot.event
async def on_member_update(before, after):
    dept = get_department(after) or "Не определено"
    rank = get_rank(after) or "Не определено"
    if dept != (get_department(before) or "Не определено") or rank != (get_rank(before) or "Не определено"):
        with db() as c:
            c.execute("""INSERT INTO members(guild_id,user_id,department,rank_name) VALUES(?,?,?,?)
                         ON CONFLICT(guild_id,user_id) DO UPDATE SET department=excluded.department, rank_name=excluded.rank_name""",
                      (after.guild.id, after.id, dept, rank))
            c.commit()
        add_event(None, after.guild.id, after.id, "Изменение звания", f"Подразделение: {dept}; звание: {rank}")

async def expiry_loop():
    await bot.wait_until_ready()
    while not bot.is_closed():
        try:
            with db() as c:
                rows = c.execute("SELECT * FROM applications WHERE status='active'").fetchall()
            for app in rows:
                end = datetime.fromisoformat(app["end_at"])
                if now() >= end:
                    guild = bot.get_guild(app["guild_id"])
                    member = guild.get_member(app["user_id"]) if guild else None
                    if member:
                        await end_vacation(member, app, "Автоматическое завершение")
                    else:
                        with db() as c:
                            c.execute("UPDATE applications SET status='completed' WHERE id=?", (app["id"],)); c.commit()
                        add_event(app["id"], app["guild_id"], app["user_id"], "Автоматическое завершение", "Сотрудник недоступен на сервере.")
        except Exception:
            log.exception("Expiry loop error")
        await asyncio.sleep(60)

@bot.tree.command(name="vacation", description="Открыть личную панель отпусков")
async def vacation(interaction: discord.Interaction):
    await interaction.response.send_message("**КАРАТЕЛИ | СИСТЕМА ОТПУСКОВ**\nВыбери нужное действие:", view=VacationPanel(), ephemeral=True)

@bot.tree.command(name="vacation_admin", description="Открыть панель руководства семьи")
async def vacation_admin(interaction: discord.Interaction):
    if not is_lead(interaction.user):
        await interaction.response.send_message("Доступ только для руководства семьи.", ephemeral=True); return
    await interaction.response.send_message("**КАРАТЕЛИ | ПАНЕЛЬ РУКОВОДСТВА**", view=AdminPanel(), ephemeral=True)

@bot.tree.command(name="vacation-panel", description="Опубликовать публичную панель отпусков")
@app_commands.checks.has_permissions(administrator=True)
async def vacation_panel(interaction: discord.Interaction):
    panel = discord.Embed(
        title="💀 КАРАТЕЛИ | ОТПУСКА",
        description=(
            "Официальная система подачи и учёта отпусков семьи.\n\n"
            "Выбери действие с помощью кнопок ниже."
        ),
        color=discord.Color.from_rgb(105, 12, 25)
    )
    panel.add_field(name="📝 Подать заявление", value="Выбери даты в календаре и заполни форму заявления.", inline=False)
    panel.add_field(name="📄 Мои заявления", value="Проверь статус и историю своих заявлений.", inline=True)
    panel.add_field(name="🏖️ Мой отпуск", value="Посмотри действующий отпуск и оформи досрочный выход.", inline=True)
    panel.add_field(name="📌 Правила отпуска", value="От 1 до 30 дней. Продление оформляется отдельным заявлением.", inline=False)
    panel.set_footer(text="КАРАТЕЛИ • Руководство семьи")
    await interaction.channel.send(embed=panel, view=VacationPanel())
    await interaction.response.send_message("Панель отпусков опубликована.", ephemeral=True)

@bot.tree.error
async def on_app_command_error(interaction, error):
    log.exception("Command error", exc_info=error)
    msg = "Произошла ошибка. Проверь права бота и настройки config.json."
    if interaction.response.is_done():
        await interaction.followup.send(msg, ephemeral=True)
    else:
        await interaction.response.send_message(msg, ephemeral=True)

def main():
    init_db()
    token = os.getenv("DISCORD_TOKEN") or CFG.get("discord_token")
    if not token or token in ("PASTE_DISCORD_BOT_TOKEN_HERE", "ВСТАВЬ_ТОКЕН_БОТА"):
        raise RuntimeError("Укажи DISCORD_TOKEN в переменных окружения Bothost или config.json.")
    bot.run(token)

if __name__ == "__main__":
    main()
