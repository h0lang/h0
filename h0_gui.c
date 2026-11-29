/* Hosted std/gui surface. The H0 app owns layout and event dispatch. */
enum { NB_GUI_LIMIT = 4096, NB_GUI_TEXT = 1024 };

static unsigned nb_gui_width, nb_gui_height;

static int nb_gui_area(uint64_t x, uint64_t y, uint64_t w, uint64_t h) {
    return x < nb_gui_width && y < nb_gui_height && w && h
           && w <= nb_gui_width - x && h <= nb_gui_height - y;
}

static uint64_t nb_gui_pointer(unsigned x, unsigned y) {
    return 1 | ((uint64_t)x << 8) | ((uint64_t)y << 24);
}

static uint64_t nb_gui_key(unsigned ch) {
    return ch && ch <= 0x10ffff && (ch < 0xd800 || ch > 0xdfff) ? 2 | ((uint64_t)ch << 8) : 0;
}

enum {
    NB_GUI_LEFT = 1, NB_GUI_RIGHT, NB_GUI_UP, NB_GUI_DOWN, NB_GUI_HOME, NB_GUI_END,
    NB_GUI_DELETE, NB_GUI_BACK_TAB
};

static uint64_t nb_gui_nav(unsigned key) {
    return 3 | ((uint64_t)key << 8);
}

#if defined(_WIN32)
#include <windows.h>

static HWND nb_gui_window;
static HDC nb_gui_surface;
static HBITMAP nb_gui_bitmap;
static HGDIOBJ nb_gui_previous;
static uint64_t nb_gui_input;
static unsigned nb_gui_surrogate;
static int nb_gui_closed;
static int nb_gui_track;
static const wchar_t nb_gui_class[] = L"H0Surface";

static LRESULT CALLBACK nb_gui_proc(HWND window, UINT message, WPARAM wp, LPARAM lp) {
    switch (message) {
    case WM_ERASEBKGND:
        return 1;
    case WM_PAINT: {
        PAINTSTRUCT paint;
        HDC dc = BeginPaint(window, &paint);
        RECT area = paint.rcPaint;
        if (area.right > (LONG)nb_gui_width) area.right = (LONG)nb_gui_width;
        if (area.bottom > (LONG)nb_gui_height) area.bottom = (LONG)nb_gui_height;
        if (dc && nb_gui_surface && area.left < area.right && area.top < area.bottom)
            BitBlt(dc, area.left, area.top, area.right - area.left, area.bottom - area.top,
                   nb_gui_surface, area.left, area.top, SRCCOPY);
        EndPaint(window, &paint);
        return 0;
    }
    case WM_CLOSE:
        nb_gui_closed = 1;
        return 0;
    case WM_LBUTTONUP:
        if (LOWORD(lp) < nb_gui_width && HIWORD(lp) < nb_gui_height)
            nb_gui_input = nb_gui_pointer(LOWORD(lp), HIWORD(lp));
        return 0;
    case WM_KEYDOWN:
        switch (wp) {
        case VK_TAB:
            nb_gui_surrogate = 0;
            nb_gui_input = GetKeyState(VK_SHIFT) < 0 ? nb_gui_nav(NB_GUI_BACK_TAB) : nb_gui_key(9);
            break;
        case VK_LEFT: nb_gui_input = nb_gui_nav(NB_GUI_LEFT); break;
        case VK_RIGHT: nb_gui_input = nb_gui_nav(NB_GUI_RIGHT); break;
        case VK_UP: nb_gui_input = nb_gui_nav(NB_GUI_UP); break;
        case VK_DOWN: nb_gui_input = nb_gui_nav(NB_GUI_DOWN); break;
        case VK_HOME: nb_gui_input = nb_gui_nav(NB_GUI_HOME); break;
        case VK_END: nb_gui_input = nb_gui_nav(NB_GUI_END); break;
        case VK_DELETE: nb_gui_input = nb_gui_nav(NB_GUI_DELETE); break;
        default: return DefWindowProcW(window, message, wp, lp);
        }
        return 0;
    case WM_CHAR: {
        unsigned ch = (unsigned)wp, high = nb_gui_surrogate;
        nb_gui_surrogate = 0;
        if (ch >= 0xd800 && ch <= 0xdbff) nb_gui_surrogate = ch;
        else if (high && ch >= 0xdc00 && ch <= 0xdfff)
            nb_gui_input = nb_gui_key(0x10000 + ((high - 0xd800) << 10) + ch - 0xdc00);
        else nb_gui_input = nb_gui_key(ch);
        return 0;
    }
    case WM_UNICHAR:
        if (wp == UNICODE_NOCHAR) return TRUE;
        nb_gui_surrogate = 0;
        nb_gui_input = nb_gui_key((unsigned)wp);
        return 0;
    default:
        return DefWindowProcW(window, message, wp, lp);
    }
}

