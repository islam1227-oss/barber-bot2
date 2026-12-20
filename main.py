import asyncio
import logging
import os
import sqlite3
from datetime import date, datetime, timedelta, time
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart, Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import Message, CallbackQuery, ReplyKeyboardMarkup, KeyboardButton, ReplyKeyboardRemove
from aiogram.utils.keyboard import InlineKeyboardBuilder, ReplyKeyboardBuilder
from dotenv import load_dotenv

load_dotenv()
TOKEN = os.getenv("BOT_TOKEN", "")
LEGACY_ADMIN_IDS = {int(x.strip()) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip().isdigit()}
OWNER_ID = int(os.getenv("OWNER_ID", "0") or 0)
if not OWNER_ID and len(LEGACY_ADMIN_IDS) == 1:
    OWNER_ID = next(iter(LEGACY_ADMIN_IDS))  # migration is safe when the old config has one admin only
DB_PATH = os.getenv("DB_PATH", "barbershop.sqlite3")
TZ = ZoneInfo(os.getenv("TIMEZONE", "Europe/Moscow"))
DAYS_AHEAD = int(os.getenv("DAYS_AHEAD", "30"))
BOOKING_STEP_MINUTES = int(os.getenv("BOOKING_STEP_MINUTES", "15"))
CANCEL_CUTOFF_HOURS = int(os.getenv("CANCEL_CUTOFF_HOURS", "2"))

logging.basicConfig(level=logging.INFO)
bot = Bot(TOKEN)
dp = Dispatcher(storage=MemoryStorage())

MONTHS = ["января", "февраля", "марта", "апреля", "мая", "июня",
          "июля", "августа", "сентября", "октября", "ноября", "декабря"]


class AddEmployee(StatesGroup):
    name = State()
    username = State()

class AddService(StatesGroup):
    kind = State()
    name = State()
    price = State()
    duration = State()

class EditService(StatesGroup):
    name = State()
    price = State()
    duration = State()

class AddWindow(StatesGroup):
    employee = State()
    kind = State()
    day = State()
    start = State()
    duration = State()

class EditSalon(StatesGroup):
    value = State()

class Announcement(StatesGroup):
    text = State()

class AddDeputy(StatesGroup):
    user_id = State()

class AdminCancel(StatesGroup):
    reason = State()

class Booking(StatesGroup):
    service = State()
    addons = State()
    employee = State()
    day = State()
    slot = State()
    phone = State()
    confirm = State()


def db():
    con = sqlite3.connect(DB_PATH, timeout=15)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    con.execute("PRAGMA busy_timeout=15000")
    return con


