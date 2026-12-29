import cv2
import numpy as np
import os
import re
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
from PIL import Image, ImageOps
from pyzbar.pyzbar import decode as qr_decode
import ddddocr

def log(msg):
    print(f"[{datetime.utcnow().strftime('%H:%M:%S')}] {msg}", flush=True)

FIREBASE_SA_JSON = os.environ.get("FIREBASE_SERVICE_ACCOUNT")

log("Initializing offline OCR (ddddocr) & Firebase...")
ocr = ddddocr.DdddOcr(show_ad=False)

cred_dict = json.loads(FIREBASE_SA_JSON)
if not firebase_admin._apps:
    firebase_admin.initialize_app(credentials.Certificate(cred_dict))
db = firestore.client()

METERS = [
   # {"id": "fesco_1", "provider": "FESCO", "label": "FESCO #1", "ref": "09131430478309"},
   # {"id": "fesco_2", "provider": "FESCO", "label": "FESCO #2", "ref": "09131430480118"},
    {"id": "sngpl_1", "provider": "SNGPL", "label": "SNGPL #1", "ref": "36301519942"},
   # {"id": "sngpl_2", "provider": "SNGPL", "label": "SNGPL #2", "ref": "12457710841"},
]

def create_driver():
    opts = Options()
    opts.add_argument("--headless=new")
    opts.add_argument("--no-sandbox")
    opts.add_argument("--disable-dev-shm-usage")
    opts.add_argument("--disable-popup-blocking")
    opts.add_argument("--window-size=1280,1024")
    opts.page_load_strategy = "eager"
    driver = webdriver.Chrome(options=opts)
    driver.set_page_load_timeout(20)
    driver.implicitly_wait(4)
    return driver

def solve_captcha_offline(img_bytes):
    try:
        res = ocr.classification(img_bytes)
        return re.sub(r"[^A-Za-z0-9]", "", res or "")
    except Exception as e:
        log(f"Offline OCR error: {e}")
        return ""

def find_first(patterns, text, default=""):
    for p in patterns:
        m = re.search(p, text, re.IGNORECASE | re.MULTILINE)
        if m:
            return m.group(1).strip()
    return default

def to_int(val):
    digits = re.sub(r"[^\d]", "", str(val or ""))
    return int(digits) if digits else 0

def parse_fesco_bill(text, ref, qr_data=""):
    return {
        "provider": "FESCO",
        "ref": ref,
        "consumerName": find_first([r"NAME\s*&\s*ADDRESS\s*\n([^\n]+)", r"Arshad[^\n]+"], text),
        "billingMonth": find_first([r"([A-Z]{3}\s+\d{2})\s+DUE DATE", r"BILL MONTH\s+([A-Z]{3}\s+\d{2})", r"\b([A-Z]{3}\s*2\d)\b"], text),
        "issueDate": find_first([r"ISSUE DATE[^\d]*(\d{1,2}\s+[A-Z]{3}\s+\d{2})"], text),
        "dueDate": find_first([r"DUE DATE[^\d]*(\d{1,2}\s+[A-Z]{3}\s+\d{2})", r"(\d{1,2}\s+[A-Z]{3}\s+\d{2})\s+PAYABLE"], text),
        "units": find_first([r"UNITS[^\d]{0,15}(\d{1,5})\b", r"\b\d{5}\s+\d{5}\s+(\d{1,4})\b"], text),
        "payableWithinDueDate": to_int(find_first([r"PAYABLE WITHIN\s+DUE DATE[^\d]*([\d,]+)", r"Grand Total[^\d]*([\d,]+)"], text)),
        "payableAfterDueDate": to_int(find_first([r"Till\s+\d{2}-[A-Z]{3}-\d{2}\s*([\d,]+)", r"PAYABLE\s+AFTER DUE\s+DATE[^\d]*([\d,]+)"], text)),
        "status": "unpaid",
        "qrRaw": qr_data,
        "details": {
            "totalElectricityCharges": to_int(find_first([r"Total Electricity Charges[^\d]*([\d,]+)"], text)),
            "subsidies": to_int(find_first([r"Subsidies[^\d]*([\d,]+)"], text)),
            "netElectricityCharges": to_int(find_first([r"Net Electricity Charges[^\d]*([\d,]+)"], text)),
            "taxes": to_int(find_first([r"Taxes[^\d]*([\d,]+)"], text)),
            "currentBill": to_int(find_first([r"Current Bill[^\d]*([\d,]+)"], text)),
            "ffca": to_int(find_first([r"Total FFCA[^\d]*([\d,]+)"], text)),
        },
        "rawSnippet": text[:1500],
    }

