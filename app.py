"""답지 체크 집계 (YOU, GENIUS 유지니어스 MATH)

학생들이 체크한 답지 사진 여러 장 + 온라인 학생이 보낸 번호를 합쳐서
문제별 체크 인원을 세고, 한 장의 이미지로 만들어 주는 모바일용 Streamlit 앱.

Secrets (Streamlit Cloud > Settings > Secrets):
    ANTHROPIC_API_KEY = "sk-ant-..."     # 필수 (사진 읽기)
    APP_PASSWORD = "원하는비밀번호"        # 선택 (TA만 쓰게 잠그기)
    MODEL = "claude-opus-5-5"            # 선택 (기본값: claude-opus-5-5)
    WORKERS = 8                          # 선택 (동시에 읽는 사진 수, 기본 8)
"""
import base64
import datetime
import glob
import hashlib
import io
import json
import os
import re
import time
import zoneinfo
from concurrent.futures import ThreadPoolExecutor, as_completed

import streamlit as st
from PIL import Image, ImageDraw, ImageFont, ImageOps

try:  # 아이폰 HEIC 사진 지원 (설치되어 있을 때만)
    import pillow_heif

    pillow_heif.register_heif_opener()
except Exception:
    pass

BRAND = "♥♥♥YOU, GENIUS 유지니어스 MATH with 유진쌤  ♥♥♥"
DEFAULT_MODEL = "claude-opus-5-5"
COUNTED = {"check", "x"}
SYMBOL = {"check": "✓", "x": "X", "circle": "○", "cancelled": "지움"}
HERE = os.path.dirname(os.path.abspath(__file__))
KST = zoneinfo.ZoneInfo("Asia/Seoul")


def today_kst():
    """한국 날짜 (Streamlit 서버는 UTC라서 그냥 today()를 쓰면 오전 9시 전에는 하루 전으로 나온다)."""
    return datetime.datetime.now(KST).date()


def secret(name, default=None):
    try:
        return st.secrets[name]
    except Exception:
        return os.environ.get(name, default)


# ----------------------------------------------------------------------------
# 문제 번호 다루기
# ----------------------------------------------------------------------------
def q_key(q):
    return [int(n) for n in re.findall(r"\d+", str(q))] or [10**9]


def clean_q(q):
    s = re.sub(r"\s+", "", str(q or ""))
    return s if re.fullmatch(r"[0-9A-Za-z][0-9A-Za-z.\-]{0,11}", s) else None


def detect_unit(questions):
    """답지 문제 번호가 모두 '6-3' 꼴이면 단원 번호 '6'을 돌려준다."""
    units = set()
    for q in questions:
        m = re.fullmatch(r"(\d+)-\d+", q)
        if not m:
            return ""
        units.add(m.group(1))
    return units.pop() if len(units) == 1 else ""


def parse_online(text, unit):
    """학생 한 명 = 한 줄. 빈 줄이 하나라도 있으면 빈 줄로 나뉜 묶음이 학생 한 명.
    '민수: 3, 16, 28', '6-3 6-16', '4.1-3, 4.5-18' 모두 허용."""
    text = text.replace("\r", "")
    if re.search(r"\n[ \t]*\n", text.strip()):
        blocks = [b.split("\n") for b in re.split(r"\n[ \t]*\n", text)]
    else:
        blocks = [[line] for line in text.split("\n")]
    students = []
    for lines in blocks:
        qs = set()
        for line in lines:
            if ":" in line:
                line = line.split(":", 1)[1]
            # 4.1-3 처럼 점이 들어간 번호도 한 덩어리로 읽는다
            for tok in re.findall(r"\d+(?:\.\d+)*(?:\s*-\s*\d+)?", line):
                tok = re.sub(r"\s+", "", tok)
                if "-" not in tok and unit:
                    tok = f"{unit}-{tok}"
                qs.add(tok)
        if qs:
            students.append(qs)
    return students


