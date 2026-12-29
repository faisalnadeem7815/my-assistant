import os
import re
import json
import time
import base64
import requests
from io import BytesIO
from datetime import datetime
import cv2
import numpy as np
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
    {"id": "fesco_1", "provider": "FESCO", "label": "FESCO #1", "ref": "09131430478309"},
   # {"id": "fesco_2", "provider": "FESCO", "label": "FESCO #2", "ref": "09131430480118"},
   # {"id": "sngpl_1", "provider": "SNGPL", "label": "SNGPL #1", "ref": "36301519942"},
   # {"id": "sngpl_2", "provider": "SNGPL", "label": "SNGPL #2", "ref": "12457710841"},
]

def create_driver():
    opts = Options()
    opts.add_argument("--headless=new")
    opts.add_argument("--no-sandbox")
    opts.add_argument("--disable-dev-shm-usage")
    opts.add_argument("--disable-popup-blocking")
    opts.add_argument("--window-size=1280,1024")
    opts.add_argument("--disable-print-preview")
    opts.page_load_strategy = "eager"
    driver = webdriver.Chrome(options=opts)
    driver.set_page_load_timeout(15)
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

def parse_raast_qr(qr_data):
    """Extract IBAN and amount from EMVCo/Raast QR payload."""
    info = {"iban": "", "amount": 0}
    if not qr_data:
        return info
    iban_m = re.search(r"(PK\d{2}[A-Z]{4}\d{16})", qr_data)
    if iban_m:
        info["iban"] = iban_m.group(1)
    amt_m = re.search(r"530358654(\d{2})(\d+(?:\.\d+)?)", qr_data)
    if amt_m:
        ln = int(amt_m.group(1))
        info["amount"] = to_int(amt_m.group(2)[:ln])
    return info

def parse_fesco_bill(text, ref, qr_data=""):
    qr_info = parse_raast_qr(qr_data)
    name_val = find_first([
        r"NAME\s*&\s*ADDRESS\s*(?:نام\s*و\s*پتہ\s*)?\n?([^\n]+)",
        r"(Arshad\s+Bibi[^\n]+)"
    ], text)
    name_val = re.sub(r"نام\s*و\s*پتہ", "", name_val).strip()

    issue_date = find_first([r"ISSUE DATE[^\d]*(\d{1,2}\s+[A-Z]{3}\s+\d{2})"], text)
    bill_month = find_first([
        r"([A-Z]{3}\s+2[6-9])\s+DUE DATE",
        r"BILL MONTH\s+([A-Z]{3}\s+\d{2})",
        r"([A-Z]{3}\s+2[6-9])"
    ], text)
    if not bill_month and issue_date:
        bill_month = " ".join(issue_date.split()[-2:])

    return {
        "provider": "FESCO",
        "ref": ref,
        "consumerId": find_first([r"CONSUMER ID[^\d]*(\d{8,14})"], text),
        "consumerName": name_val,
        "billingMonth": bill_month,
        "issueDate": issue_date,
        "dueDate": find_first([r"DUE DATE[^\d]*(\d{1,2}\s+[A-Z]{3}\s+\d{2})", r"(\d{1,2}\s+[A-Z]{3}\s+\d{2})\s+PAYABLE"], text),
        "units": find_first([r"UNITS[^\d]{0,15}(\d{1,5})\b", r"\b\d{5}\s+\d{5}\s+(\d{1,4})\b"], text),
        "payableWithinDueDate": to_int(find_first([r"PAYABLE WITHIN\s+DUE DATE[^\d]*([\d,]+)", r"Grand Total[^\d]*([\d,]+)"], text)) or qr_info["amount"],
        "payableAfterDueDate": to_int(find_first([r"Till\s+\d{2}-[A-Z]{3}-\d{2}\s*([\d,]+)", r"PAYABLE\s+AFTER DUE\s+DATE[^\d]*([\d,]+)"], text)),
        "status": "unpaid",
        "qrRaw": qr_data,
        "qrAmount": qr_info["amount"],
        "qrIban": qr_info["iban"],
        "details": {
            "totalElectricityCharges": to_int(find_first([r"Total Electricity Charges[^\d]*([\d,]+)", r"Electricity Charges[^\d]*([\d,]+)"], text)),
            "subsidies": to_int(find_first([r"Subsidies[^\d]*([\d,]+)"], text)),
            "netElectricityCharges": to_int(find_first([r"Net Electricity Charges[^\d]*([\d,]+)", r"Net Charges[^\d]*([\d,]+)"], text)),
            "taxes": to_int(find_first([r"Taxes[^\d]*([\d,]+)"], text)),
            "currentBill": to_int(find_first([r"Current Bill[^\d]*([\d,]+)"], text)),
            "ffca": to_int(find_first([r"Total FFCA[^\d]*([\d,]+)"], text)),
        },
        "rawSnippet": text[:1500],
    }

