import io
import re
from pathlib import Path
import sqlite3
import tempfile
from threading import Event
import time
import unittest

from PIL import Image
from werkzeug.security import generate_password_hash

from review_web.app import create_app
from review_web.tracking import reconcile_open
from review_web.platform import CatalogCache, CatalogLoading, catalog


class Fixture:
    def __init__(self):
        self.rows = [{"assetId": str(i), "name": f"角色{i}", "type": "character", "episodeNumber": i+1,
            "linkGroupId": "g" if i < 2 else None, "sourceImage": {"variantId": f"s{i}", "url": f"source{i}"},
            "primaryImage": {"variantId": "adopted", "url": f"/api/local-media?key=projects/A/assets/{i}/variants/chosen.png"}} for i in range(30)]
        buffer = io.BytesIO()
        Image.new("RGB",(512,400)).save(buffer,"PNG")
        self.png = buffer.getvalue()
        self.fail = 0

    def assets(self,p,refresh=False,*,require_fresh=False):
        return catalog(self.rows)

    def projects(self):
        return {"A":"自动剧","B":"关联剧"}

    def repaint_times(self):
        return {}

    def review_metadata(self,p):
        return {}

    def receipt_image(self,project,row):
        return None

    def detail(self,p,a):
        row=self.rows[int(a)]
        members=[{"assetId":x["assetId"],"name":x["name"]} for x in self.rows
                 if row["linkGroupId"] and x["linkGroupId"]==row["linkGroupId"] and x["assetId"]!=a]
        return dict(row,candidates=[{"url":"wrong"}],linkGroupMembers=members)

    def download(self,url):
        if self.fail:
            self.fail -= 1
            return b""
        return self.png


class ReviewTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.up = Fixture()
        self.app = create_app(self.folder,self.up)
        self.client = self.app.test_client()
        self.db = sqlite3.connect(self.folder/"review.sqlite3")
        self.addCleanup(self.db.close)
        with self.db:
            for id,name,admin in [(1,"admin",1),(2,"one",0),(3,"two",0)]:
                self.db.execute("INSERT INTO users VALUES(?,?,?,?)",(id,name,generate_password_hash("test-password"),admin))
            self.db.executemany("INSERT INTO grants VALUES(?,?,'自动剧')",[(2,"A"),(3,"A")])
        self.as_user(2)

    def as_user(self,uid):
        with self.client.session_transaction() as s:
            s.update(uid=uid,csrf="test")

    def send(self,decision="pass",note="",version=None):
        v = self.up.assets("A")["0"]["version"] if version is None else version
        return self.client.post("/p/A/a/0",data=dict(csrf="test",version=v,decision=decision,note=note))

    def test_permissions_all_routes_and_revoke_cached_picture(self):
        v=self.up.assets("A")["0"]["version"]
        for route in ["/p/B","/p/B/a/0","/p/B/opinions",f"/p/B/image/0/{v}/adopted","/admin"]:
            self.assertEqual(self.client.get(route).status_code,403)
        path=f"/p/A/image/0/{v}/source?thumb=1"
        with self.client.get(path) as res:
            self.assertEqual(res.status_code,200)
            etag = res.headers["ETag"]
            with Image.open(io.BytesIO(res.data)) as img: self.assertLessEqual(img.width,480)
        with self.client.get(path,headers={"If-None-Match":etag}) as unchanged:
            self.assertEqual(unchanged.status_code,304)
        self.as_user(1)
        self.assertEqual(self.client.post("/admin",data=dict(csrf="test",action="revoke",uid=2,project="A")).status_code,302)
        self.as_user(2)
        self.assertEqual(self.client.get(path,headers={"If-None-Match":etag}).status_code,403)
        self.assertEqual(self.send().status_code,403)

    def test_history_and_disagreement(self):
        v=self.up.assets("A")["0"]["version"]
        self.assertEqual(self.send("changes"," ").status_code,400)
        self.assertEqual(self.send("changes","换外套").status_code,302)
        self.as_user(3)
        self.assertEqual(self.send().status_code,302)
        self.assertIn("换外套",self.client.get("/p/A/opinions").text)
        self.up.rows[1]["linkGroupId"]=None
        self.assertEqual(self.send(version=v).status_code,409)
        self.assertNotIn("换外套",self.client.get("/p/A/opinions").text)
        self.assertIn("换外套",self.client.get("/p/A/opinions?all=1").text)
        with self.client.get(f"/p/A/image/0/{v}/adopted") as old:
            self.assertEqual(old.status_code,200)
        self.assertIn("角色0",self.client.get("/p/A?state=待复核").text)

    def test_paging_filter_navigation_missing_and_retry(self):
        self.assertEqual(self.client.get("/p/A").text.count('class="cardlink"'),24)
        self.assertEqual(self.client.get("/p/A?page=2").text.count('class="cardlink"'),6)
        self.assertIn("角色1",self.client.get("/p/A?episode=2").text)
        self.assertIn("/p/A/a/1",self.send().location)
        self.up.rows[0]["primaryImage"]=None
        self.assertEqual(self.client.get("/p/A/a/0").status_code,404)
        self.up.fail=1
        v=self.up.assets("A")["2"]["version"]
        with self.client.get(f"/p/A/image/2/{v}/source?thumb=1") as res:
            self.assertEqual(res.status_code,200)

    def test_associated_assets_across_pages_and_episodes(self):
        self.up.rows[-1]["linkGroupId"] = "g"
        self.up.rows[2]["name"] = self.up.rows[0]["name"]
        for i in (1,2,29):
            self.up.rows[i]["primaryImage"] = self.up.rows[0]["primaryImage"].copy()
        first = self.client.get("/p/A").text
        self.assertIn("共 27 项已替换资产",first)
        self.assertIn("共 4 集",first)
        self.assertEqual(first.count("<h3>角色0</h3>"),1)
        self.assertNotIn("<h3>角色29</h3>",self.client.get("/p/A?page=2").text)
        self.assertIn("角色29",self.client.get("/p/A/a/0").text)
        self.assertIn("角色29",self.client.get("/p/A?episode=30").text)
        self.send("changes","统一发色")
        state = self.client.get("/p/A?state=需修改").text
        self.assertEqual(state.count('class="cardlink"'),1)
        self.assertIn("统一发色",self.client.get("/p/A/opinions").text)

    def test_unlinked_recurring_names_distinct_pictures_and_next(self):
        for row in self.up.rows:
            row["linkGroupId"] = None
        self.up.rows[0]["name"] = "林小曼"
        self.up.rows[27].update(name="林小曼",primaryImage={"url":"/api/local-media?key=projects/A/assets/27/variants/dress.png","variantId":"new-outfit"})
        self.up.rows[28].update(name="林小曼",type="scene")
        self.up.rows[29].update(name="林小曼-变体1")
        page1 = self.client.get("/p/A").text
        both = page1 + self.client.get("/p/A?page=2").text
        self.assertEqual(both.count("<h3>林小曼</h3>"),1)  # scene
        self.assertEqual(both.count("<h3>林小曼 · 造型 "),2)
        self.assertEqual(both.count("<h3>林小曼-变体1</h3>"),1)
        self.assertNotIn("2 张采用图",page1)
        self.assertNotIn("/p/A/a/27",self.client.get("/p/A/a/0").text)
        self.assertIn("/p/A/a/1",self.send().location)
        pending=self.client.get("/p/A?state=待审核&episode=28").text
        self.assertIn("<h3>林小曼 · 造型 2</h3>",pending)
        self.assertNotIn("造型 1",pending)
        self.assertIn("<h3>林小曼 · 造型 1</h3>",self.client.get("/p/A?state=已通过").text)
        v = self.up.assets("A")["27"]["version"]
        self.client.post("/p/A/a/27",data=dict(csrf="test",version=v,decision="pass"))
        self.assertEqual(self.client.get("/p/A?state=已通过").text.count("<h3>林小曼 · 造型 "),2)

    def test_shared_upload_across_asset_paths_and_different_outfits_in_one_link(self):
        from review_web.grouping import ReviewCards
        from urllib.parse import quote
        for i, row in enumerate(self.up.rows[:4]):
            digest = ("a" if i < 2 else "b") * 64
            path = f"users/u/projects/A/assets/{i}/variants/{digest}.png"
            row.update(name="念念", linkGroupId="same-person", primaryImage={
                "variantId":str(i), "url":"/api/local-media?key=" + quote(path, safe="")})
        rows = catalog(self.up.rows[:4])
        rows["1"]["adopted"].update(url="/api/media/proxy",objectKey="users/u/projects/A/assets/1/variants/"+"a"*64+".png")
        cards = ReviewCards(rows,{("0","0"):(("run","念念"),"a"*64)})
        self.assertEqual(cards.keys["0"],cards.keys["1"])
        self.assertEqual(cards.keys["2"],cards.keys["3"])
        self.assertNotEqual(cards.keys["0"],cards.keys["2"])
        states = {aid:"待审核" for aid in rows}
        states["0"] = "需修改"
        visible, counts = cards.listing(states,{})
        self.assertEqual([(r["episode_count"],r["picture_count"]) for r in visible],[(2,1),(2,1)])
        self.assertEqual(counts,{"需修改":1,"待审核":1})

    def test_verified_identities_separate_ambiguous_alias_and_share_delivered_picture(self):
        from review_web.grouping import ReviewCards
        for i,name in enumerate(["小曼","小曼","女主","一宁","一宁","女主","女主"]):
            self.up.rows[i].update(name=name,linkGroupId=None,primaryImage={"url":str(i),"variantId":str(i)})
        rows=catalog(self.up.rows[:7])
        meta={(str(i),str(i)):(("run","lin" if i<3 else "song"),"digest") for i in range(6)}
        cards=ReviewCards(rows,meta)
        self.assertEqual(len(cards.order),3)
        self.assertEqual(cards.keys["0"],cards.keys["2"])
        self.assertEqual(cards.keys["3"],cards.keys["5"])
        self.assertNotEqual(cards.keys["0"],cards.keys["6"])
        states = {aid:"待审核" for aid in rows}
        states["2"]="已通过"
        hits,_=cards.listing(states,{})
        self.assertEqual([(r["card_name"],r["display_status"]) for r in hits],
                         [("小曼","已通过"),("一宁","待审核"),("女主","待审核")])
        self.assertEqual(cards.pictures["0"],cards.pictures["2"])
        self.up.rows[0]["primaryImage"]={"url":"changed","variantId":"replacement"}
        changed=ReviewCards(catalog(self.up.rows[:7]),meta)
        self.assertNotEqual(changed.pictures["0"],changed.pictures["2"])

    def test_manual_groups_with_recurring_name_and_distinct_episode_aliases(self):
        from review_web.grouping import ReviewCards
        labels = ["楚墨","男主","楚墨","楚先生","楚先生","楚墨"]
        for i,name in enumerate(labels):
            self.up.rows[i].update(name=name,linkGroupId=("g1","g1","g2","g2",None,None)[i],
                primaryImage={"variantId":str(i),"url":"/api/local-media?key=same-file"})
        rows = catalog(self.up.rows[:len(labels)])
        cards = ReviewCards(rows,{})
        states = {aid:("已通过" if aid=="2" else "待审核") for aid in rows}
        hits,counts = cards.listing(states,{"episode":"5"})
        self.assertEqual(len(cards.order),1)
        self.assertEqual((hits[0]["card_name"],hits[0]["id"],hits[0]["episode_count"]),("楚墨","4",6))
        self.assertEqual((counts["已通过"],hits[0]["picture_count"]),(1,1))

    def test_only_current_replacements_in_list_details_counts_and_next(self):
        self.up.rows = self.up.rows[:6]
        self.up.rows[1]["primaryImage"] = None
        self.up.rows[2]["primaryImage"] = dict(self.up.rows[2]["sourceImage"])
        self.up.rows[3].update(repaintState="confirmed",primaryImage={"variantId":"default",
            "url":"/api/local-media?key=projects/A/generations/job/0.png"})
        self.up.rows[4].update(repaintState="none",sourceImage=None)
        self.up.rows[5]["primaryImage"] = {"variantId":"delivered","url":"/api/media/image"}
        self.up.review_metadata = lambda p:{("5","delivered"):(None,"sha")}
        page = self.client.get("/p/A?page=3").text
        self.assertIn("共 3 项已替换资产",page)
        self.assertEqual(page.count('class="cardlink"'),3)
        self.assertEqual(page.count('class="photo-open"'),5)
        for aid in "123":
            self.assertNotIn(f"<h3>角色{aid}</h3>",page)
            self.assertNotIn(f'option value="{int(aid)+1}"',page)
            self.assertEqual(self.client.get("/p/A/a/"+aid).status_code,404)
        self.assertNotIn("各集原图",self.client.get("/p/A/a/0").text)
        self.assertTrue(self.send().location.endswith("/a/4"))
        self.up.rows = self.up.rows[1:4]
        self.assertIn("这部剧暂无已替换资产",self.client.get("/p/A").text)

    def test_filter_current_file_evidence_and_restore(self):
        from review_web.platform import ReviewMetadata, is_replaced
        meta = ReviewMetadata()
        original = {"id":"frame","url":"/api/local-media?key=projects/X/assets/Y/variants/same.png"}
        row = dict(id="x",source=original,adopted={"id":"copy","url":"/api/media/copy",
                   "objectKey":"projects/X/assets/Y/variants/same.png"})
        self.assertFalse(is_replaced(row,meta))
        generated = "projects/X/generations/job/0.png"
        row["adopted"]["objectKey"] = generated
        row["repaint_state"] = "none"
        self.assertTrue(is_replaced(row,meta))
        meta.baselines["x"].add(generated)
        self.assertFalse(is_replaced(row,meta))
        row["repaint_state"] = "confirmed"
        row["adopted"]["objectKey"] = generated.replace("job","other")
        self.assertTrue(is_replaced(row,meta))
        row["adopted"] = {"id":"copy","url":"/api/media/unknown"}
        self.assertFalse(is_replaced(row,meta))
        meta["x","copy"] = (None,"sha")
        self.assertTrue(is_replaced(row,meta))

    def test_confirmed_scene_render_without_receipt_is_reviewable_across_episodes(self):
        from review_web.platform import ReviewMetadata
        self.up.rows = self.up.rows[:6]
        key = "projects/A/generations/campus/hall.png"
        for row in self.up.rows:
            row.update(type="scene", name="大学阶梯教室", linkGroupId=None, repaintState="confirmed",
                       primaryImage={"variantId":"render","url":"/api/local-media?key="+key})
        self.up.rows[2].update(name="候选场景",repaintState="has-candidates")
        self.up.rows[3].update(name="未转绘场景",repaintState="none")
        self.up.rows[4]["primaryImage"] = self.up.rows[4]["sourceImage"]
        meta = ReviewMetadata()
        meta.baselines["5"].add(key)
        self.up.review_metadata = lambda project:meta
        page = self.client.get("/p/A?kind=scene").text
        self.assertIn("共 1 项已替换资产",page)
        self.assertIn("共 2 集",page)
        self.assertIn("<h3>大学阶梯教室</h3>",page)
        for aid in "2345":
            self.assertEqual(self.client.get("/p/A/a/"+aid).status_code,404)
        self.assertEqual(self.client.get("/p/A/a/0").status_code,200)
        version=self.up.assets("A")["0"]["version"]
        with self.client.get(f"/p/A/image/0/{version}/adopted?thumb=1") as result:
            self.assertEqual(result.status_code,200)
        self.assertEqual(self.send().status_code,302)
        approved=self.client.get("/p/A?kind=scene&state=已通过").text
        self.assertIn("<h3>大学阶梯教室</h3>",approved)

    def test_submission_rechecks_eligibility_when_picture_identifier_stays_same(self):
        detail = self.up.detail
        def reverted(project,aid):
            row=detail(project,aid)
            row["primaryImage"] = dict(row["primaryImage"],url="/api/local-media?key=projects/A/generations/old/0.png")
            return row
        self.up.detail = reverted
        self.assertEqual(self.send().status_code,409)
        self.assertEqual(self.db.execute("SELECT count(*) FROM reviews").fetchone()[0],0)

    def test_inline_review_reason_next_picture_and_safe_retry(self):
        self.up.rows=self.up.rows[:3]
        self.up.rows[2]["type"]="scene"
        url="/p/A/a/0?kind=character&page=1"
        listing="/p/A?kind=character"
        self.assertIn('id="reject-review"',self.client.get(listing).text)
        data=dict(origin="list",previous=0,csrf="test",version=self.up.assets("A")["0"]["version"],
                  decision="changes",note="  ")
        headers={"X-Review-List":"1"}
        self.assertEqual(self.client.post(url,data=data,headers=headers).status_code,400)
        data["note"]="外套和原图太像"
        for _ in range(2):
            self.assertEqual(self.client.post(url,data=data,headers=headers).status_code,204)
        self.assertEqual(self.db.execute("SELECT count(*) FROM reviews").fetchone()[0],1)
        self.assertIn("外套和原图太像",self.client.get("/p/A/opinions").text)
        page=self.client.get(listing).text
        self.assertIn('action="/p/A/a/1?kind=character"',page)
        self.assertEqual(page.count('class="cardlink"'),2)
        self.assertIn('data-rejected="1"',page)
        self.assertIn('action="/p/A/a/0?',self.client.get(listing+"&state=需修改").text)
        data.update(decision="pass",note="")
        self.assertEqual(self.client.post(url,data=data,headers=headers).status_code,409)
        data["previous"]=self.db.execute("SELECT max(id) FROM reviews").fetchone()[0]
        result=self.client.post(url,data=data)
        self.assertEqual(result.status_code,303)
        self.assertIn("/p/A?kind=character&page=1",result.location)
        self.assertNotIn("外套和原图太像",self.client.get("/p/A/opinions").text)

    def test_approval_stamp_and_button_follow_picture_version_and_reviewer(self):
        self.up.rows=self.up.rows[:2]
        data=dict(origin="list", previous=0, csrf="test", version=self.up.assets("A")["0"]["version"],
                  decision="pass", note="")
        def post():
            return self.client.post("/p/A/a/0",data=data,headers={"X-Review-List":"1"})
        passed=post()
        self.assertEqual(passed.headers["X-Picture-Approved"],"1")
        self.assertIn('data-approved="0"',self.client.get("/p/A").text)  # next outfit
        first="/p/A?episode=1"
        self.assertIn('disabled>已通过</button>',self.client.get(first).text)
        self.as_user(3)
        other=self.client.get(first).text
        self.assertIn('data-approved="1"',other)
        self.assertIn('>确认通过</button>',other)
        data.update(decision="changes",note="请修改")
        self.assertEqual(post().headers["X-Picture-Approved"],"0")
        self.as_user(2)
        mixed=self.client.get(first).text
        self.assertIn('data-approved="0"',mixed)
        self.assertIn('disabled>我已通过</button>',mixed)
        self.up.rows[0]["primaryImage"]["variantId"]="replacement-v2"
        fresh=self.client.get(first).text
        self.assertIn('data-approved="0"',fresh)
        self.assertIn('data-my-pass="0"',fresh)
        self.assertIn('>通过</button>',fresh)

    def test_return_reasons_in_cards_follow_shared_picture_version_and_each_reviewer(self):
        self.up.rows=self.up.rows[:3]
        self.up.rows[1]["primaryImage"]=self.up.rows[0]["primaryImage"].copy()
        self.up.rows[2]["linkGroupId"]="g"
        self.send("changes","已改过的旧意见")
        self.send("changes","请换外套\n袖口 <加宽>")
        self.as_user(3)
        data=dict(origin="list",previous=0,csrf="test",version=self.up.assets("A")["0"]["version"],
                  decision="changes",note="发型需要调整")
        headers={"X-Review-List":"2"}
        def post():
            response=self.client.post("/p/A/a/0",data=data,headers=headers)
            self.assertEqual(response.status_code,200)
            return response.get_json()
        result=post()
        self.assertEqual(result["status"],"需修改")
        self.assertEqual(result["reasons"],[dict(reviewer="two",note="发型需要调整"),
                                            dict(reviewer="one",note="请换外套\n袖口 <加宽>")])
        listing=self.client.get("/p/A?episode=2").text  # same picture in a different episode
        self.assertIn('data-rejected="1"',listing)
        self.assertIn('请换外套\n袖口 &lt;加宽&gt;',listing)
        self.assertIn("发型需要调整",listing)
        self.assertNotIn("已改过的旧意见",listing)
        next_card=self.client.get("/p/A").text
        self.assertIn('data-rejected="0"',next_card)
        self.assertEqual(next_card.count('class="cardlink"'),2)
        self.assertIn('data-rejected="1"',next_card)
        different=self.client.get("/p/A?episode=3").text
        self.assertNotIn("发型需要调整",different)
        data.update(previous=result["previous"],decision="pass",note="")
        still_returned=post()
        self.assertEqual(still_returned["status"],"需修改")
        self.assertEqual(still_returned["reasons"],result["reasons"][1:])
        self.assertNotIn("发型需要调整",self.client.get("/p/A?state=需修改").text)
        self.up.rows[0]["primaryImage"] = dict(variantId="new-version",
            url="/api/local-media?key=projects/A/assets/0/variants/changed.png")
        self.assertNotIn("请换外套",self.client.get("/p/A?episode=1").text)
        self.assertIn("请换外套",self.client.get("/p/A?episode=2").text)
        data["version"]=self.up.assets("A")["0"]["version"]
        data["previous"]=0
        self.assertEqual(post()["reasons"],[])
        self.assertIn('data-rejected="0"',self.client.get("/p/A?episode=1").text)

    def test_shared_review_in_a_hundred_episode_lists_details_and_admin(self):
        self.up.rows = [
            dict(assetId=str(i), name="顾念", type="character", episodeNumber=i+1, linkGroupId="coat",
                 sourceImage=dict(variantId=f"s{i}",url=f"source{i}"),
                 primaryImage=dict(variantId=f"v{i}",
                     url=f"/api/local-media?key=projects/A/assets/{i}/variants/{'a'*64}.png"))
            for i in range(100)]
        self.assertEqual(self.send("changes","请调整斗篷袖口").status_code,302)
        all_episodes = self.client.get("/p/A").text
        self.assertEqual(all_episodes.count('class="cardlink"'),1)
        self.assertEqual(all_episodes.count("请调整斗篷袖口"),1)
        for i in range(100):
            with self.subTest(episode=i+1):
                params = f"?episode={i+1}&kind=character"
                page = self.client.get("/p/A"+params).text
                self.assertIn('<span>需修改</span><b>1</b>',page)
                self.assertIn('data-rejected="1"',page)
                self.assertIn("请调整斗篷袖口",page)
                detail = self.client.get(f"/p/A/a/{i}"+params).text
                self.assertIn('<span data-picture-status>需修改</span>',detail)
                self.assertIn('第 1–100 集共用',detail)
                self.assertIn('<p>请调整斗篷袖口</p></li>',detail)
                self.assertRegex(detail,fr'/p/A/image/{i}/[0-9a-f]+/source')
        self.as_user(1)
        manifest = self.client.get("/admin/rework/A/manifest").get_json()
        self.assertEqual(manifest["count"],1)
        self.assertEqual(manifest["text"].count("请调整斗篷袖口"),1)
        self.assertEqual(manifest["text"].count("assetId="),100)
        self.as_user(2)
        version = self.up.assets("A")["99"]["version"]
        form = dict(csrf="test",version=version,previous=0,decision="pass",origin="list")
        self.assertEqual(self.client.post("/p/A/a/99",data=form).status_code,409)
        form.update(previous=1,decision="changes",note="请调整斗篷袖口")
        self.assertEqual(self.client.post("/p/A/a/99",data=form).status_code,303)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM reviews").fetchone()[0],1)
        form.update(decision="pass",note="")
        self.assertEqual(self.client.post("/p/A/a/99",data=form).status_code,303)
        self.assertIn('<span data-picture-status>已通过</span>',self.client.get("/p/A/a/0").text)
        self.assertNotIn("请调整斗篷袖口",self.client.get("/p/A/opinions").text)
        self.as_user(1)
        self.assertEqual(self.client.get("/admin/rework/A/manifest").get_json()["count"],0)

    def test_episode_counts_outfits_sources_and_next_review_stay_in_scope(self):
        self.up.rows = self.up.rows[:5]
        for i,row in enumerate(self.up.rows):
            row.update(name="顾念", episodeNumber=(30,45,45,45,31)[i], linkGroupId=None)
            if i in (1,2):
                row["primaryImage"] = self.up.rows[0]["primaryImage"].copy()
        self.up.rows[4]["type"] = "scene"
        self.send("changes","斗篷领口")
        params = "?episode=45&kind=character"
        page = self.client.get("/p/A"+params).text
        self.assertIn("第 45 集 · 共 2 项已替换资产",page)
        self.assertIn("<span>需修改</span><b>1</b>",page)
        self.assertIn("<span>待审核</span><b>1</b>",page)
        self.assertIn('state=%E9%9C%80%E4%BF%AE%E6%94%B9&amp;episode=45&amp;kind=character',page)
        detail = self.client.get("/p/A/a/1"+params).text
        self.assertIn('href="/p/A/a/2?episode=45&amp;kind=character"',detail)
        self.assertNotIn('href="/p/A/a/0?',detail)
        self.assertNotIn('斗篷领口',self.client.get("/p/A/a/3"+params).text)
        empty = self.client.get("/p/A?episode=45&kind=scene").text
        self.assertIn("共 0 项已替换资产",empty)
        self.as_user(3)
        def approve(i):
            return self.client.post(f"/p/A/a/{i}"+params,data=dict(csrf="test",decision="pass",
                previous=0,version=self.up.assets("A")[str(i)]["version"])).location
        self.assertEqual(approve(1),"/p/A/a/3"+params)
        self.assertEqual(approve(3),"/p/A"+params)

    def test_scene_and_prop_share_uploaded_picture_within_their_own_type(self):
        self.up.rows = self.up.rows[:4]
        for i,row in enumerate(self.up.rows):
            kind = "scene" if i < 2 else "prop"
            row.update(name="大厅",type=kind,linkGroupId=None,
                       primaryImage={"variantId":str(i),"url":
                           f"/api/local-media?key=projects/A/assets/{i}/variants/{'b'*64}.png"})
        self.send("changes","修改灯光")
        for i in (0,1):
            self.assertIn("<p>修改灯光</p></li>",self.client.get(f"/p/A/a/{i}").text)
        self.assertIn("<span data-picture-status>待审核</span>",self.client.get("/p/A/a/2").text)
        self.client.post("/p/A/a/2",data=dict(csrf="test",decision="pass",version=self.up.assets("A")["2"]["version"]))
        self.assertIn("<span data-picture-status>已通过</span>",self.client.get("/p/A/a/3").text)

    def test_shared_rejection_survives_partial_replacement_and_new_image_recheck(self):
        self.up.rows = self.up.rows[:2]
        self.up.rows[1]["primaryImage"] = self.up.rows[0]["primaryImage"].copy()
        self.send("changes","原造型需改")
        self.up.rows[0]["primaryImage"] = dict(variantId="new",url="/api/local-media?key=projects/A/assets/0/variants/new.png")
        original = self.client.get("/p/A/a/1").text
        updated = self.client.get("/p/A/a/0").text
        self.assertIn('<span data-picture-status>需修改</span>',original)
        self.assertIn('<p>原造型需改</p></li>',original)
        self.assertIn('<span data-picture-status>待复核</span>',updated)
        self.assertNotIn('class="return-reasons"',updated)
        self.as_user(1)
        self.assertIn("1 张待修改 · 1 张待复核",self.client.get("/admin/rework?project=A").text)

    def test_slow_image_does_not_hold_web_request(self):
        release,started = Event(),Event()
        downloads = []
        def download(url):
            downloads.append(url)
            started.set()
            release.wait(5)
            return self.up.png
        self.up.download = download
        v = self.up.assets("A")["0"]["version"]
        url = f"/p/A/image/0/{v}/source?thumb=1"
        headers = {"Prefer":"respond-async"}
        try:
            self.assertEqual(self.client.get(url,headers=headers).status_code,202)
            self.assertTrue(started.wait(1))
            self.assertEqual(self.client.get(url,headers=headers).status_code,202)
            self.assertEqual(self.client.get("/p/A").status_code,200)
        finally:
            release.set()
        until = time.monotonic()+5
        while time.monotonic()<until:
            with self.client.get(url,headers=headers) as response:
                if response.status_code==200:
                    self.assertEqual(response.mimetype,"image/webp")
                    break
            time.sleep(0.02)
        else:
            self.fail("thumbnail was never served")
        self.assertEqual(downloads,["source0"])

    def test_direct_mode_only_redirects_and_keeps_versioned_urls(self):
        from review_web.platform import Platform
        from types import SimpleNamespace
        folder = self.folder/"direct"
        self.up.hosts = {"images.example"}
        self.up.queue = SimpleNamespace(base="https://images.example/api/open/v1")
        self.up.media_url = Platform.media_url.__get__(self.up)
        self.up.download = self.up.receipt_image = lambda *args: self.fail("downloaded an image")
        self.up.rows[0]["primaryImage"]["thumbnailUrl"] = "https://images.example/small/0"
        app = create_app(folder,self.up,direct_images=True)
        with sqlite3.connect(folder/"review.sqlite3") as db:
            self.addCleanup(db.close)
            db.execute("INSERT INTO users VALUES(1,'fixture','-',1)")
        client = app.test_client()
        with client.session_transaction() as sess:
            sess.update(uid=1,csrf="ok")
        version = self.up.assets("A")["0"]["version"]
        path = f"/p/A/image/0/{version}/adopted"
        page = client.get("/p/A")
        self.assertIn("data-direct",page.text)
        self.assertIn("https://images.example",page.headers["Content-Security-Policy"])
        self.assertEqual(client.get(path+"?thumb=1").location,"https://images.example/small/0")
        original = client.get(path).location
        self.assertTrue(original.startswith("https://images.example/api/local-media?"))
        self.assertEqual(client.post("/p/A/a/0",data=dict(csrf="ok",version=version,decision="pass")).status_code,302)
        self.up.rows[0]["primaryImage"] = {"variantId":"changed","url":"https://untrusted.example/new"}
        self.assertEqual(client.get(path).location,original)
        self.assertIsNone(self.up.media_url(self.up.rows[0]["primaryImage"]))
        self.assertIsNone(self.up.media_url({"url":"data:image/png;base64,AAAA"}))
        self.assertFalse((folder/"images").exists())
        self.assertEqual(app.test_client().get(path).status_code,403)

    def test_admin_rework_exports_whole_selected_drama_and_current_pictures(self):
        self.up.rows[1]["primaryImage"] = self.up.rows[0]["primaryImage"]
        self.up.rows[2].update(linkGroupId="g", name="换装")
        self.up.rows[3]["type"] = "scene"
        self.up.rows[4]["type"] = "prop"
        rows = self.up.assets("A")
        def log(p, aid, uid, note, decision="changes", version=None):
            with self.db:
                self.db.execute("""INSERT INTO reviews(project,asset,version,uid,decision,note,snapshot)
                    VALUES(?,?,?,?,?,?,'{}')""", (p,aid,version or rows[aid]["version"],uid,decision,note))
        log("A","0",2,"已被修订")
        log("A","0",2,"长相不符合气质")
        log("A","1",3,"保留意见\n另一行")
        for aid in map(str,range(2,27)):
            log("A",aid,2,f"修改意见-{aid}。")
        log("A","27",2,"已经通过")
        log("A","27",2,"","pass")
        log("A","28",2,"旧版本",version="old-version")
        log("B","29",2,"另一部剧的意见")
        for path in ("/admin/rework","/admin/rework/A/manifest"):
            self.assertEqual(self.client.get(path).status_code,403)
        self.as_user(1)
        page = self.client.get("/admin/rework?project=A&page=2").text
        self.assertEqual(page.count('class="rework-card"'),12)
        self.assertIn("全部 26 张图",page)
        self.assertIn("27 条意见",page)
        self.assertIn("关联剧",page)
        data = self.client.get("/admin/rework/A/manifest").json
        self.assertEqual(data["count"],26)
        text = data["text"]
        self.assertIn("长相不符合气质",text)
        self.assertIn("保留意见\n另一行",text)
        self.assertIn("第 1、2 集",text)
        self.assertIn("assetId=1  variantId=adopted",text)
        self.assertIn("造型 2 · 角色 · 图 1 · 第 3 集",text)
        self.assertIn("修改意见-26。",text)
        self.assertIn("场景",text)
        self.assertIn("道具",text)
        for excluded in ("已被修订","旧版本","已经通过","另一部剧的意见"):
            self.assertNotIn(excluded,text)
        self.assertIn(data["digest"],page)
        self.up.rows[2]["primaryImage"] = self.up.rows[2]["sourceImage"]
        updated = self.client.get("/admin/rework/A/manifest").json
        self.assertEqual(updated["count"],25)
        self.assertNotIn("修改意见-2。",updated["text"])
        self.assertNotEqual(data["digest"],updated["digest"])
        log("B","29",2,"","pass")
        self.assertIn("这部剧暂无待修改图片",self.client.get("/admin/rework?project=B").text)
        self.assertEqual(self.client.get("/admin/rework/B/manifest").json["text"],"")
        self.assertEqual(self.client.get("/admin/rework/unknown/manifest").status_code,404)

    def test_handoff_receipt_partial_shared_manual_and_recheck(self):
        self.up.rows[1]["primaryImage"] = self.up.rows[0]["primaryImage"].copy()
        self.send("changes","上次的服装意见")
        self.as_user(1)
        path="/admin/rework/A/manifest"
        preview=self.client.get(path).json
        ticket=re.search(r"回执通知凭证：(\S+)",preview["text"])[1]
        headers={"Authorization":"Bearer "+ticket}
        data={"projectId":"A","assetId":"0","variantId":"new"}
        worker=self.app.test_client()
        def notice(payload=data):
            return worker.post("/api/rework/receipt",json=payload,headers=headers)
        self.assertEqual(notice().status_code,404)
        self.assertEqual(self.client.post(path,data={"digest":preview["digest"]}).status_code,403)
        self.assertEqual(self.client.post(path,data={"csrf":"test","digest":"old"}).status_code,409)
        for _ in range(2):
            self.assertEqual(self.client.post(path,data={"csrf":"test","digest":preview["digest"]}).json,preview)
        self.assertEqual(self.db.execute("select count(*) from rework_batches").fetchone()[0],1)
        self.assertEqual(self.db.execute("select count(*) from rework_members").fetchone()[0],2)
        self.assertEqual(worker.post("/api/rework/receipt",json=data).status_code,403)
        self.assertEqual(notice(dict(data,projectId="B")).status_code,404)
        self.assertEqual(notice(dict(data,assetId="9")).status_code,404)
        self.assertEqual(notice().status_code,409)
        self.up.rows[0]["sourceImage"]["variantId"]="changed-source-only"
        self.assertIn("1 张待修改 · 0 张待复核",self.client.get("/admin/rework").text)
        new={"variantId":"new","url":"/api/local-media?key=projects/A/assets/0/variants/new.png"}
        self.up.rows[0]["primaryImage"]=new
        self.assertTrue(notice().json["verified"])
        self.assertTrue(notice().json["verified"])
        self.assertIn("1 张待修改 · 1 张待复核",self.client.get("/admin/rework").text)
        self.up.rows[1]["primaryImage"]=new.copy()
        self.db.row_factory=sqlite3.Row
        reconcile_open(self.db,self.up)
        self.assertEqual(self.db.execute("select count(*) from rework_members where verified_variant='new'").fetchone()[0],2)
        page=self.client.get("/admin/rework?project=A&tab=recheck").text
        self.assertIn("0 张待修改 · 1 张待复核",page)
        self.assertIn("上次的服装意见",page)
        self.assertIn("复核通过",page)
        self.assertNotIn('id="copy-manifest"',page)
        def review(decision,note=""):
            return self.client.post("/p/A/a/0",data=dict(csrf="test",version=self.up.assets("A")["0"]["version"],
                      origin="list",back="rework",previous=0,decision=decision,note=note))
        self.assertEqual(review("changes","本轮的新意见").status_code,303)
        self.assertIn("1 张待修改 · 0 张待复核",self.client.get("/admin/rework").text)
        self.assertIn("本轮的新意见",self.client.get(path).json["text"])
        self.up.rows[0]["primaryImage"]=dict(new,variantId="newer",url=new["url"]+"2")
        self.up.rows[1]["primaryImage"]=self.up.rows[0]["primaryImage"].copy()
        self.assertEqual(review("pass").status_code,303)
        self.assertIn("0 张待修改 · 0 张待复核",self.client.get("/admin/rework").text)

    def test_admin_grant_login_and_csrf(self):
        self.as_user(1)
        self.assertEqual(self.client.get("/admin").status_code,200)
        self.assertEqual(self.client.post("/admin",data=dict(action="grant",uid=2,project="B")).status_code,403)
        self.client.post("/admin",data=dict(csrf="test",action="grant",uid=2,project="B"))
        self.client.post("/logout",data=dict(csrf="test"))
        self.client.get("/login")
        with self.client.session_transaction() as s: csrf=s["csrf"]
        res=self.client.post("/login",data=dict(name="one",password="test-password",csrf=csrf))
        self.assertEqual(res.status_code,302)
        self.assertEqual(self.client.get("/p/B").status_code,200)

    def test_separate_portals_and_user_first_assignment(self):
        self.assertEqual(self.client.get("/admin/users/new").status_code,403)
        self.assertNotIn("用户管理",self.client.get("/").text)
        with self.client.session_transaction() as s: s.clear()
        self.assertTrue(self.client.get("/admin").location.endswith("/admin/login"))
        self.client.get("/admin/login")
        with self.client.session_transaction() as s: csrf=s["csrf"]
        for name in ("one","admin"):
            res=self.client.post("/admin/login",data=dict(name=name,password="test-password",csrf=csrf))
            if name=="one":
                self.assertEqual(res.status_code,200)
                self.assertTrue(self.client.get("/admin").location.endswith("/admin/login"))
            else:
                self.assertTrue(res.location.endswith("/admin"))
        with self.client.session_transaction() as s: csrf=s["csrf"]
        res=self.client.post("/admin",data=dict(action="create",name="editor",password="test-password",csrf=csrf))
        uid=self.db.execute("SELECT id FROM users WHERE name='editor'").fetchone()[0]
        self.assertTrue(res.location.endswith(f"/admin/users/{uid}/projects"))
        page=self.client.get(res.location+"?q=关联").text
        self.assertIn("关联剧",page)
        self.client.post("/admin",data=dict(action="grant",uid=uid,project="B",csrf=csrf))
        self.as_user(uid)
        home=self.client.get("/").text
        self.assertIn("我的剧集",home)
        self.assertIn("关联剧",home)
        self.assertNotIn("自动剧",home)

    def test_project_picker_orders_then_filters_then_pages(self):
        import json
        from review_web.platform import repaint_times
        self.as_user(1)
        def dispatch(pid, run, **fields):
            f = self.folder/pid/"auto"/run/"dispatch.json"
            f.parent.mkdir(parents=True)
            f.write_text(json.dumps(fields),encoding="utf8")
        dispatch("B","old",finishedAt="2026-11-20T12:00:00Z")
        dispatch("B","new",completedAt="2026-11-27T15:00:00Z")
        dispatch("A","run",dispatchedAt="2026-11-27T22:00:00+08:00")
        self.up.repaint_times = lambda: repaint_times(self.folder)
        self.up.projects = lambda: dict(A="Moon Saga 1",B="Moon Saga 2",**{f"x{i}":f"Other {i}" for i in range(26)})
        url="/admin/users/2/projects"
        self.assertIn("添加剧集",self.client.get(url).text)
        self.assertNotIn("Moon Saga 2",self.client.get(url).text)
        self.db.execute("DELETE FROM grants WHERE uid=2")
        self.db.commit()
        html=self.client.get(url+"?pick=1").text
        self.assertLess(html.index("Moon Saga 2"),html.index("Moon Saga 1"))
        self.assertLess(html.index("Moon Saga 1"),html.index("暂无转绘时间"))
        self.assertIn("2026-11-27 23:00",html)
        self.assertIn("下一页",html)
        self.assertNotIn("Moon Saga 2",self.client.get(url+"?page=2").text)
        html=self.client.get(url,query_string={"q":"oOn sAg"}).text
        self.assertLess(html.index("Moon Saga 2"),html.index("Moon Saga 1"))
        self.assertNotIn("Other",html)
        res=self.client.post("/admin",data=dict(csrf="test",action="grant",uid=2,project="B",pick="1",q="saga"))
        html=self.client.get(res.location).text
        self.assertEqual(html.count("Moon Saga 2"),1)
        self.assertNotIn("Moon Saga 2",html.split("已分配剧集")[0])


