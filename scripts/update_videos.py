#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
琵琶ちゃぷ動画ガチャ: 新着動画の自動CSV更新スクリプト（v2）

仕組み:
  1. チャンネルのRSSフィードで新着動画を検知する（タイトル・公開日もRSSから取る）
  2. 公式プレイリスト（企画/ゲーム/お話）への収録状況でカテゴリを判定する
     （yt-dlp の flat-playlist で ID と再生時間をまとめて取得する）
  3. チャンネル公式の「ライブ配信」プレイリスト（UULV…）に載っている動画は
     配信アーカイブとして除外する
  4. 該当カテゴリのCSVへ行を追加し、番号を振り直す（新しい順）
  5. 判定できない動画は state.json の pending に記録し、次回以降も再判定する

対象外:
  - 配信アーカイブ: 公式ライブプレイリストに載っていれば skipped に記録
  - Shorts（60秒以下）: スキップして skipped に記録
  - プレイリスト未収録の通常動画: pending（プレイリストに入れば自動で追加される）
  - 公式プレイリストとライブプレイリストの両方に載っている動画:
    プレミア公開などの可能性があるため pending のまま保留し、自動追加しない

v2 の方針変更（2026-11-29）:
  動画ページ（watchページ）はデータセンターIPから開くとボット判定で
  情報が取れないため、判定材料は RSS + プレイリスト取得のみに切り替えた。

v3 の追加（2026-11-29）:
  発見経路に「プレイリスト総点検」を追加した。公式プレイリストに載っているのに
  CSV にも state.json にも無い動画を候補に拾う（チャンネルRSSの新着15件から
  漏れた過去動画の取りこぼし対策）。タイトル・公開日は各プレイリストの
  RSSフィード（最近追加された15件）からも取得する。

