import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from scripts import repaint_queue
from scripts.repaint_inputs import render_prompt


class PromptTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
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

    def test_task_inputs_to_cli_prompt_preserves_cast_and_story(self):
        self.snapshot.write_text(json.dumps(self.queue.task_inputs("p", "r")), encoding="utf8")
        design = self.folder / "design.txt"
        design.write_text("新演员颧下渐收、笑时眼尾舒展，站姿肩颈轻盈。", encoding="utf8")
        output = io.StringIO()
        args = ["queue", "--env", "test", "render-prompt", "p", "r", "a", str(design)]
        with patch("sys.argv", args), patch.object(repaint_queue, "configuration"), \
                patch.object(repaint_queue, "Queue", return_value=self.queue), redirect_stdout(output):
            repaint_queue.main()
        prompt = output.getvalue()
        self.fetch.assert_called_once()
        for text in ("全剧题材：都市", "全剧故事背景：校园至职场", "本集题材：悬疑", "US", "en-US", "写实转绘",
                     "上世纪九十年代", "青年医师", "角色年龄：25岁", "按目标国家重新设计",
                     design.read_text(encoding="utf8"), "白底四视图"):
            self.assertIn(text, prompt)
        self.assertNotIn("现代都市", prompt)
        self.assertNotIn("private-url", prompt)

    def test_legacy_snapshot_reads_new_context_without_rewriting_opening_evidence(self):
        old = json.dumps({"projectId": "p", "runId": "r", "items": [self.item]})
        self.snapshot.write_text(old, encoding="utf8")
        self.assertIn("校园至职场", self.queue.group_prompt("p", "r", "a", "本组设计"))
        self.assertEqual(self.snapshot.read_text(encoding="utf8"), old)
        with self.assertRaises(ValueError):
            self.queue.group_prompt("p", "r", "b", "只给代表项出图")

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
