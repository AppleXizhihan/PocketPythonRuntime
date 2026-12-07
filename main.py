# ESP32-S3 Pocket Python IDE
# MicroPython firmware + ST7735S + CardKB v1.1 + K1..K4 buttons
# Copy this file and st7735.py to the MicroPython device root as main.py/st7735.py.

from machine import Pin, SPI, I2C
import machine
import time
import sys
import os
import gc
from st7735 import ST7735

# =============================================================================
# 1. GPIO configuration (ESP32-S3 Dev Module; change wiring and pins together)
# =============================================================================
TFT_SCLK = 12
TFT_MOSI = 11
TFT_CS = 10
TFT_DC = 9
TFT_RST = 8
TFT_BLK = None  # BLK is wired directly to 3V3; no GPIO used

K1_PIN = 15      # visible page start
K2_PIN = 16      # visible page end
K3_PIN = 17      # toggle selection mode / menu confirm
K4_PIN = 18      # save current code and run

I2C_SDA = 2      # CardKB yellow wire (updated per confirmed wiring)
I2C_SCL = 7      # CardKB white wire
CARDKB_ADDR = 0x5F


# =============================================================================
# 2. Display/editor settings
# =============================================================================
WIDTH = 160
HEIGHT = 128  # 128x160 panel in landscape becomes 160x128
CELL_W = 8
CELL_H = 16
COLS = WIDTH // CELL_W
CONTENT_Y = 16
FOOTER_Y1 = 112
SCREEN_ROWS = 6
MAX_CODE_CHARS = 2800
MAX_OUTPUT_CHARS = 2200
CODE_PATH = '/code.py'

BUTTON_DEBOUNCE_MS = 140

BLACK = 0x0000
WHITE = 0xFFFF
DARK = 0x4208
CYAN = 0x07FF
GREEN = 0x07E0
YELLOW = 0xFFE0
MAGENTA = 0xF81F
GREY = 0x8410
ORANGE = 0xFD20
BLUE = 0x001F
RED = 0xF800

KEYWORDS = set((
    'and as assert async await break class continue def del elif else except '
    'finally for from global if import in is lambda nonlocal not or pass raise '
    'return try while with yield match case'
).split())
BUILTINS = set((
    'abs all any bool bytearray bytes callable chr classmethod compile complex '
    'dict dir divmod enumerate eval exec filter float getattr hasattr hash help '
    'hex id int isinstance issubclass iter len list map max min next object oct '
    'ord pow print range repr reversed round set setattr slice sorted staticmethod '
    'str sum super tuple type zip input open __import__'
).split())
CONSTANTS = set(('True False None Ellipsis NotImplemented').split())

# =============================================================================
# 3. Hardware initialization
# =============================================================================
spi = SPI(1, baudrate=20000000, polarity=0, phase=0,
          sck=Pin(TFT_SCLK), mosi=Pin(TFT_MOSI))
tft = ST7735(spi, Pin(TFT_CS, Pin.OUT, value=1),
             Pin(TFT_DC, Pin.OUT, value=1),
             Pin(TFT_RST, Pin.OUT, value=1),
             None,
             width=WIDTH, height=HEIGHT, xstart=0, ystart=0,
             invert=False, madctl=0x68)

# CardKB is I2C address 0x5F. ESP32-S3 GPIO is NOT 5-V tolerant.
# Use 3.3-V pull-ups on SDA/SCL. Never let the bus idle at 5 V.
try:
    i2c = I2C(0, scl=Pin(I2C_SCL), sda=Pin(I2C_SDA), freq=100000)
except Exception:
    i2c = I2C(0, scl=Pin(I2C_SCL), sda=Pin(I2C_SDA), freq=50000)

buttons = [Pin(K1_PIN, Pin.IN, Pin.PULL_UP),
           Pin(K2_PIN, Pin.IN, Pin.PULL_UP),
           Pin(K3_PIN, Pin.IN, Pin.PULL_UP),
           Pin(K4_PIN, Pin.IN, Pin.PULL_UP)]
button_prev = [1, 1, 1, 1]
last_button_ms = 0
BUTTON_DEBOUNCE_MS = 140

# =============================================================================
# 4. Application state
# =============================================================================
source = ''
clipboard = ''
undo_stack = []
redo_stack = []
cursor = 0
anchor = 0
selecting = False
editor_top = 0

# editor / output / menu / confirm_clear / confirm_load / result
screen = 'editor'
output_text = ''
last_output_text = ''
output_scroll = 0
output_title = 'LAST OUTPUT'
running = False
input_waiting = False
result_title = 'PROGRAM FINISHED'

MENU_ITEMS = ('Run code', 'Save code', 'Load code',
              'View last output', 'Clear editor', 'Close menu')
menu_index = 0
menu_origin = 'editor'


def _ticks_diff(a, b):
    return time.ticks_diff(a, b)


def draw_header(title):
    tft.fill(BLACK)
    tft.text(str(title)[:COLS], 0, 0, CYAN)
    tft.hline(0, 15, WIDTH, DARK)


def draw_footer(line1, line2=''):
    # Native 8x16 font leaves room for one compact status row at the bottom.
    tft.hline(0, 111, WIDTH, DARK)
    first = str(line1).strip()
    second = str(line2).strip()
    if first and second:
        message = first + ' ' + second
    else:
        message = first or second
    tft.text(message[:COLS], 0, FOOTER_Y1, YELLOW)


