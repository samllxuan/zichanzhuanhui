import hashlib
import json
import shutil
import unittest

from PIL import Image

from scripts import repaint_artwork as art, repaint_costume as costume
from scripts.repaint_delivery import write_record
import test_repaint_artwork as studio

SUBORDINATE_STORY = "As Bob enters, he takes a seat. He must wear a red jacket. Alice must wear a blue gown."
TWO_OUTFITS = "As Bob enters in a navy suit, Alice adjusts her red evening gown."
HANDLED_GOWN = "As Bob enters in a navy suit, Alice adjusts his red evening gown."
OTHER_POSSESSIVE = "Bob enters in a navy suit. Alice straightens his red jacket."


class LookReviewTests(unittest.TestCase):
    def setUp(self):
        self.studio = studio.ArtworkTests()
        self.studio.setUp()
        self.addCleanup(self.studio.doCleanups)
        self.q = self.studio.q

    def prompt(self, group, review, design="保持本场构图", **options):
        return art.artwork_prompt(self.q, "p", group["inputId"], design, costume_review=review,
                                  structured=True, **options)

    def test_new_project_can_redesign_observed_colours_through_redraw_and_acceptance(self):
        c = self.studio
        old_faces = c.folder / "faces"
        self.q = c.q = studio.Studio(self.q.runs_dir / "fresh")
        c.folder = art.artwork_folder(self.q, "p")
        clue = "宾客凭腰间的银杏叶刺绣相认"
        for asset in "AB":
            self.q.items[asset].update(name="Mira", description="Mira enters in a blue gown. " + clue + "。")
        art.begin_preparation(self.q, "p")
        shutil.copytree(old_faces, c.folder / "faces")
        group = c.prepare()[0]
        self.assertEqual(group["palettePolicy"], "redesign")
        motif = "腰间银杏叶刺绣"
        outfit = "铜棕色单肩斜裁礼裙，象牙白侧腰拼接，素面裙身留有腰间银杏叶刺绣"
        review = dict(c.costume(group), originalOutfit="双肩蓝色碎花礼裙", outfit=outfit,
                      sourceAssessment=dict(group["costumeAssessment"], mustKeep=[motif]), constraints=clue,
                      designedCategory="dress", axis="肩部", before="双肩覆盖", after="单肩搭落",
                      visibleDifference="单肩斜裁露出另一侧肩部")
        first = self.prompt(group, review)
        self.q.dispatch("BA", "C")
        self.q.dispatch_link_check("p", self.q.task)
        art.redraw_group(self.q, "p", group["inputId"], "调整裙腰拼接")
        review["assetId"] = "B"
        review["frameFile"] = c.costume(group, "B")["frameFile"]
        second = self.q.group_prompt("p", "r", "B", "正脸", costume_review=review, structured=True)
        self.assertNotEqual(first["generationId"], second["generationId"])
        for issued in (first, second):
            directions = issued["prompt"].split("\n本组转绘设计\n")[1]
            self.assertIn(clue, directions)
            self.assertIn(outfit, directions)
        self.assertEqual(art.group_inputs(self.q, "p")["items"][0]["confirmedLook"]["storyColors"], {})
        swatch = Image.new("RGB", (32, 24), "#ae713e")
        swatch.paste("ivory", (21, 8, 29, 23))
        swatch.save(c.png)
        bound = art.record_generation(self.q, "p", group["inputId"], second["generationId"], c.png)
        visual = dict(category="dress", front="连续裙摆", side="斜裁裙身", back="完整后裙摆",
                      retained={motif: "腰间拼接处可见银杏叶刺绣"},
                      axis="肩部", observedShape="单肩搭落", difference="双肩袖改为斜裁单肩")
        proof = c.png.with_suffix(".json")
        write_record(proof, dict(bound, decision="approved", personId="one", observation="本组正脸一致",
                                 portraitSha256=hashlib.sha256((c.folder / "faces/one.png").read_bytes()).hexdigest(),
                                 costumeVisual=visual, costumeObservation="铜棕色素面裙身，腰侧象牙白拼接"))
        accepted = art.accept_artwork(self.q, "p", group["inputId"], c.png, proof, deliver_ready=False)
        self.assertEqual(accepted["sha256"], bound["sha256"])

    def test_project_palette_survives_later_runs_without_upgrading_legacy_projects(self):
        for project, prior, expected in (("fresh", False, "redesign"), ("existing", True, "original")):
            with self.subTest(project=project):
                work = self.q.workdir(project, "earlier")
                write_record(work / "dispatch.json", {"projectId": project})
                if prior:
                    write_record(work / "claim.json", {"projectId": project})
                self.assertEqual(costume.project_palette(self.q, project, initialize=True), expected)
                write_record(self.q.workdir(project, "later") / "claim.json", {"projectId": project})
                reopened = studio.Studio(self.q.runs_dir)
                self.assertEqual(costume.project_palette(reopened, project, initialize=True), expected)
        self.assertNotIn("palettePolicy", self.studio.prepare()[0])
        observed = [{"name": "Mira", "description": "Mira enters in a blue gown."}]
        required = [{"name": "Mira", "description": "Mira must wear a blue gown."}]
        for members, keep, expected in ((observed, False, {}), (observed, True, {"礼裙": "蓝色"}),
                                         (required, False, {"礼裙": "蓝色"})):
            colors = costume.story_colors(members, {"storyColors": {}}, redesign=True, keep=keep)
            self.assertEqual({k: v["color"] for k, v in colors.items()}, expected)
        self.q.environment = "prod"
        self.assertIsNone(costume.project_palette(self.q, "untouched", initialize=True))
        self.assertFalse(self.q.workdir("untouched").parent.exists())

    def test_unknown_subjects_require_evidence_then_resume_both_prompt_paths(self):
        for asset in "ABC":
            self.q.items[asset]["character"].pop("subjectKind")
            self.q.items[asset].update(name="新娘", description="一群记者采访新娘，镜头聚焦新娘本人。")
        self.q.items["C"].update(name="Wedding guests", description="The wedding guests stand together.")
        solo, group = self.studio.prepare()
        for item in (solo, group):
            self.assertTrue(item["subjectReviewNeeded"])
            with self.assertRaisesRegex(ValueError, "subjectKind"):
                self.prompt(item, self.studio.costume(item))
        sr = dict(self.studio.costume(solo), subjectKind="individual", subjectEvidence="婚礼近镜只有新娘是本资产主体")
        self.assertIn("四视图", self.prompt(solo, sr)["prompt"])
        gr = dict(self.studio.costume(group), subjectKind="group", subjectEvidence="对照相邻镜头，宾客整体是主体")
        self.assertIn("每人只出现一次", self.prompt(group, gr)["prompt"])
        restored = art.group_inputs(self.q, "p")["items"]
        self.assertEqual([r["confirmedLook"]["subjectKind"] for r in restored], ["individual", "group"])
        self.assertIn("casting", restored[0])
        self.assertNotIn("casting", restored[1])
        self.q.dispatch("BA", "C")
        self.q.dispatch_link_check("p", self.q.task)
        art.redraw_group(self.q, "p", group["inputId"], "重新取景")
        retry = self.studio.costume(group)
        del retry["storyColors"]
        self.assertIn("每人只出现一次", self.q.group_prompt("p", "r", "C", "本轮重绘", costume_review=retry))
        with self.assertRaisesRegex(ValueError, "已核定"):
            self.prompt(group, dict(gr, subjectKind="individual"))

    def test_partial_subject_metadata_requires_review_and_platform_disagreement_blocks(self):
        self.q.items["A"]["character"].pop("subjectKind")
        mixed, _ = self.studio.prepare()
        self.assertTrue(mixed["subjectReviewNeeded"])
        with self.assertRaisesRegex(ValueError, "平台成员主体"):
            self.prompt(mixed, dict(self.studio.costume(mixed), subjectKind="group", subjectEvidence="原帧"))
        with self.assertRaisesRegex(ValueError, "subjectEvidence"):
            self.prompt(mixed, dict(self.studio.costume(mixed), subjectKind="individual"))

    def test_required_colour_design_wrong_png_and_corrected_delivery(self):
        c = self.studio
        for asset in "AB":
            self.q.items[asset]["description"] = "剧情要求穿橙色礼裙出席晚宴。"
        locked, free = c.prepare()
        review = dict(c.costume(locked), designedCategory="dress", outfit="蓝色单肩礼裙",
                      originalOutfit="宴会双肩礼裙", axis="肩部", before="双肩覆盖", after="单肩搭落",
                      visibleDifference="肩部改为单肩斜线")
        with self.assertRaisesRegex(ValueError, "登记剧情指定"):
            self.prompt(locked, review)
        review["storyColors"] = {"礼裙": {"color": "橙色", "evidence": "宴会入场剧情指定，两个成员要求一致"}}
        for bad in ("蓝色单肩礼裙", "蓝色礼裙搭配橙色腰带", "不穿橙色礼裙，改穿蓝色礼裙", "橙色礼裙，礼裙改为蓝色"):
            with self.subTest(bad=bad), self.assertRaises(costume.CostumeMismatch):
                self.prompt(locked, dict(review, outfit=bad))
        review["outfit"] = "橙色单肩礼裙"
        with self.assertRaises(costume.CostumeMismatch):
            self.prompt(locked, review, "把整体改为蓝色")
        key = locked["inputId"]
        self.assertFalse((c.folder / "prompts" / key / "current-generation.json").exists())
        self.q.dispatch("BA", "C")
        self.q.dispatch_link_check("p", self.q.task)
        frame = c.costume(locked, "B")["frameFile"]
        generated = self.q.group_prompt("p", "r", "B", "棚拍", costume_review=dict(review, assetId="B", frameFile=frame), structured=True)
        proof_path = c.png.parent / "actual.json"
        def inspect(generated, colour, visible):
            output = art.record_generation(self.q, "p", key, generated["generationId"], c.png)
            visual = {"category":"dress", "front":visible, "side":"连衣裙侧腰斜裁", "back":"后裙摆连续",
                      "colors":{"礼裙":colour}, "retained":{"正式场合":"正式宴会款"},
                      "axis":"肩部", "observedShape":"单肩搭落", "difference":"斜裁线露出单肩"}
            write_record(proof_path, {**output, "decision":"approved", "personId":"one",
                         "portraitSha256":hashlib.sha256((c.folder / "faces/one.png").read_bytes()).hexdigest(),
                         "observation":"与定脸一致", "costumeObservation":visible, "costumeVisual":visual})
            return art.accept_artwork(self.q, "p", key, c.png, proof_path, deliver_ready=False)
        with self.assertRaises(costume.CostumeMismatch):
            inspect(generated, "蓝色", "蓝色礼裙的连续裙摆")
        self.assertIsNone(art.approved_image(c.folder, locked["memberIds"], key))
        self.assertEqual(self.q.uploads, [])
        with self.assertRaisesRegex(ValueError, "已因服饰不符退回"):
            inspect(generated, "橙色", "橙色礼裙的连续裙摆")
        art.redraw_group(self.q, "p", key, "按实际颜色退回")
        review.pop("storyColors")
        newer = self.prompt(locked, review)
        Image.new("RGB", (32, 24), "orange").save(c.png)
        result = inspect(newer, "橙色", "橙色礼裙的连续裙摆")
        second = c.accept(free)
        art.deliver_groups(self.q, "p", "r", images={"B":result["sha256"], "C":second["sha256"]})
        self.assertTrue(json.loads(c.command("verify-uploads", "p", "r"))["complete"])
        self.assertCountEqual(self.q.uploads, ["B", "C"])

    def test_incidental_colour_free_and_foreign_or_cohort_colours(self):
        for asset in "AB":
            self.q.items[asset]["description"] = "原帧穿橙色礼裙，剧情只要求礼裙。"
        item, _ = self.studio.prepare()
        self.assertEqual(item["costumeAssessment"]["mustKeep"], [])
        r = dict(self.studio.costume(item), outfit="蓝色单肩礼裙", designedCategory="dress")
        self.assertTrue(self.prompt(item, r)["generationId"])
        scoped = {"A/gown":{"color":"saffron", "evidence":"required in the procession"},
                  "B/gown":{"color":"ivory", "evidence":"her wedding colours"}}
        variants = {"A":{"outfit":"saffron gown"}, "B":{"outfit":"ivory gown"}}
        costume.check_story_colors(scoped, "", cohorts=variants)
        with self.assertRaises(costume.CostumeMismatch):
            costume.check_story_colors(scoped, "", cohorts={"A":variants["B"], "B":variants["A"]})

    def test_legacy_assessment_reproduces_original_snapshot(self):
        row = {"assetId":"sample", "name":"女宾", "description":"身穿粉色礼裙"}
        self.assertIn("粉色系", costume.assess_members([row])["mustKeep"])
        self.assertNotIn("粉色系", costume.assess_members([row], story_colors=True)["mustKeep"])

    def test_new_claim_without_bound_groups_cannot_use_old_delivery_path(self):
        c = self.studio
        self.q.claim_protocol = True
        path = self.q.workdir("p", "r") / "claim.json"
        claim = {"environment":"test", "projectId":"p", "seed":"r", "runs":["r"], "lookReviewVersion":2}
        write_record(path, claim)
        with self.assertRaisesRegex(ValueError, "先核验"):
            art.check_artwork_upload(self.q, "p", {"runId":"r"}, self.q.items["A"], c.png, "0" * 64)

    def test_colour_constraints_belong_to_garment_and_new_round(self):
        entries = {"礼裙": {"color":"橙色", "evidence":"本场穿戴连续"}}
        self.assertEqual(costume.story_colors([{"description":"必须穿单肩橙色礼裙"}], {"storyColors":entries}), entries)
        costume.check_story_colors(entries, "橙色丝缎礼裙，蓝色丝带装饰")
        costume.check_color_directions(entries, "橙色礼裙，腰带改为银色，背景改为蓝色")
        with self.assertRaises(costume.CostumeMismatch):
            costume.check_color_directions(entries, "礼裙实际为蓝色")
        with self.assertRaisesRegex(ValueError, "保留原服"):
            costume.story_colors([], {"storyColors":{}, "source":"frame", "originalOutfit":"橙色礼裙"}, keep=True)
        self.assertEqual(costume.story_colors([{"description":"不要求穿橙色礼裙"}], {"storyColors":{}}), {})

    def test_cohort_colour_and_explicit_plan_colour_cannot_be_lost(self):
        with self.assertRaisesRegex(ValueError, "对应到具体衣件"):
            costume.check_required_palette({"mustKeep":["粉色系"]}, {})
        costume.check_required_palette({"mustKeep":["保持角色"]}, {})
        amber = {"gown":{"color":"amber","evidence":"procession"}}
        with self.assertRaises(costume.CostumeMismatch):
            costume.check_color_directions(amber, "An amber gown. The gown's colour must be blue.")

    def test_mandatory_evening_gown_draft_redraw_and_actual_png(self):
        for story, correct, wrong, actual, detail in (
                ("女宾必须穿一件式露肩晚礼服赴宴", "露肩晚礼裙", "正式西裤", "trousers", "两条西裤裤腿分别落地"),
                ("She must wear a red evening gown", "红色露肩晚礼裙", "蓝色晚礼裙配红色腰带", "dress", "蓝色晚礼裙的裙摆连续")):
            with self.subTest(story=story):
                c = studio.ArtworkTests()
                c.setUp()
                self.addCleanup(c.doCleanups)
                for asset in "AB":
                    c.q.items[asset]["description"] = story
                group = c.prepare()[0]
                key = group["inputId"]
                def issue(outfit):
                    pre = dict(c.costume(group), outfit=outfit, originalOutfit="双肩礼裙",
                               designedCategory=costume.primary_category(outfit).pop())
                    return art.artwork_prompt(c.q,"p",key,"正脸",costume_review=pre,structured=True)
                with self.assertRaises(ValueError):
                    issue(wrong)
                self.assertFalse((c.folder/"prompts"/key/"current-generation.json").exists())
                first = issue(correct)
                art.redraw_group(c.q,"p",key,"重做剪裁")
                with self.assertRaises(ValueError):
                    issue(wrong)
                second = issue(correct)
                self.assertNotEqual(first["generationId"], second["generationId"])
                bound = art.record_generation(c.q,"p",key,second["generationId"],c.png)
                visual = dict(c.jacket_visual(),category=actual,front=detail,side=detail,back=detail,
                              colors={"礼裙":"蓝色"},retained={})
                review = dict(bound,decision="approved",personId="one",observation="核对本稿",
                              costumeObservation=detail,costumeVisual=visual,
                              portraitSha256=hashlib.sha256((c.folder/"faces/one.png").read_bytes()).hexdigest())
                path=c.png.parent/"proof.json"
                write_record(path,review)
                with self.assertRaises(costume.CostumeMismatch):
                    art.accept_artwork(c.q,"p",key,c.png,path)
                self.assertIsNone(art.approved_image(c.folder,group["memberIds"],key))
                self.assertFalse(c.q.uploads)

    def test_formal_garment_choice_and_english_accessory(self):
        c=self.studio
        for asset in "AB":
            self.q.items[asset]["description"]="正式出席，裙裤均可"
        group=c.prepare()[0]
        pre=dict(c.costume(group),outfit="正式西裤",designedCategory="trousers")
        self.assertTrue(self.prompt(group,pre)["generationId"])
        colors=costume.story_colors([{"description":"She must wear a red evening gown"}],{"storyColors":{}})
        costume.check_story_colors(colors,"red evening gown with a silver belt")
        for text in ("blue evening gown with a red belt","red belt over a blue evening gown"):
            with self.assertRaises(costume.CostumeMismatch):
                costume.check_story_colors(colors,text)

    def test_mandatory_colour_scope_and_coordinated_garments(self):
        def palette(story):
            return costume.story_colors([{"assetId": "A", "description": story}], {"storyColors": {}})

        for story, expected in (
            ("She must wear a blue gown without a belt.", {"礼裙": "蓝色"}),
            ("She must wear a blue gown and a red jacket.", {"礼裙": "蓝色", "夹克": "红色"}),
            ("She must wear a blue gown, a red jacket and a white shirt.", {"礼裙": "蓝色", "夹克": "红色", "衬衫": "白色"}),
            ("She must wear a blue gown, not a red jacket.", {"礼裙": "蓝色"}),
            ("She must wear a blue gown without a green shirt, and a red jacket.", {"礼裙": "蓝色", "夹克": "红色"}),
            ("She must wear a blue gown and carry a red jacket.", {"礼裙": "蓝色"}),
            ("The mannequin must wear a blue gown.", {}),
            ("She must wear a blue gown or a red dress.", {}),
            ("She must not wear a blue gown.", {}),
            ("She must wear a blue gown. He carries a red jacket.", {"礼裙": "蓝色"}),
            ("她必须穿蓝裙和红夹克。", {"裙": "蓝色", "夹克": "红色"}),
        ):
            with self.subTest(story=story):
                entries = palette(story)
                self.assertEqual({k: v["color"] for k, v in entries.items()}, expected)
                if expected:
                    with self.assertRaises(costume.CostumeMismatch):
                        costume.check_story_colors(entries, "red gown with a blue jacket")
        both = palette("She must wear a blue gown and a red jacket.")
        costume.check_story_colors(both, "blue gown and red jacket")
        costume.check_story_colors(palette("她必须穿蓝裙和红夹克。"), "蓝裙和红夹克")
        with self.assertRaises(costume.CostumeMismatch):
            costume.check_story_colors(both, "blue gown and white jacket with red belt")
        with self.assertRaises(costume.CostumeMismatch):
            costume.check_story_colors(both, "蓝色礼裙、白色夹克", observed={"礼裙": "蓝色", "夹克": "白色"})

    def test_english_list_blocks_initial_and_redraw_design_and_miscoloured_output(self):
        c = self.studio
        for member in "AB":
            self.q.items[member]["description"] = "She must wear a blue gown and a red jacket without a belt."
        group = c.prepare()[0]
        review = dict(c.costume(group), designedCategory="dress", originalOutfit="双肩礼裙加夹克",
                      outfit="蓝色单肩礼裙搭配红色夹克")
        wrong = dict(review, outfit="蓝色单肩礼裙搭配白色夹克")
        with self.assertRaises(costume.CostumeMismatch):
            self.prompt(group, wrong)
        first = self.prompt(group, review)
        art.redraw_group(self.q, "p", group["inputId"], "重做肩部")
        with self.assertRaises(costume.CostumeMismatch):
            self.prompt(group, wrong)
        current = self.prompt(group, review)
        self.assertNotEqual(first["generationId"], current["generationId"])
        bound = art.record_generation(self.q, "p", group["inputId"], current["generationId"], c.png)
        visible = "蓝色礼裙裙摆连续，白色夹克敞开"
        visual = dict(c.jacket_visual(), category="dress", front=visible, side=visible, back=visible,
                      colors={"礼裙":"蓝色", "夹克":"白色"})
        evidence = dict(bound, decision="approved", personId="one", observation=visible, costumeVisual=visual,
                        costumeObservation=visible, portraitSha256=hashlib.sha256((c.folder/"faces/one.png").read_bytes()).hexdigest())
        path = c.png.with_suffix(".json")
        write_record(path, evidence)
        with self.assertRaisesRegex(costume.CostumeMismatch, "夹克"):
            art.accept_artwork(self.q, "p", group["inputId"], c.png, path)
        self.assertFalse(self.q.uploads)

    def test_named_wearers_share_neither_colours_nor_categories(self):
        for foreign in ("red gown", "red jacket", "red trousers"):
            member = {"assetId": "a", "name": "Alice", "description":
                      f"Alice must wear a blue gown. Bob must wear a {foreign}."}
            with self.subTest(foreign=foreign):
                draft = costume.assess_members([member], story_colors=True)
                self.assertEqual((draft["category"], draft["needsReview"]), ("dress", []))
                palette = costume.story_colors([member], {"storyColors": {}})
                self.assertEqual({k: v["color"] for k, v in palette.items()}, {"礼裙": "蓝色"})
                self.assertEqual(costume.source_garment_colors([member]), {"a": [["礼裙", "蓝色"]]})
        member["description"] += " She must wear a green jacket."
        draft = costume.assess_members([member], story_colors=True)
        self.assertEqual(draft["needsReview"], ["a"])
        with self.assertRaisesRegex(ValueError, "She must wear a green jacket"):
            costume.resolve_assessment(draft, {}, {})
        variant = {"assetId": "v", "name": "Morgan-宴会造型", "description": "Morgan must wear a green gown."}
        draft = costume.assess_members([variant], story_colors=True)
        self.assertEqual(draft["ambiguousSentences"], {"v": [variant["description"]]})
        variant["character"] = {"parentAssetName": "Morgan"}
        self.assertEqual(costume.assess_members([variant], story_colors=True)["category"], "dress")
        for separator in (". ", ", ", ", while ", " and "):
            member.update(name="Other look", character={"personName": "Renée"},
                description="Morgan must wear grey trousers" + separator + "Renée must wear a green gown and a pink jacket.")
            with self.subTest(separator=separator):
                self.assertEqual(costume.assess_members([member], story_colors=True)["category"], "dress")
                palette = costume.story_colors([member], {"storyColors": {}})
                self.assertEqual({k: v["color"] for k, v in palette.items()}, {"礼裙": "绿色", "夹克": "粉色"})

    def test_named_source_reaches_prompt_redraw_and_output_review(self):
        c = self.studio
        source = "Alice must wear a blue gown. Bob must wear red trousers."
        for asset in "AB":
            self.q.items[asset].update(name="Alice", description=source)
        group = c.prepare()[0]
        key = group["inputId"]
        review = dict(c.costume(group), constraints=source, originalOutfit="双肩礼裙",
                      designedCategory="dress", outfit="蓝色单肩礼裙", axis="肩部", before="双肩覆盖",
                      after="单肩搭落", visibleDifference="单肩斜裁")
        for attempt in range(2):
            if attempt:
                art.redraw_group(self.q, "p", key, "重画肩部")
            with self.assertRaises(costume.CostumeMismatch):
                self.prompt(group, dict(review, outfit="红色单肩礼裙"))
            good = self.prompt(group, review)
            self.assertIn("Alice must wear a blue gown", good["prompt"])
            self.assertNotIn("Bob", good["prompt"])
            color = "蓝色" if attempt else "红色"
            Image.new("RGB", (32, 24), "blue" if attempt else "red").save(c.png)
            generation = art.record_generation(self.q, "p", key, good["generationId"], c.png)
            visible = color + "礼裙的连续裙摆"
            visual = dict(category="dress", front=visible, side=visible, back=visible, colors={"礼裙": color},
                          retained={}, axis="肩部", observedShape="单肩搭落", difference="露出单肩斜裁")
            proof = c.png.with_suffix(".json")
            write_record(proof, dict(generation, decision="approved", personId="one", observation=visible,
                         portraitSha256=hashlib.sha256((c.folder / "faces/one.png").read_bytes()).hexdigest(),
                         costumeObservation=visible, costumeVisual=visual))
            if attempt:
                self.assertTrue(art.accept_artwork(self.q, "p", key, c.png, proof, deliver_ready=False)["sha256"])
            else:
                with self.assertRaises(costume.CostumeMismatch):
                    art.accept_artwork(self.q, "p", key, c.png, proof, deliver_ready=False)
                self.assertIsNone(art.approved_image(c.folder, group["memberIds"], key))

    def check_pronoun_look(self, name, description, wardrobe, english, chinese, expected):
        c = self.studio
        for asset in "AB":
            self.q.items[asset].update(name=name, description=description)
            self.q.items[asset]["character"]["wardrobe"] = wardrobe
        group = c.prepare()[0]
        key = group["inputId"]
        jacket = "搭配" + expected["夹克"] + "夹克" if "夹克" in expected else ""
        review = dict(c.costume(group), designedCategory="dress", originalOutfit="双肩礼裙",
                      outfit=chinese + "单肩礼裙" + jacket, axis="肩部", before="双肩覆盖", after="单肩搭落",
                      visibleDifference="肩部改成单肩斜裁")
        first = self.prompt(group, review)
        if not jacket:
            self.assertNotIn("red jacket", first["prompt"].lower())
        self.assertNotIn("red gown", first["prompt"].lower())
        art.redraw_group(self.q, "p", key, "调整肩部剪裁")
        current = self.prompt(group, review)
        self.assertNotEqual(first["generationId"], current["generationId"])
        look = json.loads((c.folder/"prompts"/key/"look-review.json").read_text(encoding="utf-8"))
        self.assertEqual({k:v["color"] for k,v in look["storyColors"].items()}, expected)
        Image.new("RGB", (32, 24), english).save(c.png)
        bound = art.record_generation(self.q, "p", key, current["generationId"], c.png)
        visible = chinese + "礼裙的连续裙摆" + jacket
        visual = dict(category="dress", front=visible, side=visible, back=visible, colors={**expected, "礼裙": chinese},
                      retained={}, axis="肩部", observedShape="单肩搭落", difference="露出单肩斜裁")
        proof = c.png.with_suffix(".json")
        write_record(proof, dict(bound, decision="approved", personId="one", observation=visible,
                     portraitSha256=hashlib.sha256((c.folder / "faces/one.png").read_bytes()).hexdigest(),
                     costumeObservation=visible, costumeVisual=visual))
        self.assertTrue(art.accept_artwork(self.q, "p", key, c.png, proof, deliver_ready=False)["sha256"])

    def test_action_introduces_the_other_wearer(self):
        self.check_pronoun_look("Alice", "Bob enters. He must wear a red jacket. Alice must wear a blue gown.",
                                "", "blue", "蓝色", {"礼裙": "蓝色"})

    def test_subordinate_story_for_gown_wearer(self):
        self.check_pronoun_look("Alice", SUBORDINATE_STORY, "", "blue", "蓝色", {"礼裙": "蓝色"})

    def narrative_outfit(self, name, description, wardrobe, garment, color, outfit, other, *, observation=None):
        for asset in "AB":
            self.q.items[asset].update(name=name, description=description)
            self.q.items[asset]["character"]["wardrobe"] = wardrobe
        group = self.studio.prepare()[0]
        review = dict(self.studio.costume(group), constraints=description, outfit=outfit,
                      designedCategory="dress" if garment == "礼裙" else "分层穿搭")
        if observation:
            review["sourceAssessment"] = self.wearing_review(group, observation, "dress" if garment == "礼裙" else "free")
            review["storyColors"] = {garment: {"color": color, "evidence": observation}}
        with self.assertRaises(costume.CostumeMismatch):
            self.prompt(group, dict(review, outfit=outfit.replace(color, "白色")))
        prompt = self.prompt(group, review)
        record = self.studio.folder / "prompts" / group["inputId"] / "look-review.json"
        colors = json.loads(record.read_text(encoding="utf-8"))["storyColors"]
        self.assertEqual({k: v["color"] for k, v in colors.items()}, {garment: color})
        self.assertNotIn(other, prompt["prompt"])

    @staticmethod
    def wearing_review(group, evidence, category="free"):
        return dict(category=category, purpose="本场穿搭", editable="剪裁",
                    mustKeep=[], memberEvidence={m: evidence for m in group["memberIds"]}, resolution=evidence)

    def test_narrative_gown_owner(self):
        self.narrative_outfit("Alice", TWO_OUTFITS, "", "礼裙", "红色", "红色单肩礼裙", "navy suit",
                             observation="同装邻镜中，红色礼裙的肩带和裙摆均穿在 Alice 身上")

    def test_handled_gown_requires_evidence_for_both_characters(self):
        for name in ("Alice", "Bob"):
            with self.subTest(name=name):
                for asset in "AB":
                    self.q.items[asset].update(name=name, description=HANDLED_GOWN)
                group = self.studio.prepare()[0]
                review = dict(self.studio.costume(group), constraints=HANDLED_GOWN)
                with self.assertRaisesRegex(ValueError, "Alice adjusts his red evening gown"):
                    self.prompt(group, review)
                colors = costume.source_garment_colors([self.q.items["A"]])
                self.assertEqual(colors, {"A": [["西装", "藏青色"]]} if name == "Bob" else {})

    def checked_gown_scene(self, source, name, garment, color, outfit, observation):
        c = self.studio
        for asset in "AB":
            self.q.items[asset].update(name=name, description=source)
        group = c.prepare()[0]
        key = group["inputId"]
        dress = garment == "礼裙"
        review = dict(c.costume(group), constraints=source, outfit=outfit,
                      designedCategory="dress" if dress else "分层穿搭",
                      sourceAssessment=self.wearing_review(group, observation, "dress" if dress else "free"),
                      storyColors={garment: {"color": color, "evidence": observation}})
        for attempt in range(2):
            if attempt:
                art.redraw_group(self.q, "p", key, "重绘剪裁")
            with self.assertRaises(costume.CostumeMismatch):
                self.prompt(group, dict(review, outfit=outfit.replace(color, "白色")))
            prompt = self.prompt(group, review)
            self.assertNotIn("adjusts", prompt["prompt"].lower())
            colors = json.loads((c.folder / "prompts" / key / "look-review.json").read_text(encoding="utf-8"))["storyColors"]
            self.assertEqual({k: v["color"] for k, v in colors.items()}, {garment: color})
            swatch = {"藏青色": "navy", "红色": "red", "绿色": "green"}[color]
            Image.new("RGB", (32, 24), swatch if attempt else "white").save(c.png)
            generated = art.record_generation(self.q, "p", key, prompt["generationId"], c.png)
            painted = color if attempt else "白色"
            visible = painted + garment + ("连续裙摆" if dress else "敞开可见衬衣")
            visual = dict(c.jacket_visual(), category=review["designedCategory"], front=visible,
                          side=visible, back=visible, colors={garment: painted})
            proof = c.png.with_suffix(".json")
            write_record(proof, dict(generated, decision="approved", personId="one", observation=visible,
                portraitSha256=hashlib.sha256((c.folder / "faces/one.png").read_bytes()).hexdigest(),
                costumeObservation=visible, costumeVisual=visual))
            if attempt:
                self.assertTrue(art.accept_artwork(self.q, "p", key, c.png, proof, deliver_ready=False)["sha256"])
            else:
                with self.assertRaises(costume.CostumeMismatch):
                    art.accept_artwork(self.q, "p", key, c.png, proof, deliver_ready=False)

    def test_his_gown_handler_prompt_redraw_acceptance(self):
        self.checked_gown_scene(HANDLED_GOWN, "Alice", "夹克", "绿色", "绿色夹克叠穿衬衣",
                                "同装邻镜显示 Alice 穿绿色夹克，手扶衣架上的红裙")

    def test_his_gown_suit_prompt_redraw_acceptance(self):
        self.checked_gown_scene(HANDLED_GOWN, "Bob", "西装", "藏青色", "藏青色西装搭配衬衣",
                                "同装邻镜显示 Bob 穿藏青色西装，红裙在衣架上")

    def test_her_gown_confirmed_by_wearing_evidence(self):
        self.checked_gown_scene(TWO_OUTFITS, "Alice", "礼裙", "红色", "红色单肩礼裙",
                                "同装邻镜显示 Alice 穿红色礼裙，肩带贴在肩上，裙摆连到腰线")

    def test_other_names_actions_and_possessives_do_not_assign_clothes(self):
        for poss in ("her", "his", "their"):
            source = f"When Jules enters in a grey suit, River folds {poss} purple skirt."
            for name in ("River", "Jules"):
                row = dict(assetId="x", name=name, description=source)
                with self.subTest(poss=poss, name=name):
                    self.assertEqual(costume.wardrobe_member(row)[1], [source])
                    self.assertEqual(costume.source_garment_colors([row]), {"x": [["西装", "灰色"]]} if name == "Jules" else {})

    def test_narrative_suit_owner(self):
        self.narrative_outfit("Bob", TWO_OUTFITS, "", "西装", "藏青色", "藏青色短西装叠穿衬衣", "red evening gown",
                             observation="对应镜头中 Bob 身穿藏青西装，Alice 身穿红裙")

    def check_unresolved_jacket(self, name):
        c = self.studio
        for asset in "AB":
            self.q.items[asset].update(name=name, description=OTHER_POSSESSIVE)
        group = c.prepare()[0]
        key = group["inputId"]
        review = dict(c.costume(group), constraints=OTHER_POSSESSIVE)
        with self.assertRaisesRegex(ValueError, "Alice straightens his red jacket"):
            self.prompt(group, review)
        for member in "AB":
            palette = costume.source_garment_colors([self.q.items[member]]).get(member, [])
            self.assertEqual(palette, [["西装", "藏青色"]] if name == "Bob" else [])
        # Simulated same-costume frame resolves the jacket for this look.
        bob = name == "Bob"
        observed = "邻镜显示这件夹克穿在前一位人物身上，后一位只整理衣领"
        review["sourceAssessment"] = dict(category="free", purpose="本场穿搭", editable="裁剪",
            mustKeep=[], memberEvidence={m: observed for m in group["memberIds"]}, resolution=observed)
        review["outfit"] = "藏青色西装搭配红色夹克" if bob else "绿色夹克叠穿衬衣"
        if bob:
            review["storyColors"] = {"夹克": {"color": "红色", "evidence": observed}}
        for attempt in range(2):
            if attempt:
                art.redraw_group(self.q, "p", key, "重新调整外搭剪裁")
            generated = self.prompt(group, review)
            self.assertNotIn("Alice straightens his red jacket", generated["prompt"])
            colors = json.loads((c.folder / "prompts" / key / "look-review.json").read_text(encoding="utf-8"))["storyColors"]
            self.assertEqual({k: v["color"] for k, v in colors.items()},
                             {"西装": "藏青色", "夹克": "红色"} if bob else {})
            Image.new("RGB", (32, 24), ("navy" if bob else "green") if attempt else "white").save(c.png)
            current = art.record_generation(self.q, "p", key, generated["generationId"], c.png)
            jacket = "红色" if attempt else "白色"
            visible = "藏青色西装搭配" + jacket + "夹克，夹克敞开" if bob else "绿色夹克敞开露出衬衣"
            visual = dict(c.jacket_visual(), front=visible, colors={"西装": "藏青色", "夹克": jacket} if bob else {})
            proof = c.png.with_suffix(".json")
            write_record(proof, dict(current, decision="approved", personId="one", observation=visible,
                         portraitSha256=hashlib.sha256((c.folder / "faces/one.png").read_bytes()).hexdigest(),
                         costumeObservation=visible, costumeVisual=visual))
            if bob and not attempt:
                with self.assertRaises(costume.CostumeMismatch):
                    art.accept_artwork(self.q, "p", key, c.png, proof, deliver_ready=False)
            elif attempt:
                self.assertTrue(art.accept_artwork(self.q, "p", key, c.png, proof, deliver_ready=False)["sha256"])

    def test_actor_adjusts_someones_jacket_alice(self):
        self.check_unresolved_jacket("Alice")

    def test_actor_adjusts_someones_jacket_bob(self):
        self.check_unresolved_jacket("Bob")

    def test_named_actor_alone_is_not_possessor_evidence(self):
        for form in ("his", "her", "their"):
            line = f"Robin straightens {form} purple jacket."
            row = {"assetId": "q", "name": "Robin", "description": line}
            self.assertEqual(costume.wardrobe_member(row)[1], [line])
            self.assertEqual(costume.source_garment_colors([row]), {})

    def test_identifying_possessor_requires_separate_wearing_evidence_across_fields(self):
        for possessive, pronoun in (("his", "he"), ("her", "she"), ("their", "they")):
            different = "he" if pronoun != "he" else "she"
            intro = f"Rowan arrives, {pronoun} nods. Morgan enters, {different} smiles."
            line = f"Morgan straightens {possessive} green jacket."
            for name in ("Rowan", "Morgan"):
                row = {"assetId": "q", "name": name, "description": intro, "character": {"wardrobe": line}}
                with self.subTest(name=name, possessive=possessive):
                    self.assertEqual(costume.wardrobe_member(row)[1], [line])
                    self.assertEqual(costume.source_garment_colors([row]), {})
                    row["character"]["clothing"] = "Rowan must wear a green jacket."
                    self.assertEqual(costume.source_garment_colors([row]), {"q": [["夹克", "绿色"]]} if name == "Rowan" else {})
            row["description"] = intro.replace(f"{different} smiles", f"{pronoun} smiles")
            self.assertIn(line, costume.wardrobe_member(row)[1])

    def test_pronoun_and_possessive_in_later_field(self):
        self.narrative_outfit("Ellis", "When Ellis arrives, she takes a seat.",
                              "She adjusts her green gown.", "礼裙", "绿色", "绿色单肩礼裙", "navy suit",
                              observation="邻镜显示 Ellis 穿绿色礼裙，手扶肩带")

    def test_his_clothing_in_next_sentence(self):
        self.narrative_outfit("Emil", "After Emil arrives, he takes a seat. He straightens his grey jacket.",
                              "", "夹克", "灰色", "灰色夹克叠穿衬衣", "green gown",
                              observation="邻镜显示 Emil 的上身穿着灰色夹克")

    def test_possessive_subject_continues_into_next_field(self):
        self.narrative_outfit("Arden", "Once Arden enters, he takes a seat.",
                              "His green jacket has a wide collar.", "夹克", "绿色", "绿色夹克叠穿衬衣", "navy suit")

    def test_other_person_possessive_subject(self):
        row = {"assetId": "q", "name": "Jules", "description":
               "When Mira enters, she sits down. Her pink gown has pleats. Jules must wear a blue jacket."}
        kept, unresolved = costume.wardrobe_member(row)
        self.assertEqual(unresolved, [])
        self.assertNotIn("pink gown", kept["description"])
        self.assertEqual(costume.source_garment_colors([row]), {"q": [["夹克", "蓝色"]]})
        row["name"] = "Mira"
        self.assertEqual(costume.source_garment_colors([row]), {"q": [["礼裙", "粉色"]]})

    def test_subordinate_story_for_jacket_wearer(self):
        c = self.studio
        for asset in "AB":
            self.q.items[asset].update(name="Bob", description=SUBORDINATE_STORY)
        group = c.prepare()[0]
        key = group["inputId"]
        review = dict(c.costume(group), constraints=SUBORDINATE_STORY, outfit="衬衣上叠穿红色短夹克")
        for attempt in range(2):
            if attempt:
                art.redraw_group(self.q, "p", key, "调整夹克剪裁")
            with self.assertRaises(costume.CostumeMismatch):
                self.prompt(group, dict(review, outfit="衬衣上叠穿蓝色短夹克"))
            generation = self.prompt(group, review)
            self.assertIn("red jacket", generation["prompt"])
            self.assertNotIn("blue gown", generation["prompt"])
        Image.new("RGB", (32, 24), "red").save(c.png)
        current = art.record_generation(self.q, "p", key, generation["generationId"], c.png)
        visible = "红色短夹克敞开露出衬衣"
        visual = dict(c.jacket_visual(), front=visible, colors={"夹克": "红色"})
        path = c.png.with_suffix(".json")
        write_record(path, dict(current, decision="approved", personId="one", observation=visible,
                     portraitSha256=hashlib.sha256((c.folder / "faces/one.png").read_bytes()).hexdigest(),
                     costumeObservation=visible, costumeVisual=visual))
        self.assertTrue(art.accept_artwork(self.q, "p", key, c.png, path, deliver_ready=False)["sha256"])

    def test_narrative_introduction_across_fields(self):
        for lead in ("When", "After"):
            with self.subTest(lead=lead):
                row = {"assetId": "v", "name": "Renée", "description": f"{lead} Émile arrives, he sits down.",
                       "character": {"wardrobe": "He must wear a green jacket. Renée must wear a pink gown."}}
                self.assertEqual(costume.source_garment_colors([row]), {"v": [["礼裙", "粉色"]]})
                row["name"] = "Émile"
                self.assertEqual(costume.source_garment_colors([row]), {"v": [["夹克", "绿色"]]})

    def test_subordinate_with_two_possible_wearers_preserves_sentence(self):
        line = "They must wear a green jacket."
        for asset in "AB":
            self.q.items[asset].update(name="Rowan", description="After Rowan meets Ellis, both take a seat.")
            self.q.items[asset]["character"]["wardrobe"] = line
        group = self.studio.prepare()[0]
        with self.assertRaisesRegex(ValueError, line):
            self.prompt(group, self.studio.costume(group))
        self.assertFalse((self.studio.folder / "prompts" / group["inputId"] / "current-generation.json").exists())

    def test_uncertain_possessive_is_not_a_colour_instruction(self):
        line = "She adjusts his red jacket."
        member = {"assetId": "q", "name": "Marin", "description": "When Marin meets Jules, both pause.",
                  "character": {"wardrobe": line}}
        kept, unclear = costume.wardrobe_member(member)
        self.assertEqual(unclear, [line])
        self.assertNotIn("red jacket", kept["character"]["wardrobe"])
        self.assertEqual(costume.source_garment_colors([member]), {})

    def test_other_wearer_continues_into_wardrobe_field(self):
        self.check_pronoun_look("Alice", "Bob must wear a red jacket.", "He must wear a red gown.",
                                "blue", "蓝色", {})

    def test_other_wearer_then_self_with_different_names_and_colour(self):
        self.check_pronoun_look("Renée", "Émile straightens his cuffs.", "They must wear a red gown. Renée must wear a green gown without a belt.",
                                "green", "绿色", {"礼裙": "绿色"})

    def test_single_person_without_belt_reaches_acceptance(self):
        self.check_pronoun_look("Maya", "Maya enters London. She must wear a blue gown without a belt.",
                                "", "blue", "蓝色", {"礼裙": "蓝色"})

    def test_one_person_multiple_pieces_reaches_acceptance(self):
        self.check_pronoun_look("Lin", "Lin arrives. They must wear a green gown and a red jacket.",
                                "", "green", "绿色", {"礼裙": "绿色", "夹克": "红色"})

    def test_uncertain_cross_field_sentence_is_reported_at_prompt_entry(self):
        line = "They must wear a red gown."
        for asset in "AB":
            self.q.items[asset].update(name="Ellis", description="Robin meets Ellis.")
            self.q.items[asset]["character"]["outfit"] = line
        group = self.studio.prepare()[0]
        with self.assertRaisesRegex(ValueError, line):
            self.prompt(group, self.studio.costume(group))
        self.assertFalse((self.studio.folder / "prompts" / group["inputId"] / "current-generation.json").exists())

