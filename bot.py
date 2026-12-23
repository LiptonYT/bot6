import asyncio
import json
import logging
import os
import sqlite3
from datetime import datetime, date, time
from zoneinfo import ZoneInfo

import aiosqlite
import discord
from discord import app_commands
from discord.ext import commands, tasks

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(BASE_DIR, "config.json"), "r", encoding="utf-8") as f:
    CONFIG = json.load(f)

TOKEN = os.getenv("DISCORD_BOT_TOKEN") or CONFIG.get("bot_token")
TZ = ZoneInfo(CONFIG.get("timezone", "Europe/Moscow"))
DB_PATH = os.path.join(BASE_DIR, "data", "vacations.sqlite3")

intents = discord.Intents.default()
intents.members = True
bot = commands.Bot(command_prefix="!", intents=intents)
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("karateli-vacations")


def role_ids(member: discord.Member) -> set[int]:
    return {r.id for r in member.roles}


def has(member: discord.Member, role_id) -> bool:
    return bool(role_id) and int(role_id) in role_ids(member)


def department_for(member: discord.Member):
    matches = []
    for name, cfg in CONFIG["departments"].items():
        member_role = cfg.get("member_role_id")
        leadership_roles = [cfg.get("head_role_id"), *cfg.get("deputy_role_ids", [])]
        valid_roles = {int(x) for x in [member_role, *leadership_roles] if x}
        if role_ids(member).intersection(valid_roles):
            matches.append(name)
    if len(matches) == 1:
        return matches[0]
    return None


def department_approver_role_ids(department: str) -> set[int]:
    cfg = CONFIG["departments"][department]
    ids = [cfg.get("head_role_id"), *cfg.get("deputy_role_ids", [])]
    return {int(x) for x in ids if x}


def family_head_or_deputy(member: discord.Member) -> bool:
    return has(member, CONFIG["family_head_role_id"]) or has(member, CONFIG["family_deputy_role_id"])


def can_review(reviewer: discord.Member, applicant: discord.Member, department: str) -> bool:
    if reviewer.id == applicant.id:
        return False

    # Заместитель главы семьи: только глава семьи или временный начальник.
    if has(applicant, CONFIG["family_deputy_role_id"]):
        return has(reviewer, CONFIG["family_head_role_id"]) or has(reviewer, CONFIG["acting_head_role_id"])

    # Начальник подразделения: глава семьи или заместитель главы семьи.
    head_id = CONFIG["departments"][department].get("head_role_id")
    if head_id and has(applicant, head_id):
        return family_head_or_deputy(reviewer)

    # Обычный сотрудник: руководство только его отдела; глава/замглавы семьи также имеют право.
    return bool(role_ids(reviewer).intersection(department_approver_role_ids(department))) or family_head_or_deputy(reviewer)


def fmt_date(value: str) -> str:
    return date.fromisoformat(value).strftime("%d.%m.%Y")


async def db_init():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
        CREATE TABLE IF NOT EXISTS vacations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            full_name TEXT NOT NULL,
            department TEXT NOT NULL,
            rank_name TEXT NOT NULL,
            start_date TEXT NOT NULL,
            end_date TEXT NOT NULL,
            reason TEXT NOT NULL,
            status TEXT NOT NULL,
            original_nick TEXT,
            reviewer_id INTEGER,
            review_message_id INTEGER,
            created_at TEXT NOT NULL,
            activated_at TEXT,
            finished_at TEXT
        )""")
        await db.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS one_open_vacation_per_user
        ON vacations(user_id)
        WHERE status IN ('pending', 'approved', 'active')
        """)
        await db.execute("""
        CREATE TABLE IF NOT EXISTS sent_notifications (
            vacation_id INTEGER NOT NULL,
            event_key TEXT NOT NULL,
            sent_at TEXT NOT NULL,
            PRIMARY KEY(vacation_id, event_key)
        )""")
        await db.commit()


async def fetchone(query, params=()):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(query, params)
        return await cur.fetchone()


