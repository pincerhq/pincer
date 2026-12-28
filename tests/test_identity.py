"""Tests for cross-channel identity resolver."""

import asyncio

import pytest
import pytest_asyncio
from support import SEED_ID_SQL, identity_entries

from pincer.channels.base import ChannelType
from pincer.core.identity import IdentityResolver

TOM_PHONE = "4917612345678"
TOM_LID = "207855026221128"


def _rows(resolver):
    """A connection to the resolver's database, for asserting on stored rows."""
    import aiosqlite

    return aiosqlite.connect(resolver._db_path)


class _StubChannel:
    """A channel whose resolve_internal_user_id returns `result` (the identifier
    itself when None) or raises `error`."""

    def __init__(self, result: str | None = None, error: Exception | None = None) -> None:
        self._result, self._error = result, error

    async def resolve_internal_user_id(self, identifier: str) -> str:
        if self._error:
            raise self._error
        return identifier if self._result is None else self._result


@pytest_asyncio.fixture
async def resolver(tmp_path):
    db_path = tmp_path / "pincer.db"
    r = IdentityResolver(db_path)
    await r.ensure_table()
    yield r


@pytest.mark.asyncio
class TestIdentityResolver:
    async def test_create_telegram_identity(self, resolver):
        uid = await resolver.resolve(ChannelType.TELEGRAM, 12345)
        assert uid.startswith("usr_")
        assert len(uid) > 4

    async def test_create_whatsapp_identity(self, resolver):
        uid = await resolver.resolve(ChannelType.WHATSAPP, "491234567890")
        assert uid.startswith("usr_")

    async def test_idempotent(self, resolver):
        id1 = await resolver.resolve(ChannelType.TELEGRAM, 12345)
        id2 = await resolver.resolve(ChannelType.TELEGRAM, 12345)
        assert id1 == id2

    async def test_different_channels_different_ids(self, resolver):
        tg_id = await resolver.resolve(ChannelType.TELEGRAM, 12345)
        wa_id = await resolver.resolve(ChannelType.WHATSAPP, "491234567890")
        assert tg_id != wa_id

    async def test_display_name_stored(self, resolver):
        uid = await resolver.resolve(
            ChannelType.TELEGRAM,
            99999,
            display_name="Test User",
        )
        async with _rows(resolver) as db:
            cursor = await db.execute(
                "SELECT display_name FROM pincer_identity_profiles WHERE pincer_user_id = ?",
                (uid,),
            )
            row = await cursor.fetchone()
            assert row[0] == "Test User"

    async def test_config_mapping_links(self, tmp_path):
        """Two channels with config mapping should resolve to the same user."""
        db_path = tmp_path / "link_test.db"
        r = IdentityResolver(
            db_path,
            identity_entries("john@telegram:12345=whatsapp:491234567890"),
        )
        await r.ensure_table()

        tg_id = await r.resolve(ChannelType.TELEGRAM, 12345)
        wa_id = await r.resolve(ChannelType.WHATSAPP, "491234567890")
        assert tg_id == wa_id

    async def test_single_channel_named_config_resolves_live(self, tmp_path):
        """A single channel:id pair (no linking) resolves via _check_config_mapping,
        without needing seed_from_config() to run first."""
        db_path = tmp_path / "single_pair.db"
        r = IdentityResolver(db_path, identity_entries("johndoe@telegram:100100"))
        await r.ensure_table()

        uid = await r.resolve(ChannelType.TELEGRAM, 100100)
        assert uid == "johndoe"

    async def test_get_preferred_channel(self, resolver):
        uid = await resolver.resolve(ChannelType.TELEGRAM, 55555)
        ch_type, chat_id = await resolver.get_preferred_channel(uid)
        assert ch_type == ChannelType.TELEGRAM
        assert chat_id == "55555"

    async def test_get_all_channels(self, resolver):
        uid = await resolver.resolve(ChannelType.TELEGRAM, 77777)
        channels = await resolver.get_all_channels(uid)
        assert ChannelType.TELEGRAM in channels
        assert channels[ChannelType.TELEGRAM] == "77777"

    async def test_unknown_user_raises(self, resolver):
        with pytest.raises(ValueError, match="Unknown user"):
            await resolver.get_preferred_channel("usr_nonexistent")

    async def test_deterministic_user_id(self, resolver):
        """Same channel+user_id always produces the same pincer_user_id."""
        id1 = IdentityResolver._generate_user_id(ChannelType.TELEGRAM, 12345)
        id2 = IdentityResolver._generate_user_id(ChannelType.TELEGRAM, 12345)
        assert id1 == id2

    async def test_whatsapp_plus_stripped(self, resolver):
        """Leading + is stripped so +491234 and 491234 resolve to same identity."""
        uid_with = await resolver.resolve(ChannelType.WHATSAPP, "+491234567890")
        uid_without = await resolver.resolve(ChannelType.WHATSAPP, "491234567890")
        assert uid_with == uid_without

    async def test_link_if_new_back_links(self, tmp_path):
        """link_if_new should add a second channel_user_id for the same user."""
        db_path = tmp_path / "link.db"
        r = IdentityResolver(db_path)
        await r.ensure_table()

        # User identified by phone first
        uid = await r.resolve(ChannelType.WHATSAPP, "491234567890")

        # Their LID is not yet in the DB
        async with _rows(r) as db:
            cursor = await db.execute(
                "SELECT p.pincer_user_id FROM pincer_identity_channels c "
                "JOIN pincer_identity_profiles p ON p.id = c.profile_id "
                "WHERE c.channel = 'whatsapp' AND c.channel_user_id = '35240793874528'",
            )
            assert await cursor.fetchone() is None

        # Back-link the LID
        await r.link_if_new(uid, ChannelType.WHATSAPP, "35240793874528")

        # Now both IDs resolve to the same user
        lid_uid = await r.resolve(ChannelType.WHATSAPP, "35240793874528")
        assert lid_uid == uid

    async def test_link_if_new_idempotent(self, resolver):
        """link_if_new on an already-linked ID should be a no-op."""
        uid = await resolver.resolve(ChannelType.TELEGRAM, 12345)
        await resolver.link_if_new(uid, ChannelType.TELEGRAM, 12345)
        uid2 = await resolver.resolve(ChannelType.TELEGRAM, 12345)
        assert uid2 == uid


@pytest.mark.asyncio
class TestIsGuest:
    async def test_is_guest_false_when_no_config(self, resolver):
        """No roster at all → the gate is off, never a guest (no-op)."""
        assert await resolver.gated() is False
        resolver.mark_seeding_complete()
        assert await resolver.is_guest(ChannelType.TELEGRAM, 12345) is False

    async def test_is_guest_blocks_until_seeding_complete(self, tmp_path):
        """Identity map configured but seeding hasn't run yet → is_guest() blocks
        rather than failing open; it only resolves once mark_seeding_complete() runs."""
        db_path = tmp_path / "guest_seeding.db"
        r = IdentityResolver(db_path, identity_entries("john@telegram:12345=whatsapp:491234567890"))
        await r.ensure_table()
        assert await r.gated() is True

        task = asyncio.create_task(r.is_guest(ChannelType.TELEGRAM, 99999))
        await asyncio.sleep(0)
        assert task.done() is False

        r.mark_seeding_complete()
        result = await asyncio.wait_for(task, timeout=1.0)
        assert result is True  # 99999 is not in the configured map

    async def test_is_guest_fails_open_after_seeding_timeout(self, tmp_path, monkeypatch):
        """If mark_seeding_complete() is never called, is_guest() fails open after
        the bounded timeout rather than hanging forever."""
        db_path = tmp_path / "guest_seeding_timeout.db"
        r = IdentityResolver(db_path, identity_entries("john@telegram:12345=whatsapp:491234567890"))
        await r.ensure_table()
        monkeypatch.setattr(IdentityResolver, "_SEEDING_WAIT_TIMEOUT", 0.05)
        assert await r.is_guest(ChannelType.TELEGRAM, 99999) is False

    async def test_is_guest_stays_closed_when_a_later_pass_is_slow(self, tmp_path, monkeypatch):
        """A rebuild in a running agent that takes too long must not let strangers in:
        the map of the previous pass answers."""
        r = IdentityResolver(tmp_path / "guest_reseeding.db", identity_entries("john@telegram:12345"))
        await r.ensure_table()
        await r.seed_from_config()
        r.mark_seeding_complete()
        r.mark_seeding_started()
        monkeypatch.setattr(IdentityResolver, "_SEEDING_WAIT_TIMEOUT", 0.05)

        assert await r.is_guest(ChannelType.TELEGRAM, 99999) is True
        assert await r.is_guest(ChannelType.TELEGRAM, 12345) is False

    async def test_is_guest_true_when_configured_and_not_found(self, tmp_path):
        db_path = tmp_path / "guest_notfound.db"
        r = IdentityResolver(db_path, identity_entries("john@telegram:12345=whatsapp:491234567890"))
        await r.ensure_table()
        r.mark_seeding_complete()
        assert await r.is_guest(ChannelType.TELEGRAM, 99999) is True

    async def test_is_guest_false_when_configured_and_found(self, tmp_path):
        # Named single-channel entry resolves live via _check_config_mapping,
        # same as test_single_channel_named_config_resolves_live above.
        db_path = tmp_path / "guest_found.db"
        r = IdentityResolver(db_path, identity_entries("johndoe@telegram:100100"))
        await r.ensure_table()
        r.mark_seeding_complete()
        assert await r.is_guest(ChannelType.TELEGRAM, 100100) is False

    async def test_mark_seeding_complete_idempotent(self, tmp_path):
        db_path = tmp_path / "guest_idempotent.db"
        r = IdentityResolver(db_path, identity_entries("john@telegram:12345=whatsapp:491234567890"))
        await r.ensure_table()
        r.mark_seeding_complete()
        r.mark_seeding_complete()
        assert await r.is_guest(ChannelType.TELEGRAM, 99999) is True


