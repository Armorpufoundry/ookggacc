"""Telegram bot using aiogram 3.x.

Public commands:
    /start  - register and get a subscription link
    /sub    - reprint the subscription link
    /help   - usage instructions
    /status - account info

Admin commands (only for users listed in ``TELEGRAM_ADMINS``):
    /stats  - print counts of users / servers
    /grant <user_id> <days>
    /ban    <user_id>
    /unban  <user_id>
"""
from __future__ import annotations

import asyncio
import logging
import sys
import time
from pathlib import Path

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from shared import config, db  # noqa: E402


logging.basicConfig(level=logging.INFO, format="%(asctime)s [bot] %(levelname)s %(message)s")
log = logging.getLogger("bot")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _sub_url(token: str) -> str:
    return f"{config.PUBLIC_BASE_URL.rstrip('/')}/sub/{token}"


def _redirect_url(client: str, token: str) -> str:
    """Public HTTPS redirector that 302s to a client-specific deep-link.

    Telegram's Bot API forbids custom URL schemes like ``happ://`` directly
    in inline button ``url=`` fields, so we wrap them in an HTTPS redirect
    served by our own API at ``/r/<client>/<token>``.
    """
    return f"{config.PUBLIC_BASE_URL.rstrip('/')}/r/{client}/{token}"


def _is_admin(user_id: int) -> bool:
    return user_id in config.TELEGRAM_ADMINS


# Cache of telegram_user_id -> (subscribed_bool, checked_at_unix). Avoids hammering
# the Telegram Bot API with ``get_chat_member`` on every callback.
_CHANNEL_MEMBER_CACHE: dict[int, tuple[bool, float]] = {}
_CHANNEL_MEMBER_TTL = 60.0  # seconds


async def is_channel_member(bot: Bot, user_id: int) -> bool:
    """Whether ``user_id`` is subscribed to ``TELEGRAM_REQUIRED_CHANNEL``.

    If the gate is disabled (env var empty) - always returns True.
    If the API call fails (e.g. bot is not an admin of the channel) - logs the
    error and returns True so we don't lock real users out due to misconfig.
    """
    chan = config.TELEGRAM_REQUIRED_CHANNEL
    if not chan:
        return True

    cached = _CHANNEL_MEMBER_CACHE.get(user_id)
    if cached and (time.time() - cached[1]) < _CHANNEL_MEMBER_TTL:
        return cached[0]

    try:
        member = await bot.get_chat_member(chat_id=chan, user_id=user_id)
        # ``status`` is one of: creator, administrator, member, restricted,
        # left, kicked. "restricted" technically means still a member.
        ok = member.status in {"creator", "administrator", "member", "restricted"}
    except TelegramAPIError as exc:
        log.warning(
            "get_chat_member(%s, %s) failed (bot likely not channel admin): %s",
            chan, user_id, exc,
        )
        # Fail open so real users aren't locked out by a config mistake.
        ok = True
    _CHANNEL_MEMBER_CACHE[user_id] = (ok, time.time())
    return ok


def _invalidate_channel_cache(user_id: int) -> None:
    _CHANNEL_MEMBER_CACHE.pop(user_id, None)


def _kb_channel_gate() -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if config.TELEGRAM_CHANNEL_URL:
        rows.append([InlineKeyboardButton(
            text="📢 Открыть канал и подписаться",
            url=config.TELEGRAM_CHANNEL_URL,
        )])
    rows.append([InlineKeyboardButton(
        text="✅ Я подписался — проверь",
        callback_data="verify_sub",
    )])
    return InlineKeyboardMarkup(inline_keyboard=rows)


GATE_TEXT = (
    "🔒 <b>Подписка на канал выдаёт доступ к VPN</b>\n\n"
    "Это бесплатно и займёт 5 секунд.\n\n"
    "На канале <b>@sansara_vpn</b>:\n"
    "• объявляем о новых серверах и фичах бота,\n"
    "• пишем, если что-то временно не работает,\n"
    "• делимся файн-тюнингом клиентов и лайфхаками.\n\n"
    "Подпишись по кнопке ниже, потом вернись и нажми <i>«Я подписался — проверь»</i>. "
    "Как только подписка видна — сразу пришлю доступ к VPN."
)