def append_output(value, redraw=True):
    global output_text, output_scroll
    if value is None:
        return
    output_text += str(value)
    if len(output_text) > MAX_OUTPUT_CHARS:
        output_text = output_text[-MAX_OUTPUT_CHARS:]
    output_scroll = 0
    if redraw and screen == 'output':
        draw_output()


def read_cardkb():
    try:
        data = i2c.readfrom(CARDKB_ADDR, 1)
        if data:
            key = data[0]
            return key if key not in (0, 255) else 0
    except Exception:
        return 0
    return 0


def has_selection():
    return cursor != anchor


def selection_range():
    return (cursor, anchor) if cursor < anchor else (anchor, cursor)


def visual_rows(text):
    """Map hard newlines and 20-column soft-wrapped rows to source offsets."""
    rows = []
    n = len(text)
    pos = 0
    while pos < n:
        start = pos
        while pos < n and text[pos] not in '\r\n' and pos - start < COLS:
            pos += 1
        end = pos
        rows.append((start, end))
        if pos < n and text[pos] in '\r\n':
            if text[pos] == '\r' and pos + 1 < n and text[pos + 1] == '\n':
                pos += 1
            pos += 1
            if pos == n:
                rows.append((pos, pos))
                break
        elif pos >= n:
            if end - start == COLS:
                rows.append((n, n))
            break
    if not rows:
        rows.append((0, 0))
    return rows


def row_for_offset(pos, rows):
    for idx, row in enumerate(rows):
        start, end = row
        if start <= pos <= end:
            if pos == end and idx + 1 < len(rows) and rows[idx + 1][0] == pos:
                continue
            return idx
    return len(rows) - 1


def _is_ascii_alpha(ch):
    """ASCII letter test using ord(), for broad MicroPython compatibility."""
    if not ch:
        return False
    code = ord(ch)
    return (65 <= code <= 90) or (97 <= code <= 122)


def _is_ascii_digit(ch):
    if not ch:
        return False
    code = ord(ch)
    return 48 <= code <= 57


def _is_ascii_alnum(ch):
    return _is_ascii_alpha(ch) or _is_ascii_digit(ch)


def highlight_source():
    """Color the complete source in one pass so lexical state crosses lines."""
    colors = [WHITE] * len(source)
    i = 0
    n = len(source)
    quote = ''
    triple = False
    continued = False
    while i < n:
        ch = source[i]
        if quote:
            colors[i] = MAGENTA
            if ch == '\\':
                if i + 1 < n:
                    colors[i + 1] = MAGENTA
                    i += 2
                    continue
                i += 1
                continue
            if triple:
                if source[i:i + 3] == quote * 3:
                    for k in range(i, min(i + 3, n)):
                        colors[k] = MAGENTA
                    i += 3
                    quote = ''
                    triple = False
                    continue
            elif ch == quote:
                quote = ''
            elif ch == '\n' and not continued:
                quote = ''
            if ch == '\n':
                continued = False
            i += 1
            continue

        if ch == '#':
            while i < n and source[i] != '\n':
                colors[i] = GREY
                i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            triple = source[i:i + 3] == ch * 3
            qlen = 3 if triple else 1
            for k in range(i, min(i + qlen, n)):
                colors[k] = MAGENTA
            i += qlen
            continue
        if _is_ascii_digit(ch):
            j = i + 1
            while j < n and (_is_ascii_alnum(source[j]) or source[j] in '._'):
                j += 1
            for k in range(i, j):
                colors[k] = YELLOW
            i = j
            continue
        if _is_ascii_alpha(ch) or ch == '_':
            j = i + 1
            while j < n and (_is_ascii_alnum(source[j]) or source[j] == '_'):
                j += 1
            word = source[i:j]
            if word in KEYWORDS:
                color = CYAN
            elif word in BUILTINS:
                color = GREEN
            elif word in CONSTANTS:
                color = YELLOW
            else:
                color = WHITE
            for k in range(i, j):
                colors[k] = color
            i = j
            continue
        if ch in '+-*/%=<>!~&|^:@':
            colors[i] = ORANGE
        i += 1
    return colors


def ensure_caret_visible():
    global editor_top
    rows = visual_rows(source)
    current_row = row_for_offset(cursor, rows)
    if current_row < editor_top:
        editor_top = current_row
    elif current_row >= editor_top + SCREEN_ROWS:
        editor_top = current_row - SCREEN_ROWS + 1
    editor_top = max(0, min(editor_top, max(0, len(rows) - SCREEN_ROWS)))
    return rows


def draw_editor():
    rows = ensure_caret_visible()
    caret_row = row_for_offset(cursor, rows)
    caret_col = cursor - rows[caret_row][0]
    title = 'EDIT L%03d C%02d' % (caret_row + 1, caret_col + 1)
    draw_header(title)
    lo, hi = selection_range()
    source_colors = highlight_source()
    for screen_row in range(SCREEN_ROWS):
        row_index = editor_top + screen_row
        if row_index >= len(rows):
            break
        start, end = rows[row_index]
        line = source[start:end]
        y = CONTENT_Y + screen_row * CELL_H
        for col, ch in enumerate(line):
            pos = start + col
            selected = has_selection() and lo <= pos < hi
            bg = BLUE if selected else BLACK
            fg = WHITE if selected else source_colors[pos]
            x = col * CELL_W
            tft.fill_rect(x, y, CELL_W, CELL_H, bg)
            tft.text(ch if 32 <= ord(ch) <= 126 else '?', x, y, fg)
        if row_index == caret_row and caret_col < COLS:
            x = caret_col * CELL_W
            tft.vline(x, y, CELL_H - 1, WHITE)
            tft.pixel(x, y, YELLOW)
    mode = 'SEL' if selecting else 'MARK' if has_selection() else 'EDIT'
    tft.text(mode, 136, 0, YELLOW)
    draw_footer('MOVE K3:SEL K1/2:PG', '')
    tft.show()


