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
        await db.execute("CREATE TABLE IF NOT EXISTS rank_roles(role_id INTEGER PRIMARY KEY)")
        cols = await db.execute_fetchall("PRAGMA table_info(vacations)")
        if not any(x[1] == "sync_error" for x in cols):
            await db.execute("ALTER TABLE vacations ADD COLUMN sync_error TEXT DEFAULT ''")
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
        cur = await db.execute(query, params)
        await db.commit()
        return cur.rowcount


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
    start_date = discord.ui.TextInput(label="Дата начала (ДД.ММ.ГГГГ)", placeholder="24.12.2026", max_length=10)
    end_date = discord.ui.TextInput(label="Дата окончания (ДД.ММ.ГГГГ)", placeholder="30.12.2026", max_length=10)
    reason = discord.ui.TextInput(label="Причина отпуска", style=discord.TextStyle.paragraph, max_length=500)

    async def on_submit(self, interaction: discord.Interaction):
        member = interaction.user
        if not isinstance(member, discord.Member):
            return await interaction.response.send_message("Форма доступна только на сервере.", ephemeral=True)

        rank = await rank_for(member)
        if not rank:
            return await interaction.response.send_message("Звание не найдено. Попросите руководство добавить роль через /rank-add.", ephemeral=True)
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
                    rank, start.isoformat(), end.isoformat(),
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
        if not await execute("UPDATE vacations SET status='rejected', reviewer_id=? WHERE id=? AND status='pending'",
                             (interaction.user.id, self.vacation_id)):
            return await interaction.response.send_message("Заявление закрыто.", ephemeral=True)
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

        await interaction.response.defer(ephemeral=True, thinking=True)
        async with lock:
            if not await execute("UPDATE vacations SET status='approved', original_nick=?, reviewer_id=? WHERE id=? AND status='pending'",
                                 (applicant.nick, interaction.user.id, self.vacation_id)):
                return await interaction.followup.send("Заявление закрыто.", ephemeral=True)
            try:
                result = await sync_one(interaction.guild, self.vacation_id)
            except discord.HTTPException as exc:
                result = f"Ошибка Discord {exc.status}/{exc.code}. Повтор через минуту."
        await interaction.followup.send("Решение сохранено. " + result, ephemeral=True)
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
        if not await rank_for(interaction.user):
            return await interaction.response.send_message("Звание не найдено. Руководство может добавить роль через /rank-add.", ephemeral=True)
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
    await interaction.response.defer(ephemeral=True, thinking=True)
    async with lock:
        row = await fetchone("SELECT * FROM vacations WHERE id=?", (row["id"],))
        if row["status"] not in ("approved","active"):
            return await interaction.followup.send("Отпуск уже закрыт.", ephemeral=True)
        result = await finish_vacation(interaction.guild, row, await interaction.guild.fetch_member(user.id), reason)
    await interaction.followup.send(result, ephemeral=True)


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

    await interaction.response.defer(ephemeral=True, thinking=True)
    async with lock:
        row = await fetchone("SELECT * FROM vacations WHERE id=?", (application_id,))
        if row["status"] not in ("approved", "active", "pending"):
            return await interaction.followup.send("Заявление закрыто.", ephemeral=True)
        if member and (row["activated_at"] or row["status"] == "active"):
            err = await change(interaction.guild, await interaction.guild.fetch_member(member.id), row, True)
            if err:
                return await interaction.followup.send(err, ephemeral=True)
        if not await execute("UPDATE vacations SET status='cancelled', finished_at=? WHERE id=? AND status=?",
                             (datetime.now(TZ).isoformat(), application_id, row["status"])):
            return await interaction.followup.send("Статус изменился.", ephemeral=True)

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

    await interaction.followup.send(
        f"Заявление №{application_id} отменено. Участник сможет подать новое заявление.",
        ephemeral=True
    )


RANKS = {s.casefold() for s in (
    "Основатель|Зам. основателя|Заместитель основателя|Первый заместитель|Старший заместитель|"
    "Младший заместитель|Главный смотрящий|Управляющий общаком|Казначей|Советник|Правая рука|"
    "Старший авторитет|Авторитет|Старший смотрящий|Смотрящий|Решала|Общак|Доверенный|"
    "Проверенный|Свой человек|Приближённый|Стажёр|Стажер"
).split("|")}
lock = asyncio.Lock()


async def rank_for(member):
    ids = {int(x) for x in CONFIG.get("rank_role_ids", [])}
    ids.update(x["role_id"] for x in await fetchall("SELECT role_id FROM rank_roles"))
    for role in reversed(member.roles):
        if role.id == int(CONFIG["leave_role_id"]):
            continue
        if role.id in ids or role.name.strip().casefold() in RANKS:
            return role.name
    return None


@bot.tree.command(name="rank-add", description="Добавить роль в список званий семьи")
@app_commands.guild_only()
async def rank_add(interaction: discord.Interaction, role: discord.Role):
    if interaction.guild_id != int(CONFIG["guild_id"]) or not family_head_or_deputy(interaction.user):
        return await interaction.response.send_message("Только для руководства семьи.", ephemeral=True)
    if role.is_default() or role.managed or role.id == int(CONFIG["leave_role_id"]):
        return await interaction.response.send_message("Выбери обычную роль звания.", ephemeral=True)
    await execute("INSERT OR IGNORE INTO rank_roles VALUES (?)", (role.id,))
    await interaction.response.send_message(f"Добавлено звание {role.name}.", ephemeral=True)


