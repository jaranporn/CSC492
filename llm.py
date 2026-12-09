import os, json, re, time, random, threading
from concurrent.futures import ThreadPoolExecutor
from dotenv import load_dotenv
from openai import OpenAI, RateLimitError, APIConnectionError, APIStatusError

load_dotenv()
client = OpenAI(
    api_key=os.getenv("TYPHOON_API_KEY"),
    base_url=os.getenv("TYPHOON_BASE_URL"),
    max_retries=0,  
)
MODEL = os.getenv("TYPHOON_MODEL")
MERGE_SUMMARY = os.getenv("SUMMARY_MERGE") == "1"
ADD_KEYWORDS = os.getenv("SUMMARY_KEYWORDS", "1") != "0"

CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]")
LANG_RULE = (
    "ห้ามใช้อักษรจีน ญี่ปุ่น หรือเกาหลีโดยเด็ดขาด "
    "ใช้เฉพาะตัวอักษรไทยและตัวอักษรอังกฤษเท่านั้น"
)

THAI_RE = re.compile(r"[\u0e00-\u0e7f]")
LATIN_RE = re.compile(r"[A-Za-z]")

def mostly_thai(text, min_ratio=0.3):
    """สัดส่วนตัวอักษรไทยต่อ (ไทย+อังกฤษ) ต้องไม่ต่ำเกินไป (ยอมให้มีศัพท์อังกฤษปน)"""
    th = len(THAI_RE.findall(text))
    la = len(LATIN_RE.findall(text))
    return (th + la) == 0 or th / (th + la) >= min_ratio

THAI_ONLY_RULE = (
    "เขียนบทสรุปเป็นภาษาไทยเท่านั้นเสมอ แม้เนื้อหาต้นฉบับจะเป็นภาษาอังกฤษ "
    "ให้แปลใจความเป็นภาษาไทย ส่วนศัพท์เทคนิคให้เขียนคำไทยแล้วตามด้วยคำอังกฤษในวงเล็บ "
    "เช่น วงจรการพัฒนาระบบ (SDLC)"
)

SUMMARY_SYSTEM = (
    "คุณเป็นผู้ช่วยสรุปบทเรียน เนื้อหาอาจเป็นวิชาใดก็ได้ เช่น กฎหมาย วิทยาศาสตร์ ประวัติศาสตร์ "
    "สรุปเฉพาะสิ่งที่ปรากฏในเนื้อหาที่ให้มาเท่านั้น "
    "ห้ามแต่งเนื้อหาเพิ่มหรือเปลี่ยนหัวข้อ " + THAI_ONLY_RULE + " " + LANG_RULE
)

class RateLimited(Exception):
    """Typhoon ตอบ 429 (ถูกเรียกถี่เกินกำหนด) และรอแล้วก็ยังไม่ผ่าน"""

RATE_WAITS = (3, 8) 
_rate_lock = threading.Lock()
_rate_hits = 0

def rate_limit_hits():
    """จำนวนครั้งที่ Typhoon ตอบ 429 ตั้งแต่เปิดเซิร์ฟเวอร์ (ใช้เทียบก่อน/หลังคำขอ)"""
    return _rate_hits

def _create(**kwargs):
    global _rate_hits
    waits = list(RATE_WAITS)
    retried_server = False
    while True:
        try:
            return client.chat.completions.create(**kwargs)
        except RateLimitError as e:
            with _rate_lock:
                _rate_hits += 1
            if not waits:
                raise RateLimited("Typhoon rate limit exceeded") from e
            wait = waits.pop(0) + random.random()
            print(f"[llm] rate limited (429), waiting {wait:.0f}s", flush=True)
            time.sleep(wait)
        except (APIConnectionError, APIStatusError) as e:
            status = getattr(e, "status_code", None)
            if retried_server or (status is not None and status < 500):
                raise
            retried_server = True
            print(f"[llm] API error ({status or 'connection'}), retrying once", flush=True)
            time.sleep(2)

