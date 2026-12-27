```python
#!/usr/bin/env python3
"""
PulseFeed Daily Briefing Updater (GitHub Actions -> data/feed.json)
Runs daily around 07:00 KST via GitHub Actions:
1. Collects past-24h headlines & preprints from overseas tech/AI RSS, engineering/metrology feeds,
   finance/crypto feeds, Korea AI law/regulation feeds, and arXiv API (cs.AI, cs.RO, cs.CE, q-fin).
2. Summarizes and structures them via Google GenAI SDK (Gemini API) using current active free-tier
   models (gemini-helium -> gemini-3.8-flash -> gemini-3.5-flash-lite + dynamic model discovery).
3. Prepends new cards to data/feed.json so the web app displays the newest date at the top.
"""

import datetime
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


def clean_html_tags(raw: str) -> str:
    text = re.sub(r"<[^>]+>", " ", raw or "")
    return " ".join(text.split())


def fetch_rss_candidates(max_per_feed: int = 6) -> dict:
    collected = {}
    cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=36)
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
                    items.append({
                        "source": label,
                        "title": title,
                        "url": link,
                        "snippet": summary[:320],
                    })
            except Exception as exc:
                print(f"[WARN] RSS fetch skipped ({label}): {exc}", file=sys.stderr)
        collected[group] = items
    return collected


def fetch_arxiv_candidates() -> list:
    papers = []
    for label, query, max_results in ARXIV_QUERIES:
        api_url = (
            f"https://export.arxiv.org/api/query?search_query={query}"
            f"&sortBy=submittedDate&sortOrder=descending&max_results={max_results}"
        )
        try:
            req = urllib.request.Request(api_url, headers={"User-Agent": "PulseFeedBot/1.1"})
            with urllib.request.urlopen(req, timeout=20) as resp:
                xml_bytes = resp.read()
            parsed = feedparser.parse(xml_bytes)
            for entry in parsed.entries:
                title = " ".join((entry.get("title") or "").split())
                summary = " ".join((entry.get("summary") or "").split())
                link = (entry.get("link") or "").strip()
                if title and link:
                    papers.append({
                        "source": label,
                        "title": title,
                        "url": link,
                        "snippet": summary[:380],
                    })
        except Exception as exc:
            print(f"[WARN] arXiv fetch skipped ({label}): {exc}", file=sys.stderr)
    return papers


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

    # Dynamically append available text generation models on this API key as safety net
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
아래 수집된 최신 해외 뉴스·국내 규제 소식·arXiv 논문 후보 데이터만을 근거로(추측이나 미확인 사실 생성 금지),
기존에 이미 등록된 헤드라인({json.dumps(existing_titles[:25], ensure_ascii=False)})과 중복되지 않는 핵심 항목을 선별해 순수 JSON 배열로만 반환하세요.

[선별 및 작성 기준]
1. 해외 주요 기술·AI 뉴스 및 핵심 AI 논문 (`category`: "global-ai"):
   - 주요 제품 출시, 혁신 연구, 정책·안전 변화, 주요 기업 소식을 우선 선별해 4~6개 구성 (동일 이슈 중복 보도는 1개로 통합).
   - 주목할 만한 최신 AI 논문(`type`: "paper")도 1~2편 포함.
2. 국내 소식 (`category`: "kr-policy"):
   - 일반 국내 기업·기술 홍보 기사는 제외하고, 실제 법령·제도·규제 제·개정이나 집행 변화가 있는 경우에만 0~1개 포함.
3. AI × 전통 엔지니어링 접목 신기술 (`category`: "engineering"):
   - 기계·설비·제조·화학·계측·시뮬레이션(CAD/CAE/PDE/로보틱스)과 AI가 접목된 뉴스 또는 논문 2~3개 선별.
   - 반드시 `insight` 필드에 현업 엔지니어가 체감할 위기 요인(자동화 대체 영역)과 상생·협업 포인트(도메인 검증·경계조건·계측 신뢰성 역할)를 1문장으로 작성.
4. 주식·채권·가상화폐 등 금융·경제 AI 영향 (`category`: "finance"):
   - 주식, 채권·금리(회사채 발행·스프레드·국채금리), 가상화폐(크립토·스테이블코인·온체인 AI·퀀트 논문) 관련 뉴스 또는 논문 2~3개 선별.
   - `tag`는 반드시 "주식", "채권·금리", "가상화폐" 중 하나로 지정하고, `insight` 필드에 시장·투자 시사점을 1문장으로 작성.
5. 모든 항목의 `summary`는 무슨 일이 있었는지(또는 어떤 연구인지)와 왜 중요한지를 한국어 1~2문장으로 명확히 요약하고, `sources`에는 후보 데이터에 실제로 존재하는 원문 URL만 포함하세요.

[출력 JSON 스키마 (배열)]
[
  {{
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

[수집된 후보 데이터]
{json.dumps(raw_bundle, ensure_ascii=False)}
"""

    errors_seen = []
    for model_name in candidate_models:
        try:
            # Omit sampling params (temperature/top_k) for full compatibility with Gemini Helium & Gemini 3.x/4 models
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
            if isinstance(parsed, list) and len(parsed) > 0:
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

    existing_items = store.get("items", []) if isinstance(store, dict) else store
    existing_titles = [item.get("title", "") for item in existing_items if isinstance(item, dict)]
    existing_urls = {
        src.get("url")
        for item in existing_items
        if isinstance(item, dict)
        for src in (item.get("sources") or [])
        if isinstance(src, dict) and src.get("url")
    }

    rss_data = fetch_rss_candidates()
    arxiv_data = fetch_arxiv_candidates()
    bundle = {"rss": rss_data, "arxiv": arxiv_data}

    total_candidates = sum(len(v) for v in rss_data.values()) + len(arxiv_data)
    if total_candidates == 0:
        print("[WARN] 수집된 신규 후보가 없어 업데이트를 건너뜁니다.")
        return

    generated = generate_structured_briefing(bundle, today_str, existing_titles)

    new_cards = []
    date_compact = today_str.replace("-", "")
    ts_suffix = now_kst.strftime("%H%M")

    for idx, raw in enumerate(generated, start=1):
        if not isinstance(raw, dict):
            continue
        title = str(raw.get("title") or "").strip()
        summary = str(raw.get("summary") or "").strip()
        if not title or not summary:
            continue
        sources = [
            {"label": str(s.get("label") or "원문").strip(), "url": str(s.get("url") or "").strip()}
            for s in (raw.get("sources") or [])
            if isinstance(s, dict) and str(s.get("url") or "").startswith("http")
        ]
        if sources and all(s["url"] in existing_urls for s in sources):
            continue

        cat = str(raw.get("category") or "global-ai").strip()
        if cat not in {"global-ai", "engineering", "finance", "kr-policy"}:
            cat = "global-ai"
        item_type = "paper" if str(raw.get("type") or "").strip() == "paper" else "news"

        new_cards.append({
            "id": f"{date_compact}-{ts_suffix}-{idx}",
            "date": today_str,
            "category": cat,
            "type": item_type,
            "tag": str(raw.get("tag") or ("연구 논문" if item_type == "paper" else "주요 브리핑")).strip(),
            "title": title,
            "summary": summary,
            "insight": str(raw.get("insight") or "").strip(),
            "sources": sources,
        })

    if not new_cards:
        print("[INFO] 중복 제외 후 추가할 신규 카드가 없습니다.")
        return

    merged_items = (new_cards + existing_items)[:300]
    out_payload = {
        "updatedAt": now_kst.isoformat(),
        "items": merged_items,
    }
    FEED_JSON_PATH.parent.mkdir(parents=True, exist_ok=True)
    FEED_JSON_PATH.write_text(json.dumps(out_payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[OK] Added {len(new_cards)} new cards for {today_str} (total={len(merged_items)}).")


if __name__ == "__main__":
    main()
```