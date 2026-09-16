import asyncio
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.ha import HAManager, _is_invalid_agent_error
from core.utils.config import ConfigManager


INVALID_AGENT_BODY = (
    '{"message":"Message format incorrect: invalid agent ID for '
    "dictionary value @ data['agent_id']\"}"
)


class HAConversationStateTest(unittest.TestCase):
    """回归测试：多轮上下文与 agent 路由。

    覆盖两类线上问题：

    1. 每次唤醒都清空 conversation_id：用户重新唤醒后大模型"失忆"，
       多轮对话上下文丢失；
    2. config 里的 agent_id 写错（实体改名/删除）时 HA 返回
       ``HTTP 400 invalid agent ID``，整个会话每轮都失败，而日志里只有一句
       "没收到回复"，没有任何可定位的提示。
    """

    def setUp(self):
        self._saved = {
            key: getattr(HAManager, key)
            for key in (
                "_enabled",
                "_initialized",
                "_token",
                "_agent_id",
                "_default_agent_id",
                "_session_key",
                "_conversation_id",
                "_conversation_idle_seconds",
                "_conversation_agents",
                "last_error_kind",
            )
        }
        self._saved["_conversation_ids"] = dict(HAManager._conversation_ids)
        self._saved["_invalid_agent_ids"] = set(HAManager._invalid_agent_ids)

        HAManager._enabled = True
        HAManager._initialized = True
        HAManager._token = "test-token"
        HAManager._conversation_id = ""
        HAManager._conversation_idle_seconds = 600.0
        HAManager._conversation_agents = [
            "conversation.default",
            "conversation.routed",
        ]
        HAManager._conversation_ids = {}
        HAManager._invalid_agent_ids = set()
        HAManager.last_error_kind = None
        self._use_agent("conversation.default")

    def tearDown(self):
        for key, value in self._saved.items():
            setattr(HAManager, key, value)

    def _use_agent(self, agent_id: str):
        """把配置默认 agent 与当前会话 agent 都设为同一个值。"""
        HAManager._default_agent_id = agent_id
        HAManager._agent_id = agent_id
        HAManager._session_key = agent_id

    # ---- 多轮上下文 ----

    def test_conversation_ids_survive_new_wakeup(self):
        HAManager.set_agent_id("conversation.routed")
        HAManager._remember_conversation_id("conversation.routed", "cid-1")

        # 新一次唤醒：只重置路由，不能把上下文一起丢掉
        HAManager.reset_session()

        self.assertEqual("conversation.default", HAManager.get_session_key())
        self.assertEqual(
            "cid-1",
            HAManager._resolve_conversation_id("conversation.routed"),
        )

    def test_conversation_id_expires_after_idle_timeout(self):
        HAManager._conversation_idle_seconds = 10.0
        HAManager._conversation_ids["conversation.default"] = (
            "cid-old",
            time.monotonic() - 60,
        )

        self.assertEqual(
            "", HAManager._resolve_conversation_id("conversation.default")
        )
        self.assertNotIn("conversation.default", HAManager._conversation_ids)

    # ---- agent 路由 ----

    def test_reset_session_restores_configured_default_agent(self):
        """唤醒词路由过后，下一次唤醒要回到 config 里的默认 agent。"""
        HAManager.set_agent_id("conversation.routed")
        self.assertEqual("conversation.routed", HAManager.get_session_key())

        HAManager.reset_session()

        self.assertEqual("conversation.default", HAManager._agent_id)
        self.assertEqual("conversation.default", HAManager.get_session_key())

    def test_reload_keeps_routed_agent_mid_session(self):
        """配置热重载不能把进行中的会话切到别的 agent。"""
        configured_default = ConfigManager.instance().get_app_config(
            "ha.agent_id", ""
        )
        HAManager.set_agent_id("conversation.routed")

        HAManager.reload_from_config()

        self.assertEqual("conversation.routed", HAManager.get_session_key())
        self.assertEqual(configured_default, HAManager._default_agent_id)

    # ---- HTTP 400 invalid agent ID ----

    def test_invalid_agent_id_detection(self):
        self.assertTrue(_is_invalid_agent_error(400, INVALID_AGENT_BODY))
        self.assertFalse(_is_invalid_agent_error(400, "text is required"))
        self.assertFalse(_is_invalid_agent_error(500, INVALID_AGENT_BODY))

    def test_invalid_agent_id_falls_back_to_default_agent(self):
        HAManager.set_agent_id("conversation.gone")
        calls: list[str] = []

        async def fake_request(text, agent_id, conversation_id):
            calls.append(agent_id)
            if agent_id == "conversation.gone":
                return 400, INVALID_AGENT_BODY
            return 200, {
                "response": {"speech": {"plain": {"speech": "好的"}}},
                "conversation_id": "cid-2",
                "continue_conversation": True,
            }

        with mock.patch.object(
            HAManager, "_request_conversation", new=fake_request
        ):
            reply, continue_conv = asyncio.run(HAManager.process("开灯"))

        self.assertEqual("好的", reply)
        self.assertTrue(continue_conv)
        # 先试路由到的 agent（被拒），再回退到默认 agent
        self.assertEqual(["conversation.gone", "conversation.default"], calls)
        # 回退后的 agent 成为本会话 agent，后续轮次不再打错的 agent
        self.assertEqual("conversation.default", HAManager.get_session_key())
        self.assertIn("conversation.gone", HAManager._invalid_agent_ids)
        self.assertEqual(
            "cid-2",
            HAManager._resolve_conversation_id("conversation.default"),
        )

    def test_stale_conversation_id_is_retried_with_fresh_conversation(self):
        HAManager._remember_conversation_id("conversation.default", "cid-stale")
        seen: list[str] = []

        async def stale(text, agent_id, conversation_id):
            seen.append(conversation_id)
            if conversation_id == "cid-stale":
                return 400, "Conversation not found"
            return 200, {
                "response": {"speech": {"plain": {"speech": "好的"}}},
                "conversation_id": "cid-new",
            }

        with mock.patch.object(HAManager, "_request_conversation", new=stale):
            reply, _continue = asyncio.run(HAManager.process("你好"))

        self.assertEqual("好的", reply)
        self.assertEqual(["cid-stale", ""], seen)
        self.assertEqual(
            "cid-new",
            HAManager._resolve_conversation_id("conversation.default"),
        )

    def test_all_candidates_rejected_reports_request_failure(self):
        HAManager.set_agent_id("conversation.gone")

        async def always_invalid(text, agent_id, conversation_id):
            return 400, INVALID_AGENT_BODY

        with mock.patch.object(
            HAManager, "_request_conversation", new=always_invalid
        ):
            reply, continue_conv = asyncio.run(HAManager.process("开灯"))

        self.assertIsNone(reply)
        self.assertFalse(continue_conv)
        self.assertEqual("request_failed", HAManager.last_error_kind)

    def test_last_error_kind_separates_no_speech_from_failure(self):
        async def no_speech(text, agent_id, conversation_id):
            return 200, {"response": {}, "conversation_id": "cid-3"}

        with mock.patch.object(
            HAManager, "_request_conversation", new=no_speech
        ):
            reply, _continue = asyncio.run(HAManager.process("你好"))

        self.assertIsNone(reply)
        self.assertEqual("no_speech", HAManager.last_error_kind)

        async def server_error(text, agent_id, conversation_id):
            return 500, "boom"

        with mock.patch.object(
            HAManager, "_request_conversation", new=server_error
        ):
            reply, _continue = asyncio.run(HAManager.process("你好"))

        self.assertIsNone(reply)
        self.assertEqual("request_failed", HAManager.last_error_kind)


if __name__ == "__main__":
    unittest.main()
