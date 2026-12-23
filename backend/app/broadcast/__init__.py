# backend/app/broadcast/__init__.py
"""
AEGIS AI - Broadcast Module
Complete OBS integration layer for live esports production.
Scene management, source control, transitions, audio mixing,
replay system, and recording management.

DORMANT (Phase 45 audit): zero production callers outside this package
and its tests — the live director path does not import these managers.
obs_client.OBSClient is the canonical OBS client if/when wired.
"""

from .obs_client import OBSClient, OBSConfig, ConnectionState
from .scene_manager import SceneManager, Scene, SceneItem
from .source_manager import SourceManager, Source, SourceType
from .transition_controller import TransitionController, Transition, TransitionType
from .audio_mixer import AudioMixer, AudioSource, AudioChannel
from .replay_controller import ReplayController, ReplayClip
from .recording_manager import RecordingManager, Recording, RecordingStatus

__all__ = [
    "OBSClient", "OBSConfig", "ConnectionState",
    "SceneManager", "Scene", "SceneItem",
    "SourceManager", "Source", "SourceType",
    "TransitionController", "Transition", "TransitionType",
    "AudioMixer", "AudioSource", "AudioChannel",
    "ReplayController", "ReplayClip",
    "RecordingManager", "Recording", "RecordingStatus",
]