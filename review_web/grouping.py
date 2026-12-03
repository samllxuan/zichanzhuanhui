"""Project-wide review cards. Platform asset IDs still address individual pictures and opinions."""
from collections import Counter, defaultdict
import re
import unicodedata
from urllib.parse import parse_qs, urlsplit

from .platform import media_object


UPLOAD_DIGEST = re.compile(r"(?:^|/)projects/[^/]+/assets/[^/]+/variants/([0-9a-f]{64})\.(?:png|jpe?g|webp)$", re.I)

def name_key(name):
    return " ".join(unicodedata.normalize("NFKC", name).casefold().split())


def picture_key(row, metadata):
    image = row["adopted"]
    if not image:
        return ("missing",)
    if metadata and metadata[1]:
        return ("sha256", metadata[1])
    # Identical uploads can be stored under each episode's asset ID for any kind.
    object_key = image.get("objectKey") or media_object(image["url"])
    match = UPLOAD_DIGEST.search(object_key)
    if match:
        return ("sha256", match[1].lower())
    url = urlsplit(image["url"])
    if url.path == "/api/local-media":
        key = parse_qs(url.query).get("key")
        if key and len(key) == 1:
            return ("media", url.netloc, key[0])
    if url.path.startswith("/api/media/") and not url.query:
        return ("media-path",url.netloc,url.path)
    return ("variant", image["id"])