def output_rows():
    return visual_rows(output_text)


def draw_output(title=None, footer1=None, footer2=None):
    global output_scroll
    rows = output_rows()
    max_scroll = max(0, len(rows) - SCREEN_ROWS)
    output_scroll = max(0, min(output_scroll, max_scroll))
    end_row = len(rows) - output_scroll
    start_row = max(0, end_row - SCREEN_ROWS)
    if title is None:
        if running:
            title = 'RUNNING...'
        else:
            title = output_title
    draw_header(title)
    # Determine color for every visual row, retaining traceback state across
    # stack frames and wrapped lines. Blank lines / the continue prompt end a block.
    row_colors = []
    in_error = False
    for row_start, row_end in rows:
        line = output_text[row_start:row_end]
        stripped = line.strip()
        if ('Traceback (most recent call last)' in line or
                line.lstrip().startswith('File "') or
                'SyntaxError' in line or 'IndentationError' in line or
                'Exception:' in line or 'Error:' in line):
            in_error = True
        if in_error:
            row_colors.append(RED)
        elif line.startswith('>>>') or line.startswith('INPUT:'):
            row_colors.append(YELLOW)
        else:
            row_colors.append(WHITE)
        if not stripped or stripped.startswith('Press any key'):
            in_error = False
    for screen_row, row_index in enumerate(range(start_row, end_row)):
        start, end = rows[row_index]
        line = output_text[start:end]
        color = row_colors[row_index]
        y = CONTENT_Y + screen_row * CELL_H
        for col, ch in enumerate(line[:COLS]):
            tft.text(ch if 32 <= ord(ch) <= 126 else '?', col * CELL_W, y, color)
    if footer1 is None or footer2 is None:
        if running and input_waiting:
            footer1, footer2 = 'INPUT: CARDKB ENTER', ''
        elif running:
            footer1, footer2 = 'PYTHON EXECUTING', ''
        elif screen == 'result':
            footer1, footer2 = 'K1/2:SCROLL K3/4:OK', ''
        else:
            footer1, footer2 = 'K1/2:SCROLL K3/4:OK', ''
    draw_footer(footer1, footer2)
    tft.show()


def draw_menu():
    draw_header('ACTION MENU')
    for idx, item in enumerate(MENU_ITEMS):
        y = 16 + idx * 16
        if idx == menu_index:
            tft.fill_rect(0, y, WIDTH, 16, BLUE)
            color = WHITE
            prefix = '>'
        else:
            color = CYAN
            prefix = ' '
        tft.text(prefix + ' ' + item, 4, y, color)
    draw_footer('K1/2:MOVE K3:OK K4', '')
    tft.show()


def draw_confirm_clear():
    draw_header('CLEAR EDITOR?')
    tft.text('Delete current text?', 4, 16, WHITE)
    tft.text('Saved /code.py stays.', 4, 32, GREEN)
    tft.text('K3 = YES', 4, 64, YELLOW)
    tft.text('K4 = NO', 4, 80, CYAN)
    draw_footer('K3:YES K4:NO', '')
    tft.show()


def draw_confirm_load():
    draw_header('LOAD SAVED CODE?')
    tft.text('Current edit will be', 4, 16, WHITE)
    tft.text('replaced by /code.py.', 4, 32, WHITE)
    tft.text('Save first if needed.', 4, 48, YELLOW)
    tft.text('K3 = YES', 4, 64, GREEN)
    tft.text('K4 = NO', 4, 80, CYAN)
    draw_footer('K3:YES K4:NO', '')
    tft.show()


def draw_result():
    draw_output(title=result_title,
                footer1='K1/2:SCROLL ANY KEY',
                footer2='')


def redraw():
    if screen == 'output':
        draw_output()
    elif screen == 'menu':
        draw_menu()
    elif screen == 'confirm_clear':
        draw_confirm_clear()
    elif screen == 'confirm_load':
        draw_confirm_load()
    elif screen == 'result':
        draw_result()
    else:
        draw_editor()

# =============================================================================
# 5. Editing operations
# =============================================================================

def replace_range(start, end, replacement):
    global source, cursor, anchor, selecting
    start = max(0, min(start, len(source)))
    end = max(0, min(end, len(source)))
    if end < start:
        start, end = end, start
    new_source = source[:start] + replacement + source[end:]
    if len(new_source) > MAX_CODE_CHARS:
        show_notice('EDITOR FULL', 'Maximum editor size is\n%d characters.\n' % MAX_CODE_CHARS)
        return False
    if new_source != source:
        undo_stack.append((source, cursor, anchor))
        if len(undo_stack) > 20:
            del undo_stack[0]
        redo_stack[:] = []
    source = new_source
    cursor = start + len(replacement)
    anchor = cursor
    selecting = False
    redraw()
    return True


def insert_text(text):
    if has_selection():
        start, end = selection_range()
    else:
        start = end = cursor
    replace_range(start, end, text)