static int nb_gui_wide(wchar_t *out, const unsigned char *data, uint64_t size) {
    if (size > NB_GUI_TEXT) return -1;
    for (uint64_t i = 0; i < size; ++i)
        if (!data[i]) return -1;
    int count = size ? MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, (const char *)data,
                                            (int)size, out, NB_GUI_TEXT) : 0;
    if (size && !count) return -1;
    out[count] = 0;
    return count;
}

static COLORREF nb_gui_color(uint64_t rgb) {
    return RGB((rgb >> 16) & 255, (rgb >> 8) & 255, rgb & 255);
}

static uint64_t nb_gui_close(void) {
    if (!nb_gui_window) return 0;
    if (nb_gui_previous) SelectObject(nb_gui_surface, nb_gui_previous);
    if (nb_gui_bitmap) DeleteObject(nb_gui_bitmap);
    if (nb_gui_surface) DeleteDC(nb_gui_surface);
    nb_gui_surface = NULL;
    nb_gui_bitmap = NULL;
    nb_gui_previous = NULL;
    DestroyWindow(nb_gui_window);
    nb_gui_window = NULL;
    nb_gui_input = 0;
    nb_gui_surrogate = 0;
    nb_gui_width = nb_gui_height = 0;
    return 1;
}

static uint64_t nb_gui_open(const unsigned char *title, uint64_t size, uint64_t w, uint64_t h) {
    if (nb_gui_window || !w || !h || w > NB_GUI_LIMIT || h > NB_GUI_LIMIT) return 0;
    wchar_t label[NB_GUI_TEXT + 1];
    if (nb_gui_wide(label, title, size) < 0) return 0;
    HINSTANCE instance = GetModuleHandleW(NULL);
    WNDCLASSW wc = { .lpfnWndProc = nb_gui_proc, .hInstance = instance,
                     .hCursor = LoadCursorW(NULL, MAKEINTRESOURCEW(32512)), .lpszClassName = nb_gui_class };
    if (!RegisterClassW(&wc) && GetLastError() != ERROR_CLASS_ALREADY_EXISTS) return 0;
    DWORD style = WS_OVERLAPPED | WS_CAPTION | WS_SYSMENU | WS_MINIMIZEBOX;
    RECT bounds = {0, 0, (LONG)w, (LONG)h};
    if (!AdjustWindowRect(&bounds, style, FALSE)) return 0;
    nb_gui_window = CreateWindowExW(0, nb_gui_class, label, style, CW_USEDEFAULT, CW_USEDEFAULT,
                                    bounds.right - bounds.left, bounds.bottom - bounds.top,
                                    NULL, NULL, instance, NULL);
    if (!nb_gui_window) return 0;
    HDC dc = GetDC(nb_gui_window);
    if (dc) {
        nb_gui_surface = CreateCompatibleDC(dc);
        nb_gui_bitmap = CreateCompatibleBitmap(dc, (int)w, (int)h);
        ReleaseDC(nb_gui_window, dc);
    }
    if (nb_gui_surface && nb_gui_bitmap) nb_gui_previous = SelectObject(nb_gui_surface, nb_gui_bitmap);
    if (!nb_gui_previous || !PatBlt(nb_gui_surface, 0, 0, (int)w, (int)h, BLACKNESS)) {
        nb_gui_close();
        return 0;
    }
    SelectObject(nb_gui_surface, GetStockObject(DEFAULT_GUI_FONT));
    SetBkMode(nb_gui_surface, TRANSPARENT);
    nb_gui_width = (unsigned)w;
    nb_gui_height = (unsigned)h;
    nb_gui_closed = 0;
    RECT frame = {0, 0, (LONG)w, (LONG)h};
    nb_gui_track = SetBoundsRect(nb_gui_surface, &frame, DCB_ENABLE | DCB_SET) != 0;
    ShowWindow(nb_gui_window, SW_SHOWNORMAL);
    return 1;
}

