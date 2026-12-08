/*
 * ffbridge - native ffmpeg shim (Windows).
 *
 * Installed into the Scripts folder instead of the pip launchers ffmpeg.exe / ffb.exe.
 * Python is NOT started on a call: the shim reads the path to the real
 * ffmpeg from %LOCALAPPDATA%\ffbridge\config.json, starts it itself, reads
 * stderr and draws a rich-style progress bar (the same characters and colours
 * as rich's default theme). The duration for percentages comes from ffprobe,
 * run IN PARALLEL with ffmpeg - it adds nothing to the task time.
 *
 * The python part of ffbridge is needed only for initialization: if the config
 * has no path, the file it points to is gone, or ffmpeg does not start ("file
 * not found"), the shim runs `ffbridge` (search for ffmpeg in PATH / download,
 * write to the config, PATH setup) and then works on its own again.
 *
 * Output not to a console (pipe, yt-dlp, file) - the shim does not interfere:
 * ffmpeg gets the same stdin/stdout/stderr and behaves as without the shim.
 *
 * Settings from config.json (written by `ffbridge -flags` / `ffbridge -mode`):
 *   "default_flags" - string put before the caller's arguments (no key:
 *                     DEFAULT_FLAGS); not added when there are no arguments
 *                     or one of them is in OWN_OUTPUT_OPTIONS (-hide_banner,
 *                     -loglevel, ...): such a command runs as given;
 *   "mode"          - 0: both ffb.exe and ffmpeg.exe work as ffbridge;
 *                     1: only ffb.exe; ffmpeg.exe starts the real ffmpeg with
 *                     the arguments as is (no flags, no bar).
 * The shim itself never interprets -flags / -mode: they go to ffmpeg.
 *
 * Build: native\build.cmd (MSVC).
 *
 * ver. 26.12.8.1
 */
#define WIN32_LEAN_AND_MEAN
#ifndef UNICODE
#define UNICODE
#endif
#ifndef _UNICODE
#define _UNICODE
#endif
#include <windows.h>
#include <shellapi.h>
#include <math.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <wchar.h>

#ifndef ENABLE_VIRTUAL_TERMINAL_PROCESSING
#define ENABLE_VIRTUAL_TERMINAL_PROCESSING 0x0004
#endif

#define FFB_VERSION "26.12.8.1"
#define DEFAULT_FLAGS L"-stats -loglevel error"
#define MODE_FFB_ONLY 1
/* Marker for the python part: _locate._is_ffbridge_launcher recognises the
 * shim by it (and does not mistake it for the real ffmpeg). */
static const char FFB_MARKER[] = "ffbridge-native-shim " FFB_VERSION "\n";

/* ------------------------------------------------- rich default theme --- */
#define C_RESET    L"\x1b[0m"
#define C_COMPLETE L"\x1b[38;2;249;38;114m" /* bar.complete   rgb(249,38,114) */
#define C_FINISHED L"\x1b[38;2;114;156;31m" /* bar.finished   rgb(114,156,31) */
#define C_BACK     L"\x1b[38;5;237m"        /* bar.back       grey23          */
#define C_PERCENT  L"\x1b[35m"              /* progress.percentage  magenta  */
#define C_ELAPSED  L"\x1b[33m"              /* progress.elapsed     yellow   */
#define C_REMAIN   L"\x1b[36m"              /* progress.remaining   cyan     */
static const int PULSE_FORE[3] = {249, 38, 114}; /* bar.pulse */
static const int PULSE_BACK[3] = {58, 58, 58};   /* grey23    */

#define BAR_WIDTH    40    /* BarColumn(bar_width=40)            */
#define PULSE_SIZE   20    /* rich.progress_bar.PULSE_SIZE       */
#define SPEED_PERIOD 30.0  /* Progress(speed_estimate_period=30) */
#define MAX_SAMPLES  1000
#define REFRESH_MS   100   /* refresh_per_second=10              */
#define IDLE_MS      50    /* a pause in output = end of an incomplete line */
#define PROBE_DELAY_MS 250 /* ffprobe only for tasks longer than this */

/* -------------------------------------------------------- wide buffer --- */
typedef struct {
    wchar_t *p;
    size_t len, cap;
} wbuf;

static void wb_reserve(wbuf *b, size_t extra)
{
    if (b->len + extra + 1 <= b->cap)
        return;
    size_t nc = b->cap ? b->cap * 2 : 256;
    while (nc < b->len + extra + 1)
        nc *= 2;
    b->p = (wchar_t *)realloc(b->p, nc * sizeof(wchar_t));
    b->cap = nc;
}
static void wb_putn(wbuf *b, const wchar_t *s, size_t n)
{
    wb_reserve(b, n);
    wmemcpy(b->p + b->len, s, n);
    b->len += n;
    b->p[b->len] = 0;
}
static void wb_puts(wbuf *b, const wchar_t *s) { wb_putn(b, s, wcslen(s)); }
static void wb_putc(wbuf *b, wchar_t c) { wb_putn(b, &c, 1); }
static void wb_printf(wbuf *b, const wchar_t *fmt, ...)
{
    wchar_t tmp[1024];
    va_list ap;
    va_start(ap, fmt);
    int n = _vsnwprintf_s(tmp, 1024, _TRUNCATE, fmt, ap);
    va_end(ap);
    if (n < 0)
        n = (int)wcslen(tmp);
    wb_putn(b, tmp, (size_t)n);
}

/* ------------------------------------------------------------- output --- */
static HANDLE g_err;
static BOOL g_err_console; /* stderr is a real console                    */
static BOOL g_force_bar;   /* FFBRIDGE_FORCE_BAR=1: bar even when not a console */
static BOOL g_vt;          /* ANSI/VT sequences are available             */
static BOOL g_cursor_hidden;

static wchar_t *utf8_to_w(const char *s, int n)
{
    int m = MultiByteToWideChar(CP_UTF8, 0, s, n, NULL, 0);
    wchar_t *w = (wchar_t *)malloc(((size_t)m + 1) * sizeof(wchar_t));
    MultiByteToWideChar(CP_UTF8, 0, s, n, w, m);
    w[m] = 0;
    return w;
}

