"""
YadaCoin Open Source License (YOSL) v1.1

Copyright (c) 2017-2025 Matthew Vogel, Reynold Vogel, Inc.

This software is licensed under YOSL v1.1 – for personal and research use only.
NO commercial use, NO blockchain forks, and NO branding use without permission.

For commercial license inquiries, contact: info@yadacoin.io

Full license terms: see LICENSE.txt in this repository.
"""

import unittest
from unittest.mock import AsyncMock, MagicMock, call, patch

from tests.unittests.test_setup import AsyncTestCase

try:
    from plugins.yadacoinpool.handlers import (
        POOL_KEL_BLOCKS_COLLECTION,
        _pool_inception_public_key_hash,
        get_pool_kel_blocks,
        get_pool_kel_public_keys,
    )
except ImportError:
    raise unittest.SkipTest("yadacoinpool plugin is not installed")


def _make_config(block_hash="abc", block_height=100, inception_pkh="1InceptionAddr"):
    cfg = MagicMock()
    cfg.app_log = MagicMock()
    cfg.inception = MagicMock()
    cfg.inception.public_key_hash = inception_pkh
    cfg.inception.public_key = "02deadbeef"

    collection = MagicMock()
    collection.find_one = AsyncMock(return_value=None)
    collection.delete_many = AsyncMock()
    collection.insert_one = AsyncMock()
    site_db = MagicMock()
    site_db.__getitem__.return_value = collection
    cfg.mongo.async_site_db = site_db

    # Default empty aggregates
    agg_cursor = MagicMock()
    agg_cursor.to_list = AsyncMock(return_value=[])
    async_db = MagicMock()
    async_db.blocks.aggregate.return_value = agg_cursor
    cfg.mongo.async_db = async_db

    latest = MagicMock()
    latest.hash = block_hash
    latest.index = block_height
    cfg.LatestBlock.block = latest
    return cfg


def _cached_doc(
    block_hash,
    total=0,
    last_five=None,
    public_keys=None,
    inception_pkh="1InceptionAddr",
    spent=None,
):
    return {
        "identity": inception_pkh,
        "inception_public_key_hash": inception_pkh,
        "public_keys": public_keys if public_keys is not None else ["pk1"],
        "total": total,
        "last_five": last_five or [],
        "spent_coinbase_ids": spent if spent is not None else [],
        "block_hash": block_hash,
        "cached_at": 1.0,
    }


class TestPoolInceptionHash(AsyncTestCase):
    def test_prefers_public_key_hash(self):
        cfg = MagicMock()
        cfg.inception = MagicMock(public_key_hash="1abc", public_key="02ff")
        self.assertEqual(_pool_inception_public_key_hash(cfg), "1abc")

    def test_none_without_inception(self):
        cfg = MagicMock(spec=[])
        self.assertIsNone(_pool_inception_public_key_hash(cfg))


