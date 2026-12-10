import csv
import hashlib
import json
import re
import subprocess
import tempfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from io import BytesIO
from pathlib import Path

from PIL import Image


SOURCE_ROOT = Path.home() / "Descargas" / "Tecnoglobal Importadora Quito - Guayaquil" / "PRECIOS DISTRIBUIDORES"
OUTPUT_PATH = Path(__file__).resolve().parent / "data" / "tecnoglobal-products.json"
IMAGE_EXTENSIONS = {".jpeg", ".jpg", ".png"}
def run_tesseract(image_bytes, *options):
    result = subprocess.run(
        ["tesseract", "stdin", "stdout", *options],
        input=image_bytes,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=45,
        check=False,
    )
    if result.returncode:
        raise RuntimeError("Tesseract no pudo procesar una imagen.")
    return result.stdout.decode("utf-8", errors="replace")


def color_tag_boxes(image):
    scale = min(600 / image.width, 900 / image.height, 1)
    sample = image.resize((max(1, round(image.width * scale)), max(1, round(image.height * scale)))).convert("HSV")
    width, height = sample.size
    pixels = list(sample.get_flattened_data())
    mask = bytearray(width * height)
    for index, (hue, saturation, value) in enumerate(pixels):
        red = hue < 18 or hue > 240
        blue = 108 < hue < 205
        if saturation > 105 and value > 75 and (red or blue):
            mask[index] = 1

    visited = bytearray(width * height)
    boxes = []
    for index, active in enumerate(mask):
        if not active or visited[index]:
            continue
        stack = [index]
        visited[index] = 1
        left = right = index % width
        top = bottom = index // width
        area = 0
        while stack:
            current = stack.pop()
            x = current % width
            y = current // width
            left = min(left, x)
            right = max(right, x)
            top = min(top, y)
            bottom = max(bottom, y)
            area += 1
            for next_y in range(max(0, y - 1), min(height, y + 2)):
                for next_x in range(max(0, x - 1), min(width, x + 2)):
                    neighbor = next_y * width + next_x
                    if mask[neighbor] and not visited[neighbor]:
                        visited[neighbor] = 1
                        stack.append(neighbor)

        box_width = right - left + 1
        box_height = bottom - top + 1
        aspect_ratio = box_width / box_height
        if (
            area >= 100
            and box_width >= 25
            and box_height >= 10
            and 1.3 <= aspect_ratio <= 7
            and box_width < width * 0.45
            and box_height < height * 0.14
        ):
            boxes.append((left, top, right + 1, bottom + 1))

    boxes.sort(key=lambda box: (box[1], box[0]))
    return boxes, scale


def ocr_tag_text(image, box, scale, region):
    left, top, right, bottom = box
    width = right - left
    height = bottom - top
    if region == "amount":
        crop = (
            left + round(width * 0.05),
            top + round(height * 0.12),
            left + round(width * 0.63),
            top + round(height * 0.78),
        )
    else:
        crop = (
            left + round(width * 0.58),
            top + round(height * 0.03),
            left + round(width * 0.98),
            top + round(height * 0.60),
        )
    original_box = tuple(round(value / scale) for value in crop)
    original_box = (
        max(0, original_box[0]),
        max(0, original_box[1]),
        min(image.width, original_box[2]),
        min(image.height, original_box[3]),
    )
    cropped = image.crop(original_box)
    cropped = cropped.resize((max(1, cropped.width * 6), max(1, cropped.height * 6)))
    output = []
    modes = ("7", "8") if region == "amount" else ("8", "13")
    for mode in modes:
        text = run_tesseract(
            image_bytes(cropped),
            "-l",
            "eng",
            "--psm",
            mode,
            "-c",
            "tessedit_char_whitelist=0123456789.$,+IVA",
        ).strip()
        output.append(re.sub(r"\s+", "", text))
    return output


def image_bytes(image):
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def parse_amount(texts):
    parsed = []
    for text in texts:
        match = re.search(r"\$?\s*(\d{1,4})(?:[.,](\d{2}))?", text)
        if match:
            parsed.append((int(match.group(1)), int(match.group(2) or 0)))
    if not parsed:
        return None, False
    amount, cents = Counter(parsed).most_common(1)[0][0]
    return amount + cents / 100, len(parsed) > 1 and len(set(parsed)) == 1


def parse_cents(texts):
    parsed = []
    for text in texts:
        digits = re.sub(r"\D", "", text)
        if len(digits) == 2:
            parsed.append(int(digits))
    if not parsed:
        return None, False
    cents = Counter(parsed).most_common(1)[0][0]
    return cents, len(parsed) > 1 and len(set(parsed)) == 1


