"""
Prints a TSPL script as a graphic: draws its TEXT / BARCODE / BAR / BOX lines
into one picture and sends that in their place.

The picture goes out at the same coordinates, under the script's own SIZE,
DIRECTION and REFERENCE lines, so it lands where the script puts things.
Anything not understood here is passed to the printer unchanged.
"""
import re

from PIL import Image, ImageDraw

from modules.ImagePrinter import ImagePrinter

# Character cell (width, height) in dots of the printer's built-in fonts
FONT_CELLS = {
    "1": (8, 12), "2": (12, 20), "3": (16, 24), "4": (24, 32), "5": (32, 48),
    "6": (14, 19), "7": (21, 27), "8": (14, 25),
}
SCALABLE_FONTS = ("0", "ROMAN.TTF")  # their multipliers are sizes in points
QUIET_DOTS = 10  # blank space kept each side when a barcode has to be narrowed
MAX_DOTS = 2400


class Unsupported(Exception):
    """The line can't be drawn here; leave it to the printer."""


def _split(text, separator):
    """Split on a separator, ignoring any inside quotes or brackets."""
    parts, current, quoted, depth = [], "", False, 0
    for char in text:
        if char == '"':
            quoted = not quoted
        elif not quoted:
            depth += (char == "(") - (char == ")")
            if char == separator and depth == 0:
                parts.append(current.strip())
                current = ""
                continue
        current += char
    return parts + [current.strip()]


def _evaluate(expression, variables):
    """Value of a string expression: "text", A$, MID$(...), and + between them."""
    result = ""
    for part in _split(expression, "+"):
        function = re.fullmatch(r"(MID|LEFT|RIGHT)\$\s*\((.*)\)", part, re.I | re.S)
        if len(part) >= 2 and part[0] == part[-1] == '"':
            result += part[1:-1].replace('\\["]', '"')
        elif part.upper() in variables:
            result += variables[part.upper()]
        elif function:
            args = _split(function[2], ",")
            text = _evaluate(args[0], variables)
            numbers = [_number(a) for a in args[1:]]
            name = function[1].upper()
            if name == "MID" and len(numbers) == 2:
                start = max(numbers[0] - 1, 0)
                result += text[start:start + numbers[1]]
            elif name == "LEFT" and len(numbers) == 1:
                result += text[:numbers[0]]
            elif name == "RIGHT" and len(numbers) == 1:
                result += text[-numbers[0]:] if numbers[0] else ""
            else:
                raise Unsupported(part)
        else:
            raise Unsupported(part)
    return result


def _number(text):
    try:
        return int(float(text))
    except ValueError:
        raise Unsupported(text)


def _size_in_dots(args, dpi):
    dots = []
    for arg in args[:2]:
        match = re.fullmatch(r"([\d.]+)\s*(mm|dot)?", arg, re.I)
        if not match:
            return None
        unit = (match[2] or "inch").lower()
        dots.append(round(float(match[1]) * {"mm": dpi / 25.4, "dot": 1, "inch": dpi}[unit]))
    return dots if len(dots) == 2 else None


