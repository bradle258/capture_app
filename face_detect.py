import sys
import cv2

MODEL = "face_detection_yunet_2023mar.onnx"


def detect_faces(path: str, score_threshold: float = 0.7):
    img = cv2.imread(path)
    if img is None:
        raise SystemExit(f"Could not open {path}")
    h, w = img.shape[:2]
    detector = cv2.FaceDetectorYN.create(MODEL, "", (w, h), score_threshold, 0.3, 5000)
    _, faces = detector.detect(img)
    return img, ([] if faces is None else faces)


if __name__ == "__main__":
    path = sys.argv[1] if len(sys.argv) > 1 else "photo.jpg"
    img, faces = detect_faces(path)

    print(f"found {len(faces)} faces")
    for row in faces:
        x, y, fw, fh = (int(v) for v in row[:4])
        score = float(row[-1])
        print(f"box: x={x} y={y} w={fw} h={fh} score={score:.2f}")
        cv2.rectangle(img, (x, y), (x + fw, y + fh), (0, 255, 0), 2)

    cv2.imwrite("annotated_yunet.jpg", img)
    print("saved annotated_yunet.jpg")