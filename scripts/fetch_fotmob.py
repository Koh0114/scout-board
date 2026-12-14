"""EPL·라리가 최근 4시즌 데이터를 내려받아 data/fotmob_raw.json 으로 저장.

표준 라이브러리만 사용한다 (pip install 불필요). 비공식 경로다 — 구조가 바뀌면
조용히 넘어가지 않고 어떤 키가 없는지 출력하고 실패한다.

  지표 파일 https://data.fotmob.com/stats/{리그ID}/season/{시즌ID}/{지표명}.json
            → 선수·팀 시즌 지표. 항상 gzip으로 온다. 없는 파일은 S3가 403 AccessDenied를 준다.
  경기 결과 https://www.football-data.co.uk/mmz4281/{2526}/{E0|SP1}.csv
            → 순위표·승점·W/D/L·최근 6경기를 여기서 직접 계산한다. 일주일에 두어 번 갱신된다.

www.fotmob.com/api는 쓰지 않는다. 2026-12-01쯤부터 서명 헤더를 요구하며 401
(x-mas-rejected: missing)을 준다. 서명을 흉내 내거나 우회하지 않는다.
그래서 시즌 ID는 아래 SEASON_IDS 표에서 읽는다 — 새 시즌 ID는 매년 사람이 추가한다.

저장 구조: {"EPL_2025": {"league_id", "season_id", "season", "table", "matches",
            "stats": {지표명: {"title", "subtitle", "rows": [...]}}}, ...}
  table   = [{id, name, played, wins, draws, losses, gf, ga, pts, rank}]  (football-data에서 계산)
  matches = [{date, home, away, hg, ag}]  (끝난 경기만, home/away는 FotMob TeamId)
"""
import csv, gzip, io, json, os, sys, time, urllib.error, urllib.request
from datetime import datetime, timezone

LEAGUES = {"EPL": 47, "La_liga": 87}          # model.LEAGUES와 같은 키
N_SEASONS = 4                                  # 백테스트가 연속 시즌쌍 2개를 쓴다
PAUSE = 0.6                                    # 요청 사이 최소 대기(초)
OUT = os.path.join(os.path.dirname(__file__), "..", "data", "fotmob_raw.json")
# 이번 실행에서 뺀 시즌 등 상태 기록 — build.py가 읽어 사이트 안내 문구에 쓴다.
STATUS = os.path.join(os.path.dirname(__file__), "..", "data", "fotmob_status.json")

# FotMob 시즌 ID (지표 파일 경로의 {시즌ID}). 키 = 시즌 시작 연도.
# 리그 API(seasonStatLinks)를 못 쓰게 돼 손으로 관리한다. **매년 새 시즌이 시작되면 사람이 추가한다**
# (FotMob 웹의 리그 통계 페이지 주소에 있는 숫자). 현재 시즌이 표에 없으면 시즌 초 규칙처럼
# 그 시즌을 빼고 직전 시즌 기준으로 빌드한다 — 시즌 초가 지났는데도 없으면 실패한다.
SEASON_IDS = {
    "EPL":     {2026: 36781, 2025: 27110, 2024: 23685, 2023: 20720},
    "La_liga": {2026: 38843, 2025: 27233, 2024: 23686, 2023: 21053},
}
SEASON_START_MONTH = 7          # 이 달부터 새 시즌으로 본다 (7월 1일 → 그해 시작 시즌)

