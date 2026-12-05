import unittest

from PIL import Image

from scripts import repaint_artwork as art, repaint_group_portrait as group
from scripts.repaint_delivery import write_record
import test_repaint_artwork as studio


class GroupPortraitTests(unittest.TestCase):
    def setUp(self):
        self.c = studio.ArtworkTests()
        self.c.setUp()
        self.addCleanup(self.c.doCleanups)
        self.c.q.items["C"]["character"]["subjectKind"] = "group"
        self.c.q.items["C"].update(name="队员", description="参加校庆。")
        self.single, self.team = self.c.prepare()
        self.key = self.team["inputId"]

    def prompt(self, design="队员并肩横向站成一排，全部正脸看镜头，双手自然垂放", review=None):
        return art.artwork_prompt(self.c.q, "p", self.key, design,
                                  costume_review=review or self.c.costume(self.team), structured=True)

    def test_group_uses_one_frame_and_associated_solo_uses_four_views(self):
        self.assertEqual(self.team["layout"], "groupPortrait")
        self.assertNotIn("layout", self.single)
        solo = art.artwork_prompt(self.c.q, "p", self.single["inputId"], "中近景自然站姿",
                                  costume_review=self.c.costume(self.single))
        self.assertIn("四视图", solo)
        result = self.prompt()
        self.assertIn("每人只出现一次", result["prompt"])
        self.assertNotIn("四视图", result["prompt"])
        self.assertNotIn("人物面部参考图", result["prompt"])
        self.c.q.dispatch("BA", "C")
        self.c.q.dispatch_link_check("p", self.c.q.task)
        with self.assertRaisesRegex(ValueError, "群像"):
            self.c.q.group_prompt("p", "r", "C", "左侧面部特写，右侧分列正面、侧面和背面",
                                  costume_review=self.c.costume(self.team))
        self.assertIn("每人只出现一次", self.c.q.group_prompt("p", "r", "C", "整群同框",
                                                     costume_review=self.c.costume(self.team)))
        for field in ("constraints", "visibleDifference"):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "群像"):
                self.prompt(review=dict(self.c.costume(self.team), **{field: "右侧逐人分栏"}))

    def test_multiview_rejected_and_single_frame_can_be_delivered(self):
        c = self.c
        result = self.prompt()
        trace = art.record_generation(c.q, "p", self.key, result["generationId"], c.png)
        proof = dict(trace, decision="approved", observation="四名同学一字站开，身体稍有错位。",
                     costumeObservation="夹克敞开露出衬衣前襟。", costumeVisual=c.jacket_visual())
        path = c.png.parent / "group-review.json"
        visual = proof["costumeVisual"]
        for side in ("front", "side", "back"):
            del visual[side]
        visual["ensemble"] = "同框中夹克敞开露出衬衣。"
        for group_visual in (None, {"peopleCount": 4, "singleFrame": False, "eachPersonOnce": False, "composition": "三视图"},
                             {"peopleCount": 4, "singleFrame": True, "eachPersonOnce": True, "composition": "左边放四人正脸特写，右边三向造型"}):
            write_record(path, dict(proof, groupVisual=group_visual))
            with self.assertRaisesRegex(ValueError, "群像"):
                art.accept_artwork(c.q, "p", self.key, c.png, path)
            self.assertIsNone(art.approved_image(c.folder, self.team["memberIds"], self.key))
        proof["groupVisual"] = {"peopleCount": 4, "singleFrame": True, "eachPersonOnce": True, "composition": "四人横向一字站开", "standingRow": True, "allFacingCamera": True, "atRest": True}
        write_record(path, proof)
        with self.assertRaisesRegex(ValueError, "已因分栏"):
            art.accept_artwork(c.q, "p", self.key, c.png, path)
        art.redraw_group(c.q, "p", self.key, "整群重新取景")
        generation = self.prompt()["generationId"]
        Image.new("RGB", (48, 32), "green").save(c.png)
        trace = art.record_generation(c.q, "p", self.key, generation, c.png)
        write_record(path, {**proof, **trace})
        art.accept_artwork(c.q, "p", self.key, c.png, path)
        c.q.dispatch("BA", "C")
        result = art.deliver_groups(c.q, "p", "r", images={"C":trace["sha256"]})
        self.assertTrue(result["delivered"][0]["done"])
        self.assertEqual(c.q.uploads, ["C"])

    def test_subject_from_source_with_solo_bystanders_and_mixed_groups(self):
        solo = {"type": "character", "name": "来宾", "description": "一群人簇拥着的男子。"}
        self.assertFalse(group.applies([solo]))
        self.assertTrue(group.applies([solo], {"subjectKind": "group", "subjectEvidence":"邻镜确认镜头展示所有来宾"}))
        self.assertFalse(group.applies([dict(solo, character={"subjectKind":"individual"})]))
        with self.assertRaises(ValueError):
            group.applies([self.team["members"][0], dict(solo, character={"subjectKind":"individual"})])
        with self.assertRaises(ValueError):
            group.applies([solo], {"subjectKind": "group"})

    def test_standing_ensemble_rejects_seated_or_divided_composition(self):
        for design in ("两人坐前排，另外两位在后面站立", "仆役沿过道分站两侧", "众人转头看向画外，有人摊手"):
            with self.subTest(design=design), self.assertRaisesRegex(ValueError, "横排静立"):
                self.prompt(design)
        for incorrect in ("standingRow", "allFacingCamera", "atRest"):
            visual = dict(peopleCount=5, singleFrame=True, eachPersonOnce=True, standingRow=True,
                          allFacingCamera=True, atRest=True, composition="五人并肩站立，正脸平视")
            visual[incorrect] = False
            with self.subTest(incorrect=incorrect), self.assertRaises(group.RepeatedLayout):
                group.check_image({"groupVisual": visual, "observation": "看到五名不同演员"})

    def test_direct_upload_cannot_skip_group_review(self):
        item = dict(self.team["members"][0], memberIds=self.team["memberIds"])
        with self.assertRaisesRegex(ValueError, "群像须按组"):
            art.check_artwork_upload(self.c.q, "p", {"runId":"r"}, item, self.c.png, "0" * 64)

    def test_market_checks_require_garment_evidence_and_registered_faces(self):
        market = dict(targetCountry="KR", era="近代", storyRole="接礼的仆从", casting="长幼有别的侍者",
                      hairMakeup="低髻，侧分短发", wardrobeBasis="便于迎客接礼", knownPeople=["one"],
                      keepReasons={"围裙": {"source": "frame", "reference": "接礼镜头", "reason": "辨认当值职员"}})
        rule = {"category": "free", "mustKeep": ["围裙"]}
        brief = {"targetCountry": "KR"}
        with self.assertRaisesRegex(ValueError, "原帧"):
            group.market_design(brief, {"marketLook": market}, rule)
        market["keepReasons"]["围裙"]["source"] = "story"
        self.assertEqual(group.market_design(brief, {"marketLook": market}, rule), market)
        with self.assertRaisesRegex(ValueError, "目标国家"):
            group.market_design({"targetCountry": "US"}, {"marketLook": market}, rule)
        portraits = art.casting.ensemble_portraits(self.c.folder / "faces", self.team, ["one"])
        digest = portraits["one"]["sha256"]
        self.assertIn(portraits["one"]["file"], group.market_direction(market, portraits))
        visual = {"targetCountry": "KR", "matchesDesign": True, "casting": "领队和年轻的侍者", "hairMakeup": "低髻",
                  "wardrobe": "半身围裙", "knownFaces": {"one": {"sha256": "wrong", "observation": "领队眉弓一致"}}}
        with self.assertRaisesRegex(ValueError, "正脸"):
            group.check_market_image({"groupVisual": {"marketLook": visual}}, market, portraits)
        visual["knownFaces"]["one"]["sha256"] = digest
        group.check_market_image({"groupVisual": {"marketLook": visual}}, market, portraits)
        visual["matchesDesign"] = False
        with self.assertRaises(art.costume.CostumeMismatch):
            group.check_market_image({"groupVisual": {"marketLook": visual}}, market, portraits)

    def test_mixed_costumes_share_one_view(self):
        r = self.c.costume(self.team)
        entries = {"领队": {"category": "dress", "outfit": "单肩礼裙"}, "队员": {"category":"trousers", "outfit":"短夹克配阔腿裤"}}
        r.update(cohorts=entries, outfit="领队：单肩礼裙；队员：短夹克配阔腿裤")
        self.assertIn(r["outfit"], self.prompt(review=r)["prompt"])
        v = self.c.jacket_visual()
        v.update(ensemble="领队礼裙与其余队员的阔腿裤同框", cohorts=entries)
        proof = {"costumeVisual": v, "costumeObservation": v["ensemble"]}
        art.costume.check_visible(self.team["costumeAssessment"], proof, r, False, group_portrait=True)
        v["cohorts"] = dict(entries, 领队={"category":"trousers", "outfit":"高腰长裤"})
        with self.assertRaisesRegex(ValueError, "群像成员"):
            art.costume.check_visible(self.team["costumeAssessment"], proof, r, False, group_portrait=True)
