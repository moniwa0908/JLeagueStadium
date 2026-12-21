#!/usr/bin/env python3
import json
import re
import sys
import time
import urllib.request
import calendar
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from lxml import html

BASE = "https://www.jleague.jp"
LEAGUES = ("J1", "J2", "J3")
ROOT = Path(__file__).resolve().parent


def season_month_keys(now):
    # 2026-27シーズンは8月開幕・翌年6月終了。過去の結果も残す。
    start_year = now.year if now.month >= 7 else now.year - 1
    start_value = start_year * 12 + 7
    for offset in range(11):
        value = start_value + offset
        yield f"{value // 12:04d}{value % 12 + 1:02d}"


def update_month_keys(now, has_previous, full_season=False):
    if not has_previous or full_season:
        yield from season_month_keys(now)
        return
    # 通常更新は今月と翌月だけを取り直す。ほかの月は保存済み日程を維持し、
    # 15分おきの更新でも処理が重くなりすぎないようにする。
    current_value = now.year * 12 + now.month - 1
    for offset in range(2):
        value = current_value + offset
        yield f"{value // 12:04d}{value % 12 + 1:02d}"


def fetch_month(league, month, previous):
    year, number = int(month[:4]), int(month[4:])
    last_day = calendar.monthrange(year, number)[1]
    start_date = f"{year:04d}-{number:02d}-01"
    end_date = f"{year:04d}-{number:02d}-{last_day:02d}"
    lower = league.lower()
    url = f"{BASE}/{lower}/match/search-list/?category={lower}&startdate={start_date}&enddate={end_date}&period=custom"
    request = urllib.request.Request(url, headers={"User-Agent": "JLeagueStadiumSchedule/1.0"})
    with urllib.request.urlopen(request, timeout=30) as response:
        source = response.read().decode("utf-8")

    # Jリーグ公式サイトはNext.jsのストリーミング表示を使っているため、
    # 通常のHTMLだけでは一部の試合がプレースホルダーのままになる。
    # ページ内のFlightデータを復元して、後から表示される試合も取得する。
    root = html.fromstring(source)
    expected_ids = {
        card.get("id")
        for card in root.xpath("//div[contains(concat(' ', normalize-space(@class), ' '), ' m-schedule ')][@id]")
        if card.get("id", "").isdigit()
    }
    matches = {}
    script_pattern = re.compile(r"self\.__next_f\.push\((\[1,.*?\])\)</script>", re.S)
    href_pattern = re.compile(rf'href":"/match/{lower}/{year}/(\d{{6}})')
    team_pattern = re.compile(r'm-schedule__team-name.*?data-media":"pc","children":"([^"]+)')
    time_pattern = re.compile(r'm-schedule__time-text.*?children":"([^"]+)')
    status_time_pattern = re.compile(r'm-schedule__status-time.*?children":\["([^"]+)')
    score_pattern = re.compile(r'm-schedule__score[^" ]*.*?children":(?:"(\d+)"|(\d+))')
    stadium_pattern = re.compile(r'm-schedule__info-stadium.*?data-media":"pc","children":"([^"]+)')

    for script in script_pattern.finditer(source):
        try:
            payload = json.loads(script.group(1))[1]
        except (json.JSONDecodeError, IndexError, TypeError):
            continue

        # 表示部品は複数のFlightスクリプトに分割されることがあり、特に各日
        # の先頭試合はホーム側とアウェイ側が別スクリプトになる場合がある。
        # scheduleListには1試合分の情報がまとまっているので、こちらを優先して
        # 復元する。画面構造が分割されても時刻・チーム・会場を取得できる。
        schedule_marker = '"scheduleList":'
        search_from = 0
        while True:
            position = payload.find(schedule_marker, search_from)
            if position < 0:
                break
            search_from = position + len(schedule_marker)
            try:
                schedule_list, _ = json.JSONDecoder().raw_decode(payload[search_from:])
            except json.JSONDecodeError:
                continue
            if not isinstance(schedule_list, list):
                continue
            for period in schedule_list:
                if not isinstance(period, dict):
                    continue
                for schedule in period.get("schedules", []):
                    if not isinstance(schedule, dict):
                        continue
                    for item in schedule.get("matches", []):
                        if not isinstance(item, dict):
                            continue
                        match_id = str(item.get("id", ""))
                        detail_href = str(item.get("detailHref", ""))
                        if (
                            not re.fullmatch(rf"{year}\d{{6}}", match_id)
                            or not re.fullmatch(rf"/match/{lower}/{year}/\d{{6}}/?", detail_href)
                        ):
                            continue
                        home_team = item.get("homeTeam") or {}
                        away_team = item.get("awayTeam") or {}
                        home = home_team.get("fullName") or home_team.get("name") or ""
                        away = away_team.get("fullName") or away_team.get("name") or ""
                        if not home or not away:
                            continue
                        home_score = home_team.get("score")
                        away_score = away_team.get("score")
                        finished = (
                            item.get("state") == "game-over"
                            and isinstance(home_score, int)
                            and isinstance(away_score, int)
                        )
                        matches[match_id] = {
                            "id": f"{league}-{match_id}",
                            "date": f"{match_id[:4]}-{match_id[4:6]}-{match_id[6:8]}",
                            "time": item.get("time") or "未定",
                            "league": league,
                            "home": home,
                            "away": away,
                            "stadium": item.get("stadiumFullName") or item.get("stadiumName") or "会場未定",
                            "url": f"{BASE}{detail_href.rstrip('/')}/",
                            "status": "finished" if finished else "scheduled",
                            "statusText": "試合終了" if finished else "",
                            "homeScore": home_score if finished else None,
                            "awayScore": away_score if finished else None,
                        }

        for line in payload.splitlines():
            if f"/match/{lower}/{year}/" not in line or "m-schedule__team-home" not in line:
                continue
            href = href_pattern.search(line)
            teams = team_pattern.findall(line)
            if not href or len(teams) < 2:
                continue
            match_id = f"{year}{href.group(1)}"
            kickoff = time_pattern.findall(line)
            if not kickoff:
                kickoff = status_time_pattern.findall(line)
            score_values = [int(first or second) for first, second in score_pattern.findall(line)]
            finished = "m-schedule__game-over-text" in line and len(score_values) >= 2
            stadium = stadium_pattern.findall(line)
            matches[match_id] = {
            "id": f"{league}-{match_id}",
            "date": f"{match_id[:4]}-{match_id[4:6]}-{match_id[6:8]}",
            "time": kickoff[0] if kickoff else "未定",
            "league": league,
            "home": teams[0],
            "away": teams[1],
            "stadium": stadium[0] if stadium else "会場未定",
            "url": f"{BASE}/match/{lower}/{year}/{href.group(1)}/",
            "status": "finished" if finished else "scheduled",
            "statusText": "試合終了" if finished else "",
            "homeScore": score_values[0] if finished else None,
            "awayScore": score_values[1] if finished else None,
            }

    # Flightデータでは、一部の試合が別の単位に分割されて正規表現で拾えない
    # ことがある。画面用HTMLには同じ試合が完全なカードとして入っているため、
    # Flightから漏れた試合だけHTMLカードから補完する。
    card_xpath = "//div[contains(concat(' ', normalize-space(@class), ' '), ' m-schedule ')][@id]"
    class_xpath = "contains(concat(' ', normalize-space(@class), ' '), ' {} ')"

    def node_text(nodes):
        if not nodes:
            return ""
        return " ".join(nodes[0].text_content().split())

    for card in root.xpath(card_xpath):
        match_id = card.get("id", "")
        if not match_id.isdigit() or match_id in matches:
            continue
        hrefs = card.xpath(f".//a[contains(@href, '/match/{lower}/{year}/')]/@href")
        href = next((value for value in hrefs if re.search(rf"/match/{lower}/{year}/\d{{6}}/?$", value)), "")
        href_match = re.search(rf"/match/{lower}/{year}/(\d{{6}})/?$", href)
        if not href_match:
            continue

        home_nodes = card.xpath(
            f".//*[{class_xpath.format('m-schedule__team-home')}]"
            f"//*[{class_xpath.format('m-schedule__team-name')} and @data-media='pc']"
        )
        away_nodes = card.xpath(
            f".//*[{class_xpath.format('m-schedule__team-away')}]"
            f"//*[{class_xpath.format('m-schedule__team-name')} and @data-media='pc']"
        )
        home = node_text(home_nodes)
        away = node_text(away_nodes)
        if not home or not away:
            continue

        kickoff = node_text(card.xpath(f".//*[{class_xpath.format('m-schedule__time-text')}]"))
        if not kickoff:
            kickoff = node_text(card.xpath(f".//*[{class_xpath.format('m-schedule__status-time')}]"))
        stadium = node_text(
            card.xpath(f".//*[{class_xpath.format('m-schedule__info-stadium')} and @data-media='pc']")
        )
        score_values = []
        for score_node in card.xpath(f".//*[{class_xpath.format('m-schedule__score')}]"):
            score_text = " ".join(score_node.text_content().split())
            if score_text.isdigit():
                score_values.append(int(score_text))
        finished = bool(
            card.xpath(f".//*[{class_xpath.format('m-schedule__game-over-text')}]")
        ) and len(score_values) >= 2
        matches[match_id] = {
            "id": f"{league}-{match_id}",
            "date": f"{match_id[:4]}-{match_id[4:6]}-{match_id[6:8]}",
            "time": kickoff or "未定",
            "league": league,
            "home": home,
            "away": away,
            "stadium": stadium or "会場未定",
            "url": f"{BASE}/match/{lower}/{year}/{href_match.group(1)}/",
            "status": "finished" if finished else "scheduled",
            "statusText": "試合終了" if finished else "",
            "homeScore": score_values[0] if finished else None,
            "awayScore": score_values[1] if finished else None,
        }

    # 公式サイトでは、終了後しばらく経った試合の詳細データが月間ページから
    # 一部省略されることがある。その場合は保存済みの確定結果を引き継ぐ。
    missing = sorted(expected_ids - matches.keys())
    restored = []
    for match_id in missing:
        old = previous.get(f"{league}-{match_id}")
        if old:
            matches[match_id] = old
            restored.append(match_id)
    if restored:
        print(
            f"warning: {league} {month} の{len(restored)}試合を保存済みデータから補完しました",
            file=sys.stderr,
        )
    missing = sorted(expected_ids - matches.keys())
    if missing:
        raise RuntimeError(f"{league} {month} の試合を完全に取得できませんでした: {', '.join(missing)}")
    return list(matches.values())