def parse_sngpl_bill(text, ref):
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
def parse_fesco_details_qr(qr_text):
    """Parse FESCO Charges/Consumer Details QR into structured fields."""
    if not qr_text or "CONSUMER DETAILS" not in qr_text.upper():
        return {}
    return {
        "oldRef": find_first([r"OLD\s*REF\s*:?\s*(\d+)"], qr_text),
        "consumerId": find_first([r"CONSUMER\s*ID\s*:?\s*(\d+)"], qr_text),
        "division": find_first([r"DIVISION\s*NAME\s*:?\s*([^\n]+)"], qr_text).strip(),
        "subdivision": find_first([r"SUBDIVISION\s*NAME\s*:?\s*([^\n]+)"], qr_text).strip(),
        "connectionDate": find_first([r"CONN(?:ECTION)?\s*DATE\s*:?\s*([\d-]+)"], qr_text),
        "sanctionedLoad": find_first([r"SAN(?:CTIONED)?\s*LOAD\s*:?\s*([\d.]+)"], qr_text),
        "units": find_first([r"UNITS\s*:?\s*(\d+)"], qr_text),
        "variableCharges": find_first([r"VARIABLE\s*CH(?:A)?RG(?:ES)?\s*:?\s*([\d,.]+)"], qr_text),
        "fixedCharges": find_first([r"FIXED\s*CH(?:A)?RG(?:ES)?\s*:?\s*([\d,.]+)"], qr_text),
        "qta": find_first([r"QTA\s*:?\s*([\d,.]+)"], qr_text),
        "fcSurcharge": find_first([r"F\.?C\.?\s*SUR(?:CHARGE)?\s*:?\s*([\d,.]+)"], qr_text),
        "energyTotal": find_first([r"ENERGY\s*DETAILS\s*[=:]?\s*([\d,.]+)"], qr_text),
        "gst": find_first([r"\bGST\s*:?\s*([\d,.]+)"], qr_text),
        "electricityDuty": find_first([r"\bED\s*:?\s*([\d,.]+)"], qr_text),
        "taxesTotal": find_first([r"TAXES\s*[=:]?\s*([\d,.]+)"], qr_text),
        "ffcaTotal": find_first([r"FFCA\s*DETAILS\s*[=:]?\s*([\d,.]+)"], qr_text),
    }
def decode_qr_from_image(pil_img):
    gray = pil_img.convert("L")
    padded = ImageOps.expand(gray, border=30, fill=255)
    for scale in (1, 2, 3):
        img_s = padded if scale == 1 else padded.resize((padded.width * scale, padded.height * scale), Image.NEAREST)
        bw = img_s.point(lambda x: 0 if x < 140 else 255, "1").convert("L")
        res = qr_decode(bw)
        if res:
            return " | ".join([d.data.decode("utf-8", errors="ignore") for d in res])
    cv_img = np.array(padded)
    detector = cv2.QRCodeDetector()
    data, _, _ = detector.detectAndDecode(cv_img)
    return data if data else ""