static uint64_t nb_gui_rect(uint64_t x, uint64_t y, uint64_t w, uint64_t h, uint64_t rgb) {
    if (!nb_gui_area(x, y, w, h)) return 0;
    SetDCBrushColor(nb_gui_surface, nb_gui_color(rgb));
    RECT area = {(LONG)x, (LONG)y, (LONG)(x + w), (LONG)(y + h)};
    return FillRect(nb_gui_surface, &area, GetStockObject(DC_BRUSH)) != 0;
}

static uint64_t nb_gui_text(uint64_t x, uint64_t y, const unsigned char *data, uint64_t size, uint64_t rgb) {
    if (!nb_gui_area(x, y, 1, 1)) return 0;
    wchar_t label[NB_GUI_TEXT + 1];
    int count = nb_gui_wide(label, data, size);
    if (count < 0) return 0;
    SetTextColor(nb_gui_surface, nb_gui_color(rgb));
    return TextOutW(nb_gui_surface, (int)x, (int)y, label, count) != 0;
}

static uint64_t nb_gui_measure(const unsigned char *data, uint64_t size) {
    if (!nb_gui_surface || !size) return 0;
    wchar_t label[NB_GUI_TEXT + 1];
    int count = nb_gui_wide(label, data, size);
    SIZE box;
    return count < 0 || !GetTextExtentPoint32W(nb_gui_surface, label, count, &box) ? 0 : (uint64_t)box.cx;
}

static uint64_t nb_gui_present(void) {
    if (!nb_gui_window || nb_gui_closed) return 0;
    RECT area;
    UINT bounds = nb_gui_track ? GetBoundsRect(nb_gui_surface, &area, DCB_RESET) : 0;
    if ((bounds & DCB_ACCUMULATE) && !InvalidateRect(nb_gui_window, &area, FALSE)) bounds = 0;
    if (!(bounds & DCB_SET) || (bounds & DCB_DISABLE)) {
        nb_gui_track = 0;
        InvalidateRect(nb_gui_window, NULL, FALSE);
    }
    UpdateWindow(nb_gui_window);
    return 1;
}

static uint64_t nb_gui_event(void) {
    MSG message;
    while (nb_gui_window && !nb_gui_closed && !nb_gui_input) {
        if (GetMessageW(&message, NULL, 0, 0) <= 0) return 0;
        if (message.hwnd != nb_gui_window || message.message != WM_KEYDOWN || message.wParam != VK_TAB)
            TranslateMessage(&message);
        DispatchMessageW(&message);
    }
    if (nb_gui_closed) {
        nb_gui_closed = 0;
        return 0;
    }
    uint64_t event = nb_gui_input;
    nb_gui_input = 0;
    return event;
}

#elif defined(__linux__)
#include <X11/Xlib.h>
#include <X11/Xutil.h>
#include <X11/keysym.h>
#include <locale.h>

static Display *nb_gui_display;
static Window nb_gui_window;
static GC nb_gui_gc;
static Pixmap nb_gui_surface;
static XFontSet nb_gui_font;
static XIM nb_gui_im;
static XIC nb_gui_ic;
static unsigned char nb_gui_keys[NB_GUI_TEXT];
static unsigned nb_gui_key_read, nb_gui_key_count;
static Atom nb_gui_protocols, nb_gui_delete;
static Visual *nb_gui_visual;
static int nb_gui_ascent, nb_gui_closed;
static struct {
    int left, top, right, bottom;
} nb_gui_dirty;

static void nb_gui_damage(int left, int top, int right, int bottom) {
    if (left < 0) left = 0;
    if (top < 0) top = 0;
    if (right > (int)nb_gui_width) right = (int)nb_gui_width;
    if (bottom > (int)nb_gui_height) bottom = (int)nb_gui_height;
    if (left >= right || top >= bottom) return;
    if (left < nb_gui_dirty.left) nb_gui_dirty.left = left;
    if (top < nb_gui_dirty.top) nb_gui_dirty.top = top;
    if (right > nb_gui_dirty.right) nb_gui_dirty.right = right;
    if (bottom > nb_gui_dirty.bottom) nb_gui_dirty.bottom = bottom;
}

