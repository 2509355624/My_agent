"""玩家自建角色（2026-11-09）：存储层 + 网页接口层。

设计文档 `docs/玩家自建角色-设计.md`。这里钉的是四条口径：
① 按 QQ 号一人一份文件，官方库永远不带玩家卡；
② 归属写进 id（`u<qq>_<slug>`），别人的卡**对你不存在**——不管是名单、
   按名字找还是直接拿 id；
③ 字段白名单 + 长度上限，`char_lora` / `referenceImage` / `hidden` 不开放；
④ 重名创建时就拒，不做优先级。

跑 Flask test_client，不调真模型。
"""
import json
import os
import tempfile
import unittest
from unittest import mock

import flask

from app import agents, persona, persona_api

QQ = "2509355624"
OTHER = "1103174141"


def _src(**kw):
    base = {"name": "自建小满", "charName": "小满",
            "description": "楼下咖啡店的店员", "personality": "爱操心",
            "systemPrompt": "你是小满。", "opening": "今天也加班吗？"}
    base.update(kw)
    return base


class UserCardBase(unittest.TestCase):
    """每个用例一套独立的临时 agents/ + state/（同 `test_persona_api`）。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        agents.clear_cache()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(agents.clear_cache)

        root = os.path.join(self.tmp.name, "agents")
        os.makedirs(root, exist_ok=True)
        p = mock.patch.object(agents, "AGENTS_DIR", root)
        p.start()
        self.addCleanup(p.stop)
        q = mock.patch.object(
            persona, "_STATE_PATH",
            os.path.join(self.tmp.name, "state", "persona_sessions.json"))
        q.start()
        self.addCleanup(q.stop)

        agents.clear_cache()
        persona.save_cards([
            {"id": "izumi_sagiri", "name": "纱雾",
             "description": "害羞的插画师", "systemPrompt": "你是纱雾。"},
            {"id": "rem", "name": "雷姆", "charName": "蕾姆",
             "description": "鬼族女仆", "systemPrompt": "你是雷姆。"},
        ])
        agents.clear_cache()


class StoreTest(UserCardBase):

    def test_make_writes_own_file_not_the_library(self):
        card, err = persona.make_user_card(QQ, _src())
        self.assertEqual(err, "")
        self.assertTrue(card["id"].startswith("u%s_" % QQ))
        self.assertEqual(card["owner"], QQ)
        self.assertTrue(os.path.isfile(persona.user_cards_path(QQ)))
        # 官方库里一张都没多
        self.assertEqual([c["name"] for c in persona.load_cards()],
                         ["纱雾", "雷姆"])

    def test_admin_only_fields_are_dropped(self):
        card, _ = persona.make_user_card(QQ, _src(
            char_lora="some_lora.safetensors",
            referenceImage="D:/secret/x.png", hidden=True, builtin=True,
            owner=OTHER, id="hacked"))
        self.assertEqual(card["char_lora"], "")
        self.assertEqual(card["referenceImage"], "")
        self.assertFalse(card["hidden"])
        self.assertFalse(card.get("builtin"))
        self.assertEqual(card["owner"], QQ)          # 按文件名覆写
        self.assertTrue(card["id"].startswith("u%s_" % QQ))

    def test_owner_is_taken_from_the_file_not_the_card(self):
        path = persona.user_cards_path(QQ)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump([_src(id="u%s_zzz" % OTHER, owner=OTHER)], f)
        got = persona.load_user_cards(QQ)
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["owner"], QQ)

    def test_length_caps_and_int_clamps(self):
        card, _ = persona.make_user_card(
            QQ, _src(name="名" * 40, description="描" * 5000,
                     systemPrompt="指" * 9000, start_level="9",
                     start_value="-999", start_arousal=999))
        self.assertEqual(len(card["name"]), persona.USER_CARD_NAME_MAX)
        self.assertEqual(len(card["description"]),
                         persona.USER_FIELD_MAX["description"])
        self.assertEqual(len(card["systemPrompt"]),
                         persona.USER_FIELD_MAX["systemPrompt"])
        # v1 那两个起点不在玩家白名单里：手搓请求塞进来也落回默认
        self.assertEqual(card["start_level"], 0)
        self.assertEqual(card["start_arousal"], 0)
        self.assertEqual(card["start_value"], -50)

    def test_v2_start_fields(self):
        """v2 那四条轴的起点：钳位、默认、以及「已经在一起」是布尔。"""
        card, _ = persona.make_user_card(
            QQ, _src(start_value=999, start_confess="99",
                     start_yandere=-40, start_arousal_tier=9,
                     start_together=1))
        self.assertEqual(card["start_value"], 100)      # 恋人档 75 现在填得出来
        self.assertEqual(card["start_confess"], 50)
        self.assertEqual(card["start_yandere"], 0)
        self.assertEqual(card["start_arousal_tier"], 4)
        self.assertTrue(card["start_together"])
        # 不填就是老行为：0 / 0 / 0 / 没在一起
        plain, _ = persona.make_user_card(
            QQ, _src(name="默认起点", charName="起点姐"))
        self.assertEqual(plain["start_value"], None)
        self.assertEqual(plain["start_confess"], 0)
        self.assertEqual(plain["start_yandere"], 0)
        self.assertEqual(plain["start_arousal_tier"], 0)
        self.assertFalse(plain["start_together"])

    def test_duplicate_names_are_rejected(self):
        self.assertIn("官方角色", persona.make_user_card(QQ, _src(name="纱雾"))[1])
        # charName 也进 find_card，所以撞它一样拒
        self.assertIn("官方角色", persona.make_user_card(QQ, _src(charName="蕾姆"))[1])
        persona.make_user_card(QQ, _src())
        _card, err = persona.make_user_card(QQ, _src(name="别的", charName="小满"))
        self.assertIn("你自己的角色", err)

    def test_per_person_quota(self):
        for i in range(persona.USER_CARD_MAX):
            card, err = persona.make_user_card(
                QQ, _src(name="角色%d" % i, charName="她%d" % i))
            self.assertEqual(err, "", "第 %d 张不该失败：%s" % (i, err))
        self.assertIn("已经有",
                      persona.make_user_card(QQ, _src(name="再多一张",
                                                      charName="再多"))[1])

    def test_no_login_and_bad_ids(self):
        self.assertIn("没登录", persona.make_user_card("", _src())[1])
        self.assertIn("没登录", persona.make_user_card("../../etc/passwd", _src())[1])
        self.assertIsNone(persona.user_cards_path("../x"))
        self.assertIsNone(persona.user_cards_path(""))

    def test_broken_file_is_an_empty_library(self):
        path = persona.user_cards_path(QQ)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write("{not json")
        self.assertEqual(persona.load_user_cards(QQ), [])

    def test_edit_only_touches_the_named_fields(self):
        card, _ = persona.make_user_card(QQ, _src())
        before = card["createdAt"]
        got, err = persona.edit_user_card(QQ, card["id"], {"personality": "慢性子"})
        self.assertEqual(err, "")
        self.assertEqual(got["personality"], "慢性子")
        self.assertEqual(got["name"], card["name"])
        self.assertEqual(got["id"], card["id"])
        self.assertEqual(got["createdAt"], before)

    def test_edit_or_delete_someone_elses_card(self):
        card, _ = persona.make_user_card(OTHER, _src())
        self.assertIn("你自己的", persona.edit_user_card(QQ, card["id"], {})[1])
        self.assertIn("你自己的", persona.remove_user_card(QQ, card["id"])[1])
        self.assertIn("你自己的", persona.edit_user_card(QQ, "izumi_sagiri", {})[1])

    def test_edit_to_a_taken_name(self):
        persona.make_user_card(QQ, _src(name="一号", charName="大一"))
        two, _ = persona.make_user_card(QQ, _src(name="二号", charName="大二"))
        self.assertIn("撞了", persona.edit_user_card(QQ, two["id"], {"name": "一号"})[1])
        # 只改别的字段，名字不动 → 不该被判成撞自己
        ok, err = persona.edit_user_card(QQ, two["id"], {"personality": "急性子"})
        self.assertEqual(err, "")
        self.assertEqual(ok["name"], "二号")

    def test_delete_removes_only_that_card(self):
        a, _ = persona.make_user_card(QQ, _src(name="一号", charName="大一"))
        b, _ = persona.make_user_card(QQ, _src(name="二号", charName="大二"))
        self.assertTrue(persona.remove_user_card(QQ, a["id"])[0])
        self.assertEqual([c["name"] for c in persona.load_user_cards(QQ)], ["二号"])
        ok, err = persona.remove_user_card(QQ, b["id"])
        self.assertTrue(ok, err)
        self.assertEqual(persona.load_user_cards(QQ), [])

    def test_official_library_never_absorbs_user_cards(self):
        """站主那次整表覆盖写，绝不能把别人的自建卡带进 characters.json。"""
        card, _ = persona.make_user_card(QQ, _src())
        merged = persona.load_cards() + [card]
        persona.save_cards(merged)
        agents.clear_cache()
        self.assertEqual([c["name"] for c in persona.load_cards()],
                         ["纱雾", "雷姆"])
        self.assertEqual(persona.load_user_cards(QQ)[0]["id"], card["id"])


class LookupTest(UserCardBase):

    def test_find_card_needs_the_qq(self):
        persona.make_user_card(QQ, _src())
        self.assertIsNone(persona.find_card("自建小满"))         # QQ 侧那条路
        self.assertIsNone(persona.find_card("自建小满", qq=OTHER))
        self.assertEqual(persona.find_card("自建小满", qq=QQ)["name"], "自建小满")
        self.assertEqual(persona.find_card("小满", qq=QQ)["name"], "自建小满")

    def test_get_card_routes_from_the_id_alone(self):
        card, _ = persona.make_user_card(QQ, _src())
        self.assertEqual(persona.get_card(card["id"])["name"], "自建小满")
        self.assertEqual(persona.user_card_owner(card["id"]), QQ)
        self.assertEqual(persona.user_card_owner("izumi_sagiri"), "")
        self.assertIsNone(persona.get_card("u99999999_deadbeef"))

    def test_others_cannot_reach_my_card_by_id(self):
        """id 猜到了也不给用：传了 qq 就只认自己的（查看台不传 qq）。"""
        card, _ = persona.make_user_card(QQ, _src())
        self.assertIsNone(persona.find_card(card["id"], qq=OTHER))
        self.assertEqual(persona.find_card(card["id"], qq=QQ)["id"], card["id"])
        # 站主的只读展示要能按 id 解析出是谁的卡
        self.assertEqual(persona.find_card(card["id"])["id"], card["id"])


class ApiTest(UserCardBase):

    def setUp(self):
        super().setUp()
        app = flask.Flask(__name__)
        app.register_blueprint(persona_api.bp)
        self.c = app.test_client()

    def get(self, path, qq=QQ):
        sep = "&" if "?" in path else "?"
        return self.c.get(path + sep + "qq=" + qq)

    def post(self, path, qq=QQ, **body):
        body.setdefault("qq", qq)
        return self.c.post(path, json=body)

    def test_cards_endpoint_split(self):
        """`cards` 语义不变（官方库），自建卡走 `my_cards`；两边都不发 systemPrompt。"""
        persona.make_user_card(QQ, _src())
        d = self.get("/api/persona/cards").get_json()
        self.assertEqual([c["name"] for c in d["cards"]], ["纱雾", "雷姆"])
        self.assertEqual([c["name"] for c in d["my_cards"]], ["自建小满"])
        self.assertTrue(d["my_cards"][0]["mine"])
        self.assertFalse(d["cards"][0]["mine"])
        self.assertEqual(d["my_max"], persona.USER_CARD_MAX)
        for c in d["cards"] + d["my_cards"]:
            self.assertNotIn("systemPrompt", c)

    def test_start_fields_roundtrip(self):
        """四个 v2 起点写进去、读得回来；问号文案由接口从配置带出。"""
        made = self.post("/api/persona/my_cards", name="起点卡",
                         charName="起点她", start_value=80, start_confess=35,
                         start_yandere=60, start_arousal_tier=3,
                         start_together=True).get_json()["card"]
        self.assertEqual(made["start_value"], 80)
        self.assertEqual(made["start_confess"], 35)
        self.assertEqual(made["start_yandere"], 60)
        self.assertEqual(made["start_arousal_tier"], 3)
        self.assertTrue(made["start_together"])
        d = self.get("/api/persona/my_cards?card=" + made["id"]).get_json()
        self.assertEqual(d["card"]["start_yandere"], 60)
        # 问号文案：轴说明 + 档位阶梯，前端一份都不写死
        axes = d["start_help"]["axes"]
        for k in ("value", "confess", "yandere", "proposal", "arousal"):
            self.assertIn(k, axes)
            self.assertTrue(axes[k]["body"], k)
        lad = d["start_help"]["ladders"]
        self.assertIn("恋人", [t["name"] for t in lad["value"]])
        self.assertEqual(len(lad["arousal"]), 5)

    def test_guest_gets_nothing(self):
        r = self.c.get("/api/persona/cards")
        self.assertEqual(r.get_json()["my_cards"], [])
        for meth, path in ((self.c.get, "/api/persona/my_cards"),
                           (self.c.post, "/api/persona/my_cards")):
            resp = meth(path, json={}) if meth is self.c.post else meth(path)
            self.assertEqual(resp.status_code, 403)
        self.assertEqual(self.c.post("/api/persona/my_cards/u%s_x" % QQ,
                                     json={}).status_code, 403)
        self.assertEqual(self.c.delete("/api/persona/my_cards/u%s_x" % QQ
                                       ).status_code, 403)

    def test_crud_roundtrip(self):
        r = self.post("/api/persona/my_cards", **_src(opening="来了？"))
        self.assertEqual(r.status_code, 200)
        cid = r.get_json()["card"]["id"]
        self.assertEqual(r.get_json()["card"]["systemPrompt"], "你是小满。")

        d = self.get("/api/persona/my_cards").get_json()
        self.assertEqual([c["id"] for c in d["cards"]], [cid])
        self.assertEqual(d["cards"][0]["opening"], "来了？")

        e = self.post("/api/persona/my_cards/%s" % cid, personality="慢性子")
        self.assertEqual(e.get_json()["card"]["personality"], "慢性子")
        self.assertEqual(e.get_json()["card"]["name"], "自建小满")

        one = self.get("/api/persona/my_cards?card=%s" % cid).get_json()
        self.assertEqual(one["card"]["id"], cid)

        self.assertTrue(self.c.delete("/api/persona/my_cards/%s?qq=%s"
                                      % (cid, QQ)).get_json()["ok"])
        self.assertEqual(self.get("/api/persona/my_cards").get_json()["cards"], [])

    def test_create_errors_come_back_as_400(self):
        self.assertEqual(self.post("/api/persona/my_cards", **_src(name="纱雾")
                                   ).status_code, 400)
        self.assertEqual(self.post("/api/persona/my_cards", **_src(name=""))
                         .status_code, 400)

    def test_other_persons_card_is_404_and_400(self):
        cid = persona.make_user_card(OTHER, _src())[0]["id"]
        self.assertEqual(self.get("/api/persona/my_cards?card=%s" % cid
                                  ).status_code, 404)
        self.assertEqual(self.post("/api/persona/my_cards/%s" % cid,
                                   name="改你").status_code, 400)
        self.assertEqual(self.c.delete("/api/persona/my_cards/%s?qq=%s"
                                       % (cid, QQ)).status_code, 400)

    def test_switch_to_my_card_and_slots(self):
        cid = persona.make_user_card(QQ, _src())[0]["id"]
        d = self.post("/api/persona/switch", id=cid).get_json()
        self.assertTrue(d["ok"])
        self.assertEqual(d["card"]["id"], cid)
        self.assertTrue(d["card"]["mine"])

        slots = self.get("/api/persona/slots?card=%s" % cid).get_json()
        self.assertTrue(slots["ok"])
        self.assertEqual(slots["card"], cid)
        self.assertEqual(slots["current"], 0)

        # 改名只对**有内容的槽**生效；刚切过来的是 slot 0
        renamed = self.post("/api/persona/slot_name", card=cid, slot=0,
                            name="档一").get_json()
        self.assertTrue(renamed.get("ok"), renamed)
        empty = self.post("/api/persona/slot_name", card=cid, slot=1,
                          name="档二").get_json()
        self.assertFalse(empty["ok"])

    def test_switch_by_name_finds_my_card(self):
        persona.make_user_card(QQ, _src())
        self.assertTrue(self.post("/api/persona/switch",
                                  name="自建小满").get_json()["ok"])

    def test_cannot_switch_into_another_players_card(self):
        cid = persona.make_user_card(OTHER, _src())[0]["id"]
        self.assertEqual(self.post("/api/persona/switch", id=cid).status_code, 404)
        self.assertEqual(self.get("/api/persona/slots?card=%s" % cid
                                  ).status_code, 404)

    def test_session_shows_my_card(self):
        cid = persona.make_user_card(QQ, _src())[0]["id"]
        self.post("/api/persona/switch", id=cid)
        d = self.get("/api/persona/session").get_json()
        self.assertEqual(d["card"]["id"], cid)
        self.assertEqual(d["card"]["name"], "自建小满")

    def test_session_ignores_a_foreign_id_in_state(self):
        """state 里被写进别人的卡 id（并发/手改文件）→ 读成「没在演」。"""
        cid = persona.make_user_card(OTHER, _src())[0]["id"]
        st = persona._load_state()                          # noqa: SLF001
        st[persona_api._key(QQ)] = {"card": cid}
        persona._save_state(st)                             # noqa: SLF001
        d = self.get("/api/persona/session").get_json()
        self.assertFalse((d.get("card") or {}).get("id"))


if __name__ == "__main__":
    unittest.main()