class TestGetPoolKelBlocks(AsyncTestCase):
    async def test_cache_hit_returns_cached_summary(self):
        cfg = _make_config(block_hash="tip123")
        cfg.mongo.async_site_db[POOL_KEL_BLOCKS_COLLECTION].find_one = AsyncMock(
            return_value=_cached_doc(
                "tip123",
                total=42,
                last_five=[{"index": 9}, {"index": 8}],
                spent=["cb1"],
            )
        )

        result = await get_pool_kel_blocks(cfg)

        self.assertEqual(result["total"], 42)
        self.assertEqual(result["last_five"], [{"index": 9}, {"index": 8}])
        self.assertEqual(result["spent_coinbase_ids"], ["cb1"])
        self.assertEqual(result["inception_public_key_hash"], "1InceptionAddr")
        cfg.mongo.async_site_db[POOL_KEL_BLOCKS_COLLECTION].insert_one.assert_not_awaited()
        cfg.mongo.async_db.blocks.aggregate.assert_not_called()

    async def test_cache_miss_rebuilds_via_inception_and_spend_xref(self):
        cfg = _make_config(block_hash="tip999", inception_pkh="1Inc")

        won_rows = [
            {
                "index": 10,
                "hash": "h10",
                "public_key": "pkB",
                "coinbase_id": "cbB",
                "transactions": [{"id": "cbB", "outputs": []}],
            },
            {
                "index": 5,
                "hash": "h5",
                "public_key": "pkA",
                "coinbase_id": "cbA",
                "transactions": [{"id": "cbA", "outputs": []}],
            },
        ]
        spend_rows = [{"_id": "cbA"}]

        won_cursor = MagicMock()
        won_cursor.to_list = AsyncMock(return_value=won_rows)
        spend_cursor = MagicMock()
        spend_cursor.to_list = AsyncMock(return_value=spend_rows)
        cfg.mongo.async_db.blocks.aggregate.side_effect = [won_cursor, spend_cursor]

        result = await get_pool_kel_blocks(cfg)

        self.assertEqual(result["total"], 2)
        self.assertEqual(len(result["last_five"]), 2)
        self.assertEqual(result["spent_coinbase_ids"], ["cbA"])
        self.assertTrue(result["last_five"][1]["coinbase_spent"])
        self.assertFalse(result["last_five"][0]["coinbase_spent"])
        self.assertEqual(result["inception_public_key_hash"], "1Inc")

        # First aggregate: won coinbases by inception
        won_pipeline = cfg.mongo.async_db.blocks.aggregate.call_args_list[0].args[0]
        self.assertEqual(
            won_pipeline[0]["$match"]["transactions"]["$elemMatch"][
                "inception_public_key_hash"
            ],
            "1Inc",
        )
        # Second aggregate: same-inception spends of those coinbase ids
        spend_pipeline = cfg.mongo.async_db.blocks.aggregate.call_args_list[1].args[0]
        self.assertIn(
            "cbB",
            spend_pipeline[0]["$match"]["transactions"]["$elemMatch"]["inputs.id"][
                "$in"
            ],
        )

        doc = cfg.mongo.async_site_db[POOL_KEL_BLOCKS_COLLECTION].insert_one.call_args.args[
            0
        ]
        self.assertEqual(doc["identity"], "1Inc")
        self.assertEqual(doc["block_hash"], "tip999")
        self.assertEqual(doc["public_keys"], ["pkB", "pkA"])
        self.assertEqual(doc["spent_coinbase_ids"], ["cbA"])
        self.assertNotIn("blocks", doc)

    async def test_stale_cache_invalidated_on_hash_mismatch(self):
        cfg = _make_config(block_hash="newtip", inception_pkh="1Inc")
        cfg.mongo.async_site_db[POOL_KEL_BLOCKS_COLLECTION].find_one = AsyncMock(
            return_value=_cached_doc(
                "oldtip", total=1, last_five=[{"index": 1}], inception_pkh="1Inc"
            )
        )
        won_cursor = MagicMock()
        won_cursor.to_list = AsyncMock(
            return_value=[
                {
                    "index": 7,
                    "public_key": "pk",
                    "coinbase_id": "cb7",
                    "transactions": [{"id": "cb7"}],
                }
            ]
        )
        spend_cursor = MagicMock()
        spend_cursor.to_list = AsyncMock(return_value=[])
        cfg.mongo.async_db.blocks.aggregate.side_effect = [won_cursor, spend_cursor]

        result = await get_pool_kel_blocks(cfg)

        collection = cfg.mongo.async_site_db[POOL_KEL_BLOCKS_COLLECTION]
        collection.delete_many.assert_awaited_once_with({"identity": "1Inc"})
        collection.insert_one.assert_awaited_once()
        self.assertEqual(result["total"], 1)
        self.assertEqual(collection.insert_one.call_args.args[0]["block_hash"], "newtip")

    async def test_no_inception_returns_empty(self):
        cfg = _make_config(block_hash="tip")
        cfg.inception = None

        result = await get_pool_kel_blocks(cfg)

        self.assertEqual(result["total"], 0)
        self.assertEqual(result["last_five"], [])
        self.assertEqual(result["spent_coinbase_ids"], [])
        self.assertIsNone(result["inception_public_key_hash"])
        cfg.app_log.warning.assert_called()