static unsigned long nb_gui_channel(unsigned long mask, unsigned value) {
    unsigned shift = 0;
    while (!(mask & 1)) { mask >>= 1; ++shift; }
    return ((value * (uint64_t)mask + 127) / 255) << shift;
}

static void nb_gui_color(uint64_t rgb) {
    unsigned long pixel = nb_gui_channel(nb_gui_visual->red_mask, (rgb >> 16) & 255)
                        | nb_gui_channel(nb_gui_visual->green_mask, (rgb >> 8) & 255)
                        | nb_gui_channel(nb_gui_visual->blue_mask, rgb & 255);
    XSetForeground(nb_gui_display, nb_gui_gc, pixel);
}

static uint64_t nb_gui_close(void) {
    if (!nb_gui_display) return 0;
    if (nb_gui_ic) XDestroyIC(nb_gui_ic);
    if (nb_gui_im) XCloseIM(nb_gui_im);
    if (nb_gui_font) XFreeFontSet(nb_gui_display, nb_gui_font);
    if (nb_gui_gc) XFreeGC(nb_gui_display, nb_gui_gc);
    if (nb_gui_surface) XFreePixmap(nb_gui_display, nb_gui_surface);
    if (nb_gui_window) XDestroyWindow(nb_gui_display, nb_gui_window);
    XCloseDisplay(nb_gui_display);
    nb_gui_display = NULL;
    nb_gui_font = NULL;
    nb_gui_ic = NULL;
    nb_gui_im = NULL;
    nb_gui_key_read = nb_gui_key_count = 0;
    nb_gui_gc = NULL;
    nb_gui_surface = nb_gui_window = 0;
    nb_gui_width = nb_gui_height = 0;
    return 1;
}

static uint64_t nb_gui_open(const unsigned char *title, uint64_t size, uint64_t w, uint64_t h) {
    if (nb_gui_display || !w || !h || w > NB_GUI_LIMIT || h > NB_GUI_LIMIT || size > NB_GUI_TEXT
        || (size && memchr(title, 0, (size_t)size))) return 0;
    Display *display = XOpenDisplay(NULL);
    if (!display) return 0;
    nb_gui_display = display;
    int screen = DefaultScreen(display), depth = DefaultDepth(display, screen);
    nb_gui_visual = DefaultVisual(display, screen);
    if (nb_gui_visual->class != TrueColor) { nb_gui_close(); return 0; }
    char **missing = NULL, *fallback;
    int count;
    setlocale(LC_CTYPE, "");
    nb_gui_font = XCreateFontSet(display, "fixed", &missing, &count, &fallback);
    if (missing) XFreeStringList(missing);
    if (!nb_gui_font) { nb_gui_close(); return 0; }
    nb_gui_ascent = -XExtentsOfFontSet(nb_gui_font)->max_logical_extent.y;
    unsigned long black = BlackPixel(display, screen);
    nb_gui_window = XCreateSimpleWindow(display, RootWindow(display, screen), 0, 0,
                                        (unsigned)w, (unsigned)h, 0, black, black);
    nb_gui_surface = XCreatePixmap(display, nb_gui_window, (unsigned)w, (unsigned)h, (unsigned)depth);
    nb_gui_gc = XCreateGC(display, nb_gui_surface, 0, NULL);
    nb_gui_width = (unsigned)w;
    nb_gui_height = (unsigned)h;
    nb_gui_closed = 0;
    nb_gui_dirty.left = nb_gui_dirty.top = 0;
    nb_gui_dirty.right = (int)w;
    nb_gui_dirty.bottom = (int)h;
    nb_gui_color(0);
    XFillRectangle(display, nb_gui_surface, nb_gui_gc, 0, 0, (unsigned)w, (unsigned)h);
    XSetGraphicsExposures(display, nb_gui_gc, False);
    const unsigned char *label = size ? title : (const unsigned char *)"";
    XTextProperty property = { .value = (unsigned char *)label,
        .encoding = XInternAtom(display, "UTF8_STRING", False), .format = 8, .nitems = (unsigned long)size };
    XSetWMName(display, nb_gui_window, &property);
    XChangeProperty(display, nb_gui_window, XInternAtom(display, "_NET_WM_NAME", False),
                    property.encoding, 8, PropModeReplace, label, (int)size);
    XSizeHints bounds = { .flags = PMinSize | PMaxSize, .min_width = (int)w, .max_width = (int)w,
                          .min_height = (int)h, .max_height = (int)h };
    XSetWMNormalHints(display, nb_gui_window, &bounds);
    nb_gui_protocols = XInternAtom(display, "WM_PROTOCOLS", False);
    nb_gui_delete = XInternAtom(display, "WM_DELETE_WINDOW", False);
    XSetWMProtocols(display, nb_gui_window, &nb_gui_delete, 1);
    long mask = ExposureMask | StructureNotifyMask | KeyPressMask | ButtonReleaseMask | FocusChangeMask;
    XSetLocaleModifiers("");
    nb_gui_im = XOpenIM(display, NULL, NULL, NULL);
    if (nb_gui_im) {
        nb_gui_ic = XCreateIC(nb_gui_im, XNInputStyle, XIMPreeditNothing | XIMStatusNothing,
                              XNClientWindow, nb_gui_window, XNFocusWindow, nb_gui_window, NULL);
        long filter = 0;
        if (nb_gui_ic && !XGetICValues(nb_gui_ic, XNFilterEvents, &filter, NULL)) mask |= filter;
    }
    XSelectInput(display, nb_gui_window, mask);
    XMapWindow(display, nb_gui_window);
    XFlush(display);
    return 1;
}