async def fetchall(query, params=()):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(query, params)
        return await cur.fetchall()


async def execute(query, params=()):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(query, params)
        await db.commit()


async def notify_once(guild: discord.Guild, row, event_key: str, message: str):
    already = await fetchone(
        "SELECT 1 FROM sent_notifications WHERE vacation_id=? AND event_key=?",
        (row["id"], event_key)
    )
    if already:
        return
    member = guild.get_member(int(row["user_id"]))
    if member:
        try:
            await member.send(message)
        except discord.Forbidden:
            log.warning("DM unavailable for user %s", member.id)
    await execute(
        "INSERT OR IGNORE INTO sent_notifications(vacation_id,event_key,sent_at) VALUES(?,?,?)",
        (row["id"], event_key, datetime.now(TZ).isoformat())
    )


def application_embed(row, status="На рассмотрении"):
    e = discord.Embed(
        title=f"🏖️ Заявление на отпуск №{row['id']}",
        color=discord.Color.from_rgb(185, 28, 28)
    )
    e.add_field(name="Имя и фамилия", value=row["full_name"], inline=True)
    e.add_field(name="Подразделение", value=row["department"], inline=True)
    e.add_field(name="Текущее звание", value=row["rank_name"], inline=True)
    e.add_field(name="Дата начала", value=fmt_date(row["start_date"]), inline=True)
    e.add_field(name="Дата окончания", value=fmt_date(row["end_date"]), inline=True)
    e.add_field(name="Причина", value=row["reason"], inline=False)
    e.add_field(name="Заявитель", value=f"<@{row['user_id']}>", inline=True)
    e.add_field(name="Статус", value=status, inline=True)
    e.set_footer(text="ПГО «Каратели» • Кадровая система")
    return e


def audit_embed(row, reviewer: discord.Member, status: str):
    e = discord.Embed(
        title=f"📁 Кадровый аудит — отпуск {status}",
        color=discord.Color.green() if status == "одобрен" else discord.Color.red()
    )
    e.add_field(name="Заявление", value=f"№{row['id']}", inline=True)
    e.add_field(name="Участник", value=f"<@{row['user_id']}> • {row['full_name']}", inline=False)
    e.add_field(name="Подразделение", value=row["department"], inline=True)
    e.add_field(name="Звание", value=row["rank_name"], inline=True)
    e.add_field(name="Начало", value=fmt_date(row["start_date"]), inline=True)
    e.add_field(name="Окончание", value=fmt_date(row["end_date"]), inline=True)
    e.add_field(name="Причина", value=row["reason"], inline=False)
    e.add_field(name="Одобрил", value=f"<@{reviewer.id}> • {reviewer.display_name}", inline=False)
    e.set_footer(text="ПГО «Каратели» • Кадровый аудит")
    return e


async def notify_approvers(guild: discord.Guild, applicant: discord.Member, department: str):
    cfg = CONFIG["departments"][department]
    ids = []
    if has(applicant, CONFIG["family_deputy_role_id"]):
        ids = [CONFIG.get("family_head_role_id"), CONFIG.get("acting_head_role_id")]
    elif cfg.get("head_role_id") and has(applicant, cfg["head_role_id"]):
        ids = [CONFIG.get("family_head_role_id"), CONFIG.get("family_deputy_role_id")]
    else:
        ids = [cfg.get("head_role_id"), *cfg.get("deputy_role_ids", [])]
    mentions = []
    for rid in ids:
        if rid:
            mentions.append(f"<@&{int(rid)}>")
    return " ".join(dict.fromkeys(mentions))