static void write_w(const wchar_t *s, size_t n)
{
    DWORD w;
    if (!n)
        return;
    if (g_err_console) {
        WriteConsoleW(g_err, s, (DWORD)n, &w, NULL);
        return;
    }
    int m = WideCharToMultiByte(CP_UTF8, 0, s, (int)n, NULL, 0, NULL, NULL);
    char *u = (char *)malloc((size_t)m);
    WideCharToMultiByte(CP_UTF8, 0, s, (int)n, u, m, NULL, NULL);
    WriteFile(g_err, u, (DWORD)m, &w, NULL);
    free(u);
}
static void write_ws(const wchar_t *s) { write_w(s, wcslen(s)); }

static void write_utf8(const char *s, size_t n)
{
    if (!n)
        return;
    wchar_t *w = utf8_to_w(s, (int)n);
    write_ws(w);
    free(w);
}

static void msg(const wchar_t *fmt, ...)
{
    wchar_t tmp[2048];
    va_list ap;
    va_start(ap, fmt);
    int n = _vsnwprintf_s(tmp, 2048, _TRUNCATE, fmt, ap);
    va_end(ap);
    if (n < 0)
        n = (int)wcslen(tmp);
    write_w(tmp, (size_t)n);
}

static int console_width(void)
{
    CONSOLE_SCREEN_BUFFER_INFO ci;
    if (g_err_console && GetConsoleScreenBufferInfo(g_err, &ci))
        return ci.srWindow.Right - ci.srWindow.Left + 1;
    return 100;
}

/* ---------------------------------------------------- files and config --- */
static BOOL file_exists(const wchar_t *p)
{
    DWORD a = GetFileAttributesW(p);
    return a != INVALID_FILE_ATTRIBUTES && !(a & FILE_ATTRIBUTE_DIRECTORY);
}

static char *read_file(const wchar_t *path)
{
    HANDLE f = CreateFileW(path, GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                           NULL, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, NULL);
    if (f == INVALID_HANDLE_VALUE)
        return NULL;
    LARGE_INTEGER sz;
    if (!GetFileSizeEx(f, &sz) || sz.QuadPart > (1 << 20)) {
        CloseHandle(f);
        return NULL;
    }
    char *data = (char *)malloc((size_t)sz.QuadPart + 1);
    DWORD got = 0;
    if (!ReadFile(f, data, (DWORD)sz.QuadPart, &got, NULL)) {
        CloseHandle(f);
        free(data);
        return NULL;
    }
    CloseHandle(f);
    data[got] = 0;
    return data;
}

static void utf8_append_cp(char *out, size_t *o, unsigned cp)
{
    if (cp < 0x80) {
        out[(*o)++] = (char)cp;
    } else if (cp < 0x800) {
        out[(*o)++] = (char)(0xC0 | (cp >> 6));
        out[(*o)++] = (char)(0x80 | (cp & 0x3F));
    } else if (cp < 0x10000) {
        out[(*o)++] = (char)(0xE0 | (cp >> 12));
        out[(*o)++] = (char)(0x80 | ((cp >> 6) & 0x3F));
        out[(*o)++] = (char)(0x80 | (cp & 0x3F));
    } else {
        out[(*o)++] = (char)(0xF0 | (cp >> 18));
        out[(*o)++] = (char)(0x80 | ((cp >> 12) & 0x3F));
        out[(*o)++] = (char)(0x80 | ((cp >> 6) & 0x3F));
        out[(*o)++] = (char)(0x80 | (cp & 0x3F));
    }
}

static unsigned hex4(const char *p)
{
    unsigned v = 0;
    for (int i = 0; i < 4; i++) {
        char c = p[i];
        v <<= 4;
        if (c >= '0' && c <= '9') v |= (unsigned)(c - '0');
        else if (c >= 'a' && c <= 'f') v |= (unsigned)(c - 'a' + 10);
        else if (c >= 'A' && c <= 'F') v |= (unsigned)(c - 'A' + 10);
        else return 0xFFFFFFFF;
    }
    return v;
}

static char *read_config(void)
{
    wchar_t base[MAX_PATH];
    DWORD n = GetEnvironmentVariableW(L"LOCALAPPDATA", base, MAX_PATH);
    if (!n || n >= MAX_PATH)
        return NULL;
    wbuf path = {0};
    wb_puts(&path, base);
    wb_puts(&path, L"\\ffbridge\\config.json");
    char *data = read_file(path.p);
    free(path.p);
    return data;
}

/* Position right after `"key" :` in config.json, or NULL.
 * A full JSON parser is not needed here: the config is flat and written by ffbridge. */
static const char *json_value(const char *data, const char *key)
{
    char pat[64];
    if (!data || strlen(key) + 3 > sizeof pat)
        return NULL;
    sprintf_s(pat, sizeof pat, "\"%s\"", key);
    const char *k = strstr(data, pat);
    if (!k)
        return NULL;
    const char *p = k + strlen(pat);
    while (*p == ' ' || *p == '\t' || *p == '\r' || *p == '\n') p++;
    if (*p != ':')
        return NULL;
    p++;
    while (*p == ' ' || *p == '\t' || *p == '\r' || *p == '\n') p++;
    return p;
}

/* Integer value of a key; dflt when the key is missing or not a number. */
static int json_int(const char *data, const char *key, int dflt)
{
    const char *p = json_value(data, key);
    if (!p || !((*p >= '0' && *p <= '9') || *p == '-'))
        return dflt;
    return atoi(p);
}

/* String value of a key (JSON escapes decoded). TRUE if the key holds a
 * string, even an empty one; *out is then a malloc'ed wide string. */
