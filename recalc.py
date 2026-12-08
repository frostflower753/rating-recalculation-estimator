import bisect
import hashlib
import json
import math
import os
import re
import statistics
import subprocess
import time
import urllib.error
import urllib.request
from collections import defaultdict
from datetime import datetime, timezone, timedelta

# 初参加者の内部レート（ABC430 以降は全コンテスト共通で 1200: https://atcoder.jp/posts/1591）
DEFAULT_APERF = 1200.0
# 上限なし（AGC 等）を表すパフォーマンス上限
NO_CAP = 99999

# 設定すると取得した JSON をこのディレクトリにキャッシュする（開発時の再実行用）
CACHE_DIR = os.environ.get("RECALC_CACHE_DIR")
# キャッシュの有効期限（時間）。0 にすると常に取り直す。
# 退会・BAN で results/json から消えたユーザーを反映するため、期限なしでは使わない。
CACHE_MAX_AGE_HOURS = float(os.environ.get("RECALC_CACHE_MAX_AGE_HOURS", "6"))


class FetchError(Exception):
    """リトライしても取得できなかった（404 以外の失敗）"""


def _read_cache(cache_path):
    try:
        with open(cache_path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return None  # 壊れたキャッシュは無かったことにして取り直す


def _write_cache(cache_path, data):
    os.makedirs(CACHE_DIR, exist_ok=True)
    tmp = cache_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp, cache_path)


def fetch_json_with_retry(url, retries=3, wait_after_request=0.8, use_cache=True):
    """JSON を取得する。404 なら None、それ以外でリトライしても失敗したら FetchError。"""
    cache_path = None
    if CACHE_DIR and use_cache:
        cache_path = os.path.join(CACHE_DIR, hashlib.sha1(url.encode()).hexdigest() + ".json")
        fresh = (os.path.exists(cache_path)
                 and time.time() - os.path.getmtime(cache_path) < CACHE_MAX_AGE_HOURS * 3600)
        cached = _read_cache(cache_path) if fresh else None
        if cached is not None:
            return cached

    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'
            })
            with urllib.request.urlopen(req, timeout=30) as res:
                data = json.loads(res.read().decode('utf-8'))
            if cache_path and data:
                try:
                    _write_cache(cache_path, data)
                except OSError as e:
                    print(f"  警告: キャッシュに書き込めません ({cache_path}): {e}", flush=True)
            return data
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            wait = 2.0 * (attempt + 1)
            print(f"  HTTP {e.code} ({url}) -> {wait}s後にリトライ", flush=True)
            time.sleep(wait)
        except Exception as e:
            wait = 2.0 * (attempt + 1)
            print(f"  通信エラー ({url}): {e} -> {wait}s後にリトライ", flush=True)
            time.sleep(wait)
        finally:
            # 成否にかかわらずリクエストの間隔を空ける
            time.sleep(wait_after_request)
    raise FetchError(url)


def download_contest(cid):
    """results/json の行を返す。まだレート更新されていない（404/空）なら []。

    standings/json には OldRating / Performance / NewRating / ContestType が無く、
    Competitions もコンテスト前の値になるため、フォールバック先には使わない。
    """
    data = fetch_json_with_retry(f"https://atcoder.jp/contests/{cid}/results/json")
    if data is None:
        return []
    if not isinstance(data, list):
        raise FetchError(f"{cid}: results/json の形式が想定外です ({type(data).__name__})")
    return data


def download_aperfs(cid):
    """ac-predictor が公開しているコンテスト開始時点の APerf（無い/壊れている場合は空）"""
    try:
        data = fetch_json_with_retry(f"https://data.ac-predictor.com/aperfs/{cid}.json")
    except FetchError:
        print(f"  {cid}: ac-predictor の APerf を取得できず（推定値で代用）", flush=True)
        return {}
    if not isinstance(data, dict):
        return {}
    return {u: float(a) for u, a in data.items()
            if isinstance(a, (int, float)) and math.isfinite(a)}


