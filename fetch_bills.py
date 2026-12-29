import os
import json
import time
from io import BytesIO
from datetime import datetime
import firebase_admin
from firebase_admin import credentials, firestore
from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.chrome.options import Options
from PIL import Image
from pyzbar.pyzbar import decode as qr_decode
import google.generativeai as genai

def log(msg):
    print(f"[{datetime.utcnow().strftime('%H:%M:%S')}] {msg}", flush=True)

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
FIREBASE_SA_JSON = os.environ.get("FIREBASE_SERVICE_ACCOUNT")

log("Initializing Gemini & Firebase...")
genai.configure(api_key=GEMINI_API_KEY)
vision_model = genai.GenerativeModel("gemini-2.0-flash")

cred_dict = json.loads(FIREBASE_SA_JSON)
if not firebase_admin._apps:
    firebase_admin.initialize_app(credentials.Certificate(cred_dict))
db = firestore.client()

METERS = [
    {"id": "fesco_1", "provider": "FESCO", "label": "FESCO #1", "ref": "09131430478309"},
    {"id": "fesco_2", "provider": "FESCO", "label": "FESCO #2", "ref": "09131430480118"},
    {"id": "sngpl_1", "provider": "SNGPL", "label": "SNGPL #1", "ref": "36301519942"},
    {"id": "sngpl_2", "provider": "SNGPL", "label": "SNGPL #2", "ref": "12457710841"},
]

def create_driver():
    opts = Options()
    opts.add_argument("--headless=new")
    opts.add_argument("--no-sandbox")
    opts.add_argument("--disable-dev-shm-usage")
    opts.add_argument("--window-size=1280,1024")
    opts.page_load_strategy = "eager"
    driver = webdriver.Chrome(options=opts)
    driver.set_page_load_timeout(20)
    driver.implicitly_wait(5)
    return driver

def solve_captcha_with_ai(img_bytes):
    try:
        img = Image.open(BytesIO(img_bytes))
        prompt = "Read the exact alphanumeric characters shown in this CAPTCHA image. Reply with ONLY the characters, no spaces, no punctuation."
        resp = vision_model.generate_content([prompt, img])
        return resp.text.strip().replace(" ", "")
    except Exception as e:
        log(f"CAPTCHA AI error: {e}")
        return ""

def extract_bill_with_ai(bill_text, provider, ref, qr_text=""):
    prompt = f"""
Extract the utility bill details into a valid JSON object ONLY (no markdown, no explanation).
Provider: {provider}
Reference/Account No: {ref}
QR Decoded Data (if any): {qr_text}

Bill Page Text:
{bill_text[:6000]}

Return JSON with keys:
{{
  "provider": "{provider}",
  "ref": "{ref}",
  "consumerName": "",
  "billingMonth": "",
  "issueDate": "",
  "dueDate": "",
  "units": "",
  "payableWithinDueDate": 0,
  "payableAfterDueDate": 0,
  "status": "unpaid",
  "details": {{}}
}}
Include all available charge heads, readings, taxes, subsidies, FFCA, and QR breakdown inside "details".
"""
    resp = vision_model.generate_content(prompt)
    raw = resp.text.strip()
    if raw.startswith("```"):
        raw = raw.split("```")[1]
        if raw.startswith("json"):
            raw = raw[4:]
    return json.loads(raw.strip())

