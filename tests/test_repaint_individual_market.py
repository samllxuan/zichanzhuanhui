import hashlib
import unittest
from unittest.mock import MagicMock, patch

from PIL import Image

import test_repaint_artwork as fixture
from scripts import repaint_artwork as art
from scripts.repaint_cleanup import read_record
from scripts.repaint_delivery import write_record


class IndividualMarketTests(unittest.TestCase):
    def setUp(self):
        self.studio = fixture.ArtworkTests()
        self.studio.setUp()
        self.addCleanup(self.studio.doCleanups)
        self.q = self.studio.q
        self.q.environment = "prod"
        self.q.assigned_artwork_version = self.q.assigned_look_review_version = 2
        self.q.individual_market_review = True
        self.q.scene_scoped_costume = True
        self.faces = self.studio.folder / "faces"
        self.cast = {"environment": "prod", "projectId": "p", "assetPersonIds": {"A": "actor", "B": "actor"},
                     "castingRoles": {"actor": "lead"}, "portraits": {}}
        write_record(self.faces / "cast.json", self.cast)
        self.q.items["A"].update(description="须穿连身晚礼裙出席颁奖礼。")
        self.q.items["B"].update(description="邻镜确认同一人翌日返校。")
        for asset in "AB":
            self.q.items[asset]["effectiveEra"] = {"period": "1930年代"}
        prep = self.faces.parent.parent
        write_record(prep / "palette-policy.json", {"environment": "prod", "projectId": "p", "policy": "redesign"})
        write_record(prep / "latest.json", {"environment": "prod", "projectId": "p", "artworkVersion": 2,
                     "lookReviewVersion": 2, "automaticCostume": True, "verified": True,
                     "groups": [{"assetIds": [asset]} for asset in "AB"]})

    def exercise(self, country, casting, hair, dress, next_outfit):
        self.q.individual_market_brief = {"targetCountry": country, "sourceEra": "近代", "costumeLocalization": "auto"}
        first, change = art.group_inputs(self.q, "p")["items"]
        key = first["inputId"]
        base = {"targetCountry": country, "era": "1930年代", "casting": casting}
        other = "US" if country == "KR" else "KR"
        library = MagicMock(bucket="fixture", prefix="faces/")
        library_key = "faces/candidate.png" if country == "KR" else None
        objects = {library_key: {"etag": "v1", "category": "actors"}} if library_key else {}
        library.catalog.return_value = {"bucket": "fixture", "prefix": "faces/", "objects": objects}
        library.fetch.return_value = self.studio.png
        with patch.object(art.casting, "FaceLibrary", return_value=library):
            options = art.casting.options(self.q, "p", key, category="actors" if library_key else None)
            self.assertEqual(options["marketContext"], {"targetCountry": country, "era": "1930年代"})
            args = dict(key=library_key, categories=[], reason="查看该剧候选并对照角色和时代", catalog_id=options["catalogId"])
            with self.assertRaisesRegex(ValueError, "国家"):
                art.casting.choose(self.q, "p", key, **args, market=dict(base, targetCountry=other))
            choice = art.casting.choose(self.q, "p", key, **args, market=base)
        self.assertEqual(choice["marketCasting"], base)
        rule = dict(category="dress", purpose="颁奖晚宴", mustKeep=[], editable="领线与袖长可改",
                    requiredPieces={"onePiece": "连身晚礼裙"}, memberEvidence={"A": "颁奖礼明示晚礼裙"},
                    resolution="本场入场礼服有明确剧情要求")
        basis = {"source": "story", "reference": "颁奖礼服装要求", "reason": "入场须符合晚宴着装"}
        market = dict(base, hairMakeup=hair, wardrobeBasis="当地该年代的正式晚宴", storyRole="出席颁奖礼",
                      garmentType="连身晚礼裙", keepReasons={"dress": basis, "连身晚礼裙": basis})
        pre = dict(self.studio.costume(first), outfit=dress, designedCategory="dress", sourceAssessment=rule,
                   marketLook=market)
        def prompt(group, review):
            return art.artwork_prompt(self.q, "p", group["inputId"], "同一人自然静立", costume_review=review, structured=True)
        # Verbatim leaked inputs from the earlier two-market rehearsal.
        self.assertEqual(pre["constraints"], "在校期间穿着便于活动")
        self.assertEqual(pre["visibleDifference"], "夹克敞开露出衬衣前襟")
        with self.assertRaisesRegex(ValueError, "visibleDifference"):
            prompt(first, pre)
        pre["visibleDifference"] = dress.split("，")[-1]
        for update in (dict(targetCountry=other), dict(era="现代")):
            with self.assertRaises(ValueError):
                prompt(first, dict(pre, marketLook=dict(market, **update)))
        with self.assertRaisesRegex(ValueError, "品类|连身晚礼裙"):
            prompt(first, dict(pre, outfit="西装配长裤", designedCategory="trousers"))
        with self.assertRaisesRegex(ValueError, "连身晚礼裙"):
            prompt(first, dict(pre, outfit="印花日常连衣裙"))
        with self.assertRaisesRegex(ValueError, "face-choice"):
            prompt(first, dict(pre, marketLook=dict(market, casting="另选演员")))
        generated = prompt(first, pre)
        for word in (country, hair, dress, casting):
            self.assertIn(word, generated["prompt"])
        self.assertNotIn("在校期间穿着便于活动", generated["prompt"])
        self.assertNotIn("夹克敞开露出衬衣前襟", generated["prompt"])
        self.assertNotIn("校园至职场", generated["prompt"])
        portrait = self.faces / "actor.png"
        Image.new("RGB", (21, 27), "orange").save(portrait)
        self.cast["portraits"]["actor"] = portrait.name
        write_record(self.faces / "cast.json", self.cast)
        digest = hashlib.sha256(portrait.read_bytes()).hexdigest()
        image = self.studio.png
        proof_path = image.parent / "face-review.json"
        def accept():
            return art.accept_artwork(self.q, "p", key, image, proof_path, deliver_ready=False)
        visible = dict(self.studio.jacket_visual(), category="dress", front=dress, side="侧面可见裙摆",
                       back="后背闭合并连到裙摆", pieces={"onePiece": "连身晚礼裙"})
        visual = dict(base, casting=casting, hairMakeup=hair, garmentType="连身晚礼裙", wardrobe=dress, matchesDesign=True)
        def proof(generated):
            trace = art.record_generation(self.q, "p", key, generated["generationId"], image)
            return dict(trace, personId="actor", portraitSha256=digest, sourceSha256=choice.get("sourceSha256"), decision="approved",
                        observation="眼形与登记正脸一致", costumeObservation=dress, costumeVisual=visible, marketLook=visual)
        checked = proof(generated)
        for update in (dict(targetCountry=other), dict(era="现代")):
            write_record(proof_path, dict(checked, marketLook=dict(visual, **update)))
            with self.assertRaisesRegex(ValueError, "国家和年代"):
                accept()
        write_record(proof_path, dict(checked, marketLook=dict(visual, garmentType="日常连衣裙")))
        with self.assertRaisesRegex(art.costume.CostumeMismatch, "具体服饰类型"):
            accept()
        write_record(proof_path, checked)
        with self.assertRaisesRegex(ValueError, "退回"):
            accept()
        art.redraw_group(self.q, "p", key, "改回本场礼服")
        with self.assertRaisesRegex(ValueError, "目标国家"):
            prompt(first, dict(pre, marketLook=None))
        redo = prompt(first, pre)
        self.assertNotIn("在校期间穿着便于活动", redo["prompt"])
        self.assertNotEqual(redo["generationId"], generated["generationId"])
        Image.new("RGB", (32, 24), "green").save(image)
        write_record(proof_path, proof(redo))
        accept()
        self.assertEqual(read_record(self.faces / "casting.json")["actor"]["portraitSha256"], digest)
        new_market = dict(market, wardrobeBasis="当地同期的上学穿搭", storyRole="翌日返校", garmentType="短夹克", keepReasons={})
        next_review = dict(self.studio.costume(change), outfit=next_outfit, marketLook=new_market, visibleDifference=next_outfit)
        new = prompt(change, next_review)
        self.assertNotIn("晚礼裙", new["prompt"])
        self.assertIn(str(portrait.resolve()), new["prompt"])
        self.assertIn(next_outfit, new["prompt"])
        _, record = art.generation_record(self.studio.folder, change["inputId"], new["generationId"], current=True)
        self.assertEqual(record["faceReferenceSha256"], digest)
        Image.new("RGB", (32, 24), "yellow").save(image)
        trace = art.record_generation(self.q, "p", change["inputId"], new["generationId"], image)
        write_record(proof_path, dict(trace, personId="actor", portraitSha256=digest, sourceSha256=choice.get("sourceSha256"),
                     decision="approved", observation="与首套参考的眉眼一致", costumeObservation=next_outfit,
                     costumeVisual=self.studio.jacket_visual(),
                     marketLook=dict(visual, garmentType="短夹克", wardrobe=next_outfit)))
        art.accept_artwork(self.q, "p", change["inputId"], image, proof_path, deliver_ready=False)
        portrait.write_bytes(b"different face")
        with self.assertRaisesRegex(ValueError, "正脸"):
            prompt(change, next_review)
        self.assertEqual(self.q.uploads, [])

    def test_secondary_wardrobe_fields_across_languages(self):
        scoped = art.individual_market
        for outfit, wrong in (("white evening gown", "a cardigan over a blouse"), ("衬衣配西裤", "另画一件连身晚礼裙")):
            with self.assertRaisesRegex(art.costume.CostumeMismatch, "本场 outfit 以外"):
                scoped.check_scene_fields(outfit, wrong)
        scoped.check_scene_fields("丝缎礼裙配披肩", "肩上披肩")
        scoped.check_scene_fields("丝缎礼裙配披肩", "侧面可见裙摆")
        arbitrary = {"source":"frame", "outfit":"veste à col montant", "visibleDifference":"col montant",
                     "constraints":"ancient ceremonial costume", "wardrobeBasis":"irrelevant"}
        self.assertNotIn("ceremonial", scoped.scene_costume_direction(arbitrary, keep=False))

    def test_korean_first_look_redraw_and_costume_change(self):
        self.exercise("KR", "选神态沉稳的年轻女演员，匹配京城社交戏", "低髻配发簪",
                      "丝缎连身晚礼裙，短披肩交叠", "短夹克叠穿素面衬衣，袖口收窄")

    def test_american_first_look_redraw_and_costume_change(self):
        self.exercise("US", "选舞台经验丰富的年轻演员，匹配纽约颁奖礼", "侧分指推波纹发",
                      "斜裁连身晚礼裙，后腰收省", "翻领短夹克搭配扣领衬衣")

    def test_period_precedence_and_evidence_without_platform_period(self):
        snapshot = {"members": [{"effectiveEra": {"period": "当代"}}], "individualMarketBrief": {
            "targetCountry": "JP", "targetEra": {"period": "近代"}, "sourceEra": {"period": "古代"}}}
        market = {"targetCountry": "JP", "era": "近代", "casting": "按剧情年龄与剧场经历选角"}
        self.assertEqual(art.individual_market.check_casting(snapshot, market), market)
        del snapshot["individualMarketBrief"]["targetEra"]
        with self.assertRaisesRegex(ValueError, "年代"):
            art.individual_market.check_casting(snapshot, market)
        snapshot["members"] = [{}]
        del snapshot["individualMarketBrief"]["sourceEra"]
        with self.assertRaisesRegex(ValueError, "eraEvidence"):
            art.individual_market.check_casting(snapshot, market)
        evidence = dict(market, eraEvidence="首集报纸日期和当场交通方式")
        self.assertEqual(art.individual_market.check_casting(snapshot, evidence), evidence)
        del snapshot["individualMarketBrief"]["targetCountry"]
        with self.assertRaisesRegex(ValueError, "缺少派单目标国家"):
            art.individual_market.check_casting(snapshot, evidence)