def fetch_scorers(match):
    request = urllib.request.Request(match["url"], headers={"User-Agent": "JLeagueStadiumSchedule/1.0"})
    with urllib.request.urlopen(request, timeout=30) as response:
        source = response.read().decode("utf-8")
    for script in re.finditer(r"self\.__next_f\.push\((\[1,.*?\])\)</script>", source, re.S):
        try:
            payload = json.loads(script.group(1))[1]
        except (json.JSONDecodeError, IndexError, TypeError):
            continue
        teams = {}
        for key in ("homeTeam", "awayTeam"):
            marker = f'"{key}":'
            position = payload.find(marker)
            if position < 0:
                break
            try:
                team, _ = json.JSONDecoder().raw_decode(payload[position + len(marker):])
            except json.JSONDecodeError:
                break
            teams[key] = team
        if len(teams) == 2:
            return {
                "homeScorers": [{
                    "name": item.get("name", ""),
                    "time": item.get("scoreTime", ""),
                    "ownGoal": bool(item.get("ownGoal")),
                } for item in teams["homeTeam"].get("playerScoreList", [])],
                "awayScorers": [{
                    "name": item.get("name", ""),
                    "time": item.get("scoreTime", ""),
                    "ownGoal": bool(item.get("ownGoal")),
                } for item in teams["awayTeam"].get("playerScoreList", [])],
            }
    raise RuntimeError(f"得点者を取得できませんでした: {match['id']}")