@pytest.mark.asyncio
class TestActiveChannel:
    async def test_touch_sets_active_channel(self, resolver):
        uid = await resolver.resolve(ChannelType.TELEGRAM, 11111)
        await resolver.link_if_new(uid, ChannelType.WHATSAPP, "491234567890")

        await resolver.touch_active_channel(uid, ChannelType.WHATSAPP)

        async with _rows(resolver) as db:
            cursor = await db.execute(
                "SELECT active_channel, active_channel_updated_at FROM pincer_identity_profiles "
                "WHERE pincer_user_id = ?",
                (uid,),
            )
            row = await cursor.fetchone()
        assert row[0] == "whatsapp"
        assert row[1] is not None

    async def test_get_preferred_channel_prefers_active_over_preferred(self, resolver):
        """preferred_channel is telegram (set at creation); active_channel moves
        to whatsapp after a message comes in from there — get_preferred_channel
        must follow the active one, not the stale creation-time value."""
        uid = await resolver.resolve(ChannelType.TELEGRAM, 22222)
        await resolver.link_if_new(uid, ChannelType.WHATSAPP, "491234567891")

        ch_type, _ = await resolver.get_preferred_channel(uid)
        assert ch_type == ChannelType.TELEGRAM  # unchanged: no active_channel set yet

        await resolver.touch_active_channel(uid, ChannelType.WHATSAPP)

        ch_type, chat_id = await resolver.get_preferred_channel(uid)
        assert ch_type == ChannelType.WHATSAPP
        assert chat_id == "491234567891"

    async def test_get_preferred_channel_falls_back_when_active_channel_unlinked(self, resolver):
        """If active_channel points at a channel that's no longer linked
        (e.g. cleaned up), fall back to preferred_channel instead of erroring."""
        uid = await resolver.resolve(ChannelType.TELEGRAM, 33333)

        async with _rows(resolver) as db:
            await db.execute(
                "UPDATE pincer_identity_profiles SET active_channel = 'whatsapp' WHERE pincer_user_id = ?",
                (uid,),
            )
            await db.commit()

        ch_type, chat_id = await resolver.get_preferred_channel(uid)
        assert ch_type == ChannelType.TELEGRAM
        assert chat_id == "33333"

    async def test_touch_active_channel_unknown_user_is_noop(self, resolver):
        """Touching an identity that doesn't exist shouldn't raise."""
        await resolver.touch_active_channel("usr_nonexistent", ChannelType.TELEGRAM)

    async def test_touch_active_channel_refreshes_timestamp_even_when_channel_unchanged(self, resolver):
        """Regression test: a user messaging continuously on the same channel for
        hours must keep active_channel_updated_at current. An earlier version
        skipped the write whenever active_channel itself hadn't changed, which
        let the timestamp go stale for the common case (most users stick to one
        channel) and made get_preferred_channel wrongly fall back to
        preferred_channel under a staleness check."""
        uid = await resolver.resolve(ChannelType.TELEGRAM, 44444)
        await resolver.touch_active_channel(uid, ChannelType.TELEGRAM)

        # Simulate real elapsed time (sqlite datetime('now') has 1s resolution,
        # too coarse to observe a difference from two touches back-to-back).
        async with _rows(resolver) as db:
            await db.execute(
                "UPDATE pincer_identity_profiles SET active_channel_updated_at = datetime('now', '-1 hour') "
                "WHERE pincer_user_id = ?",
                (uid,),
            )
            await db.commit()

        await resolver.touch_active_channel(uid, ChannelType.TELEGRAM)  # same channel again

        # If the timestamp were still stale (bug), a 30-minute staleness window
        # would reject it and fall back to preferred_channel instead.
        ch_type, _ = await resolver.get_preferred_channel(uid, max_active_age_seconds=1800)
        assert ch_type == ChannelType.TELEGRAM

    async def test_touch_active_channel_updates_when_channel_changes(self, resolver):
        uid = await resolver.resolve(ChannelType.TELEGRAM, 55556)
        await resolver.link_if_new(uid, ChannelType.WHATSAPP, "491234567892")

        await resolver.touch_active_channel(uid, ChannelType.TELEGRAM)
        await resolver.touch_active_channel(uid, ChannelType.WHATSAPP)

        async with _rows(resolver) as db:
            cursor = await db.execute(
                "SELECT active_channel FROM pincer_identity_profiles WHERE pincer_user_id = ?", (uid,)
            )
            row = await cursor.fetchone()
        assert row[0] == "whatsapp"

    async def test_max_active_age_ignores_stale_active_channel(self, resolver):
        """active_channel older than max_active_age_seconds falls back to preferred_channel."""
        uid = await resolver.resolve(ChannelType.TELEGRAM, 55557)  # preferred_channel = telegram
        await resolver.link_if_new(uid, ChannelType.WHATSAPP, "491234567893")
        await resolver.touch_active_channel(uid, ChannelType.WHATSAPP)

        # Backdate active_channel_updated_at by 31 minutes (past the 30-minute window).
        async with _rows(resolver) as db:
            await db.execute(
                "UPDATE pincer_identity_profiles SET active_channel_updated_at = "
                "datetime('now', '-31 minutes') WHERE pincer_user_id = ?",
                (uid,),
            )
            await db.commit()

        ch_type, _ = await resolver.get_preferred_channel(uid, max_active_age_seconds=1800)
        assert ch_type == ChannelType.TELEGRAM  # fell back, ignoring the stale whatsapp active_channel

    async def test_max_active_age_accepts_fresh_active_channel(self, resolver):
        uid = await resolver.resolve(ChannelType.TELEGRAM, 55558)
        await resolver.link_if_new(uid, ChannelType.WHATSAPP, "491234567894")
        await resolver.touch_active_channel(uid, ChannelType.WHATSAPP)

        ch_type, _ = await resolver.get_preferred_channel(uid, max_active_age_seconds=1800)
        assert ch_type == ChannelType.WHATSAPP  # fresh — well within the window

    async def test_max_active_age_none_ignores_staleness(self, resolver):
        """Default (no max age) preserves today's behavior — always trust active_channel."""
        uid = await resolver.resolve(ChannelType.TELEGRAM, 55559)
        await resolver.link_if_new(uid, ChannelType.WHATSAPP, "491234567895")
        await resolver.touch_active_channel(uid, ChannelType.WHATSAPP)

        async with _rows(resolver) as db:
            await db.execute(
                "UPDATE pincer_identity_profiles SET active_channel_updated_at = "
                "datetime('now', '-1 day') WHERE pincer_user_id = ?",
                (uid,),
            )
            await db.commit()

        ch_type, _ = await resolver.get_preferred_channel(uid)  # no max_active_age_seconds
        assert ch_type == ChannelType.WHATSAPP

    async def test_max_active_age_treats_missing_timestamp_as_stale(self, resolver):
        """active_channel set but active_channel_updated_at NULL (shouldn't normally
        happen, but defensively) is treated as stale, not fresh."""
        uid = await resolver.resolve(ChannelType.TELEGRAM, 55560)
        await resolver.link_if_new(uid, ChannelType.WHATSAPP, "491234567896")

        async with _rows(resolver) as db:
            await db.execute(
                "UPDATE pincer_identity_profiles SET active_channel = 'whatsapp', active_channel_updated_at = NULL "
                "WHERE pincer_user_id = ?",
                (uid,),
            )
            await db.commit()

        ch_type, _ = await resolver.get_preferred_channel(uid, max_active_age_seconds=1800)
        assert ch_type == ChannelType.TELEGRAM

    async def test_ensure_table_migration_adds_columns_to_existing_db(self, tmp_path):
        """A DB created before this feature (no active_channel columns) must
        migrate cleanly the next time ensure_table() runs."""
        db_path = tmp_path / "legacy_schema.db"

        import aiosqlite

        async with aiosqlite.connect(str(db_path)) as db:
            await db.execute("""
                CREATE TABLE identity_meta (
                    pincer_user_id TEXT PRIMARY KEY,
                    preferred_channel TEXT,
                    display_name TEXT,
                    created_at TEXT DEFAULT (datetime('now'))
                )
            """)
            await db.execute(
                "INSERT INTO identity_meta (pincer_user_id, preferred_channel) VALUES ('usr_old', 'telegram')"
            )
            await db.commit()

        r = IdentityResolver(db_path)
        await r.ensure_table()  # must not raise despite the columns already being absent

        # Existing row (and touch_active_channel on it) must keep working post-migration.
        await r.touch_active_channel("usr_old", ChannelType.WHATSAPP)

        async with _rows(r) as db:
            cursor = await db.execute("PRAGMA table_info(pincer_identity_profiles)")
            col_names = {row[1] for row in await cursor.fetchall()}
        assert "active_channel" in col_names
        assert "active_channel_updated_at" in col_names