def init_db():
    with db() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS employees(
          id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
          username TEXT DEFAULT '', active INTEGER DEFAULT 1
        );
        CREATE TABLE IF NOT EXISTS services(
          id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
          price INTEGER NOT NULL, duration INTEGER NOT NULL,
          active INTEGER DEFAULT 1, is_addon INTEGER DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS availability_windows(
          id INTEGER PRIMARY KEY AUTOINCREMENT, employee_id INTEGER NOT NULL,
          starts_at TEXT NOT NULL, ends_at TEXT NOT NULL, active INTEGER DEFAULT 1,
          FOREIGN KEY(employee_id) REFERENCES employees(id)
        );
        CREATE TABLE IF NOT EXISTS bookings(
          id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
          username TEXT DEFAULT '', customer_name TEXT DEFAULT '',
          service_id INTEGER NOT NULL, employee_id INTEGER NOT NULL,
          starts_at TEXT NOT NULL, status TEXT DEFAULT 'confirmed',
          created_at TEXT NOT NULL, total_duration INTEGER DEFAULT 30,
          total_price INTEGER DEFAULT 0, service_names TEXT DEFAULT '',
          FOREIGN KEY(service_id) REFERENCES services(id),
          FOREIGN KEY(employee_id) REFERENCES employees(id)
        );
        CREATE TABLE IF NOT EXISTS breaks(
          id INTEGER PRIMARY KEY AUTOINCREMENT, employee_id INTEGER NOT NULL,
          starts_at TEXT NOT NULL, ends_at TEXT NOT NULL, active INTEGER DEFAULT 1,
          FOREIGN KEY(employee_id) REFERENCES employees(id)
        );
        CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS reminder_log(
          booking_id INTEGER NOT NULL, reminder_type TEXT NOT NULL, sent_at TEXT NOT NULL,
          PRIMARY KEY(booking_id, reminder_type),
          FOREIGN KEY(booking_id) REFERENCES bookings(id)
        );
        CREATE TABLE IF NOT EXISTS admins(
          user_id INTEGER PRIMARY KEY, role TEXT NOT NULL CHECK(role IN ('owner','deputy')),
          added_at TEXT NOT NULL
        );
        """)
        # Safe migrations for databases created by the earlier bot version.
        cols = {r["name"] for r in c.execute("PRAGMA table_info(services)").fetchall()}
        if "is_addon" not in cols:
            c.execute("ALTER TABLE services ADD COLUMN is_addon INTEGER DEFAULT 0")
        bcols = {r["name"] for r in c.execute("PRAGMA table_info(bookings)").fetchall()}
        for name, declaration in [
            ("total_duration", "INTEGER DEFAULT 30"),
            ("total_price", "INTEGER DEFAULT 0"),
            ("service_names", "TEXT DEFAULT ''"),
            ("phone", "TEXT DEFAULT ''"),
            ("cancel_reason", "TEXT DEFAULT ''")
        ]:
            if name not in bcols:
                c.execute(f"ALTER TABLE bookings ADD COLUMN {name} {declaration}")
        # Convert legacy free-time points into 30-minute availability windows.
        legacy = c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='slots'").fetchone()
        if legacy:
            old = c.execute("""SELECT s.employee_id,s.starts_at FROM slots s
              WHERE s.active=1 AND NOT EXISTS (
                SELECT 1 FROM availability_windows w
                WHERE w.employee_id=s.employee_id AND w.starts_at=s.starts_at)""").fetchall()
            for r in old:
                start = datetime.fromisoformat(r["starts_at"])
                end = start + timedelta(minutes=30)
                c.execute("INSERT INTO availability_windows(employee_id,starts_at,ends_at) VALUES(?,?,?)",
                          (r["employee_id"], start.isoformat(), end.isoformat()))
        defaults = {
          "salon_name": "Парикмахерская",
          "address": "Укажите адрес салона в панели администратора",
          "phone": "Укажите телефон",
          "description": "Добро пожаловать! Выберите нужный раздел."
        }
        for k, v in defaults.items():
            c.execute("INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)", (k, v))
        if OWNER_ID:
            # The owner row is never modified by deputy-management handlers.
            c.execute("INSERT INTO admins(user_id,role,added_at) VALUES(?, 'owner', ?) "
                      "ON CONFLICT(user_id) DO UPDATE SET role='owner'", (OWNER_ID, datetime.now(TZ).isoformat()))
            # Preserve additional IDs from the old ADMIN_IDS setting as deputies.
            for legacy_id in LEGACY_ADMIN_IDS:
                if legacy_id != OWNER_ID:
                    c.execute("INSERT OR IGNORE INTO admins(user_id,role,added_at) VALUES(?, 'deputy', ?)",
                              (legacy_id, datetime.now(TZ).isoformat()))
        if c.execute("SELECT COUNT(*) FROM services").fetchone()[0] == 0:
            c.execute("INSERT INTO services(name,price,duration,is_addon) VALUES(?,?,?,0)", ("Стрижка", 1500, 30))
            c.execute("INSERT INTO services(name,price,duration,is_addon) VALUES(?,?,?,1)", ("Коррекция бороды", 700, 30))
            c.execute("INSERT INTO services(name,price,duration,is_addon) VALUES(?,?,?,1)", ("Мытьё головы", 300, 30))


def setting(key):
    with db() as c:
        row = c.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row["value"] if row else ""


def is_admin(user_id):
    if OWNER_ID and user_id == OWNER_ID:
        return True
    try:
        with db() as c:
            return c.execute("SELECT 1 FROM admins WHERE user_id=?", (user_id,)).fetchone() is not None
    except sqlite3.Error:
        return bool(OWNER_ID and user_id == OWNER_ID)


def is_owner(user_id):
    return bool(OWNER_ID and user_id == OWNER_ID)


def date_label(value):
    d = value.date() if isinstance(value, datetime) else value
    return f"{d.day} {MONTHS[d.month - 1]} {d.year} года"


def dt_label(value):
    dt = datetime.fromisoformat(value) if isinstance(value, str) else value
    return f"{date_label(dt)} в {dt.strftime('%H:%M')}"


def main_menu(user_id):
    kb = ReplyKeyboardBuilder()
    for label in ["💅 Записаться", "✨ Услуги и цены", "📋 Мои записи", "📍 Контакты"]:
        kb.button(text=label)
    if is_admin(user_id):
        kb.button(text="👑 Панель администратора")
    kb.adjust(2, 2, 1)
    return kb.as_markup(resize_keyboard=True)


def admin_kb(user_id):
    kb = InlineKeyboardBuilder()
    rows = [
      ("📅 Управление расписанием", "adm_schedule"),
      ("➕ Добавить свободное время", "adm_addwindow"),
      ("🗓️ Просмотр календаря", "adm_calendar"),
      ("❌ Удалить свободное время", "adm_delwindow"),
      ("📢 Объявления для клиентов", "adm_announce"),
      ("💅 Управление услугами", "adm_services"),
      ("👥 Управление сотрудниками", "adm_employees"),
      ("📋 Управление записями", "adm_bookings"),
      ("📊 Статистика", "adm_stats"),
      ("⚙️ Настройки салона", "adm_settings"),
      ("🏠 Главное меню", "adm_home")
    ]
    for label, data in rows:
        kb.button(text=label, callback_data=data)
    if is_owner(user_id):
        kb.button(text="👑 Управление администраторами", callback_data="adm_deputies")
    kb.adjust(1)
    return kb.as_markup()


def back_admin():
    kb = InlineKeyboardBuilder()
    kb.button(text="⬅️ В панель администратора", callback_data="adm_back")
    return kb.as_markup()


async def notify_admins(text):
    with db() as c:
        ids = [r[0] for r in c.execute("SELECT user_id FROM admins").fetchall()]
    for uid in ids:
        try:
            await bot.send_message(uid, text)
        except Exception:
            pass


def service_rows(addon=None):
    with db() as c:
        if addon is None:
            return c.execute("SELECT * FROM services WHERE active=1 ORDER BY is_addon,name").fetchall()
        return c.execute("SELECT * FROM services WHERE active=1 AND is_addon=? ORDER BY name", (addon,)).fetchall()


def available_starts(employee_id, day_iso, duration):
    """Return candidate starts that fit wholly inside a free window and overlap no booking."""
    now = datetime.now(TZ)
    result = []
    with db() as c:
        windows = c.execute("""SELECT * FROM availability_windows
          WHERE employee_id=? AND active=1 AND substr(starts_at,1,10)=?
          ORDER BY starts_at""", (employee_id, day_iso)).fetchall()
        bookings = c.execute("""SELECT starts_at,total_duration FROM bookings
          WHERE employee_id=? AND status='confirmed' AND substr(starts_at,1,10)=?""",
          (employee_id, day_iso)).fetchall()
        rests = c.execute("""SELECT starts_at,ends_at FROM breaks
          WHERE employee_id=? AND active=1 AND substr(starts_at,1,10)=?""",
          (employee_id, day_iso)).fetchall()
    busy = []
    for b in bookings:
        s = datetime.fromisoformat(b["starts_at"])
        busy.append((s, s + timedelta(minutes=max(1, b["total_duration"] or 30))))
    for r in rests:
        busy.append((datetime.fromisoformat(r["starts_at"]), datetime.fromisoformat(r["ends_at"])))
    step = max(5, BOOKING_STEP_MINUTES)
    seen = set()
    for w in windows:
        ws, we = datetime.fromisoformat(w["starts_at"]), datetime.fromisoformat(w["ends_at"])
        candidate = ws
        # Align starts to the configured interval relative to the window start.
        while candidate + timedelta(minutes=duration) <= we:
            finish = candidate + timedelta(minutes=duration)
            if candidate > now and not any(candidate < be and finish > bs for bs, be in busy):
                key = candidate.isoformat()
                if key not in seen:
                    result.append((key, int(w["id"])))
                    seen.add(key)
            candidate += timedelta(minutes=step)
    return sorted(result, key=lambda x: x[0])


@dp.message(CommandStart())
async def start(m: Message, state: FSMContext):
    await state.clear()
    await m.answer(f"Здравствуйте! Это бот салона «{setting('salon_name')}».\n{setting('description')}",
                   reply_markup=main_menu(m.from_user.id))


@dp.message(Command("cancel"))
async def cancel(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("Действие отменено.", reply_markup=main_menu(m.from_user.id))


@dp.message(F.text == "✨ Услуги и цены")
async def services(m: Message):
    rows = service_rows()
    text = "✨ **Услуги и цены**\n\n" + ("\n".join(
        f"• {r['name']} — {r['price']} ₽ · {r['duration']} мин." +
        (" (дополнительная услуга)" if r["is_addon"] else "") for r in rows) if rows else "Услуги пока не добавлены.")
    await m.answer(text, parse_mode="Markdown")


@dp.message(F.text == "📍 Контакты")
async def contacts(m: Message):
    await m.answer(f"📍 **{setting('salon_name')}**\nАдрес: {setting('address')}\nТелефон: {setting('phone')}", parse_mode="Markdown")


@dp.message(F.text == "📋 Мои записи")
async def my_bookings(m: Message):
    with db() as c:
        rows = c.execute("""SELECT b.* ,e.name employee,s.name base_service
          FROM bookings b JOIN services s ON s.id=b.service_id JOIN employees e ON e.id=b.employee_id
          WHERE b.user_id=? AND b.status='confirmed' ORDER BY b.starts_at""", (m.from_user.id,)).fetchall()
    if not rows:
        await m.answer("У вас пока нет активных записей.")
        return
    kb = InlineKeyboardBuilder()
    lines = ["📋 **Ваши записи:**"]
    for r in rows:
        names = r["service_names"] or r["base_service"]
        lines.append(f"#{r['id']} · {dt_label(r['starts_at'])}\n{names}\nМастер: {r['employee']}\nДлительность: {r['total_duration']} мин.")
        kb.button(text=f"Отменить запись #{r['id']}", callback_data=f"cancelbook:{r['id']}")
    kb.adjust(1)
    await m.answer("\n\n".join(lines), parse_mode="Markdown", reply_markup=kb.as_markup())


@dp.callback_query(F.data.startswith("cancelbook:"))
async def cancel_booking(q: CallbackQuery):
    bid = int(q.data.split(":")[1])
    with db() as c:
        row = c.execute("SELECT * FROM bookings WHERE id=? AND user_id=? AND status='confirmed'", (bid, q.from_user.id)).fetchone()
        if not row:
            await q.answer("Запись не найдена.", show_alert=True)
            return
        starts = datetime.fromisoformat(row["starts_at"])
        if starts - datetime.now(TZ) < timedelta(hours=CANCEL_CUTOFF_HOURS):
            await q.answer(f"Самостоятельная отмена доступна не позднее чем за {CANCEL_CUTOFF_HOURS} часа до записи. Позвоните в салон.", show_alert=True)
            return
        c.execute("UPDATE bookings SET status='cancelled' WHERE id=?", (bid,))
    await q.message.edit_text("Запись отменена. Это время снова доступно для записи.")
    await notify_admins(f"❌ Клиент отменил запись #{bid} на {dt_label(row['starts_at'])}.")
    await q.answer()


# Client booking: base service, optional add-ons, employee, date, calculated time.
@dp.message(F.text == "💅 Записаться")
async def booking_start(m: Message, state: FSMContext):
    bases = service_rows(0)
    addons = service_rows(1)
    if not bases:
        await m.answer("Пока нет основных услуг. Попробуйте позже.")
        return
    await state.set_state(Booking.service)
    await state.update_data(service_id=None, addon_ids=[])
    await render_service_picker(m, state, edit=False)


async def render_service_picker(target, state, edit=True):
    data = await state.get_data()
    bases, addons = service_rows(0), service_rows(1)
    kb = InlineKeyboardBuilder()
    for r in bases:
        mark = "🔘 " if data.get("service_id") == r["id"] else "⚪ "
        kb.button(text=f"{mark}{r['name']} · {r['price']} ₽ · {r['duration']} мин", callback_data=f"pickbase:{r['id']}")
    for r in addons:
        mark = "✅ " if r["id"] in data.get("addon_ids", []) else "➕ "
        kb.button(text=f"{mark}{r['name']} · +{r['price']} ₽ · +{r['duration']} мин", callback_data=f"pickaddon:{r['id']}")
    kb.button(text="➡️ Продолжить к выбору мастера", callback_data="pickservicesdone")
    kb.adjust(1)
    if data.get("service_id"):
        duration, price = get_selection_totals(data)
        summary = f"\n\nВыбрано: {duration} минут · {price} ₽"
    else:
        summary = "\n\nСначала выберите одну основную услугу. Дополнительные услуги можно отметить сразу здесь."
    prompt = "Выберите основную услугу и любые дополнительные услуги:" + summary
    if edit:
        await target.message.edit_text(prompt, reply_markup=kb.as_markup())
    else:
        await target.answer(prompt, reply_markup=kb.as_markup())


@dp.callback_query(Booking.service, F.data.startswith("pickbase:"))
async def booking_pick_base(q: CallbackQuery, state: FSMContext):
    sid = int(q.data.split(":")[1])
    with db() as c:
        row = c.execute("SELECT id FROM services WHERE id=? AND active=1 AND is_addon=0", (sid,)).fetchone()
    if not row:
        await q.answer("Услуга недоступна", show_alert=True); return
    await state.update_data(service_id=sid)
    await render_service_picker(q, state)
    await q.answer()


@dp.callback_query(Booking.service, F.data.startswith("pickaddon:"))
async def booking_pick_addon(q: CallbackQuery, state: FSMContext):
    aid = int(q.data.split(":")[1])
    data = await state.get_data()
    ids = list(data.get("addon_ids", []))
    if aid in ids: ids.remove(aid)
    else: ids.append(aid)
    await state.update_data(addon_ids=ids)
    await render_service_picker(q, state)
    await q.answer()


@dp.callback_query(Booking.service, F.data == "pickservicesdone")
async def booking_services_done(q: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    if not data.get("service_id"):
        await q.answer("Сначала выберите основную услугу", show_alert=True); return
    await show_employees(q, state)
    await q.answer()


def get_selection_totals(data):
    ids = [data["service_id"]] + data.get("addon_ids", [])
    with db() as c:
        rows = c.execute(f"SELECT duration,price FROM services WHERE id IN ({','.join('?' for _ in ids)}) AND active=1", ids).fetchall()
    return sum(r["duration"] for r in rows), sum(r["price"] for r in rows)


@dp.callback_query(Booking.addons, F.data.startswith("bookaddon:"))
async def booking_toggle_addon(q: CallbackQuery, state: FSMContext):
    aid = int(q.data.split(":")[1])
    data = await state.get_data()
    ids = list(data.get("addon_ids", []))
    if aid in ids:
        ids.remove(aid)
    else:
        ids.append(aid)
    await state.update_data(addon_ids=ids)
    await render_addons(q, state, "Выберите дополнительные услуги (можно несколько):")
    await q.answer()


@dp.callback_query(Booking.addons, F.data == "bookaddonsdone")
async def booking_addons_done(q: CallbackQuery, state: FSMContext):
    await show_employees(q, state)
    await q.answer()


async def show_employees(q, state):
    rows = []
    with db() as c:
        rows = c.execute("SELECT id,name FROM employees WHERE active=1 ORDER BY name").fetchall()
    if not rows:
        await q.message.edit_text("Сейчас нет доступных мастеров. Напишите администратору.")
        await state.clear()
        return
    kb = InlineKeyboardBuilder()
    kb.button(text="Любой мастер", callback_data="bookemployee:any")
    for r in rows:
        kb.button(text=r["name"], callback_data=f"bookemployee:{r['id']}")
    kb.adjust(1)
    await state.set_state(Booking.employee)
    data = await state.get_data()
    duration, price = get_selection_totals(data)
    await q.message.edit_text(f"Выберите мастера.\nОбщая длительность: {duration} минут · {price} ₽", reply_markup=kb.as_markup())


@dp.callback_query(Booking.employee, F.data.startswith("bookemployee:"))
async def booking_employee(q: CallbackQuery, state: FSMContext):
    value = q.data.split(":")[1]
    await state.update_data(employee_id=None if value == "any" else int(value))
    data = await state.get_data()
    duration, _ = get_selection_totals(data)
    with db() as c:
        if data["employee_id"]:
            rows = c.execute("""SELECT DISTINCT substr(starts_at,1,10) day FROM availability_windows
              WHERE active=1 AND employee_id=? AND starts_at>? ORDER BY day LIMIT ?""",
              (data["employee_id"], datetime.now(TZ).isoformat(), DAYS_AHEAD)).fetchall()
        else:
            rows = c.execute("""SELECT DISTINCT substr(starts_at,1,10) day FROM availability_windows
              WHERE active=1 AND starts_at>? ORDER BY day LIMIT ?""",
              (datetime.now(TZ).isoformat(), DAYS_AHEAD)).fetchall()
    days = []
    for r in rows:
        if data["employee_id"]:
            candidates = available_starts(data["employee_id"], r["day"], duration)
        else:
            with db() as c:
                emp_ids = [x["id"] for x in c.execute("SELECT id FROM employees WHERE active=1").fetchall()]
            candidates = [s for eid in emp_ids for s in available_starts(eid, r["day"], duration)]
        if candidates:
            days.append(r["day"])
    if not days:
        await q.message.edit_text("На ближайшее время нет окон, в которые помещается вся выбранная процедура. Попробуйте выбрать меньше услуг или другого мастера.")
        await state.clear()
        return
    kb = InlineKeyboardBuilder()
    for d in days:
        dt = date.fromisoformat(d)
        kb.button(text=date_label(dt), callback_data=f"bookday:{d}")
    kb.adjust(2)
    await state.set_state(Booking.day)
    await q.message.edit_text(f"Выберите дату для процедуры длительностью {duration} минут:", reply_markup=kb.as_markup())
    await q.answer()


@dp.callback_query(Booking.day, F.data.startswith("bookday:"))
async def booking_day(q: CallbackQuery, state: FSMContext):
    day = q.data.split(":")[1]
    await state.update_data(day=day)
    data = await state.get_data()
    duration, _ = get_selection_totals(data)
    with db() as c:
        if data.get("employee_id"):
            employee_ids = [data["employee_id"]]
        else:
            employee_ids = [r["id"] for r in c.execute("SELECT id FROM employees WHERE active=1").fetchall()]
        employees = {r["id"]: r["name"] for r in c.execute("SELECT id,name FROM employees WHERE active=1").fetchall()}
    choices = []
    for eid in employee_ids:
        for starts, window_id in available_starts(eid, day, duration):
            choices.append((starts, eid, window_id))
    choices.sort()
    kb = InlineKeyboardBuilder()
    for starts, eid, wid in choices:
        dt = datetime.fromisoformat(starts)
        kb.button(text=f"{dt.strftime('%H:%M')} · {employees[eid]}", callback_data=f"booktime:{eid}:{dt.strftime('%H%M')}")
    kb.adjust(2)
    if not choices:
        await q.message.edit_text("Свободного времени на эту дату уже нет. Выберите другую дату.")
    else:
        await state.set_state(Booking.slot)
        await q.message.edit_text(f"Свободное время для процедуры на {duration} минут:", reply_markup=kb.as_markup())
    await q.answer()


@dp.callback_query(Booking.slot, F.data.startswith("booktime:"))
async def booking_time(q: CallbackQuery, state: FSMContext):
    _, eid_s, hm = q.data.split(":")
    data = await state.get_data()
    day = data["day"]
    dt = datetime.strptime(day + hm, "%Y-%m-%d%H%M").replace(tzinfo=TZ)
    duration, price = get_selection_totals(data)
    # Verify availability again before showing confirmation.
    valid = any(s == dt.isoformat() for s, _ in available_starts(int(eid_s), day, duration))
    if not valid:
        await q.answer("Это время уже недоступно. Выберите другое.", show_alert=True)
        return
    with db() as c:
        employee = c.execute("SELECT name FROM employees WHERE id=? AND active=1", (int(eid_s),)).fetchone()
        ids = [data["service_id"]] + data.get("addon_ids", [])
        rows = c.execute(f"SELECT name FROM services WHERE id IN ({','.join('?' for _ in ids)})", ids).fetchall()
    names = [r["name"] for r in rows]
    await state.update_data(employee_id=int(eid_s), starts_at=dt.isoformat(), total_duration=duration, total_price=price, service_names=names)
    await state.set_state(Booking.phone)
    phone_kb = ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text="📱 Отправить мой номер телефона", request_contact=True)], [KeyboardButton(text="Отмена /cancel")]], resize_keyboard=True, one_time_keyboard=True)
    await q.message.answer("Оставьте номер телефона для связи с салоном. Нажмите кнопку ниже или отправьте номер вручную (например +79991234567).", reply_markup=phone_kb)
    await q.answer()


@dp.message(Booking.phone, F.contact)
async def booking_phone_contact(m: Message, state: FSMContext):
    if m.contact.user_id and m.contact.user_id != m.from_user.id:
        await m.answer("Пожалуйста, отправьте свой собственный номер.")
        return
    await booking_phone_saved(m, state, m.contact.phone_number)


@dp.message(Booking.phone, F.text)
async def booking_phone_text(m: Message, state: FSMContext):
    import re
    phone = re.sub(r"[\s()\-]", "", m.text.strip())
    if not re.fullmatch(r"\+?[0-9]{7,15}", phone):
        await m.answer("Не удалось распознать номер. Введите номер в формате +79991234567 или нажмите кнопку отправки контакта.")
        return
    await booking_phone_saved(m, state, phone)


async def booking_phone_saved(m, state, phone):
    data = await state.get_data()
    await state.update_data(phone=phone)
    start = datetime.fromisoformat(data["starts_at"])
    finish = start + timedelta(minutes=data["total_duration"])
    with db() as c:
        employee = c.execute("SELECT name FROM employees WHERE id=?", (data["employee_id"],)).fetchone()
    kb = InlineKeyboardBuilder()
    kb.button(text="✅ Подтвердить запись", callback_data="bookconfirm")
    kb.button(text="↩️ Отмена", callback_data="bookabort")
    kb.adjust(1)
    await state.set_state(Booking.confirm)
    await m.answer(f"Проверьте запись:\n\nУслуги: {', '.join(data['service_names'])}\nМастер: {employee['name']}\n"
        f"Дата: {dt_label(start)}\nВремя: {start.strftime('%H:%M')}–{finish.strftime('%H:%M')}\n"
        f"Длительность: {data['total_duration']} минут\nСтоимость: {data['total_price']} ₽\nТелефон: {phone}",
        reply_markup=ReplyKeyboardRemove())
    await m.answer("Подтвердить запись?", reply_markup=kb.as_markup())


@dp.callback_query(Booking.confirm, F.data == "bookconfirm")
async def booking_confirm(q: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    start = datetime.fromisoformat(data["starts_at"])
    finish = start + timedelta(minutes=data["total_duration"])
    now = datetime.now(TZ).isoformat()
    # Transaction + overlap check prevents double-booking if two clients click simultaneously.
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        windows = c.execute("""SELECT starts_at,ends_at FROM availability_windows
          WHERE employee_id=? AND active=1 AND starts_at<=? AND ends_at>=?""",
          (data["employee_id"], start.isoformat(), finish.isoformat())).fetchall()
        bookings = c.execute("""SELECT starts_at,total_duration FROM bookings
          WHERE employee_id=? AND status='confirmed'""", (data["employee_id"],)).fetchall()
        rests = c.execute("SELECT starts_at,ends_at FROM breaks WHERE employee_id=? AND active=1", (data["employee_id"],)).fetchall()
        overlap = any(start < datetime.fromisoformat(r["ends_at"]) and finish > datetime.fromisoformat(r["starts_at"]) for r in rests)
        for b in bookings:
            bs = datetime.fromisoformat(b["starts_at"])
            be = bs + timedelta(minutes=max(1, b["total_duration"] or 30))
            if start < be and finish > bs:
                overlap = True
                break
        if not windows or overlap or start <= datetime.now(TZ):
            await q.message.edit_text("К сожалению, это время уже недоступно. Начните запись заново.")
            await state.clear()
            await q.answer()
            return
        c.execute("""INSERT INTO bookings(user_id,username,customer_name,service_id,employee_id,starts_at,created_at,
          total_duration,total_price,service_names,phone) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
          (q.from_user.id, q.from_user.username or "", q.from_user.full_name, data["service_id"],
           data["employee_id"], data["starts_at"], now, data["total_duration"], data["total_price"],
           ", ".join(data["service_names"]), data.get("phone", "")))
        bid = c.execute("SELECT last_insert_rowid()").fetchone()[0]
        emp = c.execute("SELECT name FROM employees WHERE id=?", (data["employee_id"],)).fetchone()
    await state.clear()
    await q.message.edit_text(f"✅ Запись подтверждена!\n\nНомер: #{bid}\nУслуги: {', '.join(data['service_names'])}\n"
      f"Мастер: {emp['name']}\nДата: {dt_label(start)}\nВремя: {start.strftime('%H:%M')}–{finish.strftime('%H:%M')}\n"
      f"Длительность: {data['total_duration']} минут\nСтоимость: {data['total_price']} ₽\nТелефон: {data.get('phone', '—')}")
    await notify_admins(f"🆕 Новая запись #{bid}\nКлиент: {q.from_user.full_name} (@{q.from_user.username or 'нет'})\n"
      f"Услуги: {', '.join(data['service_names'])}\nМастер: {emp['name']}\nТелефон: {data.get('phone', '—')}\n{dt_label(start)} · {start.strftime('%H:%M')}–{finish.strftime('%H:%M')}")
    await q.answer("Готово!")