# football-data.co.uk 리그 코드와 팀 이름 → FotMob TeamId.
# 매핑 안 되는 이름이 하나라도 있으면 그 이름을 출력하고 실패한다 (승격팀은 여기 추가).
FD_CODE = {"EPL": "E0", "La_liga": "SP1"}
FD_TEAMS = {
    "EPL": {
        "Arsenal": 9825, "Aston Villa": 10252, "Bournemouth": 8678, "Brentford": 9937,
        "Brighton": 10204, "Burnley": 8191, "Chelsea": 8455, "Coventry": 8669,
        "Crystal Palace": 9826, "Everton": 8668, "Fulham": 9879, "Hull": 8667,
        "Ipswich": 9902, "Leeds": 8463, "Leicester": 8197, "Liverpool": 8650,
        "Luton": 8346, "Man City": 8456, "Man United": 10260, "Newcastle": 10261,
        "Nott'm Forest": 10203, "Sheffield United": 8657, "Southampton": 8466,
        "Sunderland": 8472, "Tottenham": 8586, "West Ham": 8654, "Wolves": 8602,
    },
    "La_liga": {
        "Alaves": 9866, "Almeria": 9865, "Ath Bilbao": 8315, "Ath Madrid": 9906,
        "Barcelona": 8634, "Betis": 8603, "Cadiz": 8385, "Celta": 9910, "Elche": 10268,
        "Espanol": 8558, "Getafe": 8305, "Girona": 7732, "Granada": 7878, "La Coruna": 9783,
        "Las Palmas": 8306, "Leganes": 7854, "Levante": 8581, "Malaga": 9864,
        "Mallorca": 8661, "Osasuna": 8371, "Oviedo": 8670, "Real Madrid": 8633,
        "Santander": 8696, "Sevilla": 8302, "Sociedad": 8560, "Valencia": 10267,
        "Valladolid": 10281, "Vallecano": 8370, "Villarreal": 10205,
    },
}
# 승점 삭감 (CSV에는 없다). FotMob 순위표(2026-11-14 받은 것)와 대조해 확인한 것만 적는다.
POINT_DEDUCTIONS = {
    ("EPL", 2023): {8668: 8, 10203: 4},        # Everton −8 (두 차례), Nottingham Forest −4
}
# 끝난 시즌의 정답 순위표 — 2026-11-14 FotMob 순위표의 1~20위 (TeamId, 승점) 순서.
# 계산한 순위표의 순서·승점이 하나라도 다르면 매핑·삭감·동률 규칙·CSV 중 하나가 틀린 것이므로 실패한다.
KNOWN_TABLES = {
    ("EPL", 2023):  # Manchester City 91 … Sheffield United 16 · 합 1046
        [(8456, 91), (9825, 89), (8650, 82), (10252, 68), (8586, 66),
         (8455, 63), (10261, 60), (10260, 60), (8654, 52), (9826, 49),
         (10204, 48), (8678, 48), (9879, 47), (8602, 46), (8668, 40),
         (9937, 39), (10203, 32), (8346, 26), (8191, 24), (8657, 16)],
    ("EPL", 2024):  # Liverpool 84 … Southampton 12 · 합 1047
        [(8650, 84), (9825, 74), (8456, 71), (8455, 69), (10261, 66),
         (10252, 66), (10203, 65), (10204, 61), (8678, 56), (9937, 56),
         (9879, 54), (9826, 53), (8668, 48), (8654, 43), (10260, 42),
         (8602, 42), (8586, 38), (8197, 25), (9902, 22), (8466, 12)],
    ("EPL", 2025):  # Arsenal 85 … Wolverhampton Wanderers 20 · 합 1036
        [(9825, 85), (8456, 78), (10260, 71), (10252, 65), (8650, 60),
         (8678, 57), (8472, 54), (10204, 53), (9937, 53), (8455, 52),
         (9879, 52), (10261, 49), (8668, 49), (8463, 47), (9826, 45),
         (10203, 44), (8586, 41), (8654, 39), (8191, 22), (8602, 20)],
    ("La_liga", 2023):  # Real Madrid 95 … Granada 21 · 합 1033
        [(8633, 95), (8634, 85), (7732, 81), (9906, 76), (8315, 68),
         (8560, 60), (8603, 57), (10205, 53), (10267, 49), (9866, 46),
         (8371, 45), (8305, 43), (9910, 41), (8302, 41), (8661, 40),
         (8306, 40), (8370, 38), (8385, 33), (9865, 21), (7878, 21)],
    ("La_liga", 2024):  # Barcelona 88 … Real Valladolid 16 · 합 1043
        [(8634, 88), (8633, 84), (9906, 76), (8315, 70), (10205, 70),
         (8603, 60), (9910, 55), (8370, 52), (8371, 52), (8661, 48),
         (8560, 46), (10267, 46), (8305, 42), (8558, 42), (9866, 42),
         (7732, 41), (8302, 41), (7854, 40), (8306, 32), (10281, 16)],
    ("La_liga", 2025):  # Barcelona 94 … Real Oviedo 29 · 합 1047
        [(8634, 94), (8633, 86), (10205, 72), (9906, 69), (8603, 60),
         (9910, 54), (8305, 51), (8370, 50), (10267, 49), (8560, 46),
         (8558, 46), (8315, 45), (8302, 43), (9866, 43), (10268, 43),
         (8581, 42), (8371, 42), (8661, 42), (7732, 41), (8670, 29)],
}
FD_COLS = ("Div", "Date", "HomeTeam", "AwayTeam", "FTHG", "FTAG")

