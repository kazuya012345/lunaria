import base64
import os
import io
import json
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from email.message import Message
from types import SimpleNamespace
from unittest.mock import patch
from PIL import Image

import app
import affinity
import engine
import generation
import settings
import profile_import
from persona import NARRATION


def sample_png():
    output = io.BytesIO()
    Image.new("RGB", (8, 8)).save(output, "PNG")
    return output.getvalue()


def group_answer(*replies):
    plan = [entry if isinstance(entry, dict) else {"speaker": entry} for entry, _ in replies]
    return json.dumps(plan, ensure_ascii=False) + "\n" + "\n".join(text + "\n[/reply]" for _, text in replies)


class GroupTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        folder = patch.object(app, "DATA", Path(tmp.name))
        folder.start()
        self.addCleanup(folder.stop)
        app.setup()
        self.profiles = app.profile_from({
            **app.SAMPLE, "greeting": "", "location": "冬の港", "world": "潮の満ち引きで時間が変わる街",
            "companions": [{"name": "カイ", "style": "簡潔に話す"}, {"name": "ユイ", "relationship": "同僚"}]
        })
        with app.database() as db:
            self.room = app.create_room(db, self.profiles, "stars")

    def wait(self, mid, status="done"):
        for _ in range(300):
            with app.database(write=False) as db:
                turns = app.entries(db, self.room)
                deleting = bool(db.deleted_images)
            m = next(x for x in turns if x["id"] == mid)
            if m["status"] != "pending" and not (deleting and m["meta"].get("replaces_image")):
                self.assertEqual(m["status"], status, m["detail"])
                return turns
            time.sleep(0.02)
        self.fail("Timed out")

    def api(self, method, path, body=None, *, peer="127.0.0.1", local="127.0.0.1", host="localhost:8765", headers=None):
        handler = app.Handler.__new__(app.Handler)
        handler.command, handler.path = method, path
        handler.server = SimpleNamespace(server_port=8765)
        handler.client_address = (peer, 54321)
        handler.connection = SimpleNamespace(getsockname=lambda: (local, 8765))
        data = json.dumps(body or {}).encode()
        handler.headers = Message()
        handler.headers["Host"] = host
        for name, value in (headers or {}).items():
            handler.headers[name] = value
        handler.headers["Content-Type"] = "application/json"
        handler.headers["Content-Length"] = str(len(data))
        handler.rfile = io.BytesIO(data)
        replies = []
        handler.send = lambda status, data, *mime: replies.append((status, data))
        handler.handle_request()
        return replies.pop()

    def test_lan_connection_without_credentials(self):
        lan = {"peer": "192.168.10.19", "local": "192.168.10.5", "host": "192.168.10.5:8765"}
        self.assertEqual(self.api("GET", "/", **lan)[0], 200)
        self.assertEqual(self.api("GET", "/api/rooms", **lan)[0], 200)
        path = "/api/rooms/" + self.room
        data = {"room_name": "LAN から更新"}
        self.assertEqual(self.api("PUT", path, data, **lan, headers={"Origin": "http://" + lan["host"]})[0], 200)
        self.assertEqual(self.api("GET", path)[1]["room_name"], data["room_name"])
        for host in ("unknown.example:8765", "192.168.10.9:8765", "192.168.10.5:9000"):
            self.assertEqual(self.api("GET", path, **{**lan, "host": host})[0], 403)
        for origin in ("https://unknown.example", "http://192.168.10.5:9000", "null"):
            self.assertEqual(self.api("PUT", path, {"room_name": "invalid"}, **lan, headers={"Origin": origin})[0], 403)
        self.assertEqual(self.api("GET", path, **{**lan, "peer": "203.0.113.2"},
                                  headers={"X-Forwarded-For": "192.168.10.19"})[0], 403)
        self.assertEqual(self.api("GET", path, **{**lan, "local": "203.0.113.2", "host": "203.0.113.2:8765"})[0], 403)
        self.assertEqual(self.api("GET", path)[1]["room_name"], data["room_name"])

    def test_room_name_is_independent_of_story_and_fork(self):
        profile = {**self.profiles, "title": "冬の港", "introduction": "汽笛が響いた。"}
        code, room = self.api("POST", "/api/rooms", {"room_name": "港での再会", "profile": profile})
        self.assertEqual(code, 200)
        path = "/api/rooms/" + room["id"]
        before = self.api("GET", path)[1]
        code, _ = self.api("PUT", path, {"room_name": "第一章"})
        self.assertEqual(code, 200)
        renamed = self.api("GET", path)[1]
        self.assertEqual((renamed["room_name"], renamed["profile"], renamed["messages"]),
                         ("第一章", before["profile"], before["messages"]))
        self.assertEqual(next(r for r in self.api("GET", "/api/rooms")[1] if r["id"] == room["id"])["room_name"], "第一章")
        fork = self.api("POST", path + "/fork")[1]
        self.assertEqual(fork["room_name"], "第一章")
        self.api("PUT", "/api/rooms/" + fork["id"], {"room_name": "別の道"})
        self.assertEqual(self.api("PUT", path, {"room_name": "長" * 81})[0], 400)
        self.assertEqual(self.api("GET", path)[1]["room_name"], "第一章")

    def test_startup_serves_chat_without_managing_comfy(self):
        with patch.object(app, "ThreadingHTTPServer") as server, patch.object(app.sys, "argv", ["app.py"]), \
             patch.object(app.os, "umask"), patch.object(app.signal, "signal"), patch("builtins.print"), \
             patch.object(engine, "online", side_effect=AssertionError("startup probed ComfyUI")), \
             patch("subprocess.Popen", side_effect=AssertionError("startup launched a process")):
            app.main()
            server.return_value.__enter__.return_value.serve_forever.assert_called_once()
            self.assertEqual(server.call_args.args[0][0], "0.0.0.0")
            with patch.object(app.sys, "argv", ["app.py", "--local-only"]):
                app.main()
            self.assertEqual(server.call_args.args[0][0], "127.0.0.1")
        self.assertFalse((app.DATA / "comfy.log").exists())

    def test_parameters_follow_each_speaker_across_retry_fork_and_undo(self):
        config = [{"name":"警戒心", "meaning":"初対面の相手に身構える程度", "initial":60},
                  {"name":"疲労", "meaning":"体力を消耗している程度", "initial":20}]
        profile = {**self.profiles, "parameters": config}
        self.room = self.api("POST", "/api/rooms", {"profile": profile})[1]["id"]
        path = "/api/rooms/" + self.room
        room = self.api("GET", path)[1]
        wary, tired = [p["id"] for p in room["profile"]["parameters"]]
        first, second = room["profile"]["companions"]
        initial = room["parameter_values"]
        self.assertTrue(all(v == {wary:60, tired:20} for v in initial.values()))
        def judged(number, value):
            return {"speaker": number, "parameters": {"警戒心": {"value":value, "reason":"鍵を預けてくれた"},
                    "疲労":{"value":True,"reason":"無効な型"}, "未知":{"value":0,"reason":"未登録"}}}
        one = judged(1, 42)
        two = judged(2, 67)
        truncated = group_answer((one, "鍵を大事にしまう。"), (two, "少しためらう。")).removesuffix("[/reply]")
        response = {"choices":[{"message":{"content":truncated}, "finish_reason":"length"}]}
        with patch.object(engine, "request", return_value=response) as model:
            mid = app.enqueue(self.room, {"kind":"text", "content":"鍵を渡す"})["id"]
            self.wait(mid, "failed")
        self.assertEqual(model.call_count, 1)
        system = model.call_args.args[2]["messages"][0]["content"]
        self.assertIn("初対面の相手に身構える程度", system)
        self.assertIn('"警戒心": 60', system)
        partial = self.api("GET", path)[1]
        self.assertEqual(partial["parameter_values"]["lead"], {wary:42, tired:20})
        self.assertEqual(partial["parameter_values"][first["id"]], initial[first["id"]])
        with patch.object(engine, "generate_text", return_value=group_answer((two, "考えておこう。"))) as model:
            self.wait(app.enqueue(self.room, {"retry": mid})["id"])
        self.assertEqual(model.call_count, 1)
        done = self.api("GET", path)[1]
        self.assertEqual(done["parameter_values"][first["id"]][wary], 67)
        self.assertEqual(done["parameter_values"][second["id"]][wary], 60)
        self.assertEqual(done["messages"][-1]["meta"]["parameters"][wary]["before"], 60)
        self.assertEqual(done["messages"][-1]["meta"]["unchanged_parameters"], [{"name":"疲労", "value":20}])
        fork = self.api("POST", path + "/fork")[1]
        self.assertEqual(fork["parameter_values"], done["parameter_values"])
        with patch.object(engine, "generate_text", return_value=group_answer((1, "ここで待つよ。"))) as model:
            next_mid = app.enqueue(self.room, {"kind":"text", "content":"待っていて"})["id"]
            latest = self.wait(next_mid)[-1]["meta"]
        self.assertNotIn("parameters", latest)
        self.assertEqual(latest["unchanged_parameters"], [{"name":"警戒心", "value":42}, {"name":"疲労", "value":20}])
        self.assertIn('"警戒心": 42', model.call_args.args[1][0][1])
        self.assertIn('"警戒心": 67', model.call_args.args[1][0][1])
        self.assertEqual(self.api("GET", path)[1]["parameter_values"], done["parameter_values"])
        self.api("POST", path + "/undo", {"message": next_mid})
        self.api("POST", path + "/undo", {"message": mid})
        self.assertEqual(self.api("GET", path)[1]["parameter_values"], initial)
        self.assertEqual(self.api("GET", "/api/rooms/" + fork["id"])[1]["parameter_values"], done["parameter_values"])

    def test_validate_parameters_and_use_them_in_solo_chat_without_affinity(self):
        p = {"name":"緊張", "meaning":"人前での緊張の強さ", "initial":80}
        for config in ([p, p], [{**p, "meaning":" "}], [{**p, "initial":101}], [{**p, "initial":False}]):
            self.assertEqual(self.api("POST", "/api/rooms", {"profile":{"name":"唯","parameters":config}})[0], 400)
        self.room = self.api("POST", "/api/rooms", {"profile":{"name":"唯", "parameters":[p]}})[1]["id"]
        path = "/api/rooms/" + self.room
        key = self.api("GET", path)[1]["profile"]["parameters"][0]["id"]
        answer = group_answer(({"speaker":1,"parameters":{"緊張":{"value":55,"reason":"深呼吸した"}}}, "「落ち着いたよ」"))
        with patch.object(engine, "generate_text", return_value=answer) as model:
            turns = self.wait(app.enqueue(self.room, {"kind":"text", "content":"深呼吸しよう"})["id"])
        self.assertEqual((model.call_count, turns[-1]["meta"]["parameters"][key]["value"]), (1, 55))
        with patch.object(engine, "request", return_value={"choices":[{"message":{"content":"「ありがとう」"}, "finish_reason":"stop"}]}):
            self.wait(app.enqueue(self.room, {"kind":"text", "content":"どう？"})["id"])
        self.assertEqual(self.api("GET", path)[1]["parameter_values"]["lead"][key], 55)

    def test_import_review_and_opening(self):
        source = ("**紗和**\n基本プロフィール\n\\- 年齢：17歳\n\\- 学年：高校2年生\n\\- 身長：159cm\n"
                  "外見\n- 髪飾り：大きな赤いリボン\n舞台設定\n場所：甲子園のアルプススタンド\n"
                  "シチュエーション\n応援の休憩時間、僕は幼馴染の紗和に話しかけられる。\n導入\n・・・・導入文章を記載")
        opening = "吹奏楽部の音が途切れた。紗和がこちらに気づいて手を振る。"
        model_draft = {"characters": [{"name": "紗和", "basics": "17歳、高校2年生、159cm",
                                       "appearance": "大きな赤いリボン", "relationship": "幼馴染"}],
                       "location": "甲子園のアルプススタンド", "scenario": "応援の休憩中に紗和が僕に話しかける。",
                       "introduction": opening}
        self.api("PUT", "/api/settings", {"model": "selected-model"})
        _, previous = self.api("GET", "/api/rooms")
        def respond(base, path, payload, **kwargs):
            self.assertEqual(payload["model"], "selected-model")
            self.assertEqual(payload["messages"][1]["content"], source)
            return {"choices": [{"message": {"content": json.dumps(model_draft, ensure_ascii=False)}}]}
        with patch.object(engine, "request", respond):
            code, result = self.api("POST", "/api/profile-import", {"source": source})
        self.assertEqual(code, 200, result)
        self.assertEqual(self.api("GET", "/api/rooms")[1], previous)
        draft = result["profile"]
        self.assertEqual(draft["introduction"], opening)
        self.assertIn("159cm", draft["basics"])
        draft.update(introduction="*赤いリボンが揺れる。*\n\n演奏が止んだ。", greeting="見に来てくれたの？")
        code, result = self.api("POST", "/api/rooms", {"profile": draft})
        self.assertEqual(code, 200)
        rid = result["id"]
        room = self.api("GET", "/api/rooms/" + rid)[1]
        self.assertEqual([m["content"] for m in room["messages"]], [draft["introduction"], draft["greeting"]])
        self.assertTrue(room["messages"][0]["meta"]["narrator"])
        self.assertEqual(room["messages"][1]["meta"]["speaker"], "紗和")
        with app.database() as db:
            history = app.recent_history(db, rid, room["profile"], for_story=True)
        with patch.object(engine, "generate_text", return_value="うれしい。") as generate:
            engine.reply(settings.defaults(), room["profile"], [*history, ("user", "こんにちは")], app.cast(room["profile"])[0])
        messages = generate.call_args.args[1]
        self.assertIn(draft["basics"], messages[0][1])
        self.assertIn(draft["scenario"], messages[0][1])
        self.assertIn(("assistant", draft["introduction"]), messages)

    def test_scripted_opening_repeated_speaker_and_narration(self):
        name = "ミゼル・ネクロリア"
        content = ["霧が「忘れられた墓地」を覆う。", "……だれ。", "少女が杖を握った。",
                   "……あなた、侵入者さん？", "骸骨兵が現れた。"]
        intro = "\n\n".join([content[0], "**ミゼル**", content[1], content[2], "ミゼル", content[3], content[4]])
        source = "### 導入文\n" + intro + "\n### 世界観\n雨の国"
        with patch.object(engine, "generate_text", return_value=json.dumps({
            "characters": [{"name": name, "greeting": "「……だれ。」"}, {"name": "カイ", "greeting": "待って。"}]
        })):
            code, draft = self.api("POST", "/api/profile-import", {"source": source})
        self.assertEqual(code, 200, draft)
        profile = draft["profile"]
        self.assertEqual(profile["introduction"], intro)
        code, room = self.api("POST", "/api/rooms", {"profile": profile})
        self.assertEqual(code, 200, room)
        rid = room["id"]
        rows = self.api("GET", "/api/rooms/" + rid)[1]["messages"]
        self.assertEqual([m["content"] for m in rows], [*content, "待って。"])
        self.assertEqual([m["meta"]["speaker"] for m in rows], ["ナレーション", name, "ナレーション", name, "ナレーション", "カイ"])
        self.assertEqual([m["meta"].get("speaker_id") for m in rows[:5]], [None, "lead", None, "lead", None])
        with app.database(write=False) as db:
            history = app.recent_history(db, rid, profile, db.message(rid, rows[3]["id"])["seq"] + 1)
            self.assertEqual([m for _, m in history], [r["meta"]["speaker"] + "：" + r["content"] for r in rows[:4]])
        self.assertEqual(app.opening_script("ミゼル\n\n誰だろう。", [name, "ミゼル・レオン"]), [])
        self.assertEqual(app.opening_script("カイ：戻ろう。\nミゼル：うん。", ["カイ", name]),
                         [("カイ", "戻ろう。"), (name, "うん。")])

    def test_existing_scripted_opening_keeps_scene_links_and_later_history(self):
        profile = app.profile_from({"name": "ミゼル・ネクロリア", "greeting": "誰？",
                                    "introduction": "ミゼル：誰？\n\n霧が晴れた。\n\nミゼル\n\n待って。"})
        with app.database() as db:
            rid = self.room
            db.rooms[rid]["profile"] = profile
            intro = app.insert_message(db, rid, "assistant", "text", profile["introduction"], meta={"narrator": True})
            old = app.insert_message(db, rid, "assistant", "text", "誰？", meta={"speaker_id":"lead","speaker":profile["name"]})
            user = app.insert_message(db, rid, "user", "text", "立ち止まる。")
            reply = app.insert_message(db, rid, "assistant", "text", "誰？", meta={"speaker_id":"lead","reply_to":user})
            job = app.insert_message(db, rid, "user", "request", "場面", meta={"scene_message_ids":[old]})
        app.setup()
        with app.database(write=False) as db:
            rows = db.messages(rid)
            self.assertEqual([r["content"] for r in rows], ["誰？", "霧が晴れた。", "待って。", "立ち止まる。", "誰？", "場面"])
            self.assertEqual([r["id"] for r in rows[3:]], [user, reply, job])
            self.assertEqual((rows[0]["id"], rows[-1]["meta"]["scene_message_ids"]), (intro, [intro]))
            self.assertEqual([r["seq"] for r in rows], sorted({r["seq"] for r in rows}))
        app.setup()
        with app.database(write=False) as db:
            self.assertEqual(db.messages(rid), rows)

    def test_idea_creates_editable_draft_with_separate_player_and_three_partners(self):
        source = "僕は路線図を作る透。霧の駅で駅員、車掌、旅人と出会う。"
        player = {"name": "透", "role": "測量士", "style": "一人称は僕"}
        idea = {"protagonist": player, "characters": [{"name": n} for n in ["駅員", "車掌", "旅人"]],
                "world": "地図の外に線路が延びる町", "location": "霧の駅", "scenario": "消えた番線を探す",
                "introduction": "*発車ベルが鳴り、駅員が古い地図を差し出した。*"}
        before = self.api("GET", "/api/rooms")[1]
        with patch.object(engine, "generate_text", return_value=json.dumps(idea)) as model:
            code, result = self.api("POST", "/api/profile-import", {"mode": "generate", "source": source})
        self.assertEqual(code, 200)
        turns = model.call_args.args[1]
        self.assertEqual(turns[-1], ("user", source))
        self.assertIn("矛盾なく創作", turns[0][1])
        self.assertIn("10行以上", turns[0][1])
        self.assertEqual(self.api("GET", "/api/rooms")[1], before)
        draft = result["profile"]
        self.assertEqual(draft["protagonist"], player)
        self.assertEqual([p["name"] for p in app.cast(draft)], ["駅員", "車掌", "旅人"])
        draft["protagonist"]["name"] = "悠"
        code, result = self.api("POST", "/api/rooms", {"profile": draft})
        self.assertEqual(code, 200)
        self.room = result["id"]
        path = "/api/rooms/" + self.room
        room = self.api("GET", path)[1]
        self.assertEqual([m["content"] for m in room["messages"]], [idea["introduction"]])
        self.assertEqual(room["profile"]["protagonist"]["name"], "悠")
        answer = group_answer(({"speaker":1, "delta":0, "reason":"挨拶", "actions":[]}, "こちらです。"))
        with patch.object(engine, "generate_text", return_value=answer) as model:
            self.wait(app.enqueue(self.room, {"kind":"text", "content":"地図を見せてください"})["id"])
        prompt = model.call_args.args[1][0][1]
        self.assertIn("【主人公（ユーザーが演じる人物）】\n名前：悠", prompt)
        self.assertIn("一人称は僕", prompt)
        roster = json.loads(next(l.split("：", 1)[1] for l in prompt.splitlines() if l.startswith("今回発言できる人物")))
        self.assertEqual([p["名前"] for p in roster], ["駅員", "車掌", "旅人"])
        self.assertEqual(self.api("POST", path + "/fork")[1]["profile"]["protagonist"], draft["protagonist"])
        legacy = dict(room["profile"])
        del legacy["protagonist"]
        self.assertEqual(self.api("PUT", path, {"profile": legacy})[0], 200)
        self.assertEqual(self.api("GET", path)[1]["profile"]["protagonist"], draft["protagonist"])
        self.assertEqual(self.api("PUT", path, {"profile": {**legacy, "protagonist": {"name": "長"*81}}})[0], 400)
        self.assertEqual(self.api("PUT", path, {"profile": {**legacy, "protagonist": {}}})[0], 200)
        self.assertEqual(self.api("GET", path)[1]["profile"]["protagonist"], {})

    def test_generation_and_classification_have_distinct_defaults_and_error_handling(self):
        idea = {"characters": [{"name":"栞"}], "protagonist":{"role":"旅人"}, "scenario":"始発を待つ",
                "location":"駅舎", "introduction":"*窓が開く。*"}
        with patch.object(engine, "generate_text", side_effect=["{}", json.dumps(idea)]) as model:
            code, result = self.api("POST", "/api/profile-import", {"mode":"generate", "source":" "})
        self.assertEqual((code, model.call_count), (200, 2))
        self.assertEqual(result["profile"]["protagonist"], {"role":"旅人"})
        self.assertIn("おまかせ", model.call_args.args[1][1][1])
        with patch.object(engine, "generate_text") as model:
            for payload in ({"source":""}, {"mode":"typo", "source":"山"}, {"mode":"generate", "source":123}):
                self.assertEqual(self.api("POST", "/api/profile-import", payload)[0], 400)
            model.assert_not_called()
        with patch.object(engine, "generate_text", return_value=json.dumps({**idea, "protagonist":{"role":"新人駅員"}})) as model:
            code, result = self.api("POST", "/api/profile-import", {"source":"僕は新人駅員。話し相手は栞。\n導入\n*足音が響く。*"})
        self.assertEqual((code, result["profile"]["protagonist"], result["profile"]["introduction"]),
                         (200, {"role":"新人駅員"}, "*足音が響く。*"))
        self.assertIn("資料にない事実を創作せず", model.call_args.args[1][0][1])

    def test_rainy_bus_stop_idea_recovers_from_malformed_affinity_rules(self):
        source = "中学生の少女と雨の中すでに使われていないバス停で一緒になった"
        idea = {"protagonist": {"role": "雨宿り中の通行人"}, "location": "廃止されたバス停",
                "scenario": "雨が強くなり同じ屋根の下に立った。", "introduction": "*古い時刻表に雨粒が当たる。*"}
        def answer(rules):
            return json.dumps({**idea, "characters": [{"name": "澪", "affinity": {"initial": 35, "rules": rules}}]},
                              ensure_ascii=False)
        route, body = "/api/profile-import", {"mode": "generate", "source": source}
        first = answer({"+10": "傘を差し出す"})
        with patch.object(engine, "generate_text", side_effect=[first, answer({})]) as model:
            status, response = self.api("POST", route, body)
        self.assertEqual((status, model.call_count), (200, 2))
        turns = model.call_args.args[1]
        self.assertIn("最低好感度の指定がなければ必ず {}", turns[0][1])
        self.assertEqual(turns[-2], ("assistant", first))
        self.assertIn("characters[0].affinity.rules", turns[-1][1])
        self.assertIn("0〜100の整数", turns[-1][1])
        draft = response["profile"]
        self.assertEqual(draft["affinity"], {"mode": "auto", "initial": 35, "rules": {}})
        self.assertNotIn("rule_warnings", draft)

        mixed = answer({"相談する": 60, "立ち去る": -10, "+5": "耳を傾ける"})
        for retry in (mixed, "{}", engine.EngineError("応答待ちがタイムアウトしました。")):
            with self.subTest(retry=type(retry).__name__), patch.object(engine, "generate_text", side_effect=[mixed, retry]):
                status, response = self.api("POST", route, body)
                self.assertEqual(status, 200)
                draft = response["profile"]
                self.assertEqual(draft["rule_warnings"], ["澪"])
                self.assertEqual(draft["affinity"]["rules"], {"相談する": 60})
                self.assertEqual(draft["introduction"], idea["introduction"])
        status, room = self.api("POST", "/api/rooms", {"profile": draft})
        self.assertEqual(status, 200)
        stored = self.api("GET", "/api/rooms/" + room["id"])[1]["profile"]
        self.assertEqual(stored["affinity"], draft["affinity"])
        self.assertNotIn("rule_warnings", stored)

        with patch.object(engine, "generate_text", return_value=mixed):
            status, response = self.api("POST", route, {"source": source})
        self.assertEqual(status, 502)
        self.assertIn("characters[0].affinity.rules", response["error"])

    def test_classify_save_and_address_fifteenth_partner(self):
        names = "葵 楓 渚 澪 凪 紬 栞 蓮 蒼 律 環 悠 杏 梓 蘭".split()
        people = [{"name":name, "role":f"担当{i}", "affinity":{"initial":40+i}} for i, name in enumerate(names)]
        player = {"name":"泉", "role":"主催者"}
        source = "主人公は泉。参加者の資料\n" + "\n".join(p["name"] + "：" + "作業の記録。" * 200 for p in people)
        self.assertGreater(len(source), 16000)
        for count in (15, 16):
            with self.subTest(count=count):
                listed = people if count == 15 else people + [{"name":"灯"}]
                answer = {"characters":listed, "protagonist":player, "introduction":"*泉が会場に入った。*",
                          "other_characters":[] if count == 15 else ["灯"]}
                with patch.object(engine, "generate_text", return_value=json.dumps(answer)) as generate:
                    status, result = self.api("POST", "/api/profile-import", {"source":source})
                self.assertEqual(status, 200)
                draft = result["profile"]
                self.assertEqual([p["name"] for p in app.cast(draft)], names)
                self.assertEqual(draft["other_characters"], [] if count == 15 else ["灯"])
                self.assertEqual(draft["protagonist"], player)
                self.assertIn("1〜15人", generate.call_args.args[1][0][1])
                self.assertNotIn("max_tokens", generate.call_args.kwargs)
        draft["companions"][-1]["style"] = "穏やかな敬語"
        for person in [draft, *draft["companions"]]:
            person.update(basics="記" * 1600, appearance="青" * 1600)
        status, created = self.api("POST", "/api/rooms", {"profile":draft})
        self.assertEqual(status, 200)
        self.room = created["id"]
        stored = self.api("GET", "/api/rooms/" + self.room)[1]["profile"]
        self.assertEqual([p["affinity"]["initial"] for p in app.cast(stored)], list(range(40,55)))
        last = stored["companions"][-1]
        self.assertEqual((last["name"], last["style"]), ("蘭", "穏やかな敬語"))
        answer = group_answer(({"speaker":15,"delta":0,"reason":"挨拶","actions":[]}, "お待ちしていました。"))
        with patch.object(engine, "generate_text", return_value=answer) as model:
            messages = self.wait(app.enqueue(self.room, {"kind":"text","content":"蘭さん。","target":last["id"]})["id"])
        model.assert_called_once()
        self.assertEqual(messages[-1]["meta"]["speaker_id"], last["id"])
        answer = group_answer(*[({"speaker":n, "delta":0, "reason":"点呼", "actions":[]}, f"{name}です。")
                                for n, name in enumerate(names, 1)])
        with patch.object(engine, "generate_text", return_value=answer) as model:
            messages = self.wait(app.enqueue(self.room, {"kind":"text","content":"皆さん、自己紹介を。","target":"all"})["id"])
        model.assert_called_once()
        self.assertEqual([m["meta"]["speaker"] for m in messages[-15:]], names)
        with patch.object(engine, "generate_text") as model:
            self.assertEqual(self.api("POST", "/api/profile-import", {"source":"字"*64001})[0], 400)
            model.assert_not_called()

    def test_profile_creation_and_repair_send_no_output_cap_to_abyss(self):
        conf = {**settings.defaults(), "provider": "abyss", "model": "local-model"}
        source = "設定資料。" * 3000
        raw = {"characters": [{"name": f"部員{i}"} for i in range(1, 16)], "protagonist": {},
               "location": "部室", "scenario": "新入部員を迎える", "introduction": "部室に全員が集まった。"}
        responses = [{"choices": [{"message": {"content": text}}]} for text in ("{", json.dumps(raw))]
        for mode in ("classify", "generate"):
            with self.subTest(mode=mode), patch.object(engine, "request", side_effect=responses) as send:
                draft = profile_import.classify(conf, source, app.PERSONAL, app.FIELDS, mode=mode)
                self.assertEqual(len(app.cast(draft)), 15)
                self.assertEqual(send.call_count, 2)
                for call in send.call_args_list:
                    payload = call.args[2]
                    self.assertNotIn("max_tokens", payload)
                    self.assertNotIn("max_completion_tokens", payload)
                    self.assertIs(payload["strata_checkpoint"], False)
                    self.assertEqual(payload["reasoning_effort"], conf["abyss_aux_effort"])
                    self.assertEqual(payload["messages"][1]["content"], source)
                self.assertIn("修正", send.call_args.args[2]["messages"][-1]["content"])

    def test_written_opening_and_invalid_import(self):
        opening = "風が止む。\n\n「聞こえた？」"
        source = "灯、澪、星の三人。\n### 導入文\n" + opening + "\n### 舞台設定\n雪の山"
        characters = [{"name": n, "reference": "untrusted", "id": "reused"} for n in ("灯", "澪", "星")]
        answer = json.dumps({"characters": characters, "introduction": "別の文章。"})
        with patch.object(engine, "generate_text", side_effect=["JSONではない", answer]) as generate:
            code, result = self.api("POST", "/api/profile-import", {"source": source})
        self.assertEqual(code, 200)
        self.assertEqual(generate.call_count, 2)
        draft = result["profile"]
        self.assertEqual(draft["introduction"], opening)
        self.assertEqual([p["name"] for p in draft["companions"]], ["澪", "星"])
        self.assertNotIn("reference", draft["companions"][0])
        self.assertNotIn("id", draft["companions"][1])
        self.assertEqual(profile_import.written_opening("導入\n・・・・導入文章を記載"), "")
        four = [*characters, {"name":"凪"}]
        with patch.object(engine, "generate_text", return_value=json.dumps({"characters": four, "introduction": opening})):
            status, result = self.api("POST", "/api/profile-import", {"source": "登場人物"})
            self.assertEqual(status, 200)
            self.assertEqual([p["name"] for p in app.cast(result["profile"])], ["灯", "澪", "星", "凪"])
            self.assertEqual(result["profile"]["other_characters"], [])
        with patch.object(engine, "generate_text", return_value="{}"):
            self.assertEqual(self.api("POST", "/api/profile-import", {"source": "場面"})[0], 502)
        with patch.object(engine, "generate_text") as generate:
            self.assertEqual(self.api("POST", "/api/profile-import", {"source": " "})[0], 400)
            generate.assert_not_called()

    def test_cast_and_prompt(self):
        calls = []
        def model(base, path, payload, **kwargs):
            self.assertEqual(payload["reasoning_effort"], "medium")
            calls.append(payload["messages"])
            numbers = (1, 2, 3) if len(calls) == 1 else (3,)
            answer = group_answer(*[(n, "ここにいるよ。") for n in numbers])
            return {"choices": [{"message": {"content": answer, "reasoning_content": "下書き"}}]}
        with patch.object(engine, "request", model):
            turns = self.wait(app.enqueue(self.room, {"kind": "text", "content": "みんな、いる？", "target": "all"})["id"])
            self.assertEqual(len(calls), 1)
            self.assertEqual([m["meta"]["speaker"] for m in turns[1:]], ["星乃 澪", "カイ", "ユイ"])
            system = calls[0][0]["content"]
            for term in ["台詞と地の文", "台詞も地の文も、必ず自然な日本語で", "冬の港", "潮の満ち引き", "MiniMax H3 Image"]:
                self.assertIn(term, system)
            for seq, person in enumerate(app.cast(self.profiles)):
                self.assertIn("名前：" + person["name"], system)
                self.assertEqual(turns[seq + 1]["content"], "ここにいるよ。")
            target = self.profiles["companions"][1]["id"]
            for selected in ("auto", target):
                turns = self.wait(app.enqueue(self.room, {"kind": "text", "content": "ユイ、聞こえる？", "target": selected})["id"])
                self.assertEqual(turns[-1]["meta"]["speaker_id"], target)
                self.assertEqual(turns[-2]["role"], "user")
                self.assertIn({"role": "assistant", "content": group_answer((1, "ここにいるよ。"))}, calls[-1])
                self.assertIn("名前：カイ", calls[-1][0]["content"])
            self.assertEqual(len(calls), 3)
        with self.assertRaises(app.Problem):
            app.profile_from({**self.profiles, "companions": [{"name": str(i)} for i in range(15)]})
        with self.assertRaises(app.Problem):
            app.enqueue(self.room, {"kind":"request","content":"集合写真"})

    def test_key_scope(self):
        conf = settings.update(settings.defaults(), {"api_key":"test-only"})
        public = settings.public(conf)
        self.assertTrue(public["has_key"])
        self.assertNotIn("api_key", public)
        self.assertEqual(settings.update(conf, {"chat_url":"http://127.0.0.1:9999/v1"})["api_key"], "")
        self.assertEqual(settings.update(conf, {"image_url":"http://localhost:9100"})["api_key"], "test-only")

    def test_solo_reply_and_affinity_receive_full_room_history(self):
        profile = {**self.profiles, "companions":[], "affinity":{"mode":"auto","initial":50,"rules":{}}}
        history = []
        with app.database() as db:
            self.room = app.create_room(db, profile, "stars")
            for i in range(30):
                role = "assistant" if i % 2 else "user"
                body = f"会話{i}。" + ("昔の約束。" * 2500 if i == 15 else "")
                app.insert_message(db, self.room, role, "text", body)
                history.append({"role":role, "content":body})
        history.append({"role":"user", "content":"約束を覚えている？"})
        responses = [{"choices":[{"message":{"content":content}}]} for content in
                     ('{"delta":0,"reason":"日常会話","actions":[]}', "覚えているよ。")]
        with patch.object(engine, "request", side_effect=responses) as request:
            self.wait(app.enqueue(self.room, {"kind":"text", "content":history[-1]["content"]})["id"])
        judgment, reply = [call.args[2] for call in request.call_args_list]
        self.assertNotIn("max_tokens", judgment)
        self.assertIn(history[0]["content"], judgment["messages"][1]["content"])
        self.assertNotIn("max_tokens", reply)
        self.assertEqual(reply["messages"][1:], history)

    def test_one_call_with_three_affinities_across_chat_backends(self):
        def with_score(person):
            return {**person, "affinity": {"mode": "auto", "initial": 50, "rules": {}}}
        profile = with_score(self.profiles)
        profile["companions"] = [with_score(p) for p in self.profiles["companions"]]
        for provider in ("abyss", "compatible", "ollama", "comfy"):
            with self.subTest(provider=provider):
                with app.database() as db:
                    self.room = app.create_room(db, profile, "stars")
                self.api("PUT", "/api/settings", {"provider": provider, "model": "local-model",
                         "compatible_reply_effort": "high", "compatible_aux_effort": "none"})
                answer = group_answer(*[({"speaker": n, "delta": n, "reason": "ありがとう", "actions": []},
                                         "ありがとう。") for n in [2, 3, 1]])
                result = {"message": {"content": answer}} if provider == "ollama" else {"choices": [{"message": {"content": answer}}]}
                if provider == "comfy":
                    result = {"TextGenerateV2":{"input":{"required":{"max_length":["INT", {"max":65536}]}}}}
                with patch.object(engine, "request", return_value=result) as send, \
                     patch.object(engine, "run", return_value={"3": {"text": [answer]}}) as graph:
                    turns = self.wait(app.enqueue(self.room, {"kind": "text", "content": "みんな元気？"})["id"])
                    send.assert_called_once()
                    if provider == "comfy":
                        self.assertEqual(send.call_args.args[1], "/object_info/TextGenerateV2")
                        graph.assert_called_once()
                        self.assertEqual(graph.call_args.args[1]["2"]["inputs"]["max_length"], 65536)
                    else:
                        graph.assert_not_called()
                        payload = send.call_args.args[2]
                        if provider == "abyss":
                            self.assertNotIn("max_tokens", payload)
                        elif provider == "ollama":
                            self.assertNotIn("num_predict", payload.get("options", {}))
                        else:
                            self.assertNotIn("max_tokens", payload)
                            self.assertEqual(payload["reasoning_effort"], "high")
                self.assertEqual([m["meta"]["speaker"] for m in turns[1:]], ["カイ", "ユイ", profile["name"]])
                self.assertEqual([m["meta"]["affinity"]["score"] for m in turns[1:]], [52, 53, 51])

    def test_group_rejects_invalid_or_incomplete_reply_without_updating_affinity(self):
        profile = {**self.profiles, "affinity": {"mode": "auto", "initial": 40, "rules": {}}}
        with app.database() as db:
            self.room = app.create_room(db, profile, "stars")
        judged = {"speaker": 1, "delta": 4, "reason": "親切", "actions": []}
        for answer, target in [(group_answer((2, "別の人")), "lead"),
                               (group_answer((judged, "一人だけ")), "all"),
                               (group_answer((judged, "一回目"), (judged, "二回目")), "auto"),
                               (group_answer((judged, "途中まで")).removesuffix("[/reply]"), "lead")]:
            with self.subTest(answer=answer), patch.object(engine, "generate_text", return_value=answer) as model:
                mid = app.enqueue(self.room, {"kind": "text", "content": "どうしたの？", "target": target})["id"]
                turns = self.wait(mid, "failed")
                self.assertEqual(model.call_count, 1 + settings.DEFAULT_CHAT_DECODE_RETRIES)
                self.assertFalse(any(m["status"] == "done" and m["meta"].get("reply_to") == mid for m in turns))
                self.assertEqual(self.api("GET", "/api/rooms/" + self.room)[1]["scores"], {})

    def test_auto_retry_discards_unreadable_reply_before_publishing(self):
        path = "/api/rooms/" + self.room
        self.assertEqual(self.api("PUT", "/api/settings", {"chat_decode_retries": 1})[0], 200)
        seen = []
        raw = group_answer((1, "破棄される本文"))
        accepted = group_answer((2, "表示される本文"))

        def stream(conf, turns, *, on_text, **kwargs):
            first = not seen
            answer = raw if first else accepted
            on_text(answer)
            seen.append(self.api("GET", path)[1]["messages"])
            if first:
                answer += "余分な返信\n"
                on_text(answer)
            return answer

        with patch.object(engine, "generate_text", side_effect=stream) as model:
            mid = app.enqueue(self.room, {"kind": "text", "content": "誰か答えて"})["id"]
            rows = self.wait(mid)
        self.assertEqual(model.call_count, 2)
        self.assertEqual([[m["role"] for m in snapshot] for snapshot in seen], [["user"], ["user"]])
        self.assertEqual(seen[-1][0]["meta"]["auto_retry"], 1)
        self.assertEqual([m["content"] for m in rows], ["誰か答えて", "表示される本文"])

    def test_rejected_stream_discards_completed_speakers_and_manual_retry_calls_model(self):
        profile = app.profile_from({**self.profiles, "affinity": {"mode": "auto", "initial": 40, "rules": {}},
                                    "parameters": [{"name": "警戒心", "initial": 60, "meaning": "警戒する度合い"}]})
        judge = {"speaker": 1, "delta": 3, "reason": "親切", "actions": [],
                 "parameters": {"警戒心": {"value": 45, "reason": "信頼"}}}
        rejected = group_answer((judge, "破棄する本文")) + "\n"
        for retries in (5, 0):
            with self.subTest(retries=retries), app.database() as db:
                db.preferences.update(provider="compatible", chat_decode_retries=retries)
                self.room = app.create_room(db, profile, "stars")
            path = "/api/rooms/" + self.room
            initial = self.api("GET", path)[1]

            def model(base, endpoint, body, **kwargs):
                frames = [{"choices": [{"delta": {"content": rejected}}]},
                          {"choices": [{"delta": {}, "finish_reason": "content_filter"}]}]
                response = io.BytesIO("".join("data: " + json.dumps(f) + "\n\n" for f in frames).encode())
                response.headers = Message()
                return kwargs["reader"](response)

            with patch.object(engine, "request", side_effect=model) as request:
                mid = app.enqueue(self.room, {"kind": "text", "content": "聞こえる？"})["id"]
                failed = self.wait(mid, "failed")
            request.assert_called_once()
            self.assertEqual([m["role"] for m in failed], ["user"])
            self.assertIn("フィルター", failed[0]["detail"])
            self.assertNotIn("group_speakers", failed[0]["meta"])
            room = self.api("GET", path)[1]
            self.assertEqual(room["scores"], initial["scores"])
            self.assertEqual(room["parameter_values"], initial["parameter_values"])
            with patch.object(engine, "generate_text", return_value=group_answer((2, "聞こえたよ。"))) as retry:
                turns = self.wait(app.enqueue(self.room, {"retry": mid})["id"])
            retry.assert_called_once()
            self.assertEqual([m["content"] for m in turns], ["聞こえる？", "聞こえたよ。"])

    def test_bad_content_in_middle_of_stream_retries_without_showing_fragments(self):
        for provider in ("compatible", "ollama"):
            with self.subTest(provider=provider), app.database() as db:
                db.preferences.update(provider=provider, chat_decode_retries=1)
                self.room = app.create_room(db, self.profiles, "stars")
            calls = []

            def model(base, endpoint, body, **kwargs):
                calls.append(self.api("GET", "/api/rooms/" + self.room)[1]["messages"])
                parts = ["前半", {"text": "読めない"}, "後半"] if len(calls) == 1 else ["正しい返信"]
                chunks = [None, '[{"speaker":1}]\n', *parts, "\n[/reply]\n"]
                if provider == "ollama":
                    events = [{"message": {"content": part}, "done": False} for part in chunks]
                    events.append({"done": True, "done_reason": "stop"})
                    raw = "".join(json.dumps(e) + "\n" for e in events)
                else:
                    events = [{"choices": [{"delta": {"content": part}}]} for part in chunks]
                    events.append({"choices": [], "usage": {"completion_tokens": 12}})
                    raw = "".join("data: " + json.dumps(e) + "\n\n" for e in events) + "data: [DONE]\n\n"
                response = io.BytesIO(raw.encode())
                response.headers = Message()
                return kwargs["reader"](response)

            with patch.object(engine, "request", side_effect=model):
                mid = app.enqueue(self.room, {"kind": "text", "content": "話して"})["id"]
                turns = self.wait(mid)
            self.assertEqual([[m["role"] for m in snapshot] for snapshot in calls], [["user"], ["user"]])
            self.assertEqual([m["content"] for m in turns], ["話して", "正しい返信"])

    def test_auto_retry_setting_and_response_error_classification(self):
        route = "/api/settings"
        for invalid in (-1, 1.5, True, "2"):
            self.assertEqual(self.api("PUT", route, {"chat_decode_retries": invalid})[0], 400)
        self.assertEqual(self.api("PUT", route, {"chat_decode_retries": 0})[1]["chat_decode_retries"], 0)
        self.assertIsNone(self.api("PUT", route, {"chat_decode_retries": None})[1]["chat_decode_retries"])
        for error, calls in ((engine.EngineTimeout("timeout"), 1), (engine.ModelDecodeError("invalid JSON"), 6)):
            with self.subTest(error=error), patch.object(engine, "request", side_effect=error) as model:
                mid = app.enqueue(self.room, {"kind": "text", "content": "聞こえる？"})["id"]
                rows = self.wait(mid, "failed")
                self.assertFalse(any(m["meta"].get("reply_to") == mid for m in rows))
                self.assertEqual(model.call_count, calls)
        with self.assertRaises(engine.ModelDecodeError):
            engine.read_chat_json(io.BytesIO(b"{invalid"))
        with self.assertRaises(engine.ModelDecodeError):
            engine.parse_stream_events([b"data: {invalid\n", b"\n"], False, lambda text: None)

    def test_planned_reply_to_one_partner_never_streams_another_speakers_line(self):
        self.api("PUT", "/api/settings", {"chat_decode_retries": 0})
        cfg = {"mode": "auto", "initial": 40, "rules": {}}
        partners = [{**person, "affinity": cfg} for person in self.profiles["companions"]]
        profile = {**self.profiles, "affinity": cfg, "companions": partners}
        target = partners[0]["id"]  # カイ is number 2 in the full roster.
        judgment = {"speaker": 2, "delta": 3, "reason": "気づいた", "actions": []}
        for other in ("ユイ", "車掌", "【ユイ】", "**ユイ**"):
            with self.subTest(other=other):
                with app.database() as db:
                    self.room = app.create_room(db, profile, "stars")
                published = []
                original_publish = app.ReplyWriter.publish

                def record_publish(writer, text, status="streaming"):
                    published.append(text)
                    original_publish(writer, text, status)

                def stream(conf, turns, *, on_text, on_finish, **kwargs):
                    cumulative = ""
                    for part in (json.dumps([judgment]) + "\n", other, "：「私が代わりに話すよ」", "\n[/reply]"):
                        cumulative += part
                        on_text(cumulative)
                    on_finish("stop")
                    return cumulative

                with patch.object(app.ReplyWriter, "publish", record_publish), \
                     patch.object(engine, "generate_text", side_effect=stream) as model:
                    mid = app.enqueue(self.room, {"kind": "text", "target": target, "content": "カイはどう思う？"})["id"]
                    failed = self.wait(mid, "failed")
                model.assert_called_once()
                self.assertFalse(any("代わりに" in text or other + "：" in text for text in published), published)
                self.assertFalse(any(m["role"] == "assistant" and m["status"] == "done" for m in failed))
                self.assertEqual(self.api("GET", "/api/rooms/" + self.room)[1]["scores"], {})

                correct = "「ユイ、発車時刻を確認してくれる？」\n*カイはユイの方を見た。*"
                answer = group_answer((judgment, "カイ：" + correct))
                with patch.object(engine, "generate_text", return_value=answer) as model:
                    rows = self.wait(app.enqueue(self.room, {"retry": mid})["id"])
                model.assert_called_once()
                self.assertEqual([(m["meta"]["speaker_id"], m["content"]) for m in rows if m["role"] == "assistant"],
                                 [(target, correct)])
                self.assertEqual(self.api("GET", "/api/rooms/" + self.room)[1]["scores"], {target: 43})

    def test_switching_recipient_preserves_each_story_turns_addressee(self):
        kai, yui = self.profiles["companions"]
        text = "一緒に行ける？"
        path = "/api/rooms/" + self.room
        responses = [{"choices": [{"message": {"content": group_answer((number, reply))}, "finish_reason": "stop"}]}
                     for number, reply in [(2, "「僕は行けるよ」"), (3, "「私も」")]]
        with patch.object(engine, "request", side_effect=responses) as backend:
            for person in (kai, yui):
                status, accepted = self.api("POST", path + "/messages", {"kind": "text", "content": text, "target": person["id"]})
                self.assertEqual(status, 202)
                self.wait(accepted["id"])
        kai_input = "【宛先】カイ（人物番号2）\n" + text
        yui_input = "【宛先】ユイ（人物番号3）\n" + text
        self.assertEqual([[m["content"] for m in call.args[2]["messages"] if m["role"] == "user"]
                          for call in backend.call_args_list], [[kai_input], [kai_input, yui_input]])
        visible = self.api("GET", path)[1]["messages"]
        with app.database(write=False) as db:
            stored = db.messages(self.room)
        for messages in (visible, stored):
            self.assertEqual([(m["content"], m["meta"]["target"]) for m in messages if m["role"] == "user"],
                             [(text, kai["id"]), (text, yui["id"])])
            self.assertEqual([m["meta"]["speaker_id"] for m in messages if m["role"] == "assistant"], [kai["id"], yui["id"]])

    def test_group_retry_keeps_only_the_correctly_attributed_completed_speaker(self):
        self.api("PUT", "/api/settings", {"chat_decode_retries": 0})
        cfg = {"mode": "auto", "initial": 40, "rules": {}}
        kai = {**self.profiles["companions"][0], "affinity": cfg}
        profile = {**self.profiles, "name": "澪", "affinity": cfg, "companions": [kai]}
        with app.database() as db:
            self.room = app.create_room(db, profile, "stars")
        first = {"speaker": 2, "delta": 2, "reason": "うれしい", "actions": []}
        second = {**first, "speaker": 1, "delta": 3}
        bad = group_answer((first, "カイ：「僕は行くよ」"), (second, "カイ：「僕も行くよ」"))
        with patch.object(engine, "generate_text", return_value=bad):
            mid = app.enqueue(self.room, {"kind": "text", "target": "all", "content": "みんな行く？"})["id"]
            failed = self.wait(mid, "failed")
        done = [m for m in failed if m["role"] == "assistant" and m["status"] == "done"]
        self.assertEqual([(m["meta"]["speaker_id"], m["content"]) for m in done], [(kai["id"], "「僕は行くよ」")])
        path = "/api/rooms/" + self.room
        self.assertEqual(self.api("GET", path)[1]["scores"], {kai["id"]: 42})

        with patch.object(engine, "generate_text", return_value=group_answer((second, "私は切符を買うね。"))) as model:
            rows = self.wait(app.enqueue(self.room, {"retry": mid})["id"])
        model.assert_called_once()
        self.assertEqual([m["meta"]["speaker_id"] for m in rows if m["role"] == "assistant"], [kai["id"], "lead"])
        self.assertEqual(self.api("GET", path)[1]["scores"], {kai["id"]: 42, "lead": 43})

    def test_player_first_group_formats_only_score_the_partner(self):
        profile = app.profile_from({**self.profiles, "protagonist":{"name":"透"}, "affinity":{"mode":"auto","initial":42,"rules":{}},
                                    "parameters":[{"name":"緊張","initial":50,"meaning":"緊張の強さ"}]})
        player = {"speaker":0, "delta":5, "actions":[], "reason":"主人公",
                  "parameters":{"緊張":{"value":1,"reason":"主人公"}}}
        partner = {"speaker":1, "delta":2, "actions":[], "reason":"呼びかけ",
                   "parameters":{"緊張":{"value":45,"reason":"気づいた"}}}
        cue, speech = "【主人公】「待って」", "「どうしたの？」"
        combined = cue + "\n" + speech
        plan = json.dumps([partner], ensure_ascii=False)
        for text in (group_answer((partner, combined)), cue + "\n" + plan + "\n" + speech + "\n[/reply]",
                     group_answer((player, "「待って」"), (partner, speech)),
                     json.dumps([player, partner]) + "\n" + combined + "\n[/reply]",
                     json.dumps([0, partner]) + "\n透（主人公）：「待って」\n[/reply]\n" + speech + "\n[/reply]",
                     group_answer(({**player, "speaker":"透"}, "透：「待って」"), ({**partner, "speaker":"1"}, speech))):
            with app.database() as db:
                self.room = app.create_room(db, profile, "stars")
            def stream(conf, messages, **kwargs):
                for end in range(1, len(text) + 1, 7):
                    kwargs["on_text"](text[:end])
                kwargs["on_text"](text)
                kwargs["on_finish"]("stop")
                return text
            with patch.object(engine, "generate_text", side_effect=stream) as model:
                mid = app.enqueue(self.room, {"kind":"text", "content":""})["id"]
                turns = self.wait(mid)
            self.assertEqual(model.call_count, 1)
            self.assertEqual([m["role"] for m in turns], ["user", "assistant"])
            self.assertEqual(turns[0]["meta"]["group_speakers"], ["lead"])
            self.assertEqual(turns[1]["content"], combined)
            self.assertEqual([(s["kind"], s["text"]) for s in turns[1]["segments"]],
                             [("protagonist","待って"), ("speaker",speech)])
            self.assertEqual(turns[1]["meta"]["affinity"]["score"], 44)
            self.assertEqual(next(iter(turns[1]["meta"]["parameters"].values()))["value"], 45)

    def test_player_leading_named_fallback_and_missing_judgment(self):
        cfg = {"mode":"auto","initial":42,"rules":{}}
        profile = {**self.profiles, "protagonist":{"name":"透"}, "affinity":cfg,
                   "companions":[{**p,"affinity":cfg} for p in self.profiles["companions"]]}
        with app.database() as db:
            self.room = app.create_room(db, profile, "stars")
        cue = "【主人公】「待って」"
        response = {"choices":[{"message":{"content":"透：「待って」\nカイ：「どうした？」"}, "finish_reason":"stop"}]}
        with patch.object(engine, "request", return_value=response):
            mid = app.enqueue(self.room, {"kind":"text","content":"出発しよう"})["id"]
            reply = self.wait(mid)[-1]
        self.assertEqual(reply["content"], cue + "\n「どうした？」")
        self.assertEqual(reply["meta"]["speaker"], "カイ")
        self.assertTrue(reply["meta"]["affinity"]["unavailable"])
        valid = {"speaker":2,"delta":2,"actions":[],"reason":"嬉しい"}
        for invalid in ({"speaker":1}, {"speaker":1,"delta":15,"actions":[],"reason":"範囲外"}):
            answer = group_answer((invalid, "道はこっち。"), (valid, "行こう。"))
            with patch.object(engine, "generate_text", return_value=answer):
                mid = app.enqueue(self.room, {"kind":"text","content":"道は？"})["id"]
                turns = self.wait(mid)
            one, two = turns[-2:]
            self.assertTrue(one["meta"]["affinity"]["unavailable"])
            self.assertEqual(one["meta"]["affinity"]["score"], 42)
            self.assertEqual(two["meta"]["affinity"]["score"] - two["meta"]["affinity"]["before"], 2)

    def test_incomplete_player_plan_retries_without_doubling_scores(self):
        cfg = {"mode":"auto","initial":40,"rules":{}}
        profile = {**self.profiles, "affinity":cfg, "companions":[{**self.profiles["companions"][0],"affinity":cfg}]}
        with app.database() as db:
            self.room = app.create_room(db, profile, "stars")
        first = {"speaker":1,"delta":2,"reason":"気づいた","actions":[]}
        second = {**first, "speaker":2}
        answer = group_answer((first, "「急ごう」"), ({"speaker":"主人公"}, "「どうして？」"), (second, "「終電だよ」"))
        bad = {"choices":[{"message":{"content":answer.removesuffix("[/reply]")}, "finish_reason":"length"}]}
        with patch.object(engine, "request", return_value=bad):
            mid = app.enqueue(self.room, {"kind":"text","content":"駅が見えた","target":"all"})["id"]
            rows = self.wait(mid, "failed")
        self.assertEqual(len(rows), 1)
        self.assertNotIn("group_speakers", rows[0]["meta"])
        with patch.object(engine, "generate_text", return_value=answer):
            self.assertEqual(app.enqueue(self.room, {"retry":mid})["id"], mid)
            rows = self.wait(mid)
        self.assertEqual([m["content"] for m in rows[1:]], ["「急ごう」", "【主人公】「どうして？」\n「終電だよ」"])
        self.assertEqual([m["meta"]["affinity"]["score"] for m in rows[1:]], [42, 42])

    def test_ambiguous_player_blocks_never_apply_another_partners_score(self):
        cfg = {"mode": "auto", "initial": 40, "rules": {}}
        profile = {**self.profiles, "name": "澪", "affinity": cfg,
                   "companions": [{**self.profiles["companions"][0], "name": "凪", "affinity": cfg}]}
        with app.database() as db:
            self.room = app.create_room(db, profile, "stars")
        first = {"speaker": 1, "delta": 2, "reason": "気づいた", "actions": []}
        second = {**first, "speaker": 2}
        plan = json.dumps([{"speaker": 0}, first, second]) + "\n"
        player = "【主人公】「待って」\n*私は傘を握った。*"
        for content, target in [
            (plan + player + "\n[/reply]\n澪：「こちらへ」\n[/reply]", "all"),
            (plan + player + "\n「待ってってば」\n[/reply]\n「こちらへ」\n[/reply]", "all"),
            (plan + player + "\n[/reply]\n凪：「こちらへ」\n[/reply]\n澪：「こっちだ」\n[/reply]", "all"),
            (player, "lead"),
            ("澪：\n" + player, "lead"),
        ]:
            response = {"choices": [{"message": {"content": content}, "finish_reason": "stop"}]}
            with self.subTest(content=content), patch.object(engine, "request", return_value=response):
                mid = app.enqueue(self.room, {"kind": "text", "content": "駅はどこ？", "target": target})["id"]
                rows = self.wait(mid, "failed")
                self.assertNotIn("group_speakers", rows[-1]["meta"])
                self.assertFalse(any(row["role"] == "assistant" for row in rows))
                self.assertEqual(self.api("GET", "/api/rooms/" + self.room)[1]["scores"], {})

        valid = plan + player + "\n澪：「こちらへ」\n[/reply]\n凪：「切符売り場だよ」\n[/reply]"
        with patch.object(engine, "generate_text", return_value=valid):
            rows = self.wait(app.enqueue(self.room, {"kind": "text", "content": "案内して", "target": "all"})["id"])
        self.assertEqual([(m["meta"]["speaker"], m["meta"]["affinity"]["score"], m["content"])
                          for m in rows[-2:]], [("澪", 42, player + "\n「こちらへ」"), ("凪", 42, "「切符売り場だよ」")])

    def test_edit_individual_character_notes(self):
        path = "/api/rooms/" + self.room
        first, second = self.profiles["companions"]
        for ident, changes in [("lead", {"basics": "星図師"}),
                               (second["id"], {"name": first["name"], "relationship": "友達"}),
                               (first["id"], {"appearance": "青いコート"})]:
            status, result = self.api("PUT", path, {"character_id": ident, "character": changes})
            self.assertEqual(status, 200, result)
        expected = {**self.profiles, "basics": "星図師",
                    "companions": [{**first, "appearance": "青いコート"},
                                   {**second, "name": first["name"], "relationship": "友達"}]}
        self.assertEqual(self.api("GET", path)[1]["profile"], expected)
        for ident, changes, status in [(second["id"], {"world": "別の世界"}, 400),
                                       (first["id"], {"name": ""}, 400),
                                       ("missing", {"name": "凪"}, 404)]:
            self.assertEqual(self.api("PUT", path, {"character_id": ident, "character": changes})[0], status)
        self.assertEqual(self.api("GET", path)[1]["profile"], expected)

    def test_settings_bulk_effort_and_individual_overrides(self):
        path = "/api/settings"
        with app.database() as db:
            db.preferences = {"provider": "compatible", "model": "local-model"}
        _, conf = self.api("GET", path)
        self.assertEqual({key: conf[key] for key in engine.REASONING_DEFAULTS}, engine.REASONING_DEFAULTS)
        status, conf = self.api("PUT", path, {"reasoning_effort": "low", "compatible_reply_effort": "high"})
        self.assertEqual(status, 200)
        self.assertEqual(conf["provider"], "compatible")
        self.assertEqual(conf["model"], "local-model")
        self.assertNotIn("reasoning_effort", conf)
        expected = {key: "low" for key in engine.REASONING_DEFAULTS}
        expected["compatible_reply_effort"] = "high"
        self.assertEqual(self.api("PUT", path, {"provider": "abyss", "system": "短く返信する"})[0], 200)
        for invalid in ({"reasoning_effort": []}, {"reasoning_effort": "low", "abyss_aux_effort": "invalid"}):
            self.assertEqual(self.api("PUT", path, invalid)[0], 400)
        _, conf = self.api("GET", path)
        self.assertEqual({key: conf[key] for key in expected}, expected)
        status, conf = self.api("PUT", path, {"reasoning_effort": "server"})
        self.assertEqual(status, 200)
        self.assertTrue(all(conf[key] == "server" for key in expected))

    def test_suggestions_pair_scene_with_player_dialogue(self):
        profile = {**self.profiles, "protagonist":{"name":"泉", "style":"僕。丁寧に話す。"}}
        target = profile["companions"][0]
        with app.database() as db:
            rid = app.create_room(db, profile, "stars")
            app.insert_message(db, rid, "user", "text", "僕もここで待ちます。")
            app.insert_message(db, rid, "assistant", "text", "傘はある？", meta={"speaker":target["name"]})
            before = app.entries(db, rid)
        route = "/api/rooms/" + rid + "/suggestions"
        ideas = [{"situation":"軒先で雨音を聞く。", "reply":"僕の傘、一緒に使いませんか？"},
                 {"situation":"*手のひらを外に出す。*", "reply":"「少し待ちましょうか？」"},
                 {"situation":"鞄の中の傘を数える。", "reply":"「青い傘」と「赤い傘」"}]
        bad = [{**ideas[0], "situation":""}, ideas[1], ideas[2]]
        with patch.object(engine, "generate_text", side_effect=[json.dumps(bad), json.dumps(ideas)]) as model:
            code, result = self.api("POST", route, {"target":target["id"]})
        self.assertEqual(code, 200)
        self.assertEqual(result["suggestions"], ["*軒先で雨音を聞く。*\n僕の傘、一緒に使いませんか？",
                                               "*手のひらを外に出す。*\n少し待ちましょうか？",
                                               "*鞄の中の傘を数える。*\n「青い傘」と「赤い傘」"])
        instruction, source = [turn[1] for turn in model.call_args_list[0].args[1]]
        self.assertIn("主人公自身", instruction)
        for part in ("泉", "僕。丁寧に話す。", "宛先：" + target["name"], "傘はある？"):
            self.assertIn(part, source)
        self.assertIn('"側": "主人公", "本文": "僕もここで待ちます。"', source)
        self.assertIn('"側": "会話相手・物語", "本文": "' + target["name"] + '：傘はある？"', source)
        with app.database() as db:
            self.assertEqual(app.entries(db, rid), before)
        with patch.object(engine, "generate_text", return_value=json.dumps([{"situation":"雨音が響く。","reply":"「」"}] * 3)) as model:
            self.assertEqual(self.api("POST", route, {"target":"auto"})[0], 502)
            self.assertEqual(model.call_count, 2)

    def test_suggestions_retry_other_speakers_with_an_unnamed_player(self):
        correct = [{"speaker": "user", "situation": "切符を取り出す。", "reply": line} for line in
                   ("カイ、乗り場はどこですか？", "ここで待ってもいいですか？", "次は何時ですか？")]
        for other in ({"speaker": "assistant", "reply": "お客様、こちらへ。"},
                      {"speaker": "ユイ", "reply": "切符を拝見します。"},
                      {"reply": "カイ：「もうすぐ出ます」"},
                      {"speaker": "user", "reply": "どこですか？\nユイ「こちらへ」"}):
            with self.subTest(other=other):
                bad = [{"situation": "改札を見る。", **other}, *correct[1:]]
                with patch.object(engine, "generate_text", side_effect=[json.dumps(bad), json.dumps(correct)]) as model:
                    code, result = self.api("POST", "/api/rooms/" + self.room + "/suggestions", {"target": "all"})
                self.assertEqual(code, 200)
                self.assertEqual(result["suggestions"], ["*切符を取り出す。*\n" + item["reply"] for item in correct])
                self.assertEqual(model.call_count, 2)
                repair = model.call_args.args[1][-1][1]
                self.assertIn("発言する人：主人公（ユーザー）", repair)
                self.assertIn("宛先：全員", repair)

    def test_suggestion_directions_stay_out_of_history_and_survive_retry(self):
        route = "/api/rooms/" + self.room + "/suggestions"
        directions = "相手を励ましたい。\n*傘を少し傾ける*"
        replies = json.dumps([{"speaker": "user", "situation": "傘を差し出す。", "reply": line}
                              for line in ("一緒に行こう。", "少し休んでいく？", "僕が隣にいるよ。")])
        with app.database() as db:
            app.insert_message(db, self.room, "user", "text", "雨が降ってきたね。")
            before = app.entries(db, self.room)
        with patch.object(engine, "generate_text", side_effect=["[]", replies]) as model:
            code, result = self.api("POST", route, {"target": "all", "directions": "  " + directions + "　"})
        self.assertEqual(code, 200)
        self.assertEqual(len(result["suggestions"]), 3)
        self.assertEqual(model.call_count, 2)
        for call in model.call_args_list:
            instruction, source = [text for _, text in call.args[1]]
            self.assertIn("3案すべてにその意図を反映", instruction)
            history, draft = source.split("【返信候補の方向性（未送信の下書き）】\n")
            self.assertIn("雨が降ってきたね。", history)
            self.assertIn("宛先：全員", history)
            self.assertNotIn("相手を励ましたい", history)
            self.assertEqual(json.JSONDecoder().raw_decode(draft)[0], directions)
            self.assertNotIn("max_tokens", call.kwargs)
        with app.database(write=False) as db:
            self.assertEqual(app.entries(db, self.room), before)

        with patch.object(engine, "generate_text", return_value=replies) as model:
            for body in ({}, {"directions": "　\n "}):
                self.assertEqual(self.api("POST", route, body)[0], 200)
            omitted, blank = model.call_args_list
            self.assertEqual(omitted.args[1], blank.args[1])
            self.assertNotIn("未送信の下書き", blank.args[1][-1][1])
        with patch.object(engine, "generate_text", return_value=replies) as model:
            self.assertEqual(self.api("POST", route, {"directions": "あ" * 4000})[0], 200)
            for invalid in (None, 1, [], "あ" * 4001):
                self.assertEqual(self.api("POST", route, {"directions": invalid})[0], 400)
            model.assert_called_once()

    def test_reply_and_auxiliary_effort_in_model_requests(self):
        history = [("user", "こんにちは")]
        response = {"choices": [{"message": {"content": '["*会釈する。*こんにちは","*扉を開ける。*行こう","*手を振る。*またね"]'}}]}
        incomplete = {"choices": [{"message": {"content": "[]"}}]}
        # The API may stream the character reply while auxiliary calls use a single response.
        for provider, use_defaults, reply_effort, aux_effort in [
            ("abyss", True, "medium", "none"), ("compatible", True, None, None),
            ("abyss", False, None, "high"), ("compatible", False, "high", "none")
        ]:
            with self.subTest(provider=provider, defaults=use_defaults):
                conf = {**settings.defaults(), "provider": provider, "model": "local-model"}
                if not use_defaults:
                    conf = settings.update(conf, {provider + "_reply_effort": reply_effort or "server",
                                                  provider + "_aux_effort": aux_effort})
                with patch.object(engine, "request", side_effect=[response, incomplete, response]) as send:
                    engine.reply(conf, self.profiles, history, self.profiles, on_text=lambda text: None)
                    self.assertEqual(len(engine.suggestions(conf, self.profiles, history, "全員")), 3)
                self.assertEqual(send.call_count, 3)
                for call, effort, streamed in zip(send.call_args_list, (reply_effort, aux_effort, aux_effort), (True, False, False)):
                    _, path, payload = call.args
                    self.assertEqual(path, "/chat/completions")
                    self.assertEqual(payload["stream"], streamed)
                    self.assertNotIn("max_tokens", payload)
                    if effort is None:
                        self.assertNotIn("reasoning_effort", payload)
                    else:
                        self.assertEqual(payload["reasoning_effort"], effort)

    def test_deepseek_repetition_penalty_settings_and_reply_payloads(self):
        key = "deepseek_reply_repetition_penalty"
        route = "/api/settings"
        self.assertIsNone(self.api("GET", route)[1][key])
        self.assertEqual(self.api("PUT", route, {key: 1.07, "model": "deepseek-v4.1-flash"})[0], 200)
        for invalid in (True, "1.07", 0, -0.1, float("inf"), float("nan")):
            self.assertEqual(self.api("PUT", route, {key: invalid})[0], 400)
        with app.database() as db:
            conf = app.get_settings(db)
        self.assertEqual(conf[key], 1.07)
        history = [("user", "こんにちは")]
        response = {"choices": [{"message": {"content": "こんにちは。"}}]}
        for provider, model, penalty, expected in (
                ("abyss", "deepseek-v4.1-flash", 1.07, 1.07), ("abyss", "DeepSeek-V4.1-Flash-1017", 1.0, 1.0),
                ("abyss", "deepseek-v4.1-flash", None, None), ("abyss", "deepseek-v4-pro", 1.07, None),
                ("compatible", "deepseek-v4.1-flash", 1.07, None)):
            current = {**conf, "provider": provider, "model": model, key: penalty}
            with self.subTest(provider=provider, model=model, penalty=penalty), patch.object(engine, "request", return_value=response) as send:
                engine.reply(current, self.profiles, history, self.profiles)
                payload = send.call_args.args[2]
                self.assertEqual("repetition_penalty" in payload, expected is not None)
                self.assertEqual(payload.get("repetition_penalty"), expected)
                self.assertEqual("反復を避ける強さ" in payload["messages"][0]["content"], expected == 1.07)
                engine.generate_text(current, history)
                self.assertNotIn("repetition_penalty", send.call_args.args[2])
        group = {"choices": [{"message": {"content": group_answer((1, "元気？"))}}]}
        with patch.object(engine, "request", return_value=group) as send:
            self.wait(app.enqueue(self.room, {"kind":"text", "content":"元気？"})["id"])
            send.assert_called_once()
            self.assertEqual(send.call_args.args[2]["repetition_penalty"], 1.07)
        self.assertIsNone(self.api("PUT", route, {key: None})[1][key])
        self.assertIsNone(self.api("GET", route)[1][key])

    def test_deepseek_repetition_penalty_with_automatic_abyss_model(self):
        conf = {**settings.defaults(), "deepseek_reply_repetition_penalty": 1.05}
        target = "deepseek-v4.1-flash"
        for names, applies in (([target], True), (["glm-5.3-flash"], False), ([target, "other"], False), ([], False)):
            responses = [{"data":[{"id":name} for name in names]}, {"choices":[{"message":{"content":"はい。"}}]}]
            with self.subTest(names=names), patch.object(engine, "request", side_effect=responses) as send:
                engine.reply(conf, self.profiles, [], self.profiles)
                self.assertEqual(send.call_args_list[0].args[1], "/models")
                payload = send.call_args.args[2]
                self.assertEqual("repetition_penalty" in payload, applies)
                self.assertEqual(payload.get("model"), target if applies else None)

    def test_model_response_timeout(self):
        route = "/api/settings"
        key = "chat_timeout_seconds"
        self.assertIsNone(self.api("GET", route)[1][key])
        self.assertEqual(self.api("PUT", route, {key: 2400})[0], 200)
        for invalid in (True, 0, -1, 1.5, "30", engine.MAX_TIMEOUT_SECONDS + 1):
            self.assertEqual(self.api("PUT", route, {key: invalid})[0], 400)
        saved = self.api("GET", route)[1][key]
        self.assertEqual(saved, 2400)
        for provider in ("abyss", "compatible", "ollama"):
            with self.subTest(provider=provider):
                conf = {**settings.defaults(), "provider": provider}
                message = {"content": "はい。"}
                result = {"message": message} if provider == "ollama" else {"choices": [{"message": message}]}
                with patch.object(engine, "request", return_value=result) as request:
                    for seconds, expected in ((None, 900), (saved, 2400)):
                        conf[key] = seconds
                        for callback in (None, lambda text: None):
                            self.assertEqual(engine.generate_text(conf, [("user", "こんにちは")], on_text=callback), "はい。")
                            self.assertEqual(request.call_args.kwargs["timeout"], expected)
                            self.assertNotIn(key, request.call_args.args[2])
        self.assertIsNone(self.api("PUT", route, {key: None})[1][key])
        self.assertIsNone(self.api("GET", route)[1][key])
        with patch.object(engine, "build_opener") as opener:
            for error in (TimeoutError(), engine.URLError(TimeoutError())):
                opener.return_value.open.side_effect = error
                with self.assertRaisesRegex(engine.EngineTimeout, "2400秒.*タイムアウト"):
                    engine.generate_text({**settings.defaults(), key: saved}, [("user", "こんにちは")])
            opener.return_value.open.side_effect = engine.URLError(ConnectionRefusedError())
            with self.assertRaisesRegex(engine.EngineError, "接続できません"):
                engine.generate_text(settings.defaults(), [("user", "こんにちは")])

    def test_comfy_chat_uses_configured_queue_timeout(self):
        now = 0.0
        def advance(seconds):
            nonlocal now
            now += seconds
        conf = {**settings.defaults(), "provider": "comfy", "chat_timeout_seconds": 1}
        schema = {"TextGenerateV2": {"input": {"required": {"max_length": ["INT", {"max": 8192}]}}}}
        with patch.object(engine, "request", side_effect=[schema, {"prompt_id": "job"}, {}, {}]) as request, \
                patch.object(engine.time, "monotonic", side_effect=lambda: now), patch.object(engine.time, "sleep", advance):
            with self.assertRaisesRegex(engine.EngineTimeout, "1秒.*タイムアウト"):
                engine.generate_text(conf, [("user", "こんにちは")])
        self.assertEqual(now, 1)
        self.assertEqual(request.call_args_list[0].kwargs["timeout"], 1)
        self.assertAlmostEqual(request.call_args_list[-1].kwargs["timeout"], 0.35)

    def test_cast_inference_affinity_and_action_thresholds(self):
        source = "幼なじみの凪と、初対面の先輩・律が僕に声をかける。客席から歓声が聞こえる。"
        model_cast = {"characters": [{"name": "凪", "affinity": {"initial": 73}},
                                     {"name": "律", "affinity": {"initial": 40}}],
                      "introduction": "二人がこちらに手を振った。"}
        with patch.object(engine, "generate_text", return_value=json.dumps(model_cast)):
            _, result = self.api("POST", "/api/profile-import", {"source": source})
        _, result = self.api("POST", "/api/rooms", {"profile": result["profile"]})
        self.room = result["id"]
        action = "ユーザーに将来の悩みを打ち明ける"
        def judgment(number, delta, required, existing=0):
            return {"speaker": number, "delta": delta, "reason": "声のかけ方を受けて",
                    "actions": [{"action": action, "minimum": required, "existing_id": existing}]}
        replies = [group_answer((judgment(1, 2, 75), "聞いてほしい。"), (judgment(2, -1, 80), "まだ話せない。")),
                   group_answer((judgment(2, 0, 5, 1), "今は話せない。"))]
        with patch.object(engine, "generate_text", side_effect=replies) as model:
            turns = self.wait(app.enqueue(self.room, {"kind":"text", "content":"将来の悩みを教えてくれる？"})["id"])
            first, second = (turns[-2]["meta"]["affinity"], turns[-1]["meta"]["affinity"])
            self.assertEqual((first["score"], second["score"]), (75, 39))
            self.assertEqual((first["actions"][action], second["actions"][action]), (75, 80))
            second_id = turns[-1]["meta"]["speaker_id"]
            turns = self.wait(app.enqueue(self.room, {"kind":"text","content":"やっぱり聞かせて。","target":second_id})["id"])
            self.assertEqual(turns[-1]["meta"]["affinity"]["actions"], {action:80})
            self.assertEqual(model.call_count, 2)
            prompt = model.call_args.args[1][0][1]
            self.assertIn('"現在": 39', prompt)
            self.assertIn('"minimum": 80', prompt)
            self.assertIn("得点が必要値未満", prompt)
        app.setup()
        room = self.api("GET", "/api/rooms/" + self.room)[1]
        self.assertEqual(room["scores"], {"lead":75, second_id:39})
        room["profile"]["affinity"]["initial"] = 60
        self.api("PUT", "/api/rooms/" + self.room, {"profile": room["profile"]})
        self.assertEqual(self.api("GET", "/api/rooms/" + self.room)[1]["scores"]["lead"], 60)

    def test_affinity_edit_during_reply(self):
        profile = {**self.profiles, "companions": [], "affinity":{"mode":"auto","initial":50,"rules":{}}}
        with app.database() as db:
            self.room = app.create_room(db, profile, "stars")
        def model(conf, messages, **kwargs):
            if messages[0][1] == affinity.JUDGE:
                return json.dumps({"delta": 3, "reason": "親切", "actions": []})
            new_profile = {**profile, "affinity":{**profile["affinity"], "initial":70}}
            self.assertEqual(self.api("PUT", "/api/rooms/" + self.room, {"profile":new_profile})[0], 200)
            return "ありがとう。"
        with patch.object(engine, "generate_text", side_effect=model):
            turns = self.wait(app.enqueue(self.room, {"kind":"text","content":"手伝うよ","target":"lead"})["id"])
        room = self.api("GET", "/api/rooms/" + self.room)[1]
        self.assertNotIn("affinity", turns[-1]["meta"])
        self.assertEqual(room["scores"].get("lead", room["profile"]["affinity"]["initial"]), 70)

    def test_affinity_commits_only_completed_replies(self):
        cfg = {"mode": "auto", "initial": 98, "rules": {"秘密を話す": 90}}
        with app.database() as db:
            self.room = app.create_room(db, {**self.profiles, "companions": [], "affinity": cfg}, "stars")
        raw = json.dumps({"delta":5, "reason":"安心した", "actions":[{"action":"秘密を話す", "minimum":10}]})
        with patch.object(engine, "generate_text", side_effect=[raw, engine.EngineError("中断")]):
            mid = app.enqueue(self.room, {"kind":"text","content":"話を聞くよ","target":"lead"})["id"]
            self.wait(mid, "failed")
        self.assertEqual(self.api("GET", "/api/rooms/" + self.room)[1]["scores"], {})
        with patch.object(engine, "generate_text", side_effect=[raw, "ありがとう。"]):
            turns = self.wait(app.enqueue(self.room, {"retry":mid})["id"])
            self.assertEqual(turns[-1]["meta"]["affinity"]["score"], 100)
            self.assertEqual(turns[-1]["meta"]["affinity"]["actions"], {"秘密を話す":90})
        with patch.object(engine, "generate_text", side_effect=["不正な出力", "また今度。"]) as generate:
            turns = self.wait(app.enqueue(self.room, {"kind":"text","content":"遊びに行こう","target":"lead"})["id"])
            self.assertTrue(turns[-1]["meta"]["affinity"]["unavailable"])
            self.assertIn("承諾は保留", generate.call_args.args[1][0][1])
        self.assertEqual(affinity.evaluate(raw, {**cfg,"mode":"fixed"}, 40, {})["score"], 40)
        with self.assertRaises(app.Problem):
            app.profile_from({**self.profiles, "affinity":{"initial":101}})

    def test_partial_reply_visible_before_stream_ends_and_group_retry(self):
        self.api("PUT", "/api/settings", {"chat_decode_retries": 0})
        waiting, resume = threading.Event(), threading.Event()
        calls = []
        def model(base, path, body, **kwargs):
            self.assertTrue(body["stream"])
            turns = body["messages"]
            calls.append(turns)
            def events():
                def delta(part):
                    return ("data: " + json.dumps({"choices": [{"delta": part}]}) + "\n\n").encode()
                yield b': heartbeat\n\n'
                yield delta({"reasoning_content": "非表示の思考"})
                if len(calls) == 1:
                    yield delta({"content": '[{"speaker":1},{"speaker":2}]\nこんばんは。 *頷く*\n[/re'})
                    yield delta({"content": 'ply]\nこんばんは。'})
                    waiting.set()
                    self.assertTrue(resume.wait(5))
                    return  # premature EOF in the second reply
                self.assertEqual([m["content"] for m in turns if m["role"] == "user"].count("港にいる？"), 1)
                self.assertIn({"role": "assistant", "content": group_answer((1, "こんばんは。 *頷く*"))}, turns)
                yield delta({"content": group_answer((2, "やあ。 *頷く*"))})
                yield b'data: [DONE]\n\n'
            class Stream:
                headers = Message()
                def __iter__(self):
                    for packet in events():
                        yield from packet.splitlines(keepends=True)
            Stream.headers["Content-Type"] = "text/event-stream"
            return kwargs["reader"](Stream())
        with patch.object(engine, "request", model):
            mid = app.enqueue(self.room, {"kind": "text", "content": "港にいる？"})["id"]
            try:
                self.assertTrue(waiting.wait(5))
                with app.database() as db:
                    states = app.entries(db, self.room, mid)
                self.assertEqual([x["status"] for x in states], ["pending", "done", "streaming"])
                self.assertEqual(states[-1]["content"], "こんばんは。")
                with self.assertRaises(app.Problem) as busy:
                    app.delete_room(self.room)
                self.assertEqual(busy.exception.code, 409)
            finally:
                resume.set()
            failed = self.wait(mid, "failed")
            self.assertEqual(failed[-1]["status"], "interrupted")
            with app.database() as db:
                self.assertEqual(app.recent_history(db, self.room, self.profiles),
                                 [("user", "港にいる？"), ("assistant", "星乃 澪：こんばんは。 *頷く*")])
            self.assertEqual(app.enqueue(self.room, {"retry": mid})["id"], mid)
            final = self.wait(mid)
            self.assertEqual(len(calls), 2)
            self.assertEqual([m["meta"]["speaker"] for m in final[1:]], ["星乃 澪", "カイ"])
            self.assertEqual(final[1]["id"], states[1]["id"])
            self.assertEqual([m["status"] for m in final], ["done"] * 3)
            self.assertTrue(all("思考" not in m["content"] for m in final))

    def test_ollama_chunks_and_json_fallback(self):
        events = [{"message": {"thinking": "考え中"}, "done": False},
                  {"message": {"content": "ただ"}, "done": False}, {"message": {"content": "いま"}, "done": True}]
        response = io.BytesIO(b"\n".join(json.dumps(e).encode() for e in events))
        response.headers = Message()
        chunks = []
        result = engine.read_chat_stream(response, True, chunks.append)
        self.assertEqual(chunks, ["ただ", "ただいま"])
        self.assertEqual(result["message"]["content"], "ただいま")
        whole = {"choices": [{"message": {"content": "こんばんは"}}]}
        response = io.BytesIO(json.dumps(whole).encode())
        response.headers = Message()
        response.headers["Content-Type"] = "application/json"
        self.assertEqual(engine.read_chat_stream(response, False, chunks.append), whole)

    def test_raw_model_log_survives_rejected_speaker_list_and_retry(self):
        key = "test-private-token"
        self.api("PUT", "/api/settings", {"api_key": key, "log_mode": True, "chat_decode_retries": 0})

        def response(raw, mime):
            reply = io.BytesIO(raw.encode())
            reply.status, reply.headers = 200, Message()
            reply.headers["Content-Type"] = mime
            return reply

        chunks = [{"reasoning_content": "テスト思考"}, {"content": "一覧を省略しました。\n"},
                  {"content": "ここが後から届く本文です。"}]
        wire = "".join("data: " + json.dumps({"choices": [{"delta": delta}]}, ensure_ascii=False) + "\n\n"
                       for delta in chunks)
        wire += ('data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
                 'data: {"choices":[],"usage":{"completion_tokens":12}}\n\ndata: [DONE]\n\n')
        with patch.object(engine, "build_opener") as opener, patch("model_log.os", wraps=os) as log_os:
            opener.return_value.open.return_value = response(wire, "text/event-stream")
            mid = app.enqueue(self.room, {"kind": "text", "content": "港の様子を教えて"})["id"]
            failed = self.wait(mid, "failed")
            self.assertEqual(opener.return_value.open.call_count, 1)
        logs = app.DATA / "logs"
        first, = logs.glob("*.log")
        self.assertIn(str(first), failed[0]["detail"])
        text = first.read_text(encoding="utf-8")
        for expected in [self.room, mid, "港の様子を教えて", "/chat/completions", wire,
                         "一覧を省略しました。\nここが後から届く本文です。", "会話モデルの応答に話者一覧がありません。"]:
            self.assertIn(expected, text)
        self.assertNotIn(key, text)
        self.assertNotIn("Authorization", text)
        log_os.open.assert_called_once()
        self.assertEqual(log_os.open.call_args.args[2], 0o600)
        if os.name == "posix":  # Windows stat does not expose Unix permission bits.
            self.assertEqual(first.stat().st_mode & 0o777, 0o600)

        answer = group_answer((1, "海が見えるよ。"))
        raw = json.dumps({"choices": [{"message": {"content": answer}, "finish_reason": "stop"}],
                          "backend_note": "echo " + key}, ensure_ascii=False)
        with patch.object(engine, "build_opener") as opener:
            opener.return_value.open.return_value = response(raw, "application/json")
            self.wait(app.enqueue(self.room, {"retry": mid})["id"])
        second, = set(logs.glob("*.log")) - {first}
        self.assertEqual(first.read_text(), text)
        second_text = second.read_text()
        for expected in [raw.replace(key, "[REDACTED]"), "--- 応答本文 ---\n" + answer, mid, "--- 完了 ---"]:
            self.assertIn(expected, second_text)
        self.assertNotIn(key, second_text)

    def test_log_mode_is_opt_in_and_can_be_disabled(self):
        self.assertFalse(self.api("GET", "/api/settings")[1]["log_mode"])
        folder = app.DATA / "logs"
        with patch.object(engine, "generate_text", side_effect=engine.EngineError("テスト用エラー")):
            turns = self.wait(app.enqueue(self.room, {"kind": "text", "content": "最初"})["id"], "failed")
        self.assertFalse(folder.exists())
        self.assertNotIn("ログ:", turns[-1]["detail"])
        self.assertEqual(self.api("PUT", "/api/settings", {"log_mode": "false"})[0], 400)
        with patch.object(engine, "generate_text", return_value=group_answer((1, "返事"))):
            self.api("PUT", "/api/settings", {"log_mode": True})
            self.wait(app.enqueue(self.room, {"kind": "text", "content": "記録する"})["id"])
            first, = folder.glob("*.log")
            original = first.read_bytes()
            self.api("PUT", "/api/settings", {"log_mode": False})
            self.wait(app.enqueue(self.room, {"kind": "text", "content": "記録しない"})["id"])
        self.assertEqual(list(folder.glob("*.log")), [first])
        self.assertEqual(first.read_bytes(), original)

    def test_cancel_partial_group_and_ignore_late_reply_after_next_send(self):
        self.api("PUT", "/api/settings", {"chat_decode_retries": 0})
        cfg = {"mode": "auto", "initial": 50, "rules": {}}
        profile = {**self.profiles, "affinity": cfg, "introduction": "朝になった。"}
        with app.database() as db:
            self.room = app.create_room(db, profile, "stars")
            opening = app.entries(db, self.room)
        started, release, finished = (threading.Event() for _ in range(3))
        process = app.process
        def watched(*args):
            try:
                process(*args)
            finally:
                if args[6] == "一回目":
                    finished.set()
        def model(conf, messages, **kwargs):
            if messages[-1][1] == "二回目":
                return group_answer((2, "新しい返事"))
            plan = [{"speaker": 1, "delta": 2, "reason": "挨拶", "actions": []}, {"speaker": 2}]
            partial = json.dumps(plan) + "\n最初の人物\n[/reply]\n二人目の途中"
            kwargs["on_text"](partial)
            started.set()
            self.assertTrue(release.wait(5))
            late = partial + "から届いた続き\n[/reply]"
            kwargs["on_text"](late)
            return late
        path = "/api/rooms/" + self.room
        with patch.object(app, "process", watched), patch.object(engine, "generate_text", side_effect=model):
            mid = app.enqueue(self.room, {"kind": "text", "content": "一回目"})["id"]
            try:
                self.assertTrue(started.wait(5))
                self.assertEqual(self.api("GET", path)[1]["scores"], {"lead": 52})
                self.assertEqual(self.api("POST", path + "/undo", {"message": mid})[0], 409)
                self.assertEqual(self.api("POST", path + "/cancel", {"message": mid})[0], 200)
                room = self.api("GET", path)[1]
                self.assertEqual((room["messages"], room["scores"]), (opening, {}))
                next_mid = app.enqueue(self.room, {"kind": "text", "content": "二回目"})["id"]
                turns = self.wait(next_mid)
                self.assertEqual(self.api("POST", path + "/cancel", {"message": next_mid})[0], 409)
                self.assertEqual(self.api("POST", path + "/undo", {"message": mid})[0], 409)
            finally:
                release.set()
                self.assertTrue(finished.wait(5))
        self.assertEqual(self.api("GET", path)[1]["messages"], turns)
        self.assertEqual(self.api("POST", path + "/undo", {"message": next_mid})[0], 200)
        self.assertEqual(self.api("GET", path)[1]["messages"], opening)

    def test_cancel_disconnects_while_waiting_for_headers_or_stream(self):
        # Keep the HTTP request/reader real, but use a socketpair instead of a listening server.
        for streaming in (False, True):
            with self.subTest(streaming=streaming):
                client, peer = socket.socketpair()
                chars, ended = threading.Event(), threading.Event()
                exceptions = []
                def worker():
                    try:
                        with generation.active("wire-test"):
                            engine.request("http://127.0.0.1", "/test", timeout=5,
                                           reader=lambda r: engine.read_chat_stream(r, False, lambda s: chars.set()))
                    except Exception as exc:
                        exceptions.append(exc)
                    finally:
                        ended.set()
                with client, peer, patch("http.client.HTTPConnection.connect", lambda conn: setattr(conn, "sock", client)):
                    client.settimeout(5)
                    peer.settimeout(3)
                    thread = threading.Thread(target=worker, daemon=True)
                    thread.start()
                    try:
                        self.assertIn(b"GET /test", peer.recv(4096))
                        if streaming:
                            peer.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n"
                                         b'data: {"choices":[{"delta":{"content":"text"}}]}\n\n')
                            self.assertTrue(chars.wait(2))
                        time.sleep(0.15)  # Allow the worker to block on the next read.
                        generation.cancel("wire-test")
                        self.assertTrue(ended.wait(2))
                        self.assertEqual(len(exceptions), 1)
                        self.assertIsInstance(exceptions[0], generation.Cancelled)
                        self.assertEqual(peer.recv(1), b"")
                    finally:
                        peer.close()
                        thread.join(3)

    def test_cancellable_connection_preserves_waits_and_read_timeout(self):
        for delayed in (True, False):
            client, peer = socket.socketpair()
            with self.subTest(delayed=delayed), client, peer, generation.active("slow"), \
                    patch("http.client.HTTPConnection.connect", lambda conn: setattr(conn, "sock", client)):
                client.settimeout(2 if delayed else 0.25)
                if delayed:
                    def send():
                        peer.recv(4096)
                        time.sleep(0.25)
                        peer.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{")
                        time.sleep(0.15)
                        peer.sendall(b"}")
                    worker = threading.Thread(target=send, daemon=True)
                    worker.start()
                    self.assertEqual(engine.request("http://127.0.0.1", "/test", timeout=2), {})
                    worker.join(2)
                else:
                    with self.assertRaises(engine.EngineTimeout):
                        engine.request("http://127.0.0.1", "/test", timeout=0.25)

    def test_undo_restores_learned_order_and_works_in_fork_and_old_chats(self):
        cfg = {"mode": "auto", "initial": 40, "rules": {}}
        existing = {"本を貸す": 30, "鍵を預ける": 70, "駅まで歩く": 15}
        profile = {**self.profiles, "affinity": cfg}
        with app.database() as db:
            self.room = app.create_room(db, profile, "stars")
            db.rooms[self.room]["affinities"]["lead"] = {"score": 60, "learned": existing}
        answer = group_answer(({"speaker": 1, "delta": 3, "reason": "親切", "actions": [
            {"existing_id": 2}, {"existing_id": 0, "action": "手紙を渡す", "minimum": 45}]}, "ありがとう。"))
        with patch.object(engine, "generate_text", return_value=answer):
            mid = app.enqueue(self.room, {"kind": "text", "content": "どうぞ"})["id"]
            self.wait(mid)
        fork = self.api("POST", "/api/rooms/" + self.room + "/fork")[1]["id"]
        fork_path = "/api/rooms/" + fork
        fork_mid = self.api("GET", fork_path)[1]["messages"][0]["id"]
        self.assertEqual(self.api("POST", fork_path + "/undo", {"message": fork_mid})[0], 200)
        with app.database() as db:
            current = db.rooms[fork]["affinities"]["lead"]
            self.assertEqual((current["score"], list(current["learned"].items())), (60, list(existing.items())))
            self.assertEqual(app.room_record(db, self.room)["scores"], {"lead": 63})
        path = "/api/rooms/" + self.room
        self.api("PUT", path, {"character_id": "lead", "character": {"affinity": {**cfg, "initial": 78}}})
        self.assertEqual(self.api("POST", path + "/undo", {"message": mid})[0], 200)
        self.assertEqual(self.api("GET", path)[1]["scores"], {"lead": 78})
        with app.database() as db:
            first = app.insert_message(db, self.room, "user", "text", "以前の投稿")
            app.insert_message(db, self.room, "assistant", "text", "以前の返事", meta={"speaker_id": "lead",
                "reply_to": first, "affinity": {"before": 78, "score": 78, "actions": {"本を貸す": 30}}})
            older = app.insert_message(db, self.room, "user", "text", "旧形式")
            app.insert_message(db, self.room, "assistant", "text", "旧形式の返事", meta={"speaker_id": "lead",
                "reply_to": older, "affinity": {"before": 78, "score": 80, "actions": {"本を貸す": 30, "新しい行動": 45}}})
            db.rooms[self.room]["affinities"]["lead"].update(score=80, learned={**existing, "新しい行動": 45})
        self.assertEqual(self.api("POST", path + "/undo", {"message": older})[0], 200)
        with app.database() as db:
            current = db.rooms[self.room]["affinities"]["lead"]
            self.assertEqual((current["score"], current["learned"]), (78, existing))

    def test_undo_image_keeps_shared_file_until_last_fork(self):
        path = "/api/rooms/" + self.room
        with app.database() as db:
            mid = app.insert_message(db, self.room, "user", "request", "港")
            filename = mid + ".png"
            image = app.DATA / "images" / filename
            image.write_bytes(b"PNG")
            app.insert_message(db, self.room, "assistant", "image", "港", meta={"url": "/images/" + filename})
        fork = self.api("POST", path + "/fork")[1]["id"]
        self.assertEqual(self.api("POST", path + "/undo", {"message": mid})[0], 200)
        self.assertTrue(image.exists())
        fork_path = "/api/rooms/" + fork
        fork_mid = self.api("GET", fork_path)[1]["messages"][0]["id"]
        self.assertEqual(self.api("POST", fork_path + "/undo", {"message": fork_mid})[0], 200)
        self.assertFalse(image.exists())

    def test_model_log_includes_http_error_and_malformed_json(self):
        self.api("PUT", "/api/settings", {"log_mode": True})
        error_body = io.BytesIO(b'{"detail":"bad request"}')
        with patch.object(engine, "build_opener") as opener:
            opener.return_value.open.side_effect = engine.HTTPError("http://localhost/test", 422, "invalid", {}, error_body)
            mid = app.enqueue(self.room, {"kind": "text", "content": "こんにちは"})["id"]
            self.wait(mid, "failed")
        self.assertTrue(error_body.closed)
        first, = (app.DATA / "logs").glob("*.log")
        self.assertIn('{"detail":"bad request"}', first.read_text())
        self.assertIn("HTTP 422", first.read_text())
        invalid = io.BytesIO(b'{"message": broken')
        invalid.headers, invalid.status = Message(), 200
        invalid.headers["Content-Type"] = "application/json"
        with patch.object(engine, "build_opener") as opener:
            opener.return_value.open.return_value = invalid
            self.wait(app.enqueue(self.room, {"retry": mid})["id"], "failed")
        second, = set((app.DATA / "logs").glob("*.log")) - {first}
        self.assertIn('{"message": broken', second.read_text())

    def test_ollama_wire_log_and_unavailable_log_folder(self):
        self.api("PUT", "/api/settings", {"provider": "ollama", "model": "local", "log_mode": True})
        answer = group_answer((1, "こんにちは。"))
        events = [{"message": {"thinking": "テスト用フィールド"}, "done": False},
                  {"message": {"content": answer}, "done": True, "done_reason": "stop"}]
        raw = "\n".join(json.dumps(e, ensure_ascii=False) for e in events) + "\n"
        response = io.BytesIO(raw.encode())
        response.status, response.headers = 200, Message()
        response.headers["Content-Type"] = "application/x-ndjson"
        with patch.object(engine, "build_opener") as opener:
            opener.return_value.open.return_value = response
            turns = self.wait(app.enqueue(self.room, {"kind": "text", "content": "挨拶して"})["id"])
        self.assertEqual(turns[-1]["content"], "こんにちは。")
        folder = app.DATA / "logs"
        first, = folder.glob("*.log")
        self.assertIn(raw, first.read_text())
        folder.rename(app.DATA / "saved-logs")
        folder.touch()
        with self.assertLogs(level="ERROR"), patch.object(engine, "generate_text", return_value=answer):
            turns = self.wait(app.enqueue(self.room, {"kind": "text", "content": "もう一度"})["id"])
        self.assertEqual(turns[-1]["content"], "こんにちは。")

    def test_normal_stop_accepts_missing_final_group_marker(self):
        answer = group_answer((1, "うん。"), (2, "星がきれいだね。")).removesuffix("[/reply]")
        for provider, streaming in (("compatible", True), ("abyss", False), ("ollama", True)):
            with self.subTest(provider=provider):
                self.api("PUT", "/api/settings", {"provider": provider, "model": "local"})
                def model(base, path, body, **kwargs):
                    if not streaming:
                        return {"choices": [{"message": {"content": answer}, "finish_reason": "stop"}]}
                    if provider == "ollama":
                        event = {"message": {"content": answer}, "done": True, "done_reason": "stop"}
                        response = io.BytesIO(json.dumps(event).encode() + b"\n")
                    else:
                        event = {"choices": [{"delta": {"content": answer}, "finish_reason": "stop"}]}
                        response = io.BytesIO(("data: " + json.dumps(event) + "\n\ndata: [DONE]\n\n").encode())
                    response.headers = Message()
                    return kwargs["reader"](response)
                with patch.object(engine, "request", side_effect=model) as send:
                    turns = self.wait(app.enqueue(self.room, {"kind": "text", "content": "夜空を見よう"})["id"])
                self.assertEqual(send.call_count, 1)
                self.assertEqual([m["content"] for m in turns[-2:]], ["うん。", "星がきれいだね。"])
                self.assertEqual([m["status"] for m in turns[-2:]], ["done", "done"])
        for answer in ('[{"speaker":1},{"speaker":2}]\n一人目だけ。', '[{"speaker":1}]\n',
                       '[{"speaker":1}]\nまだ途中。\n[/rep'):
            response = {"choices": [{"message": {"content": answer}, "finish_reason": "stop"}]}
            self.api("PUT", "/api/settings", {"provider": "abyss"})
            with patch.object(engine, "request", return_value=response):
                self.wait(app.enqueue(self.room, {"kind": "text", "content": "どうしたの？"})["id"], "failed")

    def test_named_stream_recovers_complete_body_and_preserves_affinity_in_one_call(self):
        self.api("PUT", "/api/settings", {"log_mode": True})
        cfg = {"mode": "auto", "initial": 40, "rules": {}}
        profile = {**self.profiles, "affinity": cfg,
                   "companions": [{**p, "affinity": cfg} for p in self.profiles["companions"]]}
        speaker = profile["companions"][0]["id"]
        learned = {"望遠鏡を貸す": 55}
        with app.database() as db:
            self.room = app.create_room(db, profile, "stars")
            app.insert_message(db, self.room, "assistant", "text", "カイ：カイ：前に来たよ。",
                               meta={"speaker": "カイ", "speaker_id": speaker})
            db.rooms[self.room]["affinities"][speaker] = {"score": 62, "learned": learned}

        parts = ["カ", "イ：カイ", "：「見えるよ」\n", "\n*カイが窓を開ける。*\n", "「灯台はあそこだ」"]
        def respond(base, path, payload, **kwargs):
            self.assertIn({"role": "assistant", "content": group_answer((2, "前に来たよ。"))}, payload["messages"])
            events = [{"choices": [{"delta": {"content": part}}]} for part in parts]
            events.append({"choices": [{"delta": {}, "finish_reason": "stop"}]})
            response = io.BytesIO("".join("data: " + json.dumps(e) + "\n\n" for e in events).encode())
            response.headers = Message()
            return kwargs["reader"](response)
        with patch.object(engine, "request", side_effect=respond) as send:
            mid = app.enqueue(self.room, {"kind": "text", "content": "港が見える？"})["id"]
            turns = self.wait(mid)
        self.assertEqual(send.call_count, 1)
        self.assertEqual(turns[-2]["meta"]["group_speakers"], [speaker])
        self.assertEqual(turns[-1]["meta"]["speaker_id"], speaker)
        self.assertEqual(turns[-1]["content"], "「見えるよ」\n\n*カイが窓を開ける。*\n「灯台はあそこだ」")
        self.assertTrue(turns[-1]["meta"]["affinity"]["unavailable"])
        with app.database() as db:
            current = db.rooms[self.room]["affinities"][speaker]
        self.assertEqual((current["score"], current["learned"]), (62, learned))
        log, = (app.DATA / "logs").glob("*.log")
        self.assertIn("--- 話者名から復元 ---", log.read_text())

    def test_named_replies_validate_every_label_and_target_before_saving(self):
        first, second = self.profiles["companions"]
        for answer, target, finish in [
            ("カイ：こんにちは。\n旅人：こんばんは。", "auto", "stop"),
            ("カイ：こんにちは。\nカイ：もう一度。", "auto", "stop"),
            ("カイ：こんにちは。\nユイ：", "auto", "stop"),
            ("カイ：ユイ：こんにちは。", "auto", "stop"),
            ("カイ：こんにちは。", "all", "stop"),
            ("カイ：こんにちは。\nユイ：こんにちは。", first["id"], "stop"),
            ("カイ：こんにちは。", "auto", "length"),
            ("カイ：こんにちは。", "auto", None),
        ]:
            with self.subTest(answer=answer, target=target, finish=finish):
                result = {"choices": [{"message": {"content": answer}, "finish_reason": finish}]}
                with patch.object(engine, "request", return_value=result):
                    mid = app.enqueue(self.room, {"kind": "text", "content": "やあ", "target": target})["id"]
                    turns = self.wait(mid, "failed")
                self.assertNotIn("group_speakers", turns[-1]["meta"])
                self.assertFalse(any(m["meta"].get("reply_to") == mid for m in turns))
        answer = "ユイ：こんにちは。\n星乃 澪: やあ。\nカイ：おはよう。"
        with patch.object(engine, "request", return_value={"choices": [{"message": {"content": answer}, "finish_reason": "stop"}]}):
            mid = app.enqueue(self.room, {"kind": "text", "content": "みんないる？", "target": "all"})["id"]
            turns = self.wait(mid)
        self.assertEqual([m["meta"]["speaker_id"] for m in turns[-3:]], [second["id"], "lead", first["id"]])
        self.assertEqual([m["content"] for m in turns[-3:]], ["こんにちは。", "やあ。", "おはよう。"])

        duplicate = {**self.profiles, "companions": [first, {**second, "name": first["name"]}]}
        with app.database() as db:
            self.room = app.create_room(db, duplicate, "stars")
        with patch.object(engine, "request", return_value={"choices": [{"message": {"content": "カイ：やあ。"}, "finish_reason": "stop"}]}):
            mid = app.enqueue(self.room, {"kind": "text", "content": "いる？", "target": first["id"]})["id"]
            self.assertEqual(len(self.wait(mid, "failed")), 1)

    def test_comfy_named_replies_require_a_complete_turn_or_all_delimited_speakers(self):
        profile = {**self.profiles, "companions": self.profiles["companions"][:1]}
        with app.database() as db:
            self.room = app.create_room(db, profile, "stars")
        self.api("PUT", "/api/settings", {"provider": "comfy", "model": "local"})
        schema = {"TextGenerateV2": {"input": {"required": {"max_length": ["INT", {"max": 8192}]}}}}
        first = profile["name"] + "：「行こう」"
        second = "カイ：「切符を買うよ」"
        for content, target, expected in [
            (first + "\n" + second, "all", ["「行こう」", "「切符を買うよ」"]),
            (first + "\n[/reply]\nカイ：ついてきて。\n[/reply]", "all", ["「行こう」", "ついてきて。"]),
            (first, "auto", []),
            (first + "\n[/reply]", "auto", []),
            (first + "\nカイ：「切符を", "all", []),
            (first + "\nカイ：切符を", "all", []),
            (first + "\n[/turn]", "all", []),
            (second + "\n*カイが立ち上がる。*\n[/reply]\n[/turn]", "auto", ["「切符を買うよ」\n*カイが立ち上がる。*"]),
            (second + "\n[/rep", "auto", []),
        ]:
            with self.subTest(content=content, target=target), patch.object(engine, "request", return_value=schema), \
                 patch.object(engine, "run", return_value={"3": {"text": [content]}}) as graph:
                mid = app.enqueue(self.room, {"kind": "text", "content": "聞こえる？", "target": target})["id"]
                rows = self.wait(mid, "done" if expected else "failed")
                self.assertEqual([m["content"] for m in rows if m["meta"].get("reply_to") == mid], expected)
                self.assertIn("[/turn]", graph.call_args.args[1]["2"]["inputs"]["prompt"])
                if not expected:
                    self.assertNotIn("group_speakers", rows[-1]["meta"])

    def test_retry_keeps_partial_until_replacement_and_applies_affinity_once(self):
        cfg = {"mode": "auto", "initial": 55, "rules": {}}
        profile = {**self.profiles, "affinity": cfg, "companions": [{**self.profiles["companions"][0], "affinity": cfg}]}
        with app.database() as db:
            self.room = app.create_room(db, profile, "stars")
        one, two = ({"speaker": i, "delta": 2, "reason": "親切", "actions": []} for i in (1, 2))
        truncated = group_answer((one, "先に行くね。"), (two, "僕も行く。")).removesuffix("[/reply]")
        result = {"choices": [{"message": {"content": truncated}, "finish_reason": "length"}]}
        with patch.object(engine, "request", return_value=result):
            mid = app.enqueue(self.room, {"kind": "text", "content": "みんな行く？"})["id"]
            failed = self.wait(mid, "failed")
        self.assertIn("出力上限", failed[0]["detail"])
        self.assertEqual([m["status"] for m in failed], ["failed", "done", "interrupted"])
        with patch.object(engine, "request", side_effect=engine.EngineError("未接続")):
            again = self.wait(app.enqueue(self.room, {"retry": mid})["id"], "failed")
        self.assertEqual(again[1:], failed[1:])
        self.assertEqual(self.api("GET", "/api/rooms/" + self.room)[1]["scores"], {"lead": 57})
        answer = group_answer((two, "一緒に行こう。"))
        with patch.object(engine, "generate_text", return_value=answer) as model:
            turns = self.wait(app.enqueue(self.room, {"retry": mid})["id"])
        self.assertEqual(model.call_count, 1)
        self.assertEqual([m["id"] for m in turns], [m["id"] for m in failed])
        self.assertEqual(turns[1], failed[1])
        self.assertEqual((turns[2]["content"], turns[2]["status"]), ("一緒に行こう。", "done"))
        self.assertEqual(self.api("GET", "/api/rooms/" + self.room)[1]["scores"],
                         {"lead": 57, profile["companions"][0]["id"]: 57})

    def test_fork_copies_history_and_relationships_and_keeps_images_until_last_fork(self):
        portrait = "a" * 64
        (app.DATA / "refs" / (portrait + ".png")).write_bytes(b"portrait")
        profile = {**self.profiles, "reference": portrait, "introduction": "*鐘が鳴る。*", "greeting": "おはよう。",
                   "affinity": {"mode": "auto", "initial": 50, "rules": {}}}
        learned = {"秘密を話す": 68}
        with app.database() as db:
            source = app.create_room(db, profile, "observatory")
            user = app.insert_message(db, source, "user", "text", "港へ行こう。")
            reply = app.insert_message(db, source, "assistant", "text", "うん。 *頷く*",
                                       meta={"speaker_id": "lead", "speaker": profile["name"], "reply_to": user})
            request = app.insert_message(db, source, "user", "request", "この場面", meta={"scene_message_ids": [reply]})
            url = "/images/" + request + ".png"
            image = app.DATA / url.lstrip("/")
            image.write_bytes(b"illustration")
            app.insert_message(db, source, "assistant", "image", "この場面", meta={"url": url, "references": [portrait]})
            db.rooms[source]["affinities"]["lead"] = {"score": 72, "learned": learned}
        src_path = "/api/rooms/" + source
        original = self.api("GET", src_path)[1]
        key = "e" * 32
        for _ in range(2):
            status, fork = self.api("POST", src_path + "/fork", {"fork_id": key})
            self.assertEqual(status, 200, fork)
            self.assertEqual((fork["id"], fork["profile"], fork["art"], fork["scores"]),
                             (key, profile, "observatory", {"lead": 72}))
            self.assertGreater(fork["fork_number"], 0)
        fork_path = "/api/rooms/" + key
        copied = self.api("GET", fork_path)[1]["messages"]
        source_messages = original["messages"]
        self.assertEqual(len(copied), len(source_messages))
        self.assertTrue({m["id"] for m in source_messages}.isdisjoint(m["id"] for m in copied))
        for left, right in zip(source_messages, copied):
            for field in ("role", "kind", "content", "status", "created", "parts"):
                self.assertEqual(left.get(field), right.get(field))
        self.assertEqual(copied[-3]["meta"]["reply_to"], copied[-4]["id"])
        self.assertEqual(copied[-2]["meta"]["scene_message_ids"], [copied[-3]["id"]])
        self.assertEqual(copied[-1]["meta"], source_messages[-1]["meta"])
        with app.database() as db:
            self.assertEqual(db.rooms[key]["affinities"]["lead"]["learned"], learned)
        self.assertEqual(self.api("PUT", fork_path, {"character_id":"lead", "character":{"name":"灯"}})[0], 200)
        with patch.object(engine, "generate_text", return_value=group_answer((2, "分岐先だけの返信"))):
            self.room = key
            self.wait(app.enqueue(key, {"kind": "text", "content": "こちらへ行こう", "target": profile["companions"][0]["id"]})["id"])
        self.assertEqual(self.api("GET", src_path)[1], original)
        _, nested = self.api("POST", fork_path + "/fork")
        self.assertNotEqual(nested["fork_number"], fork["fork_number"])
        for rid in (key, source):
            self.assertEqual(self.api("DELETE", "/api/rooms/" + rid)[0], 200)
            self.assertTrue(image.exists())
        self.assertEqual([item["room"] for item in self.api("GET", "/api/gallery")[1]], [nested["id"]])
        self.assertEqual(self.api("DELETE", "/api/rooms/" + nested["id"])[0], 200)
        self.assertFalse(image.exists())
        self.assertTrue((app.DATA / "refs" / (portrait + ".png")).exists())

    def test_fork_of_active_turn_can_retry_independently(self):
        second = self.profiles["companions"][0]["id"]
        with app.database() as db:
            mid = app.insert_message(db, self.room, "user", "text", "みんな、いる？", "pending",
                                     {"target": "auto", "group_speakers": ["lead", second]})
            for speaker, name, status in [("lead", "星乃 澪", "done"), (second, "カイ", "streaming")]:
                app.insert_message(db, self.room, "assistant", "text", "ここだよ", status,
                                   {"speaker_id": speaker, "speaker": name, "reply_to": mid})
        source_path = "/api/rooms/" + self.room
        _, fork = self.api("POST", source_path + "/fork")
        self.room = fork["id"]
        cloned = self.api("GET", "/api/rooms/" + self.room)[1]["messages"]
        self.assertEqual([m["status"] for m in cloned], ["failed", "done", "interrupted"])
        with patch.object(engine, "generate_text", return_value=group_answer((2, "こっちだよ。"))) as model:
            turns = self.wait(app.enqueue(self.room, {"retry": cloned[0]["id"]})["id"])
        self.assertEqual(model.call_count, 1)
        self.assertEqual([m["status"] for m in turns], ["done"] * 3)
        self.assertEqual(turns[1]["id"], cloned[1]["id"])
        self.assertEqual(turns[-1]["meta"]["reply_to"], cloned[0]["id"])
        self.assertEqual([m["status"] for m in self.api("GET", source_path)[1]["messages"]], ["pending", "done", "streaming"])

    def test_delete_room_scope_and_empty_restart(self):
        with app.database() as db:
            other = next(rid for rid in db.rooms if rid != self.room)
            def add_image(rid):
                mid = app.insert_message(db, rid, "user", "request", "海")
                name = mid + ".png"
                app.insert_message(db, rid, "assistant", "image", "海", meta={"url": "/images/" + name})
                path = app.DATA / "images" / name
                path.write_bytes(b"test")
                return path
            deleted = add_image(self.room)
            kept = add_image(other)
            before = app.entries(db, other)
        app.delete_room(self.room)
        self.assertFalse(deleted.exists())
        self.assertTrue(kept.exists())
        with app.database() as db:
            self.assertEqual(app.entries(db, self.room), [])
            self.assertEqual(app.entries(db, other), before)
            self.assertNotIn(self.room, db.rooms)
        app.delete_room(other)
        app.setup()
        with app.database() as db:
            self.assertEqual(len(db.rooms), 0)
            new_room = app.create_room(db, self.profiles, "stars")
            self.assertEqual(app.room_record(db, new_room)["id"], new_room)

    def test_blank_turn_continues_the_scene_and_can_be_retried_and_undone(self):
        intro = "雪の港に汽笛が響いた。"
        profile = {**self.profiles, "companions": [], "introduction": intro,
                   "affinity": {"mode": "off", "initial": 50, "rules": {}}}
        with app.database() as db:
            self.room = app.create_room(db, profile, "stars")
        path = "/api/rooms/" + self.room
        before = self.api("GET", path)[1]["messages"]
        answer = "*桟橋に足音が響く。*「誰だろう？」*澪は振り返った。*"
        with patch.object(engine, "generate_text", side_effect=[engine.EngineError("接続が中断"), answer, "「船長だよ」"]) as model:
            code, result = self.api("POST", path + "/messages", {"kind": "text", "content": "　\n"})
            self.assertEqual(code, 202)
            mid = result["id"]
            failed = self.wait(mid, "failed")
            self.assertEqual((failed[-1]["kind"], failed[-1]["content"]), ("continue", ""))
            self.assertEqual(self.api("POST", path + "/messages", {"retry": mid}), (202, {"id": mid}))
            turns = self.wait(mid)
            self.assertEqual(turns[-1]["parts"], ["", "桟橋に足音が響く。", "「誰だろう？」", "澪は振り返った。", ""])
            for call in model.call_args_list:
                sent = call.args[1]
                self.assertIn(("assistant", intro), sent)
                self.assertIn("冬の港", sent[0][1])
                self.assertEqual(sent[-1], ("user", app.CONTINUE_SCENE))
            next_id = self.api("POST", path + "/messages", {"kind": "text", "content": "誰が来たの？"})[1]["id"]
            self.wait(next_id)
            history = model.call_args.args[1]
            self.assertNotIn(("user", app.CONTINUE_SCENE), history)
            self.assertIn(("assistant", answer), history)
        for turn_id in (next_id, mid):
            self.assertEqual(self.api("POST", path + "/undo", {"message": turn_id})[0], 200)
        self.assertEqual(self.api("GET", path)[1]["messages"], before)

    def test_blank_first_group_turn_uses_target_and_can_be_cancelled(self):
        path = "/api/rooms/" + self.room
        with patch.object(engine, "generate_text", return_value=group_answer((2, "*波が砕けた。*"))) as model:
            turn = self.api("POST", path + "/messages", {"kind": "text", "target": self.profiles["companions"][0]["id"]})
            self.assertEqual(turn[0], 202)
            messages = self.wait(turn[1]["id"])
            self.assertEqual([m["kind"] for m in messages], ["continue", "text"])
            self.assertEqual(messages[-1]["meta"]["speaker"], "カイ")
            self.assertEqual(messages[-1]["parts"], ["", "波が砕けた。", ""])
            self.assertEqual(model.call_count, 1)
            self.assertEqual(model.call_args.args[1][-1], ("user", "【宛先】カイ（人物番号2）\n" + app.CONTINUE_SCENE))
            self.assertEqual(messages[0]["content"], "")
        for body in ({"kind": "request", "content": " "}, {"kind": "text", "content": 7}):
            self.assertEqual(self.api("POST", path + "/messages", body)[0], 400)
        with patch.object(app.threading, "Thread"):
            pending = self.api("POST", path + "/messages", {"kind": "text", "content": None})[1]["id"]
            self.assertEqual(self.api("POST", path + "/cancel", {"message": pending})[0], 200)
        self.assertEqual(self.api("GET", path)[1]["messages"], messages)

    def test_script_headings_in_old_and_new_solo_replies(self):
        speech = "「あっ、みーっつけ！ おにいちゃんの手、ここにあったんだね。がんばってるからねー、えへへ」"
        example = "紬：" + speech + "\nナレーション："
        profile = {**self.profiles, "name": "紬", "greeting": example, "companions": []}
        with app.database() as db:
            self.room = app.create_room(db, profile, "stars")
            self.assertEqual(app.entries(db, self.room)[0]["content"], speech)
        path = "/api/rooms/" + self.room
        with patch.object(engine, "generate_text", return_value=example) as model:
            mid = self.api("POST", path + "/messages", {"kind": "text", "content": "こんにちは"})[1]["id"]
            turn = self.wait(mid)[-1]
            self.assertEqual(turn["content"], speech)
            self.assertEqual(turn.get("parts", [turn["content"]]), [speech])
            self.assertIn(("assistant", speech), model.call_args.args[1])
            self.assertNotIn("ナレーション：", str(model.call_args.args[1]))
        self.assertEqual(app.clean_reply("\\\n紬：" + speech + "\\\nナレーション：", "紬"), speech)
        for suffix in ("ナ", "ナレーシ", "ナレーション："):
            public = app.clean_reply("紬：" + speech + "\n" + suffix, "紬", partial=True)
            self.assertEqual(public.strip(), speech)
        ordinary = "「台本に『ナレーション：波の音』って書いてあるね」"
        self.assertEqual(app.clean_reply(ordinary, "紬"), ordinary)
        with patch.object(engine, "generate_text", return_value="紬：\nナレーション："):
            mid = self.api("POST", path + "/messages", {"kind": "text", "content": "もう一度"})[1]["id"]
            self.assertIn("本文がありません", self.wait(mid, "failed")[-1]["detail"])

    def test_narrator_heading_in_planned_and_named_group_replies(self):
        passage = "カイ：「待って」\nナレーション：\n波が寄せた。\nカイ：「今だ」\nナレーション："
        bodies = [group_answer((2, passage)), passage + "\nユイ：「走ろう」"]
        for body in bodies:
            with self.subTest(body=body), patch.object(engine, "request", return_value={
                    "choices": [{"message": {"content": body}, "finish_reason": "stop"}]}):
                mid = app.enqueue(self.room, {"kind": "text", "content": "渡れる？"})["id"]
                replies = [m for m in self.wait(mid) if m["meta"].get("reply_to") == mid]
                self.assertEqual([m["meta"]["speaker"] for m in replies], ["カイ"] if body == bodies[0] else ["カイ", "ユイ"])
                self.assertEqual([p.strip() for p in replies[0]["parts"]], ["「待って」", "波が寄せた。", "「今だ」"])
                self.assertEqual(replies[0]["content"], "「待って」\n*波が寄せた。*\n「今だ」")
        first = self.profiles["companions"][0]
        with app.database() as db:
            legacy = app.insert_message(db, self.room, "assistant", "text", passage, meta={"speaker_id": first["id"]})
            self.assertEqual(app.entries(db, self.room, legacy)[0]["content"], "「待って」\n*波が寄せた。*\n「今だ」")
        opening = "ナレーション：雨が降った。\nカイ：「戻ろう」"
        with patch.object(engine, "request", return_value={"choices": [{"message": {"content": opening}, "finish_reason": "stop"}]}):
            mid = app.enqueue(self.room, {"kind": "text", "content": "雨かな？"})["id"]
            self.assertEqual(self.wait(mid)[-1]["content"], "*雨が降った。*\n「戻ろう」")

    def test_reply_narration_in_streams_and_unmarked_novel_paragraphs(self):
        self.assertEqual(app.reply_parts("「行こう」*雨が", partial=True), ["「行こう」", "雨が", ""])
        self.assertEqual(app.reply_parts(r"\*雨音。\*「行こう」"), ["", "雨音。", "「行こう」"])
        old = "雨が降る。\n「傘は？」\n風が強まる。"
        self.assertEqual([p.strip() for p in app.reply_parts(old)], ["", "雨が降る。", "「傘は？」", "風が強まる。", ""])
        inline = "雨が降る。　「傘は？」澪は軒下を見た。"
        self.assertEqual(app.reply_parts(inline), ["", "雨が降る。", "　「傘は？」", "澪は軒下を見た。", ""])
        spoken = "昨日も「雨」って言ったね。"
        self.assertEqual(app.reply_parts(spoken), [spoken])
        self.assertEqual(app.reply_parts("「雨」って言ったね。"), ["「雨」って言ったね。"])

    def test_narration_in_chat(self):
        passage = "風が強いね。 " + r"\*澪が窓を閉める。\*" + "\n*灯りが揺れる。\n波が光る。*"
        with patch.object(engine, "generate_text", return_value=group_answer((1, "ええ。 *カイが頷く。*"))) as generate:
            turns = self.wait(app.enqueue(self.room, {"kind": "text", "content": passage, "target": "lead"})["id"])
        self.assertEqual(turns[0]["parts"], ["風が強いね。 ", "澪が窓を閉める。", "\n", "灯りが揺れる。\n波が光る。", ""])
        self.assertEqual(turns[0]["content"], passage)
        self.assertEqual(turns[1]["parts"], ["ええ。 ", "カイが頷く。", ""])
        messages = generate.call_args.args[1]
        self.assertIn("内心", messages[0][1])
        self.assertIn("*澪が窓を閉める。*", messages[-1][1])
        self.assertEqual(NARRATION.split("**強調** と片側の *"), ["**強調** と片側の *"])

    def test_generated_player_lines_in_solo_group_and_continuation(self):
        passage = "「鐘が聞こえた？」\n*足が止まる。*\n【主人公】「次の列車かな？」\n「耳を澄まして」"
        expected = [("speaker", "「鐘が聞こえた？」"), ("narrator", "足が止まる。"),
                    ("protagonist", "次の列車かな？"), ("speaker", "「耳を澄まして」")]
        for grouped in (False, True):
            profile = {**self.profiles, "protagonist": {"name": "透"},
                       "companions": self.profiles["companions"] if grouped else []}
            with app.database() as db:
                self.room = app.create_room(db, profile, "stars")
            answer = group_answer((1, passage)) if grouped else passage
            with patch.object(engine, "generate_text", return_value=answer) as model:
                mid = app.enqueue(self.room, {"kind": "text", "content": "" if grouped else "あれ？"})["id"]
                rows = self.wait(mid)
            self.assertEqual(model.call_count, 1)
            self.assertIn("10行以上", model.call_args.args[1][0][1])
            self.assertEqual([r["role"] for r in rows], ["user", "assistant"])
            self.assertEqual([(s["kind"], s["text"]) for s in rows[-1]["segments"]], expected)
            with app.database(write=False) as db:
                self.assertIn("透（主人公）：次の列車かな？", app.recent_history(db, self.room, profile)[-1][1])
                self.assertIn("【主人公】「次の列車かな？」", app.recent_history(db, self.room, profile, for_story=True)[-1][1])
        for prefix in ["【", "【主", "【主人公", "【主人公】", "【主人公】「"]:
            self.assertEqual(app.player_segments("「声だ」\n" + prefix, partial=True), [{"kind":"speaker","text":"「声だ」"}])
        self.assertEqual(app.player_segments("【主人公】「次の", partial=True), [{"kind":"protagonist","text":"次の"}])
        echoed = "ナレーション：足が止まる。\n【主人公】「誰？」\n澪：「私だよ」"
        self.assertEqual(app.clean_reply(echoed, "澪"), "*足が止まる。*\n【主人公】「誰？」\n「私だよ」")

    def test_protagonist_in_opening_is_an_assistant_story_line(self):
        profile = {**self.profiles, "protagonist": {"name":"透"}, "introduction":
                   "*灯りがともる。*\n【主人公】「誰？」\n\nカイ\n\n僕だよ。"}
        with app.database() as db:
            rid = app.create_room(db, profile, "stars")
            rows = app.entries(db, rid)
            self.assertEqual([r["meta"]["speaker"] for r in rows], ["ナレーション", "透", "カイ"])
            self.assertEqual(rows[1]["segments"], [{"kind":"protagonist","text":"誰？"}])
            self.assertEqual(rows[1]["role"], "assistant")
            self.assertEqual(app.recent_history(db, rid, profile, for_story=True)[1], ("assistant", "【主人公】「誰？」"))

    def test_portrait_candidates_use_current_settings_and_only_save_on_adoption(self):
        path = "/api/references/generate"
        room_path = "/api/rooms/" + self.room
        payload = {"person": {"name": "栞", "appearance": "銀髪と紺の外套"}, "world": "冬の港町"}
        directions = "全身を水彩で描いて。\nこちらに手を振る姿。"
        conf = {**settings.defaults(), "model": "portrait-writer", "image_url": "http://localhost:8189"}
        with app.database() as db:
            db.preferences = conf
        graphs = []

        def service(base, route, body=None, **kwargs):
            if route == "/chat/completions":
                self.assertEqual(base, conf["chat_url"])
                self.assertEqual(body["model"], conf["model"])
                self.assertNotIn("max_tokens", body)
                source = body["messages"][1]["content"]
                self.assertEqual(body["messages"][0]["content"].endswith(engine.IMAGE_DIRECTIONS_RULE), bool(graphs))
                for expected in ("栞", "銀髪と紺の外套", "冬の港町"):
                    self.assertIn(expected, source)
                self.assertNotIn(self.profiles["name"], source)
                prompt = "One silver-haired person wearing a navy cloak."
                if graphs:
                    self.assertIn(directions, source)
                    prompt = json.dumps({"prompt": "Full-length watercolor, waving. " + prompt})
                else:
                    self.assertNotIn("追加指示", source)
                return {"choices": [{"message": {"content": prompt}}]}
            self.assertEqual(base, conf["image_url"])
            if route == "/prompt":
                graphs.append(body["prompt"])
                return {"prompt_id": "portrait"}
            if route == "/history/portrait":
                return {"portrait": {"outputs": {"9": {"images": [{"filename": "p.png", "subfolder": "", "type": "output"}]}}}}
            self.assertTrue(route.startswith("/view?"))
            buffer = io.BytesIO()
            Image.new("RGB", (12, 12), (10 * len(graphs), 0, 0)).save(buffer, "PNG")
            return buffer.getvalue()

        with patch.object(engine, "request", side_effect=service), patch.object(engine.secrets, "randbits", side_effect=[1, 2]):
            self.assertEqual(self.api("POST", path, {"person": {"name": " "}})[0], 400)
            candidates = []
            for seed in (1, 2):
                request = payload if seed == 1 else {**payload, "directions": directions}
                code, image = self.api("POST", path, request)
                self.assertEqual(code, 200)
                candidates.append(image)
                graph = graphs[-1]
                self.assertEqual(graph["38"]["inputs"]["seed"], seed)
                self.assertIn("silver-haired", graph["32"]["inputs"]["prompt"])
                self.assertEqual("watercolor" in graph["32"]["inputs"]["prompt"], seed == 2)
                self.assertFalse(any(k.startswith("images.") for k in graph["32"]["inputs"]))
                self.assertFalse(any(node["class_type"] == "LoadImage" for node in graph.values()))
        self.assertNotEqual(*candidates)
        self.assertEqual(list((app.DATA / "refs").iterdir()), [])
        self.assertEqual(self.api("GET", room_path)[1]["profile"], self.profiles)
        ids = [self.api("POST", "/api/references", {"image": base64.b64encode(png).decode()})[1]["id"] for png in candidates]
        profile = {**self.profiles, "reference": ids[0], "protagonist": {"name": "栞", "reference": ids[1]}}
        self.assertEqual(self.api("PUT", room_path, {"profile": profile})[0], 200)
        with patch.object(engine, "draw_portrait", side_effect=engine.EngineError("ComfyUI 未接続")):
            self.assertEqual(self.api("POST", path, payload), (502, {"error": "ComfyUI 未接続"}))
        stored = self.api("GET", room_path)[1]["profile"]
        self.assertEqual(engine.image_refs(stored), [(profile["name"], ids[0]), ("主人公（栞）", ids[1])])

    def test_portrait_directions_without_profile_and_invalid_values(self):
        path = "/api/references/generate"
        image = io.BytesIO()
        Image.new("RGB", (12, 12)).save(image, "PNG")
        with patch.object(engine, "draw_portrait", return_value=image.getvalue()) as draw:
            for value in ("  ", "字" * 4001, {"style": "水彩"}):
                with self.subTest(value_type=type(value)):
                    self.assertEqual(self.api("POST", path, {"directions": value})[0], 400)
            draw.assert_not_called()
            self.assertEqual(self.api("POST", path, {"directions": "  港で笑う船長  "})[0], 200)
            self.assertEqual(draw.call_args.args[1:], ({}, "", "港で笑う船長"))

    def test_moss_scene_sources_retry_and_workflow(self):
        self.api("PUT", "/api/settings", {"image_engine": "moss", "moss_system": "Describe the action in English."})
        route = "/api/rooms/" + self.room
        def png(color):
            buffer = io.BytesIO()
            Image.new("RGBA", (16, 16), color).save(buffer, "PNG")
            return buffer.getvalue()
        def upload(color):
            return self.api("POST", "/api/references", {"image":base64.b64encode(png(color)).decode()})[1]["id"]
        lead, extra = upload("red"), upload((0, 128, 128, 120))
        with Image.open(app.DATA / "refs" / (extra + ".png")) as ref:
            self.assertEqual(ref.mode, "RGBA")
        request = {"kind":"request", "content":"橋を渡る", "size":"wide", "directions":"夕日"}
        self.assertEqual(self.api("POST", route + "/messages", request)[0], 400)
        kai, yui = self.profiles["companions"]
        self.api("PUT", route, {"profile":{**self.profiles, "reference":lead,
                                          "companions":[{**kai, "reference":lead}, yui]}})
        other = "1" * 32 + ".png"
        image_url = "/images/" + other
        (app.DATA / "images" / other).write_bytes(png("blue"))
        with app.database() as db:
            second_room = app.create_room(db, self.profiles, "stars")
            app.insert_message(db, second_room, "assistant", "image", "以前の場面", meta={"url":image_url})
        for invalid in ([], [lead]*5, [lead, lead], ["../refs/secret.png"], ["/images/" + "2"*32 + ".png"]):
            self.assertEqual(self.api("POST", route + "/messages", {**request,"moss_references":invalid})[0], 400)
        record = {"10":{"images":[{"filename":"moss.png","type":"output","subfolder":""}]}}
        with patch.object(engine, "DATA", app.DATA), patch.object(engine, "generate_text", return_value='{"prompt":"Crossing the bridge."}') as writer, \
                patch.object(engine, "upload_ref", side_effect=lambda base, ident, *, subfolder: "lunaria-"+ident+".png") as send_ref, \
                patch.object(engine, "request", return_value=png("green")), patch.object(engine, "run", return_value=record) as run:
            default = self.wait(app.enqueue(self.room, request)["id"])[-1]["meta"]
            self.assertEqual(default["references"], [[self.profiles["name"], lead]])
            with app.database() as db:
                scene = app.insert_message(db, self.room, "assistant", "text", "「橋を渡ろう」",
                                           meta={"speaker_id":kai["id"]})
                missing = app.insert_message(db, self.room, "user", "text", "行こう", meta={"target":yui["id"]})
            for options in ({"scene_message_ids":[scene]}, {"reference_person_id":kai["id"],"moss_references":[lead]}):
                meta = self.wait(app.enqueue(self.room, {**request, **options})["id"])[-1]["meta"]
                self.assertEqual(meta["references"], [[kai["name"], lead]])
            self.assertEqual(self.api("POST", route + "/messages", {**request,"scene_message_ids":[missing]})[0], 400)
            manual = self.wait(app.enqueue(self.room, {**request,"scene_message_ids":[missing],"moss_references":[extra]})["id"])[-1]
            self.assertEqual(manual["meta"]["references"], [["アップロード画像", extra]])
            with patch.object(engine, "run", side_effect=engine.EngineError("一時エラー")):
                mid = app.enqueue(self.room, {**request,"moss_references":[extra, image_url, lead]})["id"]
                self.wait(mid, "failed")
            app.delete_room(second_room)
            self.assertFalse((app.DATA / "images" / other).exists())
            self.api("PUT", "/api/settings", {"image_engine":"anima"})
            send_ref.reset_mock()
            result = self.wait(app.enqueue(self.room, {"retry":mid})["id"])[-1]["meta"]
            ids = [ident for name, ident in result["references"]]
            self.assertEqual((ids[0], ids[2], result["image_engine"]), (extra, lead, "moss"))
            self.assertEqual(result["references"][1][0], "生成画像")
            self.assertTrue((app.DATA / "refs" / (ids[1] + ".png")).exists())
            self.assertEqual([c.args[1] for c in send_ref.call_args_list], ids)
            self.assertTrue(all(c.kwargs == {"subfolder": ""} for c in send_ref.call_args_list))
            graph = run.call_args.args[1]
            inputs = graph["11"]["inputs"]
            self.assertEqual([inputs["reference_"+str(i)] for i in range(1, 5)], ["lunaria-"+i+".png" for i in ids]+["none"])
            self.assertEqual(graph["7"]["inputs"]["model"], ["11",0])
            self.assertEqual(graph["6"]["inputs"]["width"], 1216)
            self.assertEqual(graph["4"]["inputs"]["text"], "Crossing the bridge.")
            self.assertIn("Describe the action in English.", writer.call_args.args[1][0][1])
            self.assertTrue(writer.call_args.args[1][0][1].endswith(engine.IMAGE_DIRECTIONS_RULE))
            self.assertNotIn("<Picture", result["prompt"])

    def test_moss_portrait_first_and_referenced(self):
        self.api("PUT", "/api/settings", {"image_engine":"moss"})
        buf = io.BytesIO()
        Image.new("RGB", (8, 8)).save(buf, "PNG")
        image = buf.getvalue()
        ident = self.api("POST", "/api/references", {"image":base64.b64encode(image).decode()})[1]["id"]
        route = "/api/references/generate"
        record = {"10":{"images":[{"filename":"moss.png","type":"output","subfolder":""}]}}
        with patch.object(engine, "generate_text", return_value='{"prompt":"A portrait."}'), patch.object(engine, "run", return_value=record) as run, \
                patch.object(engine, "request", return_value=image), patch.object(engine, "upload_ref", return_value="source.png"):
            for sources in ([], [ident]):
                self.assertEqual(self.api("POST", route, {"directions":"木陰で微笑む", "moss_references":sources})[0], 200)
                graph = run.call_args.args[1]
                self.assertEqual(graph["7"]["inputs"]["model"], ["11" if sources else "1", 0])
                if sources:
                    self.assertEqual(graph["11"]["inputs"]["reference_1"], "source.png")

    def test_import_reference_from_configured_comfy_history(self):
        base = self.api("GET", "/api/settings")[1]["image_url"]
        route = "/api/references/comfy-history"
        outputs = [{"filename":"preview.png","type":"temp"}, {"filename":"参考.png","subfolder":"folder","type":"output"}]
        record = {"test-job":{"outputs":{"10":{"images":outputs}}}}
        buffer = io.BytesIO()
        Image.new("RGBA", (12,12), (50,60,70,90)).save(buffer, "PNG")
        with patch.object(engine, "request", side_effect=[record, record, buffer.getvalue(), {}]) as request:
            code, result = self.api("GET", route)
            self.assertEqual((code, result["images"]), (200, [{"job":"test-job","index":0,"name":"folder/参考.png"}]))
            choice = {**result["images"][0], "image_url":base}
            self.assertEqual(self.api("POST", route, {**choice, "image_url":"http://unrelated"})[0], 409)
            self.assertEqual(self.api("POST", route, {**choice, "job":"../../other"})[0], 400)
            code, ref = self.api("POST", route, choice)
            self.assertEqual(code, 201)
            self.assertTrue((app.DATA / "refs" / (ref["id"] + ".png")).exists())
            with app.database() as db:
                self.assertEqual(app.resolve_moss_refs(db, ["comfy:" + ref["id"]]), [["ComfyUI の生成画像", ref["id"]]])
            self.assertEqual(self.api("POST", route, choice)[0], 404)
            self.assertTrue(request.call_args_list[2].args[1].startswith("/view?filename="))
            self.assertTrue(all(c.args[0] == base for c in request.call_args_list))

    def test_anima_settings_and_file_lists_follow_image_connection(self):
        route = "/api/settings"
        self.assertEqual(self.api("GET", route)[1]["image_engine"], "minimax")
        options = {"image_engine": "anima", "anima_model": "alt/base.safetensors", "anima_lora": "style/ink.safetensors",
                   "anima_strength": 0.65, "anima_trigger": "ink linework", "anima_system": "Compose a painting prompt."}
        self.assertEqual(self.api("PUT", route, options)[0], 200)
        for invalid in ({"image_engine": "bad"}, {"anima_model": ""}, {"anima_lora": "../other.safetensors"},
                        {"anima_strength": True}, {"anima_strength": 120}, {"anima_lora_enabled": "false"},
                        {"anima_lora_enabled": True, "anima_lora": ""}, {"anima_text_encoder": ""}, {"anima_vae": "../vae"}):
            self.assertEqual(self.api("PUT", route, invalid)[0], 400)
        saved = self.api("GET", route)[1]
        self.assertEqual({k: saved[k] for k in options}, options)
        self.assertIn("Anima", engine.story_instruction(saved, self.profiles))
        target = {"image_url": "http://localhost:9191/comfy/"}
        for folder, names in (("loras", ["style/ink.safetensors"]), ("diffusion_models", ["alt/別モデル.safetensors", "other.safetensors"]),
                              ("text_encoders", ["qwen/encoder.safetensors"]), ("vae", ["qwen/vae.safetensors"])):
            with patch.object(engine, "request", return_value=names) as query:
                self.assertEqual(self.api("POST", route + "/" + folder, target), (200, {folder: names}))
                query.assert_called_once_with("http://localhost:9191/comfy", "/models/" + folder, timeout=8)
        listing = route + "/diffusion_models"
        with patch.object(engine, "request", return_value=[]) as query:
            self.assertEqual(self.api("POST", listing, {"image_url": ""})[0], 400)
            query.assert_not_called()
            self.assertEqual(self.api("POST", listing, target), (200, {"diffusion_models": []}))
        with patch.object(engine, "request", return_value={"wrong": []}):
            self.assertEqual(self.api("POST", listing, target)[0], 502)
        self.assertEqual(self.api("GET", route)[1], saved)
        # Preferences saved before the switch existed used a non-empty filename to enable LoRA.
        with app.database() as db:
            db.preferences = options
        self.assertIs(self.api("GET", route)[1]["anima_lora_enabled"], True)
        self.assertEqual(self.api("PUT", route, {"image_engine":"minimax"})[1]["anima_lora"], options["anima_lora"])

    def test_anima_scenes_and_portraits_use_optional_lora_without_images(self):
        room_path = "/api/rooms/" + self.room
        directions = "窓から射す光"
        buffer = io.BytesIO()
        Image.new("RGB", (8, 8)).save(buffer, "PNG")
        output = {"save": {"images": [{"filename": "anima.png", "subfolder": "", "type": "output"}]}}
        request = {"kind": "request", "content": "港の二人", "size": "wide", "directions": directions}
        self.assertEqual(self.api("POST", room_path + "/messages", request)[0], 400)
        def write(conf, turns):
            if turns[0][1].endswith(engine.IMAGE_DIRECTIONS_RULE):
                return '{"prompt":"Travelers in sunlight."}'
            return "Travelers in sunlight."
        with patch.object(engine, "generate_text", side_effect=write) as writer, \
                patch.object(engine, "run", return_value=output) as run, \
                patch.object(engine, "request", return_value=buffer.getvalue()), patch.object(engine, "upload_ref") as upload:
            model = "alt/別モデル.safetensors"
            for enabled in (False, True, False):
                filename = "style/ink.safetensors"
                options = {"image_engine":"anima", "anima_lora_enabled":enabled, "anima_model":model,
                           "anima_text_encoder":"qwen/encoder.safetensors", "anima_vae":"qwen/vae.safetensors",
                           "anima_lora":filename, "anima_trigger":"inkwork", "anima_strength":0.7}
                self.assertEqual(self.api("PUT", "/api/settings", options)[0], 200)
                self.assertEqual(self.api("GET", "/api/settings")[1]["anima_lora"], filename)
                lora = filename if enabled else ""
                if lora:
                    ident = self.api("POST", "/api/references", {"image":base64.b64encode(buffer.getvalue()).decode()})[1]["id"]
                    self.api("PUT", room_path, {"profile":{**self.profiles, "reference":ident}})
                code, message = self.api("POST", room_path + "/messages", request)
                self.assertEqual(code, 202)
                meta = self.wait(message["id"])[-1]["meta"]
                self.assertEqual((meta["image_engine"], meta["references"], meta.get("lora", "")), ("anima", [], lora))
                scene_prompt = "Travelers in sunlight." + (", inkwork" if lora else "")
                self.assertEqual(meta["prompt"], scene_prompt)
                system, source = [t[1] for t in writer.call_args.args[1]]
                self.assertIn("Anima", system)
                self.assertTrue(system.endswith(engine.IMAGE_DIRECTIONS_RULE))
                self.assertIn(directions, source)
                self.assertIn("港の二人", source)
                self.assertNotIn("<Picture", source)
                scene_graph = run.call_args.args[1]
                self.assertEqual(scene_graph["latent"]["inputs"]["width"], 1216)
                self.assertEqual(self.api("POST", "/api/references/generate", {"person":{"name":"澪"}})[0], 200)
                portrait_graph = run.call_args.args[1]
                self.assertEqual(portrait_graph["latent"]["inputs"]["width"], 1024)
                portrait_prompt = ("inkwork, " if lora else "") + "Travelers in sunlight."
                for graph, prompt in ((scene_graph, scene_prompt), (portrait_graph, portrait_prompt)):
                    self.assertEqual(graph["model"]["inputs"]["unet_name"], model)
                    self.assertEqual(graph["clip"]["inputs"]["clip_name"], options["anima_text_encoder"])
                    self.assertEqual(graph["vae"]["inputs"]["vae_name"], options["anima_vae"])
                    self.assertFalse(any(n["class_type"] == "LoadImage" for n in graph.values()))
                    self.assertEqual(graph["positive"]["inputs"]["text"], prompt)
                    self.assertEqual("lora" in graph, bool(lora))
                    if lora:
                        self.assertEqual(graph["lora"]["inputs"], {"model":["model",0], "clip":["clip",0], "lora_name":lora,
                                         "strength_model":0.7, "strength_clip":0.7})
                    self.assertEqual(graph["sample"]["inputs"]["model"], ["lora" if lora else "model", 0])
                    self.assertEqual(graph["positive"]["inputs"]["clip"], ["lora",1] if lora else ["clip",0])
            upload.assert_not_called()

    def test_regeneration_validates_png_before_replacing_and_prunes_only_obsolete_failures(self):
        with app.database() as db:
            db.preferences["image_engine"] = "anima"
        png = sample_png()
        with patch.object(engine, "draw", return_value=(png, "harbor")):
            for name in ("港", "空"):
                turns = self.wait(app.enqueue(self.room, {"kind": "request", "content": name})["id"])
        original, other = [m for m in turns if m["kind"] == "image"]
        original_file = app.DATA / original["meta"]["url"].lstrip("/")
        gallery = self.api("GET", "/api/gallery")[1]
        damaged = png[:-13] + bytes([png[-13] ^ 1]) + png[-12:]
        for bad, image in ((png[:40], original), (damaged, original), (png[:-1], other)):
            with patch.object(engine, "render_scene_image", return_value=(bad, "broken")):
                mid = app.enqueue(self.room, {"regenerate": image["id"]})["id"]
                failed = self.wait(mid, "failed")
            self.assertIn("PNG", failed[-1]["detail"])
            self.assertIn(original, failed)
            self.assertEqual(original_file.read_bytes(), png)
            self.assertFalse((app.DATA / "images" / (mid + ".png")).exists())
            self.assertEqual(self.api("GET", "/api/gallery")[1], gallery)
        with patch.object(engine, "render_scene_image", return_value=(png, "new")):
            turns = self.wait(app.enqueue(self.room, {"regenerate": original["id"]})["id"])
        self.assertEqual([m["id"] for m in turns if m["status"] == "failed"], [mid])
        self.assertEqual([m["meta"]["prompt"] for m in turns if m["kind"] == "image"], ["harbor", "new"])
        self.assertNotIn(original, turns)
        self.assertFalse(original_file.exists())

    def test_prompt_remake_preserves_original_history_scene_and_directions_across_regeneration(self):
        with app.database() as db:
            db.preferences["image_engine"] = "anima"
            app.insert_message(db, self.room, "user", "text", "赤いマフラーを巻く")
            scene = app.insert_message(db, self.room, "assistant", "text", "海辺に着いた。")
        path = "/api/rooms/" + self.room + "/image-prompt"
        with patch.object(engine, "draw", return_value=(sample_png(), "sea")):
            manual = self.wait(app.enqueue(self.room, {"kind": "request", "content": "海",
                                                       "directions": "水彩画で"})["id"])[-1]
            selected = self.wait(app.enqueue(self.room, {"kind": "request", "scene_message_ids": [scene],
                                                         "directions": "夕焼けに"})["id"])[-1]
        with app.database() as db:
            app.insert_message(db, self.room, "user", "text", "翌日、山へ出かけた。")
        with patch.object(engine, "render_scene_image", return_value=(sample_png(), "edited")):
            edited = self.wait(app.enqueue(self.room, {"regenerate": selected["id"], "prompt": "edited"})["id"])[-1]
        for image, directions in ((manual, "水彩画で"), (edited, "夕焼けに")):
            with patch.object(engine, "compose_image_prompt", return_value="new") as compose:
                code, result = self.api("POST", path, {"image": image["id"], "prompt": ""})
                self.assertEqual((code, result["prompt"]), (200, "new"))
                source, instruction = compose.call_args.args[2:]
                self.assertIn("赤いマフラー", source)
                self.assertIn("海辺に着いた", source)
                self.assertNotIn("翌日", source)
                self.assertEqual("描きたい場面として選ばれた会話" in source, image != manual)
                self.assertNotIn("追加の演出指定", source)
                self.assertEqual(instruction, directions)

    def test_regenerate_uses_saved_image_prompt_without_rewriting_it(self):
        path = "/api/rooms/" + self.room + "/messages"
        prompt = "Travelers in sunlight.\ninkwork"
        edited_prompt = "  Travelers at dusk.\nWatercolor.  "
        with app.database() as db:
            db.preferences.update(image_engine="anima", anima_lora_enabled=True,
                                  anima_lora="ink.safetensors", anima_trigger="inkwork")
            app.insert_message(db, self.room, "user", "text", "霧が出た。")
            original = app.insert_message(db, self.room, "user", "request", "港の二人", meta={"size": "wide"})
            image = app.insert_message(db, self.room, "assistant", "image", "港の二人",
                                       meta={"reply_to": original, "prompt": prompt, "image_engine": "anima",
                                             "url": "/images/" + original + ".png", "references": []})
            app.insert_message(db, self.room, "user", "text", "霧が晴れた。")
            fork_id = "a" * 32
            app.fork_room(db, self.room, fork_id)
        output = {"save": {"images": [{"filename": "anima.png", "subfolder": "", "type": "output"}]}}
        png = sample_png()
        original_file = app.DATA / "images" / (original + ".png")
        original_file.write_bytes(png)
        with patch.object(engine, "generate_text", return_value=edited_prompt) as rewrite, patch.object(engine, "run") as render:
            code, preview = self.api("POST", "/api/rooms/" + self.room + "/image-prompt",
                                     {"image": image, "prompt": "Watercolor draft"})
            self.assertEqual((code, preview["prompt"]), (200, edited_prompt))
            self.assertIn("Watercolor draft", rewrite.call_args.args[1][-1][1])
            self.assertIn("霧が出た", rewrite.call_args.args[1][-1][1])
            self.assertNotIn("霧が晴れた", rewrite.call_args.args[1][-1][1])
            render.assert_not_called()
        with patch.object(engine, "generate_text") as writer, \
                patch.object(engine, "run", side_effect=[engine.EngineError("offline"), output, output]) as run, \
                patch.object(engine, "request", return_value=png):
            status, job = self.api("POST", path, {"regenerate": image})
            self.assertEqual(status, 202)
            failed = self.wait(job["id"], "failed")
            self.assertIn(image, [turn["id"] for turn in failed])
            self.assertEqual(self.api("POST", path, {"retry": job["id"]})[0], 202)
            turns = self.wait(job["id"])
            self.assertNotIn(image, [turn["id"] for turn in turns])
            self.assertTrue(original_file.exists())
            replacement = turns[-1]["id"]
            self.assertEqual(turns[-1]["meta"]["prompt"], prompt)
            self.assertEqual(turns[-1]["meta"]["reply_to"], job["id"])
            self.assertEqual(self.api("POST", path, {"regenerate": replacement, "prompt": " "})[0], 400)
            status, edited_job = self.api("POST", path, {"regenerate": replacement, "prompt": edited_prompt})
            self.assertEqual(status, 202)
            turns = self.wait(edited_job["id"])
            self.assertEqual(turns[-1]["meta"]["prompt"], edited_prompt)
            self.assertEqual([turn["kind"] for turn in turns], ["text", "text", "request", "image"])
            self.assertFalse((app.DATA / "images" / (job["id"] + ".png")).exists())
            self.assertEqual(run.call_count, 3)
            for call, expected in zip(run.call_args_list, (prompt, prompt, edited_prompt)):
                graph = call.args[1]
                self.assertEqual(graph["positive"]["inputs"]["text"], expected)
                self.assertEqual(graph["latent"]["inputs"]["width"], 1216)
            writer.assert_not_called()

    def test_scene_reference_person_controls_minimax_uploads_and_survives_retry(self):
        kai, yui = self.profiles["companions"]
        profile = {**self.profiles, "reference":"a"*64, "companions":[{**kai, "reference":"b"*64}, yui],
                   "protagonist":{"name":"透", "reference":"c"*64}}
        with app.database() as db:
            rid = self.room = app.create_room(db, profile, "stars")
            def scene(role, **meta):
                return app.insert_message(db, rid, role, "text", "橋で雨宿り", meta=meta)
            actor = scene("assistant", speaker_id=kai["id"])
            named = scene("assistant", speaker=kai["name"])
            addressed = scene("user", target=kai["id"])
            narrator = scene("assistant", narrator=True)
            player = scene("assistant", protagonist=True)
            missing = scene("user", target=yui["id"])
            removed = scene("assistant", speaker_id="f"*32)
        base = {"kind":"request", "content":"夕暮れの人物"}
        all_refs = engine.image_refs(profile)
        png = sample_png()
        with patch.object(engine, "generate_text", return_value="A portrait in the rain.") as writer, \
                patch.object(engine, "upload_ref", return_value="subject.png") as upload, \
                patch.object(engine, "render_image", side_effect=lambda conf, prompt, *args, **kw: (png, prompt)):
            for options, expected in [
                    ({"scene_message_ids":[actor]}, [all_refs[1]]),
                    ({"scene_message_ids":[named, addressed, narrator]}, [all_refs[1]]),
                    ({"scene_message_ids":[player]}, [all_refs[2]]),
                    ({"scene_message_ids":[player, actor]}, all_refs),
                    ({"scene_message_ids":[actor], "target":"lead"}, [all_refs[1]]),
                    ({"scene_message_ids":[narrator], "target":kai["id"]}, [all_refs[1]]),
                    ({"scene_message_ids":[actor], "reference_person_id":"lead"}, [all_refs[0]]),
                    ({"scene_message_ids":[actor], "reference_person_id":"all"}, all_refs),
                    ({}, all_refs)]:
                with self.subTest(options=options):
                    upload.reset_mock()
                    result = self.wait(app.enqueue(rid, {**base, **options})["id"])[-1]
                    self.assertEqual([tuple(ref) for ref in result["meta"]["references"]], expected)
                    self.assertEqual([call.args[1] for call in upload.call_args_list], [ident for _, ident in expected])
                    source = writer.call_args.args[1][1][1]
                    manifest = "\n".join(f"<Picture {i}> = {name}" for i, (name, _) in enumerate(expected, 1))
                    self.assertIn("参照画像と人物の対応：\n" + manifest + "\n\n", source)
            for options in ({"scene_message_ids":[missing]}, {"scene_message_ids":[removed]},
                            {"reference_person_id":"unknown"}, {"reference_person_id":[]},
                            {"reference_person_id":yui["id"]}):
                with self.subTest(invalid=options):
                    upload.reset_mock()
                    status, _ = self.api("POST", "/api/rooms/" + rid + "/messages", {**base, **options})
                    self.assertEqual(status, 400)
                    upload.assert_not_called()
            with patch.object(engine, "render_image", side_effect=engine.EngineError("offline")):
                mid = app.enqueue(rid, {**base, "scene_message_ids":[actor]})["id"]
                self.wait(mid, "failed")
            with app.database() as db:
                db.rooms[rid]["profile"]["companions"][0]["reference"] = "d"*64
                db.preferences["image_engine"] = "anima"
            upload.reset_mock()
            result = self.wait(app.enqueue(rid, {"retry":mid, "reference_person_id":"lead"})["id"])[-1]["meta"]
            self.assertEqual(result["image_engine"], "minimax")
            self.assertEqual([tuple(ref) for ref in result["references"]], [all_refs[1]])
            self.assertEqual(upload.call_args.args[1], "b"*64)

    def test_solo_scene_defaults_to_lead_but_preserves_multiple_selected_people(self):
        solo = {**self.profiles, "companions":[], "reference":"a"*64, "protagonist":{"name":"透", "reference":"b"*64}}
        lead, player = engine.image_refs(solo)
        with app.database(write=False) as db:
            resolve = lambda rows, body: app.scene_references(db, solo, rows, body, "minimax")
            self.assertEqual(resolve([], {}), [lead])
            self.assertEqual(resolve([{"role":"assistant","meta":{"narrator":True}}], {}), [lead])
            self.assertEqual(resolve([], {"reference_person_id":"all"}), [lead, player])
            self.assertEqual(resolve([{"role":"assistant", "meta":{"speaker_id":"lead"}},
                                      {"role":"assistant", "meta":{"protagonist":True}}], {}), [lead, player])

    def test_chat_model_composes_selected_and_manual_image_prompts(self):
        profile = {**self.profiles, "reference": "a" * 64}
        with app.database() as db:
            self.room = app.create_room(db, profile, "stars")
            app.insert_message(db, self.room, "assistant", "text", "*澪は紺のコートに着替えた。*")
            for i in range(12):
                app.insert_message(db, self.room, "user", "text", f"波が{i + 1}回寄せた。")
            dawn = app.insert_message(db, self.room, "user", "text", "港は夜明けだ。")
            app.insert_message(db, self.room, "assistant", "text", "*ユイがランタンを澪に渡した。*")
            scene = app.insert_message(db, self.room, "assistant", "text", "見て。 *澪がランタンを掲げる。*",
                                       meta={"speaker": "澪"})
            app.insert_message(db, self.room, "assistant", "text", "その後、列車が到着した。", meta={"speaker": "ユイ"})
            other_room = app.create_room(db, profile, "stars")
            foreign = app.insert_message(db, other_room, "user", "text", "他の部屋")
            before = app.entries(db, self.room)
        with self.assertRaises(app.Problem):
            app.enqueue(self.room, {"kind": "request", "scene_message_ids": [foreign]})
        with app.database() as db:
            self.assertEqual(app.entries(db, self.room), before)

        conf = settings.defaults()
        prompt = "Show <Picture 1> lifting a lantern in the light of dawn."
        image = {"filename": "test.png", "subfolder": "", "type": "output"}
        calls = []
        def service(base, path, body=None, **kwargs):
            calls.append((base, path, body))
            if path == "/chat/completions":
                answer = prompt
                if body["messages"][0]["content"].endswith(engine.IMAGE_DIRECTIONS_RULE):
                    answer = json.dumps({"prompt":prompt}) + "\n" + body["messages"][1]["content"]
                return {"choices": [{"message": {"content": answer}}]}
            if path == "/prompt":
                return {"prompt_id": "test"}
            if path == "/history/test":
                return {"test": {"outputs": {"9": {"images": [image]}}}}
            if path.startswith("/view?"):
                return sample_png()
            self.fail(path)
        with patch.object(engine, "request", side_effect=service), patch.object(engine, "upload_ref", return_value="ref.png"):
            cases = [([scene], "", ""), ([scene, dawn], "手元を大きく", ""), ([scene], "", "木版画風"),
                     ([], "人物の後ろ姿を描く", "逆光のシルエット"), ([], "舟を見送る", "")]
            for selection, description, directions in cases:
                with self.subTest(selection=selection, description=description, directions=directions):
                    calls.clear()
                    request = {"kind": "request", "content": description, "scene_message_ids": selection, "directions": directions}
                    result = self.wait(app.enqueue(self.room, request)["id"])[-1]
                    base, path, body = calls[0]
                    self.assertEqual((base, path), (conf["chat_url"], "/chat/completions"))
                    self.assertNotIn("max_tokens", body)
                    system, source = [m["content"] for m in body["messages"]]
                    self.assertIn(conf["image_system"], system)
                    self.assertIn(engine.SCENE_RULE, system)
                    chronology = ["紺のコートに着替えた", "港は夜明けだ", "ランタンを澪に渡した", "澪がランタンを掲げる"]
                    positions = [source.index(event) for event in chronology]
                    self.assertEqual(positions, sorted(positions))
                    self.assertIn("<Picture 1> = " + profile["name"], source)
                    self.assertIn("澪がランタンを掲げる。 [/地の文]", source)
                    if selection:
                        excerpt = source.split("描きたい場面として選ばれた会話：\n", 1)[1]
                        self.assertTrue(excerpt.startswith("ユーザー：港は夜明けだ。\n澪：見て。" if dawn in selection else "澪：見て。"))
                        self.assertNotIn("列車", source)
                    else:
                        self.assertIn("列車", source)
                    if description:
                        self.assertIn(description, source)
                    self.assertEqual("この画像への追加指示：" in source, bool(directions))
                    if directions:
                        self.assertIn("この画像への追加指示：\n" + directions, source)
                    base, path, body = calls[1]
                    self.assertEqual((base, path), (conf["image_url"], "/prompt"))
                    graph = body["prompt"]
                    self.assertEqual(graph["32"]["inputs"]["prompt"], result["meta"]["prompt"])
                    self.assertIn(prompt, result["meta"]["prompt"])
                    self.assertEqual(result["meta"]["prompt"].startswith(prompt), bool(directions))
                    self.assertNotIn("この画像への追加指示", result["meta"]["prompt"])
                    self.assertEqual(graph["ref_1"]["inputs"]["image"], "ref.png")

    def test_image_of_finished_group_reply_includes_pending_user_turn(self):
        with app.database() as db:
            db.preferences["image_engine"] = "anima"
            earlier = app.insert_message(db, self.room, "assistant", "text", "「駅に着いた」", meta={"speaker":"澪"})
            app.insert_message(db, self.room, "user", "text", "未回答の発言", "failed")
            user = app.insert_message(db, self.room, "user", "text", "青い傘を差し出す", "pending")
            first = app.insert_message(db, self.room, "assistant", "text", "「ありがとう」",
                                       meta={"speaker":"澪", "reply_to":user})
            app.insert_message(db, self.room, "assistant", "text", "これから書く台詞", "streaming",
                               meta={"speaker":"カイ", "reply_to":user})
        with patch.object(engine, "draw", return_value=(sample_png(), "station")) as draw:
            for source in (earlier, first):
                self.wait(app.enqueue(self.room, {"kind":"request", "scene_message_ids":[source]})["id"])
        old_history, current_history = [call.args[2] for call in draw.call_args_list]
        self.assertEqual(old_history, [("assistant", "澪：「駅に着いた」")])
        self.assertEqual(current_history, old_history + [("user", "青い傘を差し出す"), ("assistant", "澪：「ありがとう」")])

    def test_image_and_chat_can_finish_and_rewind_independently(self):
        with app.database() as db:
            self.room = app.create_room(db, {**self.profiles, "companions": [], "reference": "a"*64}, "stars")
            scene = app.insert_message(db, self.room, "assistant", "text", "灯台の灯がともった。")
        path = "/api/rooms/" + self.room
        drawing, release_image = threading.Event(), threading.Event()
        replying, release_reply = threading.Event(), threading.Event()

        def draw(*args, **kwargs):
            drawing.set()
            self.assertTrue(release_image.wait(5))
            self.assertIn("灯台", kwargs["scene"][0][1])
            return sample_png(), "Lighthouse"

        def reply(*args, **kwargs):
            replying.set()
            self.assertTrue(release_reply.wait(5))
            return "見えたよ。"

        with patch.object(engine, "draw", side_effect=draw), patch.object(engine, "reply", side_effect=reply):
            try:
                image = app.enqueue(self.room, {"kind": "request", "scene_message_ids": [scene]})["id"]
                self.assertTrue(drawing.wait(2))
                with patch.object(engine, "reply", return_value="港が見えてきた。"):
                    continuation = app.enqueue(self.room, {"kind":"text", "content":""})["id"]
                    turns = self.wait(continuation)
                self.assertEqual(next(m["status"] for m in turns if m["id"] == image), "pending")
                self.assertEqual(self.api("POST", path + "/undo", {"message": continuation})[0], 200)
                chat = app.enqueue(self.room, {"kind": "text", "content": "見えた？"})["id"]
                self.assertTrue(replying.wait(2))
                self.assertEqual(self.api("POST", path + "/messages", {"kind":"text", "content":"もう一回"})[0], 409)
                with patch.object(engine, "suggestions", return_value=["案"]*3):
                    self.assertEqual(self.api("POST", path + "/suggestions", {})[0], 200)
                second = app.enqueue(self.room, {"kind": "request", "scene_message_ids": [scene]})["id"]
                self.assertEqual(self.api("POST", path + "/cancel", {"message": second})[0], 200)
                release_image.set()
                turns = self.wait(image)
                self.assertEqual(next(m["status"] for m in turns if m["id"] == chat), "pending")
                picture, = [m for m in turns if m["kind"] == "image"]
                self.assertEqual(picture["meta"]["reply_to"], image)
                self.assertEqual(self.api("POST", path + "/cancel", {"message": chat})[0], 200)
            finally:
                release_image.set()
                release_reply.set()
            chat = app.enqueue(self.room, {"kind": "text", "content": "出発しよう"})["id"]
            self.wait(chat)
            self.assertEqual(self.api("POST", path + "/undo", {"message": image})[0], 200)
            remaining = self.api("GET", path)[1]["messages"]
            self.assertEqual([m["kind"] for m in remaining], ["text", "text", "text"])
            self.assertEqual(remaining[-1]["meta"]["reply_to"], chat)
            self.assertFalse((app.DATA / picture["meta"]["url"].lstrip("/")).exists())

    def test_image_retry_after_rewinding_its_source_uses_original_scene(self):
        with app.database() as db:
            self.room = app.create_room(db, {**self.profiles, "companions": [], "reference": "a"*64}, "stars")
            app.insert_message(db, self.room, "assistant", "text", "夕方の駅")
            source = app.insert_message(db, self.room, "user", "text", "駅の時計を見る。")
        path = "/api/rooms/" + self.room
        with patch.object(engine, "draw", side_effect=[engine.EngineError("offline"), (sample_png(), "clock")]) as draw:
            image = app.enqueue(self.room, {"kind": "request", "scene_message_ids": [source]})["id"]
            self.wait(image, "failed")
            self.assertEqual(self.api("POST", path + "/undo", {"message": source})[0], 200)
            with patch.object(engine, "reply", return_value="こんにちは"):
                self.wait(app.enqueue(self.room, {"kind": "text", "content":"翌日の会話"})["id"])
            self.wait(app.enqueue(self.room, {"retry": image})["id"])
        first, second = draw.call_args_list
        self.assertEqual(first.args[2], second.args[2])
        self.assertEqual(first.kwargs["scene"], second.kwargs["scene"])
        self.assertEqual(second.kwargs["scene"], [("user", "駅の時計を見る。")])
        self.assertNotIn("翌日", str(second.args[2]))

    def test_failed_scene_reuses_only_its_own_directions(self):
        with app.database() as db:
            self.room = app.create_room(db, {**self.profiles, "reference": "a" * 64}, "stars")
        path = "/api/rooms/" + self.room + "/messages"
        base = {"kind": "request", "content": "港の夕暮れ"}
        self.assertEqual(self.api("POST", path, {**base, "directions": "字" * 4001})[0], 400)
        success = (sample_png(), "A harbor at dusk.")
        with patch.object(engine, "draw", side_effect=[engine.EngineError("未接続"), success, success]) as draw:
            first = app.enqueue(self.room, {**base, "directions": " 水彩画風 "})
            self.wait(first["id"], "failed")
            self.wait(app.enqueue(self.room, {"retry": first["id"]})["id"])
            history = self.wait(app.enqueue(self.room, base)["id"])
            self.assertEqual([c.kwargs["directions"] for c in draw.call_args_list], ["水彩画風", "水彩画風", ""])
            self.assertNotIn("水彩画風", json.dumps(history, ensure_ascii=False))

    def test_image_compiler_failure_stops_before_comfy(self):
        with patch.object(engine, "request", side_effect=engine.EngineError("モデル未接続")) as model, \
                patch.object(engine, "upload_ref") as upload, patch.object(engine, "run") as submit:
            with self.assertRaisesRegex(engine.EngineError, "画像プロンプト.*モデル未接続"):
                engine.draw(settings.defaults(), {**self.profiles, "reference": "a" * 64}, [], "星空", "square")
        model.assert_called_once()
        upload.assert_not_called()
        submit.assert_not_called()

    def test_image_prompt_output_budget_on_each_backend_including_rewrite(self):
        source, prompt = "夕方の港", "A quiet harbor at sunset."
        directions = "夕暮れを描く"
        draft = json.dumps({"prompt": "A quiet harbor at sunset instead of a busy port."})
        texts = [prompt, draft, json.dumps({"prompt": prompt})]
        for provider in ("abyss", "compatible", "ollama", "comfy"):
            with self.subTest(provider=provider):
                conf = {**settings.defaults(), "provider": provider, "model": "writer"}
                if provider == "comfy":
                    node_info = {"input": {"required": {"max_length": ["INT", {"max": 98765}]}}}
                    responses = [{"TextGenerateV2": node_info}] * len(texts)
                elif provider == "ollama":
                    responses = [{"message": {"content": text}, "done": True, "done_reason": "stop"} for text in texts]
                else:
                    responses = [{"choices": [{"message": {"content": text}, "finish_reason": "stop"}]} for text in texts]
                with patch.object(engine, "request", side_effect=responses) as request, \
                        patch.object(engine, "run", side_effect=[{"3": {"text": [text]}} for text in texts]) as run:
                    self.assertEqual(engine.compose_image_prompt(conf, "Write in English.", source, ""), prompt)
                    self.assertEqual(engine.compose_image_prompt(conf, "Write in English.", source, directions), prompt)
                self.assertEqual(request.call_count, 3)
                if provider == "comfy":
                    self.assertTrue(all(call.args[1] == "/object_info/TextGenerateV2" for call in request.call_args_list))
                    self.assertEqual([call.args[1]["2"]["inputs"]["max_length"] for call in run.call_args_list], [98765] * 3)
                else:
                    for call in request.call_args_list:
                        body = call.args[2]
                        self.assertNotIn("max_tokens", body)
                        self.assertNotIn("max_completion_tokens", body)
                        self.assertNotIn("num_predict", body.get("options", {}))

    def test_image_prompt_retries_empty_final_content_without_reusing_reasoning(self):
        prompt, thinking = "A watercolor harbor at sunset.", "private analysis, not a finished prompt"
        empty = {"choices": [{"message": {"content": None, "reasoning_content": thinking}, "finish_reason": "length"}]}
        for directions in ("", "水彩で描いて"):
            with self.subTest(directions=directions):
                content = json.dumps({"prompt": prompt}) if directions else prompt
                success = {"choices": [{"message": {"content": content, "reasoning_content": thinking}, "finish_reason": "stop"}]}
                with patch.object(engine, "request", side_effect=[empty, success]) as request:
                    result = engine.compose_image_prompt(settings.defaults(), "Write in English.", "夕方の港", directions)
                self.assertEqual(result, prompt)
                self.assertEqual(request.call_count, 2)
                retry = request.call_args.args[2]
                self.assertNotIn("max_tokens", retry)
                self.assertIn("夕方の港", str(retry["messages"]))
                if directions:
                    self.assertIn(directions, str(retry["messages"]))
                self.assertNotIn(thinking, str(retry))

    def test_image_prompt_explains_repeated_empty_content_before_rendering(self):
        conf = {**settings.defaults(), "image_engine": "anima"}
        details = []
        for finish, thinking, expected in (("length", "nonpublic thought", "上限|トークン"),
                                           ("stop", "nonpublic thought", "思考|推論"),
                                           ("stop", "", "空|本文|返答|テキスト")):
            with self.subTest(finish=finish, thinking=bool(thinking)):
                response = {"choices": [{"message": {"content": " ", "reasoning_content": thinking}, "finish_reason": finish}]}
                with patch.object(engine, "request", return_value=response) as request, patch.object(engine, "render_image") as render:
                    with self.assertRaisesRegex(engine.EngineError, expected) as caught:
                        engine.draw(conf, self.profiles, [], "夕方の港", "square")
                self.assertEqual(request.call_count, 2)
                render.assert_not_called()
                details.append(str(caught.exception))
                self.assertNotIn("nonpublic thought", details[-1])
        self.assertEqual(len(set(details)), 3)

    def test_image_prompt_reads_visible_text_blocks(self):
        blocks = [{"type": "text", "text": "A quiet harbor "}, {"type": "text", "text": "at sunset."}]
        message = {"role": "assistant", "content": blocks, "reasoning_content": "private analysis"}
        with patch.object(engine, "request", return_value={"choices": [{"message": message, "finish_reason": "stop"}]}) as request:
            result = engine.compose_image_prompt(settings.defaults(), "Write in English.", "夕方の港", "")
        self.assertEqual(" ".join(result.split()), "A quiet harbor at sunset.")
        request.assert_called_once()

    def test_image_prompt_does_not_retry_missing_choices_refusals_or_tool_calls(self):
        for label, response in (
            ("choices", {"choices": []}),
            ("filter", {"choices": [{"message": {"content": None}, "finish_reason": "content_filter"}]}),
            ("refusal", {"choices": [{"message": {"content": None, "refusal": "Refused"}, "finish_reason": "stop"}]}),
            ("tools", {"choices": [{"message": {"content": None, "tool_calls": [{"type": "function"}]}, "finish_reason": "tool_calls"}]}),
        ):
            with self.subTest(label=label), patch.object(engine, "request", return_value=response) as request:
                with self.assertRaises(engine.EngineError):
                    engine.compose_image_prompt(settings.defaults(), "Write in English.", "夕方の港", "")
                request.assert_called_once()

    def test_image_directions_retry_preserves_request_and_discards_echo(self):
        source = "場面の説明：昼の港"
        directions = "夜の森で描いて"
        answer = '{"prompt":"A forest at night."}\n場面の説明：昼の港'
        with patch.object(engine, "generate_text", side_effect=["{}", answer]) as model:
            prompt = engine.compose_image_prompt(settings.defaults(), "Write in English.", source, directions)
        self.assertEqual(prompt, "A forest at night.")
        self.assertEqual(model.call_count, 2)
        self.assertIn(directions, model.call_args.args[1][-1][1])
        draft = '{"prompt":"In a forest at night instead of the sunny harbor."}'
        with patch.object(engine, "generate_text", side_effect=[draft, answer]) as model:
            self.assertEqual(engine.compose_image_prompt(settings.defaults(), "", source, directions), prompt)
            revision = json.loads(model.call_args.args[1][-1][1])
            self.assertEqual(revision, {"directions":directions, "draft":json.loads(draft)["prompt"]})
        with patch.object(engine, "generate_text", return_value="{}"), patch.object(engine, "render_image") as render:
            with self.assertRaisesRegex(engine.EngineError, "追加指示"):
                engine.draw_portrait(settings.defaults(), {}, "", directions)
        render.assert_not_called()

    @unittest.skipUnless(os.getenv("LUNARIA_ABYSS_TEST_URL"), "requires an Abyss test server")
    def test_abyss_server(self):
        import json
        with app.database() as db:
            conf = settings.update(settings.defaults(), {"chat_url":os.environ["LUNARIA_ABYSS_TEST_URL"]})
            db.preferences = conf
        self.assertTrue(engine.model_names(conf))
        turns = self.wait(app.enqueue(self.room, {"kind":"text","content":"おはよう。","target":"all"})["id"])
        self.assertCountEqual([m["meta"]["speaker"] for m in turns[1:]], ["星乃 澪","カイ","ユイ"])
        self.assertTrue(all(m["content"] for m in turns))


if __name__ == "__main__":
    unittest.main()