def insert_newline():
    line_start = source.rfind('\n', 0, cursor) + 1
    prefix = source[line_start:cursor]
    leading = prefix[:len(prefix) - len(prefix.lstrip(' \t'))]
    stripped = prefix.rstrip()
    indent = leading
    if stripped.endswith(':'):
        indent += '    '
    elif not stripped and len(indent) >= 4:
        indent = indent[:-4]
    elif len(indent) >= 4 and (stripped.endswith('return') or
                               stripped.endswith('pass') or
                               stripped.endswith('break') or
                               stripped.endswith('continue')):
        indent = indent[:-4]
    if has_selection():
        start, end = selection_range()
    else:
        start = end = cursor
    replace_range(start, end, '\n' + indent)


def backspace():
    if has_selection():
        start, end = selection_range()
        replace_range(start, end, '')
    elif cursor > 0:
        line_start = source.rfind('\n', 0, cursor) + 1
        before = source[line_start:cursor]
        if before.endswith('    '):
            replace_range(cursor - 4, cursor, '')
        else:
            replace_range(cursor - 1, cursor, '')


def indent_selection_or_insert_tab():
    """TAB inserts four spaces; a multi-line selection is block-indented.

    Pressing K3 on a selected block indents it by four spaces. If every
    non-empty selected line already starts with four spaces, K3 unindents it.
    """
    global source, cursor, anchor, selecting
    if not has_selection() or '\n' not in source[selection_range()[0]:selection_range()[1]]:
        insert_text('    ')
        return

    start, end = selection_range()
    block_start = source.rfind('\n', 0, start) + 1
    block_end = source.find('\n', end)
    if block_end < 0:
        block_end = len(source)

    block = source[block_start:block_end]
    # Use split('\n') rather than splitlines() for broad MicroPython compatibility.
    lines = block.split('\n')
    if not lines:
        insert_text('    ')
        return

    nonempty = [line for line in lines if line.strip()]
    unindent = bool(nonempty) and all(line.startswith('    ') for line in nonempty)
    old_cursor = cursor
    old_anchor = anchor
    rebuilt = []
    delta_before_cursor = 0
    delta_before_anchor = 0
    offset = block_start

    for line in lines:
        content = line
        delta = 0
        if line.strip():
            if unindent:
                # Remove exactly one indentation level, not arbitrary content.
                content = line[4:] if line.startswith('    ') else line
                delta = -4 if content != line else 0
            else:
                content = '    ' + line
                delta = 4
        if offset <= old_cursor:
            delta_before_cursor += delta
        if offset <= old_anchor:
            delta_before_anchor += delta
        rebuilt.append(content)
        offset += len(line) + 1

    new_block = '\n'.join(rebuilt)
    new_source = source[:block_start] + new_block + source[block_end:]
    if len(new_source) > MAX_CODE_CHARS:
        show_notice('EDITOR FULL', 'Block indentation would exceed\n%d characters.\n' % MAX_CODE_CHARS)
        return
    source = new_source
    cursor = max(block_start, min(len(source), old_cursor + delta_before_cursor))
    anchor = max(block_start, min(len(source), old_anchor + delta_before_anchor))
    selecting = False
    redraw()


def select_all():
    global cursor, anchor, selecting
    anchor = 0
    cursor = len(source)
    selecting = True
    redraw()


def copy_selection_or_line(cut=False):
    """Fn+C copies selection/current line; Fn+X cuts it."""
    global clipboard
    if has_selection():
        start, end = selection_range()
    else:
        start = source.rfind('\n', 0, cursor) + 1
        end = source.find('\n', cursor)
        if end < 0:
            end = len(source)
        elif end < len(source):
            end += 1
    clipboard = source[start:end]
    if cut and end > start:
        replace_range(start, end, '')
    else:
        show_notice('COPIED', 'Selection/line copied\nto clipboard.')


def paste_clipboard():
    if clipboard:
        insert_text(clipboard)
    else:
        show_notice('CLIPBOARD EMPTY', 'Use Fn+C to copy first.')


def undo_edit():
    global source, cursor, anchor, selecting
    if not undo_stack:
        show_notice('UNDO', 'Nothing to undo.')
        return
    redo_stack.append((source, cursor, anchor))
    source, cursor, anchor = undo_stack.pop()
    selecting = False
    redraw()


def redo_edit():
    global source, cursor, anchor, selecting
    if not redo_stack:
        show_notice('REDO', 'Nothing to redo.')
        return
    undo_stack.append((source, cursor, anchor))
    source, cursor, anchor = redo_stack.pop()
    selecting = False
    redraw()



def move_line_edge(to_end=False):
    """Move to the start/end of the current physical source line."""
    global cursor, anchor
    start = source.rfind('\n', 0, cursor) + 1
    end = source.find('\n', cursor)
    if end < 0:
        end = len(source)
    if to_end:
        target = end
    else:
        target = start
        # Home follows the familiar editor convention: first non-space first,
        # then true line start on a second press.
        while target < end and source[target] in ' \t':
            target += 1
        if target == cursor:
            target = start
    cursor = target
    if not selecting:
        anchor = cursor
    redraw()


def move_document_edge(to_end=False):
    """Ctrl+Home / Ctrl+End equivalent."""
    global cursor, anchor, selecting
    cursor = len(source) if to_end else 0
    if not selecting:
        anchor = cursor
    redraw()