def fetch_standings(league):
    lower = league.lower()
    url = f"{BASE}/{lower}/standings/2026-27/"
    found = {}
    # 順位表もストリーミング表示のため、画面用HTMLでは先頭行などが欠ける。
    # ページ内のFlightデータにあるstandingListを優先して復元する。
    for attempt in range(3):
        request = urllib.request.Request(url, headers={"User-Agent": "JLeagueStadiumSchedule/1.0"})
        with urllib.request.urlopen(request, timeout=30) as response:
            source = response.read().decode("utf-8")
        for script in re.finditer(r"self\.__next_f\.push\((\[1,.*?\])\)</script>", source, re.S):
            try:
                payload = json.loads(script.group(1))[1]
            except (json.JSONDecodeError, IndexError, TypeError):
                continue
            key = '"standingList":'
            position = payload.find(key)
            if position < 0:
                continue
            try:
                standing_list, _ = json.JSONDecoder().raw_decode(payload[position + len(key):])
            except json.JSONDecodeError:
                continue
            if len(standing_list) != 20:
                continue
            return [{
                "rank": str(item.get("ranking", {}).get("value", "-")),
                "team": item.get("club", {}).get("name", ""),
                "points": str(item.get("point", "-")),
                "played": str(item.get("match", "-")),
                "won": str(item.get("win", "-")),
                "drawn": str(item.get("draw", "-")),
                "lost": str(item.get("loss", "-")),
                "goalsFor": str(item.get("goalScored", "-")),
                "goalsAgainst": str(item.get("goalLost", "-")),
                "goalDifference": str(item.get("goalDifference", "-")),
            } for item in standing_list]

        # Flightデータを読めない場合に限り、通常の表から取れた行を補完する。
        root = html.fromstring(source)
        for tr in root.xpath("//table//tr[position()>1]"):
            cells = [" ".join(cell.text_content().split()) for cell in tr.xpath("./th|./td")]
            if len(cells) < 10 or not cells[1]:
                continue
            found[cells[1]] = {
                "rank": cells[0], "team": cells[1], "points": cells[2],
                "played": cells[3], "won": cells[4], "drawn": cells[5],
                "lost": cells[6], "goalsFor": cells[7], "goalsAgainst": cells[8],
                "goalDifference": cells[9],
            }
        if len(found) == 20:
            break
        time.sleep(1)
    rows = sorted(found.values(), key=lambda row: int(row["rank"]) if row["rank"].isdigit() else 999)
    if len(rows) != 20:
        raise RuntimeError(f"{league}の順位表が20チームではありません: {len(rows)}チーム")
    return rows