class VacationForm(discord.ui.Modal, title="Заявление на отпуск"):
    full_name = discord.ui.TextInput(label="Имя и фамилия", placeholder="Иванов Степан", max_length=80)
    rank_name = discord.ui.TextInput(label="Текущее звание", placeholder="Ваше звание", max_length=80)
    start_date = discord.ui.TextInput(label="Дата начала (ДД.ММ.ГГГГ)", placeholder="24.12.2026", max_length=10)
    end_date = discord.ui.TextInput(label="Дата окончания (ДД.ММ.ГГГГ)", placeholder="30.12.2026", max_length=10)
    reason = discord.ui.TextInput(label="Причина отпуска", style=discord.TextStyle.paragraph, max_length=500)

    async def on_submit(self, interaction: discord.Interaction):
        member = interaction.user
        if not isinstance(member, discord.Member):
            return await interaction.response.send_message("Форма доступна только на сервере.", ephemeral=True)

        department = department_for(member)
        if not department:
            return await interaction.response.send_message(
                "Не удалось определить ваше подразделение. Проверьте Discord-роли: должна быть ровно одна роль подразделения.",
                ephemeral=True
            )

        try:
            start = datetime.strptime(str(self.start_date).strip(), "%d.%m.%Y").date()
            end = datetime.strptime(str(self.end_date).strip(), "%d.%m.%Y").date()
        except ValueError:
            return await interaction.response.send_message("Неверный формат даты. Используйте ДД.ММ.ГГГГ.", ephemeral=True)

        today = datetime.now(TZ).date()
        if start < today:
            return await interaction.response.send_message("Дата начала не может быть в прошлом.", ephemeral=True)
        if end < start:
            return await interaction.response.send_message("Дата окончания не может быть раньше даты начала.", ephemeral=True)
        if (end - start).days + 1 > int(CONFIG.get("max_vacation_days", 30)):
            return await interaction.response.send_message(
                f"Максимальный срок отпуска — {CONFIG.get('max_vacation_days', 30)} дней.", ephemeral=True
            )

        existing = await fetchone(
            "SELECT id FROM vacations WHERE user_id=? AND status IN ('pending','approved','active') LIMIT 1",
            (member.id,)
        )
        if existing:
            return await interaction.response.send_message(
                f"У вас уже есть незавершённое заявление №{existing['id']}.", ephemeral=True
            )

        try:
            async with aiosqlite.connect(DB_PATH) as db:
                cur = await db.execute("""
                    INSERT INTO vacations
                    (guild_id,user_id,full_name,department,rank_name,start_date,end_date,reason,status,created_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?)
                """, (
                    interaction.guild_id, member.id, str(self.full_name).strip(), department,
                    str(self.rank_name).strip(), start.isoformat(), end.isoformat(),
                    str(self.reason).strip(), "pending", datetime.now(TZ).isoformat()
                ))
                vacation_id = cur.lastrowid
                await db.commit()
        except sqlite3.IntegrityError:
            existing = await fetchone(
                "SELECT id FROM vacations WHERE user_id=? AND status IN ('pending','approved','active') LIMIT 1",
                (member.id,)
            )
            existing_id = existing["id"] if existing else "уже существует"
            return await interaction.response.send_message(
                f"У вас уже есть незавершённое заявление №{existing_id}. "
                "Дождитесь отказа или завершения отпуска, прежде чем подавать новое.",
                ephemeral=True
            )

        row = await fetchone("SELECT * FROM vacations WHERE id=?", (vacation_id,))
        review_channel = interaction.guild.get_channel(int(CONFIG["review_channel_id"]))
        if not review_channel:
            await execute("UPDATE vacations SET status='cancelled' WHERE id=?", (vacation_id,))
            return await interaction.response.send_message("Канал рассмотрения не найден.", ephemeral=True)

        mentions = await notify_approvers(interaction.guild, member, department)
        try:
            msg = await review_channel.send(
                content=mentions,
                embed=application_embed(row),
                view=ReviewView(vacation_id),
                allowed_mentions=discord.AllowedMentions(roles=True, users=False)
            )
        except discord.Forbidden:
            await execute("UPDATE vacations SET status='cancelled' WHERE id=?", (vacation_id,))
            return await interaction.response.send_message("У бота нет прав писать в канал рассмотрения.", ephemeral=True)

        await execute("UPDATE vacations SET review_message_id=? WHERE id=?", (msg.id, vacation_id))
        await interaction.response.send_message(
            f"✅ Заявление №{vacation_id} отправлено на рассмотрение руководству {department}.",
            ephemeral=True
        )