def delete_forward():
    """Delete selection or the character immediately after the caret."""
    if has_selection():
        start, end = selection_range()
        replace_range(start, end, '')
    elif cursor < len(source):
        replace_range(cursor, cursor + 1, '')


def toggle_comment():
    """Comment/uncomment selected lines, or the current line, with #."""
    global source, cursor, anchor, selecting
    if has_selection():
        start, end = selection_range()
        block_start = source.rfind('\n', 0, start) + 1
        block_end = source.find('\n', end)
        if block_end < 0:
            block_end = len(source)
    else:
        block_start = source.rfind('\n', 0, cursor) + 1
        block_end = source.find('\n', cursor)
        if block_end < 0:
            block_end = len(source)
    block = source[block_start:block_end]
    lines = block.split('\n')
    nonempty = [line for line in lines if line.strip()]
    if not nonempty:
        return
    uncomment = all(line.lstrip().startswith('#') for line in nonempty)
    changed = []
    for line in lines:
        if not line.strip():
            changed.append(line)
        elif uncomment:
            indent = len(line) - len(line.lstrip(' \t'))
            if line[indent:indent + 2] == '# ':
                changed.append(line[:indent] + line[indent + 2:])
            else:
                changed.append(line[:indent] + line[indent + 1:])
        else:
            indent = len(line) - len(line.lstrip(' \t'))
            changed.append(line[:indent] + '# ' + line[indent:])
    replacement = '\n'.join(changed)
    old_cursor, old_anchor = cursor, anchor
    if replace_range(block_start, block_end, replacement):
        # Keep the caret/selection approximately at the same relative place.
        delta = len(replacement) - (block_end - block_start)
        cursor = max(block_start, min(len(source), old_cursor + (delta if old_cursor >= block_end else 0)))
        anchor = max(block_start, min(len(source), old_anchor + (delta if old_anchor >= block_end else 0)))
        redraw()

def handle_key(key):
    global output_scroll, selecting, anchor
    """CardKB ASCII/control mapping, including the supported Fn custom-key shortcuts.

    CardKB v1.1 Fn custom codes (manual Table 4):
      Fn+A=0x9A, Fn+Z=0xA6, Fn+X=0xA7, Fn+C=0xA8, Fn+V=0xA9.
    """
    if not key:
        return
    # Fn combinations are delivered by CardKB as custom codes, not as a
    # separate Ctrl modifier. These provide PC-like editor shortcuts.
    if key == 0x98:       # Fn+Left: Home (line start)
        if screen == 'editor': move_line_edge(False)
    elif key == 0xA5:     # Fn+Right: End (line end)
        if screen == 'editor': move_line_edge(True)
    elif key == 0x99:     # Fn+Up: Ctrl+Home (document start)
        if screen == 'editor': move_document_edge(False)
    elif key == 0xA4:     # Fn+Down: Ctrl+End (document end)
        if screen == 'editor': move_document_edge(True)
    elif key == 0x8B:     # Fn+Back: Delete forward
        if screen == 'editor': delete_forward()
    elif key == 0x8D:     # Fn+Q: toggle comment on line(s)
        if screen == 'editor': toggle_comment()
    elif key == 0x9A:     # Fn+A: select all
        select_all()
    elif key == 0xA6:     # Fn+Z: undo
        undo_edit()
    elif key == 0xA7:     # Fn+X: cut
        copy_selection_or_line(cut=True)
    elif key == 0xA8:     # Fn+C: copy
        copy_selection_or_line(cut=False)
    elif key == 0xA9:     # Fn+V: paste
        paste_clipboard()
    elif key == 0xAA:     # Fn+B: redo (custom code per CardKB table)
        redo_edit()
    # CardKB arrow key codes from the official v1.1 key map.
    elif key == 0xB4:     # left
        if screen == 'menu': close_action_menu()
        elif screen == 'editor': move_horizontal(-1)
    elif key == 0xB7:     # right
        if screen == 'menu': menu_activate()
        elif screen == 'editor': move_horizontal(1)
    elif key == 0xB5:     # up
        if screen == 'menu': move_menu(-1)
        elif screen == 'editor': move_vertical(-1)
        elif screen in ('output', 'result'):
            output_scroll = min(max(0, len(output_rows()) - SCREEN_ROWS), output_scroll + 1)
            redraw()
    elif key == 0xB6:     # down
        if screen == 'menu': move_menu(1)
        elif screen == 'editor': move_vertical(1)
        elif screen in ('output', 'result'):
            output_scroll = max(0, output_scroll - 1)
            redraw()
    elif key in (10, 13):
        if screen == 'editor':
            insert_newline()
        elif screen == 'menu':
            menu_activate()
        elif screen in ('output', 'result', 'confirm_clear', 'confirm_load'):
            global_screen_to_editor()
    elif key in (8, 127):
        if screen == 'editor':
            backspace()
    elif key == 9 and screen == 'editor':
        indent_selection_or_insert_tab()
    elif key == 27:
        if screen == 'menu':
            close_action_menu()
        elif screen == 'editor' and selecting:
            selecting = False
            anchor = cursor
            redraw()
        elif screen == 'editor':
            open_action_menu()
    elif 32 <= key <= 126 and screen == 'editor':
        insert_text(chr(key))

def move_horizontal(direction):
    global cursor, anchor
    cursor = max(0, cursor - 1) if direction < 0 else min(len(source), cursor + 1)
    if not selecting:
        anchor = cursor
    redraw()


