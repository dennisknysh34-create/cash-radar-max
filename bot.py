import logging
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from config import (
    ADMIN_IDS,
    AI_PROVIDER,
    ALLOWED_USERS,
    BANKS,
    CATEGORIES,
    CLOUDRU_API_KEY,
    CLOUDRU_BASE_URL,
    CLOUDRU_COOLDOWN_SEC,
    CLOUDRU_MAX_TOKENS,
    CLOUDRU_MODEL,
    CLOUDRU_TIMEOUT_SEC,
    DB_PATH,
    DEAL_TYPES,
    DEDUP_HOURS,
    DEFAULT_CHANNELS,
    FIRST_RUN_LOOKBACK_HOURS,
    GIGACHAT_COOLDOWN_SEC,
    GIGACHAT_CREDENTIALS,
    GIGACHAT_MODEL,
    GIGACHAT_SCOPE,
    MAX_AI_PER_CYCLE,
    MAX_API_BASE_URL,
    MAX_BOT_TOKEN,
    MAX_POST_AGE_HOURS,
    SCAN_INTERVAL_SEC,
    SSL_VERIFY,
)
from database import Database
from filters import is_duplicate_deal, prefilter_post
from gigachat_client import GigaChatClient
from max_api import MaxBotAPI
from tg_parser import fetch_channel_posts

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger("cash_radar")

MSK_TZ = timezone(timedelta(hours=3))
_scan_lock = threading.Lock()


def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS


def cb_btn(text: str, payload: str) -> dict[str, str]:
    return {"type": "callback", "text": text, "payload": payload}


def link_btn(text: str, url: str) -> dict[str, str]:
    return {"type": "link", "text": text, "url": url}


# --- Построение экранов меню ---

def build_main_menu(user: dict[str, Any]) -> tuple[str, list[list[dict[str, str]]]]:
    status_line = "⏸ Уведомления на паузе" if user["is_paused"] else "🟢 Радар активен"
    text = (
        f"**КэшРадар — главное меню**\n\n"
        f"Статус: {status_line}\n"
        f"Типов акций: {len(user['deal_types'])} из {len(DEAL_TYPES)}\n"
        f"Банков и сетей: {len(user['banks'])} из {len(BANKS)}\n"
        f"Категорий товаров: {len(user['categories'])} из {len(CATEGORIES)}"
    )
    pause_label = "▶️ Возобновить уведомления" if user["is_paused"] else "⏸ Поставить на паузу"
    buttons = [
        [cb_btn("⚙️ Настройки фильтров", "menu:settings")],
        [cb_btn(pause_label, "action:toggle_pause")],
    ]
    if is_admin(user["user_id"]):
        buttons.append([cb_btn("🛠 Админка", "admin:menu")])
    return text, buttons


def build_settings_menu() -> tuple[str, list[list[dict[str, str]]]]:
    text = "**⚙️ Настройки фильтров**\n\nВыбери раздел, чтобы включить или отключить нужные пункты:"
    buttons = [
        [cb_btn("🎯 Типы акций", "settings:deal_types")],
        [cb_btn("🏦 Мои банки и сети", "settings:banks")],
        [cb_btn("📦 Категории товаров", "settings:categories")],
        [cb_btn("⬅️ Назад в меню", "menu:main")],
    ]
    return text, buttons


def build_toggle_menu(
    user: dict[str, Any],
    field: str,
    items: dict[str, str],
    title: str,
) -> tuple[str, list[list[dict[str, str]]]]:
    enabled = set(user[field])
    text = f"**{title}**\n\nНажимай на кнопки, чтобы включать (✅) или выключать (❌):"
    buttons: list[list[dict[str, str]]] = []
    row: list[dict[str, str]] = []

    for key, label in items.items():
        mark = "✅" if key in enabled else "❌"
        btn = cb_btn(f"{mark} {label}", f"toggle:{field}:{key}")
        if field == "banks":
            row.append(btn)
            if len(row) == 2:
                buttons.append(row)
                row = []
        else:
            buttons.append([btn])

    if row:
        buttons.append(row)

    buttons.append([cb_btn("⬅️ К разделам настроек", "menu:settings")])
    return text, buttons