@pytest.mark.asyncio
class TestSeedFromConfig:
    async def test_creates_identity(self, tmp_path):
        db_path = tmp_path / "seed_test.db"
        r = IdentityResolver(
            db_path,
            identity_entries("john@telegram:12345=whatsapp:491234567890"),
        )
        await r.ensure_table()
        await r.seed_from_config()

        expected_uid = "john"
        ch_type, chat_id = await r.get_preferred_channel(expected_uid)
        assert ch_type == ChannelType.TELEGRAM
        assert chat_id == "12345"

        channels = await r.get_all_channels(expected_uid)
        assert ChannelType.TELEGRAM in channels
        assert ChannelType.WHATSAPP in channels
        assert channels[ChannelType.WHATSAPP] == "491234567890"

    async def test_idempotent(self, tmp_path):
        db_path = tmp_path / "seed_idem.db"
        r = IdentityResolver(
            db_path,
            identity_entries("john@telegram:99999=whatsapp:491111111111"),
        )
        await r.ensure_table()
        await r.seed_from_config()
        await r.seed_from_config()

        expected_uid = "john"
        channels = await r.get_all_channels(expected_uid)
        assert ChannelType.TELEGRAM in channels
        assert ChannelType.WHATSAPP in channels

    async def test_updates_existing(self, tmp_path):
        """seed_from_config should add the missing channel to an existing identity."""
        db_path = tmp_path / "seed_update.db"
        r = IdentityResolver(
            db_path,
            identity_entries("john@telegram:55555=whatsapp:492222222222"),
        )
        await r.ensure_table()

        uid = await r.resolve(ChannelType.TELEGRAM, 55555)
        channels_before = await r.get_all_channels(uid)
        assert ChannelType.WHATSAPP not in channels_before

        await r.seed_from_config()
        channels_after = await r.get_all_channels(uid)
        assert ChannelType.WHATSAPP in channels_after
        assert channels_after[ChannelType.WHATSAPP] == "492222222222"

    async def test_conflict_merged_into_name(self, tmp_path):
        """Both channels had separate identities — merge both into the configured name."""
        db_path = tmp_path / "conflict_merge.db"

        r_init = IdentityResolver(db_path)
        await r_init.ensure_table()
        tg_uid = await r_init.resolve(ChannelType.TELEGRAM, 12345)
        wa_uid = await r_init.resolve(ChannelType.WHATSAPP, "491234567890")
        assert tg_uid != wa_uid  # separate identities before config

        r = IdentityResolver(
            db_path,
            identity_entries("john@telegram:12345=whatsapp:491234567890"),
        )
        await r.seed_from_config()

        assert await r.resolve(ChannelType.TELEGRAM, 12345) == "john"
        assert await r.resolve(ChannelType.WHATSAPP, "491234567890") == "john"

    async def test_empty_config(self, resolver):
        """seed_from_config with empty config should be a no-op."""
        await resolver.seed_from_config()

    async def test_multiple_mappings(self, tmp_path):
        db_path = tmp_path / "seed_multi.db"
        r = IdentityResolver(
            db_path,
            identity_entries("john@telegram:11111=whatsapp:490000000001", "jane@telegram:22222=whatsapp:490000000002"),
        )
        await r.ensure_table()
        await r.seed_from_config()

        uid1, uid2 = "john", "jane"

        ch1 = await r.get_all_channels(uid1)
        ch2 = await r.get_all_channels(uid2)
        assert ch1[ChannelType.WHATSAPP] == "490000000001"
        assert ch2[ChannelType.WHATSAPP] == "490000000002"

    async def test_three_channel_entry(self, tmp_path):
        """A single identity entry with three channels links all three."""
        db_path = tmp_path / "three_ch.db"
        r = IdentityResolver(
            db_path,
            identity_entries("john@telegram:12345=whatsapp:491234567890=signal:491234567890"),
        )
        await r.ensure_table()
        await r.seed_from_config()

        tg_uid = await r.resolve(ChannelType.TELEGRAM, 12345)
        wa_uid = await r.resolve(ChannelType.WHATSAPP, "491234567890")
        sig_uid = await r.resolve(ChannelType.SIGNAL, "491234567890")
        assert tg_uid == wa_uid == sig_uid == "john"

        channels = await r.get_all_channels("john")
        assert ChannelType.TELEGRAM in channels
        assert ChannelType.WHATSAPP in channels
        assert ChannelType.SIGNAL in channels

    async def test_right_side_existing_linked_to_left(self, tmp_path):
        """When right-side identity exists but left doesn't, left gets linked to right."""
        db_path = tmp_path / "seed_right.db"
        r = IdentityResolver(
            db_path,
            identity_entries("john@telegram:12345=whatsapp:491234567890"),
        )
        await r.ensure_table()

        # Create the WA identity first
        wa_uid = await r.resolve(ChannelType.WHATSAPP, "491234567890")

        await r.seed_from_config()

        # Telegram should now be linked to the same identity
        tg_uid = await r.resolve(ChannelType.TELEGRAM, 12345)
        assert tg_uid == wa_uid

    async def test_empty_resolved_ids_are_left_out(self, tmp_path, caplog):
        """A channel that resolves unknown contacts to "" must not fold them into one identity."""

        r = IdentityResolver(
            tmp_path / "empty_lid.db",
            identity_entries("alice@telegram:111=whatsapp:490000000001", "bob@telegram:222=whatsapp:490000000002"),
        )
        await r.ensure_table()
        channels = {ChannelType.WHATSAPP: _StubChannel("")}
        with caplog.at_level("ERROR", logger="pincer.core.identity"):
            await r.seed_from_config(channels)
            await r.seed_from_config(channels)

        assert await r.get_all_channels("alice") == {ChannelType.TELEGRAM: "111"}
        assert await r.get_all_channels("bob") == {ChannelType.TELEGRAM: "222"}
        async with (
            _rows(r) as db,
            db.execute("SELECT COUNT(*) FROM pincer_identity_channels WHERE channel_user_id = ''") as cur,
        ):
            assert (await cur.fetchone())[0] == 0
        assert any("empty ID for '490000000001'" in rec.message for rec in caplog.records)

    async def test_failed_resolution_leaves_the_pair_out(self, tmp_path, caplog):
        """A channel lookup that raises drops only that pair; the entry keeps its other channels."""

        r = IdentityResolver(tmp_path / "broken.db", identity_entries("alice@telegram:111=whatsapp:490000000001"))
        await r.ensure_table()
        with caplog.at_level("ERROR", logger="pincer.core.identity"):
            await r.seed_from_config({ChannelType.WHATSAPP: _StubChannel(error=RuntimeError("not connected"))})

        assert await r.get_all_channels("alice") == {ChannelType.TELEGRAM: "111"}
        assert any("not connected" in rec.message for rec in caplog.records)

    async def test_two_config_ids_resolving_to_one_id_are_not_merged(self, tmp_path, caplog):
        """Two different phones that resolve to the same internal ID is a lookup
        error: the second claimant is left out instead of joining the first."""

        r = IdentityResolver(
            tmp_path / "collide.db",
            identity_entries("alice@telegram:111=whatsapp:490000000001", "bob@telegram:222=whatsapp:490000000002"),
        )
        await r.ensure_table()
        with caplog.at_level("ERROR", logger="pincer.core.identity"):
            await r.seed_from_config({ChannelType.WHATSAPP: _StubChannel("999")})

        first = await r.find(ChannelType.TELEGRAM, 111)
        second = await r.find(ChannelType.TELEGRAM, 222)
        assert (first, second) == ("alice", "bob")
        assert await r.get_all_channels(first) == {ChannelType.TELEGRAM: "111", ChannelType.WHATSAPP: "999"}
        assert await r.get_all_channels(second) == {ChannelType.TELEGRAM: "222"}
        assert any("both resolve to whatsapp:999" in rec.message for rec in caplog.records)