def ask(system, user, max_tokens=3000, temperature=0.3, attempts=3, require_thai=False):
    allow_cjk = bool(CJK_RE.search(user))
    content = ""
    retry_note = ""
    for attempt in range(attempts):
        t0 = time.perf_counter()
        r = _create(
            model=MODEL,
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": user + retry_note},
            ],
            temperature=temperature,
            max_tokens=max_tokens,
        )
        choice = r.choices[0]
        if choice.finish_reason == "length":
            print("WARNING: output truncated")
        usage = getattr(r, "usage", None)
        print(
            f"[llm] {time.perf_counter() - t0:.1f}s, "
            f"output tokens: {getattr(usage, 'completion_tokens', '?')}",
            flush=True,
        )
        content = choice.message.content
        problem = None
        if not allow_cjk and CJK_RE.search(content or ""):
            problem = "CJK characters found"
        elif require_thai and not mostly_thai(content or ""):
            if attempt >= 1:
                print("[llm] output still not in Thai, giving up retries", flush=True)
                return content
            problem = "output is not in Thai"
            retry_note = "\n\n(สำคัญ: ตอบเป็นภาษาไทยเท่านั้น ห้ามตอบเป็นภาษาอังกฤษ)"
        if not problem:
            return content
        print(f"[llm] {problem}, retrying ({attempt + 1}/{attempts})", flush=True)
    return content

def summarize(text):
    system = SUMMARY_SYSTEM
    user = (
        "สรุปเนื้อหาต่อไปนี้ให้กระชับ ตัดส่วนที่ซ้ำซ้อน "
        "คงใจความสำคัญไว้ จัดเป็นหัวข้อและข้อย่อย "
        + THAI_ONLY_RULE
        + "\n\n--- เนื้อหา ---\n" + text
        + "\n--- จบเนื้อหา ---\nเขียนบทสรุปเป็นภาษาไทยเท่านั้น"
    )
    return ask(system, user, require_thai=True)

def summarize_part(text):
    system = SUMMARY_SYSTEM
    user = (
        "ข้อความต่อไปนี้เป็นเพียงส่วนหนึ่งของบทเรียน สรุปให้กระชับ ตัดส่วนที่ซ้ำซ้อน "
        "คงใจความสำคัญไว้ จัดเป็นหัวข้อและข้อย่อย "
        "ใช้หัวข้อระดับ ### ไม่ต้องใส่เลขลำดับหน้าหัวข้อ "
        "ไม่ต้องมีชื่อเรื่องรวม คำนำ หรือบทสรุปท้าย "
        + THAI_ONLY_RULE
        + "\n\n--- เนื้อหา ---\n" + text
        + "\n--- จบเนื้อหา ---\nเขียนบทสรุปเป็นภาษาไทยเท่านั้น"
    )
    return ask(system, user, require_thai=True)

def _keyword_lines(raw):
    """เก็บเฉพาะบรรทัดที่เป็นรายการ (- / * / 1.) แล้วจัดให้เป็นรูปแบบ "- ..." เหมือนกันหมด"""
    lines = []
    for line in (raw or "").splitlines():
        m = re.match(r"^\s*(?:[-*\u2022]|\d+[.)])\s+(.*\S)\s*$", line)
        if m:
            lines.append("- " + m.group(1).strip())
    return lines

def _keyword_section(text):
    """ส่วน "คีย์เวิร์ดที่ควรจำ" ถ้าล้มเหลวหรือรูปแบบไม่ถูก คืนค่าว่าง เพื่อไม่ให้กระทบผลสรุปหลัก"""
    system = (
        "คุณเป็นผู้ช่วยสรุปบทเรียน ตอบเป็นภาษาไทย "
        "ยกเว้นศัพท์เทคนิคที่ให้คงเป็นภาษาอังกฤษ "
        "เลือกคีย์เวิร์ดจากเนื้อหาที่ให้มาเท่านั้น " + LANG_RULE
    )
    user = (
        "จากเนื้อหาบทเรียนต่อไปนี้ เลือกคีย์เวิร์ดสำคัญที่ควรจำ 8-12 คำ "
        "ตอบเป็นรายการหัวข้อย่อยเท่านั้น แต่ละบรรทัดใช้รูปแบบ: "
        "- **คำศัพท์** — คำอธิบายสั้นๆ ภาษาไทยไม่เกิน 1 บรรทัด "
        "คงศัพท์เทคนิคเป็นภาษาอังกฤษตามต้นฉบับ "
        "ห้ามมีคำนำ ห้ามมีหัวข้อ ห้ามมีข้อความอื่นนอกจากรายการ\n\n" + text[:20000]
    )
    try:
        raw = ask(system, user, temperature=0.2, max_tokens=700)
    except Exception as e:
        print(f"[llm] keywords failed: {e}", flush=True)
        return ""
    lines = _keyword_lines(raw)[:12]
    if len(lines) < 3:
        return ""
    return "### 🔑 คีย์เวิร์ดที่ควรจำ\n\n" + "\n".join(lines)

