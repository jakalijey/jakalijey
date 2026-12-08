"""Update the merged pull request numbers in README.md.

Runs every night from .github/workflows/stats.yml. Counts merged pull
requests by the profile owner with the GitHub search API and rewrites the
total and the per-repository badges. Writes nothing if nothing changed.
"""
import collections
import json
import os
import re
import urllib.parse
import urllib.request

USER = "jakalijey"
TOP = 5
ALWAYS = ["nimiq/awesome"]
README = "README.md"


def search(query):
    items, page = [], 1
    while True:
        url = "https://api.github.com/search/issues?" + urllib.parse.urlencode(
            {"q": query, "per_page": 100, "page": page})
        req = urllib.request.Request(url, headers={
            "Authorization": "Bearer " + os.environ["GITHUB_TOKEN"],
            "Accept": "application/vnd.github+json",
        })
        with urllib.request.urlopen(req) as r:
            data = json.load(r)
        items += data["items"]
        if len(items) >= data["total_count"] or not data["items"] or page == 10:
            return data["total_count"], items
        page += 1


def badge(repo, count):
    name = repo.split("/")[1] if not repo.startswith("nimiq/") else repo
    label = name.replace("-", "--").replace("_", "__").replace("/", "%2F")
    link = f"https://github.com/{repo}/pulls?q=author%3A{USER}+is%3Amerged"
    img = f"https://img.shields.io/badge/{label}-{count}-1A0D2E?style=flat-square"
    return f'  <a href="{link}"><img src="{img}" alt="{name} {count}"></a>'


def main():
    total, _ = search(f"author:{USER} is:pr is:merged")
    _, outside = search(f"author:{USER} is:pr is:merged -user:{USER}")
    per_repo = collections.Counter(
        i["repository_url"].split("/repos/")[1] for i in outside)

    text = open(README, encoding="utf-8").read()
    new = re.sub(r"(lines=[^;\"]*;)\d+(\+merged\+pull\+requests)", rf"\g<1>{total}\2", text)
    new = re.sub(r"(badge/merged_PRs-)\d+(-)", rf"\g<1>{total}\2", new)
    new = re.sub(r'alt="\d+ merged PRs"', f'alt="{total} merged PRs"', new)
    shown = [r for r, _ in per_repo.most_common(TOP)]
    shown += [r for r in ALWAYS if r in per_repo and r not in shown]
    block = "\n".join(["<p>"] + [badge(r, per_repo[r]) for r in shown] + ["</p>"])
    new = re.sub(r"(<!-- PR-ROZETLERI:BASLA -->\n).*?(\n<!-- PR-ROZETLERI:BITIR -->)",
                 lambda m: m.group(1) + block + m.group(2), new, flags=re.S)
    if new != text:
        open(README, "w", encoding="utf-8").write(new)
        print(f"updated: {total} merged pull requests")
    else:
        print("no change")


if __name__ == "__main__":
    main()
