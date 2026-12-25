# -*- coding: utf-8 -*-
"""私聊 Agent 模式：新助手配置、提示词、名单路由与后台接口。"""

import os
import tempfile
import unittest
from unittest import mock

import app.core.agents as agents
import app.main as main
import app.qq_bot as qq_bot
from app.features.chat import agent, agent_prompt
from app.features.image import agent_mode
from app.features.qq import api as qq_api


class PrivateAgentModeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = os.path.join(self.tmp.name, "agents")
        os.makedirs(self.root, exist_ok=True)
        p = mock.patch.object(agents, "AGENTS_DIR", self.root)
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(agent_mode, "PATH",
                              os.path.join(self.tmp.name, "agent_mode.json"))
        p.start()
        self.addCleanup(p.stop)
        agents.clear_cache()
        self.addCleanup(agents.clear_cache)

    def test_private_agent_list_routes_only_private(self):
        # 白名单只是资格：默认仍是 API，必须本人 /agent 开启
        agents.save_settings("qq", {"private_agent_users": ["42"]})
        self.assertEqual(qq_bot._session_prompt_agent("private_42"), "")
        agent_mode.set_active("42", True)
        self.assertEqual(qq_bot._session_prompt_agent("private_42"),
                         "qq_agent")
        self.assertEqual(qq_bot._session_prompt_agent("private_43"), "")
        self.assertEqual(qq_bot._session_prompt_agent("group_42"), "")
        # 站主总开关关闭：名单里的人开了 /agent 也不生效
        agents.save_settings("qq", {"private_agent_enabled": False,
                                    "private_agent_users": ["42"]})
        self.assertEqual(qq_bot._session_prompt_agent("private_42"), "")

    def test_non_whitelisted_active_does_not_route(self):
        agents.save_settings("qq", {"private_agent_users": ["42"]})
        agent_mode.set_active("43", True)
        self.assertEqual(qq_bot._session_prompt_agent("private_43"), "")

    def test_slash_agent_and_api_commands(self):
        agents.save_settings("qq", {"private_agent_users": ["42"]})
        sent = []
        with mock.patch.object(qq_api, "send_private",
                               side_effect=lambda tid, body, reply_to=None:
                               sent.append((tid, body))):
            ev = {"message_id": 1}
            self.assertTrue(qq_bot._maybe_private_agent_command(
                ev, "/agent", "42", "private", "42"))
            self.assertTrue(agent_mode.active("42"))
            self.assertIn("7 积分", sent[-1][1])
            self.assertIn("/api", sent[-1][1])

            self.assertTrue(qq_bot._maybe_private_agent_command(
                ev, "／api", "42", "private", "42"))
            self.assertFalse(agent_mode.active("42"))
            self.assertIn("5 积分", sent[-1][1])
            self.assertIn("/agent", sent[-1][1])

            # 非白名单用户：/agent 不能开
            self.assertTrue(qq_bot._maybe_private_agent_command(
                ev, "/agent", "43", "private", "43"))
            self.assertFalse(agent_mode.active("43"))
            self.assertIn("赞助用户", sent[-1][1])
            # 群聊不接这个命令
            self.assertFalse(qq_bot._maybe_private_agent_command(
                ev, "/agent", "42", "group", "42"))

    def test_private_agent_uses_token_budget_not_six_turn_hard_trim(self):
        self.assertEqual(qq_bot._history_hard_turns("qq_agent", "private_42"), 0)
        self.assertEqual(qq_bot._history_hard_turns("qq_agent", "group_42"),
                         qq_bot.QQ_BOT_TURNS)
        self.assertEqual(qq_bot._history_hard_turns("qq", "private_42"),
                         qq_bot.QQ_BOT_TURNS)