@dp.callback_query(Booking.confirm, F.data == "bookabort")
async def booking_abort(q: CallbackQuery, state: FSMContext):
    await state.clear()
    await q.message.edit_text("Запись отменена. Чтобы начать заново, нажмите «Записаться».")
    await q.answer()


@dp.message(F.text == "👑 Панель администратора")
async def admin_panel(m: Message):
    if is_admin(m.from_user.id):
        await m.answer("👑 **ПАНЕЛЬ УПРАВЛЕНИЯ**", parse_mode="Markdown", reply_markup=admin_kb(m.from_user.id))


@dp.callback_query(F.data.startswith("adm_"))
async def admin_actions(q: CallbackQuery, state: FSMContext):
    if not is_admin(q.from_user.id):
        await q.answer("Нет доступа", show_alert=True)
        return
    action = q.data
    await state.clear()
    if action == "adm_back":
        await q.message.edit_text("👑 **ПАНЕЛЬ УПРАВЛЕНИЯ**", parse_mode="Markdown", reply_markup=admin_kb(q.from_user.id))
    elif action == "adm_home":
        await q.message.answer("Главное меню:", reply_markup=main_menu(q.from_user.id))
    elif action == "adm_employees":
        with db() as c: rows = c.execute("SELECT id,name,username,active FROM employees ORDER BY id").fetchall()
        kb = InlineKeyboardBuilder()
        kb.button(text="➕ Добавить сотрудника", callback_data="emp_add")
        for r in rows: kb.button(text=f"{'🟢' if r['active'] else '⚪'} {r['name']} — отключить", callback_data=f"emp_del:{r['id']}")
        kb.button(text="⬅️ Назад", callback_data="adm_back"); kb.adjust(1)
        await q.message.edit_text("👥 **Сотрудники**\nНажмите на сотрудника, чтобы отключить его.", parse_mode="Markdown", reply_markup=kb.as_markup())
    elif action == "adm_services":
        rows = service_rows()
        kb = InlineKeyboardBuilder()
        kb.button(text="➕ Добавить основную услугу", callback_data="srv_add:0")
        kb.button(text="➕ Добавить доп. услугу", callback_data="srv_add:1")
        for r in rows:
            kind = "доп." if r["is_addon"] else "основная"
            kb.button(text=f"✏️ Изменить: {r['name']} · {r['duration']} мин. ({kind})", callback_data=f"srv_edit:{r['id']}")
            kb.button(text=f"🗑 Удалить: {r['name']}", callback_data=f"srv_del:{r['id']}")
        kb.button(text="⬅️ Назад", callback_data="adm_back"); kb.adjust(1)
        await q.message.edit_text("💅 **Услуги**\nУ каждой услуги можно задать цену и длительность. Дополнительные услуги клиент сможет добавлять к основной.", parse_mode="Markdown", reply_markup=kb.as_markup())
    elif action == "adm_addwindow":
        with db() as c: rows = c.execute("SELECT id,name FROM employees WHERE active=1 ORDER BY name").fetchall()
        if not rows:
            await q.message.edit_text("Сначала добавьте сотрудника.", reply_markup=back_admin())
        else:
            kb = InlineKeyboardBuilder()
            for r in rows: kb.button(text=r["name"], callback_data=f"winemp:{r['id']}")
            kb.adjust(1)
            await q.message.edit_text("Для какого мастера добавить свободное окно?", reply_markup=kb.as_markup())
    elif action == "adm_delwindow":
        with db() as c:
            rows = c.execute("""SELECT w.id,w.starts_at,w.ends_at,e.name FROM availability_windows w
              JOIN employees e ON e.id=w.employee_id WHERE w.active=1 AND w.starts_at>?
              ORDER BY w.starts_at LIMIT 40""", (datetime.now(TZ).isoformat(),)).fetchall()
        with db() as c:
            rest_rows = c.execute("""SELECT r.id,r.starts_at,r.ends_at,e.name FROM breaks r
              JOIN employees e ON e.id=r.employee_id WHERE r.active=1 AND r.starts_at>?
              ORDER BY r.starts_at LIMIT 40""", (datetime.now(TZ).isoformat(),)).fetchall()
        kb = InlineKeyboardBuilder()
        for r in rows: kb.button(text=f"🗑 Окно: {dt_label(r['starts_at'])}–{datetime.fromisoformat(r['ends_at']).strftime('%H:%M')} · {r['name']}", callback_data=f"windel:{r['id']}")
        for r in rest_rows: kb.button(text=f"🗑 Перерыв: {dt_label(r['starts_at'])}–{datetime.fromisoformat(r['ends_at']).strftime('%H:%M')} · {r['name']}", callback_data=f"breakdel:{r['id']}")
        kb.button(text="⬅️ Назад", callback_data="adm_back"); kb.adjust(1)
        await q.message.edit_text("Выберите рабочее окно или перерыв для удаления. Уже подтверждённые записи сохраняются.", reply_markup=kb.as_markup())
    elif action in ("adm_schedule", "adm_calendar"):
        with db() as c:
            wins = c.execute("""SELECT w.starts_at,w.ends_at,e.name,e.id employee_id FROM availability_windows w JOIN employees e ON e.id=w.employee_id
              WHERE w.active=1 AND w.ends_at>? ORDER BY w.starts_at LIMIT 100""", (datetime.now(TZ).isoformat(),)).fetchall()
            books = c.execute("""SELECT b.starts_at,b.total_duration,b.service_names,e.name,e.id employee_id FROM bookings b JOIN employees e ON e.id=b.employee_id
              WHERE b.status='confirmed' AND b.starts_at>? ORDER BY b.starts_at LIMIT 100""", (datetime.now(TZ).isoformat(),)).fetchall()
            rests = c.execute("""SELECT r.starts_at,r.ends_at,e.name,e.id employee_id FROM breaks r JOIN employees e ON e.id=r.employee_id
              WHERE r.active=1 AND r.ends_at>? ORDER BY r.starts_at LIMIT 100""", (datetime.now(TZ).isoformat(),)).fetchall()
        lines = ["📅 **Расписание мастеров**"]
        days = sorted({datetime.fromisoformat(x["starts_at"]).date().isoformat() for x in wins + books + rests})
        for day in days:
            lines.append(f"\n**{date_label(date.fromisoformat(day))}**")
            for w in wins:
                ws = datetime.fromisoformat(w["starts_at"]); we = datetime.fromisoformat(w["ends_at"])
                if ws.date().isoformat() != day: continue
                segments = []
                for b in books:
                    bs = datetime.fromisoformat(b["starts_at"]); be = bs + timedelta(minutes=b["total_duration"] or 30)
                    if b["employee_id"] == w["employee_id"] and bs.date().isoformat() == day and bs < we and be > ws:
                        segments.append((max(ws, bs), min(we, be), "ЗАНЯТО", b["service_names"] or "Запись"))
                for r in rests:
                    rs = datetime.fromisoformat(r["starts_at"]); re = datetime.fromisoformat(r["ends_at"])
                    if r["employee_id"] == w["employee_id"] and rs.date().isoformat() == day and rs < we and re > ws:
                        segments.append((max(ws, rs), min(we, re), "ОТДЫХ", "Перерыв"))
                segments.sort(key=lambda x:x[0])
                cursor = ws
                for a,b,status,desc in segments:
                    if a > cursor: lines.append(f"🟢 {w['name']}: {cursor.strftime('%H:%M')}–{a.strftime('%H:%M')} СВОБОДНО")
                    emoji = "🔴" if status == "ЗАНЯТО" else "🟡"
                    lines.append(f"{emoji} {w['name']}: {a.strftime('%H:%M')}–{b.strftime('%H:%M')} {status} — {desc}")
                    cursor = max(cursor,b)
                if cursor < we: lines.append(f"🟢 {w['name']}: {cursor.strftime('%H:%M')}–{we.strftime('%H:%M')} СВОБОДНО")
        await q.message.edit_text("\n".join(lines) if len(lines)>1 else "Расписание пока пустое.", parse_mode="Markdown", reply_markup=back_admin())
    elif action == "adm_bookings":
        with db() as c:
            rows = c.execute("""SELECT b.*,e.name employee FROM bookings b JOIN employees e ON e.id=b.employee_id
              WHERE b.status='confirmed' ORDER BY b.starts_at LIMIT 60""").fetchall()
        text = "📋 **Ближайшие записи**\n\n" + ("\n\n".join(
            f"#{r['id']} · {dt_label(r['starts_at'])}\n{r['customer_name']} (@{r['username'] or '—'})\n{r['service_names']} — {r['employee']}\n{r['total_duration']} мин. · {r['total_price']} ₽\nТелефон: {r['phone'] or 'не указан'}" for r in rows) if rows else "Записей нет.")
        kb = InlineKeyboardBuilder()
        for r in rows:
            kb.button(text=f"❌ Отменить запись #{r['id']}", callback_data=f"admincancel:{r['id']}")
        kb.button(text="⬅️ Назад", callback_data="adm_back")
        kb.adjust(1)
        await q.message.edit_text(text, parse_mode="Markdown", reply_markup=kb.as_markup())
    elif action == "adm_stats":
        with db() as c:
            total = c.execute("SELECT COUNT(*) FROM bookings WHERE status='confirmed'").fetchone()[0]
            revenue = c.execute("SELECT COALESCE(SUM(total_price),0) FROM bookings WHERE status='confirmed'").fetchone()[0]
        today = date_label(datetime.now(TZ))
        await q.message.edit_text(f"📊 **Статистика**\n\nАктивных записей: {total}\nПлановая сумма по активным записям: {revenue} ₽\nСегодня: {today}", parse_mode="Markdown", reply_markup=back_admin())
    elif action == "adm_announce":
        await state.set_state(Announcement.text)
        await q.message.edit_text("Отправьте текст объявления для пользователей, которые уже записывались через бота. Для отмены: /cancel")
    elif action == "adm_deputies":
        if not is_owner(q.from_user.id):
            await q.answer("Только главный администратор может управлять заместителями.", show_alert=True)
            return
        with db() as c:
            deputies = c.execute("SELECT user_id,added_at FROM admins WHERE role='deputy' ORDER BY user_id").fetchall()
        kb = InlineKeyboardBuilder()
        kb.button(text="➕ Добавить заместителя", callback_data="deputy_add")
        for deputy in deputies:
            kb.button(text=f"❌ Удалить заместителя ID {deputy['user_id']}", callback_data=f"deputy_del:{deputy['user_id']}")
        kb.button(text="⬅️ Назад", callback_data="adm_back")
        kb.adjust(1)
        listing = "\n".join(f"• ID: `{d['user_id']}`" for d in deputies) or "Заместителей пока нет."
        await q.message.edit_text("👑 **Управление администраторами**\n\nГлавный администратор защищён и не отображается в списке удаления.\n\n**Заместители:**\n" + listing,
                                  parse_mode="Markdown", reply_markup=kb.as_markup())
    elif action == "adm_settings":
        kb = InlineKeyboardBuilder()
        for key,label in [("salon_name","Название салона"),("address","Адрес"),("phone","Телефон"),("description","Приветствие")]:
            kb.button(text=label, callback_data=f"setting:{key}")
        kb.button(text="⬅️ Назад", callback_data="adm_back"); kb.adjust(1)
        await q.message.edit_text("⚙️ Что изменить?", reply_markup=kb.as_markup())
    await q.answer()