def parse_sngpl_bill(text, ref):
    # SNGPL popup text line contains: <ref> <Month YYYY> <withinDue> <DD-MM-YYYY> <afterDue>
    summary_m = re.search(
        rf"{re.escape(ref)}\s+([A-Za-z]{{3}}\s+\d{{4}})\s+([\d,]+)\s+(\d{{2}}-\d{{2}}-\d{{4}})\s+([\d,]+)",
        text
    )
    billing_month = summary_m.group(1) if summary_m else find_first([r"\b((?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+\d{4})\b"], text)
    payable_within = to_int(summary_m.group(2)) if summary_m else to_int(find_first([r"Payable within Due Date[^\d]*([\d,]+)", r"Total Amount Due[^\d]*([\d,]+)"], text))
    due_date = summary_m.group(3) if summary_m else find_first([r"Due Date[^\d]*(\d{2}-\d{2}-\d{4})"], text)
    payable_after = to_int(summary_m.group(4)) if summary_m else to_int(find_first([r"Payable After Due Date[^\d]*([\d,]+)"], text))

    raw_name = find_first([r"Name:\s*(?:نام\s*)?([^\n]+)", r"Account ID\s+\d+"], text)
    clean_name = raw_name.replace("نام", "").strip()

    return {
        "provider": "SNGPL",
        "ref": ref,
        "consumerName": clean_name,
        "billingMonth": billing_month,
        "issueDate": find_first([r"Issue Date:\s*([\d-]+)"], text),
        "dueDate": due_date,
        "units": find_first([r"Gas Consumed HM3[^\d]*([\d.]+)", r"HM3[^\d]*([\d.]+)"], text),
        "payableWithinDueDate": payable_within,
        "payableAfterDueDate": payable_after,
        "status": "unpaid",
        "details": {
            "gasCharges": find_first([r"Gas Charges[^\d]*([\d.,]+)"], text),
            "meterRent": find_first([r"Meter Rent[^\d]*([\d.,]+)"], text),
            "fixedCharges": find_first([r"Fixed Charges[^\d]*([\d.,]+)"], text),
            "gst": find_first([r"GST[^\d]*([\d.,]+)"], text),
            "currentBill": find_first([r"Current Bill[^\d]*([\d.,]+)"], text),
            "arrears": find_first([r"Arrears[^\d]*([\d.,]+)"], text),
        },
        "rawSnippet": text[:1500],
    }
def decode_qr_from_image(pil_img):
    """Try both pyzbar (padded + threshold) and OpenCV QRCodeDetector."""
    gray = pil_img.convert("L")
    padded = ImageOps.expand(gray, border=30, fill=255)

    # 1. Try pyzbar at 1x, 2x, 3x with sharp thresholding
    for scale in (1, 2, 3):
        img_s = padded if scale == 1 else padded.resize((padded.width * scale, padded.height * scale), Image.NEAREST)
        bw = img_s.point(lambda x: 0 if x < 140 else 255, "1").convert("L")
        res = qr_decode(bw)
        if res:
            return " | ".join([d.data.decode("utf-8", errors="ignore") for d in res])

    # 2. Fallback: OpenCV QRCodeDetector
    cv_img = np.array(padded)
    detector = cv2.QRCodeDetector()
    data, _, _ = detector.detectAndDecode(cv_img)
    if data:
        return data
    return ""