@pytest.mark.asyncio
class TestNamedCanonicalId:
    async def test_named_id_used_on_seed(self, tmp_path):
        """seed_from_config with name@ prefix should use the name as canonical ID."""
        db_path = tmp_path / "named.db"
        r = IdentityResolver(db_path, identity_entries("john@telegram:12345=whatsapp:491234567890"))
        await r.ensure_table()
        await r.seed_from_config()

        tg_uid = await r.resolve(ChannelType.TELEGRAM, 12345)
        wa_uid = await r.resolve(ChannelType.WHATSAPP, "491234567890")
        assert tg_uid == "john"
        assert wa_uid == "john"

    async def test_named_id_used_on_first_resolve(self, tmp_path):
        """resolve() should use the named canonical ID even without seed_from_config."""
        db_path = tmp_path / "named_resolve.db"
        r = IdentityResolver(db_path, identity_entries("alice@telegram:999=whatsapp:491000000001"))
        await r.ensure_table()

        # Telegram messages first — no seed, name should still apply
        tg_uid = await r.resolve(ChannelType.TELEGRAM, 999)
        assert tg_uid == "alice"

        # WhatsApp resolves to the same named identity
        wa_uid = await r.resolve(ChannelType.WHATSAPP, "491000000001")
        assert wa_uid == "alice"

    async def test_named_id_whatsapp_first(self, tmp_path):
        """Named ID works when the right-hand channel messages first."""
        db_path = tmp_path / "named_wa_first.db"
        r = IdentityResolver(db_path, identity_entries("bob@telegram:111=whatsapp:491000000002"))
        await r.ensure_table()

        wa_uid = await r.resolve(ChannelType.WHATSAPP, "491000000002")
        assert wa_uid == "bob"

        tg_uid = await r.resolve(ChannelType.TELEGRAM, 111)
        assert tg_uid == "bob"

    async def test_hash_identity_renamed_to_name(self, tmp_path):
        """Adding name@ to an existing hash-based identity renames it on next seed."""
        db_path = tmp_path / "named_existing.db"

        # First: identity created with no config — gets hash-based ID
        r_no_config = IdentityResolver(db_path)
        await r_no_config.ensure_table()
        original_uid = await r_no_config.resolve(ChannelType.TELEGRAM, 222)
        assert original_uid.startswith("usr_")

        # Later: admin adds a name to the config and restarts (seed is called on startup)
        r_with_name = IdentityResolver(db_path, identity_entries("carol@telegram:222=whatsapp:491000000003"))
        await r_with_name.seed_from_config()

        # Hash identity should now be renamed to "carol"
        tg_uid = await r_with_name.resolve(ChannelType.TELEGRAM, 222)
        assert tg_uid == "carol"

        # Old hash-based identity should no longer exist
        async with _rows(r_with_name) as db:
            cursor = await db.execute(
                "SELECT pincer_user_id FROM pincer_identity_profiles WHERE pincer_user_id = ?",
                (original_uid,),
            )
            assert await cursor.fetchone() is None

    async def test_explicit_name_not_overridden_by_different_name(self, tmp_path):
        """An already-named identity is not overridden by a different name in config."""
        db_path = tmp_path / "double_name.db"

        # First boot: identity created as "dave"
        r1 = IdentityResolver(db_path, identity_entries("dave@telegram:333=whatsapp:491000000007"))
        await r1.ensure_table()
        await r1.seed_from_config()
        assert await r1.resolve(ChannelType.TELEGRAM, 333) == "dave"

        # Config accidentally changed to "david"
        r2 = IdentityResolver(db_path, identity_entries("david@telegram:333=whatsapp:491000000007"))
        await r2.seed_from_config()  # warns, keeps "dave"
        assert await r2.resolve(ChannelType.TELEGRAM, 333) == "dave"

    async def test_renamed_entry_with_a_new_channel_keeps_the_existing_identity(self, tmp_path, caplog):
        """Renaming an entry while adding a channel is a rename, not a second
        person: the new channel joins the existing identity."""
        db_path = tmp_path / "rename_add.db"
        r1 = IdentityResolver(db_path, identity_entries("alice@telegram:111"))
        await r1.ensure_table()
        await r1.seed_from_config()

        r2 = IdentityResolver(db_path, identity_entries("alicia@telegram:111=slack:U1"))
        with caplog.at_level("WARNING", logger="pincer.core.identity"):
            await r2.seed_from_config()

        assert await r2.find(ChannelType.TELEGRAM, 111) == "alice"
        assert await r2.find(ChannelType.SLACK, "U1") == "alice"
        assert "Named canonical ID 'alicia' ignored" in caplog.text

    async def test_renamed_entry_seeds_the_profile_configured_under_the_new_name(self, tmp_path):
        """A rename keeps the old identity, but the profile is configured under the new name."""
        db_path = tmp_path / "rename_profile.db"
        r1 = IdentityResolver(db_path, identity_entries("alice@telegram:111"))
        await r1.ensure_table()
        await r1.seed_from_config()

        r2 = IdentityResolver(
            db_path,
            identity_entries(
                "alicia@telegram:111=slack:U1", alicia={"display_name": "Alicia", "timezone": "Europe/Berlin"}
            ),
        )
        await r2.seed_from_config()

        assert await r2.get_timezone("alice") == "Europe/Berlin"
        profile = await r2._store.profile("alice")
        assert profile is not None and profile["display_name"] == "Alicia"
        assert await r2._store.profile("alicia") is None

    async def test_old_identity_reached_by_two_entries_is_not_a_rename(self, tmp_path, caplog):
        """Two entries reaching one unconfigured named identity cannot both be its
        rename: neither seeds into it, so they are not folded into one person."""

        db_path = tmp_path / "rename_twice.db"
        r1 = IdentityResolver(db_path, identity_entries("alice@telegram:111=whatsapp:123456789012345"))
        await r1.ensure_table()
        await r1.seed_from_config()

        r2 = IdentityResolver(
            db_path, identity_entries("alicia@telegram:111", "bob@telegram:222=whatsapp:490000000002")
        )
        with caplog.at_level("ERROR", logger="pincer.core.identity"):
            await r2.seed_from_config({ChannelType.WHATSAPP: _StubChannel("123456789012345")})

        assert await r2.find(ChannelType.TELEGRAM, 111) == "alice"
        assert await r2.get_all_channels("bob") == {ChannelType.TELEGRAM: "222"}
        assert "already belongs to 'alice'" in caplog.text

    async def test_pair_owned_by_another_named_identity_is_not_merged(self, tmp_path, caplog):
        """A named entry claiming a pair another named identity owns keeps its own
        channels instead of being folded into that identity."""
        db_path = tmp_path / "named_conflict.db"
        r1 = IdentityResolver(db_path, identity_entries("alice@telegram:111=whatsapp:490000000001"))
        await r1.ensure_table()
        await r1.seed_from_config()

        r2 = IdentityResolver(
            db_path,
            identity_entries("alice@telegram:111", "bob@telegram:222=whatsapp:490000000001"),
        )
        with caplog.at_level("ERROR", logger="pincer.core.identity"):
            await r2.seed_from_config()

        assert await r2.resolve(ChannelType.TELEGRAM, 222) == "bob"
        assert await r2.get_all_channels("bob") == {ChannelType.TELEGRAM: "222"}
        assert await r2.get_all_channels("alice") == {
            ChannelType.TELEGRAM: "111",
            ChannelType.WHATSAPP: "490000000001",
        }
        assert any("whatsapp:490000000001" in rec.message and "'alice'" in rec.message for rec in caplog.records)

    async def test_single_channel_named_entry_seeds_identity(self, tmp_path):
        """A single channel:id pair — no linking partner needed — seeds a named identity."""
        db_path = tmp_path / "single_seed.db"
        r = IdentityResolver(db_path, identity_entries("johndoe@telegram:100100"))
        await r.ensure_table()
        await r.seed_from_config()

        assert await r.resolve(ChannelType.TELEGRAM, 100100) == "johndoe"
        ch_type, chat_id = await r.get_preferred_channel("johndoe")
        assert ch_type == ChannelType.TELEGRAM
        assert chat_id == "100100"

    async def test_profile_persisted_on_seed(self, tmp_path):
        """A profile (TOML-sourced display_name/preferred_channel/email/timezone) is written on seed_from_config."""
        import aiosqlite

        db_path = tmp_path / "profile.db"
        r = IdentityResolver(
            db_path,
            identity_entries(
                "johndoe@telegram:100100=whatsapp:491234567890",
                johndoe={
                    "display_name": "John Doe",
                    "preferred_channel": "whatsapp",
                    "email": "johndoe@example.com",
                    "timezone": "Europe/Berlin",
                },
            ),
        )
        await r.ensure_table()
        await r.seed_from_config()

        async with aiosqlite.connect(str(db_path)) as db:
            cursor = await db.execute(
                "SELECT display_name, preferred_channel, email, timezone "
                "FROM pincer_identity_profiles WHERE pincer_user_id = 'johndoe'",
            )
            row = await cursor.fetchone()
        assert row == ("John Doe", "whatsapp", "johndoe@example.com", "Europe/Berlin")

    async def test_profile_without_preferred_channel_falls_back_to_first_pair(self, tmp_path):
        """A profile that leaves preferred_channel unset doesn't override the first channel:id pair."""
        import aiosqlite

        db_path = tmp_path / "profile_no_preferred.db"
        r = IdentityResolver(
            db_path,
            identity_entries("johndoe@telegram:100100=whatsapp:491234567890", johndoe={"display_name": "John Doe"}),
        )
        await r.ensure_table()
        await r.seed_from_config()

        async with aiosqlite.connect(str(db_path)) as db:
            cursor = await db.execute(
                "SELECT preferred_channel FROM pincer_identity_profiles WHERE pincer_user_id = 'johndoe'",
            )
            row = await cursor.fetchone()
        assert row == ("telegram",)

    async def test_profile_overwrites_an_existing_identity_where_the_toml_states_a_field(self, tmp_path):
        """#348: what the TOML states wins over the database; what it leaves out is kept."""
        db_path = tmp_path / "profile_overwrite.db"
        r_first = IdentityResolver(db_path, identity_entries("johndoe@telegram:100100"))
        await r_first.ensure_table()
        await r_first.resolve(ChannelType.TELEGRAM, 100100)  # creates the identity with no profile
        await r_first._store.update_profile("johndoe", {"email": "old@example.com", "display_name": "Johnny"})

        r_second = IdentityResolver(
            db_path, identity_entries("johndoe@telegram:100100", johndoe={"email": "johndoe@example.com"})
        )
        await r_second.seed_from_config()

        profile = await r_second._store.profile("johndoe")
        assert (profile["email"], profile["display_name"], profile["timezone"]) == (
            "johndoe@example.com",
            "Johnny",
            None,
        )