def move_vertical(direction):
    global cursor, anchor
    rows = visual_rows(source)
    current = row_for_offset(cursor, rows)
    column = cursor - rows[current][0]
    target = max(0, min(len(rows) - 1, current + direction))
    cursor = min(rows[target][0] + column, rows[target][1])
    if not selecting:
        anchor = cursor
    redraw()

# =============================================================================
# 6. Save/load/menu/result flow
# =============================================================================

def sync_input_states_after_modal():
    """Refresh button edge states after a modal page."""
    for idx, button in enumerate(buttons):
        button_prev[idx] = button.value()


def wait_for_continue():
    """Wait on result page; K1/K2 scroll, K3/K4 or any CardKB key returns."""
    global output_scroll
    draw_result()
    while read_cardkb():
        time.sleep_ms(10)
    local_prev = [button.value() for button in buttons]
    while True:
        key = read_cardkb()
        if key:
            break
        for idx, button in enumerate(buttons):
            level = button.value()
            if level == 0 and local_prev[idx] == 1:
                max_scroll = max(0, len(output_rows()) - SCREEN_ROWS)
                if idx == 0 and max_scroll > 0:
                    output_scroll = min(max_scroll, output_scroll + 1)
                    draw_result()
                elif idx == 1 and max_scroll > 0:
                    output_scroll = max(0, output_scroll - 1)
                    draw_result()
                else:
                    sync_input_states_after_modal()
                    return
            local_prev[idx] = level
        time.sleep_ms(10)
    sync_input_states_after_modal()

def show_notice(title, message):
    global screen, output_text, output_scroll, result_title, last_output_text
    output_text = str(message)
    if not output_text.endswith('\n'):
        output_text += '\n'
    output_text += 'Press any key to continue...\n'
    output_scroll = 0
    result_title = title
    last_output_text = output_text
    screen = 'result'
    wait_for_continue()
    screen = 'editor'
    redraw()


def clear_editor():
    global source, cursor, anchor, selecting, editor_top
    source = ''
    cursor = anchor = 0
    selecting = False
    editor_top = 0
    show_notice('EDITOR CLEARED', 'Current editor is empty.\nSaved /code.py was not deleted.\n')


def save_code():
    try:
        with open(CODE_PATH, 'w') as f:
            f.write(source)
        show_notice('SAVED', 'Saved %d characters to\n%s\n' % (len(source), CODE_PATH))
    except Exception as exc:
        show_notice('SAVE ERROR', '%s: %s\n' % (type(exc).__name__, str(exc)))


def load_code_confirmed():
    global source, cursor, anchor, selecting, editor_top
    try:
        with open(CODE_PATH, 'r') as f:
            loaded = f.read(MAX_CODE_CHARS + 1)
        if len(loaded) > MAX_CODE_CHARS:
            show_notice('LOAD ERROR', 'Saved file is larger than\neditor limit (%d chars).\n' % MAX_CODE_CHARS)
            return
        source = loaded
        cursor = anchor = len(source)
        selecting = False
        editor_top = 0
        show_notice('LOADED', 'Loaded %d characters from\n%s\n' % (len(source), CODE_PATH))
    except OSError:
        show_notice('LOAD ERROR', 'No saved file found.\nSave code from the menu first.\n')
    except Exception as exc:
        show_notice('LOAD ERROR', '%s: %s\n' % (type(exc).__name__, str(exc)))


def view_last_output():
    global screen, output_text, output_scroll, output_title
    output_text = last_output_text if last_output_text else 'No previous output.\n'
    output_scroll = 0
    output_title = 'LAST OUTPUT'
    screen = 'output'
    draw_output()


def open_action_menu():
    global screen, menu_index, menu_origin
    if screen not in ('editor', 'output'):
        return
    menu_origin = screen
    menu_index = 0
    screen = 'menu'
    draw_menu()


def close_action_menu():
    global screen
    screen = menu_origin
    redraw()


def move_menu(direction):
    global menu_index
    menu_index = (menu_index + direction) % len(MENU_ITEMS)
    draw_menu()


def menu_activate():
    global screen
    choice = menu_index
    if choice == 0:
        run_python()
    elif choice == 1:
        save_code()
    elif choice == 2:
        screen = 'confirm_load'
        draw_confirm_load()
    elif choice == 3:
        view_last_output()
    elif choice == 4:
        screen = 'confirm_clear'
        draw_confirm_clear()
    else:
        close_action_menu()


def confirm_clear_yes():
    clear_editor()


def confirm_clear_no():
    global screen
    screen = 'menu'
    draw_menu()


def confirm_load_yes():
    load_code_confirmed()


def confirm_load_no():
    global screen
    screen = 'menu'
    draw_menu()


def global_screen_to_editor():
    global screen, anchor, selecting
    screen = 'editor'
    anchor = cursor
    selecting = False
    redraw()



# =============================================================================
# 7. Python runtime: live output, input(), getch(), compile/runtime errors
# =============================================================================

def capture_print(*args, **kwargs):
    sep = kwargs.get('sep', ' ')
    end = kwargs.get('end', '\n')
    if sep is None:
        sep = ' '
    if end is None:
        end = '\n'
    append_output(str(sep).join(str(arg) for arg in args) + str(end), redraw=True)


