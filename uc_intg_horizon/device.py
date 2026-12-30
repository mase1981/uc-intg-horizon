"""
Horizon device wrapper using lghorizon API with ucapi-framework.

:copyright: (c) 2025-2026 by Meir Miyara.
:license: MPL-2.0, see LICENSE for more details.
"""

from __future__ import annotations

import asyncio
import logging
import os
import ssl
import time
from datetime import datetime
from typing import Any

import json

import aiohttp
import certifi

from lghorizon import (
    COUNTRY_SETTINGS,
    LGHorizonApi,
    LGHorizonAuth,
    LGHorizonDevice as LGDevice,
    LGHorizonRunningState,
    MEDIA_KEY_CHANNEL_DOWN,
    MEDIA_KEY_CHANNEL_UP,
    MEDIA_KEY_FAST_FORWARD,
    MEDIA_KEY_PLAY_PAUSE,
    MEDIA_KEY_RECORD,
    MEDIA_KEY_REWIND,
    MEDIA_KEY_STOP,
)
from lghorizon.exceptions import LGHorizonApiUnauthorizedError
from lghorizon.helpers import make_id
from ucapi_framework.device import ExternalClientDevice, DeviceEvents

from uc_intg_horizon.config import HorizonConfig
from uc_intg_horizon.const import (
    CONNECT_RETRIES,
    CONNECT_RETRY_DELAY,
    DIGIT_ENTER_DELAY,
    DIGIT_KEY_DELAY,
    PROVIDER_TO_COUNTRY,
    RECONNECT_DELAY,
    WATCHDOG_INTERVAL,
)

_LOG = logging.getLogger(__name__)


