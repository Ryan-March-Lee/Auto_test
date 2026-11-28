"""In-memory readings for the shared configuration projection."""

import math


class TextField:
    def __init__(self, text=""):
        self.setText(text)

    def text(self):
        return self._text

    def setText(self, text):
        self._text = text


class NumberField(TextField):
    def __init__(self, minimum, maximum, decimals=2):
        self.minimum = minimum
        self.maximum = maximum
        self.decimals = decimals
        self.setValue(minimum)

    def number(self):
        try:
            number = float(self.text())
        except ValueError:
            return None
        if self.minimum <= number <= self.maximum:
            return number
        return None

    def setText(self, text):
        super().setText(text)
        number = self.number()
        if number is not None:
            self._value = number

    def setValue(self, value):
        value = float(value)
        if not math.isfinite(value):
            value = self.minimum
        self._value = round(min(self.maximum, max(self.minimum, value)), self.decimals)
        text = f"{self._value:.{self.decimals}f}"
        super().setText(text.rstrip("0").rstrip(".") if "." in text else text)

    def value(self):
        return self._value


class Selection:
    def __init__(self, choices):
        self.choices = choices
        self.index = 0

    def findText(self, value):
        return self.choices.index(value) if value in self.choices else -1

    def setCurrentText(self, value):
        if value in self.choices:
            self.index = self.choices.index(value)

    def currentText(self):
        return self.choices[self.index]


class CheckField:
    def __init__(self):
        self.setChecked(False)

    def setChecked(self, checked):
        self._checked = bool(checked)

    def isChecked(self):
        return self._checked