def build_admin_menu() -> tuple[str, list[list[dict[str, str]]]]:
    text = (
        "**🛠 Панель администратора**\n\n"
        "Доступные команды текстом:\n"
        "`/add_channel @имя [банк]` — добавить канал\n"
        "`/del_channel @имя` — удалить канал\n"
        "`/add_user ID` / `/del_user ID` — доступ\n"
        "`/scan` — проверить каналы | `/test_ai` — тест ИИ"
    )
    buttons = [
        [cb_btn("📊 Статус и токены", "admin:status")],
        [cb_btn("🧪 Тест ИИ", "admin:test_ai")],
        [cb_btn("📡 Список каналов", "admin:channels")],
        [cb_btn("👥 Пользователи", "admin:users")],
        [cb_btn("🔄 Проверить каналы сейчас", "admin:scan")],
        [cb_btn("⬅️ Главное меню", "menu:main")],
    ]
    return text, buttons


# --- Подбор адресатов и рассылка карточки ---

def user_matches_deal(user: dict[str, Any], deal: dict[str, Any]) -> bool:
    if deal["deal_type"] not in user["deal_types"]:
        return False

    cat = deal["category"]
    if cat != "universal" and cat not in user["categories"]:
        return False

    bank = deal["bank"]
    if deal["deal_type"] == "bank_cashback":
        if bank not in user["banks"]:
            return False
    elif bank != "other":
        if bank not in user["banks"]:
            return False

    return True


def format_deal_card(deal: dict[str, Any], channel: str, for_admin: bool = False) -> str:
    type_label = DEAL_TYPES.get(deal["deal_type"], deal["deal_type"])
    bank_label = BANKS.get(deal["bank"], "")
    cat_label = "🌐 Любые покупки" if deal["category"] == "universal" else CATEGORIES.get(deal["category"], "")

    header = f"{type_label}"
    if deal["bank"] != "other" and bank_label:
        header += f" • {bank_label}"

    footer = f"Категория: {cat_label}"
    if for_admin:
        footer += f" | Источник: @{channel}"

    lines = [
        f"**{deal['title']}**",
        f"_{header}_",
        "",
        deal["summary"],
        "",
        footer,
    ]
    return "\n".join(lines)


def build_deal_buttons(
    deal: dict[str, Any],
    post_url: str,
    for_admin: bool = False,
) -> list[list[dict[str, str]]]:
    buttons: list[list[dict[str, str]]] = []
    if deal.get("deal_url"):
        buttons.append([link_btn("🛒 Перейти к акции", deal["deal_url"])])
    if for_admin and post_url:
        buttons.append([link_btn("🔗 Оригинал в TG (админ)", post_url)])
    if for_admin:
        buttons.append(
            [
                cb_btn("⚙️ Меню", "menu:new"),
                cb_btn("🛠 Админка", "admin:new"),
            ]
        )
    else:
        buttons.append([cb_btn("⚙️ Меню и фильтры", "menu:new")])
    return buttons


def send_to_user(
    api: MaxBotAPI,
    user: dict[str, Any],
    text: str,
    buttons: Optional[list[list[dict[str, str]]]] = None,
    image_attachment: Optional[dict[str, Any]] = None,
) -> bool:
    try:
        api.send_message(
            text=text,
            chat_id=user.get("chat_id"),
            user_id=None if user.get("chat_id") else user["user_id"],
            buttons=buttons,
            image_attachment=image_attachment,
        )
        return True
    except Exception as exc:
        logger.warning("Не удалось отправить сообщение user_id=%s: %s", user["user_id"], exc)
        return False


# --- Фоновый сканер каналов ---

