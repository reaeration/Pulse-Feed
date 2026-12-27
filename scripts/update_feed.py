
#!/usr/bin/env python3
"""
PulseFeed Daily Briefing Updater (GitHub Actions -> data/feed.json)
Runs daily around 07:00 KST via GitHub Actions:
1. Pre-filters RSS & arXiv candidates against normalized URLs and raw English titles already in feed.json.
2. Summarizes genuinely new items via Google GenAI SDK (Gemini API) with active free-tier model fallback
   and deterministic candidate_id -> source URL binding.
3. Deduplicates generated and existing items using canonical URLs, raw titles, and Korean/English
   title-keyword similarity, then writes updated data/feed.json (newest date at the top).
"""

import datetime
import difflib
import json
import os
import pathlib
import re
import sys
import urllib.parse
import urllib.request
import feedparser
from google import genai
from google.genai import types

ROOT_DIR = pathlib.Path(__file__).resolve().parents[1]
FEED_JSON_PATH = ROOT_DIR / "data" / "feed.json"
KST = datetime.timezone(datetime.timedelta(hours=9))

RSS_SOURCES = {
    "global_ai": [
        ("TechCrunch AI", "https://techcrunch.com/category/artificial-intelligence/feed/"),
        ("Google AI Blog", "https://blog.google/technology/ai/rss/"),
        ("The Verge AI", "https://www.theverge.com/rss/ai-artificial-intelligence/index.xml"),
        ("MIT Tech Review", "https://www.technologyreview.com/feed/"),
    ],
    "engineering": [
        ("Metrology News", "https://metrology.news/feed/"),
        ("Automation World", "https://www.automationworld.com/rss.xml"),
        ("IEEE Spectrum AI", "https://spectrum.ieee.org/feeds/topic/artificial-intelligence.rss"),
    ],
    "finance": [
        ("CNBC Tech", "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=19854910"),
        ("CNBC Finance", "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=10000664"),
        ("CoinDesk", "https://www.coindesk.com/arc/outboundfeeds/rss/"),
    ],
    "kr_policy": [
        (
            "Google News KR AI 법·규제",
            "https://news.google.com/rss/search?q="
            + urllib.parse.quote('"AI기본법" OR "인공지능 규제" OR "고영향 AI" OR "인공지능 법안" when:1d')
            + "&hl=ko&gl=KR&ceid=KR:ko",
        ),
    ],
}

ARXIV_QUERIES = [
    ("arXiv AI/Agents", "cat:cs.AI+OR+cat:cs.LG", 8),
    ("arXiv Engineering/Robotics/PDE", "cat:cs.CE+OR+cat:cs.RO", 6),
    ("arXiv Quant Finance", "cat:q-fin.TR+OR+cat:q-fin.PM+OR+cat:q-fin.CP", 5),
]

DEFAULT_FREE_MODELS = [
    "gemini-3.8-flash",
    "gemini-3.5-flash-lite",
    "gemini-helium",
    "gemini-4-hydrogen",
    "gemini-3.6-flash",
    "gemini-3.1-flash-lite",
]

TRACKING_QUERY_KEYS = {
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "ncid", "ref", "fbclid", "gclid", "mc_cid", "mc_eid", "guccounter",
}

HUB_INDEX_PATHS = {
    "/news", "/blog", "/feed", "/news.html", "/ai-news-today",
    "/ai-agent-news/this-week", "/category/artificial-intelligence",
    "/list/q-fin.tr/current", "/editors-blog",
}

KO_STOPWORDS = {
    "2026년", "2027년", "출시", "공개", "발표", "확산", "부상", "우려", "관련",
    "통해", "대한", "위한", "기반", "신규", "최신", "주요", "연구", "논문",
    "모델", "기술", "기업", "시장", "동향", "전망", "가운데", "속에", "대비",
    "최대", "이상", "이하", "수준", "도입", "추진", "강화", "확대", "논란",
}

