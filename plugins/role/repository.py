"""plugins/role/repository.py — Mongo storage for bot-managed color roles."""
from __future__ import annotations

from dataclasses import dataclass

from pymongo.asynchronous.collection import AsyncCollection


@dataclass(slots=True)
class ColorRoleRepository:
    collection: AsyncCollection

    async def get_by_color(self, guild_id: int, color: int) -> int | None:
        doc = await self.collection.find_one({"guild_id": guild_id, "color": color}, {"role_id": 1})
        if doc is None:
            return None
        return int(doc["role_id"])

    async def upsert(self, guild_id: int, color: int, role_id: int) -> None:
        await self.collection.update_one(
            {"guild_id": guild_id, "color": color},
            {"$set": {"role_id": role_id}},
            upsert=True,
        )

    async def delete_by_role(self, guild_id: int, role_id: int) -> None:
        await self.collection.delete_one({"guild_id": guild_id, "role_id": role_id})

    async def list_by_guild(self, guild_id: int) -> list[tuple[int, int]]:
        cursor = self.collection.find({"guild_id": guild_id}, {"color": 1, "role_id": 1})
        return [(int(doc["color"]), int(doc["role_id"])) async for doc in cursor]