def scan_once(db: Database, gc: GigaChatClient, api: MaxBotAPI) -> dict[str, int]:
    if not _scan_lock.acquire(blocking=False):
        return {"skipped_busy": 1}

    stats = {
        "channels_checked": 0,
        "channels_skipped": 0,
        "posts_new": 0,
        "prefiltered": 0,
        "ai_calls": 0,
        "ai_errors": 0,
        "deals_sent": 0,
    }
    try:
        active_users = db.get_active_users()
        if not active_users:
            logger.info("Нет активных пользователей — пропускаю цикл сканирования.")
            stats["no_active_users"] = 1
            return stats

        active_banks = db.get_active_bank_keys()
        channels = db.get_channels(only_enabled=True)
        now_utc = datetime.now(timezone.utc)
        ai_calls_this_cycle = 0
        errors: list[str] = []

        for ch in channels:
            uname = ch["username"]
            ch_bank = ch["bank_key"]
            last_id = ch["last_post_id"]

            if ch_bank and ch_bank not in active_banks:
                stats["channels_skipped"] += 1
                continue

            try:
                posts = fetch_channel_posts(uname)
                stats["channels_checked"] += 1
            except Exception as exc:
                logger.warning("Ошибка парсинга @%s: %s", uname, exc)
                errors.append(f"@{uname}: {exc}")
                continue

            if not posts:
                continue

            newest_id = max(p["post_id"] for p in posts)

            if last_id == 0:
                cutoff = now_utc - timedelta(hours=FIRST_RUN_LOOKBACK_HOURS)
                candidates = [
                    p for p in posts
                    if p["published_at"] is None or p["published_at"] >= cutoff
                ][-2:]
            else:
                cutoff = now_utc - timedelta(hours=MAX_POST_AGE_HOURS)
                candidates = [
                    p for p in posts
                    if p["post_id"] > last_id
                    and (p["published_at"] is None or p["published_at"] >= cutoff)
                ]

            for post in candidates:
                pid = post["post_id"]
                if db.is_post_seen(uname, pid):
                    continue

                stats["posts_new"] += 1
                db.inc_stat("posts_scanned")

                passed, reason, _ = prefilter_post(post["text"], ch_bank, active_banks)
                if not passed:
                    db.mark_post_seen(uname, pid)
                    stats["prefiltered"] += 1
                    db.inc_stat("posts_prefiltered")
                    logger.debug("Отсеян @%s/%s (%s)", uname, pid, reason)
                    continue

                if ai_calls_this_cycle >= MAX_AI_PER_CYCLE:
                    logger.info("Достигнут лимит ИИ-проверок за цикл (%s), остальное в следующем цикле", MAX_AI_PER_CYCLE)
                    break

                ai_calls_this_cycle += 1
                db.mark_post_seen(uname, pid)

                deal = gc.analyze_post(
                    post_text=post["text"],
                    channel=uname,
                    channel_bank_key=ch_bank,
                    links=post.get("links"),
                )
                if deal is None:
                    stats["ai_errors"] += 1
                    db.inc_stat("posts_ai_errors")
                    db.set_meta("last_ai_error", gc.last_error)
                    continue

                stats["ai_calls"] += 1
                db.inc_stat("posts_ai_checked")
                db.set_meta("last_ai_error", "нет")

                if not deal["is_worthy"]:
                    reason_txt = deal.get("reject_reason") or "не подошёл под критерии"
                    db.set_meta("last_ai_verdict", f"@{uname}/{pid} — отклонён ({reason_txt}) [{gc.last_tokens} ток.]")
                    logger.info("ИИ отклонил @%s/%s: %s", uname, pid, reason_txt)
                    continue

                db.set_meta("last_ai_verdict", f"@{uname}/{pid} — ПРИНЯТ: {deal['title']} [{gc.last_tokens} ток.]")

                recent_deals = db.get_recent_deals(hours=DEDUP_HOURS)
                if is_duplicate_deal(deal["title"], deal["bank"], recent_deals, deal_type=deal["deal_type"]):
                    logger.info("Дубль акции пропущен: %s", deal["title"])
                    continue

                db.save_sent_deal(
                    title=deal["title"],
                    bank_key=deal["bank"],
                    deal_type=deal["deal_type"],
                    category=deal["category"],
                    channel=uname,
                    post_url=post["post_url"],
                )
                db.inc_stat("deals_found")

                matched_users = [u for u in active_users if user_matches_deal(u, deal)]
                if not matched_users:
                    continue

                # Прикрепляем картинку, только если пост не является сборной солянкой из разных акций
                image_attachment = None
                if post.get("image_url") and deal.get("use_post_image", True):
                    image_attachment = api.upload_image_from_url(post["image_url"])

                delivered = 0
                for user in matched_users:
                    adm = is_admin(user["user_id"])
                    card_text = format_deal_card(deal, uname, for_admin=adm)
                    card_buttons = build_deal_buttons(deal, post["post_url"], for_admin=adm)
                    if send_to_user(api, user, card_text, card_buttons, image_attachment=image_attachment):
                        delivered += 1

                if delivered > 0:
                    stats["deals_sent"] += 1
                    logger.info("Отправлена акция '%s' (%s получателям)", deal["title"], delivered)

            if newest_id > last_id:
                db.update_channel_last_post(uname, newest_id)

            time.sleep(0.8)

        db.cleanup_old_records()
        db.set_meta("last_scan_at", datetime.now(MSK_TZ).strftime("%d.%m.%Y %H:%M:%S МСК"))
        db.set_meta("last_scan_error", "; ".join(errors[:3]) if errors else "нет")
        logger.info("Цикл завершён: %s", stats)
        return stats
    finally:
        _scan_lock.release()