def split_chunks(text, size=3000):
    lines = [l.strip() for l in text.split("\n") if l.strip()]
    chunks, cur = [], ""
    for line in lines:
        if cur and len(cur) + len(line) > size:
            chunks.append(cur)
            cur = ""
        cur += line + "\n"
    if cur:
        chunks.append(cur)
    return chunks

def summarize_long(text):
    chunks = split_chunks(text, size=6000)
    workers = min(len(chunks) + 1, 6)
    with ThreadPoolExecutor(max_workers=workers) as ex:
        kw = ex.submit(_keyword_section, text) if ADD_KEYWORDS else None
        if len(chunks) == 1:
            summary = summarize(text)
        elif MERGE_SUMMARY:
            parts = list(ex.map(summarize, chunks))
            summary = summarize("\n\n".join(parts))
        else:
            parts = list(ex.map(summarize_part, chunks))
            summary = "\n\n".join(part.strip() for part in parts)
        keywords = kw.result() if kw else ""
    return summary + ("\n\n" + keywords if keywords else "")

def _parse_json(raw):
    raw = re.sub(r"```(?:json)?", "", raw).strip()
    match = re.search(r"\{.*\}", raw, re.S)
    return json.loads(match.group(0))


DIFFICULTY_GUIDE = {
    "ง่าย": {
        "bloom": "จำ (Remember) และ เข้าใจ (Understand)",
        "desc": (
            "ถามนิยาม ข้อเท็จจริง คำศัพท์ หรือความหมาย "
            "ที่ปรากฏตรงๆ ในบทสรุป ตอบได้โดยย้อนไปดูบทสรุป "
            "ตัวอย่างรูปแบบ: \"ข้อใดคือความหมายของ ...?\""
        ),
        "levels": "remember, understand",
        "first": "remember",
    },
    "ปานกลาง": {
        "bloom": "ประยุกต์ใช้ (Apply)",
        "desc": (
            "ให้สถานการณ์หรือโจทย์ใหม่ที่ต้องนำหลักการจากบทสรุปไปใช้ "
            "ไม่ใช่การท่องจำคำต่อคำ "
            "ตัวอย่างรูปแบบ: \"จากสถานการณ์ต่อไปนี้ ควรใช้หลักการใดในการ ...?\""
        ),
        "levels": "apply",
        "first": "apply",
    },
    "ยาก": {
        "bloom": "วิเคราะห์ (Analyze) และ ประเมิน (Evaluate)",
        "desc": (
            "ให้เปรียบเทียบ หาเหตุผล วิเคราะห์ข้อดีข้อเสีย "
            "หรือตัดสินว่าแนวทางใดเหมาะสมกว่า ห้ามถามตรงๆ แบบระดับง่าย "
            "ตัวเลือกลวงต้องฟังดูสมเหตุสมผล "
            "ตัวเลือกทุกตัวต้องยาวใกล้เคียงกัน ห้ามให้ตัวเลือกที่ถูกยาวหรือละเอียดกว่าตัวอื่น "
            "คำตอบต้องอาศัยการเปรียบเทียบหรือหาเหตุผล ไม่ใช่คัดลอกประโยคจากบทสรุป "
            "ตัวอย่างรูปแบบ: \"ข้อใดอธิบายสาเหตุของ ... ได้ถูกต้องที่สุด "
            "เมื่อเปรียบเทียบกับ ...?\""
        ),
        "levels": "analyze, evaluate",
        "first": "analyze",
    },
}