def fetch_fesco(driver, meter):
    ref = meter["ref"]
    for attempt in range(2):
        try:
            log(f"[{meter['label']}] Attempt {attempt+1}: opening portal...")
            driver.get("https://bill.pitc.com.pk/fescobill")
            time.sleep(2)

            ref_input = driver.find_element(By.CSS_SELECTOR, "input[name*='ref'], input[id*='ref'], input[type='text']")
            ref_input.clear()
            ref_input.send_keys(ref)

            captcha_imgs = driver.find_elements(By.CSS_SELECTOR, "img[src*='captcha'], img[id*='captcha'], img[alt*='captcha']")
            if captcha_imgs:
                cap_png = captcha_imgs[0].screenshot_as_png
                cap_text = solve_captcha_with_ai(cap_png)
                log(f"[{meter['label']}] CAPTCHA solved -> {cap_text}")
                cap_inputs = driver.find_elements(By.CSS_SELECTOR, "input[name*='captcha'], input[id*='captcha']")
                if cap_inputs and cap_text:
                    cap_inputs[0].clear()
                    cap_inputs[0].send_keys(cap_text)

            submit = driver.find_element(By.CSS_SELECTOR, "input[type='submit'], button[type='submit']")
            submit.click()
            time.sleep(4)

            body_text = driver.find_element(By.TAG_NAME, "body").text
            if "REFERENCE NO" in body_text.upper() or "PAYABLE" in body_text.upper():
                qr_data = ""
                for img_el in driver.find_elements(By.TAG_NAME, "img"):
                    try:
                        decoded = qr_decode(Image.open(BytesIO(img_el.screenshot_as_png)))
                        if decoded:
                            qr_data += " | ".join([d.data.decode("utf-8", errors="ignore") for d in decoded])
                    except Exception:
                        pass
                data = extract_bill_with_ai(body_text, "FESCO", ref, qr_data)
                data["meterId"] = meter["id"]
                data["label"] = meter["label"]
                data["qrRaw"] = qr_data
                data["fetchedAt"] = datetime.utcnow().isoformat()
                return data
            else:
                log(f"[{meter['label']}] Bill page did not match expected keywords.")
        except Exception as e:
            log(f"[{meter['label']}] Attempt {attempt+1} error: {e}")
    return None

def fetch_sngpl(driver, meter):
    ref = meter["ref"]
    for attempt in range(2):
        try:
            log(f"[{meter['label']}] Attempt {attempt+1}: opening portal...")
            driver.get("https://www.sngpl.com.pk/login.jsp?mdids=85")
            time.sleep(2)

            acc_input = driver.find_element(By.CSS_SELECTOR, "input[name*='consumer'], input[id*='consumer'], input[type='text']")
            acc_input.clear()
            acc_input.send_keys(ref)

            captcha_imgs = driver.find_elements(By.CSS_SELECTOR, "img[src*='captcha'], img[id*='captcha'], img[src*='kaptcha']")
            if captcha_imgs:
                cap_png = captcha_imgs[0].screenshot_as_png
                cap_text = solve_captcha_with_ai(cap_png)
                log(f"[{meter['label']}] CAPTCHA solved -> {cap_text}")
                cap_inputs = driver.find_elements(By.CSS_SELECTOR, "input[name*='captcha'], input[id*='captcha'], input[name*='code']")
                if cap_inputs and cap_text:
                    cap_inputs[0].clear()
                    cap_inputs[0].send_keys(cap_text)

            submit = driver.find_element(By.CSS_SELECTOR, "input[type='submit'], button[type='submit']")
            submit.click()
            time.sleep(4)

            body_text = driver.find_element(By.TAG_NAME, "body").text
            if "BILLING MONTH" in body_text.upper() or "DUE DATE" in body_text.upper():
                data = extract_bill_with_ai(body_text, "SNGPL", ref)
                data["meterId"] = meter["id"]
                data["label"] = meter["label"]
                data["fetchedAt"] = datetime.utcnow().isoformat()
                return data
            else:
                log(f"[{meter['label']}] Bill page did not match expected keywords.")
        except Exception as e:
            log(f"[{meter['label']}] Attempt {attempt+1} error: {e}")
    return None

def main():
    log("Starting Chrome driver...")
    driver = create_driver()
    try:
        for m in METERS:
            log(f"--- Fetching {m['label']} ({m['ref']}) ---")
            result = fetch_fesco(driver, m) if m["provider"] == "FESCO" else fetch_sngpl(driver, m)
            if result:
                db.collection("latest_bills").document(m["id"]).set(result)
                log(f"SUCCESS: Saved {m['label']} to Firestore!")
            else:
                log(f"FAILED: Could not fetch {m['label']}.")
    finally:
        driver.quit()
        log("Done.")

if __name__ == "__main__":
    main()