# 시즌 초 대비: 새 시즌이 시작돼도 FotMob 지표 파일·football-data CSV는 한동안 없다 (403/404),
# 시즌 ID를 아직 표에 안 넣었을 수도 있다. 그때만 현재 시즌을 빼고 직전 시즌까지로 저장한다.
# '시즌 초'는 달력이 아니라 경기 수로 판단한다 — 팀 지표 파일의 MatchesPlayed 최댓값이 이 값 이하.
# (지표 파일이 하나도 없으면 CSV의 경기 수, 그것도 없으면 0경기로 본다.)
# 그 밖의 경우(지난 시즌 파일 없음, 시즌 중반에 현재 시즌 파일 없음, JSON 아님, 키 없음)는 실패한다.
EARLY_MAX_PLAYED = 6

# 필요한 파일만 받는다. 규약(StatValue/SubStatValue 뜻)은 FOTMOB_MIGRATION.md 1절.
PLAYER_STATS = [
    "mins_played", "goals", "expected_goals", "expected_assists",
    "total_att_assist", "big_chance_created", "total_scoring_att",
    "accurate_pass", "accurate_long_balls", "lbp_total", "won_contest",
    "total_tackle", "interception", "effective_clearance", "ball_recovery",
    "outfielder_block", "poss_won_att_3rd", "defensive_contributions", "rating",
]
# 일부 시즌에 파일이 아예 없는 지표 (2026-11-13 확인). 없으면 null로 두고 계속한다.
#   lbp_total: EPL 2023/24·2024/25, 라리가 2023/24에 없음
# 여기 없는 지표가 빠지면 구조 변경으로 보고 실패한다.
OPTIONAL_STATS = {"lbp_total"}
TEAM_STATS = [
    "expected_goals_team", "expected_goals_conceded_team", "touches_in_opp_box_team",
    "poss_won_att_3rd_team", "possession_percentage_team",
    "total_tackle_team", "interception_team",
    # 스타일 분류(ROADMAP E): 경기당 성공 패스·롱볼·크로스 (StatValue = 경기당, SubStatValue = 성공률 %)
    "accurate_pass_team", "accurate_long_balls_team", "accurate_cross_team",
]

PLAYER_KEYS = ("ParticiantId", "ParticipantName", "TeamId", "TeamName", "Positions",
               "StatValue", "SubStatValue", "MinutesPlayed", "MatchesPlayed")
TEAM_KEYS = ("TeamId", "ParticipantName", "StatValue", "SubStatValue", "MatchesPlayed")

_last = [0.0]


class Missing(Exception):
    """파일이 없다 (지표 파일 S3 403/404, football-data 404)."""


def get(url, tries=3):
    """GET → bytes. 헤더는 urllib 기본값 그대로, 리다이렉트는 urllib이 따라간다. gzip이면 푼다.
    네트워크 오류·5xx만 재시도하고, 4xx는 바로 실패한다."""
    last = None
    for i in range(tries):
        wait = PAUSE - (time.time() - _last[0])
        if wait > 0:
            time.sleep(wait)
        try:
            with urllib.request.urlopen(urllib.request.Request(url), timeout=45) as r:
                body, enc = r.read(), r.headers.get("Content-Encoding")
            _last[0] = time.time()
            if enc == "gzip" or body[:2] == b"\x1f\x8b":
                body = gzip.decompress(body)
            return body
        except urllib.error.HTTPError as e:
            _last[0] = time.time()
            head = e.read()[:200]
            if (e.code in (403, 404) and "data.fotmob.com" in url) or (e.code == 404 and "football-data" in url):
                raise Missing(f"{url} → {e.code} {head!r}") from None
            if e.code < 500:
                raise RuntimeError(f"{url} → HTTP {e.code}, 응답 앞부분 {head!r}") from None
            last = f"HTTP {e.code} {head!r}"
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            _last[0] = time.time()
            last = repr(e)
        print(f"  재시도 {i + 1}/{tries} ({last})", file=sys.stderr)
        time.sleep(3 * (i + 1))
    raise RuntimeError(f"{url} 실패: {last}")


