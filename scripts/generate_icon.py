"""Regenerate the app icon artwork and its Windows icon frames with PySide6."""

from pathlib import Path
from struct import pack

from PySide6.QtCore import QBuffer, QIODevice, QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QImage, QLinearGradient, QPainter, QPainterPath, QPolygonF, QRadialGradient


SIZES = (16, 24, 32, 48, 64, 128, 256)
ORANGE = QColor("#FA9C1E")
WHITE = QColor("#FFFFFF")


def circle(radius: int) -> QRectF:
    return QRectF(128 - radius, 128 - radius, 2 * radius, 2 * radius)


def ring_segment(start: float, span: float, inner_radius: int) -> QPainterPath:
    outer = circle(102)
    inner = circle(inner_radius)
    path = QPainterPath()
    path.arcMoveTo(outer, start)
    path.arcTo(outer, start, span)
    path.arcTo(inner, start + span, -span)
    path.closeSubpath()
    return path


def render(size: int) -> QImage:
    # Supersample each frame independently so the small-size geometry stays clean.
    pixels = size * 6
    image = QImage(pixels, pixels, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    with QPainter(image) as painter:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.scale(pixels / 256, pixels / 256)
        painter.setPen(Qt.PenStyle.NoPen)

        rim = QLinearGradient(45, 8, 208, 248)
        rim.setColorAt(0.0, QColor("#778497"))
        rim.setColorAt(0.5, QColor("#404B5D"))
        rim.setColorAt(1.0, QColor("#27303D"))
        painter.setBrush(rim)
        painter.drawEllipse(circle(124))

        steel = QRadialGradient(QPointF(117, 103), 149)
        steel.setColorAt(0.0, QColor("#303B4D"))
        steel.setColorAt(0.62, QColor("#141923"))
        steel.setColorAt(1.0, QColor("#0C1018"))
        painter.setBrush(steel)
        painter.drawEllipse(circle(119))

        inner_radius = 80 if size <= 32 else 83
        painter.fillPath(ring_segment(44, 92, inner_radius), ORANGE)
        painter.fillPath(ring_segment(196, 59, inner_radius), WHITE)
        painter.fillPath(ring_segment(285, 59, inner_radius), WHITE)

        # The opposed wings form a pair of angular switch arrows.
        wing = ((68, 127), (118, 84), (154, 84), (187, 115),
                (152, 115), (142, 106), (127, 106), (102, 127))
        painter.setBrush(WHITE)
        painter.drawPolygon(QPolygonF([QPointF(x, y) for x, y in wing]))
        painter.setBrush(ORANGE)
        painter.drawPolygon(QPolygonF([QPointF(256 - x, 256 - y) for x, y in wing]))

    return image.scaled(size, size, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)


def encode_png(image: QImage) -> bytes:
    buffer = QBuffer()
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    if not image.save(buffer, "PNG"):
        raise RuntimeError("Could not encode icon frame as PNG")
    return bytes(buffer.data())


def main() -> None:
    assets = Path(__file__).resolve().parents[1] / "src" / "bnet_switcher" / "assets"
    assets.mkdir(parents=True, exist_ok=True)
    frames = {size: encode_png(render(size)) for size in SIZES}
    (assets / "app_icon.png").write_bytes(frames[256])

    # An ICO directory uses a zero dimension to represent 256 pixels.
    directory = bytearray(pack("<HHH", 0, 1, len(frames)))
    offset = len(directory) + 16 * len(frames)
    for size, frame in frames.items():
        directory.extend(pack("<BBBBHHII", size % 256, size % 256, 0, 0, 1, 32, len(frame), offset))
        offset += len(frame)
    (assets / "app_icon.ico").write_bytes(directory + b"".join(frames.values()))


if __name__ == "__main__":
    main()