def _kb_main(token: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🚀 Импорт в Happ (одним нажатием)",
                                  url=_redirect_url("happ", token))],
            [InlineKeyboardButton(text="🔗 Моя подписка (ссылка)",
                                  callback_data="show_sub")],
            [InlineKeyboardButton(text="📲 Инструкция / приложения",
                                  callback_data="howto"),
             InlineKeyboardButton(text="🛠 Статус", callback_data="status")],
            [InlineKeyboardButton(text="♻️ Перевыпустить токен", callback_data="rotate")],
        ]
    )


def _kb_one_tap(token: str) -> InlineKeyboardMarkup:
    """One-tap import buttons for the most common clients."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🚀 Happ — открыть и подписаться",
                                  url=_redirect_url("happ", token))],
            [InlineKeyboardButton(text="🤍 v2rayNG",
                                  url=_redirect_url("v2rayng", token)),
             InlineKeyboardButton(text="🌊 Streisand",
                                  url=_redirect_url("streisand", token))],
            [InlineKeyboardButton(text="🔒 Hiddify",
                                  url=_redirect_url("hiddify", token))],
            [InlineKeyboardButton(text="« назад", callback_data="back")],
        ]
    )


def _kb_apps() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📱 iOS / iPadOS · Happ", url="https://apps.apple.com/app/happ-proxy-utility/id6504287215")],
            [InlineKeyboardButton(text="🤖 Android · v2rayNG",  url="https://github.com/2dust/v2rayNG/releases/latest")],
            [InlineKeyboardButton(text="🤖 Android · Happ",      url="https://play.google.com/store/apps/details?id=com.happproxy")],
            [InlineKeyboardButton(text="🪟 Windows · NekoBox",   url="https://github.com/MatsuriDayo/nekoray/releases/latest")],
            [InlineKeyboardButton(text="🍎 macOS · V2Box",       url="https://apps.apple.com/app/v2box-v2ray-client/id6446814690")],
            [InlineKeyboardButton(text="« назад", callback_data="back")],
        ]
    )


WELCOME = (
    "🎁 <b>Это бесплатный VPN</b>\n\n"
    "Сотни рабочих серверов по всему миру. Без оплат, без лимитов на трафик и скорость. "
    "Каждый сервер проверяется раз в 5 минут — в подписке только живые.\n\n"
    "<b>Как подключиться за 1 минуту</b>\n\n"
    "<b>1️⃣ Скачай приложение Happ</b> (лучший VPN-клиент для телефона):\n"
    "   • iPhone/iPad: открой App Store → найди <b>Happ</b>\n"
    "   • Android: открой Google Play → найди <b>Happ Proxy</b>\n"
    "   (или нажми «📲 Приложения / Инструкция» ниже — там есть прямые ссылки).\n\n"
    "<b>2️⃣ Нажми внизу «🚀 Импорт в Happ»</b>\n"
    "   Telegram спросит «Открыть в Happ?» — согласись.\n"
    "   Happ сам добавит подписку.\n\n"
    "<b>3️⃣ В Happ нажми большую круглую кнопку подключения</b>\n"
    "   Готово. VPN работает.\n\n"
    "💡 Не работает один сервер — выбери другой в списке. Список обновляется сам раз в час.\n\n"
    "📢 Канал: <b>@sansara_vpn</b> — там объявляем обновления."
)

HOWTO = (
    "<b>📲 Подробная инструкция</b>\n\n"
    "<b>𝐈𝓟𝓱𝓸𝓷𝓮 / 𝐈𝓟𝓪𝒹</b>\n"
    "1️⃣ Открой App Store, найди «<b>Happ</b>» (иконка с буквой H) и установи.\n"
    "2️⃣ Вернись в бот → кнопка «🚀 Импорт в Happ».\n"
    "3️⃣ Выбери «Открыть в программе Happ» → подписка добавится.\n"
    "4️⃣ В Happ нажми большую кнопку подключения. Появится запрос на VPN-профиль — разреши.\n\n"
    "<b>𝐀𝐧𝐝𝐫𝐨𝐢𝐝</b>\n"
    "1️⃣ Скачай Happ из Google Play или v2rayNG (оба бесплатны).\n"
    "2️⃣ Вернись в бот → кнопка «🚀 Импорт в Happ» (или «🤍 v2rayNG»).\n"
    "3️⃣ Приложение откроется и само добавит подписку.\n"
    "4️⃣ Нажми подключение → разреши VPN-профиль → всё работает.\n\n"
    "<b>𝐖𝐢𝐧𝐝𝐨𝐰𝐬 / 𝐦𝐚𝐜𝓞𝐒</b>\n"
    "Скачай NekoBox (Windows) или V2Box (macOS) → в нём «Import from сlipboard» → вставь ссылку-подписку из кнопки «🔗 Моя подписка».\n\n"
    "<b>Вопросы</b>\n"
    "<b>Не работает один из серверов?</b> Нормально — просто выбери другой в списке.\n"
    "<b>Подписка обновляется сама?</b> Да, раз в час Happ подтянет свежий список рабочих серверов.\n"
    "<b>Это безопасно?</b> Протокол VLESS с Reality/TLS шифрует весь трафик, как HTTPS.\n"
    "<b>Платить надо?</b> Нет. Но подписка на канал @sansara_vpn обязательна."
)


# ---------------------------------------------------------------------------
# Bot setup
# ---------------------------------------------------------------------------
async def make_bot() -> tuple[Bot, Dispatcher]:
    if not config.TELEGRAM_TOKEN:
        raise RuntimeError("TELEGRAM_TOKEN is not configured")
    bot = Bot(
        token=config.TELEGRAM_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML, link_preview_is_disabled=True),
    )
    dp = Dispatcher()
    _register_handlers(dp)
    return bot, dp


def _register_handlers(dp: Dispatcher) -> None:  # noqa: PLR0915

    async def _gate_message(m: Message, bot: Bot) -> bool:
        """Return True if the user is allowed past the channel gate.

        If not, send the gate text and return False so the caller can return.
        """
        assert m.from_user is not None
        if await is_channel_member(bot, m.from_user.id):
            return True
        await m.answer(GATE_TEXT, reply_markup=_kb_channel_gate())
        return False

    async def _gate_callback(c: CallbackQuery, bot: Bot) -> bool:
        assert c.from_user is not None and c.message is not None
        if await is_channel_member(bot, c.from_user.id):
            return True
        await c.message.answer(GATE_TEXT, reply_markup=_kb_channel_gate())
        await c.answer("Сначала подпишись на канал")
        return False

    async def _do_link(m: Message, code: str) -> bool:
        """Consume a link-code: merge the Telegram identity into the site
        user that issued the code.  Returns True if the link succeeded.
        """
        assert m.from_user is not None
        target = db.get_user_by_link_code(code)
        if not target:
            await m.answer(
                "🔑 Код не найден или истёк. Открой <a href=\"" + config.PUBLIC_BASE_URL
                + "/me\">личный кабинет</a> и нажми «Получить код привязки» ещё раз.",
            )
            return False
        ok, msg = db.link_telegram_to_user(
            target.id, m.from_user.id,
            username=m.from_user.username,
            full_name=m.from_user.full_name,
        )
        db.clear_link_code(target.id)
        if not ok:
            await m.answer(f"⚠️ {msg}")
            return False
        user = db.get_user_by_id(target.id) or target
        await m.answer(
            f"✅ {msg}.\n\nТеперь Telegram и сайт делят одну подписку.",
            reply_markup=_kb_main(user.sub_token),
        )
        return True

    @dp.message(CommandStart())
    async def start(m: Message, bot: Bot) -> None:
        assert m.from_user is not None
        # Deep-link: ``https://t.me/<bot>?start=link_<CODE>`` arrives as
        # ``/start link_<CODE>`` in m.text.
        payload = ""
        if m.text:
            parts = m.text.split(maxsplit=1)
            if len(parts) == 2:
                payload = parts[1].strip()
        if payload.startswith("link_"):
            code = payload[len("link_"):].upper()
            await _do_link(m, code)
            return
        if not await _gate_message(m, bot):
            return
        user = db.get_or_create_user(
            telegram_id=m.from_user.id,
            username=m.from_user.username,
            full_name=m.from_user.full_name,
            days=config.SUBSCRIPTION_DAYS_DEFAULT,
        )
        await m.answer(WELCOME, reply_markup=_kb_main(user.sub_token))

    @dp.message(Command("link"))
    async def cmd_link(m: Message) -> None:
        """``/link <CODE>`` — attach this Telegram account to a site user."""
        assert m.from_user is not None and m.text is not None
        parts = m.text.split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            await m.answer(
                "Использование: <code>/link &lt;CODE&gt;</code>\n\n"
                "Получи код в личном кабинете на сайте → раздел «Привязать Telegram».",
            )
            return
        code = parts[1].strip().upper()
        await _do_link(m, code)

    @dp.message(Command("sub"))
    async def cmd_sub(m: Message, bot: Bot) -> None:
        assert m.from_user is not None
        if not await _gate_message(m, bot):
            return
        user = db.get_or_create_user(
            telegram_id=m.from_user.id,
            username=m.from_user.username,
            full_name=m.from_user.full_name,
        )
        url = _sub_url(user.sub_token)
        await m.answer(
            f"<b>Твоя ссылка-подписка:</b>\n<code>{url}</code>\n\n"
            "Нажми ниже — клиент откроется и сам добавит подписку. "
            "Или скопируй ссылку выше и вставь в любой клиент вручную.",
            reply_markup=_kb_one_tap(user.sub_token),
        )

    @dp.message(Command("help"))
    async def cmd_help(m: Message) -> None:
        await m.answer(HOWTO, reply_markup=_kb_apps())

    @dp.message(Command("status"))
    async def cmd_status(m: Message) -> None:
        await _send_status(m)

    async def _send_status(m: Message) -> None:
        assert m.from_user is not None
        user = db.get_or_create_user(
            telegram_id=m.from_user.id,
            username=m.from_user.username,
            full_name=m.from_user.full_name,
        )
        s = db.stats()
        exp = (
            time.strftime("%Y-%m-%d", time.localtime(user.expires_at))
            if user.expires_at else "∞"
        )
        await m.answer(
            f"<b>Статус аккаунта</b>\n"
            f"• ID: <code>{user.id}</code>\n"
            f"• Подписка активна до: <b>{exp}</b>\n"
            f"• Серверов в системе: <b>{s['valid']}</b> рабочих / {s['total']} всего\n",
            reply_markup=_kb_main(user.sub_token),
        )

    # -----------------------------------------------------------------
    # Inline-buttons
    # -----------------------------------------------------------------
    @dp.callback_query(F.data == "show_sub")
    async def cb_show_sub(c: CallbackQuery, bot: Bot) -> None:
        assert c.from_user is not None and c.message is not None
        if not await _gate_callback(c, bot):
            return
        user = db.get_or_create_user(
            telegram_id=c.from_user.id,
            username=c.from_user.username,
            full_name=c.from_user.full_name,
        )
        url = _sub_url(user.sub_token)
        await c.message.answer(
            f"<b>Твоя ссылка:</b>\n<code>{url}</code>\n\n"
            f"Срок действия: до "
            f"{time.strftime('%Y-%m-%d', time.localtime(user.expires_at)) if user.expires_at else '∞'}.\n\n"
            "Нажми на клиент ниже — подписка импортируется автоматически.",
            reply_markup=_kb_one_tap(user.sub_token),
        )
        await c.answer()

    @dp.callback_query(F.data == "verify_sub")
    async def cb_verify_sub(c: CallbackQuery, bot: Bot) -> None:
        assert c.from_user is not None and c.message is not None
        # Force a fresh check, not the cached value.
        _invalidate_channel_cache(c.from_user.id)
        if not await is_channel_member(bot, c.from_user.id):
            await c.answer(
                "Подписку не вижу. Подпишись и попробуй снова.",
                show_alert=True,
            )
            return
        user = db.get_or_create_user(
            telegram_id=c.from_user.id,
            username=c.from_user.username,
            full_name=c.from_user.full_name,
            days=config.SUBSCRIPTION_DAYS_DEFAULT,
        )
        try:
            await c.message.edit_text(WELCOME, reply_markup=_kb_main(user.sub_token))
        except TelegramAPIError:
            await c.message.answer(WELCOME, reply_markup=_kb_main(user.sub_token))
        await c.answer("Спасибо! Доступ открыт.")

    @dp.callback_query(F.data == "howto")
    async def cb_howto(c: CallbackQuery) -> None:
        assert c.message is not None
        await c.message.edit_text(HOWTO, reply_markup=_kb_apps())
        await c.answer()

    @dp.callback_query(F.data == "back")
    async def cb_back(c: CallbackQuery, bot: Bot) -> None:
        assert c.from_user is not None and c.message is not None
        if not await _gate_callback(c, bot):
            return
        user = db.get_or_create_user(
            telegram_id=c.from_user.id,
            username=c.from_user.username,
            full_name=c.from_user.full_name,
        )
        await c.message.edit_text(WELCOME, reply_markup=_kb_main(user.sub_token))
        await c.answer()

    @dp.callback_query(F.data == "status")
    async def cb_status(c: CallbackQuery) -> None:
        assert c.message is not None
        await _send_status(c.message if c.message.from_user else c.message)  # type: ignore[arg-type]
        await c.answer()

    @dp.callback_query(F.data == "rotate")
    async def cb_rotate(c: CallbackQuery, bot: Bot) -> None:
        assert c.from_user is not None and c.message is not None
        if not await _gate_callback(c, bot):
            return
        user = db.get_or_create_user(telegram_id=c.from_user.id)
        new_token = db.rotate_token(user.id)
        url = _sub_url(new_token)
        await c.message.answer(
            f"♻️ Токен перевыпущен. Новая ссылка:\n<code>{url}</code>\n\n"
            "Старая ссылка больше не работает — обнови её в приложении.",
            reply_markup=_kb_one_tap(new_token),
        )
        await c.answer("Готово")

    # -----------------------------------------------------------------
    # Admin commands
    # -----------------------------------------------------------------
    @dp.message(Command("stats"))
    async def cmd_stats(m: Message) -> None:
        assert m.from_user is not None
        if not _is_admin(m.from_user.id):
            return
        s = db.stats()
        recent = db.recent_checks(limit=3)
        last = recent[0] if recent else None
        await m.answer(
            "📊 <b>Статистика</b>\n"
            f"• Пользователей: <b>{s['users']}</b> (активных {s['active_users']})\n"
            f"• Серверов: <b>{s['valid']}/{s['total']}</b> валидных\n"
            f"• Последняя проверка: "
            + (
                f"{time.strftime('%H:%M:%S', time.localtime(last['started_at']))}, "
                f"длилась {(last['duration_ms'] or 0)/1000:.1f}s"
                if last else "ещё не запускалась"
            ),
        )

    @dp.message(Command("grant"))
    async def cmd_grant(m: Message) -> None:
        assert m.from_user is not None and m.text is not None
        if not _is_admin(m.from_user.id):
            return
        try:
            _, uid_s, days_s = m.text.split()
            uid, days = int(uid_s), int(days_s)
        except ValueError:
            await m.answer("Использование: <code>/grant &lt;user_id&gt; &lt;days&gt;</code>")
            return
        db.extend_user(uid, days)
        await m.answer(f"OK, продлил user_id={uid} на {days} дней.")

    @dp.message(Command("ban"))
    async def cmd_ban(m: Message) -> None:
        await _toggle(m, active=False)

    @dp.message(Command("unban"))
    async def cmd_unban(m: Message) -> None:
        await _toggle(m, active=True)

    async def _toggle(m: Message, active: bool) -> None:
        assert m.from_user is not None and m.text is not None
        if not _is_admin(m.from_user.id):
            return
        try:
            _, uid_s = m.text.split()
            uid = int(uid_s)
        except ValueError:
            await m.answer("Использование: <code>/ban &lt;user_id&gt;</code> или <code>/unban &lt;user_id&gt;</code>")
            return
        db.set_user_active(uid, active)
        await m.answer(("Разбанил" if active else "Заблокировал") + f" user_id={uid}.")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
async def main() -> None:
    db.conn()  # init schema
    bot, dp = await make_bot()
    log.info("Starting Telegram bot...")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