def run_manual_scan_async(
    db: Database,
    gc: GigaChatClient,
    api: MaxBotAPI,
    chat_id: Optional[int],
    user_id: int,
) -> None:
    stats = scan_once(db, gc, api)
    if stats.get("skipped_busy"):
        report = "⏳ Проверка каналов уже идёт прямо сейчас — дождись завершения текущего цикла."
    elif stats.get("no_active_users"):
        report = "⏸ Проверка пропущена: все пользователи сейчас на паузе."
    else:
        report = (
            f"✅ **Проверка каналов завершена**\n\n"
            f"📡 Проверено каналов: {stats['channels_checked']} (спящих: {stats['channels_skipped']})\n"
            f"🆕 Новых постов: {stats['posts_new']}\n"
            f"🧹 Отсеяно кодом: {stats['prefiltered']}\n"
            f"🤖 Проверено ИИ (ок / ошибок): {stats['ai_calls']} / {stats['ai_errors']}\n"
            f"🔥 Отправлено акций: {stats['deals_sent']}"
        )
    try:
        api.send_message(
            text=report,
            chat_id=chat_id,
            user_id=None if chat_id else user_id,
            buttons=[[cb_btn("⬅️ В админку", "admin:menu")]],
        )
    except Exception as exc:
        logger.warning("Не удалось отправить отчёт ручного скана: %s", exc)


def scanner_loop(db: Database, gc: GigaChatClient, api: MaxBotAPI) -> None:
    time.sleep(5)
    while True:
        try:
            scan_once(db, gc, api)
        except Exception as exc:
            logger.exception("Непредвиденная ошибка в сканере: %s", exc)
        time.sleep(SCAN_INTERVAL_SEC)


# --- Обработка событий MAX ---

def build_status_text(db: Database, gc: GigaChatClient) -> str:
    st = db.get_stats_summary()
    balance = gc.get_balance()
    active_banks = sorted(db.get_active_bank_keys())
    banks_str = ", ".join(BANKS.get(b, b) for b in active_banks) or "нет"
    ai_errors = db.get_meta("stat_posts_ai_errors", "0")
    last_ai_err = db.get_meta("last_ai_error", "нет")
    last_ai_verdict = db.get_meta("last_ai_verdict", "ещё не было")
    return (
        f"**📊 Статус КэшРадара**\n\n"
        f"👥 Пользователей (активных/всего): {st['users_active']} / {st['users_total']}\n"
        f"📡 Каналов в базе: {st['channels_total']}\n"
        f"🏦 Активные банки/сети: {banks_str}\n\n"
        f"🔎 Просмотрено постов: {st['posts_scanned']}\n"
        f"🧹 Отсеяно кодом (до ИИ): {st['posts_prefiltered']}\n"
        f"🤖 Проверено ИИ (ок / ошибок): {st['posts_ai_checked']} / {ai_errors}\n"
        f"🔥 Найдено годных акций: {st['deals_found']}\n\n"
        f"🧠 Провайдер / модель: `{gc.provider}` / `{gc.active_model}`\n"
        f"📝 Последний вердикт ИИ: {last_ai_verdict}\n"
        f"❗ Последняя ошибка ИИ: {last_ai_err}\n\n"
        f"🕒 Последний скан: {st['last_scan_at']}\n"
        f"⚠️ Ошибки скана: {st['last_scan_error']}\n\n"
        f"🪙 **Баланс / тариф:**\n{balance}"
    )


def notify_admins_new_user(api: MaxBotAPI, db: Database, user_id: int, name: str) -> None:
    label = f"{name} (`{user_id}`)" if name else f"`{user_id}`"
    text = f"🔔 **Запрос доступа в КэшРадар**\n\nПользователь: {label}\nОдобрить доступ?"
    buttons = [
        [
            cb_btn("✅ Одобрить", f"approve:{user_id}"),
            cb_btn("❌ Отклонить", f"reject:{user_id}"),
        ]
    ]
    for adm_id in ADMIN_IDS:
        adm = db.get_user(adm_id)
        if adm:
            send_to_user(api, adm, text, buttons)
        else:
            try:
                api.send_message(text=text, user_id=adm_id, buttons=buttons)
            except Exception as exc:
                logger.warning("Не смог уведомить админа %s: %s", adm_id, exc)


