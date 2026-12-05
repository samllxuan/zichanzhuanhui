import unittest

from scripts import repaint_artwork as art, repaint_costume as costume, repaint_pending
from scripts.repaint_cleanup import read_record
from scripts.repaint_delivery import write_record
from test_repaint_pending import PendingStudio

import test_repaint_artwork as studio


class AutomaticCostumeTests(unittest.TestCase):
    def setUp(self):
        self.c = studio.ArtworkTests()
        self.c.setUp()
        self.addCleanup(self.c.doCleanups)

    def groups(self, description, other="普通路人"):
        c = self.c
        for asset in "AB":
            c.q.items[asset].update(description=description)
        c.q.items["C"].update(description=other)
        return c.prepare()

    def review(self, group, outfit, original="普通上衣", **extra):
        data = dict(self.c.costume(group), originalOutfit=original, outfit=outfit, constraints="遵循本场叙事")
        del data["designedCategory"]
        return dict(data, **extra)

    def prompt(self, group, review):
        return art.artwork_prompt(self.c.q, "p", group["inputId"], "棚拍", costume_review=review, structured=True)

    def test_ordinary_plan_blocks_wrong_garment_and_pins_per_look(self):
        c = self.c
        c.cast["assetPersonIds"]["C"] = "one"
        write_record(c.folder / "faces/cast.json", c.cast)
        a, b = self.groups("她身穿粉色晚礼裙来到宴会。", "通勤，身穿阔腿裤。")
        self.assertNotIn("costumeRequirement", c.plan["groups"][0])
        self.assertEqual((a["costumeAssessment"]["category"], b["costumeAssessment"]["category"]), ("dress", "trousers"))
        self.assertEqual(set(a["costumeAssessment"]["mustKeep"]), {"正式场合"})
        with self.assertRaisesRegex(ValueError, "品类"):
            self.prompt(a, self.review(a, "直筒西裤"))
        self.assertFalse((c.folder / "prompts" / a["inputId"] / "current-generation.json").exists())
        for group, outfit in ((a, "玫粉色单肩礼裙"), (b, "通勤阔腿裤")):
            g = self.prompt(group, self.review(group, outfit))
            _, record = art.generation_record(c.folder, group["inputId"], g["generationId"], current=True)
            self.assertEqual(record["castingSelection"]["personId"], "one")
            self.assertEqual(record["costumeRequirement"]["category"], group["costumeAssessment"]["category"])
        refreshed = art.group_inputs(c.q, "p")["items"]
        self.assertEqual(refreshed[0]["confirmedCostume"]["category"], "dress")
        self.assertEqual(refreshed[1]["confirmedCostume"]["category"], "trousers")

    def test_formal_pants_without_a_plan_rule_and_wrong_visual_rejected(self):
        c = self.c
        a, _ = self.groups("正式出席，裙装或裤装均可。")
        self.assertEqual(a["costumeAssessment"]["category"], "free")
        review = self.review(a, "剪裁利落的黑色西裤", original="连续裙摆", visibleDifference="原帧裙身连续，当前为分体穿搭")
        g = self.prompt(a, review)
        _, record = art.generation_record(c.folder, a["inputId"], g["generationId"], current=True)
        self.assertEqual(record["costumeReview"]["designedCategory"], "trousers")
        v = {"category": "trousers", "front": "两个独立裤脚", "side": "一侧西裤外缝", "back": "后裤腿中线",
             "retained": {"正式场合": "笔挺熨线搭配正式皮鞋"}, "axis": "叠穿", "observedShape": "内外两层",
             "difference": "前襟敞开露出衬衫"}
        def check():
            costume.check_visible(record["costumeRequirement"], {"costumeVisual": v, "costumeObservation": "宴会正装"},
                                  record["costumeReview"], False)
        check()
        v["back"] = "后背改成连衣裙，裙摆连贯"
        with self.assertRaisesRegex(ValueError, "品类"):
            check()

    def test_conflict_requires_source_resolution_and_pinned_rule_survives_restart(self):
        c = self.c
        c.q.items["A"].update(name="女宾礼裙")
        c.q.items["B"].update(name="阔腿裤女宾")
        a, _ = self.groups("镜头错位")
        r = self.review(a, "单肩礼裙")
        with self.assertRaisesRegex(ValueError, "同装镜头"):
            self.prompt(a, r)
        correction = {"category": "dress", "purpose": "晚宴", "editable": "肩部", "mustKeep": [],
                      "memberEvidence": {"A": "主镜连续裙摆", "B": "邻镜转身确认，裤装为身后另一个人"},
                      "resolution": "核对同一人物前后两个镜头，第二项默认抽帧标错目标。"}
        g = self.prompt(a, dict(r, sourceAssessment=correction))
        self.assertTrue(g["generationId"])
        self.assertTrue(self.prompt(a, r)["generationId"])
        with self.assertRaisesRegex(ValueError, "已核定"):
            self.prompt(a, dict(r, sourceAssessment=dict(correction, category="free")))

    def test_keep_and_layer_constraint(self):
        a, _ = self.groups("工作人员身穿白大褂，在走廊巡视。")
        assessment = a["costumeAssessment"]
        self.assertEqual(assessment["requiredPieces"], {"outer": "白大褂"})
        with self.assertRaisesRegex(ValueError, "外搭"):
            self.prompt(a, self.review(a, "上衣配长裤"))
        self.assertTrue(self.prompt(a, self.review(a, "白大褂内穿衬衫，搭配长裤"))["generationId"])
        free = costume.assess_members([{"assetId": "s", "name": "普通通勤者"}])
        req = costume.resolve_assessment(free, {"source": "frame", "originalOutfit": "毛衣搭配西裤"},
                                         {"costumeLocalization": "keep"})
        self.assertEqual(req["category"], "trousers")
        self.assertEqual(req["requiredPieces"], {"upper": "毛衣"})

    def test_context_alone_and_other_peoples_clothes_do_not_lock_category(self):
        samples = ("她必须正式出席。", "She attends a formal dress code event.",
                   "她看着身穿礼裙的同伴。", "他身旁另一位女宾穿着黑色礼裙。",
                   "她替母亲挑选礼裙。", "她身穿礼裙，剧情只要求正式得体。")
        for desc in samples:
            with self.subTest(desc=desc):
                req = costume.assess_members([{"assetId": "s", "name": "宾客", "description": desc}])
                self.assertEqual(req["category"], "free")
        req = costume.assess_members([{"assetId": "s", "name": "宾客"}])
        visual = {"source": "frame", "originalOutfit": "连续裙摆", "constraints": "同装连续，本场必须穿礼裙"}
        self.assertEqual(costume.resolve_assessment(req, visual, {})["category"], "dress")
        gown = costume.assess_members([{"assetId": "s", "name": "礼裙宾客"}])
        self.assertEqual(costume.resolve_assessment(gown, dict(visual, constraints="剧情要求裙装"), {})["category"], "dress")

    def test_garment_attribution_is_independent_of_color(self):
        for color in ("粉色", "蓝色", "雾玫瑰色", ""):
            for separator in ("。", "，"):
                desc = f"{color}露肩晚礼裙{separator}她身旁另一位女宾穿着西裤。"
                with self.subTest(desc=desc):
                    result = costume.assess_members([{"assetId": "s", "name": "来宾", "description": desc}], story_colors=True)
                    self.assertEqual((result["category"], result["needsReview"]), ("dress", []))
        for desc in ("旁边的客人正在入场。蓝色露肩晚礼裙。", "旁边的客人正在入场。粉色露肩晚礼裙。",
                     "蓝色露肩礼裙挂在橱窗里。"):
            result = costume.assess_members([{"assetId": "s", "name": "来宾", "description": desc}], story_colors=True)
            self.assertEqual((result["category"], result["needsReview"]), ("free", ["s"]))
        desc = "蓝色露肩晚礼裙。旁边的客人正式出席，裙裤均可。"
        self.assertEqual(costume.assess_members([{"assetId": "s", "description": desc}])["category"], "dress")

    def test_broad_skirt_requirement_accepts_a_dress_or_separate_skirt(self):
        for garment, details in (("dress", "斜裁连衣裙"), ("skirt", "衬衫配高腰半身裙"), ("skirted", "斜裁连衣裙")):
            with self.subTest(garment=garment):
                costume.match_category("skirted", garment, details)
        with self.assertRaises(costume.CostumeMismatch):
            costume.match_category("dress", "skirt", "衬衫配半身裙")
        with self.assertRaises(costume.CostumeMismatch):
            costume.match_category("skirted", "trousers", "阔腿裤")

    def test_project_can_adjudicate_an_unlisted_story_costume(self):
        a, _ = self.groups("主人公身穿典礼法衣。")
        self.assertTrue(a["costumeAssessment"]["needsReview"])
        decision = {"category": "典礼法衣", "purpose": "主持典礼", "editable": "袖型和纹饰", "mustKeep": [],
                    "memberEvidence": {"A": "典礼主镜可见披肩", "B": "同场侧面印证"},
                    "resolution": "两镜仪轨相同，按典礼服装裁定。"}
        r = self.review(a, "交叠长袖典礼法衣", designedCategory="典礼法衣", sourceAssessment=decision)
        self.assertTrue(self.prompt(a, r)["generationId"])
        with self.assertRaisesRegex(ValueError, "自定义服饰品类"):
            self.prompt(a, dict(r, outfit="短袖衬衣配便鞋"))

    def test_required_piece_must_actually_be_worn(self):
        rule = {"requiredPieces": {"outer": "白大褂"}}
        costume.check_pieces(rule, "身穿白大褂，配长裤", None)
        with self.assertRaises(costume.CostumeMismatch):
            costume.check_pieces(rule, "脱掉白大褂，换上夹克", {"outer": "白大褂"})

    def test_legacy_prep_and_production_gates(self):
        c = self.c
        for env in ("prod", "test"):
            with self.subTest(env=env):
                c.plan["environment"] = c.q.environment = env
                if env == "test":
                    write_record(c.folder.parent / "intake-scope.json", {
                        "projectId": "p", "environment": "test", "preparationId": "prior",
                        "assetIds": list("ABC"), "afterRunId": None, "artworkVersion": 2})
                group = c.prepare()[0]
                self.assertNotIn("costumeAssessment", group)

    def test_new_web_order_pins_mode_in_journal_and_replacement(self):
        q = PendingStudio(self.c.q.runs_dir / "web", 2)
        row = {"assetIds": list(q.items)}
        result = repaint_pending.regroup(q, "p", {"projectId": "p", "environment": "test",
                                         "runId": "r", "groups": [row]}, True)
        self.assertNotEqual(result["dispatch"]["runId"], "r")
        self.assertIs(read_record(art.artwork_folder(q, "p").parent / "pending-links.json")["automaticCostume"], True)
        self.assertIn("costumeAssessment", art.group_inputs(q, "p")["items"][0])

    def test_nonhumans_props_and_environments_skip_the_new_rule(self):
        c = self.c
        for asset in "AB":
            c.q.items[asset].update(type="prop")
        c.q.items["C"]["character"]["form"] = "animal"
        for group in c.prepare():
            self.assertNotIn("costumeAssessment", group)