class CatalogTests(unittest.TestCase):
    def test_cold_loading_warm_refresh_and_restart(self):
        with tempfile.TemporaryDirectory() as temp:
            cache = CatalogCache(temp)
            release, started = Event(), Event()
            calls = []
            def fetch():
                calls.append(True)
                started.set()
                release.wait(5)
                return {"entry":"first"}
            try:
                with self.assertRaises(CatalogLoading):
                    cache.get("key",300,fetch)
                self.assertTrue(started.wait(1))
                with self.assertRaises(CatalogLoading):
                    cache.get("key",300,fetch)
            finally:
                release.set()
                cache.pool.shutdown()
            self.assertEqual(calls,[True])
            restarted = CatalogCache(temp)
            release.clear()
            started.clear()
            try:
                self.assertEqual(restarted.get("key",300,fetch),{"entry":"first"})
                self.assertEqual(len(calls),1)
                self.assertEqual(restarted.get("key",0,fetch),{"entry":"first"})
                self.assertTrue(started.wait(1))
                self.assertEqual(restarted.get("key",0,fetch),{"entry":"first"})
                with self.assertRaises(CatalogLoading):
                    restarted.get("key",0,fetch,require_fresh=True)
            finally:
                release.set()
                restarted.pool.shutdown()
            self.assertEqual(len(calls),2)
