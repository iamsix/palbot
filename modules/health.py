"""!health: deterministic bot self-diagnostic.

No LLM involved — pure runtime facts, so it answers instantly and costs
nothing: uptime, gateway latency, module load status (including modules
that failed to load or keep failing to reload), the custom-commands
database connection, and a one-line summary of recent errors from the
debug log tail.
"""

import os
import time
from datetime import datetime, timezone
from pathlib import Path

from discord.ext import commands

from modules import copilot


def _health_lines(bot) -> list[str]:
    # Read through the copilot module so the log summary follows
    # copilot.BOT_LOG_PATH wherever it is pointed.
    log_path = copilot.BOT_LOG_PATH
    lines = ["**palbot health**"]

    uptime = getattr(bot, "uptime", None)
    if uptime:
        delta = datetime.now(timezone.utc) - uptime
        total = int(delta.total_seconds())
        lines.append(f"uptime: {total // 3600}h {(total % 3600) // 60}m "
                     f"(since {uptime.strftime('%Y-%m-%d %H:%M UTC')})")
    else:
        lines.append("uptime: not recorded (on_ready has not fired?)")

    lines.append(f"gateway latency: {bot.latency * 1000:.0f} ms")

    on_disk = len(list(Path(bot.moddir).glob("*.py")))
    failures = getattr(bot, "module_errors", {})
    if failures:
        lines.append(f"modules: {on_disk} on disk, {len(bot.cogs)} cogs loaded, "
                     f"{len(failures)} with load errors:")
        for name in sorted(failures):
            info = failures[name]
            lines.append(f"  - {name}: failed {info['count']}x, "
                         f"last {info['at']} — {info['last_error'][:160]}")
    else:
        lines.append(f"modules: {on_disk} on disk, {len(bot.cogs)} cogs loaded, "
                     "no load errors")

    lines.append(f"customcommands db: "
                 f"{'connected' if getattr(bot, 'cc_conn', None) else 'not connected'}")

    if os.path.exists(log_path):
        size = os.path.getsize(log_path)
        age = time.time() - os.path.getmtime(log_path)
        summary, n_errors = copilot._group_recent_errors(max_groups=3)
        errors = (f"{n_errors} recent: "
                  + ", ".join(f"{key} x{count}" for key, count, _ts, _d
                              in summary)) if n_errors else "none in tail"
        lines.append(f"debug.log: {size / 1024:.0f} KiB, last written "
                     f"{age / 60:.0f}m ago, errors: {errors}")
    else:
        lines.append(f"debug.log: missing at {log_path}")
    return lines


class HealthCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @commands.command(name="health")
    async def health(self, ctx):
        """Deterministic self-diagnostic: uptime, latency, module load
        status, database connection, and recent error summary."""
        await ctx.send("\n".join(_health_lines(self.bot)))


async def setup(bot):
    await bot.add_cog(HealthCog(bot))