import hashlib
import unittest
from pathlib import Path

from scripts import repaint_artwork as art, repaint_costume as wardrobe
from scripts.repaint_delivery import write_record
import test_repaint_artwork as fixture


def rule(ids, category):
    return {"category": category, "purpose": "本场穿搭", "mustKeep": ["正式感"],
            "editable": "肩部和廓形", "memberEvidence": {a: "按本成员文字并核对同装镜头" for a in ids}}


class CostumeCategoryTests(unittest.TestCase):
    def setUp(self):
        self.case = fixture.ArtworkTests()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        # Two costumes share one established portrait.
        self.case.cast["assetPersonIds"]["C"] = "one"
        write_record(self.case.folder / "faces/cast.json", self.case.cast)
        for group, category in zip(self.case.plan["groups"], ("dress", "trousers")):
            group["costumeRequirement"] = rule(group["assetIds"], category)
        self.dress, self.trousers = self.case.prepare()

    def precheck(self, group, category, outfit):
        return dict(self.case.costume(group), designedCategory=category, outfit=outfit,
                    originalOutfit="双肩短袖", axis="肩部", before="双肩覆盖", after="单肩搭落",
                    visibleDifference="单肩斜线露出一侧锁骨")

    def prompt(self, group, review, design="棚拍，空手，端庄"):
        c = self.case
        return art.artwork_prompt(c.q, "p", group["inputId"], design, costume_review=review, structured=True)

    def test_wrong_and_mixed_design_cannot_issue_a_generation(self):
        folder = self.case.folder / "prompts" / self.dress["inputId"]
        for outfit in ("上衣配阔腿裤", "裙摆和两条独立的裤腿"):
            with self.subTest(outfit=outfit), self.assertRaisesRegex(ValueError, "品类"):
                self.prompt(self.dress, self.precheck(self.dress, "dress", outfit))
        self.assertFalse((folder / "current-generation.json").exists())

    def test_history_excluded_and_final_composed_instructions_checked(self):
        pre = self.precheck(self.dress, "dress", "单肩晚礼裙")
        good = self.prompt(self.dress, pre, "旧稿误画了裤子。保持同脸。")
        self.assertNotIn("旧稿", good["prompt"])
        self.assertEqual(good["prompt"].count(pre["outfit"]), 1)
        with self.assertRaisesRegex(ValueError, "品类"):
            self.prompt(self.dress, dict(pre, constraints="当前应清楚展现裤腿"))
        with self.assertRaises(ValueError):
            self.prompt(self.dress, pre, "旧稿误画了裤子，这次请改成阔腿裤。")

    def test_same_person_different_outfits_share_reference(self):
        for group, cat, outfit in ((self.dress, "dress", "正式晚礼裙"),
                                   (self.trousers, "trousers", "通勤阔腿裤")):
            result = self.prompt(group, self.precheck(group, cat, outfit))
            _, record = art.generation_record(self.case.folder, group["inputId"], result["generationId"], current=True)
            self.assertEqual(record["costumeRequirement"]["category"], cat)
            self.assertEqual(Path(record["faceReference"]).name, "one.png")

    def test_wrong_pixels_review_then_resume_cannot_relabel_rejected_png(self):
        c, group = self.case, self.dress
        key = group["inputId"]
        pre = self.precheck(group, "dress", "新款单肩礼裙")
        generation = self.prompt(group, pre)["generationId"]
        output = art.record_generation(c.q, "p", key, generation, c.png)
        file = c.png.parent / "visual.json"
        visual = {"category": "dress", "front": "左右裤腿各自落地", "side": "垂直裤脚",
                  "back": "两条裤腿", "retained": {"正式感": "宴会礼服"}, "axis": "肩部",
                  "observedShape": "单肩搭落", "difference": "单侧肩部覆盖"}
        review = {**output, "decision": "approved", "personId": "one", "observation": "按本图判断",
                  "portraitSha256": hashlib.sha256((c.folder / "faces/one.png").read_bytes()).hexdigest(),
                  "costumeObservation": "两条裤腿", "costumeVisual": visual}
        write_record(file, review)
        with self.assertRaisesRegex(ValueError, "品类"):
            c.command("accept-group", "p", key, c.png, "--face-review", file)
        self.assertIsNone(art.approved_image(c.folder, group["memberIds"], key))
        self.assertEqual(c.q.uploads, [])
        c.command("redraw-group", "p", key, "--reason", "画面为裤装")
        b = self.prompt(group, pre)["generationId"]
        self.assertNotEqual(generation, b)
        art.record_generation(c.q, "p", key, b, c.png)
        review.update(generationId=b, costumeObservation="连续的裙身")
        visual.update(front="单肩礼裙", side="裙摆连续", back="后裙摆一幅落地")
        write_record(file, review)
        with self.assertRaisesRegex(ValueError, "已因服饰不符退回"):
            c.command("accept-group", "p", key, c.png, "--face-review", file)
        self.assertEqual(c.q.uploads, [])

    def test_observed_shape_keep_text_and_free_choice(self):
        r = self.dress["costumeRequirement"]
        pre = self.precheck(self.dress, "dress", "单肩长裙")
        visual = {"category": "dress", "front": "连续裙摆", "side": "侧面长裙", "back": "整幅后裙摆",
                  "retained": {"正式感": "正式长裙"}, "axis": "肩部", "observedShape": "双肩覆盖",
                  "difference": "只换了颜色"}
        result = {"costumeObservation": "连续长裙摆", "costumeVisual": visual}
        with self.assertRaisesRegex(ValueError, "结构变化"):
            wardrobe.check_visible(r, result, pre, False)
        with self.assertRaisesRegex(ValueError, "保留原服"):
            wardrobe.check_visible(r, result, pre, True)
        wardrobe.check_visible(r, result, dict(pre, source="description"), False)
        visual.update(sourceCostumePreserved=True)
        wardrobe.check_visible(r, result, pre, True)
        wardrobe.current_design("人物设定", {"outfit": "直筒西裤", "designedCategory": "trousers"},
                                dict(r, category="free"))

    def test_opt_in_only_for_test_and_each_member_needs_evidence(self):
        self.assertEqual(wardrobe.requirements(dict(self.case.plan, environment="prod")), [])
        incomplete = rule(["A"], "dress")
        with self.assertRaisesRegex(ValueError, "逐成员"):
            wardrobe.requirement_for({"costumeRequirement": incomplete}, ["A", "B"])

    def test_run_prompt_rejects_same_conflict_as_group_prompt(self):
        c = self.case
        c.q.dispatch("BA", "C")
        c.q.dispatch_link_check("p", c.q.task)
        pre = self.precheck(self.dress, "dress", "礼服连身阔裤，露出裤腿")
        pre["assetId"] = "B"
        with self.assertRaisesRegex(ValueError, "品类"):
            c.q.group_prompt("p", "r", "B", "保持同脸", costume_review=pre, structured=True)

    def test_keep_can_repeat_the_same_garment_as_original(self):
        c = self.case
        pre = self.precheck(self.dress, "dress", "原款单肩晚礼裙")
        pre["originalOutfit"] = pre["outfit"]
        for field in ("axis", "before", "after", "visibleDifference"):
            del pre[field]
        review, record = wardrobe.check_costume(pre, c.q, "p", self.dress["inputId"], self.dress["members"],
                                               {"costumeLocalization": "keep"}, self.dress["sourceUrls"], None)
        prompt = "资料\n本组转绘设计\n棚拍。\n" + review
        wardrobe.validate_sent(prompt, self.dress["costumeRequirement"], record)

    def test_qipao_skirt_body_is_one_garment(self):
        wardrobe.match_category("旗袍", "旗袍", "背后旗袍裙身及踝，侧面旗袍的裙摆开衩。")
        with self.assertRaises(wardrobe.CostumeMismatch):
            wardrobe.match_category("旗袍", "旗袍", "上身仿旗袍，搭配另穿的半身裙。")

    def test_text_basis_needs_no_unseen_original_shape(self):
        group = self.dress
        pre = {"projectId": "p", "scopeId": group["inputId"], "storyColors": {}, "assetId": group["memberIds"][0],
               "source": "description", "lookupResult": "邻镜仍被遮挡，按本组服饰描述",
               "evidence": "同场各成员文字都写明礼裙", "constraints": "正式感",
               "designedCategory": "dress", "outfit": "单肩晚礼裙"}
        self.assertTrue(self.prompt(group, pre)["generationId"])