def match_to_sheet(tok, sheet_qs):
    """온라인 번호를 답지에 인쇄된 번호로 바꾼다. 예: 답지가 1.4-1 꼴일 때 '4-1' -> '1.4-1'.
    답지 번호 중 그 번호로 끝나는 것이 딱 하나일 때만 바꾸고, 여러 개면(애매하면) 바꾸지 않는다."""
    if tok in sheet_qs:
        return tok
    cands = [q for q in sheet_qs if q.endswith("." + tok) or q.endswith("-" + tok)]
    return cands[0] if len(cands) == 1 else None


# ----------------------------------------------------------------------------
# 사진 준비 + Claude로 읽기
# ----------------------------------------------------------------------------
def load_image(data, rot):
    im = Image.open(io.BytesIO(data))
    im = ImageOps.exif_transpose(im).convert("RGB")
    if rot:
        im = im.rotate(-rot, expand=True)  # rot: 시계 방향 각도
    return im


def to_jpeg_b64(im, max_edge=2576, quality=90):
    im = im.copy()
    im.thumbnail((max_edge, max_edge), Image.LANCZOS)
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=quality)
    return base64.standard_b64encode(buf.getvalue()).decode()


def make_images(im):
    """전체 사진 1장 + 겹치게 자른 확대 사진 2장."""
    w, h = im.size
    if w >= h:
        crops = [im.crop((0, 0, int(w * 0.58), h)), im.crop((int(w * 0.42), 0, w, h))]
    else:
        crops = [im.crop((0, 0, w, int(h * 0.58))), im.crop((0, int(h * 0.42), w, h))]
    return [to_jpeg_b64(x) for x in [im] + crops]


PROMPT = """You are reading ONE photographed answer-key sheet from a math class. Students marked on it by hand which questions they got wrong or want to ask about.

Image 1 is the whole photo. Images 2 and 3 are two overlapping zoomed halves of the SAME photo, so one cell can appear in more than one image: report each question once. The photo may be rotated or upside down; read it in whatever orientation the printed text runs.

The sheet is a printed table. Each row pairs a shaded cell holding a question number (like "6-28" or "12") with a cell to its right holding the printed answer. Several such pairs sit side by side as columns. Handwritten marks sit next to the question number or next to the answer of the same row.

A printed number counts as a question ONLY when it sits in a shaded number cell AND the cell to its right holds a printed answer (a letter, a number, a fraction, "7 or 8", ...). These are NOT questions, and a mark near them must not be reported: section headings and sub-headings (for example "4. Quadratic", "4.1. Quadratic graph", "2. Percent", "3. Unit conversion"), the sheet name (for example "만점반 답지 2"), and empty cells. Never shorten or invent a number: a mark next to the heading "4. Quadratic" is not a mark on question "4".

Go through every column row by row. For each printed question number decide whether its row has a handwritten mark, and classify the mark:
- "check": a tick (a V shape, a small L-shaped or U-shaped tick), a star, or a similar "look at this" mark
- "x": a cross (X)
- "circle": a circle drawn around or next to the number or answer (the student got it right)
- "cancelled": a mark that was scribbled over or blacked out
Ignore printed text, stray dots, specks, shadows and names written in the margin. A mark on the line between two rows belongs to the row its centre is in; if you cannot tell, pick the more likely row and set "sure" to false. Also set "sure" to false for any faint, tiny or ambiguous mark.

You must answer by calling the report_marks tool exactly once (do not answer in plain text). "questions" lists every printed question number in order, each with the printed answer from the cell to its right, copied as printed. "marks" lists only the rows that have a handwritten mark. "title" is the section heading printed on the sheet (empty if none)."""

TOOL = {
    "name": "report_marks",
    "description": "Report every printed question number and every handwritten mark found on the answer sheet.",
    "input_schema": {
        "type": "object",
        "properties": {
            "title": {"type": "string"},
            "questions": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"q": {"type": "string"}, "answer": {"type": "string"}},
                    "required": ["q", "answer"],
                },
            },
            "marks": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "q": {"type": "string"},
                        "type": {"type": "string", "enum": ["check", "x", "circle", "cancelled"]},
                        "sure": {"type": "boolean"},
                    },
                    "required": ["q", "type", "sure"],
                },
            },
        },
        "required": ["title", "questions", "marks"],
    },
}