def capture_input(prompt=''):
    global input_waiting, screen, output_scroll, output_text
    screen = 'output'
    input_waiting = True
    if prompt:
        append_output(str(prompt), redraw=False)
    typed = ''
    draw_output(title='INPUT REQUIRED')
    while True:
        key = read_cardkb()
        if key in (10, 13):
            append_output('\n', redraw=False)
            input_waiting = False
            draw_output(title='RUNNING...')
            return typed
        elif key in (8, 127):
            if typed:
                typed = typed[:-1]
                # The current typed text is the end of the output buffer.
                if output_text:
                    output_text = output_text[:-1]
                draw_output(title='INPUT REQUIRED')
        elif 32 <= key <= 126 and len(typed) < 120:
            typed += chr(key)
            append_output(chr(key), redraw=False)
            draw_output(title='INPUT REQUIRED')
        time.sleep_ms(12)


def capture_getch(prompt='Press any key...'):
    append_output(str(prompt), redraw=True)
    while True:
        key = read_cardkb()
        if key:
            append_output(chr(key) if 32 <= key <= 126 else '\n', redraw=True)
            return chr(key) if 32 <= key <= 126 else key
        time.sleep_ms(12)


class _TraceBuffer:
    def __init__(self):
        self.text = ''
    def write(self, value):
        value = str(value)
        self.text += value
        return len(value)
    def flush(self):
        pass


def exception_text(exc):
    trace = _TraceBuffer()
    try:
        sys.print_exception(exc, trace)
        if trace.text:
            return trace.text
    except Exception:
        pass
    return '%s: %s\n' % (type(exc).__name__, str(exc))


def run_python():
    global running, input_waiting, screen, output_text, output_scroll
    global result_title, last_output_text, output_title
    if running:
        return
    if not source.strip():
        show_notice('NOTHING TO RUN', 'Editor is empty.\nType Python code first.\n')
        return

    # Start with a genuinely clean screen, then show an explicit running state.
    running = True
    input_waiting = False
    screen = 'output'
    output_text = ''
    output_scroll = 0
    tft.fill(BLACK)
    tft.show()
    append_output('Preparing Python program...\n', redraw=False)
    draw_output(title='RUNNING...')
    time.sleep_ms(250)  # Make the RUNNING state visible even for very short scripts.

    namespace = {
        '__name__': '__main__',
        '__file__': '<editor>',
        'print': capture_print,
        'input': capture_input,
        'getch': capture_getch,
    }

    try:
        # Compile separately so syntax errors are clearly distinguished.
        try:
            compiled = compile(source, '<editor>', 'exec')
        except SyntaxError as exc:
            result_title = 'SYNTAX ERROR'
            append_output('\n' + exception_text(exc), redraw=False)
        except Exception as exc:
            result_title = 'COMPILE ERROR'
            append_output('\n' + exception_text(exc), redraw=False)
        else:
            append_output('>>> Program started\n', redraw=False)
            draw_output(title='RUNNING...')
            try:
                exec(compiled, namespace, namespace)
                result_title = 'PROGRAM FINISHED'
                append_output('\n[Program finished successfully]\n', redraw=False)
            except KeyboardInterrupt as exc:
                result_title = 'INTERRUPTED'
                append_output('\n' + exception_text(exc), redraw=False)
            except SystemExit as exc:
                result_title = 'PROGRAM EXITED'
                append_output('\nProgram requested exit.\n', redraw=False)
            except Exception as exc:
                result_title = 'RUNTIME ERROR'
                append_output('\n' + exception_text(exc), redraw=False)
    except Exception as exc:
        result_title = 'RUNNER ERROR'
        append_output('\nRunner: ' + exception_text(exc), redraw=False)
    finally:
        running = False
        input_waiting = False
        if output_text and not output_text.endswith('\n'):
            append_output('\n', redraw=False)
        append_output('Press any key to continue...\n', redraw=False)
        last_output_text = output_text
        output_title = 'LAST OUTPUT'
        screen = 'result'
        output_scroll = 0
        draw_result()
        # Keep results and tracebacks visible. K1/K2 scroll; any other key exits.
        wait_for_continue()
        screen = 'editor'
        redraw()

# =============================================================================
# 8. K1..K4 physical buttons
# =============================================================================

def move_to_visible_page_edge(to_end=False):
    """Move caret to the first/last source offset visible on the TFT page."""
    global cursor, anchor
    rows = visual_rows(source)
    first = min(editor_top, len(rows) - 1)
    last = min(len(rows) - 1, first + SCREEN_ROWS - 1)
    target = rows[last][1] if to_end else rows[first][0]
    cursor = target
    if not selecting:
        anchor = cursor
    redraw()


def save_and_run():
    """Persist current editor contents, then execute exactly that saved text."""
    try:
        with open(CODE_PATH, 'w') as f:
            f.write(source)
    except Exception as exc:
        show_notice('SAVE ERROR', '%s: %s\n' % (type(exc).__name__, str(exc)))
        return
    run_python()