def generate_quiz(summary, n_mc=3, n_fill=0, difficulty="ปานกลาง", n_choices=4, retries=2):
    n_choices = max(3, min(int(n_choices), 6))
    guide = DIFFICULTY_GUIDE.get(difficulty, DIFFICULTY_GUIDE["ปานกลาง"])
    difficulty_desc = (
        f"{difficulty} ตามกรอบ Bloom's Taxonomy ระดับ {guide['bloom']}\n"
        f"ลักษณะคำถาม: {guide['desc']}"
    )
    bloom_rule = (
        "ทุกข้ออยู่ในระดับความยากที่กำหนดเท่านั้น "
        f"และต้องใส่ bloom_level เป็นหนึ่งใน: {guide['levels']}\n"
        "ถามเฉพาะสิ่งที่มีในบทสรุป ห้ามใช้ความรู้นอกเนื้อหา\n"
    )

    parts, schema_parts = [], []
    mc_rule = ""
    fill_rule = ""

    if n_mc > 0:
        parts.append(f"ข้อสอบปรนัย {n_choices} ตัวเลือก {n_mc} ข้อ")
        choices_example = ", ".join(['"..."'] * n_choices)
        schema_parts.append(
            '  "multiple_choice": [\n'
            f'    {{"question": "...", "choices": [{choices_example}], '
            f'"answer_index": 0, "explanation": "อธิบายสั้นๆ ว่าทำไมข้อนี้ถูก", '
            f'"bloom_level": "{guide["first"]}"}}\n'
            '  ]'
        )
        mc_rule = (
            f"ข้อปรนัยทุกข้อต้องมี choices ครบ {n_choices} ตัวเลือกพอดี "
            f"มีคำตอบที่ถูกเพียง 1 ตัวเลือก และ answer_index ต้องเป็นเลข 0 ถึง {n_choices - 1} "
            "ไม่ต้องใส่ ก. ข. ค. หรือ A. B. C. นำหน้าตัวเลือก\n"
        )

    if n_fill > 0:
        parts.append(f"ข้อเติมคำ {n_fill} ข้อ")
        fill_rule = (
            "ข้อเติมคำ: answer ต้องเป็นคำสั้นๆ (1-3 คำ) ตามศัพท์ที่ใช้ในบทสรุป "
            "และ accepted ต้องใส่คำที่ยอมรับได้ให้ครบ เช่น คำพ้องความหมาย คำย่อ "
            "คำเขียนอีกแบบ และศัพท์ภาษาอังกฤษที่ตรงกัน (ไม่ต้องใส่คำเดียวกับ answer ซ้ำ)\n"
        )
        schema_parts.append(
            '  "fill_blank": [\n'
            '    {"question": "ประโยคที่มี ____ เป็นช่องว่าง", "answer": "คำตอบ", '
            '"accepted": ["คำที่ยอมรับได้"], "explanation": "อธิบายสั้นๆ ว่าทำไมคำตอบนี้ถูก", '
            f'"bloom_level": "{guide["first"]}"\n'
            '  ]'
        )

    schema = "{\n" + ",\n".join(schema_parts) + "\n}"

    system = (
        "คุณเป็นผู้ออกข้อสอบภาษาไทย ตอบเป็น JSON เท่านั้น ห้ามมีข้อความอื่น "
        + LANG_RULE
    )
    user = (
        f"จากบทสรุปต่อไปนี้ สร้าง{' และ'.join(parts)}\n"
        f"ระดับความยาก: {difficulty_desc}\n"
        f"{bloom_rule}"
        f"{mc_rule}"
        f"{fill_rule}"
        "ตอบตามรูปแบบนี้เท่านั้น:\n"
        f"{schema}\n\n"
        f"บทสรุป:\n{summary}"
    )

    for _ in range(retries + 1):
        try:
            extra = max(0, n_choices - 4) * 30 * n_mc
            tokens_needed = min(6000, 1500 + (n_mc + n_fill) * 220 + extra)
            data = _parse_json(ask(system, user, temperature=0.3, max_tokens=tokens_needed))
            for q in data.get("multiple_choice", []):
                correct = q["choices"][q["answer_index"]]
                random.shuffle(q["choices"])
                q["answer_index"] = q["choices"].index(correct)
            return data
        except (json.JSONDecodeError, AttributeError, KeyError, IndexError, TypeError):
            continue
    raise ValueError("โมเดลตอบ JSON ไม่ถูกรูปแบบ")