@pytest.mark.asyncio
class TestCleanup:
    async def test_cleanup_no_op_without_config(self, tmp_path):
        """cleanup() with no TOML entries is a no-op — nothing to enforce."""
        import aiosqlite

        db_path = tmp_path / "no_config.db"
        r = IdentityResolver(db_path)
        await r.ensure_table()
        uid = await r.resolve(ChannelType.TELEGRAM, 12345)
        await r.cleanup()

        # Row must still exist
        async with (
            aiosqlite.connect(str(db_path)) as db,
            db.execute("SELECT COUNT(*) FROM pincer_identity_channels WHERE channel_user_id = '12345'") as cur,
        ):
            assert (await cur.fetchone())[0] == 1
        assert await r.resolve(ChannelType.TELEGRAM, 12345) == uid

    async def test_cleanup_removes_unlisted_channel_links(self, tmp_path):
        """Channel links not in the config whitelist are deleted on cleanup."""
        import aiosqlite

        db_path = tmp_path / "cleanup_listed.db"
        r = IdentityResolver(db_path, identity_entries("john@telegram:12345=whatsapp:491234567890"), mode="sync")
        await r.ensure_table()
        await r.seed_from_config()

        # Manually insert an extra unlisted channel link
        uid = await r.resolve(ChannelType.TELEGRAM, 12345)
        async with aiosqlite.connect(str(db_path)) as db:
            await db.execute(
                "INSERT INTO pincer_identity_channels (id, channel, channel_user_id, profile_id) "
                f"VALUES ({SEED_ID_SQL}, 'whatsapp', '35240793874528', "
                "(SELECT id FROM pincer_identity_profiles WHERE pincer_user_id = ?))",
                (uid,),
            )
            await db.commit()

        await r.cleanup()

        async with aiosqlite.connect(str(db_path)) as db:
            async with db.execute(
                "SELECT COUNT(*) FROM pincer_identity_channels WHERE channel_user_id = '35240793874528'"
            ) as cur:
                assert (await cur.fetchone())[0] == 0
            # Listed channels survive
            async with db.execute(
                "SELECT COUNT(*) FROM pincer_identity_channels WHERE channel_user_id = '12345'"
            ) as cur:
                assert (await cur.fetchone())[0] == 1

    async def test_cleanup_removes_channelless_identity_after_purge(self, tmp_path):
        """identity_profiles rows left with no channels after cleanup are also deleted."""
        import aiosqlite

        db_path = tmp_path / "channelless.db"
        # Config only covers telegram:12345; the whatsapp-only identity has no listed channels
        r = IdentityResolver(db_path, identity_entries("john@telegram:12345=whatsapp:491234567890"), mode="sync")
        await r.ensure_table()

        # Create an identity linked only to an unlisted channel
        async with aiosqlite.connect(str(db_path)) as db:
            await db.execute(
                "INSERT INTO pincer_identity_profiles (id, pincer_user_id, preferred_channel) "
                f"VALUES ({SEED_ID_SQL}, 'ghost', 'whatsapp')"
            )
            await db.execute(
                "INSERT INTO pincer_identity_channels (id, channel, channel_user_id, profile_id) "
                f"VALUES ({SEED_ID_SQL}, 'whatsapp', '35240793874528', "
                "(SELECT id FROM pincer_identity_profiles WHERE pincer_user_id = 'ghost'))"
            )
            await db.commit()

        await r.cleanup()

        async with (
            aiosqlite.connect(str(db_path)) as db,
            db.execute("SELECT COUNT(*) FROM pincer_identity_profiles WHERE pincer_user_id = 'ghost'") as cur,
        ):
            assert (await cur.fetchone())[0] == 0

    async def test_cleanup_no_op_when_tables_absent(self, tmp_path):
        """cleanup() on a DB without the new schema tables should not raise."""
        import aiosqlite

        db_path = tmp_path / "empty.db"
        async with aiosqlite.connect(str(db_path)) as db:
            await db.execute("CREATE TABLE unrelated (x INTEGER)")
            await db.commit()

        r = IdentityResolver(db_path, identity_entries("john@telegram:12345=whatsapp:491234567890"))
        await r.cleanup()  # must not raise

    async def test_cleanup_keeps_the_entry_links_of_a_pair_that_does_not_resolve(self, tmp_path, caplog):
        """A pair whose lookup fails stands for a stored link that is unknown
        (e.g. a LID learned earlier): the entry's identity keeps its links on
        that channel, while removed entries are still pruned."""

        db_path = tmp_path / "unresolved.db"
        r = IdentityResolver(
            db_path,
            identity_entries("alice@telegram:111=whatsapp:490000000001", "bob@telegram:222=whatsapp:490000000002"),
            mode="sync",
        )
        await r.ensure_table()
        await r.seed_from_config()
        await r.link_if_new("alice", ChannelType.WHATSAPP, "123456789012345")  # LID learned at runtime

        r2 = IdentityResolver(db_path, identity_entries("alice@telegram:111=whatsapp:490000000001"), mode="sync")
        with caplog.at_level("ERROR", logger="pincer.core.identity"):
            await r2.cleanup({ChannelType.WHATSAPP: _StubChannel(error=RuntimeError("not connected"))})

        assert "keeping the whatsapp links of alice" in caplog.text
        assert await r2.find(ChannelType.WHATSAPP, "123456789012345") == "alice"
        assert await r2.find(ChannelType.WHATSAPP, "490000000001") == "alice"
        assert await r2.find(ChannelType.TELEGRAM, 222) is None
        assert await r2.find(ChannelType.WHATSAPP, "490000000002") is None
        r2.mark_seeding_complete()
        assert await r2.is_guest(ChannelType.TELEGRAM, 222)

    async def test_cleanup_keeps_the_channel_when_an_unresolved_pair_has_no_identity(self, tmp_path, caplog):
        """With no known identity for the entry, its unresolved pair could be any
        stored link on the channel: that channel is not pruned, the others are."""

        db_path = tmp_path / "unresolved_unknown.db"
        r = IdentityResolver(db_path, identity_entries("bob@telegram:222"))
        await r.ensure_table()
        await r.seed_from_config()
        stranger = await r.resolve(ChannelType.SLACK, "U1")  # an auto usr_ identity
        await r.link_if_new(stranger, ChannelType.TELEGRAM, 111)

        r2 = IdentityResolver(db_path, identity_entries("carol@slack:carol"), mode="sync")
        with caplog.at_level("ERROR", logger="pincer.core.identity"):
            await r2.cleanup({ChannelType.SLACK: _StubChannel(error=RuntimeError("users_not_found"))})

        assert "keeping the slack links of unnamed and configured identities" in caplog.text
        assert await r2.find(ChannelType.SLACK, "U1") == stranger
        assert await r2.find(ChannelType.TELEGRAM, 111) is None
        assert await r2.find(ChannelType.TELEGRAM, 222) is None

    async def test_unresolved_pair_with_no_identity_does_not_keep_removed_people(self, tmp_path, caplog):
        """An entry with no stored identity keeps only unnamed and configured
        identities' links on the unresolved channel: a removed person is pruned."""
        db_path = tmp_path / "unresolved_removed.db"
        r = IdentityResolver(db_path, identity_entries("bob@whatsapp:4911", "carol@telegram:333"), mode="sync")
        await r.ensure_table()
        await r.seed_from_config()
        await r.link_if_new("carol", ChannelType.WHATSAPP, "123456789012345")
        stranger = await r.resolve(ChannelType.WHATSAPP, "4933")  # unnamed, maybe dan's LID

        r2 = IdentityResolver(db_path, identity_entries("carol@telegram:333", "dan@whatsapp:4922"), mode="sync")
        channels = {ChannelType.WHATSAPP: _StubChannel(error=RuntimeError("not connected"))}
        with caplog.at_level("ERROR", logger="pincer.core.identity"):
            await r2.seed_from_config(channels)
            await r2.cleanup(channels)

        assert "keeping the whatsapp links of unnamed and configured identities" in caplog.text
        r2.mark_seeding_complete()
        assert await r2.is_guest(ChannelType.WHATSAPP, "4911")
        assert await r2.find(ChannelType.WHATSAPP, "123456789012345") == "carol"
        assert await r2.find(ChannelType.WHATSAPP, "4933") == stranger

    async def test_unresolved_pair_does_not_keep_a_refused_named_owner(self, tmp_path, caplog):
        """A named identity whose pair the entry was refused is not the entry's
        identity: its links on the unresolved channel are pruned once it is removed."""
        db_path = tmp_path / "unresolved_refused.db"
        r = IdentityResolver(
            db_path, identity_entries("mallory@telegram:111=whatsapp:4911", "alice@slack:U1"), mode="sync"
        )
        await r.ensure_table()
        await r.seed_from_config()

        r2 = IdentityResolver(db_path, identity_entries("alice@slack:U1=telegram:111=whatsapp:4922"), mode="sync")
        channels = {ChannelType.WHATSAPP: _StubChannel(error=RuntimeError("not connected"))}
        with caplog.at_level("ERROR", logger="pincer.core.identity"):
            await r2.seed_from_config(channels)
            await r2.cleanup(channels)

        kept = [rec.message for rec in caplog.records if rec.message.startswith("Identity map pair whatsapp:4922")]
        assert kept == ["Identity map pair whatsapp:4922 did not resolve — keeping the whatsapp links of alice"]
        r2.mark_seeding_complete()
        assert await r2.is_guest(ChannelType.WHATSAPP, "4911")

    async def test_cleanup_skips_wipe_when_config_has_no_usable_pairs(self, tmp_path, caplog):
        """Entries whose every pair fails to resolve, with nothing stored to keep
        for them, give an empty whitelist; enforcing it would delete every identity."""
        db_path = tmp_path / "no_usable_pairs.db"
        r = IdentityResolver(db_path, identity_entries("jane@telegram:555"), mode="sync")
        await r.ensure_table()
        uid = await r.resolve(ChannelType.WHATSAPP, "4912345")

        with caplog.at_level("ERROR", logger="pincer.core.identity"):
            await r.cleanup({ChannelType.TELEGRAM: _StubChannel(error=RuntimeError("not connected"))})

        assert "skipping cleanup" in caplog.text
        # Stored state, not resolve(): an auto id is deterministic, so resolve()
        # would make the same identity again after a wipe.
        assert await r._store.profile(uid) is not None
        assert await r._store.owner_any("whatsapp", "4912345") == (uid, True)


@pytest.mark.asyncio
class TestPromoteChannelId:
    """A phone stored as a placeholder (LID unknown at seeding) is swapped for
    the LID once a message reveals it."""

    async def _seeded(self, tmp_path, *people: str):
        people = people or (f"tom@whatsapp:{TOM_PHONE}=telegram:111",)
        r = IdentityResolver(tmp_path / "promote.db", identity_entries(*people))
        await r.ensure_table()
        # whatsmeow has never seen the phone: the lookup keeps it as is.
        await r.seed_from_config({ChannelType.WHATSAPP: _StubChannel()})
        r.mark_seeding_complete()
        return r

    async def _whatsapp_rows(self, r):
        async with (
            _rows(r) as db,
            db.execute(
                "SELECT c.channel_user_id, p.pincer_user_id FROM pincer_identity_channels c "
                "JOIN pincer_identity_profiles p ON p.id = c.profile_id WHERE c.channel = 'whatsapp'"
            ) as cur,
        ):
            return sorted(await cur.fetchall())

    async def test_rekeys_the_placeholder_to_the_lid(self, tmp_path, caplog):
        r = await self._seeded(tmp_path)
        assert await r.find(ChannelType.WHATSAPP, TOM_LID) is None

        with caplog.at_level("INFO", logger="pincer.core.identity"):
            owner = await r.promote_channel_id(ChannelType.WHATSAPP, TOM_LID, [TOM_PHONE])

        assert owner == "tom"
        assert f"Identity re-keyed: tom whatsapp:{TOM_PHONE} → whatsapp:{TOM_LID}" in caplog.text
        assert await self._whatsapp_rows(r) == [(TOM_LID, "tom")]
        assert await r.find(ChannelType.WHATSAPP, TOM_LID) == "tom"
        assert not await r.is_guest(ChannelType.WHATSAPP, TOM_LID)
        # The identity itself is untouched: same profile, other channels kept.
        assert await r._store.profile("tom") is not None
        assert await r.find(ChannelType.TELEGRAM, 111) == "tom"
        await r.touch_active_channel("tom", ChannelType.WHATSAPP)
        assert await r.get_preferred_channel("tom") == (ChannelType.WHATSAPP, TOM_LID)

    async def test_refuses_a_lid_owned_by_someone_else(self, tmp_path, caplog):
        r = await self._seeded(tmp_path, f"tom@whatsapp:{TOM_PHONE}", f"jane@whatsapp:{TOM_LID}")

        with caplog.at_level("ERROR", logger="pincer.core.identity"):
            owner = await r.promote_channel_id(ChannelType.WHATSAPP, TOM_LID, [TOM_PHONE])

        assert owner is None
        assert "re-key refused" in caplog.text
        assert await self._whatsapp_rows(r) == [(TOM_LID, "jane"), (TOM_PHONE, "tom")]

    async def test_no_placeholder_linked_is_a_no_op(self, tmp_path):
        r = await self._seeded(tmp_path)

        assert await r.promote_channel_id(ChannelType.WHATSAPP, TOM_LID, ["4900000000000"]) is None
        assert await self._whatsapp_rows(r) == [(TOM_PHONE, "tom")]

    async def test_second_call_is_a_no_op(self, tmp_path, caplog):
        r = await self._seeded(tmp_path)
        await r.promote_channel_id(ChannelType.WHATSAPP, TOM_LID, [TOM_PHONE])

        caplog.clear()
        with caplog.at_level("INFO", logger="pincer.core.identity"):
            assert await r.promote_channel_id(ChannelType.WHATSAPP, TOM_LID, [TOM_PHONE]) == "tom"

        assert "re-keyed" not in caplog.text
        assert await self._whatsapp_rows(r) == [(TOM_LID, "tom")]

    async def test_drops_a_placeholder_that_reappeared_next_to_the_lid(self, tmp_path):
        """LID already linked, phone row back (whatsmeow store lost at a restart)."""
        r = await self._seeded(tmp_path)
        await r.link_if_new("tom", ChannelType.WHATSAPP, TOM_LID)

        assert await r.promote_channel_id(ChannelType.WHATSAPP, TOM_LID, [TOM_PHONE]) == "tom"
        assert await self._whatsapp_rows(r) == [(TOM_LID, "tom")]

    async def test_refuses_a_lid_linked_to_someone_else_mid_rekey(self, tmp_path, caplog):
        """The LID gets an owner between the resolver's check and the transaction:
        the store re-checks, so Tom keeps his phone instead of losing both."""
        r = await self._seeded(tmp_path, f"tom@whatsapp:{TOM_PHONE}", "jane@telegram:222")
        replace = r._store.replace_channel_links

        async def racing_replace(*args, **kwargs):
            await r._store.link_channel("jane", "whatsapp", TOM_LID)
            return await replace(*args, **kwargs)

        r._store.replace_channel_links = racing_replace
        with caplog.at_level("ERROR", logger="pincer.core.identity"):
            assert await r.promote_channel_id(ChannelType.WHATSAPP, TOM_LID, [TOM_PHONE]) is None

        assert "was linked to 'jane' while re-keying 'tom'" in caplog.text
        assert await self._whatsapp_rows(r) == [(TOM_LID, "jane"), (TOM_PHONE, "tom")]

    async def test_raises_when_seeding_never_completes(self, tmp_path):
        """A timeout must not look like "no placeholder": the caller retries."""
        r = IdentityResolver(tmp_path / "promote.db", identity_entries(f"tom@whatsapp:{TOM_PHONE}"))
        await r.ensure_table()
        r._SEEDING_WAIT_TIMEOUT = 0.01

        with pytest.raises(TimeoutError):
            await r.promote_channel_id(ChannelType.WHATSAPP, TOM_LID, [TOM_PHONE])

    async def test_cleanup_keeps_the_lid_once_the_phone_resolves_to_it(self, tmp_path):
        r = await self._seeded(tmp_path)
        await r.promote_channel_id(ChannelType.WHATSAPP, TOM_LID, [TOM_PHONE])

        await r.cleanup({ChannelType.WHATSAPP: _StubChannel(result=TOM_LID)})
        await r.seed_from_config({ChannelType.WHATSAPP: _StubChannel(result=TOM_LID)})

        assert await self._whatsapp_rows(r) == [(TOM_LID, "tom")]
        assert await r.find(ChannelType.TELEGRAM, 111) == "tom"