def extract_price(image, box, scale):
    amount_texts = ocr_tag_text(image, box, scale, "amount")
    amount, amount_agrees = parse_amount(amount_texts)
    if amount is None:
        return None, 0, amount_texts

    cents_texts = ocr_tag_text(image, box, scale, "cents")
    cents, cents_agrees = parse_cents(cents_texts)
    if cents is not None:
        amount = int(amount) + cents / 100
    confidence = 0.9 if amount_agrees and cents_agrees else 0.5 if amount_agrees else 0.3
    if not 0 < amount < 100000:
        return None, 0, amount_texts + cents_texts
    return round(amount, 2), confidence, amount_texts + cents_texts


def ocr_words(source_image):
    text = run_tesseract(
        source_image,
        "-l",
        "eng+spa",
        "--psm",
        "11",
        "tsv",
    )
    rows = csv.DictReader(text.splitlines(), delimiter="\t")
    return [
        {
            "text": row["text"].strip(),
            "confidence": float(row["conf"] or -1),
            "left": int(row["left"]),
            "top": int(row["top"]),
            "width": int(row["width"]),
            "height": int(row["height"]),
        }
        for row in rows
        if row.get("text", "").strip() and row.get("level") == "5"
    ]


def product_codes(words):
    markers = [word for word in words if re.fullmatch(r"c[oó]d(?:igo)?[:.]?", word["text"].casefold())]
    results = []
    for marker in markers:
        marker_y = marker["top"] + marker["height"] / 2
        marker_right = marker["left"] + marker["width"]
        matches = [
            word for word in words
            if re.fullmatch(r"\d{4,8}", word["text"])
            and word["confidence"] >= 40
            and abs(word["top"] + word["height"] / 2 - marker_y) <= 35
            and -10 <= word["left"] - marker_right <= 70
        ]
        if matches:
            code = min(matches, key=lambda word: abs(word["top"] - marker["top"]) + abs(word["left"] - marker_right))
            results.append({
                "code": code["text"],
                "left": code["left"],
                "top": code["top"],
                "confidence": min(marker["confidence"], code["confidence"]),
                "marked": True,
            })
    known_codes = {(item["code"], item["left"], item["top"]) for item in results}
    for word in words:
        position = (word["text"], word["left"], word["top"])
        if (
            re.fullmatch(r"\d{5,8}", word["text"])
            and word["confidence"] >= 55
            and position not in known_codes
        ):
            results.append({
                "code": word["text"],
                "left": word["left"],
                "top": word["top"],
                "confidence": word["confidence"],
                "marked": False,
            })
    return results


def nearest_code(codes, box, scale):
    left, top, right, bottom = box
    center_x = ((left + right) / 2) / scale
    center_y = ((top + bottom) / 2) / scale
    candidates = []
    for code in codes:
        delta_x = abs(code["left"] - center_x)
        delta_y = abs(code["top"] - center_y)
        distance = delta_x + delta_y * 1.5
        if distance <= 400:
            candidates.append((distance, not code["marked"], code))
    return min(candidates, key=lambda item: (item[0], item[1]))[2] if candidates else None


def product_name(category, filename, code):
    stem = re.sub(r"[_-]+", " ", Path(filename).stem)
    stem = re.sub(r"\s+", " ", stem).strip()
    stem = re.sub(r"^\d+\s*", "", stem)
    return f"{category} {stem or 'Producto'} {code}".strip()


def extract_image_products(image, source_path, category, source_label):
    image = image.convert("RGB")
    boxes, scale = color_tag_boxes(image)
    if not boxes:
        return [], []
    code_scale = min(1800 / max(image.size), 1)
    code_image = image if code_scale == 1 else image.resize(
        (round(image.width * code_scale), round(image.height * code_scale))
    )
    codes = product_codes(ocr_words(image_bytes(code_image)))
    if code_scale != 1:
        for code in codes:
            code["left"] = round(code["left"] / code_scale)
            code["top"] = round(code["top"] / code_scale)
    products = []
    warnings = []
    for box in boxes:
        price, confidence, ocr = extract_price(image, box, scale)
        if price is None:
            continue
        code = nearest_code(codes, box, scale)
        code_value = code["code"] if code else ""
        digest = hashlib.sha1(f"{source_path}:{code_value}:{box}".encode("utf-8")).hexdigest()[:16]
        year_match = re.search(r"\b20\d{2}\b", source_label)
        year = int(year_match.group(0)) if year_match else 0
        products.append({
            "id": f"tg-{digest}",
            "code": code_value,
            "name": product_name(category, source_label, code_value) if code else product_name(category, source_label, "Revisar"),
            "category": category,
            "distributorPrice": price,
            "salePrice": round(price * 1.30 + 1e-9, 2),
            "sourcePath": source_path,
            "sourceYear": year,
            "ocrConfidence": round(min(confidence, code["confidence"] / 100) if code else 0, 2),
            "reviewRequired": confidence < 0.9 or not code or code["confidence"] < 75 or not code["marked"],
            "ocrText": " | ".join(ocr),
        })
    return products, warnings