GENERIC_EN_TOKENS = {
    "ai", "llm", "llms", "gpt", "claude", "gemini", "openai", "anthropic",
    "google", "meta", "nvidia", "arxiv", "model", "models", "agent", "agents",
    "pro", "max", "flash", "api", "cad", "cae", "btc", "etf", "sec", "eu", "us",
}


def clean_html_tags(raw: str) -> str:
    text = re.sub(r"<[^>]+>", " ", raw or "")
    return " ".join(text.split())


def normalize_url(url: str) -> str:
    raw = (url or "").strip()
    if not raw.startswith(("http://", "https://")):
        return ""
    try:
        parsed = urllib.parse.urlsplit(raw)
        host = parsed.netloc.lower()
        if host.startswith("www."):
            host = host[4:]
        path = re.sub(r"/+", "/", parsed.path or "").rstrip("/")

        # Canonicalize arXiv URLs: /pdf/2612.38572v1.pdf or /html/2612.38572v1 -> /abs/2612.38572
        if "arxiv.org" in host:
            m = re.search(r"/(?:abs|pdf|html)/(\d{4}\.\d{4,5})(?:v\d+)?(?:\.pdf)?", path)
            if m:
                return f"arxiv.org/abs/{m.group(1)}"

        # Ignore bare domain or generic roundup/category index pages for URL-level matching
        if not path or path.lower() in HUB_INDEX_PATHS:
            return ""

        kept_q = [
            (k, v)
            for k, v in urllib.parse.parse_qsl(parsed.query, keep_blank_values=False)
            if k.lower() not in TRACKING_QUERY_KEYS and not k.lower().startswith("utm_")
        ]
        query_str = ("?" + urllib.parse.urlencode(sorted(kept_q))) if kept_q else ""
        return f"{host}{path}{query_str}"
    except Exception:
        return ""


def normalize_raw_title(title: str) -> str:
    cleaned = re.sub(r"[^a-z0-9가-힣]+", " ", (title or "").lower()).strip()
    return " ".join(cleaned.split())


def extract_distinctive_en_terms(text: str) -> set:
    terms = set()
    for tok in re.findall(r"[A-Za-z][A-Za-z0-9_.-]{2,}", text or ""):
        low = tok.lower().strip(".-_")
        if len(low) >= 4 and low not in GENERIC_EN_TOKENS:
            terms.add(low)
    for num_id in re.findall(r"\b\d{4}\.\d{4,5}\b", text or ""):
        terms.add(num_id)
    return terms


def extract_title_tokens(title: str) -> set:
    cleaned = re.sub(r"[^\w가-힣-]+", " ", (title or "").lower())
    tokens = set()
    for tok in cleaned.split():
        tok = tok.strip("-_")
        if len(tok) < 2 or tok in KO_STOPWORDS:
            continue
        if re.match(r"^[가-힣]{3,}$", tok) and tok[-1] in "은는이가을를의에로과와도만":
            tok = tok[:-1]
        if len(tok) >= 2 and tok not in KO_STOPWORDS:
            tokens.add(tok)
    return tokens