@dp.callback_query(F.data == "deputy_add")
async def deputy_add(q: CallbackQuery, state: FSMContext):
    if not is_owner(q.from_user.id):
        await q.answer("Только главный администратор может добавлять заместителей.", show_alert=True)
        return
    await state.set_state(AddDeputy.user_id)
    await q.message.edit_text("Отправьте числовой Telegram ID нового заместителя.\nОн должен хотя бы один раз открыть вашего бота и нажать /start.\nДля отмены: /cancel")
    await q.answer()


@dp.message(AddDeputy.user_id)
async def deputy_add_id(m: Message, state: FSMContext):
    if not is_owner(m.from_user.id):
        await state.clear()
        return
    raw = (m.text or "").strip()
    if not raw.isdigit() or int(raw) <= 0:
        await m.answer("Нужен числовой Telegram ID, например 123456789. Попробуйте ещё раз:")
        return
    uid = int(raw)
    if uid == OWNER_ID:
        await m.answer("Это ID главного администратора. Его роль менять нельзя.")
        return
    with db() as c:
        c.execute("INSERT INTO admins(user_id,role,added_at) VALUES(?, 'deputy', ?) "
                  "ON CONFLICT(user_id) DO UPDATE SET role='deputy'",
                  (uid, datetime.now(TZ).isoformat()))
    await state.clear()
    await m.answer(f"✅ Пользователь с ID {uid} добавлен как заместитель.", reply_markup=main_menu(m.from_user.id))
    try:
        await bot.send_message(uid, f"Вас назначили заместителем администратора салона «{setting('salon_name')}». Нажмите /start, чтобы открыть панель управления.")
    except Exception:
        await m.answer("⚠️ Не удалось отправить ему сообщение. Попросите пользователя открыть бота и нажать /start.")