@pytest.mark.asyncio
class TestLidIsNeverSwappedBack:
    """Once a WhatsApp link is a LID it stays one: a restart where WhatsApp is
    off, unpaired or does not know the phone yet keeps it, and links no phone."""

    TOM = f"tom@whatsapp:{TOM_PHONE}=telegram:111"

    def _resolver(self, tmp_path, *people: str, mode: str = "update"):
        return IdentityResolver(tmp_path / "lid.db", identity_entries(*(people or (self.TOM,))), mode=mode)

    async def _start(self, r, channels):
        await r.ensure_table()
        await r.cleanup_phones()
        await r.seed_from_config(channels)
        await r.cleanup(channels)
        r.mark_seeding_complete()

    async def _links(self, r):
        async with (
            _rows(r) as db,
            db.execute(
                "SELECT channel_user_id, alt_id FROM pincer_identity_channels WHERE channel = 'whatsapp' "
                "ORDER BY channel_user_id"
            ) as cur,
        ):
            return [tuple(row) for row in await cur.fetchall()]

    async def _legacy_lid(self, r):
        """A LID link re-keyed before `alt_id` existed: it does not say which phone it was."""
        async with _rows(r) as db:
            await db.execute(
                "UPDATE pincer_identity_channels SET channel_user_id = ?, alt_id = NULL "
                "WHERE channel = 'whatsapp' AND channel_user_id = ?",
                (TOM_LID, TOM_PHONE),
            )
            await db.commit()

    async def test_seeding_records_the_phone_a_resolved_lid_stands_for(self, tmp_path):
        r = self._resolver(tmp_path)
        await self._start(r, {ChannelType.WHATSAPP: _StubChannel(TOM_LID)})

        assert await self._links(r) == [(TOM_LID, TOM_PHONE)]

    @pytest.mark.parametrize("mode", ["update", "sync"])
    @pytest.mark.parametrize(
        "channels",
        [
            pytest.param({ChannelType.TELEGRAM: _StubChannel()}, id="whatsapp-off"),
            pytest.param({}, id="no-channels"),
            pytest.param({ChannelType.WHATSAPP: _StubChannel()}, id="phone-unknown-to-whatsapp"),
        ],
    )
    async def test_a_restart_that_cannot_ask_whatsapp_keeps_the_lid(self, tmp_path, mode, channels):
        await self._start(self._resolver(tmp_path, mode=mode), {ChannelType.WHATSAPP: _StubChannel(TOM_LID)})

        r = self._resolver(tmp_path, mode=mode)
        await self._start(r, channels)

        assert await self._links(r) == [(TOM_LID, TOM_PHONE)]
        assert await r.find(ChannelType.WHATSAPP, TOM_LID) == "tom"

    async def test_a_lid_promoted_at_runtime_survives_a_restart_without_whatsapp(self, tmp_path):
        r = self._resolver(tmp_path)
        await self._start(r, {ChannelType.WHATSAPP: _StubChannel()})
        assert await r.promote_channel_id(ChannelType.WHATSAPP, TOM_LID, [TOM_PHONE]) == "tom"
        assert await self._links(r) == [(TOM_LID, TOM_PHONE)]

        r = self._resolver(tmp_path)
        await self._start(r, {ChannelType.TELEGRAM: _StubChannel()})

        assert await self._links(r) == [(TOM_LID, TOM_PHONE)]

    async def test_a_legacy_lid_without_its_phone_is_kept_and_the_phone_not_linked(self, tmp_path):
        r = self._resolver(tmp_path)
        await self._start(r, {ChannelType.WHATSAPP: _StubChannel()})
        await self._legacy_lid(r)

        r = self._resolver(tmp_path)
        await self._start(r, {ChannelType.TELEGRAM: _StubChannel()})

        assert await self._links(r) == [(TOM_LID, None)]
        assert await r.find(ChannelType.TELEGRAM, 111) == "tom"

    async def test_the_next_message_records_the_phone_of_a_legacy_lid(self, tmp_path):
        r = self._resolver(tmp_path)
        await self._start(r, {ChannelType.WHATSAPP: _StubChannel()})
        await self._legacy_lid(r)

        assert await r.promote_channel_id(ChannelType.WHATSAPP, TOM_LID, [TOM_PHONE]) == "tom"

        assert await self._links(r) == [(TOM_LID, TOM_PHONE)]

    async def test_a_message_addressed_by_the_phone_finds_the_lid_identity_without_linking_it(self, tmp_path):
        r = self._resolver(tmp_path)
        await self._start(r, {ChannelType.WHATSAPP: _StubChannel(TOM_LID)})

        assert await r.find(ChannelType.WHATSAPP, TOM_PHONE) == "tom"
        assert await r.resolve(ChannelType.WHATSAPP, TOM_PHONE) == "tom"
        await r.link_if_new("tom", ChannelType.WHATSAPP, TOM_PHONE)

        assert await self._links(r) == [(TOM_LID, TOM_PHONE)]

    async def test_a_new_phone_in_the_config_replaces_the_old_lid(self, tmp_path):
        await self._start(self._resolver(tmp_path), {ChannelType.WHATSAPP: _StubChannel(TOM_LID)})

        r = self._resolver(tmp_path, "tom@whatsapp:4915550000000=telegram:111")
        await self._start(r, {ChannelType.TELEGRAM: _StubChannel()})

        assert await self._links(r) == [("4915550000000", None)]


@pytest.mark.asyncio
class TestLegacyMigration:
    async def test_migrates_old_schema(self, tmp_path):
        """Data in the old identity_map table should be accessible after migration."""
        import aiosqlite

        db_path = tmp_path / "legacy.db"

        # Build old schema manually
        async with aiosqlite.connect(str(db_path)) as db:
            await db.execute("""
                CREATE TABLE identity_map (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    pincer_user_id TEXT NOT NULL UNIQUE,
                    telegram_user_id INTEGER,
                    whatsapp_phone TEXT,
                    discord_user_id TEXT,
                    display_name TEXT,
                    preferred_channel TEXT DEFAULT 'telegram',
                    created_at TEXT DEFAULT (datetime('now')),
                    updated_at TEXT DEFAULT (datetime('now'))
                )
            """)
            await db.execute(
                "INSERT INTO identity_map (pincer_user_id, telegram_user_id, whatsapp_phone, preferred_channel) "
                "VALUES ('usr_legacy01', 12345, '491234567890', 'telegram')"
            )
            await db.commit()

        r = IdentityResolver(db_path)
        await r.ensure_table()  # triggers migration

        # Both IDs should resolve to the migrated pincer_user_id
        tg_uid = await r.resolve(ChannelType.TELEGRAM, 12345)
        wa_uid = await r.resolve(ChannelType.WHATSAPP, "491234567890")
        assert tg_uid == "usr_legacy01"
        assert wa_uid == "usr_legacy01"

        channels = await r.get_all_channels("usr_legacy01")
        assert ChannelType.TELEGRAM in channels
        assert ChannelType.WHATSAPP in channels