class PrivateAgentPromptTest(unittest.TestCase):
    def test_agent_prompt_has_no_security_and_is_prompt_centric(self):
        agents.clear_cache()
        prompt = agent_prompt.build_stable_prompt("qq_agent")
        self.assertNotIn("## Security", prompt)
        self.assertNotIn("安全规则", prompt)
        self.assertNotIn("search_tags", prompt)
        self.assertNotIn("Anima-Tags", prompt)
        self.assertIn("需求翻译与提示词补全", prompt)
        self.assertIn("复杂姿势与空间关系", prompt)
        self.assertIn("出图前自检", prompt)
        self.assertIn("坐在课桌后面的木椅上", prompt)
        self.assertIn("crossed_legs", prompt)

    def test_qq_agent_tool_list_has_no_search_tags(self):
        tools = agents.agent_config("qq_agent").get("tools") or []
        self.assertNotIn("search_tags", tools)
        self.assertIn("generate_image", tools)

    def test_agent_tail_has_no_status_bar(self):
        msg = agent._status_message([], extra_context="账本事实",
                                    agent_id="qq_agent")
        self.assertEqual(msg["content"], "账本事实")
        self.assertEqual(agent._status_message(
            [], extra_context="", agent_id="qq_agent")["content"], "")
        self.assertEqual(agent.tail_tokens([], None, "qq_agent"), 0)


class PrivateAgentAdminApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = os.path.join(self.tmp.name, "agents")
        os.makedirs(self.root, exist_ok=True)
        p = mock.patch.object(agents, "AGENTS_DIR", self.root)
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(agent_mode, "PATH",
                              os.path.join(self.tmp.name, "agent_mode.json"))
        p.start()
        self.addCleanup(p.stop)
        agents.clear_cache()
        self.addCleanup(agents.clear_cache)
        self.addCleanup(agents.clear_cache)
        p = mock.patch.object(main, "ADMIN_ALLOW_REMOTE", True)
        p.start()
        self.addCleanup(p.stop)
        self.client = main.app.test_client()

    def test_add_remove_and_payload(self):
        url = "/api/agent/qq/private_agent_users/42"
        r = self.client.put(url, json={"enabled": True})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(agents.load_settings("qq")["private_agent_users"],
                         ["42"])
        d = self.client.get("/api/agent/qq/sessions").get_json()
        self.assertEqual(d["private_agent_users"], ["42"])
        r = self.client.put(url, json={"enabled": False})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(agents.load_settings("qq")["private_agent_users"], [])
        self.assertEqual(self.client.put(
            "/api/agent/qq/private_agent_users/abc",
            json={"enabled": True}).status_code, 400)

    def test_private_agent_master_switch_defaults_on_and_toggles(self):
        d = self.client.get("/api/agent/qq/sessions").get_json()
        self.assertTrue(d["private_agent_enabled"])
        r = self.client.put("/api/agent/qq/private_agent_enabled",
                            json={"enabled": False})
        self.assertEqual(r.status_code, 200)
        self.assertFalse(r.get_json()["private_agent_enabled"])
        self.assertFalse(agents.load_settings("qq")["private_agent_enabled"])
        r = self.client.put("/api/agent/qq/private_agent_enabled",
                            json={"enabled": True})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(agents.load_settings("qq")["private_agent_enabled"])

    def test_removing_from_whitelist_clears_personal_agent_mode(self):
        url = "/api/agent/qq/private_agent_users/42"
        self.client.put(url, json={"enabled": True})
        agent_mode.set_active("42", True)
        self.client.put(url, json={"enabled": False})
        self.assertFalse(agent_mode.active("42"))

    def test_disabling_master_clears_all_personal_agent_mode(self):
        agent_mode.set_active("42", True)
        r = self.client.put("/api/agent/qq/private_agent_enabled",
                            json={"enabled": False})
        self.assertEqual(r.status_code, 200)
        self.assertFalse(agent_mode.active("42"))

    def test_agents_list_hides_qq_agent_unless_all(self):
        fake = [{"id": "main"}, {"id": "qq"}, {"id": "qq_agent"}]
        with mock.patch.object(agents, "list_agents", return_value=fake):
            ids = [a["id"] for a in self.client.get("/api/agents").get_json()["agents"]]
            self.assertEqual(ids, ["main", "qq"])
            ids = [a["id"] for a in self.client.get(
                "/api/agents?all=1").get_json()["agents"]]
            self.assertEqual(ids, ["main", "qq", "qq_agent"])


if __name__ == "__main__":
    unittest.main()