static BOOL json_string(const char *data, const char *key, wchar_t **out)
{
    BOOL found = FALSE;
    *out = NULL;
    const char *p = json_value(data, key);
    if (p && *p == '"') {
        p++;
        char *buf = (char *)malloc(strlen(p) * 2 + 4);
        size_t o = 0;
        while (*p && *p != '"') {
            if (*p == '\\' && p[1]) {
                p++;
                switch (*p) {
                case 'n': buf[o++] = '\n'; break;
                case 't': buf[o++] = '\t'; break;
                case 'r': buf[o++] = '\r'; break;
                case 'b': buf[o++] = '\b'; break;
                case 'f': buf[o++] = '\f'; break;
                case 'u': {
                    unsigned cp = hex4(p + 1);
                    if (cp == 0xFFFFFFFF) break;
                    p += 4;
                    if (cp >= 0xD800 && cp <= 0xDBFF && p[1] == '\\' && p[2] == 'u') {
                        unsigned lo = hex4(p + 3);
                        if (lo >= 0xDC00 && lo <= 0xDFFF) {
                            cp = 0x10000 + ((cp - 0xD800) << 10) + (lo - 0xDC00);
                            p += 6;
                        }
                    }
                    utf8_append_cp(buf, &o, cp);
                    break;
                }
                default: buf[o++] = *p; break; /* \\ \" \/ */
                }
                p++;
            } else {
                buf[o++] = *p++;
            }
        }
        if (*p == '"') {
            *out = utf8_to_w(buf, (int)o);
            found = TRUE;
        }
        free(buf);
    }
    return found;
}

/* Value of "ffmpeg_path" from config.json, or NULL. */
static wchar_t *config_ffmpeg(void)
{
    char *data = read_config();
    wchar_t *res = NULL;
    if (data && json_string(data, "ffmpeg_path", &res) && !*res) {
        free(res);
        res = NULL;
    }
    free(data);
    return res;
}

/* ------------------------------------------------------- command line --- */
static void wb_quote_arg(wbuf *b, const wchar_t *a)
{
    if (*a && !wcspbrk(a, L" \t\n\v\"")) {
        wb_puts(b, a);
        return;
    }
    wb_putc(b, L'"');
    for (const wchar_t *p = a;; p++) {
        size_t bs = 0;
        while (*p == L'\\') {
            p++;
            bs++;
        }
        if (!*p) {
            for (size_t i = 0; i < bs * 2; i++) wb_putc(b, L'\\');
            break;
        }
        if (*p == L'"') {
            for (size_t i = 0; i < bs * 2 + 1; i++) wb_putc(b, L'\\');
        } else {
            for (size_t i = 0; i < bs; i++) wb_putc(b, L'\\');
        }
        wb_putc(b, *p);
    }
    wb_putc(b, L'"');
}

/* Arguments after the program name EXACTLY as the caller passed them
 * (no parsing and rebuilding: quotes, %, ! and the rest are left untouched). */
static const wchar_t *cmdline_tail(const wchar_t *cl)
{
    const wchar_t *p = cl;
    BOOL q = FALSE;
    while (*p && (q || (*p != L' ' && *p != L'\t'))) {
        if (*p == L'"') q = !q;
        p++;
    }
    while (*p == L' ' || *p == L'\t') p++;
    return p;
}

static wchar_t *exe_dir(void)
{
    static wchar_t buf[32768];
    DWORD n = GetModuleFileNameW(NULL, buf, 32768);
    if (!n || n >= 32768)
        return NULL;
    wchar_t *s = wcsrchr(buf, L'\\');
    if (s) *s = 0;
    return buf;
}

/* TRUE if this executable is named ffmpeg.exe (not ffb.exe). */
static BOOL called_as_ffmpeg(void)
{
    static wchar_t buf[32768];
    DWORD n = GetModuleFileNameW(NULL, buf, 32768);
    if (!n || n >= 32768)
        return FALSE;
    const wchar_t *name = wcsrchr(buf, L'\\');
    name = name ? name + 1 : buf;
    return !_wcsicmp(name, L"ffmpeg.exe");
}

static HANDLE dup_inheritable(HANDLE h)
{
    HANDLE d;
    if (!h || h == INVALID_HANDLE_VALUE)
        return h;
    if (DuplicateHandle(GetCurrentProcess(), h, GetCurrentProcess(), &d, 0, TRUE, DUPLICATE_SAME_ACCESS))
        return d;
    return h;
}

/* Start a helper program and wait for it. Its stdout goes to OUR
 * stderr: initialization messages must not get into ffmpeg's stdout
 * (output to a pipe: `ffmpeg ... -f rawvideo - | ...`). */
static DWORD run_wait(wchar_t *cmd)
{
    STARTUPINFOW si;
    PROCESS_INFORMATION pi;
    DWORD code = 1;
    ZeroMemory(&si, sizeof si);
    si.cb = sizeof si;
    HANDLE in = dup_inheritable(GetStdHandle(STD_INPUT_HANDLE));
    HANDLE err = dup_inheritable(GetStdHandle(STD_ERROR_HANDLE));
    si.dwFlags = STARTF_USESTDHANDLES;
    si.hStdInput = in;
    si.hStdOutput = err;
    si.hStdError = err;
    BOOL ok = CreateProcessW(NULL, cmd, NULL, NULL, TRUE, 0, NULL, NULL, &si, &pi);
    if (in != GetStdHandle(STD_INPUT_HANDLE)) CloseHandle(in);
    if (err != GetStdHandle(STD_ERROR_HANDLE)) CloseHandle(err);
    if (!ok)
        return (DWORD)-1;
    WaitForSingleObject(pi.hProcess, INFINITE);
    GetExitCodeProcess(pi.hProcess, &code);
    CloseHandle(pi.hProcess);
    CloseHandle(pi.hThread);
    return code;
}

/* Initialization by the python part: `ffbridge` next to the shim finds
 * (or downloads) ffmpeg and writes the path to the config. Returns the path from the config. */
