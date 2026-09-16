"""Home Assistant Assist client.

Receives recognized text from the XiaoAI speaker and sends it to a Home
Assistant conversation agent (e.g. the extended OpenAI Conversation
integration) through the ``conversation/process`` REST API.

The spoken reply is extracted from the response and returned for TTS
playback. Multi-turn context is kept per agent through the HA
``conversation_id``.

Configuration (``config.py``):

    "ha": {
        "base_url": "http://homeassistant.local:8123",
        "token": "your long-lived access token",
        "agent_id": "",                 # optional, empty => HA default agent
        "conversation_id": "",          # optional default conversation id
        "input_mode": "local_asr",      # "local_asr" | "xiaoai_asr"
        "exit_keywords": ["退出", "停止", "再见"],
        "response_timeout": 60,         # seconds
        "language": "zh-CN",            # optional
        "tts_speaker": "xiaoai",        # "xiaoai" or a Doubao voice id
        "session_tts_speakers": {},     # agent_id -> voice id
        "conversation_idle_seconds": 600,  # 多轮上下文保留多久（<=0 表示不过期）
        "rule_prompt": "",              # appended to every message
    }
"""

import asyncio
import json
import os
import time
from typing import Optional

import aiohttp

from core.utils.config import ConfigManager
from core.utils.logger import logger


def _is_invalid_agent_error(status: int, body: object) -> bool:
    """HA 对不存在的 agent_id 返回 400 + ``invalid agent ID``。"""
    return int(status) == 400 and "agent" in str(body).lower()