@pytest.mark.asyncio
class TestIdentityTimezone:
    """The per-user timezone that decides what "today" means for that person."""

    async def test_unset_timezone_is_empty_not_a_guess(self, resolver):
        """ "" means "no opinion", so the deployment-wide setting still wins —
        returning a default here would silently override PINCER_TIMEZONE."""
        uid = await resolver.resolve(ChannelType.TELEGRAM, 31415)
        assert await resolver.get_timezone(uid) == ""

    async def test_configured_timezone_is_returned(self, tmp_path):
        db_path = tmp_path / "tz.db"
        r = IdentityResolver(
            db_path,
            identity_entries("kyivuser@telegram:222333", kyivuser={"timezone": "Europe/Kyiv"}),
        )
        await r.ensure_table()
        await r.seed_from_config()
        assert await r.get_timezone("kyivuser") == "Europe/Kyiv"

    async def test_unknown_user_has_no_timezone(self, resolver):
        assert await resolver.get_timezone("nobody") == ""


class TestIdentityCredentialsStayOutOfTheProfile:
    async def test_profile_carries_no_credential_field(self, resolver):
        from pincer.db.session import session_scope
        from pincer.repositories.identity import IdentityCredentialRepository

        uid = await resolver.resolve(ChannelType.TELEGRAM, "12345")
        store = resolver._store
        async with session_scope(store._url) as session:
            credentials = IdentityCredentialRepository(session)
            await credentials.set_password(uid, "$argon2id$secret-hash", now="2026-10-10T12:00:00+00:00")
            await credentials.set_api_key(
                uid, api_key_hash="secret-key-hash", prefix="pnc_abcd", last4="wxyz", now="2026-10-10T12:00:00+00:00"
            )

        for view in (await store.profile(uid), await store.profile_with_channels(uid), *await store.list_profiles()):
            assert not any("password" in key or "api_key" in key or "token" in key for key in view)
            assert "secret" not in repr(view)


# ── PINCER_IDENTITY_MANAGEMENT (#348) ────────────────────────────────


async def _boot(db_path, *people: str, mode: str = "update", **profiles) -> IdentityResolver:
    """One start of the app: seed and clean up the way `rebuild_identity_map` does."""
    r = IdentityResolver(db_path, identity_entries(*people, **profiles), mode)
    await r.ensure_table()
    await r.cleanup_phones()
    await r.seed_from_config()
    await r.cleanup()
    await r.refresh_gate()
    r.mark_seeding_complete()
    return r


@pytest.mark.asyncio
class TestUpdateMode:
    async def test_a_person_removed_from_the_toml_survives_a_restart(self, tmp_path):
        db = tmp_path / "update.db"
        await _boot(db, "alice@telegram:1", "bob@telegram:2")

        r = await _boot(db, "alice@telegram:1")

        assert await r.find(ChannelType.TELEGRAM, 2) == "bob"
        assert not await r.is_guest(ChannelType.TELEGRAM, 2)
        assert (await r._store.profile("bob"))["source"] == "config"

    async def test_changed_fields_are_overwritten_and_omitted_ones_kept(self, tmp_path):
        db = tmp_path / "update_fields.db"
        await _boot(
            db, "alice@telegram:1", alice={"display_name": "Alice", "email": "a@example.com", "timezone": "UTC"}
        )

        r = await _boot(db, "alice@telegram:1", alice={"display_name": "Alice B.", "email": "b@example.com"})

        profile = await r._store.profile("alice")
        assert (profile["display_name"], profile["email"], profile["timezone"]) == ("Alice B.", "b@example.com", "UTC")

    async def test_a_removed_channel_is_unlinked_and_a_new_one_linked(self, tmp_path):
        db = tmp_path / "update_channels.db"
        await _boot(db, "alice@telegram:1=slack:U1", "bob@telegram:2")

        r = await _boot(db, "alice@telegram:1=signal:4911")

        assert await r.get_all_channels("alice") == {ChannelType.TELEGRAM: "1", ChannelType.SIGNAL: "4911"}
        assert await r.find(ChannelType.SLACK, "U1") is None
        assert await r.find(ChannelType.TELEGRAM, 2) == "bob"  # not listed: untouched

    async def test_a_lid_learned_at_runtime_is_kept(self, tmp_path):
        db = tmp_path / "update_lid.db"
        r = await _boot(db, f"tom@whatsapp:{TOM_PHONE}=telegram:111", "ann@slack:U1=whatsapp:4999")
        await r.link_if_new("tom", ChannelType.WHATSAPP, TOM_LID)
        await r.link_if_new("ann", ChannelType.WHATSAPP, "123456789000001")  # ann's runtime LID

        # Telegram resolves, so the whitelist is not empty and cleanup runs:
        # tom's LID survives only through the keep for his unresolved phone.
        down = {ChannelType.WHATSAPP: _StubChannel(error=RuntimeError("not connected"))}
        r2 = IdentityResolver(db, identity_entries(f"tom@whatsapp:{TOM_PHONE}=telegram:111", "ann@slack:U1"), "update")
        await r2.seed_from_config(down)
        await r2.cleanup(down)

        assert await r2.find(ChannelType.WHATSAPP, TOM_LID) == "tom"
        assert await r2.find(ChannelType.TELEGRAM, 111) == "tom"
        # ann dropped WhatsApp from her TOML list: her LID goes with it.
        assert await r2.find(ChannelType.WHATSAPP, "123456789000001") is None

    async def test_cli_identities_and_unlisted_links_are_untouched(self, tmp_path):
        db = tmp_path / "update_cli.db"
        r = await _boot(db, "alice@telegram:1")
        await r._store.create_profile("carol", channels=[("telegram", "3")])

        r = await _boot(db, "alice@telegram:1")

        assert await r.find(ChannelType.TELEGRAM, 3) == "carol"


@pytest.mark.asyncio
class TestSyncMode:
    async def test_a_person_removed_from_the_toml_is_deleted(self, tmp_path):
        db = tmp_path / "sync.db"
        await _boot(db, "alice@telegram:1", "bob@telegram:2", mode="sync")

        r = await _boot(db, "alice@telegram:1", mode="sync")

        assert await r._store.profile("bob") is None
        assert await r.is_guest(ChannelType.TELEGRAM, 2)

    async def test_a_cli_identity_is_kept(self, tmp_path):
        db = tmp_path / "sync_cli.db"
        r = await _boot(db, "alice@telegram:1", mode="sync")
        await r._store.create_profile("carol", channels=[("telegram", "3")])

        r = await _boot(db, "alice@telegram:1", mode="sync")

        assert await r.find(ChannelType.TELEGRAM, 3) == "carol"
        assert (await r._store.profile("carol"))["source"] == "cli"

    async def test_a_cli_identity_the_toml_lists_becomes_a_config_one(self, tmp_path):
        db = tmp_path / "sync_adopt.db"
        r = await _boot(db, "alice@telegram:1", mode="sync")
        await r._store.create_profile("carol", channels=[("telegram", "3")])

        r = await _boot(db, "alice@telegram:1", "carol@telegram:3", mode="sync")
        assert (await r._store.profile("carol"))["source"] == "config"

        r = await _boot(db, "alice@telegram:1", mode="sync")
        assert await r._store.profile("carol") is None


@pytest.mark.asyncio
class TestClionlyMode:
    async def test_the_gate_is_on_with_an_empty_database(self, tmp_path):
        r = await _boot(tmp_path / "clionly.db", mode="clionly")
        assert await r.gated()
        assert await r.is_guest(ChannelType.TELEGRAM, 1)

    async def test_seeding_and_cleanup_do_nothing(self, tmp_path):
        db = tmp_path / "clionly_noop.db"
        r = await _boot(db, "alice@telegram:1", mode="update")
        await r._store.update_profile("alice", {"display_name": "Changed by hand"})

        # clionly hands the resolver no entries (see load_identity_map).
        r = await _boot(db, mode="clionly")

        assert await r.find(ChannelType.TELEGRAM, 1) == "alice"
        assert (await r._store.profile("alice"))["display_name"] == "Changed by hand"


@pytest.mark.asyncio
class TestEntryWithoutChannels:
    """A TOML person with no [[channels]] — a web chat or API-only user."""

    @pytest.mark.parametrize("mode", ["sync", "update"])
    async def test_is_seeded_with_its_fields_and_phones(self, tmp_path, mode):
        r = await _boot(
            tmp_path / f"web_{mode}.db",
            "web@",
            mode=mode,
            web={"display_name": "Web User", "email": "web@example.com", "phones": ["+4915112345678"]},
        )

        profile = await r._store.profile("web")
        assert profile is not None
        assert (profile["display_name"], profile["email"], profile["source"]) == (
            "Web User",
            "web@example.com",
            "config",
        )
        assert profile["preferred_channel"] is None
        assert await r._store.user_for_confirmed_phone("+4915112345678") == "web"

    async def test_keeps_a_configured_preferred_channel(self, tmp_path):
        r = await _boot(tmp_path / "web_preferred.db", "web@", web={"preferred_channel": "web"})

        assert (await r._store.profile("web"))["preferred_channel"] == "web"

    @pytest.mark.parametrize("mode", ["sync", "update"])
    async def test_survives_restarts_without_a_credential(self, tmp_path, mode):
        db = tmp_path / f"web_restart_{mode}.db"
        await _boot(db, "web@", mode=mode)

        r = await _boot(db, "web@", mode=mode)

        assert await r._store.profile("web") is not None

    @pytest.mark.parametrize("mode", ["sync", "update"])
    async def test_keeps_the_links_stored_for_it(self, tmp_path, mode):
        db = tmp_path / f"web_links_{mode}.db"
        r = await _boot(db, "alice@telegram:1", "web@", mode=mode)
        assert await r._store.add_channel("web", "telegram", "9")

        r = await _boot(db, "alice@telegram:1", "web@", mode=mode)

        assert await r.find(ChannelType.TELEGRAM, 9) == "web"
        assert await r.find(ChannelType.TELEGRAM, 1) == "alice"

    async def test_a_toml_of_only_such_entries_still_cleans_up_in_sync(self, tmp_path):
        db = tmp_path / "web_only_sync.db"
        await _boot(db, "alice@telegram:1", "web@", mode="sync")

        r = await _boot(db, "web@", mode="sync")

        assert await r._store.profile("alice") is None
        assert await r.find(ChannelType.TELEGRAM, 1) is None
        assert await r._store.profile("web") is not None

    async def test_an_unresolvable_channel_entry_still_skips_cleanup(self, tmp_path, caplog):
        db = tmp_path / "web_guard.db"
        await _boot(db, "alice@telegram:1", "bob@telegram:2", mode="sync")

        down = {ChannelType.TELEGRAM: _StubChannel(error=RuntimeError("not connected"))}
        r = IdentityResolver(db, identity_entries("alice@telegram:1", "web@"), "sync")
        await r.ensure_table()
        # The failed telegram lookup leaves alice's pair unresolved; with no
        # stored telegram link to keep for her, the whitelist would be empty.
        await r._store.unlink_channel("alice", "telegram", "1")
        await r.cleanup(down)

        assert await r._store.profile("bob") is not None

    async def test_a_listed_identity_left_without_links_is_kept_in_sync(self, tmp_path):
        """A listed person whose pair now belongs to a CLI identity (and so is
        refused them) loses every link, but the TOML still lists them."""
        db = tmp_path / "listed_unlinked.db"
        r = await _boot(db, "alice@telegram:1", mode="sync")
        await r._store.unlink_channel("alice", "telegram", "1")
        await r._store.create_profile("carol", channels=[("telegram", "1")])

        r = await _boot(db, "alice@telegram:1", mode="sync")

        assert await r._store.profile("alice") is not None
        assert await r.find(ChannelType.TELEGRAM, 1) == "carol"

    async def test_turns_the_guest_gate_on(self, tmp_path):
        r = await _boot(tmp_path / "web_gate.db", "web@")

        assert await r.gated()
        assert await r.is_guest(ChannelType.TELEGRAM, 1)