def extract_image_file(path):
    source_path = path.relative_to(SOURCE_ROOT.parent).as_posix()
    category = path.parent.relative_to(SOURCE_ROOT).as_posix()
    try:
        with Image.open(path) as image:
            products, warnings = extract_image_products(image, source_path, category, path.name)
        return products, warnings
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        return [], [{"sourcePath": source_path, "reason": str(error)}]


def extract_pdf_pages(path):
    info = subprocess.run(
        ["pdfinfo", str(path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        timeout=30,
        check=False,
    )
    match = re.search(r"^Pages:\s*(\d+)\s*$", info.stdout, re.MULTILINE)
    if info.returncode or not match:
        raise RuntimeError("No se pudo determinar el número de páginas del PDF.")
    for page in range(1, int(match.group(1)) + 1):
        with tempfile.TemporaryDirectory(prefix="alma-product-page-") as temporary_directory:
            output_prefix = Path(temporary_directory) / "page"
            rendered = subprocess.run(
                ["pdftoppm", "-f", str(page), "-l", str(page), "-scale-to", "1800", "-singlefile", "-png", str(path), str(output_prefix)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=60,
                check=False,
            )
            image_path = output_prefix.with_suffix(".png")
            if rendered.returncode or not image_path.is_file():
                raise RuntimeError(f"No se pudo renderizar la página {page} del PDF.")
            yield page, Image.open(image_path).convert("RGB")


def main():
    if not SOURCE_ROOT.is_dir():
        raise SystemExit(f"No se encuentra la carpeta: {SOURCE_ROOT}")
    if not shutil_which("tesseract"):
        raise SystemExit("Falta Tesseract OCR. Instala tesseract-ocr y el idioma inglés/español.")

    products = []
    warnings = []
    images = sorted(path for path in SOURCE_ROOT.rglob("*") if path.is_file() and path.suffix.casefold() in IMAGE_EXTENSIONS)
    review_count = 0
    with ThreadPoolExecutor(max_workers=3) as executor:
        for index, (extracted, issues) in enumerate(executor.map(extract_image_file, images), 1):
            products.extend(extracted)
            warnings.extend(issues)
            review_count += sum(item["reviewRequired"] for item in extracted)
            if index % 25 == 0:
                print(f"OCR {index}/{len(images)}; candidatos {len(products)}; requiere revisión {review_count}", flush=True)

    pdfs = sorted(path for path in SOURCE_ROOT.rglob("*.pdf") if path.is_file())
    scanned_pages = 0
    for pdf in pdfs:
        category = pdf.parent.relative_to(SOURCE_ROOT).as_posix()
        try:
            for page, image in extract_pdf_pages(pdf):
                scanned_pages += 1
                source_path = f"{pdf.relative_to(SOURCE_ROOT.parent).as_posix()}#p{page}"
                extracted, issues = extract_image_products(image, source_path, category, pdf.name)
                products.extend(extracted)
                warnings.extend(issues)
        except (OSError, RuntimeError, subprocess.SubprocessError) as error:
            warnings.append({"sourcePath": pdf.relative_to(SOURCE_ROOT.parent).as_posix(), "reason": str(error)})

    unique = {}
    conflicts_by_code = {}
    for product in products:
        key = product["code"] or product["id"]
        existing = unique.get(key)
        if not existing:
            unique[key] = product
            continue
        if existing["distributorPrice"] != product["distributorPrice"]:
            conflict = conflicts_by_code.setdefault(key, {"prices": set(), "sources": set()})
            conflict["prices"].update((existing["distributorPrice"], product["distributorPrice"]))
            conflict["sources"].update((existing["sourcePath"], product["sourcePath"]))
        if (product["sourceYear"], product["ocrConfidence"], product["sourcePath"]) > (
            existing["sourceYear"], existing["ocrConfidence"], existing["sourcePath"]
        ):
            unique[key] = product

    result = {
        "generatedAt": datetime.now().astimezone().isoformat(timespec="seconds"),
        "markupRate": 0.30,
        "priceBasis": "before VAT",
        "sourceRoot": SOURCE_ROOT.name,
        "scannedImages": len(images),
        "scannedPdfPages": scanned_pages,
        "products": sorted(unique.values(), key=lambda product: (product["category"].casefold(), product["name"].casefold())),
        "duplicatePriceConflicts": [
            {"code": code, "prices": sorted(conflict["prices"]), "sources": sorted(conflict["sources"])}
            for code, conflict in sorted(conflicts_by_code.items())
        ],
        "warnings": warnings,
    }
    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT_PATH.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Saved {len(result['products'])} unique products to {OUTPUT_PATH}")
    print(f"Price conflicts: {len(conflicts_by_code)}; warnings: {len(warnings)}")


def shutil_which(command):
    import shutil
    return shutil.which(command)


if __name__ == "__main__":
    main()