class HAManager:
    """Manager for Home Assistant conversation/process calls."""

    _instance = None
    _initialized = False
    _reload_listener_registered = False

    # Feature flag
    _enabled = False

    # Connection
    _base_url = "http://homeassistant.local:8123"
    _token = ""
    _agent_id = ""  # 本次会话实际使用的 agent（可能被唤醒词路由覆盖）
    _default_agent_id = ""  # config 里的默认 agent，每次唤醒的兜底目标
    _conversation_id = ""
    _language = ""
    _response_timeout = 60  # seconds

    # Routing / conversation state
    _session_key = ""  # 当前会话的 agent id（= _agent_id）
    # agent_id -> (HA conversation_id, 最近一次使用时间)
    #
    # 多轮上下文按 agent 跨唤醒保留：以前每次唤醒都会清空，导致用户重新唤醒
    # 后大模型就"失忆"了（上一轮说的话全丢）。超过
    # ha.conversation_idle_seconds 未使用的会话才会被丢弃，避免上下文无限增长。
    _conversation_ids: dict[str, tuple[str, float]] = {}
    _conversation_idle_seconds = 600.0
    # 被 HA 明确拒绝过的 agent_id（实体改名/删除），避免每轮都白跑一次
    _invalid_agent_ids: set[str] = set()
    # HA 中可用的 conversation 实体（启动校验 / 报错提示用）
    _conversation_agents: Optional[list[str]] = None
    # 最近一次 process() 的结果类别（None / "no_speech" / "request_failed"），
    # 供连续对话控制器区分"没听清"和"请求根本没送达"
    last_error_kind: Optional[str] = None

    # Input / exit behavior
    _input_mode = "local_asr"  # "local_asr" | "xiaoai_asr"
    _exit_keywords: list[str] = ["退出", "停止", "再见"]

    # Prompt appended to every message sent to HA
    _rule_prompt = ""

    # TTS
    XIAOAI_TTS_SPEAKER = "xiaoai"
    _tts_speaker: Optional[str] = None
    _session_tts_speakers: dict[str, str] = {}

    # aiohttp session (created lazily on the app event loop)
    _session: Optional[aiohttp.ClientSession] = None

    @classmethod
    def initialize_from_config(cls, enabled: bool | None = None):
        """Initialize the manager from config."""
        logger.info("[HA] Initializing from config...")
        cls.reload_from_config(enabled=enabled)
        cls._initialized = True

    @classmethod
    def reload_from_config(cls, enabled: bool | None = None):
        """Refresh HA configuration from config.py."""
        config_manager = ConfigManager.instance()
        if not cls._reload_listener_registered:
            config_manager.add_reload_listener(
                lambda _old, _new: cls.reload_from_config()
            )
            cls._reload_listener_registered = True

        config = config_manager.get_app_config("ha", {})
        cfg_enabled = config.get("enabled")
        if enabled is not None:
            cls._enabled = enabled
        elif cfg_enabled is not None:
            cls._enabled = bool(cfg_enabled)
        else:
            env_enabled = os.environ.get("HA_ENABLE", "1")
            cls._enabled = env_enabled.strip().lower() in ("1", "true", "yes", "on")

        cls._base_url = (config.get("base_url") or cls._base_url).rstrip("/")
        cls._token = config.get("token", "")
        previous_default_agent = cls._default_agent_id
        cls._default_agent_id = str(config.get("agent_id", "") or "").strip()
        cls._conversation_id = config.get("conversation_id", "")
        cls._language = config.get("language", "")
        cls._response_timeout = int(config.get("response_timeout", 60))
        cls._input_mode = str(config.get("input_mode", "local_asr")).strip().lower()
        cls._exit_keywords = config.get("exit_keywords", ["退出", "停止", "再见"])
        cls._rule_prompt = str(config.get("rule_prompt", "") or "")
        cls._tts_speaker = config.get("tts_speaker")
        cls._session_tts_speakers = {
            str(key): str(value)
            for key, value in (config.get("session_tts_speakers") or {}).items()
            if key and value
        }
        try:
            configured_idle = float(
                config.get("conversation_idle_seconds")
                if config.get("conversation_idle_seconds") is not None
                else cls._conversation_idle_seconds
            )
        except (TypeError, ValueError):
            configured_idle = cls._conversation_idle_seconds
        cls._conversation_idle_seconds = configured_idle

        # 默认会话键 = config 里的默认 agent（空 => 交给 HA 的默认 agent）。
        #
        # 只有在当前没有被唤醒词路由覆盖时才跟随新的默认值：否则配置热重载
        # 会把进行中的对话切到另一个 agent，那一轮的 conversation_id 也就
        # 找不到了（表现为"多轮对话中途丢上下文"）。
        if cls._agent_id == previous_default_agent:
            cls._agent_id = cls._default_agent_id
            cls._session_key = cls._agent_id

        # 配置可能已经修正了 agent_id，重新给它们一次机会
        cls._invalid_agent_ids.clear()
        cls._conversation_agents = None

        if cls._enabled:
            logger.info(
                f"[HA] Enabled, base_url={cls._base_url}, "
                f"agent_id={cls._agent_id or '(default)'}, "
                f"input_mode={cls._input_mode}"
            )

    @classmethod
    def set_agent_id(cls, agent_id: str):
        """Route the next conversation to a different HA agent at runtime."""
        agent_id = (agent_id or "").strip()
        if agent_id != cls._agent_id:
            logger.info(f"[HA] Agent id updated: {cls._agent_id!r} -> {agent_id!r}")
        cls._agent_id = agent_id
        cls._session_key = agent_id

    @classmethod
    def reset_session(cls):
        """把路由恢复成配置里的默认 agent（新一次唤醒前调用）。

        注意：**不清空** `_conversation_ids`。每个 agent 的 conversation_id
        要跨唤醒保留，否则用户重新唤醒一次，模型就丢掉上一轮上下文。
        唯一的例外是空闲超过 `ha.conversation_idle_seconds` 的会话，见
        `_resolve_conversation_id()`。
        """
        cls._agent_id = cls._default_agent_id
        cls._session_key = cls._agent_id
        cls._conversation_id = ConfigManager.instance().get_app_config(
            "ha.conversation_id", ""
        )

    @classmethod
    def forget_conversation(cls, agent_id: str | None = None) -> None:
        """丢弃某个 agent（默认当前会话）的多轮上下文，下一轮重新开始。"""
        key = cls._session_key if agent_id is None else agent_id
        if cls._conversation_ids.pop(key, None):
            logger.info(f"[HA] 已清除 {key or '(HA 默认 agent)'} 的对话上下文")

    @classmethod
    def get_session_key(cls) -> str:
        return cls._session_key

    @classmethod
    def uses_xiaoai_asr(cls) -> bool:
        return cls._input_mode == "xiaoai_asr"

    @classmethod
    def is_enabled(cls) -> bool:
        if not cls._initialized:
            cls.initialize_from_config()
        return cls._enabled

    @classmethod
    def is_connected(cls) -> bool:
        # HA is reached over HTTP; connectivity is checked per request.
        return cls._enabled

    @classmethod
    async def _get_session(cls) -> aiohttp.ClientSession:
        if cls._session is None or cls._session.closed:
            cls._session = aiohttp.ClientSession()
        return cls._session

    @classmethod
    async def close(cls):
        if cls._session and not cls._session.closed:
            await cls._session.close()
        cls._session = None

    # ---- conversation id bookkeeping ----

    @classmethod
    def _resolve_conversation_id(cls, agent_id: str) -> str:
        """取该 agent 仍然有效的 conversation_id（空闲过期则丢弃）。"""
        entry = cls._conversation_ids.get(agent_id)
        if not entry:
            return cls._conversation_id

        conversation_id, used_at = entry
        idle = cls._conversation_idle_seconds
        if idle and idle > 0 and (time.monotonic() - used_at) > idle:
            cls._conversation_ids.pop(agent_id, None)
            logger.info(
                f"[HA] {agent_id or '(HA 默认 agent)'} 的对话空闲超过 "
                f"{idle:.0f}s，下一轮开启新会话"
            )
            return cls._conversation_id
        return conversation_id or cls._conversation_id

    @classmethod
    def _remember_conversation_id(cls, agent_id: str, conversation_id: str) -> None:
        if conversation_id:
            cls._conversation_ids[agent_id] = (conversation_id, time.monotonic())

    # ---- HA HTTP ----

    @classmethod
    async def _request_conversation(
        cls, text: str, agent_id: str, conversation_id: str
    ) -> tuple[int, object]:
        """调用 conversation/process。

        返回 ``(status, data)``：成功时 data 是响应 JSON，失败时是响应正文
        （字符串，已截断）。调用方据此区分"agent 不存在"和其他错误。
        """
        payload: dict = {"text": text}
        if agent_id:
            payload["agent_id"] = agent_id
        if conversation_id:
            payload["conversation_id"] = conversation_id
        if cls._language:
            payload["language"] = cls._language

        url = f"{cls._base_url}/api/conversation/process"
        headers = {
            "Authorization": f"Bearer {cls._token}",
            "Content-Type": "application/json",
        }

        try:
            session = await cls._get_session()
            timeout = aiohttp.ClientTimeout(total=cls._response_timeout)
            async with session.post(
                url, json=payload, headers=headers, timeout=timeout
            ) as resp:
                if resp.status != 200:
                    body = await resp.text()
                    return resp.status, body[:300]
                return resp.status, await resp.json()
        except asyncio.TimeoutError:
            logger.error(
                f"[HA] conversation/process timed out after {cls._response_timeout}s"
            )
            return 0, f"timeout after {cls._response_timeout}s"
        except aiohttp.ClientError as exc:
            logger.error(
                f"[HA] conversation/process request error: {type(exc).__name__}: {exc}"
            )
            return 0, f"{type(exc).__name__}: {exc}"

    @classmethod
    async def _fetch_conversation_agents(cls) -> list[str]:
        """列出 HA 中的 conversation 实体，用于配置校验和报错提示。"""
        try:
            session = await cls._get_session()
            headers = {"Authorization": f"Bearer {cls._token}"}
            timeout = aiohttp.ClientTimeout(total=10)
            async with session.get(
                f"{cls._base_url}/api/states", headers=headers, timeout=timeout
            ) as resp:
                if resp.status != 200:
                    logger.warning(
                        f"[HA] 获取实体列表失败: HTTP {resp.status}"
                    )
                    return []
                states = await resp.json()
        except Exception as exc:
            logger.warning(
                f"[HA] 获取实体列表失败: {type(exc).__name__}: {exc}"
            )
            return []

        agents = sorted(
            str(state.get("entity_id", ""))
            for state in states or []
            if isinstance(state, dict)
            and str(state.get("entity_id", "")).startswith("conversation.")
        )
        cls._conversation_agents = agents
        return agents

    @classmethod
    async def verify_agent_routes(cls) -> None:
        """启动时校验配置里的 agent_id 是否存在于 HA（只告警，不阻断启动）。

        写错的 agent_id 会让 HA 直接返回
        ``HTTP 400 invalid agent ID``，光看运行日志很难定位，所以在启动时
        就把"配了但 HA 里没有"的 agent 报出来。
        """
        if not cls._enabled or not cls._token:
            return

        candidates: set[str] = set()
        if cls._default_agent_id:
            candidates.add(cls._default_agent_id)
        candidates.update(str(key) for key in cls._session_tts_speakers if key)
        try:
            from core.utils.config_loader import load_config_module

            routes = getattr(load_config_module(), "AGENT_ROUTES", None)
            if isinstance(routes, dict):
                candidates.update(
                    str(value) for value in routes.values() if value
                )
        except Exception as exc:
            logger.debug(f"[HA] 读取 AGENT_ROUTES 失败: {exc}")

        agents = await cls._fetch_conversation_agents()
        if not agents:
            return

        valid = set(agents)
        for agent_id in sorted(candidates):
            if agent_id not in valid:
                logger.error(
                    f"[HA] 配置里的 agent_id {agent_id!r} 在 HA 中不存在，"
                    "相关唤醒词会收到 HTTP 400 (invalid agent ID)"
                )
        logger.info(f"[HA] HA 中可用的 conversation agent: {', '.join(agents)}")

    @classmethod
    async def process(cls, text: str) -> tuple[Optional[str], bool]:
        """Send text to HA and return ``(reply_text, continue_conversation)``.

        Returns ``(None, False)`` on any failure so callers can fall back to
        a local error prompt.
        """
        cls.last_error_kind = None

        if not cls.is_enabled():
            logger.warning("[HA] HA is disabled, cannot process text")
            return None, False

        if not cls._token:
            logger.error("[HA] Long-lived access token is not configured")
            return None, False

        # 本次请求用的 agent：优先当前会话路由到的 agent，失败时回退到
        # config 里的默认 agent（避免一个写错的 agent_id 让整个会话每轮都 400）。
        requested_agent = cls._session_key or cls._default_agent_id
        candidates: list[str] = []
        if requested_agent and requested_agent not in cls._invalid_agent_ids:
            candidates.append(requested_agent)
        if (
            cls._default_agent_id
            and cls._default_agent_id not in candidates
            and cls._default_agent_id not in cls._invalid_agent_ids
        ):
            candidates.append(cls._default_agent_id)
        if not candidates:
            # 没有可用的显式 agent（或已知都无效）：交给 HA 的默认 agent
            candidates = [""]

        agent_id = candidates[0]
        data: dict = {}
        for agent_id in candidates:
            conversation_id = cls._resolve_conversation_id(agent_id)
            status, body = await cls._request_conversation(
                text, agent_id, conversation_id
            )

            if (
                status != 200
                and conversation_id
                and not _is_invalid_agent_error(status, body)
            ):
                # 复用的 conversation_id 已失效（HA 重启/会话被清理）：
                # 丢掉它，用新会话重试一次，而不是让整轮对话失败。
                logger.warning(
                    f"[HA] HA 拒绝了 conversation_id {conversation_id!r}"
                    f"（HTTP {status}: {body}），改用新会话重试"
                )
                cls._conversation_ids.pop(agent_id, None)
                status, body = await cls._request_conversation(
                    text, agent_id, cls._conversation_id
                )

            if status == 200 and isinstance(body, dict):
                data = body
                break

            if _is_invalid_agent_error(status, body):
                cls._invalid_agent_ids.add(agent_id)
                agents = cls._conversation_agents
                if agents is None:
                    agents = await cls._fetch_conversation_agents()
                hint = (
                    f" 当前 HA 中可用的 agent: {', '.join(agents)}"
                    if agents
                    else " （未能从 HA 查询到任何 conversation 实体）"
                )
                logger.error(
                    f"[HA] HA 拒绝了 agent_id={agent_id!r}（HTTP {status}: {body}）。"
                    "该对话实体可能已被改名或删除，请用 HA「开发者工具 → 动作 → "
                    "conversation.process」确认实体 ID，并修正 config.py 的 "
                    f"ha.agent_id / AGENT_ROUTES。{hint}"
                )
                continue

            logger.error(
                f"[HA] conversation/process failed: HTTP {status}: {body}"
            )
            cls.last_error_kind = "request_failed"
            return None, False
        else:
            logger.error(
                "[HA] 所有候选 conversation agent 都被 HA 拒绝，无法继续对话"
            )
            cls.last_error_kind = "request_failed"
            return None, False

        if agent_id != requested_agent:
            logger.warning(
                f"[HA] 已回退到 {agent_id or '(HA 默认 agent)'} 继续对话"
            )
            cls._agent_id = agent_id
            cls._session_key = agent_id

        response = data.get("response") or {}
        speech = response.get("speech") or {}
        reply = ""
        for kind in ("plain", "ssml"):
            value = (speech.get(kind) or {}).get("speech")
            if value:
                reply = str(value)
                break

        new_conversation_id = data.get("conversation_id")
        if new_conversation_id:
            cls._remember_conversation_id(agent_id, str(new_conversation_id))

        continue_conversation = bool(data.get("continue_conversation", False))
        if reply:
            logger.info(
                f"[HA] Reply (continue={continue_conversation}): {reply[:100]}"
            )
        else:
            # HA returned 200 but no speech text (e.g. the cloud LLM executed
            # the action but produced an empty final response). Log the full
            # response shape so the next occurrence is diagnosable.
            cls.last_error_kind = "no_speech"
            logger.warning(
                "[HA] conversation/process returned no speech text: "
                f"response_type={response.get('response_type')!r}, "
                f"language={response.get('language')!r}, "
                f"data={json.dumps(response.get('data'), ensure_ascii=False)[:300]}"
            )
        return (reply or None), continue_conversation

    @classmethod
    async def send(cls, text: str, wait_response: bool = True) -> Optional[str]:
        """Send text to HA and return the spoken reply (or None)."""
        full_text = text
        if cls._rule_prompt:
            full_text = text + "\n" + cls._rule_prompt
        reply, _continue = await cls.process(full_text)
        return reply

    @classmethod
    async def send_with_status(cls, text: str) -> tuple[Optional[str], bool]:
        """Send text to HA and return ``(reply_text, continue_conversation)``.

        The continuous conversation loop uses the ``continue_conversation``
        flag returned by HA to decide whether to keep listening for the next
        turn (``True``) or finish the conversation (``False``).
        """
        full_text = text
        if cls._rule_prompt:
            full_text = text + "\n" + cls._rule_prompt
        return await cls.process(full_text)

    @classmethod
    async def send_and_play_reply(
        cls, text: str, wait_response: bool = True
    ) -> Optional[str]:
        """Send text to HA and play the reply through TTS."""
        reply = await cls.send(text, wait_response=wait_response)
        if reply:
            await cls.play_response_with_tts(reply)
        return reply

    @classmethod
    def get_tts_speaker_for_session_key(
        cls, session_key: str | None = None
    ) -> Optional[str]:
        """Resolve the TTS speaker for the current agent."""
        target = session_key or cls._session_key
        if target:
            for agent_id, speaker in cls._session_tts_speakers.items():
                if agent_id in target:
                    return speaker
        return cls._tts_speaker

    @classmethod
    async def play_response_with_tts(
        cls,
        text: str,
        tts_speaker: str | None = None,
        playback_token: int | None = None,
    ) -> bool:
        """Synthesize text and play it through the speaker.

        Returns True if playback was initiated successfully, False otherwise
        so callers can retry.
        """
        from core.ref import get_speaker

        resolved_tts_speaker = tts_speaker or cls.get_tts_speaker_for_session_key()

        # Special value: use XiaoAI native TTS directly
        if resolved_tts_speaker == cls.XIAOAI_TTS_SPEAKER:
            speaker = get_speaker()
            if not speaker:
                return False
            return bool(await speaker.play(text=text, blocking=True))

        from core.services.tts.doubao import DoubaoTTS

        tts_config = ConfigManager.instance().get_app_config("tts.doubao", {})
        api_key = str(tts_config.get("api_key") or "")
        if not api_key:
            logger.warning(
                "[HA] Doubao API Key not configured, "
                "falling back to XiaoAI native TTS"
            )
            speaker = get_speaker()
            if not speaker:
                return False
            return bool(await speaker.play(text=text, blocking=True))

        speaker_id = resolved_tts_speaker or tts_config.get(
            "default_speaker", "zh_female_xiaohe_uranus_bigtts"
        )
        try:
            # Explicit resource_id from config overrides auto-detection.
            tts = DoubaoTTS(
                speaker=speaker_id,
                resource_id=tts_config.get("resource_id"),
            )
            resolved_format = tts.resolve_audio_format(text)
            use_stream = tts_config.get("stream", False)

            import open_xiaoai_server

            if use_stream:
                await open_xiaoai_server.tts_stream_play(
                    text,
                    api_key=api_key,
                    resource_id=tts.resource_id,
                    speaker=speaker_id,
                    format=resolved_format,
                    sample_rate=24000,
                    playback_token=playback_token,
                )
            else:
                await open_xiaoai_server.tts_play(
                    text,
                    api_key=api_key,
                    resource_id=tts.resource_id,
                    speaker=speaker_id,
                    format=resolved_format,
                    sample_rate=24000,
                    playback_token=playback_token,
                )
            return True
        except Exception as exc:
            logger.error(f"[HA] TTS playback error: {type(exc).__name__}: {exc}")
            speaker = get_speaker()
            if not speaker:
                return False
            return bool(await speaker.play(text=text, blocking=True))