static wchar_t *init_ffmpeg(void)
{
    wchar_t *p;
    wchar_t *dir = exe_dir();
    if (!dir)
        return NULL;
    wbuf cmd = {0}, tool = {0};
    wb_puts(&tool, dir);
    wb_puts(&tool, L"\\ffbridge.exe");
    if (!file_exists(tool.p)) {
        free(tool.p);
        return NULL;
    }
    wb_quote_arg(&cmd, tool.p);
    free(tool.p);
    DWORD rc = run_wait(cmd.p);
    free(cmd.p);
    if (rc != 0)
        return NULL;

    p = config_ffmpeg();
    if (p && file_exists(p))
        return p;
    free(p);
    return NULL;
}

/* FFBRIDGE_FFMPEG -> path from the config (a single check that the file exists) ->
 * `ffbridge` initialization. */
static wchar_t *resolve_ffmpeg(void)
{
    static wchar_t env[32768];
    DWORD n = GetEnvironmentVariableW(L"FFBRIDGE_FFMPEG", env, 32768);
    if (n && n < 32768 && file_exists(env))
        return _wcsdup(env);

    wchar_t *p = config_ffmpeg();
    if (p && file_exists(p))
        return p;
    free(p);
    return init_ffmpeg();
}

/* Start ffmpeg: path + default flags + the caller's arguments as is. If the
 * file is gone (removed/reinstalled between the check and the start),
 * initialize again and try once more. */
static BOOL spawn_ffmpeg(wchar_t **ffmpeg, const wchar_t *flags, const wchar_t *tail,
                         STARTUPINFOW *si, PROCESS_INFORMATION *pi, DWORD *err)
{
    for (int attempt = 0;; attempt++) {
        wbuf cmd = {0};
        wb_quote_arg(&cmd, *ffmpeg);
        if (flags && *flags) {
            wb_putc(&cmd, L' ');
            wb_puts(&cmd, flags);
        }
        if (*tail) {
            wb_putc(&cmd, L' ');
            wb_puts(&cmd, tail);
        }
        BOOL ok = CreateProcessW(NULL, cmd.p, NULL, NULL, TRUE, 0, NULL, NULL, si, pi);
        *err = GetLastError();
        free(cmd.p);
        if (ok)
            return TRUE;
        if (attempt || (*err != ERROR_FILE_NOT_FOUND && *err != ERROR_PATH_NOT_FOUND))
            return FALSE;
        msg(L"ffbridge: ffmpeg not found at the saved path (%s), searching again\n", *ffmpeg);
        wchar_t *again = init_ffmpeg();
        if (!again)
            return FALSE;
        free(*ffmpeg);
        *ffmpeg = again;
    }
}

/* ---------------------------------------------------------- time parsing --- */
/* "[-]HH:MM:SS[.ms]", "MM:SS", "S[.ms]", "Sms", "Sus" -> seconds, <0 - none */
static double parse_duration_w(const wchar_t *s)
{
    if (!s || !*s)
        return -1;
    BOOL neg = (*s == L'-');
    if (neg) s++;
    double v = 0;
    wchar_t *end = NULL;
    if (wcschr(s, L':')) {
        const wchar_t *p = s;
        for (int i = 0; i < 3; i++) {
            double part = wcstod(p, &end);
            if (end == p) return -1;
            v = v * 60 + part;
            if (*end != L':') break;
            p = end + 1;
        }
    } else {
        v = wcstod(s, &end);
        if (end == s) return -1;
        if (!wcscmp(end, L"ms")) v /= 1e3;
        else if (!wcscmp(end, L"us")) v /= 1e6;
    }
    return neg ? -1 : v;
}

