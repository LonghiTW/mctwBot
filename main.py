"""MCTW Bot entry point with multi-profile token support."""
import asyncio
import sys
from datetime import datetime, timezone

import discord
from discord.ext import commands

from app.bot_profiles import BotProfile, load_bot_profiles, validate_bot_profiles
from app.config_validator import validate_config
from app.config_sync import load_config
from app.relay_config_editor import prune_config_backups
from app.guild_config import guild_configs
from database import DatabaseManager
from utils.log_manager import LogManager
from utils.admin_notifier import notify_admins
from cogs.relay.queue import relay_queue

log = LogManager

FEATURE_EXTENSIONS = {
    "relay": (
        "cogs.relay.relay_cog",
        "cogs.relay.guild_tracker",
        # Relay management commands — depend on relay tables, only load with relay
        "cogs.bot_admin.bot_reload",
        "cogs.bot_admin.announce_control",
        "cogs.bot_admin.relay_admin_commands",
        "cogs.guild_admin.relaylist",
    ),
    "commands": ("cogs.commands.ping", "cogs.commands.privacy"),
    # Generic guild-admin JSON message control — independent of relay
    "admin": ("cogs.guild_admin.message_control",),
}

CONFIGURED_FEATURE_EXTENSIONS = {
    "keywords": {
        "hello": "cogs.keywords.hello",
        "birthday": "cogs.keywords.birthday",
    },
    "scheduler": {
        "friday_night": "cogs.scheduler.friday_night",
        "sunday_night": "cogs.scheduler.sunday_night",
    },
    "moderation": {
        "showcase": "cogs.moderation.showcase_guard",
    },
}


def create_intents(profile: BotProfile, config: dict | None = None) -> discord.Intents:
    features = profile.features
    relay_enabled = features.get("relay", False)
    intents = discord.Intents(
        guilds=True,
        guild_messages=True,
        dm_messages=True,
        moderation=relay_enabled,
        emojis_and_stickers=relay_enabled,
        guild_reactions=relay_enabled,
    )
    moderation = (config or {}).get("moderation", {})
    showcase = moderation.get("showcase", {}) if isinstance(moderation, dict) else {}
    moderation_reads_content = bool(showcase.get("enabled", False)) if isinstance(showcase, dict) else False
    intents.message_content = any(
        features.get(feature, False)
        for feature in ("relay", "keywords", "commands", "admin")
    ) or (features.get("moderation", False) and moderation_reads_content)
    return intents


def create_bot(profile: BotProfile, config: dict | None = None) -> commands.Bot:
    bot = commands.Bot(
        command_prefix=profile.command_prefix,
        intents=create_intents(profile, config),
        help_command=None,
    )
    bot.profile = profile
    bot._mctw_ready = False
    register_events(bot, profile)
    return bot


def register_events(bot: commands.Bot, profile: BotProfile) -> None:
    @bot.event
    async def on_ready():
        guild_configs.ensure_all(bot.guilds)
        await sync_app_commands(bot, profile)
        bot._mctw_ready = True
        log.info("MAIN", f"[{profile.id}] Bot logged in as {bot.user} (ID: {bot.user.id})")

    @bot.event
    async def on_error(event: str, *args, **kwargs):
        import traceback
        tb = traceback.format_exc()
        log.error("EVENT-ERROR", f"[{profile.id}] Unhandled error in {event}: {tb}")
        try:
            await notify_admins(bot, "⚠️ 未預期錯誤", f"**Bot：** `{profile.id}`\n**事件：** `{event}`\n```{tb[:1500]}```")
        except Exception:
            pass


async def sync_app_commands(bot: commands.Bot, profile: BotProfile) -> None:
    if getattr(bot, "_mctw_app_commands_synced", False):
        return
    bot._mctw_app_commands_synced = True

    config = load_config()
    guild_ids = config.get("slash_commands", {}).get("guild_ids", [])
    try:
        if guild_ids:
            for guild_id in guild_ids:
                guild = discord.Object(id=int(guild_id))
                bot.tree.copy_global_to(guild=guild)
                synced = await bot.tree.sync(guild=guild)
                log.info("SLASH", f"[{profile.id}] Synced {len(synced)} command(s) to guild {guild_id}")
            return

        synced = await bot.tree.sync()
        log.info("SLASH", f"[{profile.id}] Synced {len(synced)} global command(s)")
    except Exception as exc:
        log.warn("SLASH", f"[{profile.id}] App command sync failed: {exc}")


async def retention_maintenance() -> None:
    while True:
        now = int(datetime.now(timezone.utc).timestamp())
        try:
            LogManager.prune_old_logs(now)
            removed_backups = prune_config_backups(now=now)
            if removed_backups:
                log.info("DATA-PRUNE", f"Removed {removed_backups} expired config backup(s).")
        except Exception as exc:
            log.error("RETENTION", f"File retention maintenance failed: {exc}")
        await asyncio.sleep(60 * 60)


