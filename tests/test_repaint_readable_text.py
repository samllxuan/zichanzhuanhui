import unittest

from scripts import repaint_readable_text as text
from scripts.repaint_inputs import render_group_prompt


class ReadableTextTests(unittest.TestCase):
    member = {"type":"prop", "description":"白纸上写着“欠债还钱！”", "effectiveEra":{"features":"简体中文标语"}}
    design = "有折痕的白纸，粗笔手写，正面完整入画"

    def plan(self, target, copy):
        return {"targetLanguage":target, "sourceReview":"核对原帧中的纸面文字", "languageReview":"核对催款用语",
                "texts":[{"placement":"正面", "sourceLanguage":"zh-CN", "sourceText":"欠债还钱！", "targetText":copy}]}

    def test_writing_system_and_original_copy(self):
        for target, copy in [("en-US","PAY UP!"), ("fr-CA","REMBOURSE-MOI !"), ("ar","سدّد دينك!"),
                             ("ja","借金を返せ！"), ("zh-Hans","欠债还钱！"), ("sr-Latn","Vrati dug!")]:
            with self.subTest(target=target):
                plan = text.check_plan(target, self.plan(target, copy), self.design, [self.member])
                prompt = render_group_prompt({"sourceStorySetting":"简体中文标语", "targetCountry":"CN"},
                                             [self.member], self.design, readable_text=text.direction(plan))
                self.assertIn(copy, prompt)
                self.assertNotIn("简体中文标语", prompt)
        for target, rendered in [("en-US","还我钱！"), ("ko","PAY UP!"), ("","PAY UP!")]:
            with self.subTest(target=target), self.assertRaises(ValueError):
                text.check_plan(target, self.plan(target, rendered), self.design, [self.member])
        plan = self.plan("fr", "PAY UP!")
        plan["texts"][0].update(sourceLanguage="en", sourceText="PAY UP!")
        with self.assertRaisesRegex(ValueError, "仍为原文"):
            text.check_plan("fr", plan, self.design, [])
        with self.assertRaisesRegex(ValueError, "引文"):
            text.check_plan("en-US", self.plan("en-US","PAY UP!"), '黑笔写“欠债”和“还钱”', [self.member])

    def test_empty_inventory_extras_and_wrong_or_illegible_letters(self):
        empty = {"sourceReview":"该镜头为无人庭院，无文字", "targetLanguage":"ko", "texts":[]}
        plan = text.check_plan("ko", empty, "庭院", [{"type":"scene"}])
        check = {"targetLanguage":"ko", "decision":"approved", "matchesLanguage":True, "legible":True,
                 "observation":"检查各墙面和门，没有文字", "observedTexts":{}, "extraReadableText":[]}
        text.check_visual(plan, check)
        with self.assertRaisesRegex(ValueError, "引文"):
            text.check_plan("ko", empty, self.design, [self.member])
        partial = self.plan("ko","돈을 갚아!")
        with self.assertRaisesRegex(ValueError, "引文"):
            text.check_plan("ko", partial, self.design, [self.member, {"description":"门旁另有“出口”"}])
        for change in [{"extraReadableText":["EXIT"]}, {"legible":False}, {"matchesLanguage":False}, {"observedTexts":{"门":"出口"}}]:
            with self.subTest(change=change), self.assertRaises(text.TextMismatch):
                text.check_visual(plan, dict(check, **change))