def run_ai_test_async(api: MaxBotAPI, gc: GigaChatClient, chat_id: Optional[int], user_id: int) -> None:
    res = gc.test_connection()
    try:
        api.send_message(
            text=res,
            chat_id=chat_id,
            user_id=None if chat_id else user_id,
            buttons=[[cb_btn("⬅️ В админку", "admin:menu")]],
        )
    except Exception as exc:
        logger.warning("Не удалось отправить результат теста ИИ: %s", exc)


def handle_text_or_start(
    db: Database,
    gc: GigaChatClient,
    api: MaxBotAPI,
    user_id: int,
    chat_id: Optional[int],
    name: str,
    text: str,
) -> None:
    auto_approve = user_id in ALLOWED_USERS or is_admin(user_id)
    existed = db.get_user(user_id) is not None
    user = db.ensure_user(user_id=user_id, chat_id=chat_id, name=name, auto_approve=auto_approve)

    if not user["is_approved"]:
        api.send_message(
            text=(
                f"🔒 Доступ к боту ограничен.\n"
                f"Передай администратору свой ID: `{user_id}`\n\n"
                f"Запрос на доступ уже отправлен администратору."
            ),
            chat_id=chat_id,
            user_id=None if chat_id else user_id,
        )
        if not existed:
            notify_admins_new_user(api, db, user_id, name)
        return

    cmd = text.strip()
    parts = cmd.split()
    command = parts[0].lower() if parts else "/start"

    if command in ("/start", "/menu", "меню"):
        menu_text, buttons = build_main_menu(user)
        api.send_message(menu_text, chat_id=chat_id, user_id=None if chat_id else user_id, buttons=buttons)
        return

    if command in ("/settings", "настройки"):
        st_text, buttons = build_settings_menu()
        api.send_message(st_text, chat_id=chat_id, user_id=None if chat_id else user_id, buttons=buttons)
        return

    if command == "/pause":
        user = db.set_user_paused(user_id, not user["is_paused"])
        menu_text, buttons = build_main_menu(user)
        api.send_message(menu_text, chat_id=chat_id, user_id=None if chat_id else user_id, buttons=buttons)
        return

    admin_commands = {
        "/admin",
        "/status",
        "/channels",
        "/add_channel",
        "/del_channel",
        "/add_user",
        "/del_user",
        "/scan",
        "/test_ai",
    }
    if command in admin_commands:
        if not is_admin(user_id):
            api.send_message("⛔ Эта команда доступна только администратору.", chat_id=chat_id)
            return

        if command == "/admin":
            a_text, buttons = build_admin_menu()
            api.send_message(a_text, chat_id=chat_id, buttons=buttons)
            return

        if command == "/status":
            api.send_message(build_status_text(db, gc), chat_id=chat_id)
            return

        if command == "/test_ai":
            api.send_message(
                f"🧪 Проверяю связь с ИИ (`{gc.provider}` / `{gc.active_model}`), подожди немного...",
                chat_id=chat_id,
            )
            threading.Thread(target=run_ai_test_async, args=(api, gc, chat_id, user_id), daemon=True).start()
            return

        if command == "/channels":
            chs = db.get_channels()
            lines = ["**📡 Каналы в базе:**\n"]
            for c in chs:
                tag = BANKS.get(c["bank_key"], c["bank_key"]) if c["bank_key"] else "Общий агрегатор"
                lines.append(f"• @{c['username']} — _{tag}_")
            api.send_message("\n".join(lines), chat_id=chat_id)
            return

        if command == "/add_channel":
            if len(parts) < 2:
                bank_keys = ", ".join(BANKS.keys())
                api.send_message(
                    f"Использование: `/add_channel @username [ключ_банка]`\n"
                    f"Ключи банков (опционально): `{bank_keys}`\n"
                    f"Если ключ не указан — канал добавится как общий агрегатор.",
                    chat_id=chat_id,
                )
                return
            uname = parts[1].lstrip("@")
            bank_key = parts[2].lower() if len(parts) >= 3 else None
            if bank_key and bank_key not in BANKS:
                api.send_message(f"Неизвестный ключ банка `{bank_key}`. Доступные: {', '.join(BANKS.keys())}", chat_id=chat_id)
                return
            db.add_channel(uname, bank_key)
            tag = BANKS[bank_key] if bank_key else "Общий агрегатор"
            api.send_message(f"✅ Канал @{uname} добавлен ({tag}).", chat_id=chat_id)
            return

        if command == "/del_channel":
            if len(parts) < 2:
                api.send_message("Использование: `/del_channel @username`", chat_id=chat_id)
                return
            uname = parts[1].lstrip("@")
            ok = db.remove_channel(uname)
            msg = f"🗑 Канал @{uname} удалён." if ok else f"Канал @{uname} не найден."
            api.send_message(msg, chat_id=chat_id)
            return

        if command == "/add_user":
            if len(parts) < 2 or not parts[1].lstrip("-").isdigit():
                api.send_message("Использование: `/add_user 12345678`", chat_id=chat_id)
                return
            target_id = int(parts[1])
            target = db.set_user_approved(target_id, True)
            api.send_message(f"✅ Пользователю `{target_id}` выдан доступ.", chat_id=chat_id)
            send_to_user(api, target, "✅ Доступ к **КэшРадару** открыт! Нажми `/menu`, чтобы настроить фильтры.")
            return

        if command == "/del_user":
            if len(parts) < 2 or not parts[1].lstrip("-").isdigit():
                api.send_message("Использование: `/del_user 12345678`", chat_id=chat_id)
                return
            target_id = int(parts[1])
            if is_admin(target_id):
                api.send_message("Нельзя удалить администратора.", chat_id=chat_id)
                return
            db.set_user_approved(target_id, False)
            api.send_message(f"🚫 Доступ для `{target_id}` закрыт.", chat_id=chat_id)
            return

        if command == "/scan":
            api.send_message("🔄 Запускаю внеочередную проверку каналов. Как закончу — пришлю отчёт сюда.", chat_id=chat_id)
            threading.Thread(
                target=run_manual_scan_async,
                args=(db, gc, api, chat_id, user_id),
                daemon=True,
            ).start()
            return

    menu_text, buttons = build_main_menu(user)
    api.send_message(menu_text, chat_id=chat_id, user_id=None if chat_id else user_id, buttons=buttons)