@dp.callback_query(F.data.startswith("deputy_del:"))
async def deputy_delete(q: CallbackQuery):
    if not is_owner(q.from_user.id):
        await q.answer("Только главный администратор может удалять заместителей.", show_alert=True)
        return
    uid = int(q.data.split(":")[1])
    if uid == OWNER_ID:
        await q.answer("Главного администратора нельзя удалить.", show_alert=True)
        return
    with db() as c:
        c.execute("DELETE FROM admins WHERE user_id=? AND role='deputy'", (uid,))
    await q.answer("Заместитель удалён")
    await q.message.edit_text(f"Заместитель с ID {uid} удалён.", reply_markup=back_admin())
    try:
        await bot.send_message(uid, f"Ваши права заместителя салона «{setting('salon_name')}» были отозваны.")
    except Exception:
        pass


@dp.callback_query(F.data.startswith("admincancel:"))
async def admin_cancel_pick(q: CallbackQuery, state: FSMContext):
    if not is_admin(q.from_user.id):
        await q.answer("Нет доступа", show_alert=True); return
    bid = int(q.data.split(":")[1])
    with db() as c:
        row = c.execute("SELECT id,status FROM bookings WHERE id=?", (bid,)).fetchone()
    if not row or row["status"] != "confirmed":
        await q.answer("Запись уже отменена или не найдена", show_alert=True); return
    await state.set_state(AdminCancel.reason)
    await state.update_data(cancel_booking_id=bid)
    kb = InlineKeyboardBuilder()
    for label, reason in [("Мастер заболел", "Мастер заболел"), ("Изменение графика", "Изменение графика мастера"), ("Техническая причина", "Техническая причина"), ("Другая причина", "custom")]:
        kb.button(text=label, callback_data=f"cancelreason:{reason}")
    kb.adjust(1)
    await q.message.answer(f"Выберите причину отмены записи #{bid}:", reply_markup=kb.as_markup())
    await q.answer()