class ReviewCards:
    def __init__(self, rows, metadata):
        self.groups = defaultdict(list)
        self.keys = {}
        self.pictures = {}
        self.names = {}
        # Keep explicit platform links together first. A generic alias such as 女主
        # must not join two different people transitively through their other aliases.
        linked = defaultdict(list)
        frequency = Counter()
        info = {}
        for aid, row in rows.items():
            image = row["adopted"]
            info[aid] = metadata.get((aid,image["id"])) if image else None
            self.pictures[aid] = picture_key(row, info[aid])
            linked[row["kind"], bool(row["group"]), row["group"] or aid].append(row)
            frequency[row["kind"],name_key(row["name"])] += 1

        identified = defaultdict(list)
        unidentified = []
        same_artwork = defaultdict(list)
        for members in linked.values():
            keys = {info[r["id"]][0] for r in members if info[r["id"]] and info[r["id"]][0]}
            pictures = {self.pictures[r["id"]] for r in members if r["adopted"]}
            if len(keys) == 1:
                identified[members[0]["kind"], keys.pop()].extend(members)
            elif not keys and len(pictures)==1 and next(iter(pictures))[0] in {"media","media-path","sha256"}:
                same_artwork[members[0]["kind"],pictures.pop()].extend(members)
            else:
                unidentified.append(members)
        unidentified.extend(same_artwork.values())

        def title(members, verified=False):
            counts = Counter(name_key(r["name"]) for r in members)
            kind = members[0]["kind"]
            def rank(row):
                name = name_key(row["name"])
                if verified:
                    return counts[name],frequency[kind,name]
                role_label = kind == "character" and (name in {"女主","男主","女配","男配","女主角","男主角"}
                    or name.endswith(("先生","小姐","女士","经理","总")))
                return not role_label, frequency[kind,name], counts[name]
            return max(members,key=rank)["name"]

        def add(key, members, label):
            self.groups[key].extend(members)
            self.names.setdefault(key,label)
            for member in members:
                self.keys[member["id"]] = key

        aliases = defaultdict(set)
        for (kind, identity), members in identified.items():
            key = ("identity",kind,identity)
            add(key,members,title(members,verified=True))
            for row in members:
                aliases[kind,name_key(row["name"])].add(key)
        singles = []
        linked_aliases = defaultdict(set)
        for members in unidentified:
            if len(members)==1 and not members[0]["group"]:
                singles.append(members[0])
                continue
            label = title(members)
            kind, name = members[0]["kind"], name_key(label)
            known = aliases[kind,name]
            key = next(iter(known)) if len(known)==1 else ("name",kind,name)
            add(key,members,label)
            for row in members:
                linked_aliases[kind,name_key(row["name"])].add(key)
        for row in singles:
            kind, name = row["kind"], name_key(row["name"])
            known = aliases[kind,name] | linked_aliases[kind,name]
            key = next(iter(known)) if len(known)==1 else ("name",kind,name)
            add(key,[row],row["name"])
        # Preserve the platform's first-appearance order across pagination.
        self.order = list(dict.fromkeys(self.keys[aid] for aid in rows))
        # Separate recorded identities can have the same on-screen description.
        # Label those cards with a distinguishing alias or their first episode.
        titles = defaultdict(list)
        for key in self.order:
            titles[key[1],name_key(self.names[key])].append(key)
        for matches in titles.values():
            if len(matches) < 2:
                continue
            used = Counter(n for key in matches for n in {name_key(r["name"]) for r in self.groups[key]})
            for key in matches:
                members = self.groups[key]
                hint = next((r["name"] for r in members if used[name_key(r["name"])]==1),None)
                if not hint:
                    episode = min((r["episode"] for r in members if r["episode"] is not None), default=None)
                    hint = f"首次出现于第 {episode} 集" if episode is not None else None
                if hint:
                    self.names[key] = f"{self.names[key]}（{hint}）"

        # Identity resolves character aliases. The adopted picture determines
        # which appearances can share a review, including within a linked group.
        positions = {aid: i for i, aid in enumerate(rows)}
        for key in self.order:
            if key[1] != "character":
                continue
            outfits = defaultdict(list)
            for member in sorted(self.groups[key], key=lambda r: positions[r["id"]]):
                outfits[self.pictures[member["id"]]].append(member)
            if len(outfits) < 2:
                continue
            label = self.names.pop(key)
            del self.groups[key]
            for number, (picture, members) in enumerate(outfits.items(), 1):
                add((*key, picture), members, f"{label} · 造型 {number}")
        self.order = list(dict.fromkeys(self.keys[aid] for aid in rows))

    @staticmethod
    def picture_status(states):
        return min(states,key=("需修改","已通过","待复核","待审核").index)

    def picture_members(self, aid):
        return [r for r in self.groups[self.keys[aid]] if self.pictures[r["id"]] == self.pictures[aid]]

    @staticmethod
    def episode_label(members):
        episodes = sorted({int(r["episode"]) for r in members if str(r["episode"]).isdecimal()})
        if len(episodes) < 2:
            return ""
        # Keep long runs readable without losing the individual episode numbers.
        ranges = []
        for episode in episodes:
            if ranges and episode == ranges[-1][1] + 1:
                ranges[-1][1] = episode
            else:
                ranges.append([episode, episode])
        return "第 " + "、".join(str(a) if a == b else f"{a}–{b}" for a,b in ranges) + " 集共用"

    def return_reasons(self, rows, decisions):
        reasons = defaultdict(list)
        seen = set()
        # The log contains each reviewer's latest decision per asset version.
        for review in reversed(decisions):
            aid = review["asset"]
            if review["decision"] == "changes" and aid in rows and review["version"] == rows[aid]["version"]:
                key = (self.keys[aid],self.pictures[aid])
                if (key,review["id"]) not in seen:
                    reasons[key].append(dict(reviewer=review["reviewer"],note=review["note"]))
                    seen.add((key,review["id"]))
        return reasons

    def listing(self, statuses, filters, reasons=None, *, skip_pictures=()):
        reasons = reasons or {}
        counts = Counter()
        visible = []
        for key in self.order:
            members = self.groups[key]
            eligible = [r for r in members if
                        (not filters.get("episode") or str(r["episode"]) == filters["episode"])
                        and (not filters.get("kind") or r["kind"] == filters["kind"])
                        and (key,self.pictures[r["id"]]) not in skip_pictures]
            if not eligible:
                continue
            # A shared adopted picture only needs one decision. An unseen outfit
            # stays pending even when another outfit on the same card passed.
            by_picture = defaultdict(list)
            for row in members:
                by_picture[self.pictures[row["id"]]].append(statuses[row["id"]])
            picture_status = {pic:self.picture_status(states)
                              for pic,states in by_picture.items()}
            priority = ("需修改","待复核","待审核","已通过")
            eligible_pictures = {self.pictures[r["id"]] for r in eligible}
            state = min((picture_status[pic] for pic in eligible_pictures),key=priority.index)
            counts[state] += 1
            if filters.get("state") and filters["state"] != state:
                continue
            if filters.get("state"):
                eligible = [r for r in eligible if picture_status[self.pictures[r["id"]]] == state]
            # In the unfiltered list, leave a returned picture in the changes
            # queue and show the next unseen picture on the same asset card.
            display_order = priority if filters.get("state") else ("待复核","待审核","需修改","已通过")
            row = min(eligible,key=lambda r:(display_order.index(picture_status[self.pictures[r["id"]]]),
                                             statuses[r["id"]] != picture_status[self.pictures[r["id"]]],
                                             not bool(r["adopted"]),not bool(r["source"])))
            pictures = [pic for pic in by_picture if pic != ("missing",)]
            current = self.pictures[row["id"]]
            other_returns = [(number,reasons[key,pic]) for number,pic in enumerate(pictures,1)
                             if pic != current and pic in eligible_pictures and (key,pic) in reasons]
            episodes = {r["episode"] for r in members if r["episode"] is not None}
            visible.append(dict(row,card_id=members[0]["id"],card_name=self.names[key],display_status=state,
                                episode_count=len(episodes),picture_count=len(pictures),
                                shared_episodes=self.episode_label(self.picture_members(row["id"])),
                                picture_number=pictures.index(current)+1 if current in pictures else 0,
                                picture_status=picture_status[current],return_reasons=reasons.get((key,current),[]),
                                other_returns=other_returns,
                                reviewed_count=sum(picture_status[p] in ("已通过","需修改") for p in pictures)))
        return visible,counts