def perf_cap_from_rate_change(rate_change):
    """kenkoooo の rate_change（例: ' ~ 1999', '1200 ~ 2799', '2000 ~'）からパフォーマンス上限を求める。
    公式の上限は Rated 範囲の上限 + 401（範囲上限が無い/4000 以上なら上限なし）。"""
    s = (rate_change or "").replace("～", "~").strip()
    if "~" not in s:
        return NO_CAP
    m = re.match(r"\s*(\d+)", s.split("~", 1)[1])
    if not m:
        if s.split("~", 1)[1].strip():
            print(f"  警告: rate_change '{rate_change}' の上限を解釈できないため上限なしとして扱います", flush=True)
        return NO_CAP
    upper = int(m.group(1))
    if upper >= 4000:
        return NO_CAP
    return upper + 401


def f_correction(n):
    num_f = (0.81 * (1.0 - (0.81 ** n))) / 0.19
    den_f = (0.9 * (1.0 - (0.9 ** n))) / 0.10
    f_inf = math.sqrt(0.81 / 0.19) / 9.0
    return (math.sqrt(num_f) / den_f - f_inf) / (math.sqrt(0.81) / 0.9 - f_inf) * 1200.0


def unpositivize_rating(rating):
    if rating >= 400:
        return float(rating)
    # 表示レート 0 は補正後 [0, 0.5) の丸めなので、その中央 0.25 とみなす
    return 400.0 + 400.0 * math.log(max(rating, 0.25) / 400.0)


def initial_raw_rating(old_rating, k, first_perf, new_rating_after_first):
    """k 回参加済みユーザーの、期間内最初のコンテスト直前の内部レート（400 未満補正前）。

    通常は旧レートを逆変換する。旧レートが 0（補正後のレートが 0.5 未満で丸められた）の場合は
    旧レートから戻せないので、最初のコンテストの (Performance, NewRating) から逆算する。
    """
    if old_rating > 0:
        return unpositivize_rating(old_rating)
    if new_rating_after_first > 0:
        rd = 9.0 * (1.0 - (0.9 ** k))
        rn_after = 0.9 * (rd + 1.0) * (2.0 ** ((unpositivize_rating(new_rating_after_first)
                                                 + f_correction(k + 1)) / 800.0))
        rn = rn_after / 0.9 - 2.0 ** (first_perf / 800.0)
        if rn > 0:
            return 800.0 * math.log2(rn / rd) - f_correction(k)
    return unpositivize_rating(0)


def estimate_k_fallback(old_rating, first_perf, new_rating_after_first):
    """Competitions が使えない場合の参加回数 k の推定。
    最初のコンテストの (OldRating, Performance, NewRating) に最も合う k を総当たりで探す。"""
    raw_old = unpositivize_rating(old_rating)
    best_k, best_diff = 15, 1e9
    for k in range(1, 35):
        r_den = 9.0 * (1.0 - (0.9 ** k))
        r_num = (2.0 ** ((raw_old + f_correction(k)) / 800.0)) * r_den
        next_r_num = 0.9 * (r_num + (2.0 ** (first_perf / 800.0)))
        next_r_den = 0.9 * (r_den + 1.0)
        sim_raw = 800.0 * math.log2(next_r_num / next_r_den) - f_correction(k + 1)
        if sim_raw < 400.0:
            sim_raw = 400.0 * math.exp((sim_raw - 400.0) / 400.0)
        diff = abs(round(sim_raw) - new_rating_after_first)
        if diff < best_diff:
            best_diff, best_k = diff, k
            if diff == 0:
                break
    return best_k


def k_bucket(k):
    if k <= 10:
        return k
    for hi in (15, 20, 30, 50):
        if k <= hi:
            return hi
    return 999


