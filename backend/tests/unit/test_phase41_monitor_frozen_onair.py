"""
Phase 41 Batch 3C — L-1 frozen-feed exclusion + M-1 residual.

L-1: a stale_frames/no_signal feed is throttled to a 1-in-N recheck
cadence instead of consuming sampler cycles every round-robin turn;
skipped turns do not consume a batch slot (healthy feeds fill the
batch); a recheck probe that finds the frame still frozen runs no
readers and emits nothing, so a frozen feed cannot feed stale facts
into director decisions; the first fresh frame resumes normal
sampling and emission. Healthy feeds are sampled every tick
throughout.

M-1 residual: the on-air provider is fail-closed once a slot is
known — raising/invalid keeps the last-known slot excluded, a valid
None clears it — and exclusion is enforced at sampling time, so a
director switch applies on the next tick for explicitly-added feeds
too, not only at adoption/grabber-sync.

Synthetic frames + fake readers only; no network, no secrets.
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

import numpy as np
import pytest

from app.vision.capture.config import CaptureConfig
from app.vision.capture.feed_health_monitor import (
    MonitorFeedState,
    MultiFeedHealthTracker,
)
from app.vision.capture.frame_grabber import CapturedFrame, FrameSource
from app.vision.detectors.killfeed import KillFeedEntry
from app.vision.multi_feed_monitor import (
    FeedReaderBundle,
    FeedSourceSpec,
    MultiFeedMonitorService,
    build_multi_feed_monitor,
    resolve_frozen_recheck_every,
)

W, H = 320, 180


class StubIngest:
    def __init__(self):
        self.events = []

    async def __call__(self, event):
        self.events.append(event)
        return f"stub-{len(self.events)}"

    def kills(self):
        return [e for e in self.events if e.event_type == "kill"]


class FakeClock:
    def __init__(self, start=1000.0):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def make_frame(frame_id=0, kill=False, seed=0):
    img = np.zeros((H, W, 3), np.uint8)
    img[:, :] = (seed % 50, 0, 0)
    if kill:
        img[10:40, 10:120] = (255, 255, 255)
    return CapturedFrame(
        frame_id=frame_id, source_id="synthetic",
        source_type=FrameSource.ADB_DEVICE, image=img,
        width=W, height=H,
    )


class FakeKillfeedReader:
    """One fixed entry (per-slot killer) when the marker is visible."""

    name = "killfeed"

    def __init__(self, killer="Alpha"):
        self.killer = killer
        self.reads = 0

    def read_entries(self, image):
        self.reads += 1
        if float(image[10:40, 10:120].mean()) > 100.0:
            return [KillFeedEntry(
                killer=self.killer, victim="Bravo", event_type="kill",
                confidence=92.0, raw_text=f"{self.killer} Bravo",
                is_valid=True,
            )]
        return []


class FrameHolder:
    def __init__(self, frame=None):
        self.frame = frame
        self.calls = 0

    def __call__(self):
        self.calls += 1
        return self.frame


class FlakyFrameHolder(FrameHolder):
    """FrameHolder whose provider raises while ``raises`` is set."""

    def __init__(self, frame=None):
        super().__init__(frame)
        self.raises = False

    def __call__(self):
        self.calls += 1
        if self.raises:
            raise RuntimeError("provider exploded")
        return self.frame


def make_config(**kw):
    recheck_every = kw.pop("monitor_frozen_recheck_every", None)
    kw.setdefault("backend", "none")
    kw.setdefault("monitor_tick_s", 0.05)
    kw.setdefault("monitor_batch_size", 4)
    kw.setdefault("monitor_stale_after_s", 6.0)
    kw.setdefault("monitor_no_signal_after_s", 6.0)
    kw.setdefault("monitor_vote_window", 3)
    kw.setdefault("monitor_vote_threshold", 2)
    kw.setdefault("monitor_dedup_ttl_s", 30.0)
    cfg = CaptureConfig(**kw)
    if recheck_every is not None:
        # Resolved via the _cfg_int attribute seam (no CaptureConfig
        # field yet, same pattern as monitor_force_parse_every).
        cfg.monitor_frozen_recheck_every = recheck_every
    return cfg


def make_service(ingest, clock, readers_by_slot, config=None, **kw):
    return MultiFeedMonitorService(
        ingest=ingest, config=config or make_config(),
        match_id="m-test", clock=clock,
        detector_factory=lambda slot, sid: readers_by_slot[slot],
        **kw,
    )


def kill_bundle(killer="Alpha"):
    return FeedReaderBundle(killfeed=FakeKillfeedReader(killer))


# ---------------------------------------------------------------------------
# L-1: frozen feed throttled + excluded from emission, healthy unaffected
# ---------------------------------------------------------------------------

@pytest.mark.vision
class TestFrozenFeedExclusion:
    async def test_frozen_feed_skipped_at_recheck_cadence_healthy_unaffected(self):
        clock = FakeClock()
        ingest = StubIngest()
        frozen_reader = FakeKillfeedReader("Frozen")
        svc = make_service(ingest, clock, {
            3: FeedReaderBundle(killfeed=frozen_reader),
            5: kill_bundle("Healthy"),
        })
        frozen = FrameHolder(make_frame(0, kill=True, seed=7))
        healthy = FrameHolder(make_frame(0, kill=False, seed=1))
        svc.add_feed(FeedSourceSpec(3, "aegis-observer-slot-03", frozen))
        svc.add_feed(FeedSourceSpec(5, "aegis-observer-slot-05", healthy))

        # t=1000: both sampled; frozen kill seen once (vote pending).
        assert await svc.run_tick() == 2
        assert ingest.kills() == []

        # The frozen feed's content ages past the stale window while
        # the healthy feed keeps changing.
        clock.advance(7.0)
        seed = 1
        for tick in range(1, 6):
            seed += 1
            healthy.frame = make_frame(tick, kill=False, seed=seed)
            clock.advance(0.5)
            sampled = await svc.run_tick()
            # Probe ticks sample both feeds; skip ticks sample only
            # the healthy one (the frozen turn consumes no slot).
            assert sampled == (2 if tick in (1, 5) else 1)
            # Healthy feed sampled on EVERY tick, whatever the frozen
            # feed does.
            assert healthy.calls == 1 + tick
            # The frozen kill never confirms from frozen pixels: no
            # event reaches ingest (director decisions) at any tick.
            assert ingest.kills() == []

        # Frozen provider consulted only on recheck probes (ticks 1
        # and 5 of the throttled turns), skipped on turns 2-4.
        assert frozen.calls == 1 + 2
        status = svc.status()
        rec = status["feeds"]["aegis-observer-slot-03"]
        assert rec["state"] == "stale_frames"
        assert rec["throttled"] is True
        assert rec["frozen_skips"] == 3
        assert rec["frozen_suppressed_samples"] == 2
        assert status["sampler"]["frozen_recheck_every"] == 4
        assert status["sampler"]["frozen_skips"] == 3
        assert status["sampler"]["feeds_throttled"] == 1
        good = status["feeds"]["aegis-observer-slot-05"]
        assert good["state"] == "ok"
        assert good["frozen_skips"] == 0

    async def test_frozen_feed_recovers_on_fresh_frame_and_emits(self):
        clock = FakeClock()
        ingest = StubIngest()
        svc = make_service(ingest, clock, {
            3: kill_bundle("Frozen"), 5: kill_bundle("Healthy"),
        })
        frozen = FrameHolder(make_frame(0, kill=True, seed=7))
        healthy = FrameHolder(make_frame(0, kill=False, seed=1))
        svc.add_feed(FeedSourceSpec(3, "aegis-observer-slot-03", frozen))
        svc.add_feed(FeedSourceSpec(5, "aegis-observer-slot-05", healthy))
        await svc.run_tick()  # vote sighting 1 from the then-fresh frame
        clock.advance(7.0)
        healthy.frame = make_frame(1, kill=False, seed=2)
        await svc.run_tick()  # recheck probe: still frozen, suppressed
        assert ingest.kills() == []

        # Feed unfreezes mid-fight (fresh content, kill still up).
        # Recovery is detected at the next due recheck — bounded by
        # the cadence, not blind — and that fresh sample runs the
        # readers and confirms the vote.
        frozen.frame = make_frame(2, kill=True, seed=8)
        for tick in range(4):
            healthy.frame = make_frame(2 + tick, kill=False, seed=3 + tick)
            clock.advance(0.5)
            await svc.run_tick()
        kills = ingest.kills()
        assert len(kills) == 1
        assert kills[0].payload["observer_slot"] == 3
        rec = svc.status()["feeds"]["aegis-observer-slot-03"]
        assert rec["state"] == "ok"
        assert rec["throttled"] is False

    async def test_skipped_frozen_feed_does_not_consume_batch_slot(self):
        clock = FakeClock()
        ingest = StubIngest()
        svc = make_service(
            ingest, clock,
            {3: kill_bundle(), 5: kill_bundle(), 7: kill_bundle()},
            config=make_config(monitor_batch_size=2),
        )
        frozen = FrameHolder(make_frame(0, kill=True, seed=7))
        healthy_a = FrameHolder(make_frame(0, kill=False, seed=1))
        healthy_b = FrameHolder(make_frame(0, kill=False, seed=2))
        svc.add_feed(FeedSourceSpec(3, "aegis-observer-slot-03", frozen))
        svc.add_feed(FeedSourceSpec(5, "aegis-observer-slot-05", healthy_a))
        svc.add_feed(FeedSourceSpec(7, "aegis-observer-slot-07", healthy_b))
        await svc.sample_feed_once("aegis-observer-slot-03")
        clock.advance(7.0)
        healthy_a.frame = make_frame(1, kill=False, seed=3)
        healthy_b.frame = make_frame(1, kill=False, seed=4)
        # Probe tick: frozen recheck + one healthy fill the batch.
        assert await svc.run_tick() == 2
        frozen_calls = frozen.calls
        healthy_calls = (healthy_a.calls, healthy_b.calls)
        # Next tick the frozen feed is in the scan path but skipped,
        # and the batch still fills with BOTH healthy feeds.
        healthy_a.frame = make_frame(2, kill=False, seed=5)
        healthy_b.frame = make_frame(2, kill=False, seed=6)
        clock.advance(0.5)
        assert await svc.run_tick() == 2
        assert frozen.calls == frozen_calls
        assert (healthy_a.calls, healthy_b.calls) == (
            healthy_calls[0] + 1, healthy_calls[1] + 1,
        )
        assert ingest.kills() == []

    async def test_no_signal_feed_throttled_after_grace_then_recovers(self):
        clock = FakeClock()
        ingest = StubIngest()
        svc = make_service(ingest, clock, {
            3: kill_bundle("Late"), 5: kill_bundle("Healthy"),
        })
        silent = FrameHolder(None)
        healthy = FrameHolder(make_frame(0, kill=False, seed=1))
        svc.add_feed(FeedSourceSpec(3, "aegis-observer-slot-03", silent))
        svc.add_feed(FeedSourceSpec(5, "aegis-observer-slot-05", healthy))

        await svc.run_tick()              # t=1000 first empty sample
        clock.advance(3.0)
        healthy.frame = make_frame(1, kill=False, seed=2)
        await svc.run_tick()              # still in the connect grace
        assert silent.calls == 2

        clock.advance(4.0)                # silent past no-signal window
        healthy.frame = make_frame(2, kill=False, seed=3)
        await svc.run_tick()              # recheck probe, still silent
        assert silent.calls == 3
        for tick in range(3):             # skipped turns
            healthy.frame = make_frame(3 + tick, kill=False, seed=4 + tick)
            clock.advance(0.5)
            await svc.run_tick()
        assert silent.calls == 3
        rec = svc.status()["feeds"]["aegis-observer-slot-03"]
        assert rec["state"] == "no_signal"
        assert rec["frozen_skips"] == 3
        assert rec["frozen_suppressed_samples"] == 1
        assert healthy.calls == 6         # healthy never throttled

        # Signal returns: next due recheck samples it normally.
        silent.frame = make_frame(9, kill=True, seed=9)
        healthy.frame = make_frame(9, kill=False, seed=9)
        clock.advance(0.5)
        await svc.run_tick()
        assert silent.calls == 4
        assert ingest.kills() == []       # vote sighting 1
        silent.frame = make_frame(10, kill=True, seed=10)
        healthy.frame = make_frame(10, kill=False, seed=10)
        clock.advance(0.5)
        await svc.run_tick()
        kills = ingest.kills()
        assert len(kills) == 1
        assert kills[0].payload["observer_slot"] == 3

    async def test_transient_provider_error_does_not_reopen_frozen_emission(self):
        # Regression (QA Batch 3C Defect 1): fresh kill vote 1 ->
        # stale -> recheck suppressed -> provider raises once on the
        # due recheck -> next tick the same frozen frame must STILL
        # be suppressed. The scheduling throttle exempts erroring
        # feeds; suppression must not.
        clock = FakeClock()
        ingest = StubIngest()
        reader = FakeKillfeedReader("Frozen")
        svc = make_service(ingest, clock, {
            3: FeedReaderBundle(killfeed=reader),
        })
        frozen = FlakyFrameHolder(make_frame(0, kill=True, seed=7))
        svc.add_feed(FeedSourceSpec(3, "aegis-observer-slot-03", frozen))
        assert await svc.run_tick() == 1   # vote sighting 1, fresh
        assert reader.reads == 1
        assert ingest.kills() == []

        clock.advance(7.0)                 # content now stale
        assert await svc.run_tick() == 1   # recheck probe, suppressed
        assert ingest.kills() == []
        for _ in range(3):                 # skipped turns 2-4
            clock.advance(0.5)
            assert await svc.run_tick() == 0
        assert frozen.calls == 2

        frozen.raises = True               # due recheck raises once
        clock.advance(0.5)
        assert await svc.run_tick() == 1
        assert frozen.calls == 3
        assert ingest.kills() == []
        rec = svc.status()["feeds"]["aegis-observer-slot-03"]
        assert rec["state"] == "error"
        # Scheduling exemption only: not throttled while erroring...
        assert rec["throttled"] is False

        frozen.raises = False              # same frozen pixels again
        clock.advance(0.5)
        assert await svc.run_tick() == 1   # sampled (error exemption)
        # ...but suppression still applies: no reader run, no vote
        # confirmation, no kill from frozen pixels.
        assert reader.reads == 1
        assert ingest.kills() == []
        rec = svc.status()["feeds"]["aegis-observer-slot-03"]
        assert rec["state"] == "stale_frames"
        assert rec["frozen_suppressed_samples"] == 2

        # The error did not reset the frozen cadence: the next
        # turns are skips again, not an immediate extra recheck.
        for _ in range(3):
            clock.advance(0.5)
            assert await svc.run_tick() == 0
        assert frozen.calls == 4
        clock.advance(0.5)
        assert await svc.run_tick() == 1   # due probe, still frozen
        assert ingest.kills() == []

        # Recovery: a fresh frame resumes emission immediately.
        frozen.frame = make_frame(9, kill=True, seed=8)
        clock.advance(0.5)
        emitted = await svc.sample_feed_once("aegis-observer-slot-03")
        assert len(emitted) == 1
        assert len(ingest.kills()) == 1

    async def test_recheck_every_one_disables_scheduling_throttle_only(self):
        # <= 1 disables the scheduling throttle (every turn samples)
        # but NOT stale-content suppression, which is a safety
        # invariant: the frozen kill still never emits.
        clock = FakeClock()
        ingest = StubIngest()
        cfg = make_config(monitor_frozen_recheck_every=1)
        assert resolve_frozen_recheck_every(cfg) == 1
        svc = make_service(ingest, clock, {3: kill_bundle()}, config=cfg)
        frozen = FrameHolder(make_frame(0, kill=True, seed=7))
        svc.add_feed(FeedSourceSpec(3, "aegis-observer-slot-03", frozen))
        await svc.run_tick()               # vote sighting 1, fresh
        clock.advance(7.0)
        for _ in range(3):
            clock.advance(0.5)
            assert await svc.run_tick() == 1   # sampled every turn
        assert frozen.calls == 4
        assert ingest.kills() == []        # suppression remains
        rec = svc.status()["feeds"]["aegis-observer-slot-03"]
        assert rec["frozen_skips"] == 0
        assert rec["frozen_suppressed_samples"] == 3


@pytest.mark.vision
class TestShouldThrottle:
    def test_never_sampled_and_connect_grace_not_throttled(self):
        health = MultiFeedHealthTracker(
            stale_after_s=6.0, no_signal_after_s=6.0)
        health.register_feed("s3", 3)
        health.set_running("s3", True)
        assert health.should_throttle("s3", 1000.0) is False
        health.record_sample_start("s3", 1000.0)
        health.record_no_frame("s3", 1000.0)
        assert health.should_throttle("s3", 1005.0) is False
        assert health.should_throttle("s3", 1006.0) is True

    def test_error_feed_not_throttled(self):
        health = MultiFeedHealthTracker(
            stale_after_s=6.0, no_signal_after_s=6.0)
        health.register_feed("s3", 3)
        health.set_running("s3", True)
        health.record_sample_start("s3", 1000.0)
        health.record_frame("s3", "sig-a", 1000.0)
        health.record_success("s3", 1000.0)
        assert health.should_throttle("s3", 1007.0) is True   # stale
        health.record_error("s3", "provider down", 1007.0)
        assert health.should_throttle("s3", 1007.0) is False  # error

    def test_error_feed_still_suppresses_stale_content(self):
        # Suppression is separate from scheduling: the error
        # exemption in should_throttle must not leak into it.
        health = MultiFeedHealthTracker(
            stale_after_s=6.0, no_signal_after_s=6.0)
        health.register_feed("s3", 3)
        health.set_running("s3", True)
        assert health.should_suppress_stale("s3", 1000.0) is False
        health.record_sample_start("s3", 1000.0)
        health.record_frame("s3", "sig-a", 1000.0)
        health.record_success("s3", 1000.0)
        assert health.should_suppress_stale("s3", 1005.0) is False
        assert health.should_suppress_stale("s3", 1007.0) is True
        health.record_error("s3", "provider down", 1007.0)
        assert health.should_throttle("s3", 1007.0) is False
        assert health.should_suppress_stale("s3", 1007.0) is True

    def test_throttled_frozen_feed_stays_stale_between_probes(self):
        # Probe interval can exceed the no-signal window at large
        # fleet sizes; the label must not flip to no_signal while
        # probes keep delivering the same frozen frame.
        health = MultiFeedHealthTracker(
            stale_after_s=6.0, no_signal_after_s=6.0)
        health.register_feed("s3", 3)
        health.set_running("s3", True)
        health.record_sample_start("s3", 1000.0)
        health.record_frame("s3", "sig-a", 1000.0)
        health.record_success("s3", 1000.0)
        # Recheck probe at 1007: same frame, suppressed.
        health.record_sample_start("s3", 1007.0)
        assert health.record_frame("s3", "sig-a", 1007.0) is False
        health.record_frozen_suppressed("s3")
        health.record_success("s3", 1007.0)
        # 7 s after the probe the frame is older than the no-signal
        # window, but the feed is frozen, not silent.
        assert health.feed_state("s3", 1014.0) is MonitorFeedState.STALE_FRAMES
        # If nobody probes for a long stretch, silence is silence.
        assert health.feed_state("s3", 1032.0) is MonitorFeedState.NO_SIGNAL


# ---------------------------------------------------------------------------
# M-1 residual: fail-closed on-air provider + sampling-time exclusion
# ---------------------------------------------------------------------------

class MutableProvider:
    def __init__(self, slot=None):
        self.slot = slot
        self.raises = False

    def __call__(self):
        if self.raises:
            raise RuntimeError("manager exploded")
        return self.slot


@pytest.mark.vision
class TestOnAirFailClosed:
    def test_raising_provider_keeps_last_known_slot_excluded(self):
        provider = MutableProvider(slot=3)
        svc = make_service(
            StubIngest(), FakeClock(), {5: kill_bundle()},
            on_air_slot_provider=provider,
        )
        assert svc.excluded_slots == {3}
        provider.raises = True
        # Fail-closed: slot 3 stays excluded, error counted/surfaced.
        assert svc.excluded_slots == {3}
        status = svc.status()["cross_feed"]
        assert status["on_air_slot_last_known"] == 3
        assert status["on_air_provider_errors"] >= 1
        assert status["excluded_slots"] == [3]
        # A valid None (director cleared on-air) clears the cache...
        provider.raises = False
        provider.slot = None
        assert svc.excluded_slots == set()
        # ...and only then does a raising provider fail open again.
        provider.raises = True
        assert svc.excluded_slots == set()

    def test_invalid_provider_value_keeps_last_known_slot(self):
        provider = MutableProvider(slot=5)
        svc = make_service(
            StubIngest(), FakeClock(), {3: kill_bundle()},
            on_air_slot_provider=provider,
        )
        assert svc.excluded_slots == {5}
        for junk in (99, 0, "5", True):
            provider.slot = junk
            assert svc.excluded_slots == {5}, junk
        provider.slot = 3
        assert svc.excluded_slots == {3}

    async def test_director_switch_excludes_explicit_feed_at_sampling(self):
        clock = FakeClock()
        ingest = StubIngest()
        provider = MutableProvider(slot=None)
        svc = make_service(ingest, clock, {
            3: kill_bundle("Primary"), 5: kill_bundle("Observer"),
        }, on_air_slot_provider=provider)
        primary = FrameHolder(make_frame(0, kill=True, seed=1))
        observer = FrameHolder(make_frame(0, kill=True, seed=2))
        svc.add_feed(FeedSourceSpec(3, "aegis-observer-slot-03", primary))
        svc.add_feed(FeedSourceSpec(5, "aegis-observer-slot-05", observer))
        assert await svc.run_tick() == 2  # both vote sighting 1

        # Director moves on-air onto slot 3: the monitor stops
        # sampling it on the very next tick (no grabber sync needed
        # for this explicitly-added feed), even if the provider then
        # starts raising (last-known slot stays excluded).
        provider.slot = 3
        primary.frame = make_frame(1, kill=True, seed=3)
        observer.frame = make_frame(1, kill=True, seed=4)
        clock.advance(0.5)
        assert await svc.sample_feed_once("aegis-observer-slot-03") == []
        assert primary.calls == 1
        assert await svc.run_tick() == 1  # only the observer sampled
        kills = ingest.kills()
        assert len(kills) == 1
        assert kills[0].payload["observer_slot"] == 5

        provider.raises = True
        observer.frame = make_frame(2, kill=True, seed=5)
        clock.advance(0.5)
        assert await svc.run_tick() == 1
        assert primary.calls == 1

        # On-air cleared: slot 3 is an observer again and resumes.
        provider.raises = False
        provider.slot = None
        primary.frame = make_frame(3, kill=True, seed=6)
        clock.advance(0.5)
        emitted = await svc.sample_feed_once("aegis-observer-slot-03")
        assert len(emitted) == 1
        assert emitted[0].payload["observer_slot"] == 3

    async def test_return_from_on_air_exclusion_probes_immediately(self):
        # Frozen cadence resets while excluded: the first turn back
        # is a recheck probe (suppressed if still frozen), not a
        # skip carried over from before the director switch.
        clock = FakeClock()
        ingest = StubIngest()
        provider = MutableProvider(slot=None)
        svc = make_service(ingest, clock, {3: kill_bundle("Frozen")},
                           on_air_slot_provider=provider)
        frozen = FrameHolder(make_frame(0, kill=True, seed=7))
        svc.add_feed(FeedSourceSpec(3, "aegis-observer-slot-03", frozen))
        assert await svc.run_tick() == 1   # vote sighting 1, fresh
        clock.advance(7.0)
        assert await svc.run_tick() == 1   # recheck probe, suppressed
        clock.advance(0.5)
        assert await svc.run_tick() == 0   # skipped turn
        assert frozen.calls == 2

        provider.slot = 3                  # director takes it on-air
        clock.advance(0.5)
        assert await svc.run_tick() == 0   # excluded, not sampled
        assert frozen.calls == 2

        provider.slot = None               # back to observer
        clock.advance(0.5)
        assert await svc.run_tick() == 1   # immediate probe...
        assert frozen.calls == 3
        assert ingest.kills() == []        # ...still suppressed

    def test_builder_skips_explicit_feed_on_live_on_air_slot(self):
        svc = build_multi_feed_monitor(
            ingest=StubIngest(), config=make_config(), match_id="m-test",
            feeds=[
                FeedSourceSpec(3, "aegis-observer-slot-03",
                               FrameHolder(make_frame(0))),
                FeedSourceSpec(5, "aegis-observer-slot-05",
                               FrameHolder(make_frame(0))),
            ],
            on_air_slot_provider=lambda: 3,
            detector_factory=lambda slot, sid: kill_bundle(),
            clock=FakeClock(),
        )
        assert svc.feed_source_ids == ["aegis-observer-slot-05"]
