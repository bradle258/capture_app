import json
import sys
from datetime import datetime
from pathlib import Path

import cv2

DET_MODEL = "face_detection_yunet_2023mar.onnx"
REC_MODEL = "face_recognition_sface_2021dec.onnx"
ENROLL_FILE = Path("enrolled_faces.json")


def get_embedding(path: str) -> list[float]:
    img = cv2.imread(path)
    if img is None:
        raise SystemExit(f"Could not open {path}")
    h, w = img.shape[:2]
    detector = cv2.FaceDetectorYN.create(DET_MODEL, "", (w, h), 0.7, 0.3, 5000)
    _, faces = detector.detect(img)
    if faces is None or len(faces) == 0:
        raise SystemExit(f"No face found in {path}")
    if len(faces) > 1:
        raise SystemExit(f"{path} has {len(faces)} faces. Use a photo with only your face.")
    recognizer = cv2.FaceRecognizerSF.create(REC_MODEL, "")
    aligned = recognizer.alignCrop(img, faces[0])
    return recognizer.feature(aligned).flatten().tolist()  # 128 numbers


def load_enrolled() -> list[dict]:
    if ENROLL_FILE.exists():
        return json.loads(ENROLL_FILE.read_text(encoding="utf-8"))
    return []


def save_enrolled(records: list[dict]) -> None:
    ENROLL_FILE.write_text(json.dumps(records, indent=2), encoding="utf-8")


def enroll(name: str, photos: list[str]) -> None:
    answer = input(f"Confirm: this is {name}'s own face and you agree to store it (yes/no): ")
    if answer.strip().lower() != "yes":
        raise SystemExit("Not enrolled. Consent is required.")
    embeddings = [get_embedding(p) for p in photos]
    records = [r for r in load_enrolled() if r["name"] != name]  # replace old entry
    records.append({
        "name": name,
        "embeddings": embeddings,
        "enrolled_at": datetime.now().isoformat(timespec="seconds"),
    })
    save_enrolled(records)
    print(f"Enrolled {name} with {len(embeddings)} photo(s) in {ENROLL_FILE}")


def delete(name: str) -> None:
    records = load_enrolled()
    kept = [r for r in records if r["name"] != name]
    save_enrolled(kept)
    print(f"Deleted {len(records) - len(kept)} record(s) for {name}")


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "--delete":
        delete(sys.argv[2])
    elif len(sys.argv) >= 3:
        enroll(sys.argv[1], sys.argv[2:])
    else:
        print('Usage: python enroll_me.py "Your Name" photo1.jpg [photo2.jpg ...]')
        print('       python enroll_me.py --delete "Your Name"')