/* time=HH:MM:SS.xx in a status line (time= is a separate word). */
static const char *find_word(const char *line, const char *key)
{
    size_t kl = strlen(key);
    for (const char *p = strstr(line, key); p; p = strstr(p + 1, key)) {
        if (p == line)
            return p + kl;
        char c = p[-1];
        if (!((c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9') || c == '_'))
            return p + kl;
    }
    return NULL;
}

/* ffmpeg status line for any task:
 *   video:   frame= ... size= ... time=00:01:02.03 bitrate=... speed=20x
 *   audio:   size= ... time=... bitrate=... speed=...
 *   final:   ... Lsize= ... time=... (video/audio)
 * What they all share is time= (or time=N/A) together with bitrate=/speed=. */
static BOOL is_status_line(const char *line)
{
    const char *t = find_word(line, "time=");
    if (!t)
        return FALSE;
    while (*t == ' ') t++;
    if (!((*t >= '0' && *t <= '9') || *t == '-' || !strncmp(t, "N/A", 3)))
        return FALSE;
    return find_word(line, "speed=") || find_word(line, "bitrate=");
}

static double status_time(const char *line)
{
    const char *t = find_word(line, "time=");
    if (!t)
        return -1;
    while (*t == ' ') t++;
    if (*t == '-')
        return 0;
    int h, m;
    double s;
    if (sscanf_s(t, "%d:%d:%lf", &h, &m, &s) == 3)
        return h * 3600.0 + m * 60.0 + s;
    return -1;
}

static double duration_line(const char *line)
{
    const char *p = line;
    while (*p == ' ') p++;
    if (strncmp(p, "Duration:", 9))
        return -1;
    p += 9;
    int h, m;
    double s;
    if (sscanf_s(p, " %d:%d:%lf", &h, &m, &s) == 3)
        return h * 3600.0 + m * 60.0 + s;
    return -1;
}

/* ------------------------------------------------------ ffprobe --- */
static volatile LONG g_probe_done = 0;
static double g_probe_dur = -1;
static HANDLE g_probe_proc = NULL;
static HANDLE g_probe_rd = NULL;

static DWORD WINAPI probe_reader(LPVOID unused)
{
    (void)unused;
    char buf[256];
    size_t len = 0;
    DWORD got;
    while (len < sizeof buf - 1 && ReadFile(g_probe_rd, buf + len, (DWORD)(sizeof buf - 1 - len), &got, NULL) && got)
        len += got;
    buf[len] = 0;
    char *end = NULL;
    double d = strtod(buf, &end);
    if (end != buf && d > 0)
        g_probe_dur = d;
    MemoryBarrier();
    InterlockedExchange(&g_probe_done, 1);
    return 0;
}

static void start_probe(const wchar_t *ffmpeg, const wchar_t *input, const wchar_t *fmt)
{
    wbuf exe = {0}, cmd = {0};
    wb_puts(&exe, ffmpeg);
    wchar_t *slash = wcsrchr(exe.p, L'\\');
    size_t base = slash ? (size_t)(slash - exe.p) + 1 : 0;
    exe.len = base;
    exe.p[base] = 0;
    wb_puts(&exe, L"ffprobe.exe");
    if (!file_exists(exe.p)) {
        free(exe.p);
        InterlockedExchange(&g_probe_done, 1);
        return;
    }
    wb_quote_arg(&cmd, exe.p);
    wb_puts(&cmd, L" -v error -show_entries format=duration -of default=noprint_wrappers=1:nokey=1");
    if (fmt) {
        wb_puts(&cmd, L" -f ");
        wb_quote_arg(&cmd, fmt);
    }
    wb_putc(&cmd, L' ');
    wb_quote_arg(&cmd, input);
    free(exe.p);

    SECURITY_ATTRIBUTES sa = {sizeof sa, NULL, TRUE};
    HANDLE wr = NULL;
    HANDLE nul = CreateFileW(L"NUL", GENERIC_READ | GENERIC_WRITE, FILE_SHARE_READ | FILE_SHARE_WRITE,
                             &sa, OPEN_EXISTING, 0, NULL);
    if (!CreatePipe(&g_probe_rd, &wr, &sa, 0)) {
        free(cmd.p);
        InterlockedExchange(&g_probe_done, 1);
        return;
    }
    SetHandleInformation(g_probe_rd, HANDLE_FLAG_INHERIT, 0);
    STARTUPINFOW si;
    PROCESS_INFORMATION pi;
    ZeroMemory(&si, sizeof si);
    si.cb = sizeof si;
    si.dwFlags = STARTF_USESTDHANDLES;
    si.hStdInput = nul;
    si.hStdOutput = wr;
    si.hStdError = nul;
    BOOL ok = CreateProcessW(NULL, cmd.p, NULL, NULL, TRUE, CREATE_NO_WINDOW, NULL, NULL, &si, &pi);
    CloseHandle(wr);
    if (nul != INVALID_HANDLE_VALUE) CloseHandle(nul);
    free(cmd.p);
    if (!ok) {
        CloseHandle(g_probe_rd);
        InterlockedExchange(&g_probe_done, 1);
        return;
    }
    CloseHandle(pi.hThread);
    g_probe_proc = pi.hProcess;
    HANDLE th = CreateThread(NULL, 0, probe_reader, NULL, 0, NULL);
    if (th) CloseHandle(th);
    else InterlockedExchange(&g_probe_done, 1);
}

/* ---------------------------------------------------------- bar state --- */
typedef struct {
    double t, delta;
} sample;

static struct {
    ULONGLONG start_ms;
    double probe_total;  /* from ffprobe                       */
    double line_total;   /* from the Duration: line (if seen)  */
    double limit;        /* -t                                  */
    double offset;       /* -ss before -i                      */
    double current;      /* time= from the last status line    */
    double completed;    /* last value counted for speed       */
    BOOL seen_status;
    BOOL visible;        /* the bar is on screen now           */
    BOOL finished;
    double frozen;       /* elapsed at the moment of completion */
    sample s[MAX_SAMPLES];
    int ns;
    const wchar_t *desc;
} S;

static double now_s(void) { return (double)(GetTickCount64() - S.start_ms) / 1000.0; }

static double total_of(void)
{
    double t = S.probe_total > 0 ? S.probe_total : S.line_total;
    if (t > 0 && S.offset > 0)
        t = t > S.offset ? t - S.offset : -1;
    if (S.limit > 0 && (t <= 0 || S.limit < t))
        t = S.limit;
    return t;
}

static void add_sample(double completed)
{
    double t = now_s();
    double delta = completed - S.completed;
    S.completed = completed;
    if (S.ns == MAX_SAMPLES) {
        memmove(S.s, S.s + 1, sizeof(sample) * (MAX_SAMPLES - 1));
        S.ns--;
    }
    S.s[S.ns].t = t;
    S.s[S.ns].delta = delta;
    S.ns++;
    int drop = 0;
    while (drop < S.ns && S.s[drop].t < t - SPEED_PERIOD) drop++;
    if (drop) {
        memmove(S.s, S.s + drop, sizeof(sample) * (size_t)(S.ns - drop));
        S.ns -= drop;
    }
}

/* like rich Task.speed: sum of increments (except the first) / time window */
static double speed(void)
{
    if (S.ns < 2)
        return 0;
    double tt = S.s[S.ns - 1].t - S.s[0].t;
    if (tt <= 0)
        return 0;
    double sum = 0;
    for (int i = 1; i < S.ns; i++) sum += S.s[i].delta;
    return sum / tt;
}

static void fmt_hms(wchar_t *out, size_t cap, double sec)
{
    if (sec < 0) {
        wcscpy_s(out, cap, L"-:--:--");
        return;
    }
    long long s = (long long)sec;
    swprintf_s(out, cap, L"%lld:%02lld:%02lld", s / 3600, (s / 60) % 60, s % 60);
}

static void put_pulse(wbuf *b, int width, double t)
{
    int offset = (int)(-t * 15) % PULSE_SIZE;
    if (offset < 0) offset += PULSE_SIZE;
    for (int i = 0; i < width; i++) {
        int idx = (offset + i) % PULSE_SIZE;
        double fade = 0.5 + cos((double)idx / PULSE_SIZE * 3.14159265358979 * 2) / 2.0;
        int c[3];
        for (int k = 0; k < 3; k++)
            c[k] = (int)(PULSE_FORE[k] + (PULSE_BACK[k] - PULSE_FORE[k]) * fade);
        if (g_vt) wb_printf(b, L"\x1b[38;2;%d;%d;%dm", c[0], c[1], c[2]);
        wb_putc(b, 0x2501);
    }
    if (g_vt) wb_puts(b, C_RESET);
}

/* Replica of rich.progress_bar.ProgressBar.__rich_console__ */
static void put_bar(wbuf *b, int width, double completed, double total)
{
    int halves = (int)(width * 2 * completed / total);
    if (halves > width * 2) halves = width * 2;
    if (halves < 0) halves = 0;
    int full = halves / 2, half = halves % 2;
    BOOL fin = completed >= total;
    if (g_vt) wb_puts(b, fin ? C_FINISHED : C_COMPLETE);
    for (int i = 0; i < full; i++) wb_putc(b, 0x2501); /* ━ */
    if (half) wb_putc(b, 0x2578);                       /* ╸ */
    int rem = width - full - half;
    if (rem > 0) {
        if (g_vt) {
            wb_puts(b, C_BACK);
            if (!half && full) {
                wb_putc(b, 0x257A); /* ╺ */
                rem--;
            }
            for (int i = 0; i < rem; i++) wb_putc(b, 0x2501);
        } else {
            for (int i = 0; i < rem; i++) wb_putc(b, L' ');
        }
    }
    if (g_vt) wb_puts(b, C_RESET);
}

static void hide_cursor(void)
{
    if (g_vt && !g_cursor_hidden) {
        write_ws(L"\x1b[?25l");
        g_cursor_hidden = TRUE;
    }
}
static void show_cursor(void)
{
    if (g_cursor_hidden) {
        write_ws(L"\x1b[?25h");
        g_cursor_hidden = FALSE;
    }
}

static void clear_line(void)
{
    if (g_vt) {
        write_ws(L"\r\x1b[2K");
    } else {
        wbuf b = {0};
        wb_putc(&b, L'\r');
        for (int i = 0, w = console_width() - 1; i < w; i++) wb_putc(&b, L' ');
        wb_putc(&b, L'\r');
        write_w(b.p, b.len);
        free(b.p);
    }
}

static void draw(void)
{
    double t = S.finished ? S.frozen : now_s();
    double total = total_of();
    double completed = 0;
    if (total > 0)
        completed = S.current < 0 ? 0 : (S.current > total ? total : S.current);
    if (S.finished && total > 0)
        completed = total;

    wchar_t pct[16], el[32], rem[32];
    swprintf_s(pct, 16, L"%3.0f%%", total > 0 ? completed / total * 100.0 : 0.0);
    fmt_hms(el, 32, t);
    double remaining = -1;
    if (total > 0) {
        if (completed >= total) {
            remaining = 0;
        } else {
            double sp = speed();
            if (sp > 0) remaining = ceil((total - completed) / sp);
        }
    }
    fmt_hms(rem, 32, remaining);

    int cols = console_width();
    int barw = BAR_WIDTH;
    int fixed = barw + 1 + (int)wcslen(pct) + 1 + (int)wcslen(el) + 1 + (int)wcslen(rem);
    int avail = cols - 1 - fixed - 1; /* -1: never write to the last column, -1: space after the description */
    if (avail < 8) {
        barw -= 8 - avail;
        if (barw < 10) barw = 10;
        avail = cols - 1 - (barw + 1 + (int)wcslen(pct) + 1 + (int)wcslen(el) + 1 + (int)wcslen(rem)) - 1;
    }

    wbuf b = {0};
    wb_putc(&b, L'\r');
    size_t dl = S.desc ? wcslen(S.desc) : 0;
    if (avail > 0 && dl) {
        if ((int)dl <= avail) {
            wb_puts(&b, S.desc);
        } else if (avail >= 2) {
            wb_putn(&b, S.desc, (size_t)avail - 1);
            wb_putc(&b, 0x2026); /* … */
        }
        wb_putc(&b, L' ');
    }
    if (total > 0) put_bar(&b, barw, completed, total);
    else put_pulse(&b, barw, t);
    wb_putc(&b, L' ');
    if (g_vt) wb_puts(&b, C_PERCENT);
    wb_puts(&b, pct);
    if (g_vt) wb_puts(&b, C_RESET);
    wb_putc(&b, L' ');
    if (g_vt) wb_puts(&b, C_ELAPSED);
    wb_puts(&b, el);
    if (g_vt) wb_puts(&b, C_RESET);
    wb_putc(&b, L' ');
    if (g_vt) wb_puts(&b, C_REMAIN);
    wb_puts(&b, rem);
    if (g_vt) wb_puts(&b, C_RESET L"\x1b[K");
    hide_cursor();
    write_w(b.p, b.len);
    free(b.p);
}

/* ------------------------------------------------------- output parsing --- */
static void handle_line(const char *line, size_t n, char term)
{
    char stackbuf[4096];
    char *z = n < sizeof stackbuf ? stackbuf : (char *)malloc(n + 1);
    memcpy(z, line, n);
    z[n] = 0;

    if (is_status_line(z)) {
        S.seen_status = TRUE;
        double cur = status_time(z);
        if (cur >= 0) {
            S.current = cur;
            double total = total_of();
            if (total > 0) add_sample(cur > total ? total : cur);
        }
        S.visible = TRUE;
        draw();
    } else {
        if (S.line_total <= 0) {
            double d = duration_line(z);
            if (d > 0) S.line_total = d;
        }
        BOOL was = S.visible;
        if (was) clear_line();
        /* regular ffmpeg output (errors, warnings, prompts) - as is */
        write_utf8(z, n);
        if (term) {
            write_ws(L"\n");
            if (was) draw();
        } else {
            /* a line without an end - an ffmpeg prompt waits for input: no bar */
            S.visible = FALSE;
            show_cursor();
        }
    }
    if (z != stackbuf) free(z);
}

/* Lines from the buffer: the end is \n, \r\n or a lone \r (that is how ffmpeg
 * updates its status line). A trailing \r and a line without an end are
 * parsed only with force (output pause - no data for now). */
static size_t split_lines(char *buf, size_t len, BOOL force)
{
    size_t pos = 0;
    while (pos < len) {
        size_t i = pos;
        while (i < len && buf[i] != '\r' && buf[i] != '\n') i++;
        if (i == len) {
            if (!force) break;
            handle_line(buf + pos, len - pos, 0);
            pos = len;
            break;
        }
        if (buf[i] == '\r') {
            if (i + 1 == len && !force) break;
            if (i + 1 < len && buf[i + 1] == '\n') {
                handle_line(buf + pos, i - pos, '\n');
                pos = i + 2;
            } else {
                handle_line(buf + pos, i - pos, '\r');
                pos = i + 1;
            }
        } else {
            handle_line(buf + pos, i - pos, '\n');
            pos = i + 1;
        }
    }
    if (pos)
        memmove(buf, buf + pos, len - pos);
    return len - pos;
}

static BOOL WINAPI on_ctrl(DWORD type)
{
    /* ffmpeg gets Ctrl+C too (same console) - it exits cleanly,
     * and we wait for it, remove the bar and restore the cursor. */
    (void)type;
    return TRUE;
}

/* ffmpeg options that control what ffmpeg prints: a command with any of them
 * gets no default flags. Keep in sync with OWN_OUTPUT_OPTIONS in _locate.py. */
static const wchar_t *const OWN_OUTPUT_OPTIONS[] = {
    L"-hide_banner", L"-loglevel", L"-v", L"-stats", L"-nostats", L"-stats_period",
    L"-progress", L"-report",
};

static BOOL has_own_output_option(int argc, wchar_t **argv)
{
    for (int i = 1; i < argc; i++)
        for (size_t k = 0; k < sizeof OWN_OUTPUT_OPTIONS / sizeof *OWN_OUTPUT_OPTIONS; k++)
            if (!wcscmp(argv[i], OWN_OUTPUT_OPTIONS[k]))
                return TRUE;
    return FALSE;
}

/* ------------------------------------------------------------ main --- */
int wmain(void)
{
    int argc = 0;
    LPWSTR *argv = CommandLineToArgvW(GetCommandLineW(), &argc);
    g_err = GetStdHandle(STD_ERROR_HANDLE);
    DWORD orig_mode = 0;
    g_err_console = GetConsoleMode(g_err, &orig_mode);

    if (argc == 2 && !wcscmp(argv[1], L"--ffbridge-shim")) {
        DWORD w;
        WriteFile(GetStdHandle(STD_OUTPUT_HANDLE), FFB_MARKER, (DWORD)strlen(FFB_MARKER), &w, NULL);
        return 0;
    }

    wchar_t flag[8];
    if (GetEnvironmentVariableW(L"FFBRIDGE_ACTIVE", flag, 8)) {
        msg(L"ffbridge: the shim called itself - the config points to the shim, not to ffmpeg.\n"
            L"Delete %%LOCALAPPDATA%%\\ffbridge\\config.json and ffbridge will set itself up again.\n");
        return 1;
    }
    g_force_bar = GetEnvironmentVariableW(L"FFBRIDGE_FORCE_BAR", flag, 8) > 0;

    wchar_t *ffmpeg = resolve_ffmpeg();
    if (!ffmpeg) {
        msg(L"ffbridge: ffmpeg was not found or downloaded (see the messages above).\n");
        return 1;
    }
    SetEnvironmentVariableW(L"FFBRIDGE_ACTIVE", L"1");

    const wchar_t *tail = cmdline_tail(GetCommandLineW());

    /* settings: read after resolve_ffmpeg (initialization may have written them) */
    char *cfg = read_config();
    int mode = json_int(cfg, "mode", 0);
    wchar_t *flags = NULL;
    if (!json_string(cfg, "default_flags", &flags))
        flags = _wcsdup(DEFAULT_FLAGS);
    free(cfg);
    if (argc < 2 || has_own_output_option(argc, argv)) {
        /* bare `ffb` (ffmpeg's own usage text is printed at info level) or the
         * caller sets up ffmpeg's output itself: the command runs as given */
        free(flags);
        flags = NULL;
    }

    if (mode == MODE_FFB_ONLY && called_as_ffmpeg()) {
        /* ffmpeg.exe is not replaced: the real ffmpeg, arguments as is */
        STARTUPINFOW psi;
        PROCESS_INFORMATION ppi;
        DWORD pcode = 1, perr = 0;
        ZeroMemory(&psi, sizeof psi);
        psi.cb = sizeof psi;
        SetConsoleCtrlHandler(on_ctrl, TRUE);
        if (!spawn_ffmpeg(&ffmpeg, NULL, tail, &psi, &ppi, &perr)) {
            msg(L"ffbridge: could not start %s (error %lu)\n", ffmpeg, perr);
            return 1;
        }
        WaitForSingleObject(ppi.hProcess, INFINITE);
        GetExitCodeProcess(ppi.hProcess, &pcode);
        return (int)pcode;
    }

    /* input (-i), input format (-f before -i), -ss before -i, -t, output */
    const wchar_t *input = NULL, *fmt = NULL;
    int in_idx = -1;
    double ss = -1, limit = -1;
    for (int i = 1; i + 1 < argc; i++) {
        if (!wcscmp(argv[i], L"-i") && in_idx < 0) {
            input = argv[i + 1];
            in_idx = i;
        }
    }
    for (int i = 1; i + 1 < argc; i++) {
        if (!wcscmp(argv[i], L"-f") && in_idx > 0 && i < in_idx) fmt = argv[i + 1];
        if (!wcscmp(argv[i], L"-ss") && in_idx > 0 && i < in_idx) ss = parse_duration_w(argv[i + 1]);
        if (!wcscmp(argv[i], L"-t")) limit = parse_duration_w(argv[i + 1]);
    }
    BOOL has_output = argc > 2 && argv[argc - 1][0] != L'-';

    SetConsoleCtrlHandler(on_ctrl, TRUE);

    STARTUPINFOW si;
    PROCESS_INFORMATION pi;
    ZeroMemory(&si, sizeof si);
    si.cb = sizeof si;
    DWORD code = 1, err = 0;

    if (!(g_err_console || g_force_bar) || !input || !has_output) {
        /* no bar: ffmpeg gets our stdin/stdout/stderr as is */
        if (!spawn_ffmpeg(&ffmpeg, flags, tail, &si, &pi, &err)) {
            msg(L"ffbridge: could not start %s (error %lu)\n", ffmpeg, err);
            return 1;
        }
        WaitForSingleObject(pi.hProcess, INFINITE);
        GetExitCodeProcess(pi.hProcess, &code);
        return (int)code;
    }

    if (g_err_console)
        g_vt = SetConsoleMode(g_err, orig_mode | ENABLE_PROCESSED_OUTPUT | ENABLE_VIRTUAL_TERMINAL_PROCESSING);
    else
        g_vt = TRUE; /* FFBRIDGE_FORCE_BAR to a file/pipe - for checking the look */

    SECURITY_ATTRIBUTES sa = {sizeof sa, NULL, TRUE};
    HANDLE rd, wr;
    if (!CreatePipe(&rd, &wr, &sa, 1 << 16)) {
        msg(L"ffbridge: CreatePipe (error %lu)\n", GetLastError());
        return 1;
    }
    SetHandleInformation(rd, HANDLE_FLAG_INHERIT, 0);
    HANDLE hin = dup_inheritable(GetStdHandle(STD_INPUT_HANDLE));
    HANDLE hout = dup_inheritable(GetStdHandle(STD_OUTPUT_HANDLE));
    si.dwFlags = STARTF_USESTDHANDLES;
    si.hStdInput = hin;
    si.hStdOutput = hout;
    si.hStdError = wr;

    S.start_ms = GetTickCount64();
    S.probe_total = S.line_total = -1;
    S.limit = limit;
    S.offset = ss;
    S.current = -1;
    const wchar_t *slash = wcsrchr(input, L'\\');
    const wchar_t *slash2 = wcsrchr(input, L'/');
    if (slash2 > slash) slash = slash2;
    S.desc = slash ? slash + 1 : input;

    BOOL ok = spawn_ffmpeg(&ffmpeg, flags, tail, &si, &pi, &err);
    CloseHandle(wr);
    if (hin != GetStdHandle(STD_INPUT_HANDLE)) CloseHandle(hin);
    if (hout != GetStdHandle(STD_OUTPUT_HANDLE)) CloseHandle(hout);
    if (!ok) {
        msg(L"ffbridge: could not start %s (error %lu)\n", ffmpeg, err);
        return 1;
    }

    /* Duration: ffprobe runs in parallel with ffmpeg, but only if the task
     * runs longer than PROBE_DELAY_MS: a short one (a picture) needs no percentages,
     * it finishes earlier - and the extra process is not started at all.
     * The first ffmpeg status line arrives after ~0.5 s - by then the
     * duration is usually known already. */
    BOOL can_probe = wcscmp(input, L"-") && wcsncmp(input, L"pipe:", 5);
    BOOL probe_started = FALSE, probe_seen = FALSE;

    size_t cap = 1 << 16, len = 0;
    char *buf = (char *)malloc(cap);
    ULONGLONG last_data = GetTickCount64(), last_draw = 0;
    for (;;) {
        DWORD avail = 0, got = 0;
        if (!PeekNamedPipe(rd, NULL, 0, NULL, &avail, NULL))
            break; /* ffmpeg closed stderr */
        ULONGLONG now = GetTickCount64();
        if (avail) {
            if (len + avail > cap) {
                while (len + avail > cap) cap *= 2;
                buf = (char *)realloc(buf, cap);
            }
            if (!ReadFile(rd, buf + len, avail, &got, NULL))
                break;
            len += got;
            last_data = now;
            len = split_lines(buf, len, FALSE);
        } else {
            if (len && now - last_data >= IDLE_MS)
                len = split_lines(buf, len, TRUE);
            /* not Sleep(): waiting on the process wakes up IMMEDIATELY once
             * ffmpeg has exited (Sleep(10) on Windows is ~15 ms) */
            WaitForSingleObject(pi.hProcess, 10);
        }
        if (!probe_started && can_probe && now - S.start_ms >= PROBE_DELAY_MS) {
            probe_started = TRUE;
            start_probe(ffmpeg, input, fmt);
        }
        if (probe_started && !probe_seen && g_probe_done) {
            MemoryBarrier();
            probe_seen = TRUE;
            if (g_probe_dur > 0) {
                S.probe_total = g_probe_dur;
                if (S.visible) draw();
            }
        }
        now = GetTickCount64();
        if (S.visible && now - last_draw >= REFRESH_MS) {
            draw();
            last_draw = now;
        }
    }
    if (len)
        split_lines(buf, len, TRUE);

    WaitForSingleObject(pi.hProcess, INFINITE);
    GetExitCodeProcess(pi.hProcess, &code);
    if (g_probe_proc && WaitForSingleObject(g_probe_proc, 0) == WAIT_TIMEOUT)
        TerminateProcess(g_probe_proc, 1);
    if (probe_started && !probe_seen && g_probe_done && g_probe_dur > 0)
        S.probe_total = g_probe_dur;

    if (S.seen_status) {
        if (code == 0) {
            S.finished = TRUE;
            S.frozen = now_s();
            if (total_of() <= 0) {
                /* duration unknown (picture, stream) - the task
                 * has finished anyway: a full green bar */
                S.probe_total = 1;
                S.line_total = S.limit = S.offset = -1;
            }
            S.current = total_of();
        }
        if (S.visible || code == 0) {
            draw();
            write_ws(L"\n");
        }
    }
    show_cursor();
    if (g_err_console && g_vt)
        SetConsoleMode(g_err, orig_mode);
    return (int)code;
}