def handle_callback(
    db: Database,
    gc: GigaChatClient,
    api: MaxBotAPI,
    callback_id: str,
    payload: str,
    user_id: int,
    chat_id: Optional[int],
    message_id: Optional[str],
    name: str,
) -> None:
    user = db.ensure_user(
        user_id=user_id,
        chat_id=chat_id,
        name=name,
        auto_approve=(user_id in ALLOWED_USERS or is_admin(user_id)),
    )

    if not user["is_approved"]:
        api.answer_callback(callback_id, notification="Доступ ограничен")
        return

    def reply(text: str, buttons: Optional[list[list[dict[str, str]]]] = None, toast: Optional[str] = None):
        try:
            api.answer_callback(
                callback_id=callback_id,
                text=text,
                buttons=buttons,
                notification=toast,
            )
            return
        except Exception as exc:
            logger.warning("answer_callback с message не прошёл (%s), пробую edit_message", exc)

        if message_id:
            try:
                api.edit_message(message_id=message_id, text=text, buttons=buttons)
            except Exception:
                api.send_message(text=text, chat_id=chat_id, user_id=None if chat_id else user_id, buttons=buttons)
        else:
            api.send_message(text=text, chat_id=chat_id, user_id=None if chat_id else user_id, buttons=buttons)

        if toast:
            try:
                api.answer_callback(callback_id=callback_id, notification=toast)
            except Exception:
                pass

    # Открытие нового меню в самом низу чата без затирания карточки акции
    if payload == "menu:new":
        api.answer_callback(callback_id, notification="Меню открыто")
        t, b = build_main_menu(user)
        api.send_message(t, chat_id=chat_id, user_id=None if chat_id else user_id, buttons=b)
        return

    if payload == "menu:main":
        t, b = build_main_menu(user)
        reply(t, b)
        return

    if payload == "menu:settings":
        t, b = build_settings_menu()
        reply(t, b)
        return

    if payload == "action:toggle_pause":
        user = db.set_user_paused(user_id, not user["is_paused"])
        t, b = build_main_menu(user)
        reply(t, b, toast="Пауза включена" if user["is_paused"] else "Уведомления возобновлены")
        return

    if payload == "settings:deal_types":
        t, b = build_toggle_menu(user, "deal_types", DEAL_TYPES, "🎯 Типы акций")
        reply(t, b)
        return

    if payload == "settings:banks":
        t, b = build_toggle_menu(user, "banks", BANKS, "🏦 Мои банки и сети")
        reply(t, b)
        return

    if payload == "settings:categories":
        t, b = build_toggle_menu(user, "categories", CATEGORIES, "📦 Категории товаров")
        reply(t, b)
        return

    if payload.startswith("toggle:"):
        _, field, key = payload.split(":", 2)
        user = db.toggle_user_filter(user_id, field, key)
        meta_map = {
            "deal_types": (DEAL_TYPES, "🎯 Типы акций"),
            "banks": (BANKS, "🏦 Мои банки и сети"),
            "categories": (CATEGORIES, "📦 Категории товаров"),
        }
        items_dict, title = meta_map[field]
        t, b = build_toggle_menu(user, field, items_dict, title)
        reply(t, b)
        return

    if payload.startswith(("admin:", "approve:", "reject:")):
        if not is_admin(user_id):
            api.answer_callback(callback_id, notification="Только для администратора")
            return

        if payload == "admin:new":
            api.answer_callback(callback_id, notification="Админка открыта")
            t, b = build_admin_menu()
            api.send_message(t, chat_id=chat_id, user_id=None if chat_id else user_id, buttons=b)
            return

        if payload == "admin:menu":
            t, b = build_admin_menu()
            reply(t, b)
            return

        if payload == "admin:status":
            reply(build_status_text(db, gc), [[cb_btn("⬅️ В админку", "admin:menu")]])
            return

        if payload == "admin:test_ai":
            api.answer_callback(callback_id, notification="Проверяю ИИ...")
            api.send_message(
                f"🧪 Проверяю связь с ИИ (`{gc.provider}` / `{gc.active_model}`), подожди немного...",
                chat_id=chat_id,
                user_id=None if chat_id else user_id,
            )
            threading.Thread(target=run_ai_test_async, args=(api, gc, chat_id, user_id), daemon=True).start()
            return

        if payload == "admin:channels":
            chs = db.get_channels()
            active_banks = db.get_active_bank_keys()
            lines = ["**📡 Каналы в базе:**\n"]
            for c in chs:
                if c["bank_key"]:
                    state = "🟢" if c["bank_key"] in active_banks else "💤"
                    tag = BANKS.get(c["bank_key"], c["bank_key"])
                else:
                    state = "🟢"
                    tag = "Агрегатор"
                lines.append(f"{state} @{c['username']} — _{tag}_")
            lines.append("\n_💤 — банк ни у кого не выбран, канал спит и не тратит ресурсы._")
            reply("\n".join(lines), [[cb_btn("⬅️ В админку", "admin:menu")]])
            return

        if payload == "admin:users":
            users = db.get_all_users()
            lines = ["**👥 Пользователи:**\n"]
            for u in users:
                st = "✅" if u["is_approved"] else "⏳"
                ps = " (пауза)" if u["is_paused"] else ""
                nm = u["name"] or "Без имени"
                lines.append(f"{st} {nm} — `{u['user_id']}`{ps}")
            reply("\n".join(lines), [[cb_btn("⬅️ В админку", "admin:menu")]])
            return

        if payload == "admin:scan":
            api.answer_callback(callback_id, notification="Проверка запущена")
            api.send_message(
                "🔄 Запустил внеочередную проверку каналов. Как закончу — пришлю отчёт сюда.",
                chat_id=chat_id,
                user_id=None if chat_id else user_id,
            )
            threading.Thread(
                target=run_manual_scan_async,
                args=(db, gc, api, chat_id, user_id),
                daemon=True,
            ).start()
            return

        if payload.startswith("approve:"):
            target_id = int(payload.split(":", 1)[1])
            target = db.set_user_approved(target_id, True)
            reply(f"✅ Пользователю `{target_id}` выдан доступ.", toast="Доступ одобрен")
            send_to_user(api, target, "✅ Доступ к **КэшРадару** открыт! Нажми `/menu`, чтобы настроить фильтры.")
            return

        if payload.startswith("reject:"):
            target_id = int(payload.split(":", 1)[1])
            db.set_user_approved(target_id, False)
            reply(f"❌ Запрос пользователя `{target_id}` отклонён.", toast="Отклонено")
            return

    api.answer_callback(callback_id, notification="Готово")