def decode_qr_from_page(driver):
    """Collect all QR codes from img, canvas, and scrolled viewport crops."""
    found = []

    def add_qr(q):
        if q and q not in found:
            found.append(q)

    # 1. Scan all <img> elements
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
            add_qr(decode_qr_from_image(pil_img))
        except Exception:
            pass

    # 2. Scan all <canvas> elements (many portals render QR on canvas)
    for c_el in driver.find_elements(By.TAG_NAME, "canvas"):
        try:
            data_url = driver.execute_script("return arguments[0].toDataURL('image/png');", c_el)
            if data_url and "," in data_url:
                pil_img = Image.open(BytesIO(base64.b64decode(data_url.split(",", 1)[1])))
                add_qr(decode_qr_from_image(pil_img))
        except Exception:
            pass

    # 3. Scroll page (top -> middle -> bottom) and scan screenshots if < 2 QRs found
    if len(found) < 2:
        try:
            total_h = driver.execute_script("return document.body.scrollHeight;") or 1500
            for y in (0, int(total_h * 0.4), int(total_h * 0.75)):
                driver.execute_script(f"window.scrollTo(0, {y});")
                time.sleep(0.4)
                full_img = Image.open(BytesIO(driver.get_screenshot_as_png()))
                add_qr(decode_qr_from_image(full_img))
                if len(found) >= 2:
                    break
        except Exception:
            pass

    payment_qr = ""
    details_qr = ""
    charges_candidates = []

    for q in found:
        qu = q.upper()
        if q.startswith("000201") or "RAAST" in qu:
            payment_qr = q
        else:
            charges_candidates.append(q)

    # Prefer the QR that explicitly contains charges/bill breakdown, otherwise the longest non-Raast QR
    for q in charges_candidates:
        qu = q.upper()
        if any(k in qu for k in ["CHARGE", "SUBSID", "GST", "TAX", "TARIFF", "BILL"]):
            details_qr = q
            break
    if not details_qr and charges_candidates:
        details_qr = max(charges_candidates, key=len)

    return {"payment": payment_qr, "details": details_qr, "all": found}
def fetch_fesco(driver, meter):
    ref = meter["ref"]
    for attempt in range(4):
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
                qr_res = decode_qr_from_page(driver)
                log(f"[{meter['label']}] QRs found={len(qr_res['all'])} | details={qr_res['details'][:100] if qr_res['details'] else 'NONE'} | payment={qr_res['payment'][:60] if qr_res['payment'] else 'NONE'}")
                data = parse_fesco_bill(body_text, ref, qr_res["payment"])
                data["qrDetailsRaw"] = qr_res["details"]
                data["qrAll"] = qr_res["all"]
                data["qrBreakdown"] = parse_fesco_details_qr(qr_res["details"])
                data["meterId"] = meter["id"]
                data["label"] = meter["label"]
                data["fetchedAt"] = datetime.utcnow().isoformat()
                return data
            else:
                log(f"[{meter['label']}] Retry needed.")
        except Exception as e:
            log(f"[{meter['label']}] Attempt {attempt+1} error: {e}")
    return None

def fetch_sngpl(driver, meter):
    ref = meter["ref"]
    main_window = driver.current_window_handle
    for attempt in range(4):
        try:
            log(f"[{meter['label']}] Attempt {attempt+1}: opening portal...")
            driver.switch_to.window(main_window)
            driver.get("https://www.sngpl.com.pk/login.jsp?mdids=85")
            time.sleep(2)

            acc_input = driver.find_element(By.CSS_SELECTOR, "input[placeholder*='Consumer'], input[name*='consumer'], input[id*='consumer']")
            acc_input.clear()
            acc_input.send_keys(ref)

            form = acc_input.find_element(By.XPATH, "./ancestor::form[1]")
            captcha_imgs = form.find_elements(By.CSS_SELECTOR, "img[src*='captcha'], img[id*='captcha'], img[src*='kaptcha']")
            cap_text = ""
            cap_inputs = []
            if captcha_imgs:
                cap_text = solve_captcha_offline(captcha_imgs[0].screenshot_as_png)
                if len(cap_text) != 6:
                    log(f"[{meter['label']}] Skipping short OCR '{cap_text}', retrying...")
                    continue
                log(f"[{meter['label']}] Offline CAPTCHA -> {cap_text}")
                cap_inputs = [
                    el for el in form.find_elements(By.CSS_SELECTOR, "input[type='text'], input:not([type])")
                    if el != acc_input and el.is_displayed()
                ]
                if cap_inputs:
                    cap_inputs[0].clear()
                    cap_inputs[0].send_keys(cap_text)

            submit = driver.find_element(By.XPATH, "//input[@type='submit' and translate(@value,'submit','SUBMIT')='SUBMIT'] | //button[translate(normalize-space(.),'submit','SUBMIT')='SUBMIT']")
            # Force form to open in the SAME tab instead of a hanging popup window
            driver.execute_script("""
                var btn = arguments[0];
                var frm = btn.form || btn.closest('form');
                if (frm) { frm.target = '_self'; }
                window.open = function(url) { window.location.href = url; return window; };
            """, submit)
            driver.execute_script("arguments[0].click();", submit)

            time.sleep(4)
            try:
                alert = driver.switch_to.alert
                log(f"[{meter['label']}] Alert: {alert.text}")
                alert.accept()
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
                log(f"[{meter['label']}] Retry needed.")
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