def build_initial_states(first_seen, appearances, competitions, aperfs_by_contest):
    """各ユーザーの ABC430 以降最初の出場直前の状態 (count, rate_num, rate_den, aperf_num) を作る。

    - k（それまでの Rated 参加回数）は Competitions − 期間内の出場回数 で求める。
    - rate_num / rate_den は旧レートと k から厳密に復元できる。
    - APerf は ac-predictor の値を優先し、無い場合は
      「内部レート + f(k) + 残差補正」で推定する（ac-predictor-temporary-fix と同じ方針）。
      残差補正は、APerf が分かっているユーザーの (真の APerf − 内部レート − f(k)) の中央値。
    """
    base = {}
    k_source = defaultdict(int)
    for uid, (cid, old_r, first_perf, new_r) in first_seen.items():
        # 初参加かどうかは旧レートではなく参加回数で判定する
        # （表示レートが 0 に丸められた経験者がいるため）
        comp = competitions.get(uid)
        k = comp - appearances[uid] if comp is not None else None
        if k is not None and k >= 1:
            k_source["competitions"] += 1
        elif old_r > 0:
            k = estimate_k_fallback(old_r, first_perf, new_r)
            k_source["fallback"] += 1
        else:
            continue  # 初参加
        raw_old = initial_raw_rating(old_r, k, first_perf, new_r)
        base[uid] = (k, raw_old + f_correction(k), old_r, cid)

    # 残差補正テーブル
    by_2d, by_k, all_res = defaultdict(list), defaultdict(list), []
    for uid, (k, est, old_r, cid) in base.items():
        true_aperf = aperfs_by_contest.get(cid, {}).get(uid)
        if true_aperf is None:
            continue
        res = true_aperf - est
        by_2d[(k_bucket(k), min(old_r // 400, 7))].append(res)
        by_k[k_bucket(k)].append(res)
        all_res.append(res)
    global_med = statistics.median(all_res) if all_res else 0.0

    def residual(k, old_r):
        v = by_2d.get((k_bucket(k), min(old_r // 400, 7)), [])
        if len(v) >= 30:
            return statistics.median(v)
        v = by_k.get(k_bucket(k), [])
        if len(v) >= 30:
            return statistics.median(v)
        return global_med

    states = {}
    n_known = 0
    for uid, (k, est, old_r, cid) in base.items():
        rate_den = 9.0 * (1.0 - (0.9 ** k))
        rate_num = rate_den * (2.0 ** (est / 800.0))
        aperf = aperfs_by_contest.get(cid, {}).get(uid)
        if aperf is None:
            aperf = est + residual(k, old_r)
        else:
            n_known += 1
        states[uid] = (k, rate_num, rate_den, aperf * rate_den)

    print(f"初期状態: 経験者 {len(base)}人 (APerf: ac-predictor {n_known}人 / 推定 {len(base) - n_known}人, "
          f"残差中央値 {global_med:+.1f}) k算出: {dict(k_source)}", flush=True)
    return states


def check_no_gaps(target_contests, results, skipped):
    """results が空のコンテストは「まだレート更新されていない」ものに限ってスキップできる。

    アルゴリズムのレート更新はコンテストの順に行われるので、未更新のコンテストは
    取得できた最後のコンテストより後ろにしか現れない。それより前に空のコンテストがあれば
    取得漏れなので（k や履歴がずれる）、出力前に異常終了する。
    """
    if not results:
        return
    order = {c["id"]: i for i, c in enumerate(target_contests, 1)}
    last_loaded = max(order[cid] for cid, _, _ in results)
    gaps = [cid for i, cid in skipped if i < last_loaded]
    if gaps:
        raise RuntimeError(
            "レート更新済みのはずのコンテストの results を取得できませんでした: " + ", ".join(gaps))


def check_no_dropped_contests(prev_path, loaded_cids):
    """前回の公開データに含まれていたコンテストが今回欠けていたら、上書きせずに止める。

    最後尾の回が一時的に取得できない、全回が 404 になる、などの場合に、
    履歴の短い（または空の）JSON で上書きするのを防ぐ。
    """
    if not loaded_cids:
        raise RuntimeError("Rated 参加者のいるコンテストを 1 件も取得できませんでした")
    try:
        with open(prev_path, encoding="utf-8") as f:
            prev = json.load(f)
    except (OSError, json.JSONDecodeError):
        return  # 前回データが無い（初回）場合は比較しない
    prev_cids = {h["contest"] for u in prev.get("users", {}).values() for h in u.get("history", [])}
    dropped = sorted(prev_cids - {cid.upper() for cid in loaded_cids})
    if dropped:
        raise RuntimeError("前回のデータに含まれていたコンテストを取得できませんでした: " + ", ".join(dropped))


# 除外する割合がこれを超えたら判定の異常とみなして止める
MAX_REMOVED_RATIO = 0.10


def detect_removed_users(results):
    """退会・BAN したユーザーを results/json だけから判定する（追加の通信なし）。

    退会・BAN したユーザーも results/json に Rated の行として残るが、各行の AtCoderRank
    （取得時点のランキング順位）は、ランキングから外れたことで -1 になるか、外れた時点の
    値のまま止まる。一方、ランキングにいるユーザーは同じ Rating なら同じ AtCoderRank になる。
    そこで、レートごとに最も多い順位を「正しい順位」とし、それと合わないユーザーを除外する。

    - 同じレートのユーザーが 1 人しかいない場合は、前後のレートの順位の間にあるかで判定する。
    - 2 人以上の順位どうしで票数が並ぶレートと、前後のレートと順位が矛盾するレートは、
      判定を保留する（-1 だけ除外する）。現役を誤って除外するより、見逃すほうを選ぶ。
    - レート 0、Rating / AtCoderRank が無い、比べられる順位が 1 つも無い参加者は、判定せずに残す。
    - ランキングは直近 2 年間 Rated 参加がないユーザーを外すため、対象期間が 2 年を超えたら見直すこと。
    - 判定結果（ユーザー名）はログにも出力にも出さない。
    """
    snap = {}        # 判定に使える順位情報（Unrated の行も「正しい順位」の票に使う）
    rated_uids = set()  # 再計算に含まれる Rated 参加者（main の抽出条件と同じ）
    mismatched = 0
    for _, _, rows in results:
        for r in rows:
            uid = r.get("UserScreenName")
            if not uid:
                continue
            if r.get("IsRated"):
                rated_uids.add(uid)
            if "AtCoderRank" not in r or "Rating" not in r:
                continue
            key = (r["Rating"], r["AtCoderRank"])
            if uid in snap and snap[uid] != key:
                mismatched += 1
            snap[uid] = key
    if mismatched:
        # 取得の途中でレート更新があった等。順位の比較が成り立たないので止める。
        raise RuntimeError(f"同じユーザーの Rating / AtCoderRank がコンテスト間で異なります（{mismatched}件）")

    by_rating = defaultdict(lambda: defaultdict(int))
    for rating, rank in snap.values():
        if rank > 0:
            by_rating[rating][rank] += 1
    canonical = {}
    held = set()  # 判定を保留するレート（退会・BAN が確実な -1 だけ除外する）
    for rating, counts in by_rating.items():
        ranked = sorted(counts.values(), reverse=True)
        if ranked[0] >= 2 and len(ranked) > 1 and ranked[0] == ranked[1]:
            # 2 人以上の順位どうしで票数が並ぶ（現役と凍結が同数など）。どちらが正しいか
            # results/json だけでは決められないので保留する。
            held.add(rating)
        elif ranked[0] >= 2:
            canonical[rating] = max(counts, key=counts.get)

    # 正しい順位は「レートが高いほど小さい」はず。前後と矛盾する組は、どちらかが凍結した
    # 順位の多数派なので、両方とも使わず保留にする（矛盾がなくなるまで繰り返す）。
    while True:
        known = sorted(canonical)
        bad = set()
        for lo, hi in zip(known, known[1:]):
            if canonical[hi] >= canonical[lo]:
                bad.update((lo, hi))
        if not bad:
            break
        for rating in bad:
            del canonical[rating]
            held.add(rating)

    def neighbors(rating):
        i = bisect.bisect_left(known, rating)
        lower = canonical[known[i - 1]] if i > 0 else None             # 下のレートの順位（大きい）
        j = bisect.bisect_right(known, rating)
        higher = canonical[known[j]] if j < len(known) else None       # 上のレートの順位（小さい）
        return higher, lower

    removed = set()
    n_missing = n_mismatch = n_held = n_unjudgeable = 0
    for uid in rated_uids:
        if uid not in snap:
            n_unjudgeable += 1
            continue  # Rating / AtCoderRank が無く判定できない
        rating, rank = snap[uid]
        if rating <= 0:
            n_unjudgeable += 1
            continue  # レート 0 は判定できない
        if rank == -1:
            removed.add(uid)
            n_missing += 1
        elif rating in held:
            n_held += 1
        elif rating in canonical:
            if rank != canonical[rating]:
                removed.add(uid)
                n_mismatch += 1
        else:
            higher, lower = neighbors(rating)
            if higher is None and lower is None:
                n_unjudgeable += 1  # 比べられる順位が 1 つも無い
            elif (higher is not None and rank <= higher) or (lower is not None and rank >= lower):
                removed.add(uid)
                n_mismatch += 1

    # 異常検知の分母は順位情報がある Rated 参加者に限る（欠損が多いと割合が薄まり、すり抜けるため）。
    # 表示用の総数（rated_users）は再計算に含まれる Rated 参加者全員のまま。
    n_with_rank = sum(1 for uid in rated_uids if uid in snap)
    ratio = len(removed) / max(n_with_rank, 1)
    print(f"退会・BAN と判定: {len(removed)}人 / 順位情報のある Rated 参加者 {n_with_rank}人 ({ratio:.1%}) "
          f"[Rated 参加者 {len(rated_uids)}人, 順位 -1: {n_missing}人, 順位不一致: {n_mismatch}人, "
          f"判定保留: {n_held}人, 判定不能: {n_unjudgeable}人]",
          flush=True)
    if ratio > MAX_REMOVED_RATIO:
        raise RuntimeError(f"退会・BAN と判定した割合が大きすぎます（{ratio:.1%}）")
    # 公開用の集計（人数のみ。ユーザー名は含めない）
    stats = {
        "rated_users": len(rated_uids),
        "removed_users": len(removed),
        "rank_missing": n_missing,
        "rank_mismatch": n_mismatch,
        "held_users": n_held,
        "unjudgeable_users": n_unjudgeable,
    }
    return removed, stats


def main():
    t0 = time.time()
    print("C++コンパイル中...", flush=True)
    subprocess.run(["g++", "-O3", "recalc.cpp", "-o", "recalc_bin"], check=True)

    print("コンテスト一覧を取得中...", flush=True)
    contests = fetch_json_with_retry("https://kenkoooo.com/atcoder/resources/contests.json", use_cache=False)
    if not isinstance(contests, list):
        raise RuntimeError("kenkoooo のコンテスト一覧（contests.json）を取得できませんでした")
    abc430 = next((c for c in contests if c["id"] == "abc430"), None)
    start_epoch = abc430["start_epoch_second"] if abc430 else 1760000000

    # Rated のコンテストをすべて候補にする（ヒューリスティックは results の ContestType で除外）
    target_contests = [
        c for c in contests
        if c["start_epoch_second"] >= start_epoch
        and c["rate_change"] != "-"
        and not c["id"].startswith("ahc")
    ]
    target_contests.sort(key=lambda x: x["start_epoch_second"])
    print(f"候補コンテスト数: {len(target_contests)}件", flush=True)

    # 取得に失敗したコンテストがあると、その参加者の k（= Competitions − 出場回数）がずれるため、
    # download_contest が FetchError を投げたらそのまま異常終了させる（壊れたデータを出さない）。
    results = []
    skipped = []
    for i, c in enumerate(target_contests, 1):
        cid = c["id"]
        rows = download_contest(cid)
        if rows and any(r.get("ContestType", 0) != 0 for r in rows):
            print(f"  {cid}: アルゴリズム以外のコンテストのため除外", flush=True)
        elif rows:
            results.append((cid, c["rate_change"], rows))
        else:
            skipped.append((i, cid))
        if i % 10 == 0 or i == len(target_contests):
            print(f"進捗: {i}/{len(target_contests)}件 (成功: {len(results)}件, スキップ: {len(skipped)}件) [{time.time() - t0:.1f}s]", flush=True)

    check_no_gaps(target_contests, results, skipped)
    if skipped:
        print(f"results 未公開のためスキップ: {', '.join(cid for _, cid in skipped)}", flush=True)

    # 退会・BAN したユーザーは results/json に残っているので、判定して全コンテストから除く
    removed, removal_stats = detect_removed_users(results)

    # Rated 参加者を抽出
    contest_rows = []
    first_seen = {}
    appearances = defaultdict(int)
    competitions = {}
    for cid, rate_change, rows in results:
        alive = [
            r for r in rows
            if r.get("IsRated") and r.get("UserScreenName") and r["UserScreenName"] not in removed
        ]
        if not alive:
            continue
        rank_key = "Place" if "Place" in alive[0] else "Rank"
        alive.sort(key=lambda x: x[rank_key])
        contest_rows.append((cid, rate_change, rank_key, alive))
        for r in alive:
            uid = r["UserScreenName"]
            appearances[uid] += 1
            if uid not in first_seen:
                first_seen[uid] = (cid, r.get("OldRating", 0), r.get("Performance", 0),
                                   r.get("NewRating", r.get("Rating", 0)))
            if "Competitions" in r:
                competitions[uid] = r["Competitions"]

    # 各ユーザーが初登場したコンテストの APerf を ac-predictor から取得
    need = sorted({v[0] for v in first_seen.values() if v[1] > 0})
    print(f"ac-predictor の APerf を取得中（{len(need)}件）...", flush=True)
    aperfs_by_contest = {cid: download_aperfs(cid) for cid in need}
    missing = [cid for cid, a in aperfs_by_contest.items() if not a]
    if missing:
        print(f"  APerf データなし: {', '.join(missing)}", flush=True)

    init_states = build_initial_states(first_seen, appearances, competitions, aperfs_by_contest)

    user_to_idx = {}
    contest_blocks = []
    for cid, rate_change, rank_key, alive in contest_rows:
        cap = perf_cap_from_rate_change(rate_change)
        lines = [f"{cid.upper()} {DEFAULT_APERF} {cap} {len(alive)}"]
        for r in alive:
            uid = r["UserScreenName"]
            if uid not in user_to_idx:
                user_to_idx[uid] = len(user_to_idx)
            lines.append(f"{user_to_idx[uid]} {r[rank_key]} {r.get('Performance', 0)} "
                         f"{r.get('NewRating', r.get('Rating', 0))}")
        contest_blocks.append("\n".join(lines))

    header = [f"{len(user_to_idx)} {len(contest_blocks)}"]
    users_part = []
    for uid in user_to_idx:
        st = init_states.get(uid, (0, 0.0, 0.0, 0.0))
        users_part.append(f"{uid} {st[0]} {st[1]:.10f} {st[2]:.10f} {st[3]:.10f}")
    cpp_input = "\n".join(header + users_part + contest_blocks) + "\n"

    print(f"C++計算実行中（ユーザー数: {len(user_to_idx)}人 / コンテスト数: {len(contest_blocks)}件）...", flush=True)
    proc = subprocess.run(
        ["./recalc_bin"],
        input=cpp_input.encode("utf-8"),
        capture_output=True,
        check=True
    )

    cpp_json = json.loads(proc.stdout.decode("utf-8"))
    check_no_dropped_contests("recalc_data.json", [cid for cid, _, _, _ in contest_rows])
    jst = timezone(timedelta(hours=9))
    cpp_json["updated_at"] = datetime.now(jst).strftime("%Y-%m-%d %H:%M JST")
    cpp_json["removal"] = removal_stats

    with open("recalc_data.json", "w", encoding="utf-8") as f:
        json.dump(cpp_json, f, ensure_ascii=False, separators=(",", ":"))

    print(f"全処理完了！ [{time.time() - t0:.1f}s]", flush=True)


if __name__ == "__main__":
    main()