@dp.callback_query(AdminCancel.reason, F.data.startswith("cancelreason:"))
async def admin_cancel_reason(q: CallbackQuery, state: FSMContext):
    if not is_admin(q.from_user.id): return
    reason = q.data.split(":", 1)[1]
    if reason == "custom":
        await q.message.answer("Напишите причину отмены одним сообщением:")
        await state.update_data(custom_cancel_reason=True)
        await q.answer(); return
    await finish_admin_cancel(q, state, reason)
    await q.answer("Запись отменена и клиент уведомлён")


@dp.message(AdminCancel.reason)
async def admin_cancel_custom(m: Message, state: FSMContext):
    data = await state.get_data()
    if data.get("custom_cancel_reason") and is_admin(m.from_user.id):
        await finish_admin_cancel(m, state, (m.text or "Отмена по решению администратора").strip())


async def finish_admin_cancel(target, state, reason):
    data = await state.get_data()
    bid = data.get("cancel_booking_id")
    with db() as c:
        row = c.execute("""SELECT b.*,e.name employee FROM bookings b JOIN employees e ON e.id=b.employee_id
          WHERE b.id=? AND b.status='confirmed'""", (bid,)).fetchone()
        if not row:
            if isinstance(target, CallbackQuery): await target.message.answer("Запись уже отменена.")
            else: await target.answer("Запись уже отменена.")
            await state.clear(); return
        c.execute("UPDATE bookings SET status='cancelled',cancel_reason=? WHERE id=?", (reason, bid))
    start = datetime.fromisoformat(row["starts_at"])
    finish = start + timedelta(minutes=row["total_duration"] or 30)
    message = (f"❌ Ваша запись #{bid} в салон «{setting('salon_name')}» отменена администратором.\n\n"
      f"Дата: {dt_label(start)}\nВремя: {start.strftime('%H:%M')}–{finish.strftime('%H:%M')}\n"
      f"Мастер: {row['employee']}\nПричина: {reason}\n\nПриносим извинения за неудобства.")
    try:
        await bot.send_message(row["user_id"], message)
        delivery = "Клиенту отправлено уведомление."
    except Exception:
        delivery = "Не удалось отправить уведомление клиенту (возможно, он заблокировал бота)."
    await notify_admins(f"❌ Администратор отменил запись #{bid}. Причина: {reason}")
    await state.clear()
    if isinstance(target, CallbackQuery): await target.message.answer(f"Запись #{bid} отменена. {delivery}", reply_markup=back_admin())
    else: await target.answer(f"Запись #{bid} отменена. {delivery}", reply_markup=main_menu(target.from_user.id))