def handle_buttons():
    """K1=visible page start; K2=visible page end; K3=selection; K4=save+run."""
    global last_button_ms, output_scroll, selecting, anchor
    now = time.ticks_ms()
    for idx, button in enumerate(buttons):
        level = button.value()
        if level == 0 and button_prev[idx] == 1 and _ticks_diff(now, last_button_ms) > BUTTON_DEBOUNCE_MS:
            last_button_ms = now
            if screen == 'editor':
                if idx == 0:
                    move_to_visible_page_edge(False)
                elif idx == 1:
                    move_to_visible_page_edge(True)
                elif idx == 2:
                    if selecting:
                        selecting = False
                    else:
                        anchor = cursor
                        selecting = True
                    redraw()
                elif idx == 3:
                    save_and_run()
            elif screen in ('output', 'result'):
                rows_count = len(output_rows())
                if idx == 0:
                    output_scroll = min(max(0, rows_count - SCREEN_ROWS), output_scroll + 1)
                    redraw()
                elif idx == 1:
                    output_scroll = max(0, output_scroll - 1)
                    redraw()
                else:
                    global_screen_to_editor()
            elif screen == 'menu':
                if idx == 0:
                    move_menu(-1)
                elif idx == 1:
                    move_menu(1)
                elif idx == 2:
                    menu_activate()
                elif idx == 3:
                    close_action_menu()
            elif screen == 'confirm_clear':
                if idx == 2:
                    confirm_clear_yes()
                elif idx == 3:
                    confirm_clear_no()
            elif screen == 'confirm_load':
                if idx == 2:
                    confirm_load_yes()
                elif idx == 3:
                    confirm_load_no()
        button_prev[idx] = level

# =============================================================================
# 9. Startup and main loop
# =============================================================================

def _runtime_board_name():
    """Read the board/chip string reported by the MicroPython port."""
    try:
        uname = os.uname()
        machine_name = str(uname.machine)
    except Exception:
        machine_name = ''
    upper_name = machine_name.upper().replace('-', '')
    if 'ESP32S3' in upper_name:
        return 'ESP32-S3'
    if machine_name:
        return machine_name[:COLS - 7]
    return 'Unknown'


def _runtime_firmware_version():
    """Extract the MicroPython release from sys.version when available."""
    try:
        version = str(sys.version)
        marker = 'MicroPython '
        if marker in version:
            version = version.split(marker, 1)[1]
        version = version.split(' on ', 1)[0].strip()
        if not version:
            version = 'Unknown'
        return version[:COLS - 10]
    except Exception:
        return 'Unknown'


def _runtime_cpu_speed():
    try:
        hz = int(machine.freq())
        if hz >= 1000000:
            return '%d MHz' % (hz // 1000000)
        return '%d kHz' % (hz // 1000)
    except Exception:
        return 'N/A'


def _runtime_flash_size():
    # esp.flash_size() reports the physical flash capacity on the ESP32 port.
    try:
        import esp
        size = int(esp.flash_size())
        if size > 0:
            mb = size / 1048576
            if mb >= 1:
                return '%.0f MB' % mb
            return '%d KB' % (size // 1024)
    except Exception:
        pass
    return 'N/A'


def _runtime_heap_free():
    try:
        gc.collect()
        free_bytes = int(gc.mem_free())
        if free_bytes >= 0:
            return '%d KB' % (free_bytes // 1024)
    except Exception:
        pass
    return 'N/A'


def read_runtime_info():
    """Read live board, firmware, clock, flash, heap, and CardKB status."""
    try:
        devices = i2c.scan()
    except Exception:
        devices = []

    board = _runtime_board_name()
    firmware = _runtime_firmware_version()
    cpu = _runtime_cpu_speed()
    flash = _runtime_flash_size()
    heap = _runtime_heap_free()
    cardkb = 'FOUND' if CARDKB_ADDR in devices else 'NOT FOUND'

    # Keep every line within the 20-character display width.
    lines = [
        ('Board: ' + board, CYAN),
        ('Firmware: ' + firmware, WHITE),
        ('CPU: ' + cpu, GREEN),
        ('Flash: ' + flash, WHITE),
        ('Heap free: ' + heap, YELLOW),
        ('CardKB: ' + cardkb, CYAN),
    ]
    return devices, lines


def startup_message():
    global output_text, screen, output_title
    devices, runtime_lines = read_runtime_info()

    # Preserve the information in Last Output as well as showing the boot page.
    output_text = 'Python Runtime\n'
    for line, color in runtime_lines:
        output_text += line + '\n'
    output_text += 'TFT: 160x128\n'
    output_text += 'Fn+L/R: Home/End  Fn+U/D: file start/end\n'
    output_text += 'Fn+Back: Del  Fn+Q: comment\n'
    output_text += 'Fn+A: all  Fn+C: copy  Fn+X: cut\n'
    output_text += 'Fn+V: paste  Fn+Z: undo  Fn+B: redo\n'
    output_text += 'K3: selection  K1/K2: page edge  K4: save+run\n'
    output_text += 'ASCII font set 2: 8x16 / 20 cols / 6 rows\n'
    output_text += 'Esc: menu\n'

    output_title = 'PYTHON RUNTIME'
    screen = 'output'
    draw_header('Python Runtime')
    for row, item in enumerate(runtime_lines):
        message, color = item
        tft.text(message[:COLS], 0, CONTENT_Y + row * CELL_H, color)
    draw_footer('BOOTING POCKET IDE...', '')
    tft.show()
    time.sleep_ms(1800)
    screen = 'editor'
    redraw()


try:
    with open(CODE_PATH, 'r') as f:
        source = f.read(MAX_CODE_CHARS + 1)
    if len(source) > MAX_CODE_CHARS:
        source = ''
except OSError:
    source = (
        "n = int(input('n = '))\n"
        "for i in range(n):\n"
        "    print(i, i * i)\n"
    )

cursor = anchor = len(source)
startup_message()

while True:
    handle_buttons()
    if not running:
        key = read_cardkb()
        if key:
            handle_key(key)
            time.sleep_ms(12)
    time.sleep_ms(4)