def read_sheet(data, rot, api_key, model):
    """사진 한 장을 읽어서 {'title', 'questions', 'marks'} 를 돌려준다."""
    import anthropic

    images = make_images(load_image(data, rot))
    content = [
        {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": b}} for b in images
    ]
    content.append({"type": "text", "text": PROMPT})
    client = anthropic.Anthropic(api_key=api_key, max_retries=5, timeout=180)
    msg = client.messages.create(
        model=model,
        max_tokens=8000,
        tools=[TOOL],
        tool_choice={"type": "auto"},
        messages=[{"role": "user", "content": content}],
    )
    raw = next((b.input for b in msg.content if getattr(b, "type", "") == "tool_use"), None)
    if not isinstance(raw, dict):  # 도구를 부르지 않고 글로 답한 경우: 글 속의 JSON을 읽는다
        text = "".join(getattr(b, "text", "") or "" for b in msg.content)
        a, z = text.find("{"), text.rfind("}")
        try:
            raw = json.loads(text[a:z + 1]) if a >= 0 and z > a else None
        except Exception:
            raw = None
    if not isinstance(raw, dict):
        raise ValueError("읽은 결과를 해석하지 못했습니다. 다시 읽어주세요.")
    return normalize(raw)


def normalize(raw):
    # 답이 인쇄된 문제 번호만 문제로 인정한다 (단원 제목 "4. Quadratic" 같은 것은 답이 없으므로 빠진다)
    questions = []
    for item in raw.get("questions") or []:
        if not isinstance(item, dict):
            continue
        q = clean_q(item.get("q"))
        if q and str(item.get("answer") or "").strip() and q not in questions:
            questions.append(q)
    # 거의 모든 번호가 "2-8", "4.1-3" 꼴인 답지에서 "4"처럼 혼자 다른 꼴인 번호는 제목을 잘못 읽은 것
    dashed = [q for q in questions if "-" in q]
    if len(questions) >= 10 and len(dashed) >= 0.9 * len(questions):
        questions = dashed
    marks = {}
    for m in raw.get("marks") or []:
        if not isinstance(m, dict):
            continue
        q = clean_q(m.get("q"))
        t = m.get("type")
        if not q or t not in SYMBOL or q not in questions:  # 답지에 없는 번호의 표시는 버린다
            continue
        mark = {"q": q, "type": t, "sure": m.get("sure") is not False}
        prev = marks.get(q)
        if prev is None or (prev["type"] not in COUNTED and t in COUNTED):
            marks[q] = mark
    questions.sort(key=q_key)
    return {
        "title": str(raw.get("title") or "").strip()[:60],
        "questions": questions,
        "marks": sorted(marks.values(), key=lambda m: q_key(m["q"])),
    }


# ----------------------------------------------------------------------------
# 집계 이미지 그리기
# ----------------------------------------------------------------------------
RAMP = ["#b6d5f8", "#84b9f3", "#519ced", "#2370cd", "#1757ac", "#0e3d7e"]
K = 2  # 해상도 배율 (가로 2160px, 핸드폰에서 보기 좋은 세로형)


def _first(paths):
    for p in paths:
        hits = sorted(glob.glob(p))
        if hits:
            return hits[0]
    return None


@st.cache_resource
def font_paths():
    d = os.path.join(HERE, "fonts")
    regular = _first([
        f"{d}/*Sans*Regular*.[to]tf", f"{d}/NanumGothic.ttf",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/nanum/NanumGothic.ttf",
        "/usr/share/fonts/**/NotoSansCJK*Regular*", "/usr/share/fonts/**/NotoSansKR*Regular*",
        "/System/Library/Fonts/AppleSDGothicNeo.ttc", "C:/Windows/Fonts/malgun.ttf",
    ])
    bold = _first([
        f"{d}/*Sans*Bold*.[to]tf", f"{d}/NanumGothicBold.ttf",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
        "/usr/share/fonts/truetype/nanum/NanumGothicBold.ttf",
        "/usr/share/fonts/**/NotoSansCJK*Bold*", "/usr/share/fonts/**/NotoSansKR*Bold*",
        "C:/Windows/Fonts/malgunbd.ttf",
    ]) or regular
    brand = _first([f"{d}/MaruBuri*.[to]tf", f"{d}/*Buri*.[to]tf"]) or regular
    return {"regular": regular, "bold": bold, "brand": brand}


def font(kind, size):
    path = font_paths()[kind]
    px = int(round(size * K))
    if not path:
        return ImageFont.load_default()
    for index in ((1, 0) if path.lower().endswith(".ttc") else (0,)):  # .ttc 의 1번이 한국어
        try:
            return ImageFont.truetype(path, px, index=index)
        except Exception:
            continue
    return ImageFont.load_default()


def ramp_for(c, mx):
    t = 0.4 if mx <= 1 else (c - 1) / (mx - 1)
    i = int(round(t * (len(RAMP) - 1)))
    return RAMP[i], ("#ffffff" if i >= 2 else "#16202e")


def fit_font(draw, text, kind, size, max_w, min_size=22):
    while size > min_size and draw.textlength(text, font=font(kind, size)) > max_w * K:
        size -= 2
    return font(kind, size)


def draw_result(title, counts, questions, n_photo, n_online, n_unsure, class_name="", date_str=""):
    s = lambda v: int(round(v * K))
    n_total = n_photo + n_online
    n = len(questions)
    cols = 6 if n > 160 else 4 if n > 12 else max(1, min(4, n))
    grid_rows = -(-n // cols) if n else 0
    W, P, cell_h = 1080, 44, 40
    top = " · ".join(x for x in [class_name, date_str] if x)  # 예: 만점반 · 261222
    dy = 72 if top else 0
    y_grid = 250 + dy
    mx = max(counts.values(), default=1)
    H = y_grid + 56 + grid_rows * (cell_h + 6) + 90

    im = Image.new("RGB", (s(W), s(H)), "#ffffff")
    d = ImageDraw.Draw(im)
    ink, muted = "#16202e", "#5d6a7c"

    d.text((s(P), s(46)), BRAND, font=font("brand", 21), fill=ink, anchor="lm")
    if top:  # 반 이름 + 날짜를 제목 위에 크게
        f_top = fit_font(d, top, "bold", 40, W - 2 * P - 60)
        tw = d.textlength(top, font=f_top) / K
        d.rounded_rectangle([s(W / 2 - tw / 2 - 30), s(84), s(W / 2 + tw / 2 + 30), s(148)], radius=s(32), fill="#0e3d7e")
        d.text((s(W / 2), s(116)), top, font=f_top, fill="#ffffff", anchor="mm")
    d.text((s(W / 2), s(118 + dy)), title, font=fit_font(d, title, "bold", 46, W - 2 * P), fill=ink, anchor="mm")
    who = f"응답 {n_total}명 (답지 {n_photo}장 + 온라인 {n_online}명)" if n_online else f"답지 {n_photo}장"
    sub = f"{who} · 체크된 문제 {len(counts)}개 · 체크 총 {sum(counts.values())}개"
    d.text((s(W / 2), s(174 + dy)), sub, font=font("regular", 24), fill=muted, anchor="mm")
    d.line([(s(P), s(212 + dy)), (s(W - P), s(212 + dy))], fill="#d9dfe8", width=max(1, s(1)))

    d.text((s(P), s(y_grid + 14)), "문제별 체크 인원 (문제 순서)", font=font("bold", 28), fill=ink, anchor="lm")
    gap = 10
    cw = (W - 2 * P - gap * (cols - 1)) / cols
    for i, q in enumerate(questions):
        col, r = i // grid_rows, i % grid_rows
        x, y = P + col * (cw + gap), y_grid + 56 + r * (cell_h + 6)
        c = counts.get(q, 0)
        if c:
            fill, tink = ramp_for(c, mx)
            f = font("bold", 22)
        else:
            fill, tink, f = "#f3f5f9", "#9aa3b0", font("regular", 22)
        d.rounded_rectangle([s(x), s(y), s(x + cw), s(y + cell_h)], radius=s(7), fill=fill)
        d.text((s(x + 16), s(y + cell_h / 2)), q, font=f, fill=tink, anchor="lm")
        if c:
            d.text((s(x + cw - 16), s(y + cell_h / 2)), f"{c}명", font=f, fill=tink, anchor="rm")

    note = (f"※ 애매해서 확인이 필요한 표시 {n_unsure}개가 집계에 포함되어 있습니다." if n_unsure
            else "※ 색이 진할수록 체크한 학생이 많은 문제입니다.")
    d.text((s(P), s(H - 46)), note, font=font("regular", 19), fill=muted, anchor="lm")
    buf = io.BytesIO()
    im.save(buf, "PNG", optimize=True)
    return buf.getvalue()


# ----------------------------------------------------------------------------
# 화면
# ----------------------------------------------------------------------------
st.set_page_config(page_title="답지 체크 집계", page_icon="✅", layout="centered")
st.markdown(
    "<style>.block-container{padding-top:3.6rem;padding-bottom:4rem;max-width:720px}"
    "div[data-testid='stFileUploaderDropzone']{padding:1.4rem .8rem}</style>",
    unsafe_allow_html=True,
)
st.caption(BRAND)
st.title("답지 체크 집계")

password = secret("APP_PASSWORD")
if password and not st.session_state.get("authed"):
    entered = st.text_input("비밀번호", type="password")
    if entered and entered == str(password):
        st.session_state["authed"] = True
        st.rerun()
    elif entered:
        st.error("비밀번호가 맞지 않습니다.")
    st.stop()

API_KEY = secret("ANTHROPIC_API_KEY")
MODEL = secret("MODEL", DEFAULT_MODEL)
try:
    WORKERS = max(1, min(16, int(secret("WORKERS", 8))))  # 동시에 읽는 사진 수
except Exception:
    WORKERS = 8
readings = st.session_state.setdefault("readings", {})  # key -> {'ok': dict} | {'err': str}

st.subheader("1. 반 이름 · 날짜")
c_class, c_date = st.columns([3, 2])
with c_class:
    class_name = st.text_input("반 이름 (이미지 맨 위에 들어갑니다)", placeholder="예: 만점반, 실전반")
with c_date:
    sheet_date = st.date_input("날짜", value=today_kst())
date_str = sheet_date.strftime("%y%m%d")  # 261222
unit_title = st.text_input("단원/제목 (비워두면 답지에 인쇄된 단원명을 씁니다)", placeholder="예: VI. Geometry")

st.subheader("2. 답지 사진")
files = st.file_uploader(
    "체크한 답지 사진을 올려주세요. 여러 장을 한 번에 고르거나, 한 장씩 찍어서 계속 추가할 수 있습니다.",
    type=["jpg", "jpeg", "png", "webp", "heic", "heif"],
    accept_multiple_files=True,
)
ROTS = {"그대로": 0, "↻ 오른쪽 90°": 90, "뒤집기 180°": 180, "↺ 왼쪽 90°": 270}
rot = 0
photos = []  # (key, name, bytes)
if files:
    rot = ROTS[st.radio("사진 방향 (글자가 바로 보이게 맞추면 더 정확합니다)", list(ROTS), horizontal=True)]
    for f in files:
        data = f.getvalue()
        photos.append((hashlib.sha1(data).hexdigest()[:16] + f"-{rot}", f.name, data))
    try:
        prev = load_image(photos[0][2], rot)
        prev.thumbnail((900, 900))
        st.image(prev, caption=f"첫 번째 사진 미리보기 · 전체 {len(photos)}장")
    except Exception:
        st.warning("첫 번째 사진을 열 수 없습니다. JPG나 PNG로 올려주세요.")

st.subheader("3. 온라인 학생 번호 (선택)")
online_text = st.text_area(
    "한 줄에 학생 한 명씩, 틀린 문제 번호를 쉼표나 띄어쓰기로 적어주세요. "
    "한 학생의 번호가 여러 줄이면 학생 사이에 빈 줄을 넣어주세요.",
    placeholder="3, 16, 28\n지민: 5 16 31 44\n6-3, 6-59",
    height=130,
)

done_now = [readings[k]["ok"] for k, _, _ in photos if "ok" in readings.get(k, {})]
auto_unit = detect_unit([q for r in done_now for q in r["questions"]])
unit_in = st.text_input(
    "단원 번호 (온라인 학생이 '3, 16'처럼 번호만 보냈을 때 앞에 붙입니다)",
    value="", placeholder=f"자동: {auto_unit}" if auto_unit else "예: 6",
)
unit = re.sub(r"[^0-9A-Za-z]", "", unit_in) or auto_unit
online = parse_online(online_text, unit)
if online_text.strip():
    st.caption(f"온라인 학생 {len(online)}명 입력됨" + (f" · 번호 앞에 '{unit}-'를 붙입니다" if unit else ""))

todo = [(k, n, d) for k, n, d in photos if "ok" not in readings.get(k, {})]
label = f"사진 {len(todo)}장 분석하기" if todo else "분석 완료"
if st.button(label, type="primary", width="stretch", disabled=not todo):
    if not API_KEY:
        st.error("ANTHROPIC_API_KEY 가 설정되지 않았습니다. Streamlit Secrets에 추가해주세요.")
    else:
        bar = st.progress(0.0, text=f"0 / {len(todo)}장 읽는 중…")
        t0 = time.time()
        with ThreadPoolExecutor(max_workers=WORKERS) as pool:
            futs = {pool.submit(read_sheet, d, rot, API_KEY, MODEL): k for k, _, d in todo}
            for i, fut in enumerate(as_completed(futs), 1):
                k = futs[fut]
                try:
                    readings[k] = {"ok": fut.result()}
                except Exception as e:  # 한 장이 실패해도 나머지는 계속
                    readings[k] = {"err": f"{type(e).__name__}: {str(e)[:160]}"}
                bar.progress(i / len(todo), text=f"{i} / {len(todo)}장 읽는 중…")
        st.session_state["last_run"] = f"{len(todo)}장을 {time.time() - t0:.0f}초에 읽었습니다."
        st.rerun()
if st.session_state.get("last_run"):
    st.caption(st.session_state["last_run"])

# ---- 집계 ------------------------------------------------------------------
sheet_sets, all_q, n_unsure, titles, review = [], set(), 0, [], []
for k, name, data in photos:
    r = readings.get(k, {})
    if "ok" not in r:
        if "err" in r:
            review.append((k, name, data, None, r["err"]))
        continue
    r = r["ok"]
    all_q.update(r["questions"])
    if r["title"]:
        titles.append(r["title"])
    default = [m["q"] for m in r["marks"] if m["type"] in COUNTED]
    sel_key = f"sel_{k}"
    chosen = set(st.session_state.get(sel_key, default))
    unsure = [m["q"] for m in r["marks"] if not m["sure"]]
    if not st.session_state.get(f"ok_{k}"):
        n_unsure += sum(1 for q in unsure if q in chosen)
    sheet_sets.append(chosen)
    review.append((k, name, data, r, None))
not_on_sheet = set()
renamed = {}  # 온라인 번호 -> 답지 번호
if all_q:  # 현장 답지의 번호 꼴에 맞춰 온라인 번호의 단원을 알아낸다
    for tok in {q for qs in online for q in qs} - all_q:
        hit = match_to_sheet(tok, all_q)
        if hit:
            renamed[tok] = hit
    online = [{renamed.get(q, q) for q in qs} for qs in online]
    # 그래도 답지에 없는 번호: 기본은 그대로 세고, 원하면 뺄 수 있다
    not_on_sheet = {q for qs in online for q in qs} - all_q
    if not_on_sheet and st.session_state.get("drop_off_sheet"):
        online = [qs & all_q for qs in online]
for qs in online:
    all_q.update(qs)

counts = {}
for qs in sheet_sets + online:
    for q in qs:
        counts[q] = counts.get(q, 0) + 1
questions = sorted(all_q | set(counts), key=q_key)

if sheet_sets or online:
    st.subheader("4. 집계 결과")
    base = unit_title.strip() or (max(set(titles), key=titles.count) if titles else "")
    title = f"{base} 질문·오답 체크 집계".strip()
    if not class_name.strip():
        st.warning("반 이름이 비어 있습니다. 맨 위 '1. 반 이름'에 적으면 이미지 상단에 들어갑니다.")
    png = draw_result(title, counts, questions, len(sheet_sets), len(online), n_unsure, class_name.strip(), date_str)
    st.image(png, width="stretch")
    fname = re.sub(r'[\\/:*?"<>|]', " ", " ".join(x for x in [class_name.strip(), date_str, title] if x)).strip() or "체크 집계"
    st.download_button("이미지 저장", png, file_name=f"{fname}.png", mime="image/png", type="primary", width="stretch")
    if renamed:
        with st.expander(f"온라인 번호 {len(renamed)}개를 답지 번호에 맞춰 읽었습니다"):
            st.write(", ".join(f"{a} → {b}" for a, b in sorted(renamed.items(), key=lambda kv: q_key(kv[1]))))
    if not_on_sheet:
        dropped = st.checkbox("읽은 답지에 없는 온라인 번호는 집계에서 빼기", key="drop_off_sheet")
        st.info(("집계에서 뺀 온라인 번호: " if dropped else "읽은 답지에는 없지만 집계에 포함한 온라인 번호 (오타인지 확인해 주세요): ")
                + ", ".join(sorted(not_on_sheet, key=q_key)))
    if n_unsure:
        st.warning(f"애매한 표시 {n_unsure}개가 집계에 포함되어 있습니다. 아래 '답지별 확인'에서 확인해주세요.")
    in_order = sorted(counts.items(), key=lambda kv: q_key(kv[0]))
    with st.expander("문제별 인원 텍스트 (복사용, 문제 순서)"):
        st.code("\n".join(f"{q}\t{c}명" for q, c in in_order) or "체크된 문제 없음", language=None)

if review:
    st.subheader("5. 답지별 확인")
    st.caption("잘못 읽은 표시는 여기서 빼거나 추가하면 결과 이미지가 바로 바뀝니다.")
    for k, name, data, r, err in review:
        if r is None:
            with st.expander(f"⚠️ {name} · 읽기 실패"):
                st.write(err)
                st.caption("위의 '분석하기' 버튼을 다시 누르면 실패한 사진만 다시 읽습니다.")
            continue
        unsure = [m["q"] for m in r["marks"] if not m["sure"]]
        skipped = [f"{m['q']} {SYMBOL[m['type']]}" for m in r["marks"] if m["type"] not in COUNTED]
        flag = "" if (not unsure or st.session_state.get(f"ok_{k}")) else f" · 확인 필요 {len(unsure)}개"
        with st.expander(f"{name}{flag}", expanded=bool(flag)):
            try:
                st.image(load_image(data, int(k.rsplit('-', 1)[1])), width="stretch")
            except Exception:
                pass
            st.multiselect(
                "집계에 포함할 문제", options=r["questions"],
                default=[m["q"] for m in r["marks"] if m["type"] in COUNTED], key=f"sel_{k}",
            )
            if unsure:
                st.caption("애매한 표시: " + ", ".join(unsure))
                st.checkbox("이 답지는 확인했습니다", key=f"ok_{k}")
            if skipped:
                st.caption("제외한 표시: " + ", ".join(skipped))
            if st.button("이 사진 다시 읽기", key=f"re_{k}"):
                readings.pop(k, None)
                st.session_state.pop(f"sel_{k}", None)
                st.rerun()