def decode_qr_from_page(driver):
    """Scan all <img> elements AND high-res page screenshot fallback."""
    for img_el in driver.find_elements(By.TAG_NAME, "img"):
        try:
            src = img_el.get_attribute("src") or ""
            pil_img = None
            if src.startswith("data:image"):
                pil_img = Image.open(BytesIO(base64.b64decode(src.split(",", 1)[1])))
            elif src.startswith("http"):
                r = requests.get(src, timeout=8)
                if r.status_code == 200:
                    pil_img = Image.open(BytesIO(r.content))
            if pil_img is None:
                pil_img = Image.open(BytesIO(img_el.screenshot_as_png))
            q = decode_qr_from_image(pil_img)
            if q:
                return q
        except Exception:
            pass

    # Fallback: scan top-half of full page screenshot (catches <canvas> / <svg> QR)
    try:
        full_png = driver.get_screenshot_as_png()
        full_img = Image.open(BytesIO(full_png))
        w, h = full_img.size
        top_crop = full_img.crop((0, 0, w, int(h * 0.65)))
        q = decode_qr_from_image(top_crop)
        if q:
            return q
    except Exception:
        pass
    return ""
def fetch_fesco(driver, meter):
    ref = meter["ref"]
    for attempt in range(3):
        try:
            log(f"[{meter['label']}] Attempt {attempt+1}: opening portal...")
            driver.get("https://bill.pitc.com.pk/fescobill")
            time.sleep(2)

            ref_input = driver.find_element(By.CSS_SELECTOR, "input[name*='ref'], input[id*='ref'], input[type='text']")
            ref_input.clear()
            ref_input.send_keys(ref)

            captcha_imgs = driver.find_elements(By.CSS_SELECTOR, "img[src*='captcha'], img[id*='captcha'], img[alt*='captcha']")
            if captcha_imgs:
                cap_text = solve_captcha_offline(captcha_imgs[0].screenshot_as_png)
                log(f"[{meter['label']}] Offline CAPTCHA -> {cap_text}")
                cap_inputs = driver.find_elements(By.CSS_SELECTOR, "input[name*='captcha'], input[id*='captcha']")
                if cap_inputs and cap_text:
                    cap_inputs[0].clear()
                    cap_inputs[0].send_keys(cap_text)

            submit = driver.find_element(By.CSS_SELECTOR, "input[type='submit'], button[type='submit']")
            submit.click()
            time.sleep(3)

            body_text = driver.find_element(By.TAG_NAME, "body").text
            if "REFERENCE NO" in body_text.upper() or "PAYABLE" in body_text.upper():
                qr_data = decode_qr_from_page(driver)
                log(f"[{meter['label']}] QR decoded: {qr_data[:120] if qr_data else 'NONE'}")

                data = parse_fesco_bill(body_text, ref, qr_data)
                data["meterId"] = meter["id"]
                data["label"] = meter["label"]
                data["fetchedAt"] = datetime.utcnow().isoformat()
                return data
            else:
                log(f"[{meter['label']}] Retry needed. Snippet: {body_text[:150].replace(chr(10), ' ')}")
        except Exception as e:
            log(f"[{meter['label']}] Attempt {attempt+1} error: {e}")
    return None