class TestGetPoolKelPublicKeys(AsyncTestCase):
    async def test_returns_cached_keys_on_hit(self):
        cfg = _make_config(block_hash="tip1")
        cfg.mongo.async_site_db[POOL_KEL_BLOCKS_COLLECTION].find_one = AsyncMock(
            return_value=_cached_doc("tip1", public_keys=["pk1", "pk2"])
        )

        keys = await get_pool_kel_public_keys(cfg)

        self.assertEqual(keys, ["pk1", "pk2"])
        cfg.mongo.async_site_db[POOL_KEL_BLOCKS_COLLECTION].insert_one.assert_not_awaited()

    async def test_builds_keys_from_won_blocks(self):
        cfg = _make_config(block_hash="tip2", inception_pkh="1Inc")
        won_cursor = MagicMock()
        won_cursor.to_list = AsyncMock(
            return_value=[
                {
                    "index": 1,
                    "public_key": "rotatedkey",
                    "coinbase_id": "c1",
                    "transactions": [{"id": "c1"}],
                }
            ]
        )
        spend_cursor = MagicMock()
        spend_cursor.to_list = AsyncMock(return_value=[])
        cfg.mongo.async_db.blocks.aggregate.side_effect = [won_cursor, spend_cursor]

        keys = await get_pool_kel_public_keys(cfg)

        self.assertEqual(keys, ["rotatedkey"])
        doc = (
            cfg.mongo.async_site_db[POOL_KEL_BLOCKS_COLLECTION]
            .insert_one.call_args.args[0]
        )
        self.assertEqual(doc["public_keys"], ["rotatedkey"])


class TestPoolInfoHandlerUsesKelCache(AsyncTestCase):
    """PoolInfoHandler must use get_pool_kel_blocks."""

    async def test_pool_info_uses_kel_summary(self):
        from plugins.yadacoinpool.handlers import PoolInfoHandler

        handler = PoolInfoHandler.__new__(PoolInfoHandler)
        handler.config = MagicMock()
        handler.config.inception = MagicMock(public_key_hash="1Inc")
        handler.config.pool_diff = 1000
        handler.config.pool_take = 0.01
        handler.config.payout_frequency = 1
        handler.config.peer_host = "h"
        handler.config.stratum_pool_port = 3333
        handler.config.health = MagicMock()
        handler.config.health.to_dict = MagicMock(return_value={})
        handler.config.LatestBlock.block_checker = AsyncMock()
        tip = MagicMock()
        tip.to_dict = MagicMock(return_value={"index": 10})
        tip.index = 10
        tip.time = 1
        tip.target = 0xFFFF
        tip.hash = "tip"
        handler.config.LatestBlock.block = tip
        handler.config.mongo.async_db.shares.count_documents = AsyncMock(return_value=0)
        handler.config.mongo.async_db.blocks.count_documents = AsyncMock(return_value=0)
        cursor = MagicMock()
        cursor.to_list = AsyncMock(return_value=[])
        handler.config.mongo.async_db.blocks.find.return_value = cursor
        handler.config.mongo.async_db.pool_stats.find_one = AsyncMock(return_value=None)
        handler.render_as_json = MagicMock()

        summary = {
            "total": 7,
            "last_five": [
                {"index": 9, "updated_at": 100},
                {"index": 8, "updated_at": 90},
            ],
            "spent_coinbase_ids": ["cb1"],
            "inception_public_key_hash": "1Inc",
        }
        with patch(
            "plugins.yadacoinpool.handlers.get_pool_kel_blocks",
            new=AsyncMock(return_value=summary),
        ) as mocked:
            await handler.get()
        mocked.assert_awaited_once_with(handler.config)
        payload = handler.render_as_json.call_args.args[0]
        self.assertEqual(payload["pool"]["blocks_found"], 7)
        self.assertEqual(payload["pool"]["last_five_blocks"][0]["height"], 9)