class HorizonDevice(ExternalClientDevice):
    """Wrapper for lghorizon API using ucapi-framework ExternalClientDevice."""

    def __init__(self, device_config: HorizonConfig, **kwargs) -> None:
        super().__init__(
            device_config=device_config,
            enable_watchdog=True,
            watchdog_interval=WATCHDOG_INTERVAL,
            reconnect_delay=RECONNECT_DELAY,
            max_reconnect_attempts=0,
            **kwargs,
        )

        self._session: aiohttp.ClientSession | None = None
        self._auth: LGHorizonAuth | None = None
        self._api: LGHorizonApi | None = None
        self._lg_devices: dict[str, LGDevice] = {}
        self._token_needs_save: bool = False
        self._channels_loaded: bool = False
        self._connect_lock: asyncio.Lock = asyncio.Lock()
        self._auth_failed: bool = False
        self._background_tasks: set[asyncio.Task] = set()

        os.environ["SSL_CERT_FILE"] = certifi.where()
        os.environ["REQUESTS_CA_BUNDLE"] = certifi.where()

        self._country_code = PROVIDER_TO_COUNTRY.get(device_config.provider, "nl")
        _LOG.info(
            "HorizonDevice initialized: provider=%s, country=%s",
            device_config.provider, self._country_code,
        )

    @property
    def identifier(self) -> str:
        return self._device_config.identifier

    @property
    def name(self) -> str:
        return self._device_config.name

    @property
    def address(self) -> str | None:
        return None

    @property
    def log_id(self) -> str:
        return f"Horizon-{self._device_config.provider}"

    @property
    def devices(self) -> dict[str, LGDevice]:
        return self._lg_devices

    @property
    def config(self) -> HorizonConfig:
        return self._device_config

    @property
    def token_needs_save(self) -> bool:
        return self._token_needs_save

    @property
    def channels_loaded(self) -> bool:
        return self._channels_loaded

    @property
    def auth_failed(self) -> bool:
        """True when the provider rejected the stored credentials/token."""
        return self._auth_failed

    def mark_token_saved(self) -> None:
        self._token_needs_save = False

    def get_refreshed_token(self) -> str | None:
        if self._auth:
            return getattr(self._auth, "refresh_token", None)
        return None

    # -- ExternalClientDevice interface ----------------------------------------

    async def connect(self) -> bool:
        # Serialize concurrent connect attempts. The framework can call connect()
        # twice in quick succession (device-added + subscribe_events) while the
        # first attempt is still in flight, which would orphan a connected MQTT
        # client and leak its aiohttp session (uc-intg-vidaa v1.0.0 failure mode).
        async with self._connect_lock:
            return await super().connect()

    async def disconnect(self) -> None:
        async with self._connect_lock:
            await super().disconnect()

    async def create_client(self) -> LGHorizonApi:
        if self._country_code not in COUNTRY_SETTINGS:
            raise ValueError(f"Unsupported country code: {self._country_code}")

        if self._api or (self._session and not self._session.closed):
            _LOG.debug("Tearing down previous client before creating a new one")
            await self.disconnect_client()

        ssl_context = ssl.create_default_context(cafile=certifi.where())
        connector = aiohttp.TCPConnector(ssl=ssl_context)
        self._session = aiohttp.ClientSession(connector=connector)

        _LOG.info("Using refresh token auth for %s", self._country_code.upper())
        self._auth = LGHorizonAuth(
            websession=self._session,
            country_code=self._country_code,
            username=self._device_config.username,
            password="",
            refresh_token=self._device_config.password,
            token_refresh_callback=self._on_token_refreshed,
        )
        self._auth._use_refresh_token = True

        self._api = LGHorizonApi(auth=self._auth, profile_id="")
        return self._api

    async def connect_client(self) -> None:
        if not self._api:
            raise RuntimeError("API not initialized")

        last_err: Exception | None = None
        original_refresh_channels = self._api._refresh_channels

        for attempt in range(CONNECT_RETRIES):
            try:
                async def _deferred_channels():
                    pass

                self._api._refresh_channels = _deferred_channels
                _LOG.info("Starting lightweight initialization (channels deferred)...")

                await self._api.initialize()
                self._lg_devices = await self._api.get_devices()

                for device_id, device in self._lg_devices.items():
                    await device.set_callback(self._on_device_state_change)

                _LOG.info(
                    "Connected to Horizon API. Devices: %d. Loading channels in background...",
                    len(self._lg_devices),
                )

                self._auth_failed = False
                task = asyncio.create_task(
                    self._load_channels_background(original_refresh_channels)
                )
                self._background_tasks.add(task)
                task.add_done_callback(self._background_tasks.discard)
                return

            except LGHorizonApiUnauthorizedError as err:
                # Retrying a rejected token/password never helps and only
                # hammers the provider's auth service; stop and tell the user.
                self._auth_failed = True
                _LOG.error(
                    "[%s] Provider rejected the stored credentials/refresh token (%s). "
                    "Not retrying - run the integration setup > Update with a new "
                    "password or refresh token.",
                    self.log_id, err,
                )
                await self.disconnect_client()
                raise

            except Exception as err:
                last_err = err
                if attempt < CONNECT_RETRIES - 1:
                    _LOG.warning(
                        "[%s] Connection attempt %d/%d failed: %s, retrying in %ds",
                        self.log_id, attempt + 1, CONNECT_RETRIES, err, CONNECT_RETRY_DELAY,
                    )
                    await asyncio.sleep(CONNECT_RETRY_DELAY)

        _LOG.error("[%s] All connection attempts failed", self.log_id)
        await self.disconnect_client()
        raise last_err  # type: ignore[misc]

    async def disconnect_client(self) -> None:
        if self._api:
            try:
                await self._api.disconnect()
            except Exception as err:
                _LOG.debug("Error disconnecting API: %s", err)
            self._api = None

        if self._session and not self._session.closed:
            await self._session.close()
        self._session = None

        self._lg_devices = {}
        self._auth = None
        self._channels_loaded = False

    def check_client_connected(self) -> bool:
        return (
            self._api is not None
            and self._session is not None
            and not self._session.closed
            and bool(self._lg_devices)
        )

    # -- Token management ------------------------------------------------------

    def _on_token_refreshed(self, new_token: str) -> None:
        if not new_token or new_token == self._device_config.password:
            return
        if self._api is None:
            # Late callback from a client that was already torn down (e.g. the
            # account was updated/removed); never overwrite the stored token.
            return
        _LOG.info("Refresh token rotated by provider, persisting it")
        self._token_needs_save = True
        try:
            # Persist immediately: rotated refresh tokens may invalidate the
            # previous one, so waiting for a state update risks losing it.
            if self.update_config(password=new_token):
                self._token_needs_save = False
        except Exception as err:  # pylint: disable=broad-except
            self._device_config.password = new_token
            _LOG.warning("Failed to persist refreshed token: %s", err)

    # -- Background tasks ------------------------------------------------------

    async def _load_channels_background(self, refresh_channels_func) -> None:
        try:
            _LOG.debug("Background channel loading started...")
            await refresh_channels_func()
            # lghorizon built each box's channel map while channels were
            # deferred (empty), so hand every box the real list now.
            if self._api:
                channels = await self._api.get_profile_channels()
                for device in self._lg_devices.values():
                    await device.update_channels(channels)
            self._channels_loaded = True
            _LOG.info("Background channel loading completed")
        except Exception as err:
            _LOG.warning("Background channel loading failed: %s", err)

    # -- State callbacks -------------------------------------------------------

    async def _on_device_state_change(self, device_id: str) -> None:
        _LOG.debug("Device state changed: %s", device_id)
        state = self.get_device_state(device_id)
        horizon_state = state.get("state", "unavailable")
        if horizon_state == "ONLINE_RUNNING":
            uc_state = "PAUSED" if state.get("paused") else "PLAYING"
        elif horizon_state == "ONLINE_STANDBY":
            uc_state = "STANDBY"
        elif horizon_state == "OFFLINE":
            uc_state = "OFF"
        else:
            uc_state = "UNAVAILABLE"
        self.events.emit(DeviceEvents.UPDATE, device_id, {"state": uc_state})

    # -- Command readiness -----------------------------------------------------

    def is_ready(self, device_id: str) -> bool:
        """True when the cloud session is up and the box is known."""
        return self.check_client_connected() and device_id in self._lg_devices

    def request_reconnect(self) -> None:
        """Start a background connect if idle (used when a command arrives offline)."""
        if self._auth_failed or self._connect_lock.locked():
            return
        task = asyncio.create_task(self.connect())
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    # -- Device state ----------------------------------------------------------

    async def get_device(self, device_id: str) -> LGDevice | None:
        return self._lg_devices.get(device_id)

    def get_device_state(self, device_id: str) -> dict[str, Any]:
        device = self._lg_devices.get(device_id)
        if not device:
            return {"state": "unavailable"}

        try:
            state = device.device_state
            running_state = state.state if state else None

            result: dict[str, Any] = {
                "state": self._running_state_to_string(running_state),
                "channel": None,
                "media_title": None,
                "media_image": None,
                "start_time": None,
                "end_time": None,
                "position": None,
                "duration": None,
                "speed": None,
                "last_position_update": None,
                "paused": False,
            }

            if state:
                result["channel"] = getattr(state, "channel_name", None)
                if not result["channel"]:
                    # lghorizon's Replay state carries only the channel id
                    channel_id = getattr(state, "channel_id", None)
                    channel = (device._channels or {}).get(channel_id) if channel_id else None
                    result["channel"] = getattr(channel, "title", None)
                result["media_title"] = (
                    getattr(state, "show_title", None) or getattr(state, "title", None)
                )
                result["media_image"] = getattr(state, "image", None)
                result["start_time"] = getattr(state, "start_time", None)
                result["end_time"] = getattr(state, "end_time", None)
                result["position"] = getattr(state, "position", None)
                result["duration"] = getattr(state, "duration", None)
                result["speed"] = getattr(state, "speed", None)
                result["last_position_update"] = getattr(
                    state, "last_position_update", None
                )
                result["paused"] = getattr(state, "paused", False)

            return result

        except Exception as err:
            _LOG.error("Failed to get state for %s: %s", device_id, err)
            return {"state": "unavailable"}

    @staticmethod
    def _running_state_to_string(state: LGHorizonRunningState | None) -> str:
        if state is None:
            return "unavailable"
        if state == LGHorizonRunningState.ONLINE_RUNNING:
            return "ONLINE_RUNNING"
        if state == LGHorizonRunningState.ONLINE_STANDBY:
            return "ONLINE_STANDBY"
        if state == LGHorizonRunningState.OFFLINE:
            return "OFFLINE"
        return "unavailable"

    # -- Commands --------------------------------------------------------------

    async def power_on(self, device_id: str) -> bool:
        device = await self.get_device(device_id)
        if not device:
            return False
        try:
            await device.turn_on()
            return True
        except Exception as err:
            _LOG.error("Power ON failed for %s: %s", device_id, err)
            return False

    async def power_off(self, device_id: str) -> bool:
        device = await self.get_device(device_id)
        if not device:
            return False
        try:
            await device.turn_off()
            return True
        except Exception as err:
            _LOG.error("Power OFF failed for %s: %s", device_id, err)
            return False

    async def power_toggle(self, device_id: str) -> bool:
        device = await self.get_device(device_id)
        if not device:
            return False
        try:
            await device.send_key_to_box("Power")
            return True
        except Exception as err:
            _LOG.error("Power toggle failed for %s: %s", device_id, err)
            return False

    # Transport commands send the media key directly rather than via the
    # pyheos/lghorizon helpers, which gate the key behind the locally-tracked
    # ONLINE_RUNNING state. That state lags the box right after starting
    # playback, so gated commands are silently dropped until it catches up -
    # the cause of having to press forward/play several times.
    async def play(self, device_id: str) -> bool:
        return await self.send_key(device_id, MEDIA_KEY_PLAY_PAUSE)

    async def pause(self, device_id: str) -> bool:
        return await self.send_key(device_id, MEDIA_KEY_PLAY_PAUSE)

    async def stop(self, device_id: str) -> bool:
        return await self.send_key(device_id, MEDIA_KEY_STOP)

    async def next_channel(self, device_id: str) -> bool:
        return await self.send_key(device_id, MEDIA_KEY_CHANNEL_UP)

    async def previous_channel(self, device_id: str) -> bool:
        return await self.send_key(device_id, MEDIA_KEY_CHANNEL_DOWN)

    async def fast_forward(self, device_id: str) -> bool:
        return await self.send_key(device_id, MEDIA_KEY_FAST_FORWARD)

    async def rewind(self, device_id: str) -> bool:
        return await self.send_key(device_id, MEDIA_KEY_REWIND)

    async def record(self, device_id: str) -> bool:
        return await self.send_key(device_id, MEDIA_KEY_RECORD)

    async def seek(self, device_id: str, position_seconds: int) -> bool:
        device = await self.get_device(device_id)
        if not device:
            return False
        try:
            # lghorizon passes relativePosition to the box in milliseconds
            await device.set_player_position(int(position_seconds) * 1000)
            return True
        except Exception as err:
            _LOG.error("Seek failed for %s: %s", device_id, err)
            return False

    async def send_key(self, device_id: str, key: str) -> bool:
        device = await self.get_device(device_id)
        if not device:
            return False
        try:
            await device.send_key_to_box(key)
            return True
        except Exception as err:
            _LOG.error("Send key '%s' failed for %s: %s", key, device_id, err)
            return False

    async def set_channel(self, device_id: str, channel_name: str) -> bool:
        device = await self.get_device(device_id)
        if not device:
            return False
        try:
            channels = device._channels
            if not channels and self._api:
                channels = await self._api.get_profile_channels()
            match = [ch for ch in channels.values() if ch.title == channel_name]
            if not match:
                _LOG.error("Channel not found: %s", channel_name)
                return False
            channel = match[0]
            payload = {
                "id": make_id(8),
                "type": "CPE.pushToTV",
                "source": {
                    "clientId": device._mqtt_client.client_id,
                    "friendlyDeviceName": "Remote",
                },
                "status": {
                    "sourceType": "linear",
                    "source": {"channelId": channel.id},
                    "relativePosition": 0,
                    "speed": 1,
                },
            }
            await device._mqtt_client.publish_message(
                f"{device._auth.household_id}/{device.device_id}",
                json.dumps(payload),
            )
            return True
        except Exception as err:
            _LOG.error("Set channel failed for %s: %s", device_id, err)
            return False

    async def set_channel_by_number(self, device_id: str, channel_number: str) -> bool:
        device = await self.get_device(device_id)
        if not device:
            return False

        try:
            channel_str = str(channel_number).strip()
            if not channel_str.isdigit():
                _LOG.error("Invalid channel number: %s", channel_number)
                return False

            for digit in channel_str:
                await device.send_key_to_box(digit)
                await asyncio.sleep(DIGIT_KEY_DELAY)

            await asyncio.sleep(DIGIT_ENTER_DELAY)
            await device.send_key_to_box("Enter")
            return True

        except Exception as err:
            _LOG.error("Set channel %s failed for %s: %s", channel_number, device_id, err)
            return False

    async def get_channels(self) -> list[dict[str, str]]:
        if not self._api or not self.check_client_connected():
            return []
        try:
            channels = await self._api.get_profile_channels()
            return [{"id": ch.id, "name": ch.title} for ch in channels.values()]
        except Exception as err:
            _LOG.error("Failed to get channels: %s", err)
            return []

    # -- Position/duration calculation -----------------------------------------

    @staticmethod
    def playback_position(
        state: dict[str, Any], now: float | None = None
    ) -> tuple[int, int] | None:
        """Position/duration (seconds) of what the box is actually playing.

        Uses the position the box reported, advanced by the elapsed time at the
        reported speed (frozen while paused). None when the box reported none.
        """
        position = state.get("position")
        if position is None:
            return None

        duration = state.get("duration")
        if duration is None:
            _, duration = HorizonDevice.calculate_position_duration(
                state.get("start_time"), state.get("end_time")
            )
        duration = max(0, int(duration or 0))

        pos = float(position)
        speed = state.get("speed")
        updated = state.get("last_position_update")
        if speed and updated and not state.get("paused"):
            elapsed = max(0.0, (time.time() if now is None else now) - float(updated))
            pos += elapsed * speed

        pos = max(0.0, pos)
        if duration:
            pos = min(pos, float(duration))
        return int(pos), duration

    @staticmethod
    def calculate_position_duration(
        start_time: Any, end_time: Any, position: int | None = None
    ) -> tuple[int, int]:
        try:
            def _to_datetime(val: Any) -> datetime:
                if isinstance(val, (int, float)):
                    return datetime.fromtimestamp(val)
                return datetime.fromisoformat(str(val))

            if start_time and end_time:
                start_dt = _to_datetime(start_time)
                end_dt = _to_datetime(end_time)
                duration = int((end_dt - start_dt).total_seconds())

                if position is not None:
                    return (int(position), duration)

                now = datetime.now()
                pos = max(0, min(int((now - start_dt).total_seconds()), duration))
                return (pos, duration)

        except Exception:
            pass

        return (0, 0)