def fetch_sngpl(driver, meter):
    ref = meter["ref"]
    main_window = driver.current_window_handle
    for attempt in range(8):
        try:
            log(f"[{meter['label']}] Attempt {attempt+1}: opening portal...")
            driver.switch_to.window(main_window)
            driver.get("https://www.sngpl.com.pk/login.jsp?mdids=85")
            time.sleep(2)

            acc_input = driver.find_element(By.CSS_SELECTOR, "input[placeholder*='Consumer'], input[name*='consumer'], input[id*='consumer']")
            acc_input.clear()
            acc_input.send_keys(ref)

            # Find CAPTCHA input ONLY inside the same <form> as acc_input
            form = acc_input.find_element(By.XPATH, "./ancestor::form[1]")
            captcha_imgs = form.find_elements(By.CSS_SELECTOR, "img[src*='captcha'], img[id*='captcha'], img[src*='kaptcha']")
            cap_text = ""
            cap_inputs = []
            if captcha_imgs:
                cap_text = solve_captcha_offline(captcha_imgs[0].screenshot_as_png)
                if len(cap_text) != 6:
                    log(f"[{meter['label']}] Skipping short OCR result '{cap_text}', retrying...")
                    continue
                log(f"[{meter['label']}] Offline CAPTCHA (exact case) -> {cap_text}")
                cap_inputs = [
                    el for el in form.find_elements(By.CSS_SELECTOR, "input[type='text'], input:not([type])")
                    if el != acc_input and el.is_displayed()
                ]
                if cap_inputs and cap_text:
                    cap_inputs[0].clear()
                    cap_inputs[0].send_keys(cap_text)

            before_handles = set(driver.window_handles)
            submit = driver.find_element(By.XPATH, "//input[@type='submit' and translate(@value,'submit','SUBMIT')='SUBMIT'] | //button[translate(normalize-space(.),'submit','SUBMIT')='SUBMIT']")
            # Debug check: confirm both inputs and exact submit button
            log(f"[{meter['label']}] Inputs -> acc='{acc_input.get_attribute('value')}', cap_found={len(cap_inputs)}, cap_val='{cap_inputs[0].get_attribute('value') if cap_inputs else 'NONE'}'")
            form_action = submit.get_attribute("formAction") or (submit.find_element(By.XPATH, "./ancestor::form[1]").get_attribute("action") if submit.find_elements(By.XPATH, "./ancestor::form[1]") else "NO_FORM")
            log(f"[{meter['label']}] Submit -> tag={submit.tag_name}, val='{submit.get_attribute('value')}', form_action='{form_action}'")
            driver.execute_script("arguments[0].click();", submit)

            popup_handle = None
            for _ in range(20):
                time.sleep(0.5)
                new_handles = set(driver.window_handles) - before_handles
                if new_handles:
                    popup_handle = new_handles.pop()
                    break

            if popup_handle:
                log(f"[{meter['label']}] Popup window detected!")
                driver.switch_to.window(popup_handle)
                time.sleep(3)
                body_text = driver.find_element(By.TAG_NAME, "body").text
                driver.close()
                driver.switch_to.window(main_window)
            else:
                # Check if alert popup appeared (e.g. Invalid Captcha)
                try:
                    alert = driver.switch_to.alert
                    alert_text = alert.text
                    alert.accept()
                    log(f"[{meter['label']}] Alert message: {alert_text}")
                except Exception:
                    pass
                body_text = driver.find_element(By.TAG_NAME, "body").text

            upper_text = body_text.upper()
            keywords = ["ACCOUNT ID", "PAYABLE WITHIN DUE DATE", "DUE DATE", "CURRENT CHARGES", "METER READING", "GAS CHARGES"]
            if any(k in upper_text for k in keywords):
                data = parse_sngpl_bill(body_text, ref)
                data["meterId"] = meter["id"]
                data["label"] = meter["label"]
                data["fetchedAt"] = datetime.utcnow().isoformat()
                return data
            else:
                # Print last part of page text (form/error area) instead of top navbar
                log(f"[{meter['label']}] Retry needed. Form area: {body_text[600:950].replace(chr(10), ' ')}")
        except Exception as e:
            log(f"[{meter['label']}] Attempt {attempt+1} error: {e}")
            try:
                driver.switch_to.window(main_window)
            except Exception:
                pass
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
