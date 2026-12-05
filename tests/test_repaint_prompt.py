import io
import hashlib
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch
from PIL import Image

from scripts import repaint_queue
from scripts.repaint_inputs import render_prompt


class PromptTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(patch.dict(repaint_queue.settings["test"], assigned_api_base="https://example.invalid"))
        self.queue = repaint_queue.Queue({"REPAINT_API_BASE_URL": "https://example.invalid",
                                          "REPAINT_API_KEY": "test", "REPAINT_ENVIRONMENT": "test"})
        self.queue.runs_dir = Path(tmp.name)
        self.folder = self.queue.workdir("p", "r")
        self.folder.mkdir(parents=True)
        self.item = {"type": "character", "assetId": "a", "memberIds": ["a", "b"], "done": False,
                     "inputUrl": "https://media.invalid/private-url", "description": "青年医师",
                     "episodeGenres": ["悬疑"], "effectiveEra": {"period": "上世纪九十年代"},
                     "character": {"age": "25岁", "form": "人形", "leadRole": "lead"}}
        detail = {"sourceStorySetting": "校园至职场", "targetCountry": "US", "targetLanguage": "en-US",
                  "repaintStyle": "写实转绘", "costumeLocalization": "localize", "sourceEra": {"period": "现代都市"},
                  "repaintTask": {"runId": "r", "status": 3, "sourceGenres": ["都市"], "items": [self.item]}}
        fetch = patch.object(self.queue, "request", return_value=detail)
        self.fetch = fetch.start()
        self.addCleanup(fetch.stop)
        self.snapshot = self.folder / "task-inputs.json"
        self.frame = self.queue.workdir("p").parent / "ward.png"
        Image.new("RGB", (24, 32)).save(self.frame)
        self.enterContext(patch("scripts.repaint_costume.media_digest",
                                return_value=hashlib.sha256(self.frame.read_bytes()).hexdigest()))
        self.costume = {"projectId": "p", "scopeId": "r", "assetId": "a", "source": "frame", "frameFile": self.frame.name,
                        "evidence": "诊室门口邻镜确认工装", "originalOutfit": "直筒工作服",
                        "constraints": "保留医师职业制服", "outfit": "束腰工作服",
                        "axis": "廓形", "before": "直筒", "after": "收腰", "visibleDifference": "腰侧收省清晰"}

    def test_task_inputs_to_cli_prompt_preserves_cast_and_story(self):
        self.snapshot.write_text(json.dumps(self.queue.task_inputs("p", "r")), encoding="utf8")
        design = self.folder / "design.txt"
        design.write_text("新演员颧下渐收、笑时眼尾舒展，站姿肩颈轻盈。", encoding="utf8")
        output = io.StringIO()
        review = self.folder / "costume.json"
        review.write_text(json.dumps(self.costume), encoding="utf8")
        args = ["queue", "--env", "test", "render-prompt", "p", "r", "a", str(design), "--costume-review", str(review)]
        with patch("sys.argv", args), patch.object(repaint_queue, "configuration"), \
                patch.object(repaint_queue, "Queue", return_value=self.queue), redirect_stdout(output):
            repaint_queue.main()
        prompt = output.getvalue()
        self.fetch.assert_called_once()
        for text in ("全剧题材：都市", "全剧故事背景：校园至职场", "本集题材：悬疑", "US", "en-US", "写实转绘",
                     "上世纪九十年代", "青年医师", "角色年龄：25岁", "按目标国家重新设计",
                     design.read_text(encoding="utf8"), "白底四视图", "腰侧收省清晰"):
            self.assertIn(text, prompt)
        self.assertNotIn("现代都市", prompt)
        self.assertNotIn("private-url", prompt)

    def test_legacy_snapshot_reads_new_context_without_rewriting_opening_evidence(self):
        old = json.dumps({"projectId": "p", "runId": "r", "items": [self.item]})
        self.snapshot.write_text(old, encoding="utf8")
        self.assertIn("校园至职场", self.queue.group_prompt("p", "r", "a", "本组设计", costume_review=self.costume))
        self.assertEqual(self.snapshot.read_text(encoding="utf8"), old)
        with self.assertRaises(ValueError):
            self.queue.group_prompt("p", "r", "b", "只给代表项出图")

    def test_legacy_prompts_require_new_costume_review_on_every_call(self):
        self.queue.group_prompt("p", "r", "a", "初稿", costume_review=self.costume)
        for review in (None, dict(self.costume, scopeId="old"), dict(self.costume, projectId="elsewhere"),
                       dict(self.costume, axis="配色", before="蓝", after="绿"),
                       dict(self.costume, after="直筒"), dict(self.costume, visibleDifference="  "),
                       dict(self.costume, frameFile="absent.png"), dict(self.costume, frameFile="../p2/ward.png"),
                       dict(self.costume, frameSha256="f" * 64)):
            with self.subTest(review=review), self.assertRaises(ValueError):
                self.queue.group_prompt("p", "r", "a", "重绘", costume_review=review)
        saved, = (self.folder / "prompts").glob("*.json")
        self.assertEqual(json.loads(saved.read_text())["costumeReview"],
                         dict(self.costume, frameSha256=hashlib.sha256(self.frame.read_bytes()).hexdigest()))

    def test_keep_and_text_fallback_require_their_own_evidence(self):
        review = {key: val for key, val in self.costume.items() if key not in ("axis", "before", "after", "visibleDifference")}
        with self.assertRaises(ValueError):
            self.queue.group_prompt("p", "r", "a", "初稿", costume_review=review)
        self.fetch.return_value["costumeLocalization"] = "keep"
        with self.assertRaisesRegex(ValueError, "指定保留"):
            self.queue.group_prompt("p", "r", "a", "初稿", costume_review=self.costume)
        review["outfit"] = "医师穿直筒工作服"
        self.assertIn("按项目要求保留", self.queue.group_prompt("p", "r", "a", "初稿", costume_review=review))
        self.fetch.return_value["costumeLocalization"] = "auto"
        review.update(source="description", evidence="医生身份来自资产简介")
        del review["originalOutfit"]
        del review["frameFile"]
        with self.assertRaisesRegex(ValueError, "lookupResult"):
            self.queue.group_prompt("p", "r", "a", "初稿", costume_review=review)
        review["lookupResult"] = "两处邻镜均被遮挡，无清晰衣着画面"
        self.assertIn("按资产文字", self.queue.group_prompt("p", "r", "a", "初稿", costume_review=review))
        with self.assertRaises(ValueError):
            self.queue.group_prompt("p", "r", "a", "重绘", costume_review=dict(review, before="直筒"))

    def test_costume_preflight_scope(self):
        self.item["character"]["form"] = "动物"
        self.assertIn("四视图", self.queue.group_prompt("p", "r", "a", "自然站姿"))
        self.item["character"]["form"] = "人形"
        self.queue.environment = "prod"
        self.assertIn("四视图", self.queue.group_prompt("p", "r", "a", "本组造型"))

    def test_scene_and_prop_keep_local_setting_and_omit_missing_metadata(self):
        scene = {"type": "scene", "description": "医院候诊走廊", "scene": {"indoor": "室内", "timeOfDay": "夜晚"}}
        prompt = render_prompt({"sourceGenres": [], "sourceStorySetting": None,
                                "sourceEra": {"period": "现代"}}, scene, "诊室门和候诊椅围绕主通道布置。")
        for text in ("医院候诊走廊", "室内", "夜晚", "16:9", "现代"):
            self.assertIn(text, prompt)
        self.assertNotIn("全剧故事背景：", prompt)
        self.assertNotIn("全剧题材：", prompt)
        prop = render_prompt({}, {"type": "prop"}, "中性背景下的一块怀表")
        self.assertIn("单件道具", prop)
        self.assertNotIn("白底四视图", prop)
        with self.assertRaises(ValueError):
            render_prompt({}, self.item, "  ")