static uint64_t nb_gui_rect(uint64_t x, uint64_t y, uint64_t w, uint64_t h, uint64_t rgb) {
    if (!nb_gui_area(x, y, w, h)) return 0;
    nb_gui_color(rgb);
    XFillRectangle(nb_gui_display, nb_gui_surface, nb_gui_gc, (int)x, (int)y, (unsigned)w, (unsigned)h);
    nb_gui_damage((int)x, (int)y, (int)(x + w), (int)(y + h));
    return 1;
}

static uint64_t nb_gui_text(uint64_t x, uint64_t y, const unsigned char *data, uint64_t size, uint64_t rgb) {
    if (!nb_gui_area(x, y, 1, 1) || size > NB_GUI_TEXT || (size && memchr(data, 0, (size_t)size))) return 0;
    if (size) {
        int baseline = (int)y + nb_gui_ascent;
        nb_gui_color(rgb);
        Xutf8DrawString(nb_gui_display, nb_gui_surface, nb_gui_font, nb_gui_gc, (int)x,
                        baseline, (const char *)data, (int)size);
        if (nb_gui_dirty.left != 0 || nb_gui_dirty.top != 0 ||
            nb_gui_dirty.right != (int)nb_gui_width || nb_gui_dirty.bottom != (int)nb_gui_height) {
            XRectangle ink = {0};
            Xutf8TextExtents(nb_gui_font, (const char *)data, (int)size, &ink, NULL);
            int left = (int)x + ink.x, top = baseline + ink.y;
            nb_gui_damage(left, top, left + ink.width, top + ink.height);
        }
    }
    return 1;
}

static uint64_t nb_gui_measure(const unsigned char *data, uint64_t size) {
    if (!nb_gui_font || !size || size > NB_GUI_TEXT || memchr(data, 0, (size_t)size)) return 0;
    int width = Xutf8TextEscapement(nb_gui_font, (const char *)data, (int)size);
    return width > 0 ? (uint64_t)width : 0;
}

static uint64_t nb_gui_present(void) {
    if (!nb_gui_window || nb_gui_closed) return 0;
    int x = nb_gui_dirty.left, y = nb_gui_dirty.top;
    if (x < nb_gui_dirty.right && y < nb_gui_dirty.bottom) {
        XCopyArea(nb_gui_display, nb_gui_surface, nb_gui_window, nb_gui_gc, x, y,
                  (unsigned)(nb_gui_dirty.right - x), (unsigned)(nb_gui_dirty.bottom - y), x, y);
        nb_gui_dirty.left = (int)nb_gui_width;
        nb_gui_dirty.top = (int)nb_gui_height;
        nb_gui_dirty.right = nb_gui_dirty.bottom = 0;
        XFlush(nb_gui_display);
    }
    return 1;
}

