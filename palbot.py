from socket import AF_INET
from aiohttp import ClientSession, ClientTimeout, TCPConnector

import discord
from discord.ext import commands
import config.config as config

from pathlib import Path

import datetime
import sys
import logging
import aiosqlite


FORMAT = "[%(asctime)s] %(levelname)s [%(name)s.%(funcName)s:%(lineno)d] %(message)s"
logging.basicConfig(filename='logfiles/debug.log',level=logging.INFO, format=FORMAT)

intents = discord.Intents.all()
intents.members = True
intents.message_content = True

class PalBot(commands.Bot):

    def __init__(self):
        help = commands.DefaultHelpCommand(dm_help=None)
        help.verify_checks = False
        super().__init__(command_prefix=["!"],
                description="https://github.com/iamsix/palbot/ by six",
                case_insensitive=True,
                help_command=help,
                intents=intents)
        
        self.logger = logging.getLogger("palbot")
        self.moddir = "modules"
        # self.config = __import__('config.config')
        self.config = config
        self.utils = __import__('utils')
        # for the custom commands so I don't need to reopen the db each time
        self.cc_conn = None
        print(self.intents)
        print(self.intents.members)
        # This contains a tuple indexed by user-message-id where:
        #  [0] = the bot's response Message obj
        #  [1] = Paginator (None if not paginating)
        self.recent_posts = self.utils.LimitedSizeDict(maxlen=10)
        # module stem -> {"count": int, "last_error": str, "at": str}.
        # Failures are recorded by setup_hook and the owner load/reload
        # commands so !health can surface modules that never loaded, or
        # keep failing to reload, without digging through stderr.
        self.module_errors = {}
        



    def note_module_failure(self, module: str, exc: BaseException) -> None:
        """Record a module load/reload failure so !health can surface it."""
        entry = self.module_errors.get(module) or {
            "count": 0, "last_error": "", "at": ""}
        entry["count"] += 1
        entry["last_error"] = f"{type(exc).__name__}: {exc}"
        entry["at"] = datetime.datetime.now(
            datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        self.module_errors[module] = entry

    def note_module_success(self, module: str) -> None:
        """Clear the failure record for a module that loaded cleanly."""
        self.module_errors.pop(module, None)

    async def setup_hook(self):
        try:
          connector = TCPConnector(family=AF_INET, limit_per_host=10)
          timeout = ClientTimeout(total=5)
          self.session = ClientSession(
                timeout=timeout,
                connector=connector,
                max_line_size=8190 * 2,
                max_field_size=8190 * 2,
                )
        except Exception as e:
            self.logger.exception("Failed to set up the aiohttp session")
        for module in Path(self.moddir).glob('*.py'):
            try:
                await self.load_extension("{}.{}".format(self.moddir,module.stem))
            except Exception as e:
                self.note_module_failure(module.stem, e)
                self.logger.exception(f"Failed to load cog {module}")
        if 'Chat' in self.cogs:
            self.cc_conn = await aiosqlite.connect("data/customcommands.sqlite")

    async def on_command_error(self, ctx, error):
        if isinstance(error, commands.CommandNotFound) and self.cc_conn:
            # shouldn't happen too often.. I think checking the sqlite is better than
            # storing the entire command list in memory, even though it's likely small
            async with self.cc_conn.execute(
                "SELECT cmd FROM commands WHERE cmd = (?)", 
                [ctx.invoked_with.lower()]) as c:

                result = await c.fetchone()
                if result:
                    return
            self.logger.info(error, exc_info=error)

        if hasattr(ctx.command, 'on_error'):
            return
        cog = ctx.cog
        if cog:
            if commands.Cog._get_overridden_method(cog.cog_command_error) is not None:
                return

        self.logger.error(
            "Ignoring exception in command {}:".format(ctx.command),
            exc_info=error)
        # Event-driven error triage (#292): fire-and-forget so the command
        # error path never blocks on the LLM triage call. spawn() holds the
        # task reference so asyncio can't GC it mid-flight. CommandNotFound
        # is a benign miss, not a crash, so it isn't triaged.
        import traceback as _traceback
        from modules import error_triage as _error_triage
        if not isinstance(error, commands.CommandNotFound):
            _error_triage.spawn(
                self, "".join(_traceback.format_exception(error)))


    async def on_ready(self):
#        await self.async_init()
        if not hasattr(self, 'uptime'):
            self.uptime = datetime.datetime.now(datetime.timezone.utc)
        print(f'Ready: {self.user} (ID: {self.user.id})')

    async def on_message(self, message):
        ctx = await self.get_context(message, cls=self.utils.MoreContext)
        # ctx.session = self.session
        await self.invoke(ctx)
    
    async def on_message_delete(self, message):
        if message.id in self.recent_posts:
            bot_msg, pg = self.recent_posts[message.id]
            del(pg)
            await bot_msg.delete()
            self.recent_posts.pop(message.id)
                
    async def on_message_edit(self, before, after):
        # Discord fires MESSAGE_UPDATE when link-preview embeds resolve on an
        # already-sent message. The content is unchanged, so there is nothing
        # to re-run (a URL inside a !command message would otherwise invoke
        # the command again for every preview event) and nothing to re-track.
        if before.content == after.content:
            return

        # Check if this was a tracked message (bot already responded)
        if before.id in self.recent_posts:
            bot_msg, pg = self.recent_posts[before.id]
            if pg:
                pg.stop()
            ctx = await self.get_context(after, cls=self.utils.MoreContext)
            ctx.override_send_for_edit = (after, bot_msg)
            await self.invoke(ctx)
            return
        
        # If not tracked, treat edited message as a new command
        # (handles case where user corrects a typo in command)
        if after.content.startswith(tuple(self.command_prefix)):
            ctx = await self.get_context(after, cls=self.utils.MoreContext)
            await self.invoke(ctx)
            
    def run(self):
        super().run(config.token, reconnect=True)

    async def close(self):
        await super().close()
        sys.exit()


bot = PalBot()
bot.run()