def get_json(url):
    body = get(url)
    try:
        return json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise RuntimeError(f"{url} 응답이 JSON이 아님: {body[:200]!r}") from None


def need(obj, path, where):
    """obj에서 path(키 목록)를 따라가 값을 꺼낸다. 없으면 어떤 키가 없는지 말하고 실패."""
    cur = obj
    for i, k in enumerate(path):
        try:
            cur = cur[k]
        except (KeyError, IndexError, TypeError):
            sys.exit(f"구조 변경? {where}: {'.'.join(map(str, path[:i + 1]))} 없음")
    return cur


def check_rows(rows, keys, where):
    for r in rows:
        miss = [k for k in keys if k not in r]
        if miss:
            sys.exit(f"구조 변경? {where}: 행에 {miss} 없음 — {json.dumps(r, ensure_ascii=False)[:200]}")


def season_label(yr):
    return f"{yr}/{yr + 1}"


def stat_file(lid, sid, name, team):
    url = f"https://data.fotmob.com/stats/{lid}/season/{sid}/{name}.json"
    d = get_json(url)
    tl = need(d, ["TopLists", 0], url)
    rows = need(tl, ["StatList"], url)
    check_rows(rows, TEAM_KEYS if team else PLAYER_KEYS, url)
    if not team:                      # 팀색은 팀 파일에만 남긴다 (결론 스트립의 띠). 선수 행에선 용량만 늘린다
        for r in rows:
            r.pop("TeamColor", None)
    return dict(title=tl.get("Title"), subtitle=tl.get("Subtitle"), rows=rows)