static uint64_t nb_gui_next_key(void) {
    unsigned ch = nb_gui_keys[nb_gui_key_read++];
    if (ch < 128) return nb_gui_key(ch);
    unsigned extra = ch >= 240 ? 3 : ch >= 224 ? 2 : 1;
    if (ch < 194 || ch > 244 || extra > nb_gui_key_count - nb_gui_key_read) {
        nb_gui_key_read = nb_gui_key_count;
        return 0;
    }
    ch &= 127 >> (extra + 1);
    while (extra--) {
        unsigned byte = nb_gui_keys[nb_gui_key_read++];
        if ((byte & 192) != 128) {
            nb_gui_key_read = nb_gui_key_count;
            return 0;
        }
        ch = (ch << 6) | (byte & 63);
    }
    return nb_gui_key(ch);
}

static uint64_t nb_gui_xkey(XKeyEvent *event) {
    KeySym symbol = NoSymbol;
    int count;
    if (nb_gui_ic && !(event->state & ControlMask)) {
        Status status;
        count = Xutf8LookupString(nb_gui_ic, event, (char *)nb_gui_keys, sizeof nb_gui_keys, &symbol, &status);
        if (status == XBufferOverflow) return 0;
    } else {
        count = XLookupString(event, (char *)nb_gui_keys, sizeof nb_gui_keys, &symbol, NULL);
    }
    switch (symbol) {
    case XK_ISO_Left_Tab: return nb_gui_nav(NB_GUI_BACK_TAB);
    case XK_Tab: case XK_KP_Tab:
        return event->state & ShiftMask ? nb_gui_nav(NB_GUI_BACK_TAB) : nb_gui_key(9);
    case XK_Left: return nb_gui_nav(NB_GUI_LEFT);
    case XK_Right: return nb_gui_nav(NB_GUI_RIGHT);
    case XK_Up: return nb_gui_nav(NB_GUI_UP);
    case XK_Down: return nb_gui_nav(NB_GUI_DOWN);
    case XK_Home: return nb_gui_nav(NB_GUI_HOME);
    case XK_End: return nb_gui_nav(NB_GUI_END);
    case XK_Delete: return nb_gui_nav(NB_GUI_DELETE);
    default: break;
    }
    if (count <= 0) {
        switch (symbol) {
        case XK_Return: case XK_KP_Enter: return nb_gui_key(13);
        case XK_Escape: return nb_gui_key(27);
        case XK_BackSpace: return nb_gui_key(8);
        default: return 0;
        }
    }
    if (count == 1 && (!nb_gui_ic || (event->state & ControlMask))) return nb_gui_key(nb_gui_keys[0]);
    nb_gui_key_count = (unsigned)count;
    nb_gui_key_read = 0;
    return nb_gui_next_key();
}

static uint64_t nb_gui_event(void) {
    while (nb_gui_window && !nb_gui_closed) {
        if (nb_gui_key_read < nb_gui_key_count) {
            uint64_t key = nb_gui_next_key();
            if (key) return key;
        }
        XEvent event;
        XNextEvent(nb_gui_display, &event);
        if (nb_gui_ic && XFilterEvent(&event, nb_gui_window)) continue;
        switch (event.type) {
        case ClientMessage:
            if (event.xclient.message_type == nb_gui_protocols && event.xclient.format == 32
                && (Atom)event.xclient.data.l[0] == nb_gui_delete) nb_gui_closed = 1;
            break;
        case DestroyNotify:
            nb_gui_window = 0;
            break;
        case Expose:
            nb_gui_damage(event.xexpose.x, event.xexpose.y, event.xexpose.x + event.xexpose.width,
                          event.xexpose.y + event.xexpose.height);
            if (!event.xexpose.count) nb_gui_present();
            break;
        case FocusIn:
            if (nb_gui_ic) XSetICFocus(nb_gui_ic);
            break;
        case FocusOut:
            if (nb_gui_ic) XUnsetICFocus(nb_gui_ic);
            break;
        case ButtonRelease:
            if (event.xbutton.button == Button1 && nb_gui_area((unsigned)event.xbutton.x,
                                                               (unsigned)event.xbutton.y, 1, 1))
                return nb_gui_pointer((unsigned)event.xbutton.x, (unsigned)event.xbutton.y);
            break;
        case KeyPress: {
            uint64_t value = nb_gui_xkey(&event.xkey);
            if (value) return value;
            break;
        }
        }
    }
    nb_gui_closed = 0;
    return 0;
}
#else
#error "std/gui windows require Windows or Linux with X11"
#endif
