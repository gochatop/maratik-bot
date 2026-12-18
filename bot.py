from __future__ import annotations

import asyncio
import logging
import os
import random
import signal
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Final
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import discord
from dotenv import load_dotenv

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
log = logging.getLogger("maratik")

# Статус, который бот ставит голосовому каналу, пока находится в нём.
VOICE_CHANNEL_STATUS: Final = "Свидание"

# Красноярское время — UTC+7 круглый год (перехода на летнее время нет).
# На Windows база часовых поясов берётся из пакета tzdata (см. requirements.txt).
try:
    KRASNOYARSK_TZ: tzinfo = ZoneInfo("Asia/Krasnoyarsk")
except ZoneInfoNotFoundError:
    # Запасной вариант, если tzdata ещё не установлен.
    KRASNOYARSK_TZ = timezone(timedelta(hours=7), name="Krasnoyarsk")

# Вариации сообщений. {date} — дата, {time} — время, {user} — упоминание пользователя.
# Дата и время подставляются по красноярскому времени (UTC+7).
JOIN_MESSAGES: Final[tuple[str, ...]] = (
    "{date}, в {time} {user} позвал меня на свидание — я счастлив, как никогда!",
    "{date}, в {time} {user} пригласил меня на свидание, и моё сердце забилось чаще!",
    "{date}, в {time} {user} позвал меня на романтическое свидание — я на седьмом небе от счастья!",
    "{date}, в {time} {user} пригласил меня на свидание — я лечу на крыльях любви!",
    "{date}, в {time} {user} позвал меня на свидание, и этот момент стал лучшим за весь день!",
)

LEAVE_MESSAGES: Final[tuple[str, ...]] = (
    "{date}, в {time} закончил свидание с {user} — было нежно и романтично!",
    "{date}, в {time} завершил свидание с {user} — это было незабываемо!",
    "{date}, в {time} закончил свидание с {user} — в сердце осталось тепло!",
    "{date}, в {time} попрощался с {user} после чудесного свидания — было очень мило!",
    "{date}, в {time} закончил свидание с {user} — сердечко до сих пор поёт от счастья!",
)

RUSSIAN_MONTHS_GENITIVE: Final[tuple[str, ...]] = (
    "января",
    "февраля",
    "марта",
    "апреля",
    "мая",
    "июня",
    "июля",
    "августа",
    "сентября",
    "октября",
    "ноября",
    "декабря",
)


def format_krasnoyarsk_datetime(moment: datetime | None = None) -> tuple[str, str]:
    """Возвращает дату и время по Красноярску: ('19 декабря 2026 года', '21:20').

    Если moment не передан, берётся текущее время. Naive datetime считается
    красноярским местным временем, aware — пересчитывается в Asia/Krasnoyarsk.
    """
    if moment is None:
        current = datetime.now(KRASNOYARSK_TZ)
    elif moment.tzinfo is None:
        current = moment.replace(tzinfo=KRASNOYARSK_TZ)
    else:
        current = moment.astimezone(KRASNOYARSK_TZ)

    month = RUSSIAN_MONTHS_GENITIVE[current.month - 1]
    date_text = f"{current.day} {month} {current.year} года"
    time_text = current.strftime("%H:%M")
    return date_text, time_text


@dataclass(frozen=True, slots=True)
class Settings:
    token: str
    voice_channel_id: int
    text_channel_id: int
    guild_id: int = 0
    # Пусто = реагировать на любого человека.
    target_user_ids: frozenset[int] = frozenset()


def _parse_int(name: str, default: int = 0) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise SystemExit(f"{name} должен быть числом, получено: {raw!r}") from exc


def _parse_ids(name: str, raw: str) -> frozenset[int]:
    result: set[int] = set()
    for chunk in raw.split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        try:
            user_id = int(chunk)
        except ValueError as exc:
            raise SystemExit(f"Некорректный ID в {name}: {chunk!r}") from exc
        if user_id <= 0:
            raise SystemExit(f"ID в {name} должен быть положительным числом: {chunk!r}")
        result.add(user_id)
    return frozenset(result)


def load_settings() -> Settings:
    token = os.getenv("DISCORD_TOKEN", "").strip()
    guild_id = _parse_int("GUILD_ID")
    voice_channel_id = _parse_int("VOICE_CHANNEL_ID")
    text_channel_id = _parse_int("TEXT_CHANNEL_ID")
    target_user_ids = _parse_ids("TARGET_USER_IDS", os.getenv("TARGET_USER_IDS", ""))

    if not token:
        raise SystemExit(
            "Не задан DISCORD_TOKEN. Скопируйте .env.example в .env и заполните его."
        )
    if guild_id < 0:
        raise SystemExit("GUILD_ID не может быть отрицательным.")
    if voice_channel_id <= 0:
        raise SystemExit("Не задан VOICE_CHANNEL_ID.")
    if text_channel_id <= 0:
        raise SystemExit("Не задан TEXT_CHANNEL_ID.")

    return Settings(
        token=token,
        guild_id=guild_id,
        voice_channel_id=voice_channel_id,
        text_channel_id=text_channel_id,
        target_user_ids=target_user_ids,
    )