def checks(guild, member):
    me = guild.me
    role = guild.get_role(int(CONFIG["leave_role_id"]))
    a = b = ""
    if not role or role.is_default() or role.managed:
        a = "Проверь leave_role_id. Нужна обычная роль «Отпуск»."
    elif not me.guild_permissions.manage_roles:
        a = "Выдай боту право «Управлять ролями»."
    elif not me.top_role > role:
        a = f"Подними роль бота выше «{role.name}»."
    if member.id == guild.owner_id:
        b = "Discord запрещает менять ник владельца сервера."
    elif not me.guild_permissions.manage_nicknames:
        b = "Выдай боту право «Управлять никнеймами»."
    elif not me.top_role > member.top_role:
        b = f"Подними роль бота выше «{member.top_role.name}»."
    return role, a, b


@bot.tree.command(name="vacation-check", description="Проверить звание, отдел и права бота без изменения ролей")
@app_commands.guild_only()
async def check_member(interaction: discord.Interaction, user: discord.Member):
    if interaction.guild_id != int(CONFIG["guild_id"]) or (user.id != interaction.user.id and
            not family_head_or_deputy(interaction.user) and
            not any(role_ids(interaction.user) & department_approver_role_ids(d) for d in CONFIG["departments"])):
        return await interaction.response.send_message("Можно проверить только себя.", ephemeral=True)
    role, a, b = checks(interaction.guild, user)
    rank = await rank_for(user)
    row = await fetchone("SELECT * FROM vacations WHERE user_id=? ORDER BY id DESC LIMIT 1", (user.id,))
    lines = [f"Отдел • {department_for(user) or 'проверь роли отдела'}",
             f"Звание • {rank or 'не найдено, добавь через /rank-add'}",
             f"Роль отпуска • {a or role.name}", f"Ник • {b or 'права есть'}"]
    if row:
        lines.append(f"№{row['id']} • {row['status']} • {fmt_date(row['start_date'])} — {fmt_date(row['end_date'])} ({TZ})")
        if row["sync_error"]:
            lines.append(row["sync_error"])
    await interaction.response.send_message("\n".join(lines), ephemeral=True)


async def change(guild, member, row, restore=False):
    role, a, b = checks(guild, member)
    errors = []
    reason = f"Отпуск №{row['id']}"
    if role is None and restore:
        a = ""
    if role is None or (role in member.roles) == restore:
        if a:
            errors.append(a)
        elif role:
            try:
                action = member.remove_roles if restore else member.add_roles
                await action(role, reason=reason)
            except discord.HTTPException as exc:
                errors.append(f"Роль • Discord {exc.status}/{exc.code}")
    nick = row["original_nick"] if restore else f"Отпуск {row['full_name']}"[:32]
    if member.nick != nick and (not restore or member.nick == f"Отпуск {row['full_name']}"[:32]):
        if b:
            errors.append(b)
        else:
            try:
                await member.edit(nick=nick, reason=reason)
            except discord.HTTPException as exc:
                errors.append(f"Ник • Discord {exc.status}/{exc.code}")
    msg = " ".join(errors)
    await execute("UPDATE vacations SET sync_error=? WHERE id=?", (msg, row["id"]))
    if msg:
        log.warning("№%s %s", row["id"], msg)
    return msg


async def sync_one(guild, vid):
    row = await fetchone("SELECT * FROM vacations WHERE id=?", (vid,))
    if row["status"] not in ("approved", "active"):
        return "Заявление закрыто."
    today = datetime.now(TZ).date()
    start, end = map(date.fromisoformat, (row["start_date"], row["end_date"]))
    if today < start:
        return f"Роль и ник будут назначены {fmt_date(row['start_date'])} ({TZ})."
    member = guild.get_member(row["user_id"])
    if not member or row["status"] == "approved" or today > end or row["sync_error"]:
        member = await guild.fetch_member(row["user_id"])
    if today > end:
        return await finish_vacation(guild, row, member)
    if not row["activated_at"]:
        await execute("UPDATE vacations SET original_nick=?, activated_at=? WHERE id=?",
                      (member.nick, datetime.now(TZ).isoformat(), vid))
    if row["status"] == "approved" or row["sync_error"] or role_missing(guild, member) or member.nick != f"Отпуск {row['full_name']}"[:32]:
        error = await change(guild, member, row)
        if error:
            return error
        await execute("UPDATE vacations SET status='active' WHERE id=?", (vid,))
    await notify_once(guild, row, "start", f"🏖️ Отпуск №{vid} начался. Во время отпуска не заходите в RMRP.")
    days = (end - today).days
    if days in (3, 1, 0):
        message = {3:"До окончания отпуска осталось 3 дня.", 1:"До окончания отпуска остался 1 день.",
                   0:"Сегодня последний день отпуска. Завтра возвращайтесь к обязанностям."}[days]
        await notify_once(guild, row, f"reminder_{days}" if days else "reminder_last_day", message)
    return "Роль и ник установлены."


def role_missing(guild, member):
    return int(CONFIG["leave_role_id"]) not in role_ids(member)


async def finish_vacation(guild, row, member, reason="Плановое окончание"):
    if row["activated_at"] or row["status"] == "active":
        error = await change(guild, member, row, True)
        if error:
            return error
    await execute("UPDATE vacations SET status='finished', finished_at=?,sync_error='' WHERE id=?",
                  (datetime.now(TZ).isoformat(), row["id"]))
    await notify_once(guild, row, "finish", f"🏁 Отпуск №{row['id']} завершён. {reason[:500]}")
    return "Отпуск завершён."


@tasks.loop(minutes=1)
async def vacation_scheduler():
    for item in await fetchall("SELECT id,guild_id FROM vacations WHERE status IN ('approved','active')"):
        guild = bot.get_guild(item["guild_id"])
        if guild:
            try:
                async with lock:
                    await sync_one(guild, item["id"])
            except Exception:
                log.exception("Ошибка проверки отпуска №%s", item["id"])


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