@dp.callback_query(F.data == "emp_add")
async def employee_add(q: CallbackQuery, state: FSMContext):
    if not is_admin(q.from_user.id): return
    await state.set_state(AddEmployee.name)
    await q.message.edit_text("Введите имя нового сотрудника:")
    await q.answer()


@dp.message(AddEmployee.name)
async def employee_name(m: Message, state: FSMContext):
    await state.update_data(name=m.text.strip())
    await state.set_state(AddEmployee.username)
    await m.answer("Введите Telegram username сотрудника (например @master). Если не нужен — отправьте -")


@dp.message(AddEmployee.username)
async def employee_username(m: Message, state: FSMContext):
    data = await state.get_data()
    username = "" if m.text.strip() == "-" else m.text.strip().lstrip("@")
    with db() as c: c.execute("INSERT INTO employees(name,username) VALUES(?,?)", (data["name"], username))
    await state.clear()
    await m.answer(f"✅ Сотрудник «{data['name']}» добавлен.", reply_markup=main_menu(m.from_user.id))


@dp.callback_query(F.data.startswith("emp_del:"))
async def employee_delete(q: CallbackQuery):
    if not is_admin(q.from_user.id): return
    eid = int(q.data.split(":")[1])
    with db() as c:
        c.execute("UPDATE employees SET active=0 WHERE id=?", (eid,))
        c.execute("UPDATE availability_windows SET active=0 WHERE employee_id=?", (eid,))
    await q.answer("Сотрудник отключён")
    await q.message.edit_text("Сотрудник отключён и больше не показывается клиентам. История записей сохранена.", reply_markup=back_admin())


@dp.callback_query(F.data.startswith("srv_add:"))
async def service_add(q: CallbackQuery, state: FSMContext):
    if not is_admin(q.from_user.id): return
    addon = int(q.data.split(":")[1])
    await state.update_data(is_addon=addon)
    await state.set_state(AddService.name)
    await q.message.edit_text("Введите название дополнительной услуги:" if addon else "Введите название основной услуги:")
    await q.answer()


@dp.message(AddService.name)
async def service_name(m: Message, state: FSMContext):
    await state.update_data(name=m.text.strip())
    await state.set_state(AddService.price)
    await m.answer("Введите цену в рублях (целое число):")


@dp.message(AddService.price)
async def service_price(m: Message, state: FSMContext):
    if not m.text.isdigit():
        await m.answer("Введите цену целым числом.")
        return
    await state.update_data(price=int(m.text))
    await state.set_state(AddService.duration)
    await m.answer("Введите длительность услуги в минутах (например 30):")


@dp.message(AddService.duration)
async def service_duration(m: Message, state: FSMContext):
    if not m.text.isdigit() or int(m.text) < 5:
        await m.answer("Введите длительность не менее 5 минут.")
        return
    data = await state.get_data()
    with db() as c:
        c.execute("INSERT INTO services(name,price,duration,is_addon) VALUES(?,?,?,?)",
                  (data["name"], data["price"], int(m.text), data["is_addon"]))
    await state.clear()
    await m.answer(f"✅ Услуга «{data['name']}» добавлена: {m.text} минут.", reply_markup=main_menu(m.from_user.id))


@dp.callback_query(F.data.startswith("srv_edit:"))
async def service_edit_start(q: CallbackQuery, state: FSMContext):
    if not is_admin(q.from_user.id):
        await q.answer("Нет доступа", show_alert=True); return
    sid = int(q.data.split(":")[1])
    with db() as c:
        row = c.execute("SELECT * FROM services WHERE id=? AND active=1", (sid,)).fetchone()
    if not row:
        await q.answer("Услуга не найдена", show_alert=True); return
    await state.update_data(edit_service_id=sid)
    await state.set_state(EditService.name)
    await q.message.answer(f"Изменение услуги «{row['name']}».\nВведите новое название или отправьте - чтобы оставить прежнее:")
    await q.answer()

@dp.message(EditService.name)
async def service_edit_name(m: Message, state: FSMContext):
    await state.update_data(edit_name=None if m.text.strip() == "-" else m.text.strip())
    await state.set_state(EditService.price)
    await m.answer("Введите новую цену в рублях или - чтобы оставить прежнюю:")

@dp.message(EditService.price)
async def service_edit_price(m: Message, state: FSMContext):
    raw = m.text.strip()
    if raw != "-" and (not raw.isdigit() or int(raw) < 0):
        await m.answer("Введите неотрицательную цену целым числом или -."); return
    await state.update_data(edit_price=None if raw == "-" else int(raw))
    await state.set_state(EditService.duration)
    await m.answer("Введите новую длительность в минутах (не менее 5) или - чтобы оставить прежнюю:")

@dp.message(EditService.duration)
async def service_edit_duration(m: Message, state: FSMContext):
    raw = m.text.strip()
    if raw != "-" and (not raw.isdigit() or int(raw) < 5):
        await m.answer("Введите длительность не менее 5 минут или -."); return
    data = await state.get_data()
    with db() as c:
        row = c.execute("SELECT name,price,duration FROM services WHERE id=?", (data["edit_service_id"],)).fetchone()
        name = data.get("edit_name") or row["name"]
        price = data.get("edit_price") if data.get("edit_price") is not None else row["price"]
        duration = int(raw) if raw != "-" else row["duration"]
        c.execute("UPDATE services SET name=?,price=?,duration=? WHERE id=?", (name, price, duration, data["edit_service_id"]))
    await state.clear()
    await m.answer(f"✅ Услуга обновлена: {name}, {price} ₽, {duration} минут.", reply_markup=main_menu(m.from_user.id))

@dp.callback_query(F.data.startswith("srv_del:"))
async def service_delete(q: CallbackQuery):
    if not is_admin(q.from_user.id): return
    sid = int(q.data.split(":")[1])
    with db() as c: c.execute("UPDATE services SET active=0 WHERE id=?", (sid,))
    await q.answer("Услуга отключена")
    await q.message.edit_text("Услуга отключена. Старые записи сохраняются.", reply_markup=back_admin())


@dp.callback_query(F.data.startswith("winemp:"))
async def window_employee(q: CallbackQuery, state: FSMContext):
    if not is_admin(q.from_user.id): return
    await state.update_data(employee_id=int(q.data.split(":")[1]))
    kb = InlineKeyboardBuilder()
    kb.button(text="🟢 Рабочее / свободное окно", callback_data="wintype:work")
    kb.button(text="☕ Перерыв / отдых", callback_data="wintype:rest")
    kb.adjust(1)
    await state.set_state(AddWindow.kind)
    await q.message.edit_text("Что добавить в расписание?", reply_markup=kb.as_markup())
    await q.answer()


@dp.callback_query(AddWindow.kind, F.data.startswith("wintype:"))
async def window_kind(q: CallbackQuery, state: FSMContext):
    kind = q.data.split(":")[1]
    await state.update_data(window_kind=kind)
    await state.set_state(AddWindow.day)
    await q.message.edit_text("Введите дату в формате ГГГГ-ММ-ДД, например 2026-12-25:")
    await q.answer()


@dp.message(AddWindow.day)
async def window_day(m: Message, state: FSMContext):
    try:
        d = date.fromisoformat(m.text.strip())
        if d < datetime.now(TZ).date(): raise ValueError()
    except ValueError:
        await m.answer("Неверная дата. Используйте ГГГГ-ММ-ДД и дату не в прошлом.")
        return
    await state.update_data(day=d.isoformat())
    await state.set_state(AddWindow.start)
    await m.answer("Введите время начала свободного окна, например 10:00:")