@pytest.mark.asyncio
class TestDatabaseRosterGate:
    async def test_a_database_roster_gates_without_a_toml(self, tmp_path, monkeypatch):
        monkeypatch.setattr(IdentityResolver, "_ROSTER_TTL", 0.0)
        r = await _boot(tmp_path / "roster.db")
        assert not await r.gated()
        await r.resolve(ChannelType.TELEGRAM, 99)  # an auto identity is no roster
        assert not await r.gated()

        await r._store.create_profile("alice", channels=[("telegram", "1")])

        assert await r.gated()  # no restart
        assert await r.is_guest(ChannelType.TELEGRAM, 2)
        assert not await r.is_guest(ChannelType.TELEGRAM, 1)

        # Switching the last person off makes them a guest; it does not open the gate.
        await r._store.set_active("alice", False)
        assert await r.gated()
        assert await r.is_guest(ChannelType.TELEGRAM, 1)
        assert await r.is_guest(ChannelType.TELEGRAM, 2)

    async def test_the_gate_fails_closed_while_the_database_cannot_be_read(self, tmp_path, monkeypatch):
        r = await _boot(tmp_path / "roster_down.db")
        monkeypatch.setattr(IdentityResolver, "_ROSTER_TTL", 0.0)

        async def down():
            raise RuntimeError("database unreachable")

        monkeypatch.setattr(r._store, "has_roster", down)
        assert await r.gated()
        assert r._roster_checked is None  # not cached: asked again next time

        monkeypatch.undo()
        assert not await r.gated()

    async def test_the_answer_is_cached_for_a_few_seconds(self, tmp_path):
        r = await _boot(tmp_path / "roster_cache.db")
        await r._store.create_profile("alice", channels=[("telegram", "1")])
        assert not await r.gated()  # still the answer from the boot
        await r.refresh_gate()
        assert await r.gated()


@pytest.mark.asyncio
class TestDeactivation:
    async def test_find_and_is_guest_flip_at_once(self, tmp_path):
        r = await _boot(tmp_path / "deactivate.db", "alice@telegram:1=whatsapp:4911")
        assert await r.find(ChannelType.TELEGRAM, 1) == "alice"

        await r._store.set_active("alice", False)

        assert await r.find(ChannelType.TELEGRAM, 1) is None
        assert await r.find(ChannelType.WHATSAPP, "4911") is None
        assert await r.is_guest(ChannelType.TELEGRAM, 1)
        assert not await r.is_active("alice")

        await r._store.set_active("alice", True)
        assert await r.find(ChannelType.TELEGRAM, 1) == "alice"
        assert not await r.is_guest(ChannelType.TELEGRAM, 1)

    async def test_resolve_does_not_recreate_or_relink(self, tmp_path):
        db = tmp_path / "deactivate_resolve.db"
        r = IdentityResolver(db)
        await r.ensure_table()
        uid = await r.resolve(ChannelType.TELEGRAM, 1)
        await r._store.set_active(uid, False)

        assert await r.resolve(ChannelType.TELEGRAM, 1) == "telegram:1"
        await r.link_if_new("someone_else", ChannelType.TELEGRAM, 1)
        assert await r._store.owner_any("telegram", "1") == (uid, False)
        assert len(await r._store.list_profiles()) == 1

    async def test_a_listed_but_unstored_channel_of_an_inactive_person_is_not_linked(self, tmp_path):
        db = tmp_path / "deactivate_config.db"
        r = await _boot(db, "alice@telegram:1")
        await r._store.set_active("alice", False)

        r = IdentityResolver(db, identity_entries("alice@telegram:1=slack:U1"))
        assert await r.find(ChannelType.SLACK, "U1") is None
        assert await r._store.owner_any("slack", "U1") is None

    async def test_seeding_does_not_reactivate(self, tmp_path):
        db = tmp_path / "deactivate_seed.db"
        r = await _boot(db, "alice@telegram:1", alice={"display_name": "Alice"})
        await r._store.set_active("alice", False)

        r = await _boot(db, "alice@telegram:1=slack:U1", alice={"display_name": "Alice B."})

        profile = await r._store.profile("alice")
        assert (profile["active"], profile["display_name"]) == (False, "Alice B.")
        assert await r.is_guest(ChannelType.TELEGRAM, 1)
        assert await r._store.owner_any("slack", "U1") == ("alice", False)

    async def test_no_proactive_channel_for_an_inactive_identity(self, tmp_path):
        r = await _boot(tmp_path / "deactivate_proactive.db", "alice@telegram:1")
        await r._store.set_active("alice", False)
        with pytest.raises(ValueError, match="deactivated"):
            await r.get_preferred_channel("alice")


@pytest.mark.asyncio
class TestReviewFixes:
    async def test_sync_with_an_empty_toml_removes_config_identities(self, tmp_path, caplog):
        db = tmp_path / "sync_empty.db"
        r = await _boot(db, "alice@telegram:1", mode="sync")
        await r._store.create_profile("carol", channels=[("telegram", "3")])
        stranger = await r.resolve(ChannelType.SLACK, "U9")

        with caplog.at_level("WARNING", logger="pincer.core.identity"):
            r = await _boot(db, mode="sync")

        assert await r._store.profile("alice") is None
        assert await r.find(ChannelType.TELEGRAM, 3) == "carol"
        assert await r.find(ChannelType.SLACK, "U9") == stranger
        assert "lists nobody" in caplog.text

    async def test_update_with_an_empty_toml_warns_about_leftover_config_identities(self, tmp_path, caplog):
        db = tmp_path / "update_empty.db"
        await _boot(db, "alice@telegram:1")

        with caplog.at_level("WARNING", logger="pincer.core.identity"):
            r = await _boot(db)

        assert await r.find(ChannelType.TELEGRAM, 1) == "alice"
        assert await r.gated()
        assert "earlier config are still in the database (alice)" in caplog.text

    async def test_a_toml_entry_does_not_adopt_a_cli_identity_as_a_rename(self, tmp_path, caplog):
        db = tmp_path / "no_adopt.db"
        r = IdentityResolver(db)
        await r.ensure_table()
        await r._store.create_profile("alice_cli", channels=[("telegram", "1")])

        with caplog.at_level("ERROR", logger="pincer.core.identity"):
            r = await _boot(db, "alice@telegram:1=slack:U1", mode="sync")

        cli = await r._store.profile("alice_cli")
        assert cli["source"] == "cli"
        assert await r.find(ChannelType.TELEGRAM, 1) == "alice_cli"
        assert await r.find(ChannelType.SLACK, "U1") == "alice"
        assert "already belongs to 'alice_cli'" in caplog.text

    async def test_update_prunes_the_phones_of_a_renamed_entry(self, tmp_path):
        db = tmp_path / "rename_phones.db"
        await _boot(db, "bob@telegram:1", bob={"phones": ["+4915100000001"]})
        r = await _boot(db, "bob2@telegram:1", bob2={"phones": ["+4915100000001"]})
        assert await r._store.user_for_confirmed_phone("+4915100000001") == "bob"

        r = await _boot(db, "bob2@telegram:1")

        assert await r._store.user_for_confirmed_phone("+4915100000001") is None

    async def test_no_link_to_a_stand_in_or_deactivated_id(self, tmp_path):
        r = IdentityResolver(tmp_path / "no_orphans.db")
        await r.ensure_table()
        uid = await r.resolve(ChannelType.WHATSAPP, "111")
        await r._store.set_active(uid, False)

        await r.link_if_new("whatsapp:111", ChannelType.WHATSAPP, "4911")
        await r.link_if_new(uid, ChannelType.WHATSAPP, "4912")

        assert await r._store.owner_any("whatsapp", "4911") is None
        assert await r._store.owner_any("whatsapp", "4912") is None

    async def test_middleware_treats_a_deactivated_sender_as_unknown(self, tmp_path):
        from pincer.channels.base import IncomingMessage
        from pincer.channels.middleware import IdentityMiddleware

        r = IdentityResolver(tmp_path / "middleware.db")
        await r.ensure_table()
        uid = await r.resolve(ChannelType.WHATSAPP, "111")
        await r._store.set_active(uid, False)

        msg = IncomingMessage(
            user_id="111", channel="whatsapp", text="hi", channel_type=ChannelType.WHATSAPP, alt_user_ids=["4911"]
        )
        msg = await IdentityMiddleware(r)(msg)

        assert msg.pincer_user_id == "whatsapp:111"
        assert await r._store.owner_any("whatsapp", "4911") is None
        assert (await r._store.profile(uid))["active_channel"] is None
