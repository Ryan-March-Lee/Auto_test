"""Isolated worker for pg05_evidence: import the selected tree, not the tool checkout."""

from hashlib import sha256
from importlib import import_module
import json
from pathlib import Path
import sys


def resolve(reference):
    module, name = reference.split(":")
    return getattr(import_module(module), name)


def check(rule):
    match rule:
        case {"same": [source, target]}:
            return source != target and resolve(source) is resolve(target)
        case {"absent": reference}:
            module, name = reference.split(":")
            return name.isidentifier() and not hasattr(import_module(module), name)
        case {"import": module, "forbid": [_, *_] as forbidden}:
            import_module(module)
            return not any(name == item or name.startswith(item + ".")
                           for item in forbidden for name in sys.modules)
        case _:
            raise ValueError(f"invalid assertion: {rule}")


def render(case, side):
    from PySide6.QtCore import QRectF, Qt
    from PySide6.QtGui import QImage, QPainter

    draw = resolve(case[side])
    dpr = case["dpr"]
    if type(dpr) is not int or dpr < 1:
        raise ValueError("positive integer DPR required")
    args = case.get("args", [])
    kwargs = case.get("kwargs", {})
    if case["kind"] == "wiring":
        from presentation.qt.connection_diagram_model import dialog_size

        figure, image, reason = draw(*args, **kwargs)
        if reason or image is None:
            raise ValueError(f"render failed: {reason}")
        geometry = [dialog_size(figure), dialog_size(figure, round_to_nearest=True)]
    elif case["kind"] == "paint":
        width, height = case["size"]
        geometry = case["size"]
        image = QImage(width * dpr, height * dpr, QImage.Format.Format_RGBA8888)
        image.setDevicePixelRatio(dpr)
        image.fill(Qt.GlobalColor.transparent)
        painter = QPainter(image)
        try:
            draw(painter, QRectF(0, 0, width, height), *args, **kwargs)
        finally:
            painter.end()
    elif case["kind"] == "image":
        image = draw(*args, **kwargs)
        geometry = [image.width(), image.height()]
    else:
        raise ValueError(f"unknown render case: {case}")
    if image.isNull() or image.devicePixelRatio() != dpr:
        raise ValueError("empty image or unexpected DPR")
    pixels = image.convertToFormat(QImage.Format.Format_RGBA8888)
    return dict(width=image.width(), height=image.height(), dpr=dpr, geometry=geometry,
                sha256=sha256(pixels.constBits()).hexdigest())


def main():
    sys.path.insert(0, str(Path.cwd()))
    task = json.load(sys.stdin.buffer)
    if "assertion" in task:
        rule = task["assertion"]
        if not check(rule):
            raise ValueError(f"countercheck failed: {rule}")
        return {}
    from PySide6.QtGui import QGuiApplication

    app = QGuiApplication([])
    return {case["name"]: render(case, task["side"]) for case in task["cases"]}


if __name__ == "__main__":
    print(json.dumps(main()))