def handle_update(update: dict[str, Any], db: Database, gc: GigaChatClient, api: MaxBotAPI) -> None:
    utype = update.get("update_type")

    if utype == "bot_started":
        user_obj = update.get("user") or {}
        uid = user_obj.get("user_id")
        chat_id = update.get("chat_id")
        name = user_obj.get("name") or user_obj.get("first_name") or ""
        if uid is not None:
            handle_text_or_start(db, gc, api, int(uid), chat_id, name, "/start")
        return

    if utype == "message_created":
        msg = update.get("message") or {}
        sender = msg.get("sender") or {}
        recipient = msg.get("recipient") or {}
        body = msg.get("body") or {}
        uid = sender.get("user_id")
        chat_id = recipient.get("chat_id")
        name = sender.get("name") or sender.get("first_name") or ""
        text = body.get("text") or ""
        if uid is not None and not sender.get("is_bot"):
            handle_text_or_start(db, gc, api, int(uid), chat_id, name, text)
        return

    if utype == "message_callback":
        cb = update.get("callback") or {}
        cb_id = cb.get("callback_id")
        payload = cb.get("payload") or ""
        user_obj = cb.get("user") or {}
        msg = update.get("message") or {}
        recipient = msg.get("recipient") or {}
        body = msg.get("body") or {}
        uid = user_obj.get("user_id")
        chat_id = recipient.get("chat_id")
        mid = body.get("mid")
        name = user_obj.get("name") or user_obj.get("first_name") or ""
        if cb_id and uid is not None:
            handle_callback(db, gc, api, cb_id, payload, int(uid), chat_id, mid, name)
        return