class MaratikBot(discord.Client):
    """Заходит в голосовой канал за компанию и «идёт на свидание» с участниками."""

    def __init__(self, settings: Settings) -> None:
        intents = discord.Intents.none()
        intents.guilds = True
        intents.voice_states = True
        intents.members = True
        super().__init__(intents=intents)
        self.settings = settings
        self._locks: dict[int, asyncio.Lock] = {}
        self._shutting_down = False

    async def setup_hook(self) -> None:
        self._install_signal_handlers()

    def _install_signal_handlers(self) -> None:
        """Корректно завершает работу по SIGINT/SIGTERM (нужно для хостинга/GitHub Actions)."""
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(
                    sig, lambda: asyncio.create_task(self._graceful_shutdown())
                )
            except (NotImplementedError, RuntimeError):
                # На Windows add_signal_handler не поддерживается — там работает обычный Ctrl+C.
                pass

    async def _graceful_shutdown(self) -> None:
        if self._shutting_down:
            return
        self._shutting_down = True
        log.info("Останавливаюсь: сбрасываю статус и выхожу из голосового канала")
        for guild in list(self.guilds):
            await self._leave_on_shutdown(guild)
        await self.close()

    async def _leave_on_shutdown(self, guild: discord.Guild) -> None:
        channel = self._get_voice_channel(guild)
        if channel is None:
            return
        voice_client = guild.voice_client
        if voice_client is None or not voice_client.is_connected():
            return
        if voice_client.channel is None or voice_client.channel.id != channel.id:
            return
        async with self._lock(guild.id):
            await self._set_voice_channel_status(channel, None)
            try:
                await voice_client.disconnect(force=False)
            except (asyncio.TimeoutError, discord.DiscordException) as exc:
                log.warning(
                    "Не удалось отключиться при остановке от канала «%s»: %s",
                    channel.name,
                    exc,
                )

    def _lock(self, guild_id: int) -> asyncio.Lock:
        return self._locks.setdefault(guild_id, asyncio.Lock())

    def _is_target(self, member: discord.Member) -> bool:
        if member.bot:
            return False
        if self.user is not None and member.id == self.user.id:
            return False
        targets = self.settings.target_user_ids
        return not targets or member.id in targets

    def _has_targets_in(self, channel: discord.VoiceChannel) -> bool:
        return any(self._is_target(member) for member in channel.members)

    def _get_voice_channel(self, guild: discord.Guild) -> discord.VoiceChannel | None:
        channel = guild.get_channel(self.settings.voice_channel_id)
        if isinstance(channel, discord.VoiceChannel):
            return channel
        log.error(
            "Голосовой канал %s не найден на сервере «%s»",
            self.settings.voice_channel_id,
            guild.name,
        )
        return None

    def _get_text_channel(self, guild: discord.Guild) -> discord.TextChannel | None:
        channel = guild.get_channel(self.settings.text_channel_id)
        if isinstance(channel, discord.TextChannel):
            return channel
        log.error(
            "Текстовый канал %s не найден на сервере «%s»",
            self.settings.text_channel_id,
            guild.name,
        )
        return None

    async def on_ready(self) -> None:
        assert self.user is not None
        log.info("Маратик запущен как %s (id=%s)", self.user, self.user.id)
        if self.settings.guild_id:
            guild = self.get_guild(self.settings.guild_id)
            if guild is None:
                log.error(
                    "Сервер GUILD_ID=%s не найден. Бот приглашён на этот сервер?",
                    self.settings.guild_id,
                )
                return
            guilds = [guild]
        else:
            guilds = list(self.guilds)

        for guild in guilds:
            await self._sync(guild)

    async def _sync(self, guild: discord.Guild) -> None:
        """Приводит голосовое состояние бота в соответствие с участниками канала."""
        channel = self._get_voice_channel(guild)
        if channel is None:
            return
        if self._has_targets_in(channel):
            # При запуске/переподключении подключаемся молча, без сообщения в чат.
            await self._join(guild, channel, joined_member=None)
        else:
            await self._leave_if_empty(guild, channel, left_member=None)

    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        if not self._is_target(member):
            return
        if self.settings.guild_id and member.guild.id != self.settings.guild_id:
            return

        before_id = before.channel.id if before.channel else None
        after_id = after.channel.id if after.channel else None
        if before_id == after_id:
            return  # изменился только mute/deaf/стрим, канал не сменился

        guild = member.guild
        channel = self._get_voice_channel(guild)
        if channel is None:
            return

        if after_id == self.settings.voice_channel_id:
            await self._join(guild, channel, joined_member=member)
        elif before_id == self.settings.voice_channel_id:
            await self._leave_if_empty(guild, channel, left_member=member)

    async def _join(
        self,
        guild: discord.Guild,
        channel: discord.VoiceChannel,
        joined_member: discord.Member | None,
    ) -> None:
        async with self._lock(guild.id):
            if not self._has_targets_in(channel):
                return

            voice_client = guild.voice_client
            if voice_client is not None and voice_client.is_connected():
                if (
                    voice_client.channel is not None
                    and voice_client.channel.id == channel.id
                ):
                    return  # бот уже в нужном канале
                try:
                    await voice_client.move_to(channel)
                except (asyncio.TimeoutError, discord.DiscordException) as exc:
                    log.warning(
                        "Не удалось переместиться в канал «%s»: %s", channel.name, exc
                    )
                    return
                log.info("Переместился в канал «%s»", channel.name)
            else:
                if voice_client is not None:
                    # Освобождаем зависший голосовой клиент, иначе connect() выдаст ошибку.
                    try:
                        await voice_client.disconnect(force=True)
                    except (asyncio.TimeoutError, discord.DiscordException) as exc:
                        log.debug(
                            "Не удалось очистить старое голосовое подключение: %s", exc
                        )
                try:
                    await channel.connect(self_deaf=True, self_mute=True)
                except (asyncio.TimeoutError, discord.DiscordException) as exc:
                    log.warning(
                        "Не удалось подключиться к каналу «%s»: %s", channel.name, exc
                    )
                    return
                log.info("Подключился к каналу «%s»", channel.name)

            await self._set_voice_channel_status(channel, VOICE_CHANNEL_STATUS)
            if joined_member is not None:
                await self._send_date_message(guild, JOIN_MESSAGES, joined_member)

    async def _set_voice_channel_status(
        self, channel: discord.VoiceChannel, status: str | None
    ) -> None:
        """Ставит или сбрасывает статус голосового канала (нужно право SET_VOICE_CHANNEL_STATUS)."""
        try:
            await channel.edit(status=status)
        except (asyncio.TimeoutError, discord.DiscordException) as exc:
            action = "установить" if status else "сбросить"
            log.warning(
                "Не удалось %s статус канала «%s» (нужно право «Set Voice Channel Status»): %s",
                action,
                channel.name,
                exc,
            )
            return

        if status:
            log.info("Установлен статус канала «%s»: %s", channel.name, status)
        else:
            log.info("Статус канала «%s» сброшен", channel.name)

    async def _leave_if_empty(
        self,
        guild: discord.Guild,
        channel: discord.VoiceChannel,
        left_member: discord.Member | None,
    ) -> None:
        async with self._lock(guild.id):
            if self._has_targets_in(channel):
                return

            voice_client = guild.voice_client
            if voice_client is None or not voice_client.is_connected():
                return
            if voice_client.channel is None or voice_client.channel.id != channel.id:
                return

            # Сбрасываем статус до отключения: пока бот в канале, хватает права
            # SET_VOICE_CHANNEL_STATUS, а после выхода понадобилось бы ещё и Manage Channels.
            await self._set_voice_channel_status(channel, None)

            try:
                await voice_client.disconnect(force=False)
            except (asyncio.TimeoutError, discord.DiscordException) as exc:
                log.warning(
                    "Не удалось отключиться от канала «%s»: %s", channel.name, exc
                )
                return

            log.info("Покинул канал «%s»: участников не осталось", channel.name)
            if left_member is not None:
                await self._send_date_message(guild, LEAVE_MESSAGES, left_member)

    async def _send_date_message(
        self,
        guild: discord.Guild,
        templates: Sequence[str],
        member: discord.Member,
    ) -> None:
        channel = self._get_text_channel(guild)
        if channel is None:
            return

        date_text, time_text = format_krasnoyarsk_datetime()
        text = random.choice(templates).format(
            date=date_text, time=time_text, user=member.mention
        )
        try:
            await channel.send(text)
        except discord.DiscordException as exc:
            log.warning(
                "Не удалось отправить сообщение в канал «%s»: %s", channel.name, exc
            )


def main() -> None:
    load_dotenv()
    settings = load_settings()
    bot = MaratikBot(settings)
    bot.run(settings.token, log_handler=None)


if __name__ == "__main__":
    main()