class TestPoolPayoutsHandlerFromSpentCoinbases(AsyncTestCase):
    """PoolPayoutsHandler reports same-KEL spends of won coinbases."""

    async def test_empty_when_no_spent_coinbases(self):
        from plugins.yadacoinpool.handlers import PoolPayoutsHandler

        handler = PoolPayoutsHandler.__new__(PoolPayoutsHandler)
        handler.config = MagicMock()
        handler.render_as_json = MagicMock()
        with patch(
            "plugins.yadacoinpool.handlers.get_pool_kel_blocks",
            new=AsyncMock(
                return_value={
                    "inception_public_key_hash": "1Inc",
                    "spent_coinbase_ids": [],
                }
            ),
        ):
            await handler.get()
        handler.render_as_json.assert_called_once_with({"payouts": []})

    async def test_lists_settlement_spends(self):
        from plugins.yadacoinpool.handlers import PoolPayoutsHandler

        handler = PoolPayoutsHandler.__new__(PoolPayoutsHandler)
        handler.config = MagicMock()
        handler.render_as_json = MagicMock()

        spend_cursor = MagicMock()
        spend_cursor.to_list = AsyncMock(
            return_value=[
                {
                    "block_index": 50,
                    "txn": {
                        "id": "payout1",
                        "hash": "phash1",
                        "time": 1700000000,
                        "fee": 0.0001,
                        "prerotated_key_hash": "1Change",
                        "inputs": [{"id": "cb1"}, {"id": "cb2"}],
                        "outputs": [
                            {"to": "1Change", "value": 1.5},
                            {"to": "1MinerA", "value": 10.0},
                            {"to": "1MinerB", "value": 5.0},
                        ],
                    },
                },
                # Confirming KEL step: no miner outs — skip
                {
                    "block_index": 50,
                    "txn": {
                        "id": "confirm1",
                        "hash": "chash",
                        "time": 1700000001,
                        "fee": 0,
                        "prerotated_key_hash": "1Next",
                        "inputs": [],
                        "outputs": [{"to": "1Next", "value": 0}],
                    },
                },
                # Duplicate same payout id — skip
                {
                    "block_index": 50,
                    "txn": {
                        "id": "payout1",
                        "hash": "phash1",
                        "time": 1700000000,
                        "fee": 0.0001,
                        "prerotated_key_hash": "1Change",
                        "inputs": [{"id": "cb1"}],
                        "outputs": [
                            {"to": "1Change", "value": 1.5},
                            {"to": "1MinerA", "value": 10.0},
                        ],
                    },
                },
            ]
        )
        handler.config.mongo.async_db.blocks.aggregate.return_value = spend_cursor

        with patch(
            "plugins.yadacoinpool.handlers.get_pool_kel_blocks",
            new=AsyncMock(
                return_value={
                    "inception_public_key_hash": "1Inc",
                    "spent_coinbase_ids": ["cb1", "cb2", "cb3"],
                }
            ),
        ):
            await handler.get()

        payload = handler.render_as_json.call_args.args[0]
        self.assertEqual(len(payload["payouts"]), 1)
        p = payload["payouts"][0]
        self.assertEqual(p["hash"], "phash1")
        self.assertEqual(p["id"], "payout1")
        self.assertEqual(p["amount"], 15.0)
        self.assertEqual(p["fee"], 0.0001)
        self.assertEqual(p["payees"], 2)
        self.assertEqual(p["status"], "Confirmed")
        self.assertEqual(p["block_height"], 50)
        self.assertEqual(p["for_blocks"], 2)
        self.assertEqual(p["time"], 1700000000)


class TestPoolLeaderboardHandler(AsyncTestCase):
    async def test_ranks_miners_by_share_count(self):
        from plugins.yadacoinpool.handlers import PoolLeaderboardHandler

        handler = PoolLeaderboardHandler.__new__(PoolLeaderboardHandler)
        handler.config = MagicMock()
        handler.config.pool_diff = 1000
        cursor = MagicMock()
        cursor.to_list = AsyncMock(
            return_value=[
                {
                    "_id": "1MinerA",
                    "shares": 4,
                    "last_share": 100,
                    "workers": ["1MinerA", "1MinerA.rig"],
                },
                {
                    "_id": "",
                    "shares": 9,
                    "last_share": 90,
                    "workers": [],
                },
            ]
        )
        handler.config.mongo.async_db.shares.aggregate.return_value = cursor
        handler.render_as_json = MagicMock()

        await handler.get()

        payload = handler.render_as_json.call_args.args[0]
        self.assertEqual(payload["window"], 1200)
        self.assertEqual(len(payload["miners"]), 1)
        self.assertEqual(payload["miners"][0]["address"], "1MinerA")
        self.assertEqual(payload["miners"][0]["hashrate"], int((4 * 1000) / 1200))
        self.assertEqual(payload["miners"][0]["workers"], 2)
        self.assertEqual(payload["miners"][0]["shares"], 4)