def is_duplicate_card(candidate: dict, seen_items: list) -> bool:
    cand_urls = {
        normalize_url(s.get("url", ""))
        for s in (candidate.get("sources") or [])
        if isinstance(s, dict)
    } - {""}
    cand_raw_titles = {
        normalize_raw_title(t)
        for t in (candidate.get("rawTitles") or [])
        if t
    } - {""}

    cand_title = str(candidate.get("title") or "").strip()
    cand_tokens = extract_title_tokens(cand_title)
    cand_en = extract_distinctive_en_terms(cand_title)
    cand_norm_title = normalize_raw_title(cand_title)

    for prev in seen_items:
        if not isinstance(prev, dict):
            continue

        prev_title = str(prev.get("title") or "").strip()
        prev_norm_title = normalize_raw_title(prev_title)
        prev_tokens = extract_title_tokens(prev_title)
        prev_en = extract_distinctive_en_terms(prev_title)
        seq_ratio = (
            difflib.SequenceMatcher(None, cand_norm_title, prev_norm_title).ratio()
            if (cand_norm_title and prev_norm_title)
            else 0.0
        )

        # 1. Exact raw English RSS/arXiv title match
        prev_raw_titles = {
            normalize_raw_title(t)
            for t in (prev.get("rawTitles") or [])
            if t
        } - {""}
        if cand_raw_titles and prev_raw_titles and (cand_raw_titles & prev_raw_titles):
            return True

        # 2. Canonical article URL overlap paired with minimal topical overlap
        # (prevents two unrelated seeded items citing the same multi-story roundup URL from colliding)
        prev_urls = {
            normalize_url(s.get("url", ""))
            for s in (prev.get("sources") or [])
            if isinstance(s, dict)
        } - {""}
        if cand_urls and prev_urls and (cand_urls & prev_urls):
            if (cand_tokens & prev_tokens) or (cand_en & prev_en) or seq_ratio >= 0.25:
                return True

        # 3. Translated Korean headline & distinctive proper-noun similarity
        if not cand_title or not prev_title:
            continue
        if cand_norm_title == prev_norm_title or seq_ratio >= 0.64:
            return True

        if cand_tokens and prev_tokens:
            inter = cand_tokens & prev_tokens
            union = cand_tokens | prev_tokens
            jaccard = len(inter) / max(len(union), 1)
            min_overlap = len(inter) / max(min(len(cand_tokens), len(prev_tokens)), 1)
            if jaccard >= 0.42 or (len(inter) >= 4 and min_overlap >= 0.58):
                return True

            # Shared distinctive English term in headline (e.g. "pace-quitting", "2612.38572") + Korean overlap
            if (cand_en & prev_en) and (len(inter) >= 2 or seq_ratio >= 0.40):
                return True

    return False


def deduplicate_existing_items(items: list) -> tuple[list, int]:
    """
    Walks existing feed items from oldest to newest so the earliest day's card is kept
    and any subsequent repeat on a later day is removed. Returns (cleaned_newest_first, removed_count).
    """
    kept_chronological = []
    removed = 0
    for item in reversed(items):
        if not isinstance(item, dict):
            continue
        if is_duplicate_card(item, kept_chronological):
            removed += 1
            print(f"[DEDUP] Removed existing duplicate card ({item.get('date')}): {item.get('title')}")
        else:
            kept_chronological.append(item)
    kept_chronological.reverse()
    return kept_chronological, removed


def fetch_rss_candidates(seen_norm_urls: set, seen_raw_titles: set, max_per_feed: int = 6) -> tuple[dict, dict]:
    collected = {}
    candidate_map = {}
    counter = 1
    cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=26)

    for group, feeds in RSS_SOURCES.items():
        items = []
        for label, url in feeds:
            try:
                parsed = feedparser.parse(url)
                for entry in parsed.entries[:max_per_feed]:
                    title = clean_html_tags(entry.get("title") or "")
                    link = (entry.get("link") or "").strip()
                    summary = clean_html_tags(entry.get("summary") or entry.get("description") or "")
                    if not title or not link:
                        continue
                    if entry.get("published_parsed"):
                        pub_dt = datetime.datetime(*entry.published_parsed[:6], tzinfo=datetime.timezone.utc)
                        if pub_dt < cutoff:
                            continue

                    norm_u = normalize_url(link)
                    norm_t = normalize_raw_title(title)
                    if (norm_u and norm_u in seen_norm_urls) or (norm_t and norm_t in seen_raw_titles):
                        continue

                    cid = f"R{counter:03d}"
                    counter += 1
                    rec = {
                        "id": cid,
                        "source": label,
                        "title": title,
                        "url": link,
                        "snippet": summary[:320],
                    }
                    items.append(rec)
                    candidate_map[cid] = rec
            except Exception as exc:
                print(f"[WARN] RSS fetch skipped ({label}): {exc}", file=sys.stderr)
        collected[group] = items
    return collected, candidate_map