@dp.message(AddWindow.start)
async def window_start(m: Message, state: FSMContext):
    try: t = datetime.strptime(m.text.strip(), "%H:%M").time()
    except ValueError:
        await m.answer("Неверное время. Пример: 10:00")
        return
    data = await state.get_data()
    start = datetime.combine(date.fromisoformat(data["day"]), t, TZ)
    if start <= datetime.now(TZ):
        await m.answer("Это время уже прошло. Введите другое время.")
        return
    await state.update_data(window_start=start.isoformat())
    await state.set_state(AddWindow.duration)
    await m.answer("На сколько минут открыть свободное окно? Например 240 для четырёх часов:")


@dp.message(AddWindow.duration)
async def window_duration(m: Message, state: FSMContext):
    if not m.text.isdigit() or not 5 <= int(m.text) <= 720:
        await m.answer("Введите длительность от 5 до 720 минут.")
        return
    data = await state.get_data()
    start = datetime.fromisoformat(data["window_start"])
    end = start + timedelta(minutes=int(m.text))
    with db() as c:
        emp = c.execute("SELECT name FROM employees WHERE id=?", (data["employee_id"],)).fetchone()
        if data.get("window_kind") == "rest":
            overlaps = c.execute("""SELECT id FROM breaks WHERE employee_id=? AND active=1
              AND starts_at<? AND ends_at>?""", (data["employee_id"], end.isoformat(), start.isoformat())).fetchone()
            if overlaps:
                await m.answer("У этого мастера уже есть пересекающийся перерыв.")
                return
            c.execute("INSERT INTO breaks(employee_id,starts_at,ends_at) VALUES(?,?,?)", (data["employee_id"], start.isoformat(), end.isoformat()))
            kind_text = "перерыв / отдых"
        else:
            overlaps = c.execute("""SELECT id FROM availability_windows WHERE employee_id=? AND active=1
              AND starts_at<? AND ends_at>?""", (data["employee_id"], end.isoformat(), start.isoformat())).fetchone()
            if overlaps:
                await m.answer("У этого мастера уже есть пересекающееся рабочее окно. Удалите или измените старое окно.")
                return
            c.execute("INSERT INTO availability_windows(employee_id,starts_at,ends_at) VALUES(?,?,?)", (data["employee_id"], start.isoformat(), end.isoformat()))
            kind_text = "свободное рабочее окно"
    await state.clear()
    await m.answer(f"✅ Добавлено: {kind_text}.\n{emp['name']}\n{dt_label(start)} — {end.strftime('%H:%M')}\nДлительность: {int(m.text)} минут.\nБот учтёт это при подборе времени.", reply_markup=main_menu(m.from_user.id))


@dp.callback_query(F.data.startswith("breakdel:"))
async def break_delete(q: CallbackQuery):
    if not is_admin(q.from_user.id): return
    rid = int(q.data.split(":")[1])
    with db() as c:
        c.execute("UPDATE breaks SET active=0 WHERE id=?", (rid,))
    await q.answer("Перерыв удалён")
    await q.message.edit_text("Перерыв удалён. Время снова может быть доступно для записи, если оно входит в рабочее окно.", reply_markup=back_admin())


@dp.callback_query(F.data.startswith("windel:"))
async def window_delete(q: CallbackQuery):
    if not is_admin(q.from_user.id): return
    wid = int(q.data.split(":")[1])
    with db() as c:
        c.execute("UPDATE availability_windows SET active=0 WHERE id=?", (wid,))
    await q.answer("Окно удалено")
    await q.message.edit_text("Свободное окно удалено. Уже подтверждённые записи не отменены.", reply_markup=back_admin())


@dp.callback_query(F.data.startswith("setting:"))
async def setting_select(q: CallbackQuery, state: FSMContext):
    if not is_admin(q.from_user.id): return
    key = q.data.split(":")[1]
    await state.update_data(setting_key=key)
    await state.set_state(EditSalon.value)
    await q.message.edit_text(f"Текущее значение:\n{setting(key)}\n\nОтправьте новое значение:")
    await q.answer()


@dp.message(EditSalon.value)
async def setting_value(m: Message, state: FSMContext):
    data = await state.get_data()
    with db() as c:
        c.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                  (data["setting_key"], m.text.strip()))
    await state.clear()
    await m.answer("✅ Настройки сохранены.", reply_markup=main_menu(m.from_user.id))


@dp.message(Announcement.text)
async def announce(m: Message, state: FSMContext):
    if not is_admin(m.from_user.id): return
    with db() as c:
        users = [r[0] for r in c.execute("SELECT DISTINCT user_id FROM bookings").fetchall()]
    sent = 0
    for uid in users:
        try:
            await bot.send_message(uid, f"📢 Объявление от салона:\n\n{m.text.strip()}")
            sent += 1
        except Exception:
            pass
    await state.clear()
    await m.answer(f"Объявление отправлено {sent} пользователям.", reply_markup=main_menu(m.from_user.id))


@dp.message()
async def fallback(m: Message):
    if m.text and m.text.startswith("/"):
        return
    await m.answer("Выберите раздел в меню ниже.", reply_markup=main_menu(m.from_user.id))


async def reminder_worker():
    """Send persistent 24-hour and 2-hour reminders; sent markers survive restarts."""
    while True:
        try:
            now = datetime.now(TZ)
            with db() as c:
                rows = c.execute("""SELECT b.*, e.name employee FROM bookings b
                  JOIN employees e ON e.id=b.employee_id
                  WHERE b.status='confirmed' AND b.starts_at>? AND b.starts_at<=?
                  ORDER BY b.starts_at""", (now.isoformat(), (now + timedelta(hours=24)).isoformat())).fetchall()
                for row in rows:
                    start = datetime.fromisoformat(row["starts_at"])
                    remaining = start - now
                    reminder_type = "24h" if timedelta(hours=2) < remaining <= timedelta(hours=24) else ("2h" if timedelta(0) < remaining <= timedelta(hours=2) else None)
                    if not reminder_type:
                        continue
                    sent = c.execute("SELECT 1 FROM reminder_log WHERE booking_id=? AND reminder_type=?", (row["id"], reminder_type)).fetchone()
                    if sent:
                        continue
                    finish = start + timedelta(minutes=row["total_duration"] or 30)
                    label = "завтра" if reminder_type == "24h" else "скоро"
                    text = (f"⏰ Напоминание о записи в салон «{setting('salon_name')}»\n\n"
                      f"Ваша запись {label}: {dt_label(start)}\nВремя: {start.strftime('%H:%M')}–{finish.strftime('%H:%M')}\n"
                      f"Мастер: {row['employee']}\nУслуги: {row['service_names']}\nТелефон салона: {setting('phone')}\n\n"
                      "Если планы изменились, откройте раздел «Мои записи» в боте.")
                    try:
                        await bot.send_message(row["user_id"], text)
                        c.execute("INSERT OR IGNORE INTO reminder_log(booking_id,reminder_type,sent_at) VALUES(?,?,?)",
                                  (row["id"], reminder_type, now.isoformat()))
                    except Exception as exc:
                        logging.warning("Не удалось отправить напоминание по записи %s: %s", row["id"], exc)
        except Exception:
            logging.exception("Ошибка фоновой отправки напоминаний")
        await asyncio.sleep(60)

async def main():
    if not TOKEN:
        raise RuntimeError("Укажите BOT_TOKEN в файле .env")
    if not OWNER_ID:
        raise RuntimeError("Укажите OWNER_ID в .env — Telegram ID главного администратора")
    init_db()
    reminder_task = asyncio.create_task(reminder_worker())
    try:
        await dp.start_polling(bot)
    finally:
        reminder_task.cancel()
        try:
            await reminder_task
        except asyncio.CancelledError:
            pass


if __name__ == "__main__":
    asyncio.run(main())
