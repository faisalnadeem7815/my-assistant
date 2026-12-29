import os
import json
import time
import base64
import requests
from io import BytesIO
from datetime import datetime
import firebase_admin
from firebase_admin import credentials, firestore
from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from PIL import Image
from pyzbar.pyzbar import decode as qr_decode
import google.generativeai as genai

# --- CONFIGURATION ---
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
FIREBASE_SA_JSON = os.environ.get("FIREBASE_SERVICE_ACCOUNT")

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
    return webdriver.Chrome(options=opts)

def solve_captcha_with_ai(img_bytes):
    """Gemini Vision sy CAPTCHA text parhwana."""
    try:
        img = Image.open(BytesIO(img_bytes))
        prompt = "Read the exact alphanumeric characters shown in this CAPTCHA image. Reply with ONLY the characters, no spaces, no punctuation."
        resp = vision_model.generate_content([prompt, img])
        return resp.text.strip().replace(" ", "")
    except Exception as e:
        print(f"CAPTCHA AI error: {e}")
        return ""

def extract_bill_with_ai(bill_text, provider, ref, qr_text=""):
    """AI sy bill text aur QR payload ko structured JSON mein badalna."""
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
    for attempt in range(3):
        try:
            driver.get("https://bill.pitc.com.pk/fescobill")
            time.sleep(3)

            ref_input = driver.find_element(By.CSS_SELECTOR, "input[name*='ref'], input[id*='ref'], input[type='text']")
            ref_input.clear()
            ref_input.send_keys(ref)

            # Check if CAPTCHA image exists
            captcha_imgs = driver.find_elements(By.CSS_SELECTOR, "img[src*='captcha'], img[id*='captcha'], img[alt*='captcha']")
            if captcha_imgs:
                cap_png = captcha_imgs[0].screenshot_as_png
                cap_text = solve_captcha_with_ai(cap_png)
                print(f"[{meter['label']}] Attempt {attempt+1} CAPTCHA -> {cap_text}")
                cap_inputs = driver.find_elements(By.CSS_SELECTOR, "input[name*='captcha'], input[id*='captcha']")
                if cap_inputs and cap_text:
                    cap_inputs[0].clear()
                    cap_inputs[0].send_keys(cap_text)

            submit = driver.find_element(By.CSS_SELECTOR, "input[type='submit'], button[type='submit']")
            submit.click()
            time.sleep(4)

            body_text = driver.find_element(By.TAG_NAME, "body").text
            if "REFERENCE NO" in body_text.upper() or "PAYABLE" in body_text.upper():
                # Try decoding QR images on bill page
                qr_data = ""
                for img_el in driver.find_elements(By.TAG_NAME, "img"):
                    try:
                        img_bytes = img_el.screenshot_as_png
                        decoded = qr_decode(Image.open(BytesIO(img_bytes)))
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
        except Exception as e:
            print(f"[{meter['label']}] Attempt {attempt+1} error: {e}")
    return None

def fetch_sngpl(driver, meter):
    ref = meter["ref"]
    for attempt in range(3):
        try:
            driver.get("https://www.sngpl.com.pk/login.jsp?mdids=85")
            time.sleep(3)

            acc_input = driver.find_element(By.CSS_SELECTOR, "input[name*='consumer'], input[id*='consumer'], input[type='text']")
            acc_input.clear()
            acc_input.send_keys(ref)

            captcha_imgs = driver.find_elements(By.CSS_SELECTOR, "img[src*='captcha'], img[id*='captcha'], img[src*='kaptcha']")
            if captcha_imgs:
                cap_png = captcha_imgs[0].screenshot_as_png
                cap_text = solve_captcha_with_ai(cap_png)
                print(f"[{meter['label']}] Attempt {attempt+1} CAPTCHA -> {cap_text}")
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
        except Exception as e:
            print(f"[{meter['label']}] Attempt {attempt+1} error: {e}")
    return None

def main():
    driver = create_driver()
    try:
        for m in METERS:
            print(f"Fetching {m['label']} ({m['ref']})...")
            result = fetch_fesco(driver, m) if m["provider"] == "FESCO" else fetch_sngpl(driver, m)
            if result:
                # Save latest snapshot for the main screen
                db.collection("latest_bills").document(m["id"]).set(result)
                print(f"Saved {m['label']} to Firestore.")
            else:
                print(f"Failed to fetch {m['label']}.")
    finally:
        driver.quit()

if __name__ == "__main__":
    main()