def fetch_arxiv_candidates(seen_norm_urls: set, seen_raw_titles: set) -> tuple[list, dict]:
    papers = []
    candidate_map = {}
    counter = 1
    cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=72)

    for label, query, max_results in ARXIV_QUERIES:
        api_url = (
            f"https://export.arxiv.org/api/query?search_query={query}"
            f"&sortBy=submittedDate&sortOrder=descending&max_results={max_results}"
        )
        try:
            req = urllib.request.Request(api_url, headers={"User-Agent": "PulseFeedBot/1.2"})
            with urllib.request.urlopen(req, timeout=20) as resp:
                xml_bytes = resp.read()
            parsed = feedparser.parse(xml_bytes)
            for entry in parsed.entries:
                title = " ".join((entry.get("title") or "").split())
                summary = " ".join((entry.get("summary") or "").split())
                link = (entry.get("link") or "").strip()
                if not title or not link:
                    continue
                if entry.get("published_parsed"):
                    pub_dt = datetime.datetime(*entry.published_parsed[:6], tzinfo=datetime.timezone.utc)
                    if pub_dt < cutoff:
                        continue

                norm_u = normalize_url(link)
                norm_t = normalize_raw_title(title)
                if (norm_u and norm_u in seen_norm_urls) or (norm_t and norm_t in seen_raw_titles):
                    continue

                cid = f"A{counter:03d}"
                counter += 1
                rec = {
                    "id": cid,
                    "source": label,
                    "title": title,
                    "url": link,
                    "snippet": summary[:380],
                }
                papers.append(rec)
                candidate_map[cid] = rec
        except Exception as exc:
            print(f"[WARN] arXiv fetch skipped ({label}): {exc}", file=sys.stderr)
    return papers, candidate_map