class RejectForm(discord.ui.Modal, title="Отказ в отпуске"):
    reason = discord.ui.TextInput(label="Причина отказа", style=discord.TextStyle.paragraph, max_length=500)

    def __init__(self, vacation_id: int):
        super().__init__()
        self.vacation_id = vacation_id

    async def on_submit(self, interaction: discord.Interaction):
        row = await fetchone("SELECT * FROM vacations WHERE id=?", (self.vacation_id,))
        if not row or row["status"] != "pending":
            return await interaction.response.send_message("Заявление уже обработано.", ephemeral=True)
        applicant = interaction.guild.get_member(int(row["user_id"]))
        if not applicant or not can_review(interaction.user, applicant, row["department"]):
            return await interaction.response.send_message("У вас нет полномочий для этого заявления.", ephemeral=True)
        await execute(
            "UPDATE vacations SET status='rejected', reviewer_id=? WHERE id=?",
            (interaction.user.id, self.vacation_id)
        )
        e = application_embed(row, "Отказано")
        e.add_field(name="Рассмотрел", value=f"<@{interaction.user.id}> • {interaction.user.display_name}", inline=False)
        e.add_field(name="Причина отказа", value=str(self.reason), inline=False)
        await interaction.message.edit(embed=e, view=None)
        await interaction.response.send_message("Заявление отклонено.", ephemeral=True)
        try:
            await applicant.send(f"❌ Ваше заявление на отпуск №{row['id']} отклонено.\nПричина: {self.reason}")
        except discord.Forbidden:
            pass


class ReviewView(discord.ui.View):
    def __init__(self, vacation_id: int):
        super().__init__(timeout=None)
        self.vacation_id = vacation_id

    @discord.ui.button(label="Отказать", style=discord.ButtonStyle.danger, emoji="❌", custom_id="karateli:reject")
    async def reject(self, interaction: discord.Interaction, button: discord.ui.Button):
        row = await fetchone("SELECT * FROM vacations WHERE id=?", (self.vacation_id,))
        if not row or row["status"] != "pending":
            return await interaction.response.send_message("Заявление уже обработано.", ephemeral=True)
        applicant = interaction.guild.get_member(int(row["user_id"]))
        if not applicant or not can_review(interaction.user, applicant, row["department"]):
            return await interaction.response.send_message("У вас нет полномочий для этого заявления.", ephemeral=True)
        await interaction.response.send_modal(RejectForm(self.vacation_id))

    @discord.ui.button(label="Одобрить", style=discord.ButtonStyle.success, emoji="✅", custom_id="karateli:approve")
    async def approve(self, interaction: discord.Interaction, button: discord.ui.Button):
        row = await fetchone("SELECT * FROM vacations WHERE id=?", (self.vacation_id,))
        if not row or row["status"] != "pending":
            return await interaction.response.send_message("Заявление уже обработано.", ephemeral=True)
        applicant = interaction.guild.get_member(int(row["user_id"]))
        if not applicant or not can_review(interaction.user, applicant, row["department"]):
            return await interaction.response.send_message("У вас нет полномочий для этого заявления.", ephemeral=True)

        original_nick = applicant.nick
        await execute(
            "UPDATE vacations SET status='approved', original_nick=?, reviewer_id=? WHERE id=?",
            (original_nick, interaction.user.id, self.vacation_id)
        )
        updated = await fetchone("SELECT * FROM vacations WHERE id=?", (self.vacation_id,))
        e = application_embed(updated, "Одобрено")
        e.add_field(name="Одобрил", value=f"<@{interaction.user.id}> • {interaction.user.display_name}", inline=False)
        await interaction.message.edit(embed=e, view=None)

        audit = interaction.guild.get_channel(int(CONFIG["hr_audit_channel_id"]))
        if audit:
            await audit.send(
                content=f"Отпуск одобрил: <@{interaction.user.id}>",
                embed=audit_embed(updated, interaction.user, "одобрен"),
                allowed_mentions=discord.AllowedMentions(users=True, roles=False)
            )

        await interaction.response.send_message("Заявление одобрено. Участник получит уведомления.", ephemeral=True)
        try:
            await applicant.send(
                f"✅ Ваше заявление на отпуск №{updated['id']} одобрено!\n"
                f"Подразделение: {updated['department']}\n"
                f"Период: {fmt_date(updated['start_date'])} — {fmt_date(updated['end_date'])}\n"
                f"Одобрил: {interaction.user.display_name}.\n"
                "Напоминаем: во время отпуска запрещено находиться в игре RMRP."
            )
        except discord.Forbidden:
            pass


