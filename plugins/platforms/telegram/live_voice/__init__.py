"""Hermes live voice: Gemini Live ears/mouth in a Telegram group call.

Modules: ``audio`` PCM conversion, ``video`` VC I420 frames to Gemini
JPEG vision intake, ``gemini_live`` the Live WebSocket
client, ``vc_bridge`` the ntgcalls group-call bridge, ``prompt`` the
small voice prompt + ask_hermes declaration, ``manager`` the state
machine Hermes drives (join/leave/status). Hermes is body and brain;
Gemini only talks.
"""
from .manager import LiveVoiceError, LiveVoiceManager, get_manager

__all__ = ["LiveVoiceError", "LiveVoiceManager", "get_manager"]