def extract_json_payload(raw_text: str):
    cleaned = (raw_text or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    return json.loads(cleaned)


def build_candidate_models(client: genai.Client) -> list:
    preferred = os.environ.get("GEMINI_MODEL", "").strip()
    candidates = []
    if preferred and "2.5" not in preferred:
        candidates.append(preferred)
    candidates.extend(DEFAULT_FREE_MODELS)

    try:
        for m in client.models.list():
            name = (getattr(m, "name", "") or "").replace("models/", "")
            actions = getattr(m, "supported_actions", None) or []
            if not name or "generateContent" not in actions:
                continue
            if any(skip in name for skip in ("2.5", "image", "tts", "audio", "live", "embed", "veo", "lyria", "pro")):
                continue
            if "gemini-" in name and ("flash" in name or "helium" in name or "hydrogen" in name):
                candidates.append(name)
    except Exception as exc:
        print(f"[WARN] Model list check skipped: {exc}", file=sys.stderr)

    return list(dict.fromkeys(candidates))


def generate_structured_briefing(raw_bundle: dict, target_date: str, existing_titles: list) -> list:
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY 환경변수가 설정되지 않았습니다. GitHub Secrets를 확인해 주세요.")

    client = genai.Client(api_key=api_key)
    candidate_models = build_candidate_models(client)
    print(f"[INFO] Candidate models order: {candidate_models}")

    prompt = f"""당신은 엔지니어링 전문가 및 자본시장 투자자를 위한 데일리 기술·AI 브리핑 에디터입니다.
오늘 날짜(KST)는 {target_date} 입니다.
아래 수집된 최신 후보 데이터(각 항목에 고유 `id` 부여됨)만을 근거로(추측·미확인 사실 생성 금지),
기존에 이미 등록된 헤드라인({json.dumps(existing_titles[:40], ensure_ascii=False)})과 주제·사안이 겹치지 않는 새로운 항목만 선별해 순수 JSON 배열로 반환하세요.

[선별 및 작성 기준]
1. 해외 주요 기술·AI 뉴스 및 핵심 AI 논문 (`category`: "global-ai"):
   - 주요 제품 출시, 혁신 연구, 정책·안전 변화, 주요 기업 소식을 우선 선별해 4~6개 구성 (동일 이슈 중복 보도는 1개 항목으로 통합하고 관련 `candidate_ids`를 모두 기재).
   - 주목할 만한 최신 AI 논문(`type`: "paper")도 1~2편 포함.
2. 국내 소식 (`category`: "kr-policy"):
   - 일반 국내 기업·기술 홍보 기사는 제외하고, 실제 법령·제도·규제 제·개정이나 집행 변화가 있는 경우에만 0~1개 포함.
3. AI × 전통 엔지니어링 접목 신기술 (`category`: "engineering"):
   - 기계·설비·제조·화학·계측·시뮬레이션(CAD/CAE/PDE/로보틱스)과 AI가 접목된 뉴스 또는 논문 2~3개 선별.
   - 반드시 `insight` 필드에 현업 엔지니어가 체감할 위기 요인(자동화 대체 영역)과 상생·협업 포인트(도메인 검증·경계조건·계측 신뢰성 역할)를 1문장으로 작성.
4. 주식·채권·가상화폐 등 금융·경제 AI 영향 (`category`: "finance"):
   - 주식, 채권·금리(회사채 발행·스프레드·국채금리), 가상화폐(크립토·스테이블코인·온체인 AI·퀀트 논문) 관련 뉴스 또는 논문 2~3개 선별.
   - `tag`는 반드시 "주식", "채권·금리", "가상화폐" 중 하나로 지정하고, `insight` 필드에 시장·투자 시사점을 1문장으로 작성.
5. 모든 항목에는 반드시 참조한 후보 데이터의 `candidate_ids`(예: `["R001"]` 또는 `["A002"]`)를 정확히 포함하고, 이미 기존 헤드라인에 다뤄진 사안은 절대 재요약하지 마세요(새로운 소식이 적으면 억지로 개수를 채우지 말고 새로운 소식만 반환).

[출력 JSON 스키마 (배열)]
[
  {{
    "candidate_ids": ["R001"],
    "category": "global-ai",
    "type": "news",
    "tag": "세부 태그 문자열",
    "title": "한국어 핵심 헤드라인",
    "summary": "무슨 내용이며 왜 중요한지 1~2문장 설명",
    "insight": "엔지니어링 또는 금융 섹션의 실무·시장 인사이트 (기타 섹션은 빈 문자열 가능)",
    "sources": [
      {{"label": "매체명 또는 arXiv", "url": "https://..."}}
    ]
  }}
]

[수집된 신규 후보 데이터]
{json.dumps(raw_bundle, ensure_ascii=False)}
"""

    errors_seen = []
    for model_name in candidate_models:
        try:
            resp = client.models.generate_content(
                model=model_name,
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                ),
            )
            parsed = extract_json_payload(resp.text)
            if isinstance(parsed, dict) and "items" in parsed:
                parsed = parsed["items"]
            if isinstance(parsed, list):
                print(f"[INFO] Generated {len(parsed)} items using model={model_name}")
                return parsed
        except Exception as exc:
            err_msg = f"{model_name}: {exc}"
            errors_seen.append(err_msg)
            print(f"[WARN] Model {err_msg}", file=sys.stderr)

    raise RuntimeError("모든 Gemini 모델 호출 실패:\n" + "\n".join(errors_seen))