def write_standings(now, standings):
    output = {
        "updatedAt": now.isoformat(timespec="minutes"),
        "source": f"{BASE}/standings/",
        "leagues": standings,
    }
    (ROOT / "standings.json").write_text(json.dumps(output, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    schedule_path = ROOT / "schedule.json"
    if schedule_path.exists():
        schedule_output = json.loads(schedule_path.read_text(encoding="utf-8"))
        schedule_output["standings"] = standings
        schedule_output["standingsUpdatedAt"] = now.isoformat(timespec="minutes")
        schedule_path.write_text(json.dumps(schedule_output, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main():
    now = datetime.now(ZoneInfo("Asia/Tokyo"))
    full_season = "--full-season" in sys.argv
    previous = {}
    schedule_path = ROOT / "schedule.json"
    if schedule_path.exists():
        try:
            previous = {item["id"]: item for item in json.loads(schedule_path.read_text(encoding="utf-8")).get("matches", [])}
        except (json.JSONDecodeError, KeyError, TypeError):
            previous = {}
    if "--standings-only" in sys.argv:
        standings = {league: fetch_standings(league) for league in LEAGUES}
        write_standings(now, standings)
        print(f"updated standings: {', '.join(f'{league}={len(rows)}' for league, rows in standings.items())}")
        return
    # 順位表を先に取得しておく。日程取得で問題が起きても順位表は更新する。
    standings = {league: fetch_standings(league) for league in LEAGUES}
    matches = dict(previous)
    league_counts = {}
    try:
        for league in LEAGUES:
            found = 0
            for month in update_month_keys(now, bool(previous), full_season):
                month_matches = fetch_month(league, month, previous)

                # 開催日が確定すると試合IDも日付に合わせて変わるため、単純な
                # 上書きでは確定前の「未定」カードが残り、古いURLが404になる。
                # 月間データを完全に取得できた後、そのリーグ・月の保存済み
                # カードをいったん取り除き、公式の最新一覧へ丸ごと入れ替える。
                date_prefix = f"{month[:4]}-{month[4:]}-"
                stale_ids = [
                    match_id
                    for match_id, saved in matches.items()
                    if saved.get("league") == league
                    and str(saved.get("date", "")).startswith(date_prefix)
                ]
                for match_id in stale_ids:
                    del matches[match_id]

                for match in month_matches:
                    matches[match["id"]] = match
                    found += 1
                time.sleep(0.25)
            if found == 0:
                raise RuntimeError(f"{league}の日程を取得できませんでした。既存データを更新しません。")
            league_counts[league] = found
        if not matches:
            raise RuntimeError("日程を1件も取得できませんでした。既存データを更新しません。")
    except Exception as error:
        write_standings(now, standings)
        print(f"error: 日程を更新できませんでした: {error}", file=sys.stderr)
        # 日程更新に失敗したのにActionsが緑のSuccessになると異常に気づけない。
        # 失敗を再送出し、ワークフローを赤で終了させる。
        raise
    scorer_targets = []
    for match in matches.values():
        old = previous.get(match["id"], {})
        if match["status"] == "finished" and "homeScorers" in old and "awayScorers" in old:
            match["homeScorers"] = old["homeScorers"]
            match["awayScorers"] = old["awayScorers"]
        elif match["status"] == "finished":
            scorer_targets.append(match)
    if scorer_targets:
        with ThreadPoolExecutor(max_workers=6) as executor:
            futures = {executor.submit(fetch_scorers, match): match for match in scorer_targets}
            for future in as_completed(futures):
                match = futures[future]
                try:
                    match.update(future.result())
                except Exception as error:
                    print(f"warning: {error}", file=sys.stderr)
    output = {
        "updatedAt": now.isoformat(timespec="minutes"),
        "source": f"{BASE}/match/search/",
        "matches": sorted(matches.values(), key=lambda item: (item["date"], item["time"], item["league"], item["id"])),
        "standings": standings,
    }
    (ROOT / "schedule.json").write_text(json.dumps(output, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    write_standings(now, standings)
    update_mode = "full season" if full_season else "current and next month"
    print(f"updated {len(matches)} matches ({update_mode}): {league_counts}")
    print(f"updated standings: {', '.join(f'{league}={len(rows)}' for league, rows in standings.items())}")


if __name__ == "__main__":
    main()