GitHub Actions から定期実行される想定。ローカルでも実行可能（要: yt-dlp）。
"""

import csv
import io
import json
import os
import re
import subprocess
import sys
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta

# ---------------------------------------------------------------- 設定
CHANNEL_ID = "UCwoNg7oZww0idMuX7Walakw"  # 〖琵琶ちゃぷ〗なな湖
RSS_URL = f"https://www.youtube.com/feeds/videos.xml?channel_id={CHANNEL_ID}"

# カテゴリCSV -> 公式プレイリストID
PLAYLISTS = {
    "youtube_challenge_videos.csv": "PLxXUPHhVqTYpK8RrX6JNIS6jPa1z0JOKg",  # 企画
    "youtube_game_videos.csv":      "PLxXUPHhVqTYo2vQBbA599Hirn8zIfgZ3A",  # ゲーム
    "youtube_talk_videos.csv":      "PLxXUPHhVqTYqGqGeeq1BnVs-L2zJG-VqT",  # お話
}

# チャンネル公式の「ライブ配信」タブ = 配信アーカイブ一覧プレイリスト
STREAMS_PLAYLIST = "UULV" + CHANNEL_ID[2:]
STREAMS_FETCH_LIMIT = 600  # 新しい順にこの件数までを見れば候補の判定には十分

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE_PATH = os.path.join(REPO_ROOT, "scripts", "state.json")
JST = timezone(timedelta(hours=9))
SHORTS_MAX_SECONDS = 60

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)", "Accept-Language": "ja-JP"}


def log(msg):
    print(msg, flush=True)


def fetch(url, timeout=40):
    req = urllib.request.Request(url, headers=UA)
    return urllib.request.urlopen(req, timeout=timeout).read().decode("utf-8", "ignore")


def today_jst():
    return datetime.now(JST).strftime("%Y-%m-%d")


# ---------------------------------------------------------------- 状態
def load_state():
    if os.path.exists(STATE_PATH):
        with open(STATE_PATH, encoding="utf-8") as f:
            return json.load(f)
    return {"added": {}, "pending": {}, "skipped": {}}


def save_state(state):
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1, sort_keys=True)


# ---------------------------------------------------------------- CSV
def csv_path(name):
    return os.path.join(REPO_ROOT, name)


def load_csv(name):
    path = csv_path(name)
    with open(path, encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))
    return rows


def video_id_of(url):
    m = re.search(r"v=([\w-]{11})", url or "")
    return m.group(1) if m else None


def write_csv(name, rows):
    """published の新しい順に並べ、number を 1..N に振り直して書き出す。"""
    rows = sorted(rows, key=lambda r: r["published"], reverse=True)
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\r\n")  # 既存CSVに合わせて CRLF、QUOTE_MINIMAL
    w.writerow(["number", "title", "url", "duration", "published"])
    for i, r in enumerate(rows, 1):
        w.writerow([i, r["title"], r["url"], r["duration"], r["published"]])
    with open(csv_path(name), "w", encoding="utf-8", newline="") as f:
        f.write(buf.getvalue())


# ---------------------------------------------------------------- 検知
def fetch_rss_entries():
    """RSSから {id, title, published(JST日付)} のリストを返す。"""
    xml = fetch(RSS_URL)
    ns = {"atom": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015"}
    root = ET.fromstring(xml)
    entries = []
    for e in root.findall("atom:entry", ns):
        vid = e.findtext("yt:videoId", namespaces=ns)
        title = e.findtext("atom:title", namespaces=ns) or ""
        published_raw = e.findtext("atom:published", namespaces=ns) or ""
        published = ""
        if published_raw:
            dt = datetime.fromisoformat(published_raw.replace("Z", "+00:00"))
            published = dt.astimezone(JST).strftime("%Y-%m-%d")
        if vid:
            entries.append({"id": vid, "title": title, "published": published})
    return entries


def _run_ytdlp_flat(playlist_id, print_fmt, limit=None):
    """yt-dlp flat-playlist の出力を行リストで返す。失敗時は None。"""
    base = ["--flat-playlist", "--no-warnings", "--print", print_fmt]
    if limit:
        base += ["--playlist-end", str(limit)]
    base.append(f"https://www.youtube.com/playlist?list={playlist_id}")
    for cmd in (["yt-dlp"] + base, [sys.executable, "-m", "yt_dlp"] + base):
        try:
            out = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
            lines = [ln for ln in out.stdout.splitlines() if ln.strip()]
            if lines:
                return lines
        except Exception as ex:
            log(f"  playlist fetch error ({cmd[0]}): {ex}")
    return None


def fetch_playlist_entries(playlist_id):
    """公式プレイリスト内の {動画ID: 再生秒数} を返す。失敗時は None。"""
    lines = _run_ytdlp_flat(playlist_id, "%(id)s\t%(duration)s")
    if lines is None:
        return None
    entries = {}
    for ln in lines:
        parts = ln.split("\t")
        if len(parts) == 2 and re.fullmatch(r"[\w-]{11}", parts[0].strip()):
            try:
                dur = int(float(parts[1]))
            except ValueError:
                dur = 0
            entries[parts[0].strip()] = dur
    return entries or None


def fetch_playlist_rss(playlist_id):
    """プレイリストのRSSから {id: {title, published}} を返す（最近追加分のみ）。"""
    try:
        xml = fetch(f"https://www.youtube.com/feeds/videos.xml?playlist_id={playlist_id}")
    except Exception as ex:
        log(f"  playlist RSS fetch error ({playlist_id}): {ex}")
        return {}
    ns = {"atom": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015"}
    root = ET.fromstring(xml)
    info = {}
    for e in root.findall("atom:entry", ns):
        vid = e.findtext("yt:videoId", namespaces=ns)
        title = e.findtext("atom:title", namespaces=ns) or ""
        published_raw = e.findtext("atom:published", namespaces=ns) or ""
        published = ""
        if published_raw:
            dt = datetime.fromisoformat(published_raw.replace("Z", "+00:00"))
            published = dt.astimezone(JST).strftime("%Y-%m-%d")
        if vid:
            info[vid] = {"title": title, "published": published}
    return info


def fetch_oembed_title(vid):
    """oEmbed からタイトルを取る（取れなければ空文字）。"""
    try:
        data = fetch(f"https://www.youtube.com/oembed?url=https://www.youtube.com/watch?v={vid}&format=json")
        return json.loads(data).get("title", "") or ""
    except Exception:
        return ""


def fetch_stream_ids():
    """公式ライブプレイリスト内の動画ID集合を返す。失敗時は None。"""
    lines = _run_ytdlp_flat(STREAMS_PLAYLIST, "%(id)s", limit=STREAMS_FETCH_LIMIT)
    if lines is None:
        return None
    ids = {ln.strip() for ln in lines if re.fullmatch(r"[\w-]{11}", ln.strip())}
    return ids or None


def fmt_duration(seconds):
    h, rem = divmod(int(seconds), 3600)
    mi, s = divmod(rem, 60)
    return f"{h:02d}:{mi:02d}:{s:02d}"


# ---------------------------------------------------------------- 本体
def main():
    state = load_state()
    state.setdefault("added", {})
    state.setdefault("pending", {})
    state.setdefault("skipped", {})

    csvs = {name: load_csv(name) for name in PLAYLISTS}
    known = {}
    for name, rows in csvs.items():
        for r in rows:
            vid = video_id_of(r["url"])
            if vid:
                known.setdefault(vid, set()).add(name)

    entries = fetch_rss_entries()
    log(f"RSS entries: {len(entries)}")
    rss_map = {e["id"]: e for e in entries}

    # プレイリスト取得（カテゴリ判定）。全滅したら今回は追加しない。
    playlist_map = {}
    ok_any = False
    for name, pid in PLAYLISTS.items():
        entries_map = fetch_playlist_entries(pid)
        if entries_map is None:
            log(f"WARNING: playlist fetch failed for {name}; treating as empty this run")
            entries_map = {}
        else:
            ok_any = True
        playlist_map[name] = entries_map
        log(f"playlist {name}: {len(entries_map)} videos")
    if not ok_any:
        log("ERROR: all playlist fetches failed; no additions this run.")
        save_state(state)
        return

    # プレイリストRSS（最近追加分のタイトル・公開日）
    playlist_rss_map = {}
    for pid in PLAYLISTS.values():
        for vid, info in fetch_playlist_rss(pid).items():
            playlist_rss_map.setdefault(vid, info)

    # ライブプレイリスト取得（配信判定）。取れなければ「動画だけ」を保証できないので追加しない。
    stream_ids = fetch_stream_ids()
    if stream_ids is None:
        log("ERROR: streams playlist fetch failed; no additions this run.")
        save_state(state)
        return
    log(f"streams playlist: {len(stream_ids)} videos fetched")

    # 候補: RSS新着 + pending の再判定 + プレイリスト総点検で見つけた未収録動画
    candidates = set()
    for e in entries:
        if e["id"] not in known and e["id"] not in state["skipped"]:
            candidates.add(e["id"])
    for vid in state["pending"]:
        if vid not in known:
            candidates.add(vid)
    for entries_map in playlist_map.values():
        for vid in entries_map:
            if vid not in known and vid not in state["skipped"]:
                candidates.add(vid)
    log(f"candidates: {len(candidates)}")
    if not candidates:
        save_state(state)
        return

    # pending に RSS 由来のタイトル・公開日を覚えておく（次回以降の判定用）
    for vid in candidates:
        e = rss_map.get(vid) or playlist_rss_map.get(vid)
        if e:
            p = state["pending"].setdefault(
                vid, {"title": e["title"], "first_seen": today_jst()})
            if e["title"]:
                p["title"] = e["title"]
            if e["published"]:
                p["published"] = e["published"]

    changed_csvs = set()
    for vid in sorted(candidates):
        p = state["pending"].get(vid, {})
        title = (rss_map.get(vid, {}).get("title")
                 or playlist_rss_map.get(vid, {}).get("title")
                 or p.get("title") or "")
        published = (rss_map.get(vid, {}).get("published")
                     or playlist_rss_map.get(vid, {}).get("published")
                     or p.get("published") or "")
        if not title:
            title = fetch_oembed_title(vid)
        cats = [name for name, m in playlist_map.items() if vid in m]
        in_streams = vid in stream_ids

        if in_streams and not cats:
            state["skipped"][vid] = {"title": title, "reason": "stream",
                                      "date": published or today_jst()}
            state["pending"].pop(vid, None)
            log(f"  {vid}: stream -> skipped ({title[:40]})")
            continue
        if in_streams and cats:
            # プレミア公開などの可能性。自動追加せず保留する。
            p.setdefault("first_seen", today_jst())
            p["note"] = "in official playlist AND streams list; held for manual check"
            state["pending"][vid] = p
            log(f"  {vid}: in playlist and streams list -> held pending ({title[:40]})")
            continue
        if not cats:
            p.setdefault("first_seen", today_jst())
            state["pending"][vid] = p
            log(f"  {vid}: not in any playlist -> pending ({title[:40]})")
            continue
        duration = max(playlist_map[name].get(vid, 0) for name in cats)
        if duration <= 0:
            p.setdefault("first_seen", today_jst())
            state["pending"][vid] = p
            log(f"  {vid}: duration unknown -> pending ({title[:40]})")
            continue
        if duration <= SHORTS_MAX_SECONDS:
            state["skipped"][vid] = {"title": title, "reason": "shorts",
                                      "date": published or today_jst()}
            state["pending"].pop(vid, None)
            log(f"  {vid}: shorts ({duration}s) -> skipped")
            continue
        if not published:
            p.setdefault("first_seen", today_jst())
            state["pending"][vid] = p
            log(f"  {vid}: published date unknown -> pending ({title[:40]})")
            continue
        if not title:
            log(f"  {vid}: title unknown -> pending (safety guard)")
            p.setdefault("first_seen", today_jst())
            state["pending"][vid] = p
            continue
        row = {"title": title,
               "url": f"https://www.youtube.com/watch?v={vid}",
               "duration": fmt_duration(duration),
               "published": published}
        for name in cats:
            if name not in known.get(vid, set()):
                csvs[name].append(dict(row))
                changed_csvs.add(name)
        state["added"][vid] = {"title": title, "csvs": cats, "published": published}
        state["pending"].pop(vid, None)
        log(f"  {vid}: added to {cats} ({title[:40]})")

    for name in changed_csvs:
        write_csv(name, csvs[name])
        log(f"updated {name}: {len(csvs[name])} rows")
    save_state(state)
    log(f"pending now: {len(state['pending'])}; skipped total: {len(state['skipped'])}")


if __name__ == "__main__":
    main()