def main() -> None:
    now_kst = datetime.datetime.now(KST)
    today_str = now_kst.strftime("%Y-%m-%d")

    if FEED_JSON_PATH.exists():
        store = json.loads(FEED_JSON_PATH.read_text(encoding="utf-8"))
    else:
        store = {"updatedAt": "", "items": []}

    raw_existing = store.get("items", []) if isinstance(store, dict) else store

    # Step 1: Retroactively clean any existing cross-day duplicates already in data/feed.json
    existing_items, removed_existing_dups = deduplicate_existing_items(raw_existing)

    seen_norm_urls = {
        normalize_url(src.get("url", ""))
        for item in existing_items
        if isinstance(item, dict)
        for src in (item.get("sources") or [])
        if isinstance(src, dict)
    } - {""}

    seen_raw_titles = {
        normalize_raw_title(rt)
        for item in existing_items
        if isinstance(item, dict)
        for rt in (item.get("rawTitles") or [])
        if rt
    } - {""}

    existing_titles = [item.get("title", "") for item in existing_items if isinstance(item, dict)]

    # Step 2: Pre-filter RSS & arXiv candidates BEFORE calling Gemini
    rss_data, rss_map = fetch_rss_candidates(seen_norm_urls, seen_raw_titles)
    arxiv_data, arxiv_map = fetch_arxiv_candidates(seen_norm_urls, seen_raw_titles)
    candidate_map = {**rss_map, **arxiv_map}
    bundle = {"rss": rss_data, "arxiv": arxiv_data}

    total_candidates = sum(len(v) for v in rss_data.values()) + len(arxiv_data)
    print(f"[INFO] Fresh pre-filtered candidates: RSS={total_candidates - len(arxiv_data)}, arXiv={len(arxiv_data)}")

    new_cards = []
    if total_candidates > 0:
        generated = generate_structured_briefing(bundle, today_str, existing_titles)
        date_compact = today_str.replace("-", "")
        ts_suffix = now_kst.strftime("%H%M")

        accepted_so_far = list(existing_items)
        for idx, raw in enumerate(generated, start=1):
            if not isinstance(raw, dict):
                continue
            title = str(raw.get("title") or "").strip()
            summary = str(raw.get("summary") or "").strip()
            if not title or not summary:
                continue

            # Bind deterministic article URLs & original English titles from candidate_ids
            cids = [str(c).strip() for c in (raw.get("candidate_ids") or []) if str(c).strip() in candidate_map]
            bound_sources = []
            raw_titles = []
            seen_src_urls = set()

            for cid in cids:
                crec = candidate_map[cid]
                raw_titles.append(crec["title"])
                if crec["url"] not in seen_src_urls:
                    bound_sources.append({"label": crec["source"], "url": crec["url"]})
                    seen_src_urls.add(crec["url"])

            if not bound_sources:
                for s in (raw.get("sources") or []):
                    if isinstance(s, dict) and str(s.get("url") or "").startswith("http"):
                        u = str(s.get("url")).strip()
                        if u not in seen_src_urls:
                            bound_sources.append({"label": str(s.get("label") or "원문").strip(), "url": u})
                            seen_src_urls.add(u)

            cat = str(raw.get("category") or "global-ai").strip()
            if cat not in {"global-ai", "engineering", "finance", "kr-policy"}:
                cat = "global-ai"
            item_type = "paper" if str(raw.get("type") or "").strip() == "paper" else "news"

            card = {
                "id": f"{date_compact}-{ts_suffix}-{idx}",
                "date": today_str,
                "category": cat,
                "type": item_type,
                "tag": str(raw.get("tag") or ("연구 논문" if item_type == "paper" else "주요 브리핑")).strip(),
                "title": title,
                "summary": summary,
                "insight": str(raw.get("insight") or "").strip(),
                "sources": bound_sources,
                "rawTitles": raw_titles,
            }

            if is_duplicate_card(card, accepted_so_far):
                print(f"[DEDUP] Blocked duplicate generated card: {title}")
                continue

            new_cards.append(card)
            accepted_so_far.insert(0, card)

    if not new_cards and removed_existing_dups == 0:
        print("[INFO] 추가할 신규 카드나 정리할 중복 카드가 없습니다.")
        return

    merged_items = (new_cards + existing_items)[:300]
    out_payload = {
        "updatedAt": now_kst.isoformat(),
        "items": merged_items,
    }
    FEED_JSON_PATH.parent.mkdir(parents=True, exist_ok=True)
    FEED_JSON_PATH.write_text(json.dumps(out_payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(
        f"[OK] Added {len(new_cards)} new cards, cleaned {removed_existing_dups} existing duplicates "
        f"for {today_str} (total={len(merged_items)})."
    )


if __name__ == "__main__":
    main()