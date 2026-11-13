from pydantic import BaseModel, Field, ConfigDict
from datetime import datetime, timedelta, timezone
from typing import Callable, Dict, List, Optional, Any, cast
import uuid
from casino.coinflip import Coinflip
from casino.jackpot import Jackpot
from casino.models import CasinoGame, CasinoGameAlias, DegenerateGambler
from casino.util import get_log_source
from casino.views import CasinoLobbyView
import db
from models import SerializableMessage
from util import create_embed
import time
from apscheduler.schedulers.asyncio import AsyncIOScheduler
import discord

from casino.crash import Crash

GAME_MAP: Dict[CasinoGameAlias, type[CasinoGame]] = {
    "crash": Crash,
    "coinflip": Coinflip,
    "jackpot": Jackpot,
}


class CasinoLobby(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    uuid: uuid.UUID
    name: str
    created_at: int
    start_time: int
    game_alias: CasinoGameAlias
    game_kwargs: Dict[str, Any] = Field(default_factory=dict)
    game: Optional[CasinoGame] = Field(exclude=True, default=None)
    message: Optional[SerializableMessage] = None
    members: List[DegenerateGambler] = Field(default_factory=list)
    started: bool = False
    max_size: Optional[int] = None
    finished: bool = False

    @property
    def size(self) -> int:
        return len(self.members)

    def generate_embed(self):
        content = f"{self.game.description}\n\nStarts: <t:{self.start_time}:R>\n"
        for member in sorted(self.members, key=lambda m: m.bet_amount, reverse=True):
            content += f"- {self.game.player_descriptor(member, self.members)}\n"

        embed_contents = {
            "message": content,
            "title": self.game.name,
            **self.game.embed_details,
        }

        return create_embed(**embed_contents)


class CasinoPitboss:
    def __init__(self):
        self.lobbies: List[CasinoLobby] = []
        self.scheduler = AsyncIOScheduler(timezone="UTC")
        self.scheduler.start()

    async def _start(self, casino_lobby: CasinoLobby):
        casino_lobby.started = True

        try:
            if not casino_lobby.message.discord_message:
                raise ValueError("Casino lobby discord message is None")
            await casino_lobby.game.start(casino_lobby.members)
        except Exception:
            if not casino_lobby.finished:
                excluded_ids = set()
                # We should not refund players who have already cashed out in a crash game, as they have already received their winnings
                if isinstance(casino_lobby.game, Crash):
                    crash = cast(Crash, casino_lobby.game)
                    excluded_ids = {
                        member.user_id for member in crash.game_state.cash_outs
                    }
                # Refund all bets if the game fails
                for member in casino_lobby.members:
                    if member.user_id in excluded_ids:
                        continue

                    user_data = await db.get_user(member.user_id)
                    ssc = user_data["sail_credit"]
                    await db.change_and_log_sail_credit(
                        member.user_id,
                        -1,
                        -1,
                        -1,
                        ssc,
                        ssc + member.bet_amount,
                        source=get_log_source(
                            casino_lobby.game.canonical_name, "CREDIT"
                        ),
                    )
                await self.finish_lobby(casino_lobby)
                await casino_lobby.message.discord_message.channel.send(
                    embed=create_embed(
                        f"An error occurred during the last **{casino_lobby.game.name}** lobby.\nAll bets have been refunded.",
                        color=discord.Colour.red(),
                    ),
                    view=None,
                )
            raise

    async def start_lobby(
        self,
        game: CasinoGameAlias,
        interaction: discord.Interaction,
        on_lobby_create: Optional[Callable] = None,
        **kwargs,
    ):

        game_class = GAME_MAP[game]

        for lobby in self.lobbies:
            if isinstance(lobby.game, game_class) and not isinstance(
                lobby.game, Coinflip
            ):
                await interaction.response.send_message(
                    embed=create_embed(f"There is already a {game} game active!"),
                    ephemeral=True,
                )
                return

        initialized_game = game_class(**kwargs)
        now = int(time.time())
        start_time = now + initialized_game.lobby_time
        lobby = CasinoLobby(
            uuid=uuid.uuid4(),
            name=initialized_game.name,
            game=initialized_game,
            game_alias=game,
            game_kwargs=kwargs,
            created_at=now,
            start_time=start_time,
            max_size=initialized_game.max_size,
        )

        await interaction.response.send_message(
            embed=lobby.generate_embed(), view=CasinoLobbyView(lobby)
        )
        message = await interaction.original_response()
        lobby.message = SerializableMessage.from_message(message)
        initialized_game.message = lobby.message

        if on_lobby_create:
            on_lobby_create(lobby)

        initialized_game.finish_callback = lambda: self.finish_lobby(lobby)

        self.lobbies.append(lobby)
        run_date = datetime.now(tz=timezone.utc) + timedelta(
            seconds=lobby.game.lobby_time
        )

        self.scheduler.add_job(
            self._start,
            "date",
            args=[lobby],
            run_date=run_date,
            id=str(lobby.uuid),
            misfire_grace_time=None,
        )

    async def finish_lobby(self, lobby: CasinoLobby):
        if lobby.finished:
            return

        if lobby in self.lobbies:
            self.lobbies.remove(lobby)

        lobby.finished = True

        end_time = int(time.time())
        await db.create_casino_lobby_log(
            str(lobby.uuid),
            lobby.start_time,
            end_time,
            lobby.game.get_metadata(),
            lobby.game.canonical_name,
        )

    async def restore_from_state(
        self, lobbies: List[CasinoLobby], client: discord.Client
    ) -> None:
        print("Restoring lobbies from saved state...")
        lobbies_restored = 0
        for lobby in lobbies:
            if lobby.started or lobby.finished:
                continue

            # Re-hydrate from discord
            hydrated_message = await SerializableMessage.initialize_from_state(
                lobby.message, client
            )
            if not hydrated_message:
                continue

            lobby.message = hydrated_message

            # Re-create game instance
            lobby.game = GAME_MAP[lobby.game_alias](**lobby.game_kwargs)
            lobby.game.finish_callback = lambda: self.finish_lobby(lobby)
            lobby.game.message = lobby.message

            self.lobbies.append(lobby)

            # Re-instantiate views
            await lobby.message.discord_message.edit(
                embed=lobby.generate_embed(), view=CasinoLobbyView(lobby)
            )

            # Re-schedule start job
            run_date = datetime.fromtimestamp(lobby.start_time, tz=timezone.utc)
            if run_date < datetime.now(tz=timezone.utc):
                run_date = datetime.now(tz=timezone.utc) + timedelta(seconds=1)

            self.scheduler.add_job(
                self._start,
                "date",
                args=[lobby],
                run_date=run_date,
                id=str(lobby.uuid),
                misfire_grace_time=None,
            )

            lobbies_restored += 1

        print(f"Restored {lobbies_restored} lobbies from saved state.")