# ------------------------------------------------------------------ 경기 결과 (football-data.co.uk)
def fd_date(s, where):
    for fmt in ("%d/%m/%Y", "%d/%m/%y"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            pass
    sys.exit(f"구조 변경? {where}: 날짜 형식을 모름 {s!r}")


def fd_season(lg, yr):
    """끝난 경기 목록과 순위표. CSV가 아직 없으면 Missing."""
    code = f"{yr % 100:02d}{(yr + 1) % 100:02d}"
    url = f"https://www.football-data.co.uk/mmz4281/{code}/{FD_CODE[lg]}.csv"
    body = get(url)
    try:
        text = body.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = body.decode("cp1252")                 # 팀 이름은 ASCII라 영향 없다
    rows = list(csv.DictReader(io.StringIO(text)))
    head = list(rows[0].keys()) if rows else (text.splitlines() or [""])[0].split(",")
    miss = [c for c in FD_COLS if c not in head]
    if miss:
        sys.exit(f"구조 변경? {url}: 열 {miss} 없음 — 응답 앞부분 {body[:200]!r}")
    names = FD_TEAMS[lg]
    unknown = sorted({r[c] for r in rows for c in ("HomeTeam", "AwayTeam")
                      if r["HomeTeam"] and r[c] not in names})
    if unknown:
        sys.exit(f"{url}: 팀 이름 매핑 없음 {unknown} — fetch_fotmob.FD_TEAMS['{lg}']에 FotMob TeamId를 추가할 것")

    matches, seen, blank = [], set(), 0
    for r in rows:
        if not r["HomeTeam"]:
            continue                                  # 파일 끝 빈 줄
        if r["Div"] != FD_CODE[lg]:
            sys.exit(f"{url}: 다른 리그 행 {r['Div']!r}")
        if r["FTHG"] == "" or r["FTAG"] == "":
            blank += 1                                # 결과가 아직 없는 행 — 순위에 넣지 않는다
            continue
        h, a = names[r["HomeTeam"]], names[r["AwayTeam"]]
        if (h, a) in seen:
            sys.exit(f"{url}: 같은 경기가 두 번 {r['HomeTeam']} - {r['AwayTeam']}")
        seen.add((h, a))
        hg, ag = int(r["FTHG"]), int(r["FTAG"])
        ftr = r.get("FTR")
        if ftr and ftr != ("H" if hg > ag else "A" if hg < ag else "D"):
            sys.exit(f"{url}: 점수와 FTR이 안 맞음 {r['HomeTeam']} {hg}-{ag} {r['AwayTeam']} FTR={ftr}")
        dt = fd_date(r["Date"], url)
        matches.append(dict(date=dt.strftime("%Y-%m-%d") + (f" {r['Time']}" if r.get("Time") else ""),
                            home=h, away=a, hg=hg, ag=ag))
    if blank:
        print(f"  {url}: 결과 없는 행 {blank}개는 뺐다")
    matches.sort(key=lambda m: m["date"])
    return matches, table_from(lg, yr, matches)


def overall_key(r):
    return (-(r["gf"] - r["ga"]), -r["gf"], r["id"])


def h2h_order(grp, matches):
    """라리가 동률 그룹 정렬: 동률 팀끼리만의 미니 순위표(승점 → 득실차) → 전체 득실차 → 득점.
    동률 팀끼리 맞대결(쌍마다 홈·원정 2경기)을 다 치르지 않았으면 상대 전적을 건너뛰고 전체 득실차로 간다.
    3팀 이상 동률이면 그 팀들끼리의 경기만으로 미니 순위표를 만든다 (그 안에서 다시 쪼개 재적용하지는 않는다)."""
    ids = {r["id"] for r in grp}
    mini = [m for m in matches if m["home"] in ids and m["away"] in ids]
    if len(mini) < len(ids) * (len(ids) - 1):
        return sorted(grp, key=overall_key)
    mp, mgd = dict.fromkeys(ids, 0), dict.fromkeys(ids, 0)
    for m in mini:
        for tid, gf, ga in ((m["home"], m["hg"], m["ag"]), (m["away"], m["ag"], m["hg"])):
            mp[tid] += 3 if gf > ga else 1 if gf == ga else 0
            mgd[tid] += gf - ga
    return sorted(grp, key=lambda r: (-mp[r["id"]], -mgd[r["id"]]) + overall_key(r))


# 리그별 동률 규칙. 승점이 같은 팀끼리만 적용한다. 모두 같으면 TeamId 순(공식 규정의 페어플레이 점수는 없다).
#   EPL     승점 → 득실차 → 득점
#   La_liga 승점 → 동률 팀끼리 상대 전적(승점 → 득실차) → 전체 득실차 → 득점
TIEBREAK = {"EPL": lambda grp, matches: sorted(grp, key=overall_key), "La_liga": h2h_order}


def table_from(lg, yr, matches):
    """끝난 경기로 순위표를 만든다. 동률은 TIEBREAK[리그]."""
    t = {}
    for m in matches:
        for tid, gf, ga in ((m["home"], m["hg"], m["ag"]), (m["away"], m["ag"], m["hg"])):
            r = t.setdefault(tid, dict(id=tid, played=0, wins=0, draws=0, losses=0, gf=0, ga=0))
            r["played"] += 1
            r["gf"] += gf
            r["ga"] += ga
            r["wins" if gf > ga else "draws" if gf == ga else "losses"] += 1
    ded = POINT_DEDUCTIONS.get((lg, yr), {})
    for r in t.values():
        r["pts"] = 3 * r["wins"] + r["draws"] - ded.get(r["id"], 0)
    by_pts = {}
    for r in t.values():
        by_pts.setdefault(r["pts"], []).append(r)
    rows = [r for p in sorted(by_pts, reverse=True)
            for r in (TIEBREAK[lg](by_pts[p], matches) if len(by_pts[p]) > 1 else by_pts[p])]
    for i, r in enumerate(rows):
        r["rank"] = i + 1
    return rows


class TeamMismatch(Exception):
    """CSV와 FotMob 팀 지표 파일의 팀 목록이 다르다 (시즌 초 첫 라운드가 덜 찬 CSV면 그럴 수 있다)."""


def check_table(lg, yr, table, stats, where):
    """football-data 순위표와 FotMob 팀 지표 파일이 같은 팀·같은 득실인지 대조한다.
    매핑이 틀리면(두 팀 ID가 뒤바뀌는 경우 포함) 득실이 어긋난다. 경기 수가 같은 팀만 비교한다
    (진행 중 시즌은 두 출처의 갱신 시점이 달라 경기 수가 다를 수 있다)."""
    xg = {r["TeamId"]: r for r in stats["expected_goals_team"]["rows"]}
    xga = {r["TeamId"]: r for r in stats["expected_goals_conceded_team"]["rows"]}
    ours = {r["id"] for r in table}
    if ours != set(xg):
        raise TeamMismatch(f"팀이 다르다 — CSV에만 {sorted(ours - set(xg))}, "
                           f"FotMob에만 {[xg[i]['ParticipantName'] for i in set(xg) - ours]}")
    bad, compared = [], 0
    for r in table:
        a, b = xg[r["id"]], xga[r["id"]]
        r["name"] = a["ParticipantName"]              # 사이트에는 FotMob 이름을 그대로 쓴다
        if int(a["MatchesPlayed"]) != r["played"]:
            continue
        compared += 1
        if (int(a["SubStatValue"]), int(b["SubStatValue"])) != (r["gf"], r["ga"]):
            bad.append(f"{r['name']} CSV {r['gf']}-{r['ga']} / FotMob {a['SubStatValue']:g}-{b['SubStatValue']:g}")
    if bad:
        sys.exit(f"{where}: 득실이 FotMob 팀 지표와 다르다 (팀 매핑 확인) — {bad}")
    known = KNOWN_TABLES.get((lg, yr))
    if known:
        got = [(r["id"], r["pts"]) for r in table]
        if got != known:
            name = {r["id"]: r["name"] for r in table}
            bad = [f"{i + 1}위 계산 {name.get(g[0], g[0])} {g[1]} / 기준 {name.get(k[0], k[0])} {k[1]}"
                   for i, (g, k) in enumerate(zip(got, known)) if g != k]
            sys.exit(f"{where}: 끝난 시즌 순위표가 기준(11-14 FotMob)과 다르다 — {bad or (len(got), len(known))}")
    return compared


def warn(msg):
    print(f"⚠ {msg}")
    if os.environ.get("GITHUB_ACTIONS"):          # Actions 실행 요약에도 남긴다
        print(f"::warning title=시즌 초::{msg}")


def main():
    now = datetime.now(timezone.utc)
    cur = now.year if now.month >= SEASON_START_MONTH else now.year - 1
    # 최근 N_SEASONS 시즌 창은 현재 시즌을 포함해 고정한다. 현재 시즌을 빼면 창이 그만큼 줄어든다
    # (더 오래된 시즌을 당겨 오지 않는다 — 백테스트에 필요한 완주 3시즌은 그대로 남는다).
    years = [cur - i for i in range(N_SEASONS)]
    print(f"현재 시즌 {season_label(cur)} (UTC {now:%Y-%m-%d}) · 대상 {[season_label(y) for y in years]}")

    # 1) 경기 결과를 먼저 받는다 — 팀 이름 매핑이 틀리면 지표 파일 240개를 받기 전에 멈춘다.
    fd = {}
    for lg in LEAGUES:
        for yr in years:
            try:
                fd[lg, yr] = fd_season(lg, yr)
            except Missing as e:
                if yr != cur:
                    sys.exit(f"{lg} {season_label(yr)}: football-data CSV 없음 — {e}")
                fd[lg, yr] = None
    for (lg, yr), v in fd.items():
        if v:
            t = v[1]
            print(f"  {lg} {season_label(yr)} 경기 {len(v[0])} · 팀 {len(t)} · 최다 {max(r['played'] for r in t)}경기 · "
                  f"1위 {t[0]['id']} {t[0]['pts']} · 최하위 {t[-1]['id']} {t[-1]['pts']} · 합 {sum(r['pts'] for r in t)}")

    out, skipped = {}, []
    for lg, lid in LEAGUES.items():
        for yr in years:
            key, label = f"{lg}_{yr}", season_label(yr)
            matches, table = fd[lg, yr] or (None, None)
            csv_played = max((r["played"] for r in table or []), default=0)
            team_mp = [0]          # 지금까지 받은 팀 지표 파일의 MatchesPlayed 최댓값

            def skip_current(why):
                n = team_mp[0] or csv_played
                src = "FotMob 팀 지표" if team_mp[0] else "football-data" if table else "자료 없음"
                if n > EARLY_MAX_PLAYED:
                    sys.exit(f"{lg} {label}: {why} — 시즌 초가 아니라서({n}경기 치름, {src} 기준 > "
                             f"{EARLY_MAX_PLAYED}) 구조 변경·차단·누락으로 보고 멈춘다")
                warn(f"{lg} {label} ({n}경기 치름, {src} 기준): {why} — 이 시즌을 빼고 직전 시즌 기준으로 저장한다")
                skipped.append(dict(league=lg, season=label, played=n, reason=why))

            sid = SEASON_IDS[lg].get(yr)
            if sid is None:
                if yr != cur:
                    sys.exit(f"{lg} {label}: SEASON_IDS에 시즌 ID가 없다")
                skip_current("FotMob 시즌 ID가 아직 등록되지 않음 (fetch_fotmob.SEASON_IDS에 사람이 추가)")
                continue
            stats = {}
            for name in TEAM_STATS + PLAYER_STATS:    # 팀 파일 먼저 — 시즌 초 판단에 MatchesPlayed를 쓴다
                try:
                    stats[name] = stat_file(lid, sid, name, name in TEAM_STATS)
                except Missing as e:
                    if name in OPTIONAL_STATS:
                        stats[name] = None
                        continue
                    if yr != cur:
                        sys.exit(f"{key}: 지표 파일 없음 — {e}")
                    skip_current(f"FotMob 지표 파일 {name} 없음 (HTTP {str(e).split(' → ')[-1][:3]})")
                    stats = None
                    break
                if name in TEAM_STATS:
                    team_mp[0] = max([team_mp[0]] + [int(r["MatchesPlayed"]) for r in stats[name]["rows"]])
            if stats is None:
                continue
            if table is None:
                skip_current("football-data 경기 결과 CSV가 아직 없음")
                continue
            if yr != cur and any(r["played"] < 2 * (len(table) - 1) for r in table):
                sys.exit(f"{key}: 지난 시즌인데 football-data 경기가 덜 찼다 (최소 {min(r['played'] for r in table)}경기)")
            try:
                n_cmp = check_table(lg, yr, table, stats, key)
            except TeamMismatch as e:
                if yr != cur:
                    sys.exit(f"{key}: {e}")
                skip_current(f"football-data와 FotMob의 {e}")
                continue
            n_players = len(stats["mins_played"]["rows"])
            absent = [n for n, v in stats.items() if v is None]
            print(f"{key} ({label}, 시즌ID {sid}): 팀 {len(table)}개 · 최다 {team_mp[0]}경기(FotMob) / "
                  f"{csv_played}경기(football-data) · 득실 대조 {n_cmp}팀 · 선수 {n_players}명 · "
                  f"지표 {len(stats) - len(absent)}개 · 경기 {len(matches)}"
                  + (f" · 없음: {', '.join(absent)}" if absent else ""))
            out[key] = dict(league_id=lid, season_id=sid, season=label,
                            table=table, matches=matches, stats=stats)

    # 한 리그라도 현재 시즌을 뺐으면 모든 리그에서 뺀다 — 리그마다 기준 시즌·최근 폼이 갈리지 않게.
    if skipped:
        yrs = {int(x["season"].split("/")[0]) for x in skipped}
        for k in [k for k in out if int(k.rsplit("_", 1)[1]) in yrs]:
            warn(f"{k}: 다른 리그의 새 시즌 자료가 아직 없어 같이 뺀다")
            del out[k]

    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    tmp = OUT + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, OUT)
    with open(STATUS, "w", encoding="utf-8") as f:          # 매번 새로 쓴다 (지난 실행 상태가 남지 않게)
        json.dump(dict(skipped=skipped, seasons=sorted(out)), f, ensure_ascii=False, indent=1)
    for k in sorted(out):                                  # 순위 상위 5팀 (로그 확인용)
        t = out[k]["table"]
        print(f"  {k} 상위 5: " + " · ".join(f"{r['rank']}. {r['name']} {r['pts']}" for r in t[:5])
              + f" … {t[-1]['rank']}. {t[-1]['name']} {t[-1]['pts']} · 합 {sum(r['pts'] for r in t)}")
    print(f"\n저장: {os.path.abspath(OUT)} ({os.path.getsize(OUT) / 1e6:.1f} MB)"
          + (f" · 시즌 초라 뺀 시즌: {sorted({x['season'] for x in skipped})}" if skipped else ""))


if __name__ == "__main__":
    main()