class ApplyView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Подать заявление", style=discord.ButtonStyle.danger, emoji="🏖️", custom_id="karateli:apply")
    async def apply(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not isinstance(interaction.user, discord.Member):
            return await interaction.response.send_message("Недоступно.", ephemeral=True)
        if not department_for(interaction.user):
            return await interaction.response.send_message(
                "Не удалось определить отдел по вашим Discord-ролям. Обратитесь к руководству.",
                ephemeral=True
            )
        existing = await fetchone(
            "SELECT id FROM vacations WHERE user_id=? AND status IN ('pending','approved','active') LIMIT 1",
            (interaction.user.id,)
        )
        if existing:
            return await interaction.response.send_message(f"У вас уже есть заявление №{existing['id']}.", ephemeral=True)
        await interaction.response.send_modal(VacationForm())


@bot.tree.command(name="vacation-panel", description="Publish the vacation application panel")
@app_commands.guild_only()
async def vacation_panel(interaction: discord.Interaction):
    if not isinstance(interaction.user, discord.Member) or not family_head_or_deputy(interaction.user):
        return await interaction.response.send_message("Команда доступна руководству семьи.", ephemeral=True)
    channel = interaction.guild.get_channel(int(CONFIG["panel_channel_id"]))
    if not channel:
        return await interaction.response.send_message("Канал подачи не найден.", ephemeral=True)
    embed = discord.Embed(
        title="🏖️ ПГО «Каратели» — заявления на отпуск",
        description=(
            "Нажмите кнопку ниже и заполните заявление.\n\n"
            "**Важно:** отпуск действует только при отсутствии в игре RMRP. "
            "Нахождение на сервере во время отпуска является нарушением."
        ),
        color=discord.Color.from_rgb(185, 28, 28)
    )
    embed.set_footer(text="Кадровая система • ПГО «Каратели»")
    await channel.send(embed=embed, view=ApplyView())
    await interaction.response.send_message("Панель опубликована.", ephemeral=True)


@bot.tree.command(name="my-vacation", description="View your vacation applications")
@app_commands.guild_only()
async def my_vacation(interaction: discord.Interaction):
    rows = await fetchall("SELECT * FROM vacations WHERE user_id=? ORDER BY id DESC LIMIT 10", (interaction.user.id,))
    if not rows:
        return await interaction.response.send_message("У вас пока нет заявлений.", ephemeral=True)
    e = discord.Embed(title="🏖️ Мои заявления", color=discord.Color.red())
    for r in rows:
        e.add_field(
            name=f"№{r['id']} • {r['status']}",
            value=f"{r['department']} • {r['rank_name']}\n{fmt_date(r['start_date'])} — {fmt_date(r['end_date'])}",
            inline=False
        )
    await interaction.response.send_message(embed=e, ephemeral=True)


@bot.tree.command(name="end-vacation", description="End a member vacation early")
@app_commands.describe(user="Участник", reason="Причина завершения")
@app_commands.guild_only()
async def end_vacation(interaction: discord.Interaction, user: discord.Member, reason: str):
    row = await fetchone(
        "SELECT * FROM vacations WHERE user_id=? AND status IN ('approved','active') ORDER BY id DESC LIMIT 1",
        (user.id,)
    )
    if not row:
        return await interaction.response.send_message("У участника нет действующего отпуска.", ephemeral=True)
    if not isinstance(interaction.user, discord.Member) or not can_review(interaction.user, user, row["department"]):
        return await interaction.response.send_message("У вас нет полномочий.", ephemeral=True)
    await finish_vacation(interaction.guild, row, user, reason)
    await interaction.response.send_message(f"Отпуск {user.mention} завершён.", ephemeral=True)


@bot.tree.command(name="cancel-vacation", description="Cancel a pending or approved vacation application")
@app_commands.describe(
    application_id="Vacation application number",
    reason="Reason for cancellation"
)
@app_commands.guild_only()
async def cancel_vacation(
    interaction: discord.Interaction,
    application_id: int,
    reason: str
):
    # Only the family head or family deputy may cancel a stuck application.
    if not isinstance(interaction.user, discord.Member) or not family_head_or_deputy(interaction.user):
        return await interaction.response.send_message(
            "Эта команда доступна только главе семьи и заместителю главы семьи.",
            ephemeral=True
        )

    row = await fetchone(
        "SELECT * FROM vacations WHERE id=? AND guild_id=?",
        (application_id, interaction.guild_id)
    )
    if not row:
        return await interaction.response.send_message(
            f"Заявление №{application_id} не найдено.",
            ephemeral=True
        )

    if row["status"] not in ("pending", "approved", "active"):
        return await interaction.response.send_message(
            f"Заявление №{application_id} уже закрыто. Текущий статус: {row['status']}.",
            ephemeral=True
        )

    member = interaction.guild.get_member(int(row["user_id"]))

    # If an approved/active leave is cancelled, remove the leave role and restore nickname.
    if member and row["status"] in ("approved", "active"):
        leave_role = interaction.guild.get_role(int(CONFIG["leave_role_id"]))
        try:
            if leave_role and leave_role in member.roles:
                await member.remove_roles(
                    leave_role,
                    reason=f"Отпуск №{application_id} отменён руководством"
                )
            await member.edit(
                nick=row["original_nick"],
                reason=f"Отпуск №{application_id} отменён руководством"
            )
        except discord.Forbidden:
            return await interaction.response.send_message(
                "Не удалось снять роль «Отпуск» или восстановить ник. "
                "Проверь права бота и положение его роли. Заявление не отменено.",
                ephemeral=True
            )

    await execute(
        "UPDATE vacations SET status='cancelled', finished_at=? WHERE id=?",
        (datetime.now(TZ).isoformat(), application_id)
    )

    audit = interaction.guild.get_channel(int(CONFIG["hr_audit_channel_id"]))
    if audit:
        embed = discord.Embed(
            title=f"🗂️ Кадровый аудит — заявление №{application_id} отменено",
            color=discord.Color.orange()
        )
        embed.add_field(name="Участник", value=f"<@{row['user_id']}> • {row['full_name']}", inline=False)
        embed.add_field(name="Подразделение", value=row["department"], inline=True)
        embed.add_field(name="Причина отмены", value=reason[:1024], inline=False)
        embed.add_field(
            name="Отменил",
            value=f"<@{interaction.user.id}> • {interaction.user.display_name}",
            inline=False
        )
        await audit.send(
            content=f"Заявление №{application_id} отменено пользователем <@{interaction.user.id}>.",
            embed=embed,
            allowed_mentions=discord.AllowedMentions(users=True, roles=False)
        )

    if member:
        try:
            await member.send(
                f"ℹ️ Ваше заявление на отпуск №{application_id} отменено руководством.\n"
                f"Причина: {reason}"
            )
        except discord.Forbidden:
            pass

    await interaction.response.send_message(
        f"Заявление №{application_id} отменено. Участник сможет подать новое заявление.",
        ephemeral=True
    )


async def finish_vacation(guild, row, member, reason="Плановое окончание"):
    leave_role = guild.get_role(int(CONFIG["leave_role_id"]))
    if leave_role and leave_role in member.roles:
        try:
            await member.remove_roles(leave_role, reason=reason)
        except discord.Forbidden:
            log.exception("Cannot remove leave role")
    try:
        await member.edit(nick=row["original_nick"], reason=reason)
    except discord.Forbidden:
        log.warning("Cannot restore nickname for %s", member.id)
    await execute(
        "UPDATE vacations SET status='finished', finished_at=? WHERE id=?",
        (datetime.now(TZ).isoformat(), row["id"])
    )
    try:
        await member.send(f"🏁 Ваш отпуск №{row['id']} завершён. Добро пожаловать обратно!")
    except discord.Forbidden:
        pass


@tasks.loop(minutes=5)
async def vacation_scheduler():
    now = datetime.now(TZ)
    today = now.date()
    rows = await fetchall("SELECT * FROM vacations WHERE status IN ('approved','active')")
    for row in rows:
        guild = bot.get_guild(int(row["guild_id"]))
        if not guild:
            continue
        member = guild.get_member(int(row["user_id"]))
        if not member:
            continue
        start = date.fromisoformat(row["start_date"])
        end = date.fromisoformat(row["end_date"])

        if row["status"] == "approved" and today >= start:
            leave_role = guild.get_role(int(CONFIG["leave_role_id"]))
            try:
                if leave_role and leave_role not in member.roles:
                    await member.add_roles(leave_role, reason=f"Начало отпуска №{row['id']}")
                await member.edit(nick=f"Отпуск {row['full_name']}"[:32], reason=f"Начало отпуска №{row['id']}")
            except discord.Forbidden:
                log.exception("Cannot activate vacation for %s", member.id)
                continue
            await execute(
                "UPDATE vacations SET status='active', activated_at=? WHERE id=?",
                (now.isoformat(), row["id"])
            )
            row = await fetchone("SELECT * FROM vacations WHERE id=?", (row["id"],))
            await notify_once(guild, row, "start", f"🏖️ Сегодня начался ваш отпуск №{row['id']}. Не заходите в игру RMRP.")

        if row["status"] == "active":
            days_left = (end - today).days
            if days_left in (3, 1):
                await notify_once(
                    guild, row, f"reminder_{days_left}",
                    f"⏳ До окончания вашего отпуска №{row['id']} осталось {days_left} дн. Дата окончания: {fmt_date(row['end_date'])}."
                )
            if days_left == 0:
                await notify_once(
                    guild, row, "reminder_last_day",
                    f"📅 Сегодня последний день вашего отпуска №{row['id']}. Завтра необходимо вернуться к обязанностям."
                )
            if today > end or (today == end and now.time() >= time(23, 59)):
                await finish_vacation(guild, row, member)


@vacation_scheduler.before_loop
async def before_scheduler():
    await bot.wait_until_ready()


@bot.event
async def on_ready():
    await db_init()
    bot.add_view(ApplyView())
    pending = await fetchall("SELECT id, review_message_id FROM vacations WHERE status='pending' AND review_message_id IS NOT NULL")
    for row in pending:
        bot.add_view(ReviewView(int(row["id"])), message_id=int(row["review_message_id"]))
    guild_obj = discord.Object(id=int(CONFIG["guild_id"]))
    bot.tree.copy_global_to(guild=guild_obj)
    await bot.tree.sync(guild=guild_obj)
    if not vacation_scheduler.is_running():
        vacation_scheduler.start()
    log.info("Bot ready: %s", bot.user)


async def main():
    if not TOKEN or TOKEN == "PASTE_BOT_TOKEN_HERE":
        raise RuntimeError("Укажите токен в config.json или DISCORD_BOT_TOKEN.")
    await db_init()
    async with bot:
        await bot.start(TOKEN)


if __name__ == "__main__":
    asyncio.run(main())