async def load_extensions(bot: commands.Bot, profile: BotProfile, config: dict) -> None:
    features = profile.features

    for feature, extensions in FEATURE_EXTENSIONS.items():
        if features.get(feature, False):
            for extension in extensions:
                await bot.load_extension(extension)
            log.info("MAIN", f"[{profile.id}] Loaded {feature}")

    for feature, extensions in CONFIGURED_FEATURE_EXTENSIONS.items():
        if not features.get(feature, False):
            continue
        feature_config = config.get(feature, {})
        for name, extension in extensions.items():
            if feature_config.get(name, {}).get("enabled", True):
                await bot.load_extension(extension)
        log.info("MAIN", f"[{profile.id}] Loaded {feature}")


async def notify_profile_failure(
    bots: list[commands.Bot],
    failed_bot: commands.Bot,
    exc: BaseException,
    stopped: list[tuple[str, BaseException]],
) -> None:
    """Report a stopped profile through a bot that is still running.

    Other profiles may still be logging in when this runs, so wait briefly for
    one to become ready instead of dropping the notification.
    """
    profile = failed_bot.profile
    detail = str(exc) or type(exc).__name__
    message = (
        f"**Bot：** `{profile.id}`\n"
        f"**原因：**\n```{detail[:1500]}```\n"
        "此 Bot 已暫停運作，其他 Bot 不受影響。修正後請重新啟動服務。"
    )
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 30
    while True:
        for bot in bots:
            if bot is failed_bot or bot.is_closed():
                continue
            if not getattr(bot, "_mctw_ready", False):
                continue
            try:
                await notify_admins(bot, "⚠️ BOT 已停止運作", message)
            except Exception as notify_exc:
                log.warn("MAIN", f"[{profile.id}] Admin notification failed: {notify_exc}")
            return
        if len(stopped) >= len(bots) or loop.time() >= deadline:
            break
        await asyncio.sleep(1)
    log.warn("MAIN", f"[{profile.id}] No running bot available to notify admins.")


async def run_bot(
    bot: commands.Bot,
    bots: list[commands.Bot],
    config: dict,
    stopped: list[tuple[str, BaseException]],
) -> None:
    """Run one profile in isolation so its failure never stops the others."""
    profile = bot.profile
    try:
        if not profile.token:
            raise RuntimeError(f"Missing token: {profile.token_env}. Copy .env.example to .env.")
        await load_extensions(bot, profile, config)
        await bot.start(profile.token)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        stopped.append((profile.id, exc))
        log.error("MAIN", f"[{profile.id}] Bot stopped: {exc}")
        try:
            await notify_profile_failure(bots, bot, exc, stopped)
        except asyncio.CancelledError:
            raise
        except Exception as notify_exc:
            log.warn("MAIN", f"[{profile.id}] Admin notification failed: {notify_exc}")
    finally:
        try:
            await bot.close()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warn("MAIN", f"[{profile.id}] Failed to close cleanly: {exc}")


async def run_bots(
    bots: list[commands.Bot],
    config: dict,
    stopped: list[tuple[str, BaseException]],
) -> None:
    """Supervise every profile; returns once all of them have stopped."""
    await asyncio.gather(*(run_bot(bot, bots, config, stopped) for bot in bots))


async def main():
    config = load_config()
    validate_config(config)
    profiles = load_bot_profiles(config)
    validate_bot_profiles(profiles)

    db = DatabaseManager()
    log.info("MAIN", "Database ready")

    bots = [create_bot(profile, config) for profile in profiles]

    maintenance_task = asyncio.create_task(retention_maintenance())
    await relay_queue.start()
    log.info("MAIN", "Relay queue started.")

    async def shutdown():
        log.info("MAIN", "Shutting down...")
        maintenance_task.cancel()
        await asyncio.gather(maintenance_task, return_exceptions=True)
        await relay_queue.stop()
        db.close()
        await asyncio.gather(*(bot.close() for bot in bots), return_exceptions=True)
        LogManager.shutdown()

    stopped: list[tuple[str, BaseException]] = []
    try:
        await run_bots(bots, config, stopped)
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    except Exception as exc:
        log.error("MAIN", f"Fatal: {exc}")
        await asyncio.gather(
            *(notify_admins(bot, "🔥 機器人崩潰", f"```{exc}```") for bot in bots),
            return_exceptions=True,
        )
        await shutdown()
        sys.exit(1)

    if stopped:
        failed = ", ".join(profile_id for profile_id, _ in stopped)
        log.error("MAIN", f"All bot profiles stopped (failed: {failed}).")
    await shutdown()
    if stopped:
        sys.exit(1)