def main() -> None:
    if not MAX_BOT_TOKEN:
        logger.critical("Не задана переменная окружения MAX_BOT_TOKEN / BOT_TOKEN!")
        sys.exit(1)

    db = Database(DB_PATH)
    db.seed_defaults(DEFAULT_CHANNELS, ADMIN_IDS, ALLOWED_USERS)

    gc = GigaChatClient(
        provider=AI_PROVIDER,
        cloudru_api_key=CLOUDRU_API_KEY,
        cloudru_model=CLOUDRU_MODEL,
        cloudru_base_url=CLOUDRU_BASE_URL,
        cloudru_cooldown_sec=CLOUDRU_COOLDOWN_SEC,
        cloudru_timeout_sec=CLOUDRU_TIMEOUT_SEC,
        cloudru_max_tokens=CLOUDRU_MAX_TOKENS,
        credentials=GIGACHAT_CREDENTIALS,
        scope=GIGACHAT_SCOPE,
        model=GIGACHAT_MODEL,
        cooldown_sec=GIGACHAT_COOLDOWN_SEC,
        verify=SSL_VERIFY,
    )
    api = MaxBotAPI(token=MAX_BOT_TOKEN, base_url=MAX_API_BASE_URL, verify=SSL_VERIFY)

    try:
        me = api.get_me()
        logger.info("Бот подключён к MAX: %s (ИИ: %s / %s)", me.get("name") or me, gc.provider, gc.active_model)
    except Exception as exc:
        logger.error("Не удалось выполнить /me в MAX API (проверь токен и MAX_API_BASE_URL): %s", exc)

    threading.Thread(target=scanner_loop, args=(db, gc, api), daemon=True).start()

    marker: Optional[int] = None
    logger.info("Запускаю Long Polling MAX...")
    while True:
        try:
            data = api.get_updates(marker=marker, timeout=25)
            updates = data.get("updates") or []
            if "marker" in data and data["marker"] is not None:
                marker = data["marker"]
            for upd in updates:
                try:
                    handle_update(upd, db, gc, api)
                except Exception as exc:
                    logger.exception("Ошибка обработки апдейта %s: %s", upd.get("update_type"), exc)
        except Exception as exc:
            logger.warning("Ошибка Long Polling (повтор через 5 сек): %s", exc)
            time.sleep(5)


if __name__ == "__main__":
    main()