def _place(image, x, y, rotation, align):
    """Turn an image clockwise about (x, y) as TSPL does; returns it with its corner."""
    w, h = image.size
    shift = {2: w // 2, 3: w}.get(align, 0)
    if rotation == 0:
        return image, x - shift, y
    if rotation == 90:
        return image.transpose(Image.ROTATE_270), x - h, y - shift
    if rotation == 180:
        return image.transpose(Image.ROTATE_180), x - w + shift, y - h
    if rotation == 270:
        return image.transpose(Image.ROTATE_90), x, y - w + shift
    raise Unsupported(rotation)


class TsplRenderer:
    def __init__(self, dpi=203):
        self.dpi = dpi
        self.printer = ImagePrinter(dpi)

    def render(self, script):
        """Returns the bytes to print for a script whose placeholders are filled in."""
        variables, shapes, output = {}, [], []
        size, bitmap_at = None, None

        for line in script.splitlines():
            line = line.strip()
            if not line:
                continue
            assignment = re.fullmatch(r"([A-Z]\w*\$)\s*=\s*(.+)", line, re.I)
            if assignment:
                try:
                    variables[assignment[1].upper()] = _evaluate(assignment[2], variables)
                except Unsupported:
                    variables.pop(assignment[1].upper(), None)
                output.append(line)
                continue

            command, _, rest = line.partition(" ")
            command, args = command.upper(), _split(rest, ",")
            if command == "SIZE":
                size = _size_in_dots(args, self.dpi) or size
            draw = {"TEXT": self._text, "BARCODE": self._barcode,
                    "BAR": self._bar, "BOX": self._box}.get(command)
            if draw:
                try:
                    new_shapes = draw(args, variables, size)
                except (Unsupported, IndexError):
                    new_shapes = None
                if new_shapes is not None:
                    if bitmap_at is None:
                        bitmap_at = len(output)
                    shapes += new_shapes
                    continue
            output.append(line)

        lines = [line.encode("utf-8") for line in output]
        picture = self._picture(shapes, size)
        if picture:
            lines.insert(bitmap_at, self.printer.to_tpsl_bitmap(*picture))
        return b"\r\n".join(lines) + b"\r\n"

    def _picture(self, shapes, size):
        if not shapes:
            return None
        # Start on a whole byte: some printers round a bitmap's x to one
        left = max(0, min(x for _, x, _ in shapes)) // 8 * 8
        top = max(0, min(y for _, _, y in shapes))
        right = min(max(x + s.width for s, x, _ in shapes), MAX_DOTS)
        bottom = min(max(y + s.height for s, _, y in shapes), size[1] if size else MAX_DOTS)
        if right <= left or bottom <= top:
            return None
        image = Image.new("1", (right - left, bottom - top), 1)
        for shape, x, y in shapes:
            # Paste only the black dots so overlapping items don't erase each other
            mask = shape.convert("L").point(lambda v: 255 if v < 128 else 0).convert("1")
            image.paste(0, (x - left, y - top), mask)
        return image, left, top

    def _text(self, args, variables, size):
        x, y, rotation, x_mul, y_mul = (_number(args[i]) for i in (0, 1, 3, 4, 5))
        align = _number(args[6]) if len(args) > 7 else 0
        content = _evaluate(args[-1], variables)
        if not content.strip():
            return []
        font = args[2].strip('"').upper()
        if font in FONT_CELLS:
            height, stretch = FONT_CELLS[font][1] * y_mul, x_mul / y_mul if y_mul else 1
        elif font in SCALABLE_FONTS:
            # A script written for a fixed font may leave these at 1 point, which is unreadable
            height, stretch = round(max(y_mul, 6) * self.dpi / 72), 1
        else:
            raise Unsupported(font)
        if height <= 0:
            raise Unsupported(height)
        return [_place(self._text_image(content, height, stretch), x, y, rotation, align)]

    def _text_image(self, content, height, stretch=1):
        font = self.printer.load_font(height, bold=height >= 20)
        # Measured in 1-bit mode: letters are spaced wider there than getlength says
        measure = ImageDraw.Draw(Image.new("1", (1, 1)))
        width = max(1, int(measure.textbbox((0, 0), content, font=font, anchor="ls")[2]) + 1)
        image = Image.new("1", (width, height + height // 4), 1)
        ImageDraw.Draw(image).text((0, round(height * 0.85)), content, fill=0, font=font, anchor="ls")
        if stretch != 1:
            image = image.resize((max(1, round(width * stretch)), image.height))
        return image

    def _barcode(self, args, variables, size):
        x, y, height, human, rotation, narrow = (_number(args[i]) for i in (0, 1, 3, 4, 5, 6))
        align = _number(args[8]) if len(args) > 9 else 0
        if args[2].strip('"').upper() not in ("128", "128M"):
            raise Unsupported(args[2])
        content = _evaluate(args[-1], variables)
        if not content:
            return []
        try:
            modules = len(self.printer.code128_modules(content))
        except Exception:
            raise Unsupported(content)
        # A barcode wider than the label can never scan, so narrow it to fit
        if size:
            room = size[1] if rotation in (90, 270) else size[0]
            narrow = min(narrow, (room - 2 * QUIET_DOTS) // modules)
        narrow = max(1, narrow)
        image = self.printer.draw_code128(content, modules * narrow, height)
        if human:
            label = self._text_image(content, 20)
            left = {2: (image.width - label.width) // 2, 3: image.width - label.width}.get(human, 0)
            with_text = Image.new("1", (image.width, height + 4 + label.height), 1)
            with_text.paste(image, (0, 0))
            with_text.paste(label, (left, height + 4))
            image = with_text
        return [_place(image, x, y, rotation, align)]

    def _bar(self, args, variables, size):
        x, y, width, height = (_number(args[i]) for i in range(4))
        if not (0 < width <= MAX_DOTS and 0 < height <= MAX_DOTS):
            raise Unsupported(args)
        return [(Image.new("1", (width, height), 0), x, y)]

    def _box(self, args, variables, size):
        if len(args) != 5:  # rounded corners
            raise Unsupported(args)
        x1, y1, x2, y2, line = (_number(a) for a in args)
        if not (0 < x2 - x1 <= MAX_DOTS and 0 < y2 - y1 <= MAX_DOTS and line > 0):
            raise Unsupported(args)
        image = Image.new("1", (x2 - x1, y2 - y1), 1)
        ImageDraw.Draw(image).rectangle((0, 0, x2 - x1 - 1, y2 - y1 - 1), outline=0, width=line)
        return [(image, x1, y1)]
